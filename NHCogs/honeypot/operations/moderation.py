"""Automatic detection-case moderation operation handler."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import discord

from ..detection_cases import (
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

log = logging.getLogger("red.Honeypot")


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
    guild_id = context.snapshot.case.guild_id
    operation_id = context.operation.operation_id
    request_id = f"honeypot:detection:{operation_id}:{user_id}"
    effect_started = await asyncio.to_thread(
        cog._case_store.operation_effect_started,
        operation_id,
    )
    sanctions = cog.sanctions
    if effect_started and sanctions is not None and await sanctions.completed_case(guild_id, request_id, user_id):
        return OperationOutcome(result=action.value)
    if effect_started and action is ActionIntent.KICK:
        guild = cog.bot.get_guild(guild_id)
        member = (
            guild.get_member(user_id)
            if guild is not None
            else None
        )
        await asyncio.to_thread(
            cog._case_store.mark_case_needs_attention,
            context.snapshot.case.case_id,
        )
        log.warning(
            "Detection case kick outcome is unknown; operation will not be retried "
            "(case_id=%s, operation_id=%s, member_joined_at=%s)",
            context.snapshot.case.case_id,
            context.operation.operation_id,
            getattr(member, "joined_at", None),
        )
        return OperationOutcome(result=OPERATION_RESULT_KICK_OUTCOME_UNKNOWN)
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
    if result.status is EffectStatus.FAILED:
        return OperationOutcome(
            error=RuntimeError(result.failed_message or result.label),
            terminal_failure=(
                result.retry_disposition is EffectRetryDisposition.TERMINAL
            ),
        )
    operation_result = (
        f"{PLANNED_PREFIX}{action.value}"
        if result.status is EffectStatus.PLANNED
        else action.value
    )
    return OperationOutcome(result=operation_result)
