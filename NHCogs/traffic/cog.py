from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import discord
from redbot.core import commands
from redbot.core.bot import Red
from redbot.core.data_manager import cog_data_path

from NHCogs.command_feedback import respond_to_command_error, send_command_feedback
from NHCogs.command_overview import channel_is_private, send_group_overview
from NHCogs.command_reply import send_private_reply
from NHCogs.messages import message as msg
from NHCogs.messages import message_doc

from .history import RETENTION_DAYS, TrafficHistory
from .transport import TrafficObserver

log = logging.getLogger("red.NHCogs.traffic")

MAX_WINDOW = timedelta(days=RETENTION_DAYS)
MAX_HOURS = MAX_WINDOW // timedelta(hours=1)
MAX_PARTS = 3
MAX_PART_BYTES = 8 * 1024 * 1024
UPLOAD_HEADROOM = 64 * 1024
HOURS = re.compile(r"([0-9]{1,3})h")
TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}")

HEALTH = {
    "starting": msg("traffic.storage.starting"),
    "capturing": msg("traffic.storage.capturing"),
    "degraded": msg("traffic.storage.degraded"),
    "unavailable": msg("traffic.storage.unavailable"),
    "stopped": msg("traffic.storage.stopped"),
}
COVERAGE = {
    "traced": msg("traffic.coverage.traced"),
    "logical_only": msg("traffic.coverage.logical_only"),
    "unavailable": msg("traffic.coverage.unavailable"),
    "closed": msg("traffic.coverage.closed"),
}


def _parse_utc(date: str, time: str) -> datetime:
    timestamp = f"{date} {time}"
    if TIMESTAMP.fullmatch(timestamp) is None:
        raise ValueError("Use YYYY-MM-DD and HH:MM for UTC dates and times")
    return datetime.fromisoformat(timestamp).replace(tzinfo=timezone.utc)


def _export_window(arguments: tuple[str, ...], now: datetime) -> tuple[datetime, datetime]:
    match arguments:
        case (relative,):
            match_hours = HOURS.fullmatch(relative)
            hours = int(match_hours[1]) if match_hours is not None else 0
            if not 1 <= hours <= MAX_HOURS:
                raise ValueError("Hours outside the export window")
            return now - timedelta(hours=hours), now
        case (start_date, start_time, end_time):
            end_date = start_date
        case (start_date, start_time, end_date, end_time):
            pass
        case _:
            raise ValueError("Invalid export arguments")

    start = _parse_utc(start_date, start_time)
    end = _parse_utc(end_date, end_time)
    if not start < end <= now or end - start > MAX_WINDOW:
        raise ValueError("Invalid export bounds")
    return start, end


