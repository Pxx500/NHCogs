"""JoinWatch listeners, timer orchestration, and moderation decisions."""

from __future__ import annotations

import logging
import random
import typing
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import discord
from redbot.core import commands

from NHCogs.account_snapshot import account_snapshot
from NHCogs.approved_guilds import approved_guilds
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as discord_text

from . import joinwatch_publication, joinwatch_state
from .effects import (
    EffectStatus,
    ModerationOrigin,
    member_is_absent,
    resolve_member,
)
from .settings import (
    JOINWATCH_SETTING_KEYS,
    GuildSettings,
    JoinwatchAutoRoleActionOption,
    read_guild_settings,
)

log = logging.getLogger("red.Honeypot")

JOINWATCH_RETRY_DELAY_MINUTES = joinwatch_state.JOINWATCH_RETRY_DELAY_MINUTES
JOINWATCH_MAX_RETRIES = joinwatch_state.JOINWATCH_MAX_RETRIES


def joinwatch_channel_id(settings: GuildSettings) -> int | None:
    return settings.joinwatch_channel


async def _reschedule_joinwatch_assignment_retry(
    cog,
    guild: discord.Guild,
    member_id_str: str,
    data: dict,
    now: datetime,
    *,
    failure: str,
) -> bool:
    transition = await joinwatch_state.reschedule_assignment_retry(
        cog,
        guild,
        member_id_str,
        data,
        now,
    )
    await cog._record_operational_failure(
        guild.id,
        "joinwatch_role_assignment",
        failure,
        attempts=transition.attempts,
        terminal=transition.terminal,
    )
    if transition.terminal:
        await joinwatch_publication.publish_joinwatch_incident(
            cog,
            guild,
            data,
            discord_text("honeypot_joinwatch.activity.failed_no_more_automatic_retries", reason=failure),
        )
        return False
    retry_at = typing.cast(datetime, transition.retry_at)
    await joinwatch_publication.publish_joinwatch_incident(
        cog,
        guild,
        data,
        discord_text("honeypot_joinwatch.activity.failed_retrying",
            reason=failure,
            time=discord.utils.format_dt(retry_at, style="R"),
            count=transition.attempts,
            max=JOINWATCH_MAX_RETRIES,
        ),
    )
    return True


async def _reschedule_joinwatch_role_retry(
    cog,
    guild: discord.Guild,
    member_id_str: str,
    data: dict,
    now: datetime,
    *,
    failure: str,
) -> bool:
    transition = await joinwatch_state.reschedule_role_retry(
        cog,
        guild,
        member_id_str,
        data,
        now,
    )
    await cog._record_operational_failure(
        guild.id,
        "joinwatch_role_action",
        failure,
        attempts=transition.attempts,
        terminal=transition.terminal,
    )
    if transition.terminal:
        await joinwatch_publication.publish_joinwatch_incident(
            cog,
            guild,
            data,
            discord_text("honeypot_joinwatch.activity.failed_no_more_automatic_retries", reason=failure),
        )
        return False
    retry_at = typing.cast(datetime, transition.retry_at)
    await joinwatch_publication.publish_joinwatch_incident(
        cog,
        guild,
        data,
        discord_text("honeypot_joinwatch.activity.failed_retrying",
            reason=failure,
            time=discord.utils.format_dt(retry_at, style="R"),
            count=transition.attempts,
            max=JOINWATCH_MAX_RETRIES,
        ),
    )
    return True


def _expiry_action(settings: GuildSettings, incident: dict | None) -> JoinwatchAutoRoleActionOption:
    if incident and incident.get("source") in ("manual", "raid"):
        return JoinwatchAutoRoleActionOption.BAN
    return settings.joinwatch_auto_role_action


