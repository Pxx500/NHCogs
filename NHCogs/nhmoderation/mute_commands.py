"""Inputs and moderator-facing output for role mute commands."""

from __future__ import annotations

import re
from datetime import timedelta

import discord
from redbot.core import commands

from ..discord_admission import Priority, for_bot
from ..messages import message
from . import case_messages

DEFAULT_MUTE_DURATION_SECONDS = 86400
MAX_ROLE_NAME_LENGTH = 100
_TIME_MARKER = re.compile(r"\b(?:t|time)\s*=\s*", re.IGNORECASE)


class MuteTarget(commands.MemberConverter):
    async def query_member_by_id(self, bot, guild, user_id: int) -> discord.Member | None:
        websocket = bot._get_websocket(shard_id=guild.shard_id)
        if not websocket.is_ratelimited():
            return await super().query_member_by_id(bot, guild, user_id)
        try:
            member = await for_bot(bot).run(Priority.ENFORCEMENT, guild.fetch_member, user_id)
        except discord.HTTPException:
            return None
        if guild._state.member_cache_flags.joined:
            guild._add_member(member)
        return member


async def resolve_mute_target(ctx: commands.Context, user_id: int) -> discord.Member:
    try:
        return await MuteTarget().convert(ctx, str(user_id))
    except commands.MemberNotFound as error:
        raise commands.UserFeedbackCheckFailure(text("target_unavailable")) from error


def text(key: str, **fields) -> str:
    return message(f"nhmoderation_mutes.{key}", **fields)


def parse_duration(value: str) -> timedelta:
    """Parse a positive, explicit duration in weeks through seconds."""
    try:
        duration = commands.parse_timedelta(value.strip())
    except (commands.BadArgument, OverflowError, ValueError) as error:
        raise ValueError(text("invalid_duration")) from error
    if duration is None or duration <= timedelta(0):
        raise ValueError(text("invalid_duration"))
    return duration


def deadline(duration, start):
    try:
        return (start + duration).timestamp() if duration is not None else None
    except (ValueError, OverflowError, OSError) as error:
        raise commands.BadArgument(text("invalid_duration")) from error


def parse_mute_arguments(value: str) -> tuple[timedelta | None, str | None]:
    # Use Red's core duration grammar without loading the Mutes cog
    from redbot.core.commands.converter import TIME_RE  # noqa: PLC0415

    marker = _TIME_MARKER.search(value)
    if marker:
        match = TIME_RE.match(value, marker.end())
        if match:
            return parse_duration(match[0]), (value[:marker.start()] + value[match.end():]).strip() or None
        return None, value.strip() or None

    value = value.strip()
    match = TIME_RE.match(value) or re.search(r"(?<!\S)" + TIME_RE.pattern + r"$", value, TIME_RE.flags)
    if match:
        return parse_duration(match[0]), (value[:match.start()] + value[match.end():]).strip() or None
    return None, value or None


def duration_label(seconds: int) -> str:
    from redbot.core.utils.chat_formatting import humanize_timedelta  # noqa: PLC0415

    return humanize_timedelta(seconds=seconds)


def mute_lines(ctx, rows):
    yield text("list_total", count=len(rows))
    for row in sorted(rows, key=_mute_order):
        expires_at = row["expires_at"]
        expiry = text("indefinite") if expires_at is None else f"<t:{int(expires_at)}:f>"
        yield text(
            "list_row",
            number=row["case_number"],
            expiry=expiry,
            user=case_messages._identity(ctx.bot, ctx.guild, row["target_id"], row.get("last_known_username")),
            reason=case_messages._reason(row),
        )


def _mute_order(row):
    expiry = row["expires_at"]
    return expiry is None, expiry or 0, row["case_number"]
