"""Shared operational destinations and technical error reporting."""

from __future__ import annotations

import asyncio
import logging

import discord
from redbot.core import Config, commands
from redbot.core.data_manager import cog_data_path

from NHCogs.approved_guilds import is_approved
from NHCogs.command_reply import send_private_reply, send_reply
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as discord_text
from NHCogs.messages import message_doc

from . import bot_activity, loop_lag
from .command_feedback import respond_to_command_error
from .command_overview import channel_is_private, public_usage, send_group_overview
from .gateway_capabilities import (
    GRANT_FLAGS,
    available,
    update_grants,
)
from .operational_errors import OperationalErrorReporter, OperationalFailure
from .settings_store import SettingsStore
from .storage import close_sqlite_async

log = logging.getLogger("red.NHCogs.NHMisc")
NHMISC_CONFIG_IDENTIFIER = 8597423150612235807
ERROR_CONFIG_IDENTIFIER = 8597423150612235808
USER_MENTION_OR_ID = discord_text("shared.operational_support.invalid_user")
GATEWAY_GRANT_REFRESH_SECONDS = 30


def stored_user_id(value: str) -> int:
    """Return a user id from a mention or a digits-only token."""
    token = value.strip()
    if token.startswith("<@") and token.endswith(">"):
        token = token[2:-1]
        if token.startswith("!"):
            token = token[1:]
    if not token.isdigit():
        raise commands.UserFeedbackCheckFailure(USER_MENTION_OR_ID)
    return int(token)


