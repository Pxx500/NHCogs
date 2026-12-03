"""Shared operational destinations and technical error reporting."""

from __future__ import annotations

import asyncio
import logging
import sys

import discord
from redbot.core import Config, commands
from redbot.core.data_manager import cog_data_path

from . import backup, loop_lag
from .command_feedback import respond_to_command_error
from .command_overview import channel_is_private, send_group_overview
from .gateway_capabilities import (
    GRANT_FLAGS,
    available,
    update_grants,
)
from .operational_errors import OperationalErrorReporter, OperationalFailure

log = logging.getLogger("red.NHCogs.NHMisc")
NHMISC_CONFIG_IDENTIFIER = 8597423150612235807
ERROR_CONFIG_IDENTIFIER = 8597423150612235808
USER_MENTION_OR_ID = "Provide a user mention or user ID"
GATEWAY_GRANT_REFRESH_SECONDS = 30
BACKUP_LIST_LIMIT = 20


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
    """Own shared log delivery and technical error configuration."""

    def __init__(self, bot):
        self.bot = bot
        # Keep the persisted NHMisc identity even when NHMisc cannot load.
        self.log_config = Config.get_conf(
            None,
            identifier=NHMISC_CONFIG_IDENTIFIER,
            cog_name="NHMisc",
            force_registration=True,
        )
        self.log_config.register_guild(
            voice_log_channel=None,
            alert_channel=None,
            moderation_log_channel=None,
        )
        self.config = Config.get_conf(
            None,
            identifier=ERROR_CONFIG_IDENTIFIER,
            cog_name="OperationalSupport",
            force_registration=True,
        )
        self.config.register_guild(error_channel=None, error_maintainer_id=None)
        self.config.register_global(loop_lag_until=None)
        self._report_tasks: set[asyncio.Task] = set()
        self._gateway_task: asyncio.Task | None = None
        self._gateway_states: dict[str, bool] = {}
        self._backup_lock = asyncio.Lock()
        self.operational_errors = OperationalErrorReporter(
            bot,
            self.config,
            cog_data_path(raw_name="NHMisc") / "operational_errors.sqlite",
            logger=log,
        )

    async def cog_load(self) -> None:
        await self.operational_errors.initialize()
        await loop_lag.resume(self.bot, self.config)
        if callable(getattr(self.bot, "application_info", None)):
            self._gateway_task = asyncio.create_task(self._watch_gateway_grants())

    async def cog_unload(self) -> None:
        loop_lag.pause()
        if self._gateway_task is not None:
            self._gateway_task.cancel()
            await asyncio.gather(self._gateway_task, return_exceptions=True)
            self._gateway_task = None
        if self._report_tasks:
            await asyncio.gather(*tuple(self._report_tasks), return_exceptions=True)

    async def _refresh_gateway_grants(self) -> None:
        application = await self.bot.application_info()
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
        """Report a suite-wide failure to its configured guild destinations."""
        try:
            configured_guilds = await self.config.all_guilds()
        except Exception:
            log.exception("Could not read technical error destinations")
            return
        for guild_id, settings in configured_guilds.items():
            if settings.get("error_channel") is not None:
                await self.report_operational_error(
                    guild_id=int(guild_id), source=source, action=action, error=error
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
        try:
            message = await self.operational_errors.send_alert(
                guild_id, content, ping=ping, channel=channel
            )
        except Exception as error:
            log.exception("Could not publish error-channel notice for guild %s", guild_id)
            if ping:
                await self.report_operational_error(
                    guild_id=guild_id,
                    source="NHMisc",
                    action=failure_action,
                    error=error,
                    channel_id=getattr(channel, "id", None),
                )
            return None
        if message is None and ping:
            await self.report_operational_error(
                guild_id=guild_id,
                source="NHMisc",
                action=failure_action,
                error=RuntimeError("Could not publish the error-channel notice"),
                channel_id=getattr(channel, "id", None),
            )
        return message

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
    @commands.has_permissions(manage_messages=True)
    async def nhcogs(self, ctx: commands.Context) -> None:
        """Configure shared NHCogs settings"""
        await send_group_overview(ctx, title="NHCogs")

    @nhcogs.command(name="lag", usage="[on|off]")
    async def lag(self, ctx: commands.Context, state: str | None = None) -> None:
        """Measure event-loop lag. See NHCogs/README.md."""
        self._require_private_configuration(ctx)
        if state is None:
            await ctx.send(loop_lag.summary_text())
            return
        word = state.strip().lower()
        if word == "on":
            deadline = await loop_lag.enable(self.bot, self.config)
            await ctx.send(
                f"Loop lag measurement is on until {loop_lag.format_deadline(deadline)}"
            )
            return
        if word == "off":
            await loop_lag.disable(self.config)
            await ctx.send(loop_lag.summary_text())
            return
        raise commands.UserFeedbackCheckFailure("Use on or off")

    def _backups_dir(self):
        return cog_data_path(raw_name="NHCogs") / "backups"

    def _resolve_backup_config(self, cog_name: str, identifier: int):
        if cog_name == "OperationalSupport":
            return self.config
        if cog_name == "NHMisc":
            return self.log_config
        return Config.get_conf(
            None,
            identifier=identifier,
            cog_name=cog_name,
            force_registration=True,
        )

    async def _require_backup_caller(self, ctx: commands.Context) -> None:
        is_owner_fn = getattr(self.bot, "is_owner", None)
        is_owner = bool(await is_owner_fn(ctx.author)) if callable(is_owner_fn) else False
        if is_owner:
            return
        maintainer_id = await self.config.guild(ctx.guild).error_maintainer_id()
        if maintainer_id is not None and ctx.author.id == maintainer_id:
            return
        raise commands.UserFeedbackCheckFailure(
            "Only the bot owner or the configured error maintainer can manage NHCogs backups"
        )

    async def _require_backup_access(self, ctx: commands.Context) -> None:
        await self._require_backup_caller(ctx)
        self._require_private_configuration(ctx)

    async def _send_backup_attachment(
        self,
        ctx: commands.Context,
        summary: backup.BackupSummary,
        header: str,
    ) -> None:
        limit = getattr(ctx.guild, "filesize_limit", 8 * 1024 * 1024)
        missing_attach = self.missing_log_permissions(
            ctx.guild, ctx.channel, require_attach_files=True
        )
        if missing_attach is not None:
            await ctx.send(
                f"{header}\nSaved on disk as `{summary.backup_id}`, skipped Discord upload because {missing_attach.lower()}",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if summary.archive_size > limit:
            await ctx.send(
                f"{header}\nSaved on disk as `{summary.backup_id}`, skipped Discord upload because {backup.format_size(summary.archive_size)} exceeds this server's {backup.format_size(limit)} limit",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await ctx.send(
            header,
            file=discord.File(summary.archive_path, filename=f"{summary.backup_id}.zip"),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _show_backup_summary(self, ctx: commands.Context) -> None:
        backups = await backup.list_backups(self._backups_dir())
        embed = discord.Embed(title="NHCogs backups")
        if not backups:
            embed.add_field(name="Saved backups", value="None", inline=False)
        else:
            latest = backups[0]
            total_size = sum(item.archive_size for item in backups)
            embed.add_field(
                name="Saved backups",
                value=f"{len(backups)} ({backup.format_size(total_size)} total)",
                inline=False,
            )
            embed.add_field(
                name="Latest",
                value=(
                    f"`{latest.backup_id}` ({latest.kind}, {latest.database_count} DBs, "
                    f"{latest.config_count} configs, {backup.format_size(latest.archive_size)})"
                ),
                inline=False,
            )
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @nhcogs.group(name="backup", invoke_without_command=True)
    async def backup_group(self, ctx: commands.Context) -> None:
        """Create, list, download, or restore NHCogs SQLite and Config backups"""
        await self._require_backup_caller(ctx)
        await send_group_overview(
            ctx, lambda: self._show_backup_summary(ctx), title="Backups"
        )

    @backup_group.command(name="create")
    async def backup_create(self, ctx: commands.Context) -> None:
        """Create a consistent SQLite and Config backup archive"""
        await self._require_backup_access(ctx)
        if self._backup_lock.locked():
            raise commands.UserFeedbackCheckFailure(
                "Another backup or restore is already running"
            )
        async with self._backup_lock:
            summary = await backup.create_backup(
                lambda cog_name: cog_data_path(raw_name=cog_name),
                self._resolve_backup_config,
                self._backups_dir(),
            )
        header = (
            f"Backup `{summary.backup_id}` created with {summary.database_count} databases "
            f"and {summary.config_count} config namespaces ({backup.format_size(summary.archive_size)})"
        )
        await self._send_backup_attachment(ctx, summary, header)

    @backup_group.command(name="list")
    async def backup_list(self, ctx: commands.Context) -> None:
        """List saved NHCogs backups on disk"""
        await self._require_backup_access(ctx)
        backups = await backup.list_backups(self._backups_dir())
        if not backups:
            await ctx.send(
                "No NHCogs backups are saved on disk",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        lines = [
            (
                f"`{item.backup_id}` - {item.created_at}, {item.kind}, "
                f"{item.database_count} DBs, {item.config_count} configs, "
                f"{backup.format_size(item.archive_size)}"
            )
            for item in backups[:BACKUP_LIST_LIMIT]
        ]
        if len(backups) > BACKUP_LIST_LIMIT:
            lines.append(f"Showing {BACKUP_LIST_LIMIT} of {len(backups)} saved backups")
        await ctx.send(
            "\n".join(lines),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @backup_group.command(name="download", usage="<backup_id>")
    async def backup_download(self, ctx: commands.Context, backup_id: str) -> None:
        """Upload a saved backup archive to this private channel"""
        await self._require_backup_access(ctx)
        try:
            inspection = await backup.inspect_backup(self._backups_dir(), backup_id)
        except backup.BackupError as error:
            raise commands.UserFeedbackCheckFailure(str(error)) from error
        summary = inspection.summary
        header = (
            f"Backup `{summary.backup_id}` ({summary.created_at}, "
            f"{summary.database_count} databases, {summary.config_count} config namespaces, "
            f"{backup.format_size(summary.archive_size)})"
        )
        await self._send_backup_attachment(ctx, summary, header)

    async def _unload_suite_subcogs(self) -> None:
        suite = sys.modules.get(__package__ or "NHCogs")
        unloader = getattr(suite, "unload_suite_subcogs", None)
        if callable(unloader):
            await unloader(self.bot)

    async def _load_suite_subcogs(self) -> None:
        suite = sys.modules.get(__package__ or "NHCogs")
        loader = getattr(suite, "load_suite_subcogs", None)
        if callable(loader):
            await loader(self.bot, self)

    @backup_group.command(name="restore", usage="<backup_id> [confirm]")
    async def backup_restore(
        self,
        ctx: commands.Context,
        backup_id: str,
        confirmation: str | None = None,
    ) -> None:
        """Validate and restore NHCogs SQLite databases and Config from a saved backup"""
        await self._require_backup_access(ctx)
        try:
            inspection = await backup.inspect_backup(self._backups_dir(), backup_id)
        except backup.BackupError as error:
            raise commands.UserFeedbackCheckFailure(str(error)) from error
        summary = inspection.summary
        if confirmation is None:
            await ctx.send(
                (
                    f"Backup `{summary.backup_id}` is valid ({summary.created_at}, "
                    f"{summary.database_count} databases, {summary.config_count} config namespaces, "
                    f"{backup.format_size(summary.archive_size)})\n"
                    f"Run `{ctx.clean_prefix}nhcogs backup restore {summary.backup_id} confirm` "
                    "to take a pre-restore safety snapshot, reload NHCogs subcogs, and restore it"
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if confirmation.strip().casefold() != "confirm":
            raise commands.UserFeedbackCheckFailure(
                f"Pass `confirm` to restore `{summary.backup_id}`"
            )
        if self._backup_lock.locked():
            raise commands.UserFeedbackCheckFailure(
                "Another backup or restore is already running"
            )
        async with self._backup_lock:
            try:
                result = await backup.restore_backup(
                    self._backups_dir(),
                    summary.backup_id,
                    lambda cog_name: cog_data_path(raw_name=cog_name),
                    self._resolve_backup_config,
                    unload_subcogs=self._unload_suite_subcogs,
                    load_subcogs=self._load_suite_subcogs,
                )
            except backup.BackupError as error:
                raise commands.UserFeedbackCheckFailure(str(error)) from error
            await loop_lag.resume(self.bot, self.config)
        await ctx.send(
            (
                f"Restored `{result.backup_id}` ({len(result.restored_databases)} databases, "
                f"{len(result.restored_configs)} config namespaces) and reloaded NHCogs subcogs, "
                f"safety snapshot saved as `{result.pre_restore_backup_id}`"
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @nhcogs.group(name="errors", invoke_without_command=True)
    async def errors(self, ctx: commands.Context) -> None:
        """Configure technical error reports and the maintainer notification"""
        await send_group_overview(
            ctx, lambda: self._show_error_configuration(ctx), title="Technical errors"
        )

    async def _show_error_configuration(self, ctx: commands.Context, *, field: str | None = None) -> None:
        settings = self.config.guild(ctx.guild)
        embed = discord.Embed(title="Technical error reporting")
        if field in (None, "channel"):
            channel_id = await settings.error_channel()
            channel = ctx.guild.get_channel(channel_id) if channel_id is not None else None
            embed.add_field(
                name="Channel", value=f"#{channel.name}" if channel else "Not configured", inline=False
            )
        if field in (None, "maintainer"):
            maintainer_id = await settings.error_maintainer_id()
            member = ctx.guild.get_member(maintainer_id) if maintainer_id is not None else None
            if member is not None:
                maintainer_value = member.display_name
            elif maintainer_id is not None:
                maintainer_value = f"<@{maintainer_id}>"
            else:
                maintainer_value = "Not configured"
            embed.add_field(name="Maintainer", value=maintainer_value, inline=False)
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @staticmethod
    def _require_private_configuration(ctx: commands.Context) -> None:
        if not channel_is_private(ctx.guild, ctx.channel):
            raise commands.UserFeedbackCheckFailure(
                "Run this command in a private moderator channel"
            )

    @errors.group(name="channel", invoke_without_command=True, usage="[channel|clear]")
    async def error_channel(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | str | None = None,
    ) -> None:
        """Show, set, or clear the shared private error channel"""
        if channel is None:
            await self._show_nullable_setting(ctx, field="channel")
            return
        if isinstance(channel, str):
            self._require_clear_word(channel, noun="channel")
            await self._clear_error_channel(ctx)
            return
        await self._set_error_channel(ctx, channel)

    @error_channel.command(name="set", hidden=True)
    async def error_channel_set(
        self, ctx: commands.Context, channel: discord.TextChannel
    ) -> None:
        """Set the shared private error channel"""
        await self._set_error_channel(ctx, channel)

    @errors.group(name="maintainer", invoke_without_command=True, usage="[member|clear]")
    async def error_maintainer(
        self,
        ctx: commands.Context,
        member: str | None = None,
    ) -> None:
        """Show, set, or clear the error maintainer"""
        if member is None:
            await self._show_nullable_setting(ctx, field="maintainer")
            return
        await self._store_or_clear_maintainer(ctx, member)

    @error_maintainer.command(name="set", hidden=True)
    async def error_maintainer_set(self, ctx: commands.Context, member: str) -> None:
        """Set the maintainer notified by technical failure alerts"""
        await self._store_or_clear_maintainer(ctx, member)

    async def _show_nullable_setting(self, ctx: commands.Context, *, field: str) -> None:
        if not channel_is_private(ctx.guild, ctx.channel):
            await ctx.send(
                "Run this command in a private moderator channel",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await self._show_error_configuration(ctx, field=field)

    @staticmethod
    def _require_clear_word(value: str, *, noun: str) -> None:
        if value.casefold() != "clear":
            raise commands.UserFeedbackCheckFailure(f"Provide a {noun} or use clear")

    async def _set_error_channel(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        self._require_private_configuration(ctx)
        if not channel_is_private(ctx.guild, channel):
            raise commands.UserFeedbackCheckFailure("The error channel must be hidden from `@everyone`")
        missing = self.missing_log_permissions(ctx.guild, channel, require_attach_files=True)
        if missing is not None:
            raise commands.UserFeedbackCheckFailure(missing)
        await self.config.guild(ctx.guild).error_channel.set(channel.id)
        await ctx.send("Error channel updated", allowed_mentions=discord.AllowedMentions.none())

    async def _clear_error_channel(self, ctx: commands.Context) -> None:
        self._require_private_configuration(ctx)
        await self.config.guild(ctx.guild).error_channel.clear()
        await ctx.send("Error channel cleared", allowed_mentions=discord.AllowedMentions.none())

    async def _store_or_clear_maintainer(self, ctx: commands.Context, member: str) -> None:
        if member.strip().casefold() == "clear":
            await self._clear_error_maintainer(ctx)
            return
        await self._set_error_maintainer(ctx, stored_user_id(member))

    async def _set_error_maintainer(self, ctx: commands.Context, user_id: int) -> None:
        self._require_private_configuration(ctx)
        await self.config.guild(ctx.guild).error_maintainer_id.set(user_id)
        await ctx.send("Error maintainer updated", allowed_mentions=discord.AllowedMentions.none())

    async def _clear_error_maintainer(self, ctx: commands.Context) -> None:
        self._require_private_configuration(ctx)
        await self.config.guild(ctx.guild).error_maintainer_id.clear()
        await ctx.send("Error maintainer cleared", allowed_mentions=discord.AllowedMentions.none())

    async def red_delete_data_for_user(self, *, requester, user_id: int) -> None:
        for guild_id, guild_data in (await self.config.all_guilds()).items():
            if guild_data.get("error_maintainer_id") == user_id:
                await self.config.guild_from_id(guild_id).error_maintainer_id.clear()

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
    ) -> OperationalFailure | None:
        try:
            return await self.operational_errors.report(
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
            return f"I need permission to view {channel.mention}"
        if not permissions.send_messages:
            return f"I need permission to send messages in {channel.mention}"
        if require_attach_files and not permissions.attach_files:
            return f"I need permission to attach files in {channel.mention}"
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
                f"The private {label} channel is not configured"
            )
        if channel.permissions_for(guild.default_role).view_channel:
            raise commands.UserFeedbackCheckFailure(
                f"The {label} channel must be hidden from `@everyone`"
            )
        if self.missing_log_permissions(guild, channel) is not None:
            raise commands.UserFeedbackCheckFailure(
                f"I cannot send messages in the {label} channel"
            )
        return channel

    async def require_private_error_channel(
        self,
        guild: discord.Guild,
    ) -> discord.TextChannel:
        """Return the configured private operational error channel."""
        return self._require_private_channel(
            guild, await self.config.guild(guild).error_channel(), "operational error"
        )

    async def send_configured_log(
        self,
        guild: discord.Guild,
        config_key: str,
        content: str,
        *,
        ping_user: discord.abc.Snowflake | None = None,
        require_private: bool = False,
        log_failure: bool = True,
    ) -> bool:
        """Send to a configured guild log destination."""
        return await self.send_configured_log_message(
            guild, config_key, content, ping_user=ping_user,
            require_private=require_private, log_failure=log_failure,
        ) is not None

    async def send_configured_log_message(
        self,
        guild: discord.Guild,
        config_key: str,
        content: str,
        *,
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
        return await self.send_log_message(
            channel,
            content,
            allowed_mentions=allowed_mentions,
            log_failure=log_failure,
        )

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
        if allowed_mentions is None:
            allowed_mentions = discord.AllowedMentions.none()
        try:
            return await channel.send(content, allowed_mentions=allowed_mentions)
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
