"""Shared policy and result contracts for moderation effects."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

import discord

from ..discord_admission import Priority, for_bot
from .settings import GuildSettings

UNKNOWN_MEMBER_CODE = 10007


class EffectStatus(str, Enum):
    NOT_CONFIGURED = "not_configured"
    PLANNED = "planned"
    FAILED = "failed"
    SUCCEEDED = "succeeded"
    KICK_AVOIDANCE_WARNING = "kick_avoidance_warning"
    KICK_MISSING = "kick_missing"
    UNCONFIRMED = "unconfirmed"


class EffectRetryDisposition(str, Enum):
    RETRYABLE = "retryable"
    TERMINAL = "terminal"


class ModerationOrigin(str, Enum):
    AUTOMATIC = "automatic"
    MANUAL = "manual"


@dataclass(frozen=True)
class ModerationEffectResult:
    label: str | None
    failed_message: str | None
    status: EffectStatus
    retry_disposition: EffectRetryDisposition = EffectRetryDisposition.RETRYABLE
    case_number: int | None = None


def member_is_absent(error: BaseException) -> bool:
    cause = error.__cause__ or error
    return isinstance(cause, discord.NotFound) and getattr(cause, "code", None) == UNKNOWN_MEMBER_CODE


async def resolve_member(bot, guild, user_id: int) -> discord.Member | None:
    member = guild.get_member(user_id)
    if member is not None:
        return member
    try:
        return await for_bot(bot).run(Priority.ENFORCEMENT, guild.fetch_member, user_id)
    except discord.NotFound as error:
        if not member_is_absent(error):
            raise
        return None


async def punitive_effect_allowed(cog, guild: discord.Guild) -> bool:
    raw = await cog.config.guild(guild).all()
    if not GuildSettings.from_mapping(raw).dry_run:
        return True
    await cog._increment_stat(guild, "dry_run_actions")
    return False