async def _execute_joinwatch_action(
    cog,
    guild: discord.Guild,
    member: discord.Member | None,
    member_id: int,
    settings: GuildSettings,
    *,
    reason: str,
    incident: dict,
    store_name: str = "joinwatch_pending_roles",
) -> tuple[str | None, str | None]:
    action = _expiry_action(settings, incident).value
    started = incident.get("punishment_started_at")
    if incident.get("source") in ("manual", "raid"):
        reason = discord_text("honeypot_joinwatch.activity.captcha_verification_deadline_expired")
    owner = cog._joinwatch_verification

    async def finish(outcome):
        await owner.finish(guild, member_id, incident, outcome, store_name=store_name)

    if started:
        outcome = await owner.recover_punishment(guild, member_id, incident, store_name=store_name)
        if outcome is None:
            return (None, discord_text("honeypot.sanctions_unavailable"))
        copy_key = {
            "timer_kicked": "honeypot_joinwatch.activity.kicked",
            "timer_banned": "honeypot_joinwatch.activity.the_member_has_been_banned",
            "member_absent": "honeypot.warning_applied_suspicious_kick_avoidance",
        }.get(outcome, "honeypot_joinwatch.activity.action_outcome_needs_moderator_review")
        return (discord_text(copy_key), None)
    if action not in ("kick", "ban"):
        await finish("no_action")
        return (discord_text("honeypot_joinwatch.activity.no_joinwatch_punishment_configured"), None)
    sanctions = cog.sanctions
    finished = "timer_kicked" if action == "kick" else "timer_banned"
    key = "kicked" if action == "kick" else "the_member_has_been_banned"
    label = discord_text(f"honeypot_joinwatch.activity.{key}")
    if not await cog._punitive_effect_allowed(guild):
        await finish("dry_run")
        return (cog._dry_run_label(action), None)
    if sanctions is None or not sanctions.enabled(guild.id):
        return (None, discord_text("honeypot.sanctions_unavailable"))
    if action == "kick" and member is None:
        return await _settle_absent_kick(cog, guild, member_id, settings, incident, store_name=store_name)
    missing_permission = cog._missing_action_permission(guild, action)
    if missing_permission is not None:
        await cog._increment_stat(guild, "failed_actions")
        return (None, missing_permission)
    incident["punishment_started_at"] = datetime.now(timezone.utc).isoformat()
    incident["pre_action"] = {
        "captured_at": incident["punishment_started_at"],
        "profile": account_snapshot(member if member is not None else member_id),
        "action": action, "reason": reason, "executor_id": str(guild.me.id),
    }
    owner.event(incident, "action_started")
    await owner.persist_history(guild, member_id, incident, store_name=store_name)
    request_id = joinwatch_state.sanction_request_id(incident, member_id, action)
    try:
        number = await sanctions.execute(
            guild=guild, target=member if member is not None else discord.Object(id=member_id),
            actor=guild.me, action=action, reason=reason, request_id=request_id,
        )
    except sanctions.Unconfirmed:
        await finish("action_uncertain")
        return (discord_text("honeypot_joinwatch.activity.action_outcome_needs_moderator_review"), None)
    except commands.UserFeedbackCheckFailure as error:
        incident.pop("punishment_started_at", None)
        if action == "kick" and member_is_absent(error):
            return await _settle_absent_kick(cog, guild, member_id, settings, incident, store_name=store_name)
        owner.event(incident, "action_failed")
        await owner.persist_history(guild, member_id, incident, store_name=store_name)
        await cog._increment_stat(guild, "failed_actions")
        return (None, str(error))
    incident["modlog_case_number"] = number
    await finish(finished)
    if action == "ban":
        cog._schedule_post_ban_sweep(guild, member_id)
        await cog._record_daily_stat(guild, datetime.now(timezone.utc), "joinwatch_bans")
    await cog._increment_stat(guild, "joinwatch_auto_role_punishments")
    return (label, None)


async def _settle_absent_kick(cog, guild, member_id, settings, incident, *, store_name):
    owner = cog._joinwatch_verification
    label = discord_text("honeypot_joinwatch.activity.the_member_is_no_longer_in_the")
    if settings.automated_kick_fail_warning:
        incident["punishment_started_at"] = datetime.now(timezone.utc).isoformat()
        incident["pre_action"] = {
            "captured_at": incident["punishment_started_at"], "profile": account_snapshot(member_id),
            "action": "warning", "executor_id": str(guild.me.id),
            "reason": discord_text("honeypot.suspicious_activity_target_left_before_the_kick"),
        }
        owner.event(incident, "kick_target_absent")
        await owner.persist_history(guild, member_id, incident, store_name=store_name)
        warning = await cog._create_kick_fail_warning(
            guild, member_id, request_id=joinwatch_state.sanction_request_id(incident, member_id, "kick"),
        )
        if warning.failed_message is not None:
            if warning.status is EffectStatus.UNCONFIRMED:
                await owner.finish(guild, member_id, incident, "action_uncertain", store_name=store_name)
                return (discord_text("honeypot_joinwatch.activity.action_outcome_needs_moderator_review"), None)
            incident.pop("punishment_started_at", None)
            owner.event(incident, "action_failed")
            await owner.persist_history(guild, member_id, incident, store_name=store_name)
            return (None, warning.failed_message)
        incident["modlog_case_number"] = warning.case_number
        label = warning.label
    await owner.finish(guild, member_id, incident, "member_absent", store_name=store_name)
    return (label, None)


async def _apply_joinwatch_assignment_actions(
    cog,
    guild,
    guild_settings: GuildSettings,
    actions: tuple[joinwatch_state.JoinwatchSelectedAction, ...],
    now: datetime,
    *,
    joinwatch_channel: discord.TextChannel | discord.Thread | None,
) -> None:
    for selected_action in actions:
        member_id = selected_action.member_id
        if member_id is None:
            await _apply_joinwatch_assignment_actions_locked(
                cog,
                guild,
                guild_settings,
                (selected_action,),
                now,
                joinwatch_channel=joinwatch_channel,
            )
            continue
        async with joinwatch_state.member_lock(cog, guild.id, member_id):
            rows = await joinwatch_state.rows_for_member(cog, guild, member_id)
            current = rows.get("pending_assignment")
            if current is None or current != selected_action.data:
                continue
            active = rows.get("pending_role")
            action = selected_action
            if (
                current.get("restore_incident") and active and active.get("captcha_enabled")
                and active.get("incident_id") == current.get("incident_id")
                and active.get("role_id") == current.get("role_id")
            ):
                # The live incident owns CAPTCHA progress, the queued restore owns rejoin and retry timing
                restored = {**current, **active}
                for key in ("apply_at", "retry_count", "restore_incident", "join_count", "last_joined_at"):
                    if key in current:
                        restored[key] = current[key]
                action = replace(selected_action, data=restored)
            await _apply_joinwatch_assignment_actions_locked(
                cog,
                guild,
                guild_settings,
                (action,),
                now,
                joinwatch_channel=joinwatch_channel,
            )


