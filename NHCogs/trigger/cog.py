"""Moderator-managed replies to ordinary guild messages."""

import asyncio
import io
from collections import defaultdict
from time import monotonic

import discord
from redbot.core import Config, commands
from redbot.core.data_manager import cog_data_path

from NHCogs.command_reply import INTERACTIVE_VIEW_TIMEOUT_SECONDS, send_reply
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as msg
from NHCogs.messages import message_doc

from ..command_feedback import respond_to_command_error
from ..command_overview import send_group_overview
from ..editor_threads import open_editor_thread
from ..gateway_capabilities import available
from ..settings_store import resolve_settings_store
from .editor import QUIET, Editor, channel_list, notice
from .rules import COOLDOWN_ERROR, MAX_SECONDS, Catalog, Rule

DISCORD_TEXT_LIMIT = 2000
COOLDOWN_ARGUMENTS = msg("trigger.usage.cooldown")
COOLDOWN_READ_HELP = msg("trigger.cog.cooldown_read_brief")
COOLDOWN_WRITE_HELP = msg("trigger.cog.cooldown_write_brief")


def filter_lines(guild, catalog, lists=("whitelist", "blacklist")):
    return [
        msg(
            "trigger.cog.server_channels",
            name=name,
            channel_list=channel_list(guild, getattr(catalog, name)),
        )
        for name in lists
    ]


def cooldown_lines(catalog):
    def interval(seconds):
        return (
            msg("trigger.cog.seconds", seconds=seconds)
            if seconds
            else msg("trigger.cog.cooldown_off")
        )

    return [
        msg("trigger.cog.any_cooldown", any_reply=interval(catalog.any_reply)),
        msg("trigger.cog.same_cooldown", same_trigger=interval(catalog.same_trigger)),
    ]


async def listing(ctx, lines):
    content = "\n".join(lines)
    if len(content) <= DISCORD_TEXT_LIMIT:
        await send_reply(ctx, content, allowed_mentions=QUIET)
    else:
        file = discord.File(io.BytesIO(content.encode()), filename="triggers.txt")
        await send_reply(ctx, file=file)


class DeletePrompt(discord.ui.View):
    def __init__(self, cog, owner, rule):
        super().__init__(timeout=INTERACTIVE_VIEW_TIMEOUT_SECONDS)
        self.cog = cog
        self.owner = owner
        self.rule = rule
        self.message = None

    async def on_timeout(self):
        if self.message:
            try:
                await for_bot(self.cog.bot).run(Priority.BACKGROUND, self.message.edit, content=msg("trigger.cog.deletion_cancelled"), view=None)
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
            await notice(interaction, msg("trigger.cog.not_requester"))
            return False
        return await self.cog.authorized(interaction)

    @discord.ui.button(label=msg("trigger.cog.delete"), style=discord.ButtonStyle.danger)
    async def confirm(self, interaction, button):
        if self.is_finished():
            await interaction.response.defer()
            return
        self.stop()
        try:
            await self.cog.change(interaction.guild, lambda catalog: catalog.delete(self.rule))
            result = msg("trigger.cog.deleted", name=self.rule.name)
        except ValueError as error:
            result = str(error)
        await interaction.response.edit_message(content=result, view=None, allowed_mentions=QUIET)

    @discord.ui.button(label=msg("trigger.cog.cancel"))
    async def cancel(self, interaction, button):
        if self.is_finished():
            await interaction.response.defer()
            return
        self.stop()
        await interaction.response.edit_message(
            content=msg("trigger.cog.deletion_cancelled"), view=None
        )


