from __future__ import annotations

import logging
from collections.abc import Awaitable

import discord
from redbot.core import commands
from redbot.core.commands import RawUserIdConverter

from NHCogs.command_overview import send_group_overview
from NHCogs.command_reply import send_reply
from NHCogs.honeypot.cleanup import CleanupResult
from NHCogs.messages import message as msg
from NHCogs.messages import message_doc

from .converters import RawMessageId, parse_raw_message_id

log = logging.getLogger("red.NHCogs.Cleanup")
RESULT_TTL_SECONDS = 10
BOUNDARY_AND_COUNT_ARGUMENTS = 2
BOUNDARY_COUNT_AND_FLAG_ARGUMENTS = 3
TRUE_VALUES = frozenset({"1", "yes", "y", "true", "t", "on", "enable", "enabled"})
FALSE_VALUES = frozenset({"0", "no", "n", "false", "f", "off", "disable", "disabled"})


class Cleanup(commands.Cog):
    __doc__ = msg("cleanup.cog.description")

    def __init__(self, bot, support, honeypot) -> None:
        self.bot = bot
        self.support = support
        self.honeypot = honeypot

    async def cog_command_error(self, ctx, error) -> None:
        await self.support.handle_command_error(ctx, error, source="Cleanup")

    @commands.group(
        name="cleanup",
        invoke_without_command=True,
    )
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("cleanup.help.cleanup")
    async def cleanup(self, ctx: commands.Context) -> None:
        await send_group_overview(ctx, title=msg("cleanup.cog.overview"))

    @cleanup.command(name="messages", usage=msg("cleanup.usage.messages"))
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("cleanup.help.cleanup_messages")
    async def cleanup_messages(self, ctx: commands.Context, count: int) -> None:
        await self._run_cleanup(
            ctx,
            "clean up observed channel messages",
            self.honeypot.cleanup_channel(ctx, count),
        )

    @cleanup.command(name="user")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("cleanup.help.cleanup_user")
    async def cleanup_user(
        self,
        ctx: commands.Context,
        target: discord.Member | RawUserIdConverter,
        count: int,
    ) -> None:
        user_id = int(getattr(target, "id", target))
        await self._run_cleanup(
            ctx,
            "clean up observed user messages",
            self.honeypot.cleanup_user(ctx, user_id, count),
        )

    @cleanup.command(name="after")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("cleanup.help.cleanup_after")
    async def cleanup_after(
        self,
        ctx: commands.Context,
        message_id: RawMessageId | None = None,
        delete_pinned: bool = False,
    ) -> None:
        boundary_id = self._resolve_boundary_id(ctx, message_id)
        await self._run_cleanup(
            ctx,
            "clean up observed messages after a boundary",
            self.honeypot.cleanup_after(
                ctx,
                boundary_id,
                delete_pinned=delete_pinned,
            ),
        )

    @cleanup.command(
        name="before",
        usage=msg("cleanup.usage.before"),
    )
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("cleanup.help.cleanup_before")
    async def cleanup_before(
        self,
        ctx: commands.Context,
        *,
        arguments: str,
    ) -> None:
        boundary_id, count, delete_pinned = self._parse_before_arguments(ctx, arguments)
        await self._run_cleanup(
            ctx,
            "clean up observed messages before a boundary",
            self.honeypot.cleanup_before(
                ctx,
                boundary_id,
                count,
                delete_pinned=delete_pinned,
            ),
        )

    @classmethod
    def _parse_before_arguments(
        cls,
        ctx: commands.Context,
        arguments: str,
    ) -> tuple[int, int, bool]:
        parts = arguments.split()
        has_reply = getattr(getattr(ctx.message, "reference", None), "message_id", None)
        if has_reply and len(parts) == 1:
            return cls._resolve_boundary_id(ctx, None), cls._parse_count(parts[0]), False
        if (
            has_reply
            and len(parts) == BOUNDARY_AND_COUNT_ARGUMENTS
            and parts[1].casefold() in TRUE_VALUES | FALSE_VALUES
        ):
            return (
                cls._resolve_boundary_id(ctx, None),
                cls._parse_count(parts[0]),
                cls._parse_bool(parts[1]),
            )
        if len(parts) not in {
            BOUNDARY_AND_COUNT_ARGUMENTS,
            BOUNDARY_COUNT_AND_FLAG_ARGUMENTS,
        }:
            raise commands.UserFeedbackCheckFailure(msg("cleanup.cog.before_usage"))
        try:
            boundary_id = parse_raw_message_id(parts[0])
        except ValueError as error:
            raise commands.UserFeedbackCheckFailure(str(error)) from error
        return (
            boundary_id,
            cls._parse_count(parts[1]),
            cls._parse_bool(parts[2]) if len(parts) == BOUNDARY_COUNT_AND_FLAG_ARGUMENTS else False,
        )

    @staticmethod
    def _parse_count(argument: str) -> int:
        try:
            return int(argument)
        except ValueError as error:
            raise commands.UserFeedbackCheckFailure(msg("cleanup.cog.invalid_count")) from error

    @staticmethod
    def _parse_bool(argument: str) -> bool:
        normalized = argument.casefold()
        if normalized in TRUE_VALUES:
            return True
        if normalized in FALSE_VALUES:
            return False
        raise commands.UserFeedbackCheckFailure(msg("cleanup.cog.invalid_pinned"))

    @cleanup.command(name="between")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("cleanup.help.cleanup_between")
    async def cleanup_between(
        self,
        ctx: commands.Context,
        older_id: RawMessageId,
        newer_id: RawMessageId,
        delete_pinned: bool = False,
    ) -> None:
        await self._run_cleanup(
            ctx,
            "clean up observed messages between boundaries",
            self.honeypot.cleanup_between(
                ctx,
                older_id,
                newer_id,
                delete_pinned=delete_pinned,
            ),
        )

    @staticmethod
    def _resolve_boundary_id(ctx: commands.Context, supplied: int | None) -> int:
        if supplied is not None:
            return supplied
        reference = getattr(ctx.message, "reference", None)
        message_id = getattr(reference, "message_id", None)
        if message_id is None:
            raise commands.UserFeedbackCheckFailure(msg("cleanup.cog.missing_boundary"))
        return int(message_id)

    async def _run_cleanup(
        self,
        ctx: commands.Context,
        action: str,
        operation: Awaitable[CleanupResult],
    ) -> None:
        try:
            result = await operation
        except ValueError as error:
            raise commands.UserFeedbackCheckFailure(str(error)) from error
        except Exception as error:
            log.exception("Managed cleanup failed")
            await self.support.report_operational_error(
                guild_id=ctx.guild.id,
                source="Cleanup",
                action=action,
                error=error,
                channel_id=ctx.channel.id,
                message_id=ctx.message.id,
            )
            await send_reply(ctx, msg("cleanup.cog.failed"))
            return
        await send_reply(ctx,
            result.public_message,
            delete_after=RESULT_TTL_SECONDS,
        )