class DiscordTraffic(commands.Cog):
    __doc__ = msg("traffic.help.description")

    def __init__(self, bot: Red) -> None:
        super().__init__()
        self._history = TrafficHistory(cog_data_path(self) / "discord-traffic.sqlite3")
        self._observer = TrafficObserver(bot, self._history.emit)
        self._installed_at: datetime | None = None
        self._closed = False

    async def cog_load(self) -> None:
        if self._closed or self._installed_at is not None:
            return
        try:
            await self._history.start()
            self._observer.install()
            self._installed_at = datetime.now(timezone.utc)
        except (Exception, asyncio.CancelledError):
            await self.cog_unload()
            raise

    async def cog_unload(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._observer.close()
        except Exception as error:
            log.warning("Discord traffic observer could not close (%s)", type(error).__name__)
        try:
            await self._history.close()
        except Exception as error:
            log.warning("Discord traffic history could not close (%s)", type(error).__name__)

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        if not self._closed:
            self._history.allow_guild(guild.id)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        if self._closed:
            return
        try:
            await self._history.forget_guild(guild.id)
        except Exception as error:
            log.warning(
                "Discord traffic history could not remove server data (%s)", type(error).__name__
            )

    async def cog_check(self, ctx: commands.Context) -> bool:
        self._require_moderator(ctx)
        return True

    @staticmethod
    def _require_moderator(ctx: commands.Context) -> None:
        if ctx.guild is None:
            raise commands.NoPrivateMessage()
        if not ctx.channel.permissions_for(ctx.author).manage_messages:
            raise commands.UserFeedbackCheckFailure(msg("traffic.need_manage_messages"))

    async def cog_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        if (
            ctx.command is not None
            and ctx.command.qualified_name == "traffic export"
            and isinstance(error, commands.UserInputError)
        ):
            await send_command_feedback(
                ctx,
                msg(
                    "traffic.export.usage",
                    invocation=f"{ctx.clean_prefix}{ctx.command.qualified_name}",
                    max_hours=MAX_HOURS,
                ),
            )
            return
        await respond_to_command_error(ctx, error)

    @staticmethod
    def _require_bot_permissions(ctx: commands.Context, **required: str) -> None:
        me = ctx.guild.me
        if me is None:
            raise commands.UserFeedbackCheckFailure(msg("traffic.cannot_check_permissions"))
        permissions = ctx.channel.permissions_for(me)
        missing = [label for name, label in required.items() if not getattr(permissions, name)]
        if missing:
            raise commands.UserFeedbackCheckFailure(
                msg("shared.command_feedback.missing_bot_permissions", names=", ".join(missing)),
            )

    @staticmethod
    def _require_private_text_channel(ctx: commands.Context) -> None:
        if not isinstance(ctx.channel, discord.TextChannel) or not channel_is_private(
            ctx.guild, ctx.channel
        ):
            raise commands.UserFeedbackCheckFailure(msg("traffic.private_text_channel"))

    @commands.group(name="traffic", invoke_without_command=True, ignore_extra=False)
    @message_doc("traffic.help.overview")
    async def traffic(self, ctx: commands.Context) -> None:
        self._require_bot_permissions(
            ctx,
            view_channel=msg("traffic.permission.view"),
            send_messages=msg("traffic.permission.send"),
            embed_links=msg("traffic.permission.embed"),
        )
        await send_group_overview(ctx)

    @traffic.command(name="status", ignore_extra=False)
    @message_doc("traffic.help.status")
    async def traffic_status(self, ctx: commands.Context) -> None:
        self._require_private_text_channel(ctx)
        self._require_bot_permissions(
            ctx,
            view_channel=msg("traffic.permission.view"),
            send_messages=msg("traffic.permission.send"),
        )
        unavailable = msg("traffic.unavailable")
        installed = self._installed_at
        await send_private_reply(
            ctx, msg(
                "traffic.status",
                storage=HEALTH.get(self._history.health, unavailable),
                coverage=COVERAGE.get(self._observer.coverage, unavailable),
                installed_at=(
                    installed.isoformat(timespec="seconds").replace("+00:00", "Z")
                    if installed
                    else unavailable
                ),
                retention_days=RETENTION_DAYS,
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @traffic.command(
        name="export",
        usage=msg("traffic.help.export_usage"),
        brief=msg("traffic.help.export_brief"),
        ignore_extra=False,
    )
    @commands.max_concurrency(1, per=commands.BucketType.guild)
    @message_doc("traffic.help.export")
    async def traffic_export(
        self,
        ctx: commands.Context,
        hours_or_start_date: str,
        start_time: str | None = None,
        end_date_or_time: str | None = None,
        end_time: str | None = None,
    ) -> None:
        self._require_export_destination(ctx)
        try:
            arguments = tuple(
                value
                for value in (hours_or_start_date, start_time, end_date_or_time, end_time)
                if value is not None
            )
            start, end = _export_window(arguments, datetime.now(timezone.utc))
        except ValueError:
            raise commands.BadArgument() from None

        part_bytes = min(MAX_PART_BYTES, ctx.guild.filesize_limit - UPLOAD_HEADROOM)
        if part_bytes <= 0:
            await send_command_feedback(ctx, msg("traffic.export.unavailable"))
            return
        with TemporaryDirectory(prefix="discord-traffic-") as directory:
            try:
                paths = await self._history.export(
                    ctx.guild.id, start, end, Path(directory), part_bytes, MAX_PARTS
                )
            except ValueError:
                await send_command_feedback(
                    ctx, msg("traffic.export.too_large", max_parts=MAX_PARTS)
                )
                return
            except (asyncio.TimeoutError, OSError, RuntimeError, sqlite3.Error) as error:
                log.warning(
                    "Discord traffic export could not be prepared (%s)", type(error).__name__
                )
                await send_command_feedback(ctx, msg("traffic.export.unavailable"))
                return
            if self._closed:
                return
            self._require_moderator(ctx)
            self._require_export_destination(ctx)
            if not paths:
                await send_command_feedback(ctx, msg("traffic.export.empty"))
                return
            with ExitStack() as cleanup:
                files = []
                for path in paths:
                    attachment = discord.File(path)
                    cleanup.callback(attachment.close)
                    files.append(attachment)
                await send_private_reply(ctx, files=files, allowed_mentions=discord.AllowedMentions.none())

    def _require_export_destination(self, ctx: commands.Context) -> None:
        self._require_private_text_channel(ctx)
        self._require_bot_permissions(
            ctx,
            view_channel=msg("traffic.permission.view"),
            send_messages=msg("traffic.permission.send"),
            attach_files=msg("traffic.permission.attach"),
        )