async def _apply_joinwatch_assignment_actions_locked(
    cog,
    guild,
    guild_settings,
    actions,
    now,
    *,
    joinwatch_channel,
) -> None:
    for selected_action in actions:
        if selected_action.action == "discard_assignment":
            await joinwatch_state.delete_pending_assignment(
                cog,
                guild,
                selected_action.member_key,
            )
            continue
        member_id_str = selected_action.member_key
        data = typing.cast(dict, selected_action.data)
        member_id = typing.cast(int, selected_action.member_id)
        role_id = typing.cast(int, selected_action.role_id)
        if data.get("source") == "group" and not await cog._joinwatch_verification.check_scheduled_group_assignment(guild, member_id, data):
            continue
        try:
            member = None if data.get("punishment_started_at") else await resolve_member(cog.bot, guild, member_id)
        except discord.HTTPException:
            await _reschedule_joinwatch_assignment_retry(
                cog, guild, member_id_str, data, now,
                failure=discord_text("honeypot.sanction_membership_unconfirmed"),
            )
            continue
        role = guild.get_role(role_id)
        if member is None:
            # The active manual timer owns the deadline, including after a rejoin
            if data.get("test") or data.get("source") in ("manual", "raid"):
                await joinwatch_state.delete_pending_assignment(cog, guild, member_id)
                continue
            owner = getattr(cog, "_joinwatch_verification", None)
            if owner is not None and owner.timers_blocked(guild):
                continue
            if data.get("startup_grace_until") and now < datetime.fromisoformat(data["expires_at"]):
                continue
            action_label, failed = await _execute_joinwatch_action(
                cog,
                guild,
                None,
                member_id,
                guild_settings,
                reason=discord_text("honeypot_joinwatch.activity.suspicious_account"),
                incident=data,
                store_name="joinwatch_pending_role_assignments",
            )
            if failed:
                await _reschedule_joinwatch_assignment_retry(
                    cog,
                    guild,
                    member_id_str,
                    data,
                    now,
                    failure=failed,
                )
                continue
            if data.get("history_terminal") == "action_uncertain":
                status = action_label
            elif _expiry_action(guild_settings, data) is JoinwatchAutoRoleActionOption.BAN:
                status = discord_text("honeypot_joinwatch.activity.banned")
            elif _expiry_action(guild_settings, data) is JoinwatchAutoRoleActionOption.KICK:
                status = action_label or discord_text("honeypot_joinwatch.activity.left_server")
            else:
                status = discord_text("honeypot_joinwatch.activity.auto_role_timer_expired")
            await joinwatch_state.delete_pending_assignment(cog, guild, member_id)
            await joinwatch_publication.publish_joinwatch_incident(
                cog,
                guild,
                data,
                status,
            )
            if data.get("member_id") is None:
                await joinwatch_publication.publish_legacy_timer_result(
                    cog,
                    guild,
                    joinwatch_channel,
                    member_id=member_id,
                    title=discord_text("honeypot_joinwatch.activity.joinwatch_auto_role_timer_expired"),
                    description=discord_text("honeypot_joinwatch.activity.left_before_the_scheduled_role_could_be",
                        mention=f"<@{member_id}>",
                        id=member_id,
                    ),
                    action=action_label,
                    failed=False,
                    occurred_at=now,
                )
            continue
        if role is None:
            await joinwatch_state.delete_pending_assignment(cog, guild, member_id)
            continue
        if await cog._is_protected_member(member):
            await joinwatch_state.delete_pending_assignment(cog, guild, member_id)
            continue
        if role in member.roles:
            active = await joinwatch_state.read_row(cog, guild, member_id, "pending_role")
            await joinwatch_state.delete_pending_assignment(cog, guild, member_id)
            if not (active is not None and active.get("role_id") == role_id
                    and active.get("incident_id") == data.get("incident_id")):
                await cog._record_operational_failure(
                    guild.id, "joinwatch_preexisting_role",
                    discord_text("honeypot_joinwatch.activity.scheduled_joinwatch_role_work_was_cancelled_because"),
                    terminal=True,
                )
            continue
        if role not in member.roles:
            if not await cog._punitive_effect_allowed(guild):
                await joinwatch_state.delete_pending_assignment(cog, guild, member_id, outcome="dry_run")
                await joinwatch_publication.publish_joinwatch_incident(
                    cog,
                    guild,
                    data,
                    discord_text("honeypot_joinwatch.activity.planned_dry_run", role=role.mention),
                )
                continue
            role_permission_error = cog._missing_role_assignment_permission(guild, role)
            if role_permission_error is not None:
                await cog._increment_stat(guild, "joinwatch_auto_role_failures")
                await _reschedule_joinwatch_assignment_retry(
                    cog,
                    guild,
                    member_id_str,
                    data,
                    now,
                    failure=role_permission_error,
                )
                continue
            try:
                await for_bot(cog.bot).run(Priority.ENFORCEMENT, member.add_roles, role, reason=discord_text("honeypot_joinwatch.activity.automated_account_status_update"))
                if not data.get("test") and not data.get("restore_incident"):
                    await cog._record_daily_stat(guild, datetime.now(timezone.utc), "shadowbans")
                    await cog._increment_stat(guild, "joinwatch_auto_roles")
            except discord.HTTPException:
                await cog._increment_stat(guild, "joinwatch_auto_role_failures")
                await _reschedule_joinwatch_assignment_retry(
                    cog,
                    guild,
                    member_id_str,
                    data,
                    now,
                    failure=discord_text("honeypot_joinwatch.activity.i_couldn_t_apply_the_configured_joinwatch"),
                )
                continue
        try:
            expires_at = datetime.fromisoformat(typing.cast(str, data["expires_at"]))
        except (KeyError, TypeError, ValueError):
            expires_at = now + timedelta(minutes=guild_settings.joinwatch_auto_role_timer_minutes)
        if data.get("startup_grace_until") and not data.get("restore_incident"):
            expires_at = max(
                expires_at, now + timedelta(minutes=guild_settings.joinwatch_auto_role_timer_minutes)
            )
        await joinwatch_state.store_pending_role(
            cog,
            member,
            role.id,
            expires_at,
            applied_at=now,
            alert_channel_id=typing.cast(int | None, data.get("alert_channel_id")),
            alert_message_id=typing.cast(int | None, data.get("alert_message_id")),
            incident=data,
        )
        await joinwatch_state.delete_pending_assignment(cog, guild, member_id)
        if data.get("captcha_enabled"):
            await cog._joinwatch_verification.invite_after_assignment(
                member, role, data, expires_at,
                ban_on_expiry=_expiry_action(guild_settings, data) is JoinwatchAutoRoleActionOption.BAN,
            )
        await joinwatch_publication.publish_joinwatch_incident(
            cog,
            guild,
            data,
            discord_text("honeypot_joinwatch.activity.applied_until",
                role=role.mention,
                time=discord.utils.format_dt(expires_at, style="R"),
            ),
        )


