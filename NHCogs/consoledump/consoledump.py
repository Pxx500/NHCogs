from __future__ import annotations

import asyncio
import io
import logging
from datetime import datetime, timezone

import discord
from redbot.core import commands
from redbot.core.bot import Red

from NHCogs.command_reply import send_reply
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as msg
from NHCogs.messages import message_doc

from .log_buffer import MAX_DUMP_HOURS, ReadOnlyLogBuffer, build_log_dump


class ConsoleDump(commands.Cog):
    __doc__ = msg("consoledump.consoledump.description")

    def __init__(self, bot: Red, support) -> None:
        self.bot = bot
        self.support = support
        self._console_log_buffer = ReadOnlyLogBuffer()

    async def cog_load(self) -> None:
        root_logger = logging.getLogger()
        if self._console_log_buffer not in root_logger.handlers:
            root_logger.addHandler(self._console_log_buffer)

    async def cog_unload(self) -> None:
        root_logger = logging.getLogger()
        if self._console_log_buffer in root_logger.handlers:
            root_logger.removeHandler(self._console_log_buffer)

    async def cog_command_error(self, ctx, error) -> None:
        await self.support.handle_command_error(ctx, error, source="ConsoleDump")

    @commands.command(name="consoledump", usage="<bot|honeypot> <hours 1-24> [debug|info|warning|error|critical]")
    @commands.guild_only()
    @message_doc("consoledump.help.console_dump")
    async def console_dump(
        self,
        ctx: commands.Context,
        scope: str | None = None,
        hours: str | None = None,
        level: str | None = None,
    ) -> None:
        channel = ctx.channel
        if not isinstance(channel, discord.TextChannel):
            await send_reply(ctx, msg("consoledump.consoledump.private_channel_required"))
            return
        if not channel.permissions_for(ctx.author).manage_messages:
            await send_reply(ctx, msg("consoledump.consoledump.missing_permission"))
            return
        if channel.permissions_for(ctx.guild.default_role).view_channel:
            await send_reply(ctx, msg("consoledump.consoledump.public_channel"))
            return

        missing_permissions = self._missing_channel_permissions(ctx.guild, channel)
        if missing_permissions is not None:
            await send_reply(ctx, missing_permissions)
            return

        normalized_scope = scope.casefold() if scope is not None else None
        normalized_level = level.casefold() if level is not None else None
        try:
            parsed_hours = int(hours) if hours is not None else None
        except ValueError:
            parsed_hours = None
        levels = {
            "debug": logging.DEBUG,
            "info": logging.INFO,
            "warning": logging.WARNING,
            "error": logging.ERROR,
            "critical": logging.CRITICAL,
        }
        if (
            normalized_scope not in {"bot", "honeypot"}
            or parsed_hours is None
            or not 1 <= parsed_hours <= MAX_DUMP_HOURS
            or (normalized_level is not None and normalized_level not in levels)
        ):
            await send_reply(
                ctx, msg("consoledump.consoledump.usage", prefix=ctx.clean_prefix),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        dump = await asyncio.to_thread(
            build_log_dump,
            self._console_log_buffer.snapshot(),
            scope=normalized_scope,
            hours=parsed_hours,
            minimum_level=levels.get(normalized_level),
            upload_limit=int(ctx.guild.filesize_limit),
            now=datetime.now(timezone.utc),
        )

        async def upload():
            current = ctx.guild.get_channel(channel.id)
            if current is None:
                return None
            if current.permissions_for(ctx.guild.default_role).view_channel:
                return await ctx.send(msg("consoledump.consoledump.public_channel"))
            caller = ctx.guild.get_member(ctx.author.id)
            if caller is None or not current.permissions_for(caller).manage_messages:
                return await ctx.send(msg("consoledump.consoledump.missing_permission"))
            missing = self._missing_channel_permissions(ctx.guild, current)
            if missing is not None:
                return await ctx.send(missing)
            return await ctx.send(
                file=discord.File(io.BytesIO(dump.content), filename=dump.filename),
                allowed_mentions=discord.AllowedMentions.none(),
            )

        await for_bot(ctx.bot).run_message(Priority.REPLY, channel.id, upload)

    @staticmethod
    def _missing_channel_permissions(
        guild: discord.Guild,
        channel: discord.TextChannel,
    ) -> str | None:
        me = guild.me
        if me is None:
            return msg("consoledump.consoledump.cannot_check_permissions")
        permissions = channel.permissions_for(me)
        if not permissions.view_channel:
            return msg("consoledump.consoledump.needs_view", channel=channel.mention)
        if not permissions.send_messages:
            return msg("consoledump.consoledump.needs_send", channel=channel.mention)
        if not permissions.attach_files:
            return msg("consoledump.consoledump.needs_attach", channel=channel.mention)
        return None
