"""Moderator-managed replies to ordinary guild messages."""

import asyncio
import io
from collections import defaultdict
from time import monotonic
from typing import Literal

import discord
from redbot.core import Config, commands

from ..command_overview import send_group_overview
from ..gateway_capabilities import available
from .editor import QUIET, Editor, channel_list, notice, rule_embed
from .rules import COOLDOWN_ERROR, ID_DIGITS, MAX_SECONDS, Catalog, Rule

DISCORD_TEXT_LIMIT = 2000


def filter_lines(guild, catalog):
    return [
        f"Server whitelist: {channel_list(guild, catalog.whitelist)}",
        f"Server blacklist: {channel_list(guild, catalog.blacklist)}",
    ]


def cooldown_lines(catalog):
    return [
        f"Between any trigger replies in a channel: {catalog.any_reply} s",
        f"Between repeats of the same trigger in a channel: {catalog.same_trigger} s",
    ]


async def listing(ctx, lines):
    content = "\n".join(lines)
    if len(content) <= DISCORD_TEXT_LIMIT:
        await ctx.send(content, allowed_mentions=QUIET)
    else:
        file = discord.File(io.BytesIO(content.encode()), filename="triggers.txt")
        await ctx.send(file=file)


class DeletePrompt(discord.ui.View):
    def __init__(self, cog, owner, rule):
        super().__init__(timeout=60)
        self.cog = cog
        self.owner = owner
        self.rule = rule
        self.message = None

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(content="Deletion cancelled", view=None)
            except discord.NotFound:
                pass
            except discord.HTTPException as error:
                self.cog.support.schedule_error(
                    source="MessageTriggers",
                    action="expire trigger deletion prompt",
                    guild_id=self.message.guild.id,
                    error=error,
                )

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner:
            await notice(interaction, "Only the moderator who requested deletion can confirm it")
            return False
        return await self.cog.authorized(interaction)

    @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if self.is_finished():
            await interaction.response.defer()
            return
        self.stop()
        try:
            await self.cog.change(interaction.guild, lambda catalog: catalog.delete(self.rule))
            result = f"Deleted `{self.rule.name}`"
        except ValueError as error:
            result = str(error)
        await interaction.response.edit_message(content=result, view=None, allowed_mentions=QUIET)

    @discord.ui.button(label="Cancel")
    async def cancel(self, interaction, button):
        if self.is_finished():
            await interaction.response.defer()
            return
        self.stop()
        await interaction.response.edit_message(content="Deletion cancelled", view=None)