async def _apply_joinwatch_role_actions(
    cog,
    guild,
    guild_settings: GuildSettings,
    actions: tuple[joinwatch_state.JoinwatchSelectedAction, ...],
    now: datetime,
    *,
    joinwatch_channel: discord.TextChannel | discord.Thread | None,
) -> None:
    for selected_action in actions:
        member_id = selected_action.member_id
        if member_id is None:
            await _apply_joinwatch_role_actions_locked(
                cog,
                guild,
                guild_settings,
                (selected_action,),
                now,
                joinwatch_channel=joinwatch_channel,
            )
            continue
        async with joinwatch_state.member_lock(cog, guild.id, member_id):
            current = await joinwatch_state.read_row(cog, guild, member_id, "pending_role")
            if current is None or current != selected_action.data or current.get("test"):
                continue
            if current.get("verification_state") == "release_pending":
                continue
            await _apply_joinwatch_role_actions_locked(
                cog,
                guild,
                guild_settings,
                (selected_action,),
                now,
                joinwatch_channel=joinwatch_channel,
            )


async def _apply_joinwatch_role_actions_locked(
    cog,
    guild,
    guild_settings,
    actions,
    now,
    *,
    joinwatch_channel,
) -> None:
    for selected_action in actions:
        if selected_action.action == "discard_role":
            await joinwatch_state.delete_pending_role(
                cog,
                guild,
                selected_action.member_key,
            )
            continue
        member_id_str = selected_action.member_key
        data = typing.cast(dict, selected_action.data)
        member_id = typing.cast(int, selected_action.member_id)
        role_id = typing.cast(int, selected_action.role_id)
        try:
            member = None if data.get("punishment_started_at") else await resolve_member(cog.bot, guild, member_id)
        except discord.HTTPException:
            await _reschedule_joinwatch_role_retry(
                cog, guild, member_id_str, data, now,
                failure=discord_text("honeypot.sanction_membership_unconfirmed"),
            )
            continue
        role = guild.get_role(role_id)
        if member is None:
            action_label, failed = await _execute_joinwatch_action(
                cog,
                guild,
                None,
                member_id,
                guild_settings,
                reason=discord_text("honeypot_joinwatch.activity.suspicious_account"),
                incident=data,
            )
            if failed:
                await _reschedule_joinwatch_role_retry(
                    cog,
                    guild,
                    member_id_str,
                    data,
                    now,
                    failure=failed,
                )
            else:
                if data.get("history_terminal") == "action_uncertain":
                    status = action_label
                elif _expiry_action(guild_settings, data) is JoinwatchAutoRoleActionOption.BAN:
                    status = discord_text("honeypot_joinwatch.activity.banned")
                elif (
                    _expiry_action(guild_settings, data) is JoinwatchAutoRoleActionOption.KICK
                ):
                    status = action_label or discord_text("honeypot_joinwatch.activity.left_server")
                else:
                    status = discord_text("honeypot_joinwatch.activity.auto_role_timer_expired")
                await joinwatch_state.delete_pending_role(cog, guild, member_id)
                await joinwatch_publication.publish_joinwatch_incident(
                    cog,
                    guild,
                    data,
                    status,
                )
            if data.get("member_id") is None:
                await joinwatch_publication.publish_legacy_timer_result(
                    cog,
                    guild,
                    joinwatch_channel,
                    member_id=member_id,
                    title=discord_text("honeypot_joinwatch.activity.joinwatch_auto_role_timer_expired"),
                    description=discord_text("honeypot_joinwatch.activity.left_before_the_auto_role_timer_expired",
                        mention=f"<@{member_id}>",
                        id=member_id,
                    ),
                    action=failed if failed else action_label,
                    failed=bool(failed),
                    occurred_at=now,
                )
            continue
        if role is None:
            await joinwatch_state.delete_pending_role(cog, guild, member_id, outcome="role_missing")
            continue
        if role not in member.roles:
            await joinwatch_state.delete_pending_role(cog, guild, member_id, outcome="manual")
            await joinwatch_publication.publish_joinwatch_incident(
                cog,
                guild,
                data,
                discord_text("honeypot_joinwatch.activity.role_manually_removed"),
            )
            await cog._increment_stat(guild, "joinwatch_auto_roles_cleared")
            continue
        if await cog._is_protected_member(member):
            await joinwatch_state.delete_pending_role(cog, guild, member_id, outcome="protected")
            continue
        action_label, failed = await _execute_joinwatch_action(
            cog,
            guild,
            member,
            member_id,
            guild_settings,
            reason=discord_text("honeypot_joinwatch.activity.suspicious_account"),
            incident=data,
        )
        if failed:
            await _reschedule_joinwatch_role_retry(
                cog,
                guild,
                member_id_str,
                data,
                now,
                failure=failed,
            )
        else:
            if data.get("history_terminal") == "action_uncertain":
                status = action_label
            elif _expiry_action(guild_settings, data) is JoinwatchAutoRoleActionOption.BAN:
                status = discord_text("honeypot_joinwatch.activity.banned")
            elif _expiry_action(guild_settings, data) is JoinwatchAutoRoleActionOption.KICK:
                status = action_label or discord_text("honeypot_joinwatch.activity.kicked")
            else:
                status = discord_text("honeypot_joinwatch.activity.auto_role_timer_expired")
            await joinwatch_state.delete_pending_role(cog, guild, member_id)
            await joinwatch_publication.publish_joinwatch_incident(
                cog,
                guild,
                data,
                status,
            )
        if data.get("member_id") is None:
            await joinwatch_publication.publish_legacy_timer_result(
                cog,
                guild,
                joinwatch_channel,
                member_id=member.id,
                title=discord_text("honeypot_joinwatch.activity.joinwatch_auto_role_timer_expired"),
                description=discord_text("honeypot_joinwatch.activity.still_had_when_the_timer_expired",
                    mention=member.mention,
                    id=member.id,
                    role=role.mention if role is not None else discord_text("honeypot_joinwatch.activity.the_auto_role"),
                ),
                action=failed if failed else action_label,
                failed=bool(failed),
                occurred_at=now,
            )