class MessageTriggers(commands.Cog):
    def __init__(self, bot, support):
        self.bot = bot
        self.support = support
        self._settings_store = resolve_settings_store(support, cog_data_path(raw_name="NHCogs"))
        self._legacy_config = Config.get_conf(self, identifier=872451390726111, force_registration=True)
        self._legacy_config.register_guild(catalog={})
        self.config = self._settings_store.namespace(
            "MessageTriggers",
            guild_defaults={"catalog": {}},
        )
        self.catalogs = {}
        self.write_locks = defaultdict(asyncio.Lock)
        self.send_locks = defaultdict(asyncio.Lock)
        self.last_sent = {}
        self.editors = set()

    async def cog_load(self):
        await self._settings_store.initialize()
        await self.config.migrate_from_red_config(self._legacy_config)
        for guild_id, data in (await self.config.all_guilds()).items():
            self.catalogs[guild_id] = Catalog.from_data(data["catalog"])

    async def cog_unload(self):
        await asyncio.gather(
            *(editor.finish(msg("trigger.cog.editor_closed")) for editor in tuple(self.editors)),
            return_exceptions=True,
        )

    async def access_error(self, guild, member):
        if (
            not guild
            or not isinstance(member, discord.Member)
            or not member.guild_permissions.manage_messages
        ):
            return msg("trigger.cog.missing_permission")
        if await self.bot.cog_disabled_in_guild(self, guild):
            return msg("trigger.cog.disabled_here")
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
    @message_doc("trigger.help.trigger")
    async def trigger(self, ctx: commands.Context):
        catalog = self.catalog(ctx.guild)
        enabled = sum(rule.enabled for rule in catalog.rules.values())
        filter_summary = msg("trigger.cog.filter_off")
        for mode, channels in (("whitelist", catalog.whitelist), ("blacklist", catalog.blacklist)):
            if channels:
                count = len(channels)
                filter_summary = msg(
                    "trigger.cog.filter_count",
                    mode=mode,
                    count=count,
                    unit=msg("trigger.cog.channel") if count == 1 else msg("trigger.cog.channels"),
                )
                break
        summary = "\n".join(
            [
                msg(
                    "trigger.cog.rule_counts",
                    enabled=enabled,
                    rules_count=len(catalog.rules) - enabled,
                ),
                msg("trigger.cog.server_filter", filter_summary=filter_summary),
                *cooldown_lines(catalog),
            ]
        )
        await send_group_overview(
            ctx, extra_fields=[(msg("trigger.cog.current_settings"), summary)]
        )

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
            current = catalog.rules.get(draft.id)
            keeping_disabled_scope = (
                current is not None
                and not current.enabled
                and not draft.enabled
                and draft.channels == current.channels
            )
            if not keeping_disabled_scope and any(
                not isinstance(guild.get_channel(item), discord.TextChannel)
                for item in draft.channels
            ):
                raise ValueError(msg("trigger.cog.selected_channel_unavailable"))
            return catalog.save(draft)

        return await self.change(guild, apply)

    async def resolve(self, ctx, reference):
        rule = self.catalog(ctx.guild).resolve(reference)
        if rule is None:
            await send_reply(ctx, msg("trigger.cog.not_found"), allowed_mentions=QUIET)
        return rule

    async def open_editor(self, ctx, draft):
        async def report_cleanup_error(thread, error):
            await self.support.report_operational_error(
                source="MessageTriggers",
                action="close incomplete trigger editor",
                guild_id=ctx.guild.id,
                thread_id=thread.id,
                error=error,
            )

        async with open_editor_thread(
            ctx, msg("trigger.cog.editor_title"), report_cleanup_error=report_cleanup_error
        ) as thread:
            editor = Editor(self, ctx.author.id, thread, draft)
            editor.message = await for_bot(self.bot).send_message(Priority.REPLY, thread,
                embed=editor.dashboard_embed(), view=editor, allowed_mentions=QUIET
            )
        self.editors.add(editor)
        editor.touch()

    @trigger.command(name="create", help=msg("trigger.cog.create_help"))
    async def create(self, ctx: commands.Context):
        await self.open_editor(ctx, Rule())

    @trigger.command(name="edit", help=msg("trigger.cog.edit_help"))
    async def edit(self, ctx: commands.Context, reference: str):
        if rule := await self.resolve(ctx, reference):
            await self.open_editor(ctx, rule)

    @trigger.command(name="show", help=msg("trigger.cog.show_help"))
    async def show(self, ctx: commands.Context, reference: str):
        if rule := await self.resolve(ctx, reference):
            await listing(
                ctx,
                [
                    msg("trigger.cog.rule_identifier", name=rule.name, id=rule.id),
                    msg(
                        "trigger.cog.state",
                        state=msg("trigger.cog.enabled")
                        if rule.enabled
                        else msg("trigger.cog.disabled"),
                    ),
                    msg("trigger.cog.phrase", phrase=rule.phrase),
                    msg("trigger.cog.response", response=rule.response),
                    msg(
                        "trigger.cog.channel_whitelist",
                        channel_list=channel_list(ctx.guild, rule.channels),
                    ),
                ],
            )

    @trigger.command(name="delete", help=msg("trigger.cog.delete_help"))
    async def remove(self, ctx: commands.Context, reference: str):
        if rule := await self.resolve(ctx, reference):
            prompt = DeletePrompt(self, ctx.author.id, rule)
            prompt.message = await send_reply(
                ctx, msg("trigger.cog.delete_prompt", name=rule.name, id=rule.id),
                allowed_mentions=QUIET,
                view=prompt,
            )

    @trigger.command(name="list", help=msg("trigger.cog.list_help"))
    async def list_rules(self, ctx: commands.Context):
        lines = []
        for rule in sorted(self.catalog(ctx.guild).rules.values(), key=lambda r: r.name):
            scope = (
                channel_list(ctx.guild, rule.channels)
                if rule.channels
                else msg("trigger.cog.server_wide")
            )
            state = msg("trigger.cog.enabled") if rule.enabled else msg("trigger.cog.disabled")
            lines.append(
                msg("trigger.cog.list_entry", name=rule.name, id=rule.id, scope=scope, state=state)
            )
        await listing(ctx, lines or [msg("trigger.cog.empty_list")])

    @trigger.command(
        name="status",
        help=msg("trigger.cog.status_help"),
    )
    async def status(self, ctx: commands.Context):
        catalog = self.catalog(ctx.guild)
        permissions = ctx.channel.permissions_for(ctx.me)
        lines = [
            msg("trigger.cog.rule_count", rules_count=len(catalog.rules)),
            *filter_lines(ctx.guild, catalog),
            *cooldown_lines(catalog),
        ]
        if not available(self.bot, "message_content"):
            lines.append(msg("trigger.cog.message_content_unavailable"))
        if not permissions.view_channel or not permissions.send_messages:
            lines.append(msg("trigger.cog.missing_channel_permissions"))
        await listing(ctx, lines)

    @trigger.group(name="global-filter", invoke_without_command=True, ignore_extra=False)
    @message_doc("trigger.help.global_filter")
    async def global_filter(self, ctx: commands.Context):
        await listing(ctx, filter_lines(ctx.guild, self.catalog(ctx.guild)))
        await send_group_overview(ctx)

    @global_filter.group(name="whitelist", invoke_without_command=True, ignore_extra=False)
    @message_doc("trigger.help.whitelist")
    async def whitelist(self, ctx: commands.Context):
        await listing(ctx, filter_lines(ctx.guild, self.catalog(ctx.guild), ("whitelist",)))
        await send_group_overview(ctx)

    @global_filter.group(name="blacklist", invoke_without_command=True, ignore_extra=False)
    @message_doc("trigger.help.blacklist")
    async def blacklist(self, ctx: commands.Context):
        await listing(ctx, filter_lines(ctx.guild, self.catalog(ctx.guild), ("blacklist",)))
        await send_group_overview(ctx)

    @whitelist.command(name="add", usage=msg("trigger.usage.channel"), ignore_extra=False)
    @message_doc("trigger.help.whitelist_add")
    async def whitelist_add(self, ctx: commands.Context, channel: discord.TextChannel):
        await self.change_filter(ctx, "whitelist", channel, add=True)

    @whitelist.command(name="remove", usage=msg("trigger.usage.channel"), ignore_extra=False)
    @message_doc("trigger.help.whitelist_remove")
    async def whitelist_remove(self, ctx: commands.Context, channel: discord.TextChannel | int):
        await self.change_filter(ctx, "whitelist", channel, add=False)

    @blacklist.command(name="add", usage=msg("trigger.usage.channel"), ignore_extra=False)
    @message_doc("trigger.help.blacklist_add")
    async def blacklist_add(self, ctx: commands.Context, channel: discord.TextChannel):
        await self.change_filter(ctx, "blacklist", channel, add=True)

    @blacklist.command(name="remove", usage=msg("trigger.usage.channel"), ignore_extra=False)
    @message_doc("trigger.help.blacklist_remove")
    async def blacklist_remove(self, ctx: commands.Context, channel: discord.TextChannel | int):
        await self.change_filter(ctx, "blacklist", channel, add=False)

    async def change_filter(self, ctx, mode, channel, *, add):
        if isinstance(channel, int):
            channel_id = channel
        else:
            if channel.guild.id != ctx.guild.id:
                raise commands.UserFeedbackCheckFailure(msg("trigger.cog.wrong_channel_type"))
            channel_id = channel.id
        try:
            await self.change(ctx.guild, lambda c: c.change_filter(mode, channel_id, add=add))
        except ValueError as error:
            raise commands.UserFeedbackCheckFailure(str(error)) from error
        await send_reply(ctx, msg("trigger.cog.filter_saved"), allowed_mentions=QUIET)

    @trigger.command(
        name="cooldown",
        usage=COOLDOWN_ARGUMENTS,
        brief=COOLDOWN_WRITE_HELP,
        extras={"read_help": COOLDOWN_READ_HELP},
        ignore_extra=False,
        help=(
            msg(
                "trigger.cog.cooldown_help",
                cooldown_read_help=COOLDOWN_READ_HELP,
                cooldown_arguments=COOLDOWN_ARGUMENTS,
                cooldown_write_help=COOLDOWN_WRITE_HELP,
            )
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
            await listing(
                ctx,
                [
                    *cooldown_lines(self.catalog(ctx.guild)),
                    msg(
                        "trigger.cog.invocation",
                        clean_prefix=ctx.clean_prefix,
                        qualified_name=ctx.command.qualified_name,
                        usage=ctx.command.usage,
                    ),
                ],
            )
            return
        if same_trigger is None:
            raise commands.MissingRequiredArgument(ctx.command.clean_params["same_trigger"])
        await self.change(ctx.guild, lambda c: c.set_cooldowns(any_reply, same_trigger))
        await send_reply(
            ctx, msg("trigger.cog.cooldown_saved", any_reply=any_reply, same_trigger=same_trigger),
            allowed_mentions=QUIET,
        )

    async def cog_command_error(self, ctx, error):
        if isinstance(error, commands.MissingRequiredArgument) and ctx.command is not self.set_cooldowns:
            await ctx.send_help(ctx.command)
            return
        if ctx.command is self.set_cooldowns and isinstance(error, commands.BadArgument):
            error = commands.UserFeedbackCheckFailure(COOLDOWN_ERROR)
        elif isinstance(
            error, (commands.ChannelNotFound, commands.BadUnionArgument)
        ) and ctx.command in (
            self.whitelist_add,
            self.whitelist_remove,
            self.blacklist_add,
            self.blacklist_remove,
        ):
            error = commands.UserFeedbackCheckFailure(msg("trigger.cog.unknown_channel"))

        async def report(original):
            await self.support.report_operational_error(
                guild_id=ctx.guild.id,
                source="MessageTriggers",
                action=ctx.command.qualified_name,
                channel_id=ctx.channel.id,
                message_id=ctx.message.id,
                error=original,
            )

        await respond_to_command_error(ctx, error, report=report)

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
                msg("trigger.cog.last_channel_removed", name=rule.name, id=rule.id),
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
            async def publish():
                if self.catalog(guild).winner(channel.id, message.content) != winner:
                    return
                moderation = self.bot.get_cog("NHModeration")
                if await self.bot.cog_disabled_in_guild(self, guild) or (moderation and moderation.blocks_trigger(message)):
                    return
                await channel.send(winner.response, allowed_mentions=QUIET)
                self.last_sent[shared_key] = self.last_sent[rule_key] = monotonic()

            try:
                await for_bot(self.bot).run_message(Priority.BACKGROUND, channel.id, publish)
            except discord.HTTPException:
                return