class OperationalSupport(commands.Cog):
    __doc__ = discord_text("shared.operational_support.description")

    def __init__(self, bot):
        self.bot = bot
        self.settings_store = SettingsStore(cog_data_path(raw_name="NHCogs"))
        # Keep the persisted NHMisc identity even when NHMisc cannot load.
        self._legacy_log_config = Config.get_conf(
            None,
            identifier=NHMISC_CONFIG_IDENTIFIER,
            cog_name="NHMisc",
            force_registration=True,
        )
        self._legacy_log_config.register_guild(
            voice_log_channel=None,
            alert_channel=None,
            moderation_log_channel=None,
        )
        self.log_config = self.settings_store.namespace(
            "NHMisc",
            guild_defaults={
                "voice_log_channel": None,
                "alert_channel": None,
                "moderation_log_channel": None,
            },
        )
        self._legacy_error_config = Config.get_conf(
            None,
            identifier=ERROR_CONFIG_IDENTIFIER,
            cog_name="OperationalSupport",
            force_registration=True,
        )
        self._legacy_error_config.register_guild(error_channel=None, error_maintainer_id=None)
        self._legacy_error_config.register_global(loop_lag_until=None)
        self.config = self.settings_store.namespace(
            "OperationalSupport",
            global_defaults={
                "loop_lag_until": None,
                "error_destination": None,
                "error_maintainer_id": None,
                "githubtickets_guild_id": None,
            },
            guild_defaults={"error_channel": None, "error_maintainer_id": None},
        )
        self._report_tasks: set[asyncio.Task] = set()
        self._membership_changes = asyncio.Lock()
        self._activity_task: asyncio.Task | None = None
        self._gateway_task: asyncio.Task | None = None
        self._gateway_states: dict[str, bool] = {}
        self.operational_errors = OperationalErrorReporter(
            bot,
            self.config,
            cog_data_path(raw_name="NHMisc") / "operational_errors.sqlite",
            logger=log,
        )

    async def cog_load(self) -> None:
        self.settings_store.open()
        self.operational_errors.open()
        await self.settings_store.initialize()
        await self.config.migrate_from_red_config(self._legacy_error_config)
        await self.log_config.migrate_from_red_config(self._legacy_log_config)
        await self.operational_errors.initialize()
        await loop_lag.resume(self.bot, self.config)
        if callable(getattr(self.bot, "wait_until_red_ready", None)):
            self._activity_task = asyncio.create_task(bot_activity.track(self.bot, self.config))
        if callable(getattr(self.bot, "application_info", None)):
            self._gateway_task = asyncio.create_task(self._watch_gateway_grants())

    async def cog_unload(self) -> None:
        try:
            await self._stop_reporting()
        finally:
            await close_sqlite_async(self._close_stores)

    def _close_stores(self) -> None:
        self.operational_errors.close()
        self.settings_store.close()

    async def _stop_reporting(self) -> None:
        loop_lag.pause()
        if self._activity_task is not None:
            self._activity_task.cancel()
            await asyncio.gather(self._activity_task, return_exceptions=True)
            self._activity_task = None
            if self.bot.uptime is not None:
                await bot_activity.record(self.bot, self.config)
        if self._gateway_task is not None:
            self._gateway_task.cancel()
            await asyncio.gather(self._gateway_task, return_exceptions=True)
            self._gateway_task = None
        if self._report_tasks:
            await asyncio.gather(*tuple(self._report_tasks), return_exceptions=True)

    async def _refresh_gateway_grants(self) -> None:
        application = await for_bot(self.bot).run(Priority.BACKGROUND, self.bot.application_info)
        flags = getattr(application, "flags", None)
        if flags is None:
            return
        update_grants(self.bot, flags)
        current = {key: available(self.bot, key) for key in GRANT_FLAGS}
        for key, enabled in current.items():
            if self._gateway_states.get(key) == enabled:
                continue
            if enabled:
                log.info("Gateway %s data available. Deferred workers may resume", key)
            else:
                log.warning("Gateway %s data unavailable. Dependent work remains pending", key)
        self._gateway_states = current

    async def _watch_gateway_grants(self) -> None:
        wait_until_ready = getattr(self.bot, "wait_until_ready", None)
        if callable(wait_until_ready):
            await wait_until_ready()
        while True:
            try:
                await self._refresh_gateway_grants()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("Could not refresh Gateway approval flags", exc_info=True)
            await asyncio.sleep(GATEWAY_GRANT_REFRESH_SECONDS)

    async def report_global_error(self, *, source: str, action: str, error: BaseException) -> None:
        """Report a process-wide failure once at the owner-selected destination."""
        try:
            destination = await self.config.error_destination()
        except Exception:
            log.exception("Could not read the technical error destination")
            return
        if destination and is_approved(destination["guild_id"]):
            await self.report_operational_error(
                guild_id=destination["guild_id"], source=source, action=action, error=error, bot_wide=True
            )

    def schedule_error(
        self, *, source: str, action: str, error: BaseException, guild_id: int | None = None
    ) -> None:
        task: asyncio.Task
        if guild_id is None:
            task = asyncio.create_task(
                self.report_global_error(source=source, action=action, error=error)
            )
        else:
            task = asyncio.create_task(
                self.report_operational_error(
                    guild_id=guild_id, source=source, action=action, error=error
                )
            )
        self._report_tasks.add(task)
        task.add_done_callback(self._report_tasks.discard)

    async def send_technical_alert(self, guild_id: int, content: str) -> None:
        try:
            await self.operational_errors.send_alert(guild_id, content)
        except Exception:
            log.exception("Could not publish operational alert for guild %s", guild_id)

    async def send_error_notice(
        self,
        guild_id: int,
        content: str,
        *,
        ping: bool = False,
        channel: discord.abc.Messageable | None = None,
        failure_action: str = "publish error-channel notice",
    ) -> discord.Message | None:
        """Post to the shared error channel without turning a quiet notice into a ping.

        A failed must-ping notice is persisted as an operational error and is not
        re-raised. A quiet notice that cannot be delivered stays quiet.
        """
        departed = self.operational_errors.departure_check(guild_id)
        try:
            message = await self.operational_errors.send_alert(
                guild_id, content, ping=ping, channel=channel
            )
        except Exception as error:
            log.exception("Could not publish error-channel notice for guild %s", guild_id)
            failure = error
        else:
            if message is not None:
                return message
            failure = RuntimeError("Could not publish the error-channel notice")

        if ping and not departed():
            await self.report_operational_error(
                guild_id=guild_id,
                source="NHMisc",
                action=failure_action,
                error=failure,
                channel_id=getattr(channel, "id", None),
            )
        return None

    async def handle_command_error(self, ctx, error, *, source: str) -> None:
        async def report(original: BaseException) -> None:
            command = getattr(ctx, "command", None)
            await self.report_operational_error(
                guild_id=ctx.guild.id,
                source=source,
                action=getattr(command, "qualified_name", None) or "unknown command",
                error=original,
                channel_id=getattr(getattr(ctx, "channel", None), "id", None),
                message_id=getattr(getattr(ctx, "message", None), "id", None),
            )

        await respond_to_command_error(ctx, error, report=report)

    async def cog_command_error(self, ctx, error) -> None:
        await self.handle_command_error(ctx, error, source="NHCogs")

    @commands.group(name="nhcogs", invoke_without_command=True)
    @commands.guild_only()
    @commands.is_owner()
    @message_doc("shared.operational_support.help.nhcogs")
    async def nhcogs(self, ctx: commands.Context) -> None:
        await send_group_overview(ctx, title=discord_text("shared.operational_support.title"))

    async def _owner_reply(self, ctx, *args, **kwargs):
        async def check_owner(member):
            if not await ctx.bot.is_owner(member):
                raise commands.UserFeedbackCheckFailure(discord_text("shared.command_feedback.denied"))

        await send_private_reply(ctx, *args, check_member=check_owner, **kwargs)

    @nhcogs.command(name="githubtickets", usage=discord_text("shared.operational_support.usage.githubtickets"))
    @commands.is_owner()
    @message_doc("shared.operational_support.help.githubtickets")
    async def githubtickets_server(self, ctx: commands.Context, selection: str | None = None) -> None:
        self._require_private_configuration(ctx)
        if selection is not None:
            word = selection.casefold()
            if word == "here":
                await self.config.githubtickets_guild_id.set(ctx.guild.id)
            elif word == "clear":
                await self.config.githubtickets_guild_id.clear()
            else:
                raise commands.UserFeedbackCheckFailure(
                    discord_text("shared.operational_support.githubtickets_usage", prefix=ctx.clean_prefix)
                )
        guild_id = await self.config.githubtickets_guild_id()
        guild = ctx.bot.get_guild(guild_id) if guild_id is not None else None
        name = discord_text("shared.operational_support.unset")
        if guild_id is not None:
            name = guild.name if guild else discord_text("shared.operational_support.unavailable")
        await self._owner_reply(
            ctx,
            discord_text("shared.operational_support.githubtickets_selection", server=name, prefix=ctx.clean_prefix),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @nhcogs.command(name="lag", usage=discord_text("shared.operational_support.usage.lag"))
    @commands.is_owner()
    @message_doc("shared.operational_support.help.lag")
    async def lag(self, ctx: commands.Context, state: str | None = None) -> None:
        self._require_private_configuration(ctx)
        if state is None:
            await self._owner_reply(ctx, loop_lag.summary_text())
            return
        word = state.strip().lower()
        if word == "on":
            deadline = await loop_lag.enable(self.bot, self.config)
            await self._owner_reply(
                ctx, discord_text("shared.loop_lag.enabled", deadline=loop_lag.format_deadline(deadline))
            )
            return
        if word == "off":
            await loop_lag.disable(self.config)
            await self._owner_reply(ctx, loop_lag.summary_text())
            return
        raise commands.UserFeedbackCheckFailure(discord_text("shared.operational_support.lag_usage"))

    @nhcogs.group(name="errors", invoke_without_command=True)
    @commands.is_owner()
    @message_doc("shared.operational_support.help.errors")
    async def errors(self, ctx: commands.Context) -> None:
        await send_group_overview(
            ctx,
            lambda: self._show_error_configuration(ctx),
            title=discord_text("shared.operational_support.errors"),
        )

    async def _show_error_configuration(self, ctx: commands.Context, *, field: str | None = None) -> None:
        destination = await self.config.error_destination()
        embed = discord.Embed(title=discord_text("shared.operational_support.reporting"))
        if field in (None, "channel"):
            channel = self.operational_errors.resolve_destination(destination)
            if channel is None:
                channel_value = (
                    discord_text("shared.operational_support.unavailable")
                    if destination else discord_text("shared.operational_support.unset")
                )
            else:
                channel_value = discord_text(
                    "shared.operational_support.destination", server=channel.guild.name, channel=channel.name
                )
            embed.add_field(
                name=discord_text("shared.operational_support.channel"),
                value=channel_value,
                inline=False,
            )
        if field in (None, "maintainer"):
            maintainer_id = await self.config.error_maintainer_id()
            member = ctx.guild.get_member(maintainer_id) if maintainer_id is not None else None
            if member is not None:
                maintainer_value = member.display_name
            elif maintainer_id is not None:
                maintainer_value = f"<@{maintainer_id}>"
            else:
                maintainer_value = discord_text("shared.operational_support.unset")
            embed.add_field(
                name=discord_text("shared.operational_support.maintainer"),
                value=maintainer_value,
                inline=False,
            )
        if field is not None:
            embed.add_field(
                name=discord_text("shared.operational_support.change_setting"),
                value=discord_text(
                    "shared.operational_support.invocation",
                    prefix=ctx.clean_prefix,
                    command=ctx.command.qualified_name,
                    usage=public_usage(ctx.command),
                ),
                inline=False,
            )
        await self._owner_reply(ctx, embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @staticmethod
    def _require_private_configuration(ctx: commands.Context) -> None:
        if not channel_is_private(ctx.guild, ctx.channel):
            raise commands.UserFeedbackCheckFailure(
                discord_text("shared.operational_support.private_only")
            )

    @errors.group(
        name="channel",
        invoke_without_command=True,
        usage=discord_text("shared.operational_support.usage.channel"),
    )
    @commands.is_owner()
    @message_doc("shared.operational_support.help.error_channel")
    async def error_channel(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | str | None = None,
    ) -> None:
        if channel is None:
            await self._show_nullable_setting(ctx, field="channel")
            return
        if isinstance(channel, str):
            self._require_clear_word(channel, noun="channel")
            await self._clear_error_channel(ctx)
            return
        await self._set_error_channel(ctx, channel)

    @error_channel.command(name="set", hidden=True)
    @commands.is_owner()
    @message_doc("shared.operational_support.help.error_channel_set")
    async def error_channel_set(
        self, ctx: commands.Context, channel: discord.TextChannel
    ) -> None:
        await self._set_error_channel(ctx, channel)

    @errors.group(
        name="maintainer",
        invoke_without_command=True,
        usage=discord_text("shared.operational_support.usage.maintainer"),
    )
    @commands.is_owner()
    @message_doc("shared.operational_support.help.error_maintainer")
    async def error_maintainer(
        self,
        ctx: commands.Context,
        member: str | None = None,
    ) -> None:
        if member is None:
            await self._show_nullable_setting(ctx, field="maintainer")
            return
        await self._store_or_clear_maintainer(ctx, member)

    @error_maintainer.command(name="set", hidden=True)
    @commands.is_owner()
    @message_doc("shared.operational_support.help.error_maintainer_set")
    async def error_maintainer_set(self, ctx: commands.Context, member: str) -> None:
        await self._store_or_clear_maintainer(ctx, member)

    async def _show_nullable_setting(self, ctx: commands.Context, *, field: str) -> None:
        if not channel_is_private(ctx.guild, ctx.channel):
            await send_reply(ctx,
                discord_text("shared.operational_support.private_only"),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await self._show_error_configuration(ctx, field=field)

    @staticmethod
    def _require_clear_word(value: str, *, noun: str) -> None:
        if value.casefold() != "clear":
            raise commands.UserFeedbackCheckFailure(
                discord_text("shared.operational_support.clear_usage", noun=noun)
            )

    async def _set_error_channel(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        self._require_private_configuration(ctx)
        if channel.guild.id != ctx.guild.id or not channel_is_private(ctx.guild, channel):
            raise commands.UserFeedbackCheckFailure(
                discord_text("shared.operational_support.private_channel_required")
            )
        missing = self.missing_log_permissions(ctx.guild, channel, require_attach_files=True)
        if missing is not None:
            raise commands.UserFeedbackCheckFailure(missing)
        async with self._membership_changes:
            if self.bot.get_guild(ctx.guild.id) is not ctx.guild:
                raise commands.UserFeedbackCheckFailure(discord_text("shared.command_feedback.denied"))
            await self.config.error_destination.set({"guild_id": ctx.guild.id, "channel_id": channel.id})
        await send_reply(ctx,
            discord_text("shared.operational_support.channel_updated"),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _clear_error_channel(self, ctx: commands.Context) -> None:
        self._require_private_configuration(ctx)
        await self.config.error_destination.clear()
        await send_reply(ctx,
            discord_text("shared.operational_support.channel_cleared"),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _store_or_clear_maintainer(self, ctx: commands.Context, member: str) -> None:
        if member.strip().casefold() == "clear":
            await self._clear_error_maintainer(ctx)
            return
        await self._set_error_maintainer(ctx, stored_user_id(member))

    async def _set_error_maintainer(self, ctx: commands.Context, user_id: int) -> None:
        self._require_private_configuration(ctx)
        await self.config.error_maintainer_id.set(user_id)
        await send_reply(ctx,
            discord_text("shared.operational_support.maintainer_updated"),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _clear_error_maintainer(self, ctx: commands.Context) -> None:
        self._require_private_configuration(ctx)
        await self.config.error_maintainer_id.clear()
        await send_reply(ctx,
            discord_text("shared.operational_support.maintainer_cleared"),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        # A quick rejoin must not enable writes before the previous delete settles
        async with self._membership_changes:
            self.operational_errors.allow_guild(guild.id)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        async with self._membership_changes:
            await self.operational_errors.delete_guild(guild.id)
            destination = await self.config.error_destination()
            if destination and destination["guild_id"] == guild.id:
                await self.config.error_destination.clear()
            await self.config.guild(guild).clear()
            stored = self._legacy_error_config.guild(guild)
            await stored.error_channel.clear()
            await stored.error_maintainer_id.clear()

    async def red_delete_data_for_user(self, *, requester, user_id: int) -> None:
        if await self.config.error_maintainer_id() == user_id:
            await self.config.error_maintainer_id.clear()
        for guild_id, guild_data in (await self.config.all_guilds()).items():
            if guild_data.get("error_maintainer_id") == user_id:
                await self.config.guild_from_id(guild_id).error_maintainer_id.clear()
        for guild_id, guild_data in (await self._legacy_error_config.all_guilds()).items():
            if guild_data.get("error_maintainer_id") == user_id:
                await self._legacy_error_config.guild_from_id(guild_id).error_maintainer_id.clear()

    async def report_operational_error(
        self,
        *,
        guild_id: int,
        source: str,
        action: str,
        error: BaseException,
        channel_id: int | None = None,
        thread_id: int | None = None,
        message_id: int | None = None,
        publish: bool = True,
        bot_wide: bool = False,
    ) -> OperationalFailure | None:
        try:
            return await self.operational_errors.report(
                publish=publish,
                bot_wide=bot_wide,
                guild_id=guild_id,
                source=source,
                action=action,
                error=error,
                channel_id=channel_id,
                thread_id=thread_id,
                message_id=message_id,
            )
        except Exception:
            log.exception(
                "Failed to persist NH operational error for guild %s",
                guild_id,
            )
            return None

    def get_log_channel(
        self, guild: discord.Guild, channel_id: int | None
    ) -> discord.TextChannel | None:
        if channel_id is None:
            return None

        channel = guild.get_channel(channel_id) or self.bot.get_channel(channel_id)
        if isinstance(channel, discord.TextChannel):
            return channel
        return None

    def missing_log_permissions(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel,
        *,
        require_attach_files: bool = False,
    ) -> str | None:
        me = guild.me
        permissions = channel.permissions_for(me)
        if not permissions.view_channel:
            return discord_text("shared.operational_support.view_permission", channel=channel.mention)
        if not permissions.send_messages:
            return discord_text("shared.operational_support.send_permission", channel=channel.mention)
        if require_attach_files and not permissions.attach_files:
            return discord_text("shared.operational_support.attach_permission", channel=channel.mention)
        return None

    async def require_private_log_channel(
        self,
        guild: discord.Guild,
        config_key: str,
        label: str,
    ) -> discord.TextChannel:
        config_value = getattr(self.log_config.guild(guild), config_key)
        return self._require_private_channel(guild, await config_value(), label)

    def _require_private_channel(self, guild, channel_id, label):
        channel = self.get_log_channel(
            guild,
            channel_id,
        )
        if channel is None:
            raise commands.UserFeedbackCheckFailure(
                discord_text("shared.operational_support.missing_channel", label=label)
            )
        if channel.permissions_for(guild.default_role).view_channel:
            raise commands.UserFeedbackCheckFailure(
                discord_text("shared.operational_support.visible_channel", label=label)
            )
        if self.missing_log_permissions(guild, channel) is not None:
            raise commands.UserFeedbackCheckFailure(
                discord_text("shared.operational_support.cannot_send", label=label)
            )
        return channel

    async def private_error_channel(self) -> discord.TextChannel | None:
        return self.operational_errors.resolve_destination(await self.config.error_destination())

    async def require_private_error_channel(self, guild: discord.Guild) -> discord.TextChannel:
        """Require a private error channel local to a guild-bound operation."""
        destination = await self.config.error_destination()
        return self._require_private_channel(
            guild,
            destination["channel_id"] if destination and destination["guild_id"] == guild.id else None,
            discord_text("shared.operational_support.error_channel_label"),
        )

    async def send_configured_log(
        self,
        guild: discord.Guild,
        config_key: str,
        content: str,
        *,
        priority: Priority = Priority.BACKGROUND,
        ping_user: discord.abc.Snowflake | None = None,
        require_private: bool = False,
        log_failure: bool = True,
    ) -> bool:
        """Send to a configured guild log destination."""
        return await self.send_configured_log_message(
            guild, config_key, content, priority=priority, ping_user=ping_user,
            require_private=require_private, log_failure=log_failure,
        ) is not None

    async def send_configured_log_message(
        self,
        guild: discord.Guild,
        config_key: str,
        content: str,
        *,
        priority: Priority = Priority.BACKGROUND,
        ping_user: discord.abc.Snowflake | None = None,
        require_private: bool = False,
        log_failure: bool = True,
    ) -> discord.Message | None:
        """Send a configured log and retain its message for later updates."""
        config_value = getattr(self.log_config.guild(guild), config_key)
        channel = self.get_log_channel(guild, await config_value())
        if channel is None:
            log.warning(
                "Could not send NHMisc log for guild %s because %s is not configured",
                guild.id,
                config_key,
            )
            return None
        if require_private and channel.permissions_for(guild.default_role).view_channel:
            log.warning(
                "Could not send NHMisc log for guild %s because %s is public",
                guild.id,
                config_key,
            )
            return None

        allowed_mentions = (
            discord.AllowedMentions(
                everyone=False,
                users=[ping_user],
                roles=False,
                replied_user=False,
            )
            if ping_user is not None
            else None
        )
        async def publish():
            if await config_value() != channel.id:
                return None
            live = self.get_log_channel(guild, channel.id)
            if live is None or (require_private and live.permissions_for(guild.default_role).view_channel):
                return None
            return await live.send(content, allowed_mentions=allowed_mentions or discord.AllowedMentions.none())

        return await self._send_log_request(channel, priority, publish, log_failure)

    async def send_moderation_log(
        self,
        guild: discord.Guild,
        content: str,
        *,
        log_failure: bool = True,
    ) -> bool:
        """Send to the configured moderator action channel without mentions."""
        return await self.send_configured_log(
            guild,
            "moderation_log_channel",
            content,
            require_private=True,
            log_failure=log_failure,
        )

    async def send_log_message(
        self,
        channel: discord.TextChannel,
        content: str,
        *,
        allowed_mentions: discord.AllowedMentions | None = None,
        log_failure: bool = True,
    ) -> discord.Message | None:
        async def publish():
            return await channel.send(content, allowed_mentions=allowed_mentions or discord.AllowedMentions.none())

        return await self._send_log_request(channel, Priority.BACKGROUND, publish, log_failure)

    async def _send_log_request(self, channel, priority, publish, log_failure):
        try:
            return await for_bot(self.bot).run_message(priority, channel.id, publish)
        except discord.HTTPException as error:
            if log_failure:
                log.exception("Failed to send voice log message to channel %s", channel.id)
                await self.report_operational_error(
                    guild_id=channel.guild.id,
                    source="NHMisc",
                    action="send configured log",
                    error=error,
                    channel_id=channel.id,
                )
        return None


async def ensure_operational_support(bot) -> OperationalSupport:
    support = bot.get_cog("OperationalSupport")
    if support is None:
        support = OperationalSupport(bot)
        await bot.add_cog(support)
    return support