async def _apply_joinwatch_selected_work(
    cog,
    guild,
    guild_settings: GuildSettings,
    selected: joinwatch_state.JoinwatchSelection,
    now: datetime,
) -> None:
    if selected.clear_assignments or selected.assignment_actions or selected.role_actions:
        try:
            if selected.clear_assignments:
                await joinwatch_state.clear_pending_assignments(cog, guild)
            if not selected.assignment_actions and not selected.role_actions:
                return
            joinwatch_channel = cog._get_text_channel_or_thread(
                guild, joinwatch_channel_id(guild_settings)
            )
            await _apply_joinwatch_assignment_actions(
                cog,
                guild,
                guild_settings,
                selected.assignment_actions,
                now,
                joinwatch_channel=joinwatch_channel,
            )
            await _apply_joinwatch_role_actions(
                cog,
                guild,
                guild_settings,
                selected.role_actions,
                now,
                joinwatch_channel=joinwatch_channel,
            )
        except Exception as exc:
            log.exception("Failed to process joinwatch auto-role timers for guild %s", guild.id)
            await cog._record_operational_failure(
                guild.id,
                "joinwatch_timer_processing",
                discord_text("honeypot_joinwatch.activity.could_not_process_joinwatch_timers", exc=exc),
            )


async def joinwatch_auto_role_loop(cog) -> None:
    now = datetime.now(timezone.utc)
    for guild in approved_guilds(cog.bot):
        try:
            owner = getattr(cog, "_joinwatch_verification", None)
            if owner is not None:
                if not await owner.prepare_timers(guild):
                    # An unavailable Verify panel delays enforcement, never test cleanup.
                    if not getattr(guild, "unavailable", False):
                        await owner.settle_history(guild, tests_only=True)
                    continue
                await owner.settle_history(guild)
            guild_settings = await read_guild_settings(
                cog.config.guild(guild), keys=JOINWATCH_SETTING_KEYS
            )
            open_cases = await joinwatch_state.open_maps(cog, guild)
            selected = joinwatch_state.select_due_joinwatch_assignments(
                now=now,
                assignments_enabled=guild_settings.joinwatch_auto_role_enabled,
                pending_assignments=open_cases["pending_assignment"],
                pending_roles=open_cases["pending_role"],
            )
        except Exception as exc:
            log.exception(
                "Failed to process joinwatch auto-role timers for guild %s",
                guild.id,
            )
            await cog._record_operational_failure(
                guild.id,
                "joinwatch_timer_processing",
                discord_text("honeypot_joinwatch.activity.could_not_process_joinwatch_timers", exc=exc),
            )
            continue
        await _apply_joinwatch_selected_work(
            cog,
            guild,
            guild_settings,
            selected,
            now,
        )


