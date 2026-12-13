"""Moderator-owned detection-case decision operations."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import discord

from NHCogs.messages import message as discord_text

from ..detection_cases import (
    OPERATION_RESULT_KICK_MISSING,
    PLANNED_PREFIX,
    ActionIntent,
)
from ..effects import (
    EffectRetryDisposition,
    EffectStatus,
    ModerationEffectResult,
    ModerationOrigin,
    resolve_member,
)
from ..settings import GuildSettings
from .context import OperationContext, OperationOutcome
from .moderation import effect_outcome, recover_effect

if TYPE_CHECKING:
    from ..honeypot import Honeypot

async def apply_moderator_ignore(
    cog: Honeypot,
    case_id: str,
    actor_id: int,
    now: datetime,
) -> None:
    snapshot = await asyncio.to_thread(cog._case_store.get_case, case_id)
    operation = await asyncio.to_thread(
        cog._case_store.record_moderator_ignore,
        case_id,
        actor_id,
        now,
    )
    if operation is None:
        raise ValueError(discord_text("honeypot_case_review.moderator_decision.detection_case_is_already_resolving_or_resolved"))
    if snapshot is not None:
        cog._deactivate_forward_purge(
            snapshot.case.guild_id, snapshot.case.user_id
        )
        guild = cog.bot.get_guild(snapshot.case.guild_id)
        if guild is not None:
            await cog._increment_stat(guild, "ignored")
    await cog._release_detection_case_roles(case_id, now)
    await cog._finish_case_review_if_ready(case_id, actor_id)
    await cog._case_review_rerender_if_open(case_id)


async def _execute_moderator_action(
    cog: Honeypot,
    context: OperationContext,
    guild: discord.Guild,
    member: discord.Member | None,
    *,
    action: ActionIntent,
    guild_settings: GuildSettings,
    request_id: str,
) -> ModerationEffectResult:
    """Take the moderator's lease and carry the decision out on Discord."""
    operation = context.operation
    moderator = await resolve_member(cog.bot, guild, operation.actor_id)
    if moderator is None:
        return ModerationEffectResult(
            None, discord_text("honeypot.sanction_moderator_absent"), EffectStatus.FAILED,
            retry_disposition=EffectRetryDisposition.TERMINAL,
        )
    effect_started_at = datetime.now(timezone.utc)
    started = await asyncio.to_thread(
        cog._case_store.start_operation_effect,
        operation.operation_id,
        operation.claim_token,
        effect_started_at,
    )
    if not started:
        raise RuntimeError("moderator action operation lease was lost")
    return await cog._execute_action(
        guild,
        member if member is not None else discord.Object(id=context.snapshot.case.user_id),
        guild_settings,
        request_id=request_id,
        reason=discord_text("honeypot_case_review.moderator_decision.honeypot_review", title=action.value.title()),
        origin=ModerationOrigin.MANUAL,
        action=action.value,
        moderator=moderator,
        confirmed_absent=member is None,
    )


async def _apply_moderator_decision(
    cog: Honeypot,
    context: OperationContext,
    *,
    action: ActionIntent,
    guild_settings: GuildSettings,
    request_id: str,
) -> OperationOutcome:
    """Apply a live (non dry-run) moderator decision and report its result."""
    snapshot = context.snapshot
    guild = cog.bot.get_guild(snapshot.case.guild_id)
    if guild is None:
        raise RuntimeError("detection case guild is unavailable")
    member = await resolve_member(cog.bot, guild, snapshot.case.user_id)
    if member is None and action is ActionIntent.KICK and not guild_settings.automated_kick_fail_warning:
        return OperationOutcome(result=OPERATION_RESULT_KICK_MISSING)
    result = await _execute_moderator_action(
        cog,
        context,
        guild,
        member,
        action=action,
        guild_settings=guild_settings,
        request_id=request_id,
    )
    if result.status in (EffectStatus.SUCCEEDED, EffectStatus.KICK_AVOIDANCE_WARNING, EffectStatus.UNCONFIRMED):
        await cog._wait_for_detection_admission(guild.id, snapshot.case.user_id)
    return await effect_outcome(cog, context, action, result, moderator_owned=True)


async def moderator_decision_handler(
    cog: Honeypot, context: OperationContext
) -> OperationOutcome:
    operation = context.operation
    snapshot = context.snapshot
    action = ActionIntent(
        operation.operation_type.value.removeprefix("moderator_")
    )
    request_id = f"honeypot:decision:{operation.operation_id}:{snapshot.case.user_id}"
    recovered = await recover_effect(cog, context, action, request_id)
    if recovered is not None:
        await cog._wait_for_detection_admission(snapshot.case.guild_id, snapshot.case.user_id)
        return recovered
    raw_config = await cog.config.guild_from_id(snapshot.case.guild_id).all()
    guild_settings = GuildSettings.from_mapping(raw_config)
    if guild_settings.dry_run:
        return OperationOutcome(result=f"{PLANNED_PREFIX}{action.value}")
    return await _apply_moderator_decision(
        cog,
        context,
        action=action,
        guild_settings=guild_settings,
        request_id=request_id,
    )
