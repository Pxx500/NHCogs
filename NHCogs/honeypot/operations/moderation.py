"""Automatic detection-case moderation operation handler."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import discord

from NHCogs.messages import message as discord_text

from ..detection_cases import (
    OPERATION_RESULT_BAN_OUTCOME_UNKNOWN,
    OPERATION_RESULT_KICK_AVOIDANCE_WARNING,
    OPERATION_RESULT_KICK_MISSING,
    OPERATION_RESULT_KICK_OUTCOME_UNKNOWN,
    PLANNED_PREFIX,
    ActionIntent,
    effective_action,
)
from ..effects import EffectRetryDisposition, EffectStatus, ModerationOrigin, resolve_member
from ..settings import GuildSettings
from .context import OperationContext, OperationOutcome

if TYPE_CHECKING:
    from ..honeypot import Honeypot

async def unconfirmed_effect(cog: Honeypot, context: OperationContext, action: ActionIntent) -> OperationOutcome:
    await asyncio.to_thread(cog._case_store.mark_case_needs_attention, context.snapshot.case.case_id)
    result = OPERATION_RESULT_KICK_OUTCOME_UNKNOWN if action is ActionIntent.KICK else OPERATION_RESULT_BAN_OUTCOME_UNKNOWN
    return OperationOutcome(result=result)


async def recover_effect(cog: Honeypot, context: OperationContext, action: ActionIntent, request_id: str) -> OperationOutcome | None:
    if not await asyncio.to_thread(cog._case_store.operation_effect_started, context.operation.operation_id):
        return None
    case = context.snapshot.case
    sanctions = cog.sanctions
    if sanctions is None or not sanctions.enabled(case.guild_id):
        raise RuntimeError(discord_text("honeypot.sanctions_unavailable"))
    state = await sanctions.operation_state(case.guild_id, request_id, case.user_id)
    if state == "done":
        return OperationOutcome(result=action.value)
    warning_state = None
    if action is ActionIntent.KICK:
        warning_state = await sanctions.operation_state(case.guild_id, f"{request_id}:kick-avoidance", case.user_id)
        if warning_state == "done":
            return OperationOutcome(result=OPERATION_RESULT_KICK_AVOIDANCE_WARNING)
    if "pending" in (state, warning_state):
        return await unconfirmed_effect(cog, context, action)
    return None


async def effect_outcome(cog, context, action, result, *, moderator_owned=False) -> OperationOutcome:
    if result.status is EffectStatus.UNCONFIRMED:
        return await unconfirmed_effect(cog, context, action)
    if result.status is EffectStatus.FAILED:
        terminal = result.retry_disposition is EffectRetryDisposition.TERMINAL
        return OperationOutcome(
            error=RuntimeError(result.failed_message or result.label), terminal_failure=terminal,
            reopen_moderator_case=moderator_owned and terminal,
        )
    if result.status is EffectStatus.KICK_AVOIDANCE_WARNING:
        return OperationOutcome(result=OPERATION_RESULT_KICK_AVOIDANCE_WARNING)
    if result.status is EffectStatus.KICK_MISSING:
        return OperationOutcome(result=OPERATION_RESULT_KICK_MISSING)
    return OperationOutcome(result=f"{PLANNED_PREFIX}{action.value}" if result.status is EffectStatus.PLANNED else action.value)


async def moderation_action_handler(
    cog: Honeypot, context: OperationContext
) -> OperationOutcome:
    source = next(
        (
            message
            for message in context.snapshot.messages
            if message.sequence == context.operation.message_sequence
        ),
        None,
    )
    if source is None:
        raise RuntimeError("detection case source message is unavailable")
    signals = tuple(
        item.signal
        for item in context.snapshot.signals
        if item.message_sequence == source.sequence
    )
    action = effective_action(signals)
    if action not in (ActionIntent.KICK, ActionIntent.BAN):
        raise RuntimeError(
            "detection case moderation action is no longer applicable"
        )
    user_id = context.snapshot.case.user_id
    operation_id = context.operation.operation_id
    request_id = f"honeypot:detection:{operation_id}:{user_id}"
    recovered = await recover_effect(cog, context, action, request_id)
    if recovered is not None:
        return recovered
    raw_config = await cog.config.guild_from_id(
        context.snapshot.case.guild_id
    ).all()
    guild_settings = GuildSettings.from_mapping(raw_config)
    if guild_settings.dry_run:
        return OperationOutcome(result=f"{PLANNED_PREFIX}{action.value}")
    guild = cog.bot.get_guild(context.snapshot.case.guild_id)
    if guild is None:
        raise RuntimeError("detection case guild is unavailable")
    member = await resolve_member(cog.bot, guild, user_id)
    if member is None and action is ActionIntent.KICK and not guild_settings.automated_kick_fail_warning:
        return OperationOutcome(result=OPERATION_RESULT_KICK_MISSING)
    public_reason = cog._public_moderation_reason(signals, action)
    started = await asyncio.to_thread(
        cog._case_store.start_operation_effect,
        context.operation.operation_id,
        context.operation.claim_token,
        datetime.now(timezone.utc),
    )
    if not started:
        raise RuntimeError("moderation action operation lease was lost")
    result = await cog._execute_action(
        guild,
        member if member is not None else discord.Object(id=user_id),
        guild_settings,
        request_id=request_id,
        reason=public_reason,
        origin=ModerationOrigin.AUTOMATIC,
        action=action.value,
        confirmed_absent=member is None,
    )
    return await effect_outcome(cog, context, action, result)