class MessageTriggers(commands.Cog):
    def __init__(self, bot, support):
        self.bot = bot
        self.support = support
        self.config = Config.get_conf(self, identifier=872451390726111, force_registration=True)
        self.config.register_guild(catalog={})
        self.catalogs = {}
        self.write_locks = defaultdict(asyncio.Lock)
        self.send_locks = defaultdict(asyncio.Lock)
        self.last_sent = {}
        self.editors = set()

    async def cog_load(self):
        for guild_id, data in (await self.config.all_guilds()).items():
            self.catalogs[guild_id] = Catalog.from_data(data["catalog"])

    async def cog_unload(self):
        await asyncio.gather(
            *(editor.finish("Editor closed") for editor in tuple(self.editors)),
            return_exceptions=True,
        )

    async def access_error(self, guild, member):
        if (
            not guild
            or not isinstance(member, discord.Member)
            or not member.guild_permissions.manage_messages
        ):
            return "Manage Messages is required at server level"
        if await self.bot.cog_disabled_in_guild(self, guild):
            return "Message triggers are disabled on this server"
        return None

    async def authorized(self, interaction):
        error = await self.access_error(interaction.guild, interaction.user)
        if error:
            await notice(interaction, error)
        return error is None

    async def cog_check(self, ctx):
        error = await self.access_error(ctx.guild, ctx.author)
        if error:
            raise commands.UserFeedbackCheckFailure(error)
        return True

    @commands.group(name="trigger", invoke_without_command=True)
    @commands.guild_only()
    async def trigger(self, ctx: commands.Context):
        """Manage automatic replies to server messages"""
        await send_group_overview(ctx)

    def catalog(self, guild):
        if guild.id not in self.catalogs:
            self.catalogs[guild.id] = Catalog()
        return self.catalogs[guild.id]

    def has_rules(self, guild_id):
        catalog = self.catalogs.get(guild_id)
        return bool(catalog and catalog.rules)

    async def change(self, guild, operation):
        async with self.write_locks[guild.id]:
            catalog = self.catalog(guild).copy()
            result = operation(catalog)
            await self.config.guild(guild).catalog.set(catalog.data())
            self.catalogs[guild.id] = catalog
            return result

    async def save(self, guild, draft):
        def apply(catalog):
            if any(
                not isinstance(guild.get_channel(item), discord.TextChannel)
                for item in draft.channels
            ):
                raise ValueError("One of the selected channels is unavailable. Reopen the editor")
            return catalog.save(draft)

        return await self.change(guild, apply)

    async def resolve(self, ctx, reference):
        rule = self.catalog(ctx.guild).resolve(reference)
        if rule is None:
            await ctx.send("Trigger not found", allowed_mentions=QUIET)
        return rule

    async def open_editor(self, ctx, draft):
        if not isinstance(ctx.channel, discord.TextChannel):
            await ctx.send("Open the editor in a server text channel", allowed_mentions=QUIET)
            return
        thread = None
        try:
            thread = await ctx.channel.create_thread(
                name=f"Trigger editor · {draft.name or 'New trigger'}"[:100],
                type=discord.ChannelType.public_thread,
            )
            editor = Editor(self, ctx.author.id, thread, draft)
            editor.message = await thread.send(
                embed=rule_embed(ctx.guild, draft), view=editor, allowed_mentions=QUIET
            )
        except discord.HTTPException:
            await ctx.send(
                "Could not open the editor. Check my thread permissions", allowed_mentions=QUIET
            )
            if thread is not None:
                try:
                    await thread.edit(locked=True, archived=True)
                except discord.HTTPException as error:
                    self.support.schedule_error(
                        source="MessageTriggers",
                        action="close incomplete trigger editor",
                        guild_id=ctx.guild.id,
                        error=error,
                    )
            return
        self.editors.add(editor)
        editor.start_deadline()
        await ctx.send(f"Editor opened in {thread.mention}", allowed_mentions=QUIET)

    @trigger.command(name="create", help="Create a message trigger")
    async def create(self, ctx: commands.Context):
        await self.open_editor(ctx, Rule())

    @trigger.command(name="edit", help="Edit a trigger by name or ID (for example id:42)")
    async def edit(self, ctx: commands.Context, reference: str):
        if rule := await self.resolve(ctx, reference):
            await self.open_editor(ctx, rule)

    @trigger.command(name="show", help="Show a saved trigger by name or ID (for example id:42)")
    async def show(self, ctx: commands.Context, reference: str):
        if rule := await self.resolve(ctx, reference):
            await listing(
                ctx,
                [
                    f"{rule.name} (id:{rule.id})",
                    f"State: {'Enabled' if rule.enabled else 'Disabled'}",
                    f"Phrase: {rule.phrase}",
                    f"Response: {rule.response}",
                    f"Channel whitelist: {channel_list(ctx.guild, rule.channels)}",
                ],
            )

    @trigger.command(
        name="delete", help="Confirm removal of a trigger by name or ID (for example id:42)"
    )
    async def remove(self, ctx: commands.Context, reference: str):
        if rule := await self.resolve(ctx, reference):
            prompt = DeletePrompt(self, ctx.author.id, rule)
            prompt.message = await ctx.send(
                f"Delete `{rule.name}` (id:{rule.id})?",
                allowed_mentions=QUIET,
                view=prompt,
            )

    @trigger.command(name="list", help="List all triggers on this server")
    async def list_rules(self, ctx: commands.Context):
        lines = []
        for rule in sorted(self.catalog(ctx.guild).rules.values(), key=lambda r: r.name):
            scope = channel_list(ctx.guild, rule.channels) if rule.channels else "Server-wide"
            state = "Enabled" if rule.enabled else "Disabled"
            lines.append(f"`{rule.name}` (id:{rule.id}) · {scope} · {state}")
        await listing(ctx, lines or ["No triggers configured"])

    @trigger.command(
        name="status",
        help="Show server trigger settings and check bot access in this channel",
    )
    async def status(self, ctx: commands.Context):
        catalog = self.catalog(ctx.guild)
        permissions = ctx.channel.permissions_for(ctx.me)
        lines = [
            f"Triggers: {len(catalog.rules)}",
            *filter_lines(ctx.guild, catalog),
            *cooldown_lines(catalog),
        ]
        if not available(self.bot, "message_content"):
            lines.append("Message Content is unavailable")
        if not permissions.view_channel or not permissions.send_messages:
            lines.append("I need View Channel and Send Messages here")
        await listing(ctx, lines)

    @trigger.command(
        name="global-filter",
        help="Show the server channel filter or add or remove a channel",
        usage="[<whitelist|blacklist> <add|remove> <channel_id>]",
        ignore_extra=False,
    )
    async def change_filter(
        self,
        ctx: commands.Context,
        mode: str | None = commands.parameter(
            default=None, converter=Literal["whitelist", "blacklist"]
        ),
        action: str | None = commands.parameter(default=None, converter=Literal["add", "remove"]),
        channel_id: str | None = None,
    ):
        guild = ctx.guild
        if mode is None:
            await listing(ctx, filter_lines(guild, self.catalog(guild)))
            return
        if action is None or channel_id is None:
            await ctx.send_help()
            return
        if not channel_id.isascii() or not channel_id.isdecimal() or len(channel_id) > ID_DIGITS:
            await ctx.send("Enter a numeric channel ID", allowed_mentions=QUIET)
            return
        target = int(channel_id)
        if action == "add" and not isinstance(guild.get_channel(target), discord.TextChannel):
            await ctx.send("Choose a text channel on this server", allowed_mentions=QUIET)
            return
        try:
            await self.change(guild, lambda c: c.change_filter(mode, target, add=action == "add"))
        except ValueError as error:
            await ctx.send(str(error), allowed_mentions=QUIET)
            return
        await ctx.send("Server channel filter saved", allowed_mentions=QUIET)

    @trigger.command(
        name="cooldown",
        usage="[<any_reply> <same_trigger>]",
        ignore_extra=False,
        help=(
            "Show or set reply cooldowns for all triggers on this server\n\n"
            "any_reply: seconds between any trigger replies in the same channel\n"
            "same_trigger: seconds before the same trigger can reply again in that channel\n"
            "Use 0 to disable either cooldown or up to 86400 seconds"
        ),
    )
    async def set_cooldowns(
        self,
        ctx: commands.Context,
        any_reply: int | None = commands.parameter(
            default=None, converter=commands.Range[int, 0, MAX_SECONDS]
        ),
        same_trigger: int | None = commands.parameter(
            default=None, converter=commands.Range[int, 0, MAX_SECONDS]
        ),
    ):
        if any_reply is None:
            await listing(ctx, cooldown_lines(self.catalog(ctx.guild)))
            return
        if same_trigger is None:
            await ctx.send_help()
            return
        await self.change(ctx.guild, lambda c: c.set_cooldowns(any_reply, same_trigger))
        await ctx.send(
            f"Cooldowns saved · Any reply: {any_reply} s · Same trigger: {same_trigger} s",
            allowed_mentions=QUIET,
        )

    @set_cooldowns.error
    async def cooldown_input_error(self, ctx, error):
        if isinstance(error, commands.BadArgument):
            await ctx.send(COOLDOWN_ERROR, allowed_mentions=QUIET)
        else:
            await ctx.bot.on_command_error(ctx, error, unhandled_by_cog=True)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        guild = channel.guild
        self.send_locks.pop(channel.id, None)
        for key in [key for key in self.last_sent if key[:2] == (guild.id, channel.id)]:
            del self.last_sent[key]
        if guild.id not in self.catalogs:
            return
        catalog = self.catalog(guild)
        if channel.id not in catalog.blacklist and not any(
            channel.id in r.channels for r in catalog.rules.values()
        ):
            return
        disabled = await self.change(guild, lambda c: c.forget_channel(channel.id))
        for rule in disabled:
            await self.support.send_configured_log(
                guild,
                "moderation_log_channel",
                f"Trigger `{rule.name}` (id:{rule.id}) was disabled because the last channel on its whitelist was deleted",
                require_private=True,
            )

    @commands.Cog.listener()
    async def on_guild_remove(self, guild):
        async with self.write_locks[guild.id]:
            await self.config.guild(guild).clear()
            self.catalogs.pop(guild.id, None)
            for key in [key for key in self.last_sent if key[0] == guild.id]:
                del self.last_sent[key]

    @commands.Cog.listener()
    async def on_message(self, message):
        # Honeypot calls respond after completing its local admission checks when loaded
        if (
            message.guild
            and self.has_rules(message.guild.id)
            and self.bot.get_cog("Honeypot") is None
        ):
            await self.respond(message)

    async def respond(self, message):
        guild = message.guild
        channel = message.channel
        if (
            not isinstance(channel, discord.TextChannel)
            or message.author.bot
            or message.webhook_id is not None
            or message.type not in (discord.MessageType.default, discord.MessageType.reply)
            or not available(self.bot, "message_content")
            or not message.content
        ):
            return
        if (
            await self.bot.cog_disabled_in_guild(self, guild)
            or not await self.bot.allowed_by_whitelist_blacklist(message.author)
            or not await self.bot.ignored_channel_or_guild(message)
            or message.content.startswith(tuple(await self.bot.get_valid_prefixes(guild)))
        ):
            return
        async with self.send_locks[channel.id]:
            moderation = self.bot.get_cog("NHModeration")
            if moderation and moderation.blocks_trigger(message):
                return
            catalog = self.catalog(guild)
            winner = catalog.winner(channel.id, message.content)
            if not winner:
                return
            now = monotonic()
            shared_key = (guild.id, channel.id, 0)
            rule_key = (guild.id, channel.id, winner.id)
            if (
                now - self.last_sent.get(shared_key, float("-inf")) < catalog.any_reply
                or now - self.last_sent.get(rule_key, float("-inf")) < catalog.same_trigger
            ):
                return
            try:
                await channel.send(winner.response, allowed_mentions=QUIET)
            except discord.HTTPException:
                return
            self.last_sent[shared_key] = self.last_sent[rule_key] = monotonic()