async def on_member_join(cog, member: discord.Member) -> None:
    groups = getattr(cog, "_joinwatch_groups", None)
    candidates, raid_join = (), False
    if (
        groups is not None
        and not member.bot
        and not await cog.bot.cog_disabled_in_guild(cog, member.guild)
    ):
        try:
            candidates, raid_join = await groups.observe(member)
        except Exception as error:
            await cog._record_operational_failure(
                member.guild.id,
                "joinwatch_group_observation",
                discord_text("honeypot_joinwatch.activity.could_not_observe_a_joinwatch_cohort", error=error),
            )
    async with joinwatch_state.member_lock(cog, member.guild.id, member.id):
        await _on_member_join_locked(cog, member, raid_join=raid_join)
    owner = getattr(cog, "_joinwatch_verification", None)
    if owner is not None:
        for user_id in candidates:
            candidate = await cog._get_member_or_fetch(member.guild, user_id)
            if candidate is not None:
                await owner.schedule_group(candidate)


async def _on_member_join_locked(cog, member: discord.Member, *, raid_join=False) -> None:
    if await cog.bot.cog_disabled_in_guild(cog, member.guild):
        return
    if member.bot:
        return
    guild_settings = await read_guild_settings(
        cog.config.guild(member.guild), keys=JOINWATCH_SETTING_KEYS
    )
    owner = getattr(cog, "_joinwatch_verification", None)
    member_key = str(member.id)
    member_rows = await joinwatch_state.rows_for_member(cog, member.guild, member.id)
    active_incident = member_rows.get("pending_role")
    pending_incident = member_rows.get("pending_assignment")
    existing_incident = active_incident or pending_incident
    if active_incident is not None and pending_incident is not None and active_incident.get("incident_id") == pending_incident.get("incident_id"):
        existing_incident = dict(active_incident)
        existing_incident["join_count"] = pending_incident.get("join_count", active_incident.get("join_count", 0))
    if active_incident is None and existing_incident is not None and existing_incident.get("source") in ("wave", "test", "manual", "raid"):
        await cog._record_operational_failure(
            member.guild.id, "joinwatch_enrollment_reconciliation",
            discord_text("honeypot_joinwatch.activity.interrupted_captcha_role_work_needs_moderator_reconciliation"),
        )
        return
    if existing_incident is None and await joinwatch_state.is_verified(cog, member.guild, member.id):
        return
    if not guild_settings.joinwatch_enabled and existing_incident is None:
        return
    now = datetime.now(timezone.utc)
    if existing_incident and joinwatch_state.test_expired(existing_incident, now):
        return
    if not (existing_incident and existing_incident.get("test")):
        await cog._increment_stat(member.guild, "joinwatch_total_joins")
    channel = cog._get_text_channel_or_thread(member.guild, guild_settings.joinwatch_channel)
    min_age = timedelta(hours=guild_settings.joinwatch_min_age_hours)
    if member.created_at > now - min_age or existing_incident is not None:
        if member.created_at > now - min_age and not (existing_incident and existing_incident.get("test")):
            await cog._increment_stat(member.guild, "joinwatch_young_joins")
        if existing_incident is None and raid_join:
            return
        hours = max(1, round((now - member.created_at).total_seconds() / 3600))
        default_expires_at = now + timedelta(
            minutes=guild_settings.joinwatch_auto_role_timer_minutes
        )
        incident = joinwatch_state.build_incident(
            member,
            now=now,
            expires_at=default_expires_at,
            account_age_hours=hours,
            existing=existing_incident,
        )
        incident.setdefault("captcha_enabled", guild_settings.joinwatch_captcha_enabled)
        if owner is not None:
            incident.setdefault("source", "join")
            incident.setdefault("reasons", ["age"])
            await owner.capture_enrollment(member, incident)
        if existing_incident is not None:
            incident["restore_incident"] = active_incident is not None
        if owner is not None and (incident.get("captcha_enabled") or incident.get("challenge")):
            await owner.prepare_assignment(member, incident)
        try:
            expires_at = datetime.fromisoformat(typing.cast(str, incident["expires_at"]))
        except (KeyError, TypeError, ValueError):
            expires_at = default_expires_at
            incident["expires_at"] = expires_at.isoformat()
        status = None
        if (
            (guild_settings.joinwatch_auto_role_enabled or existing_incident is not None)
            and incident.get("role_id", guild_settings.joinwatch_auto_role_id) is not None
        ):
            role = member.guild.get_role(incident.get("role_id", guild_settings.joinwatch_auto_role_id))
            if (
                role is not None
                and role not in member.roles
                and not await cog._is_protected_member(member)
            ):
                role_permission_error = cog._missing_role_assignment_permission(member.guild, role)
                if role_permission_error is not None:
                    await cog._increment_stat(member.guild, "joinwatch_auto_role_failures")
                    await cog._record_operational_failure(
                        member.guild.id,
                        "joinwatch_role_assignment",
                        role_permission_error,
                        terminal=True,
                    )
                    status = role_permission_error
                elif guild_settings.joinwatch_auto_role_random_delay_enabled:
                    existing_assignment = pending_incident
                    try:
                        apply_at = datetime.fromisoformat(
                            typing.cast(str, existing_assignment["apply_at"])
                        )
                    except (KeyError, TypeError, ValueError):
                        min_delay = max(
                            1,
                            guild_settings.joinwatch_auto_role_random_delay_min_minutes,
                        )
                        max_delay = max(
                            min_delay,
                            guild_settings.joinwatch_auto_role_random_delay_max_minutes,
                        )
                        delay_minutes = random.randint(min_delay, max_delay)
                        apply_at = now + timedelta(minutes=delay_minutes)
                        if not incident.get("test"):
                            await cog._increment_stat(member.guild, "joinwatch_auto_roles_scheduled")
                    await joinwatch_state.store_pending_assignment(
                        cog,
                        member,
                        role.id,
                        apply_at,
                        expires_at=expires_at,
                        incident=incident,
                    )
                    status = discord_text("honeypot_joinwatch.activity.scheduled_for",
                        role=role.mention,
                        time=discord.utils.format_dt(apply_at, style="R"),
                    )
                elif not await cog._punitive_effect_allowed(member.guild):
                    status = discord_text("honeypot_joinwatch.activity.planned_dry_run",
                        role=role.mention,
                    )
                elif owner is not None and incident.get("captcha_enabled"):
                    await joinwatch_state.store_pending_assignment(
                        cog,
                        member,
                        role.id,
                        now,
                        expires_at=expires_at,
                        incident=incident,
                    )
                    selection = joinwatch_state.select_due_joinwatch_assignments(
                        now=now,
                        assignments_enabled=True,
                        pending_assignments={
                            member_key: {
                                **incident,
                                "role_id": role.id,
                                "apply_at": now.isoformat(),
                            }
                        },
                        pending_roles={member_key: active_incident} if active_incident else {},
                    )
                    await _apply_joinwatch_assignment_actions(
                        cog,
                        member.guild,
                        guild_settings,
                        selection.assignment_actions,
                        now,
                        joinwatch_channel=channel,
                    )
                    status = discord_text("honeypot_joinwatch.activity.applied_until",
                        role=role.mention, time=discord.utils.format_dt(expires_at, style="R")
                    )
                else:
                    try:
                        await for_bot(cog.bot).run(Priority.ENFORCEMENT, member.add_roles, role, reason=discord_text("honeypot_joinwatch.activity.automated_account_status_update"))
                        if not incident.get("test") and not incident.get("restore_incident"):
                            await cog._record_daily_stat(member.guild, datetime.now(timezone.utc), "shadowbans")
                            await cog._increment_stat(member.guild, "joinwatch_auto_roles")
                        await joinwatch_state.store_pending_role(
                            cog,
                            member,
                            role.id,
                            expires_at,
                            applied_at=now,
                            incident=incident,
                        )
                        status = discord_text("honeypot_joinwatch.activity.applied_until",
                            role=role.mention,
                            time=discord.utils.format_dt(expires_at, style="R"),
                        )
                    except discord.HTTPException as exc:
                        await cog._increment_stat(member.guild, "joinwatch_auto_role_failures")
                        await cog._record_operational_failure(
                            member.guild.id,
                            "joinwatch_role_assignment",
                            discord_text("honeypot_joinwatch.activity.could_not_apply_auto_role_to_user", member_id=member.id, exc=exc),
                            terminal=True,
                        )
                        status = discord_text("honeypot_joinwatch.activity.i_couldn_t_apply_the_configured_joinwatch")
        destination = (
            channel
            if existing_incident is None and guild_settings.joinwatch_alert_enabled
            else None
        )
        await joinwatch_publication.publish_joinwatch_incident(
            cog,
            member.guild,
            incident,
            status,
            destination=destination,
            member=member,
        )


async def on_member_update(cog, before: discord.Member, after: discord.Member) -> None:
    async with joinwatch_state.member_lock(cog, after.guild.id, after.id):
        await _on_member_update_locked(cog, before, after)


async def _on_member_update_locked(cog, before: discord.Member, after: discord.Member) -> None:
    if await cog.bot.cog_disabled_in_guild(cog, after.guild):
        return
    if after.bot:
        return
    if {role.id for role in before.roles} == {role.id for role in after.roles}:
        return
    group = cog.config.guild(after.guild)
    pending_role = await joinwatch_state.read_row(cog, after.guild, after.id, "pending_role")
    if pending_role is not None:
        try:
            pending_role_id = int(typing.cast(typing.Any, pending_role["role_id"]))
        except (KeyError, TypeError, ValueError):
            await joinwatch_state.delete_pending_role(cog, after.guild, after.id)
        else:
            role_removed = any(role.id == pending_role_id for role in before.roles) and not any(
                role.id == pending_role_id for role in after.roles
            )
            if role_removed:
                await joinwatch_state.delete_pending_role(cog, after.guild, after.id, outcome="manual")
                await joinwatch_publication.publish_joinwatch_incident(
                    cog,
                    after.guild,
                    pending_role,
                    discord_text("honeypot_joinwatch.activity.role_manually_removed"),
                )
                await cog._increment_stat(after.guild, "joinwatch_auto_roles_cleared")
    if await group.get_raw("baitrole_enabled", default=False) is False:
        return
    guild_settings = await read_guild_settings(group)
    if not guild_settings.baitrole_enabled or guild_settings.baitrole_id is None:
        return
    bait_role = after.guild.get_role(guild_settings.baitrole_id)
    if bait_role is None:
        return
    if bait_role not in before.roles and bait_role in after.roles:
        if await cog._is_protected_member(after):
            return
        action = guild_settings.baitrole_action.value
        reason = discord_text("honeypot_joinwatch.activity.took_the_bait_role_potential_dm_bot")
        effect = await cog._execute_action(
            after.guild,
            after,
            guild_settings,
            request_id=f"honeypot:bait:{after.id}:{bait_role.id}:{getattr(after, 'joined_at', None)}:{action}",
            reason=reason,
            origin=ModerationOrigin.AUTOMATIC,
            action=action,
            moderator=after.guild.me,
        )
        if effect.status is EffectStatus.PLANNED:
            description = discord_text("honeypot_joinwatch.activity.took_the_bait_role_and_would_be", mention=after.mention, id=after.id, action=action)
        elif effect.status in (EffectStatus.FAILED, EffectStatus.UNCONFIRMED):
            await cog._record_operational_failure(
                after.guild.id,
                "bait_role_action",
                discord_text("honeypot_joinwatch.activity.could_not_bait_role_target", action=action, after_id=after.id, value=effect.failed_message or discord_text("honeypot_joinwatch.activity.unknown_error")),
                terminal=True,
            )
            description = discord_text("honeypot_joinwatch.activity.took_the_bait_role_but_the_configured", mention=after.mention, id=after.id)
        elif effect.status is EffectStatus.KICK_AVOIDANCE_WARNING:
            description = discord_text("honeypot_joinwatch.activity.bait_role_warning_recorded", mention=after.mention, id=after.id)
        elif effect.status is EffectStatus.SUCCEEDED:
            action_past = discord_text("honeypot_joinwatch.activity.banned_2") if action == "ban" else discord_text("honeypot_joinwatch.activity.kicked_2")
            description = discord_text("honeypot_joinwatch.activity.took_the_bait_role_and_was",
                mention=after.mention,
                id=after.id,
                action=action_past,
            )
        else:
            description = discord_text("honeypot_joinwatch.activity.took_the_bait_role",
                mention=after.mention,
                id=after.id,
            )
        bait_channel = cog._get_text_channel_or_thread(after.guild, guild_settings.baitrole_channel)
        if bait_channel is not None:
            embed = discord.Embed(
                title=discord_text("honeypot_joinwatch.activity.bait_role_triggered"),
                description=description,
                color=discord.Color.dark_red(),
                timestamp=datetime.now(timezone.utc),
            )
            embed.set_thumbnail(url=after.display_avatar)
            try:
                await for_bot(cog.bot).send_message(Priority.BACKGROUND, bait_channel,
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException as exc:
                log.debug(
                    "Failed to send bait role log for user %s in guild %s", after.id, after.guild.id
                )
                await cog._record_operational_failure(
                    after.guild.id,
                    "bait_role_alert",
                    discord_text("honeypot_joinwatch.activity.could_not_publish_bait_role_alert_for", after_id=after.id, exc=exc),
                    terminal=True,
                )
