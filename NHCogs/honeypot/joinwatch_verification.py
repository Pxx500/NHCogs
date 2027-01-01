"""JoinWatch-owned CAPTCHA enrollment, attempts, and exact-incident release."""

from __future__ import annotations

import asyncio
import logging
import random
import reprlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import aiohttp
import discord

from NHCogs import bot_activity
from NHCogs.account_snapshot import account_snapshot
from NHCogs.approved_guilds import approved_guilds
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as discord_text

from . import captcha_commands, joinwatch_publication, joinwatch_state
from .captcha import (
    QUESTION_TIMEOUT,
    CaptchaPreparation,
    CaptchaQuestion,
    advance_test,
    generate_challenge,
    mode_for,
    question_index,
    test_challenges,
)
from .effects import resolve_member

UNKNOWN_MEMBER = 10007
MAX_ATTEMPTS = 2
PREPARED_ENROLLMENT_CAPACITY = 32
STARTUP_GRACE = timedelta(hours=24)
TEST_LIFETIME = timedelta(days=1)
log = logging.getLogger("red.Honeypot")


@dataclass(frozen=True, slots=True)
class VerificationResult:
    status: str
    question: CaptchaQuestion | None = None
    session_id: str | None = None
    stage: int = 0
    deadline: datetime | None = None
    attempts_remaining: int = 2
    incident_id: str | None = None
    test_round: int = 1
    test_count: int = 1
    test_failed: bool = False


@dataclass
class _StartupTimers:
    started: datetime
    recovered: datetime | None
    restored: bool = False
    error: str | None = None


class JoinwatchVerification:
    """Keep eligibility in the existing active-penalty register, not in sessions."""

    def __init__(self, cog):
        self.cog = cog
        self.preparation = CaptchaPreparation()
        self._planned: dict[tuple[int, int], dict] = {}
        self._fill_tasks: set[asyncio.Task] = set()
        self._deleted_challenges: set[tuple] = set()
        self._cancelled_waves: set[tuple[int, str]] = set()
        self._startup_grace_pending: dict[int, _StartupTimers] = {}

    async def capture_enrollment(self, member, entry):
        """Capture available context before restriction without fetching Discord data."""
        if entry.get("history"):
            return
        now = datetime.now(timezone.utc)
        entry.setdefault("incident_id", secrets.token_hex(16))
        profile = account_snapshot(member)
        activity_owner = self.cog.bot.get_cog("NHMisc")
        activity = {"availability": "unavailable", "messages": None, "active_days": None,
                    "distinct_channels": None, "captured_at": now.isoformat(),
                    "window_start": None, "window_end": None, "coverage": None}
        if activity_owner is not None:
            try:
                activity = await activity_owner.get_member_activity_summary(member.guild.id, member.id, now=now)
            except Exception:
                log.exception("Could not capture JoinWatch activity context")
        first_join = None
        try:
            first_join = await asyncio.to_thread(
                self.cog._case_store.get_joinwatch_observation, member.guild.id, member.id
            )
        except Exception:
            log.exception("Could not capture retained first-join context")
        entry["history"] = {
            "captured_at": now.isoformat(), "history_origin": "enrollment",
            "profile": profile, "activity": activity,
            "first_join": ({key: first_join.get(key) for key in ("first_joined_at", "imported")}
                           if first_join is not None else None),
            "enrolled_at": now.isoformat(), "original_deadline": entry.get("expires_at"),
        }

    @staticmethod
    def event(entry, kind, *, now=None):
        entry.setdefault("incident_id", secrets.token_hex(16))
        entry.setdefault("history_events", []).append({
            "event_id": secrets.token_hex(16), "incident_id": entry["incident_id"],
            "kind": kind, "occurred_at": (now or datetime.now(timezone.utc)).isoformat(),
            "failures": entry.get("failures", 0), "stage": entry.get("stage", 0),
        })

    async def _archive(self, guild, user_id, entry):
        entry.setdefault("incident_id", secrets.token_hex(16))
        entry.setdefault("history", {
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "history_origin": "adopted_active_state", "profile": None, "activity": None,
            "first_join": None, "enrolled_at": entry.get("applied_at"),
            "original_deadline": entry.get("expires_at"),
        })
        record = {**entry["history"], "incident_id": entry["incident_id"],
                  "guild_id": str(guild.id), "user_id": str(user_id),
                  "outcome": entry.get("history_terminal", "pending")}
        for key in ("source", "wave_id", "reasons", "failures", "stage", "captcha_enabled",
                    "applied_at", "expires_at", "completed_at", "independent_restriction",
                    "completion_reason", "modlog_case_number", "punishment_started_at", "pre_action"):
            record[key] = entry.get(key)
        record["test"] = bool(entry.get("test"))
        for key in ("role_id", "enrollment_moderator", "completion_moderator"):
            record[key] = str(entry[key]) if entry.get(key) is not None else None
        try:
            await joinwatch_state.finish_thread(self.cog._case_store.save_verification_history,
                                               record, entry.get("history_events", []))
        except Exception as error:
            log.exception("Could not settle JoinWatch history for guild %s", guild.id)
            try:
                await self.cog._record_operational_failure(
                    guild.id, "joinwatch_history", discord_text("honeypot_joinwatch.verification.verification_history_settlement_failed", error=error))
            except Exception:
                log.exception("Could not report JoinWatch history storage failure")
            return False
        entry.pop("history_events", None)
        return True

    async def persist_history(self, guild, user_id, entry, *, store_name="joinwatch_pending_roles"):
        """Save retryable history with the existing incident, then settle off-thread."""
        entry.setdefault("incident_id", secrets.token_hex(16))
        kind = joinwatch_state.kind_for_store(store_name)
        await joinwatch_state.write_row(self.cog, guild, user_id, kind, entry)
        settled = await self._archive(guild, user_id, entry)
        await joinwatch_state.write_row(
            self.cog, guild, user_id, kind, entry,
            expected_incident_id=entry["incident_id"], compare=True,
        )
        return settled

    async def finish(self, guild, user_id, entry, outcome, *, store_name="joinwatch_pending_roles", retain_pending=False):
        """Remember a terminal fact before cleanup. Never repeat a Discord effect for logging."""
        entry.setdefault("incident_id", secrets.token_hex(16))
        if not entry.get("history_terminal"):
            entry["history_terminal"] = outcome
            entry["completed_at"] = datetime.now(timezone.utc).isoformat()
            self.event(entry, "completed")
        if not await self.persist_history(guild, user_id, entry, store_name=store_name):
            return False
        if retain_pending:
            return True
        await joinwatch_state.delete_row(
            self.cog, guild, user_id, joinwatch_state.kind_for_store(store_name),
            expected_incident_id=entry["incident_id"], compare=True,
        )
        return True

    async def export_history(self, guild_id):
        return await asyncio.to_thread(self.cog._case_store.export_verification_history, guild_id)

    async def _infrastructure_failure(self, member, entry, kind):
        key = f"{kind}:{entry.get('failures', 0)}:{entry.get('stage', 0)}"
        errors = entry.setdefault("history_errors", [])
        if key not in errors:
            errors.append(key)
            self.event(entry, kind)
            await self._save(member, entry)

    async def _settings(self, guild) -> dict:
        config = self.cog.config.guild(guild)
        names = (
            "dry_run",
            "joinwatch_auto_role_id",
            "joinwatch_auto_role_timer_minutes",
            "joinwatch_auto_role_random_delay_enabled",
            "joinwatch_auto_role_random_delay_min_minutes",
            "joinwatch_auto_role_random_delay_max_minutes",
            "joinwatch_groups_enabled",
            "captcha_channel",
            "captcha_log_channel",
            "captcha_panel_channel_id",
            "captcha_panel_message_id",
        )
        values = await asyncio.gather(
            *(config.get_raw(name) for name in names)
        )
        return dict(zip(names, values, strict=True))

    async def _entry(self, member) -> dict | None:
        return await joinwatch_state.read_row(self.cog, member.guild, member.id, "pending_role")

    async def _save(self, member, entry: dict, *, expected: str | None = None) -> bool:
        written = await joinwatch_state.write_row(
            self.cog, member.guild, member.id, "pending_role", entry,
            expected_incident_id=expected, compare=expected is not None,
        )
        if not written:
            return False
        await self.persist_history(member.guild, member.id, entry)
        return True

    @staticmethod
    def _key(member, entry: dict) -> tuple:
        return (member.guild.id, member.id, entry["incident_id"], entry.get("failures", 0))

    @staticmethod
    def _result(status: str, entry: dict | None = None, **kwargs) -> VerificationResult:
        entry = entry or {}
        deadline = None
        if entry.get("expires_at") and not entry.get("test"):
            deadline = datetime.fromisoformat(entry["expires_at"])
        return VerificationResult(
            status,
            deadline=deadline,
            attempts_remaining=max(0, 2 - entry.get("failures", 0)),
            incident_id=entry.get("incident_id"),
            test_round=entry.get("test_round", 1),
            test_count=entry.get("test_count", 1),
            test_failed=entry.get("completion_outcome") == "failed",
            **kwargs,
        )

    async def eligibility(self, member) -> VerificationResult:
        return await self._eligibility(member, await self._settings(member.guild))

    async def eligibility_many(self, members) -> dict[int, VerificationResult]:
        members = tuple(members)
        if not members:
            return {}
        settings = await self._settings(members[0].guild)
        return {member.id: await self._eligibility(member, settings) for member in members}

    async def _eligibility(self, member, settings) -> VerificationResult:  # noqa: PLR0911 - explicit enrollment refusal outcomes
        if member.bot or await self.cog._is_protected_member(member):
            return VerificationResult("protected")
        rows = await joinwatch_state.rows_for_member(self.cog, member.guild, member.id)
        entry = rows.get("pending_role")
        if entry:
            return self._result("active", entry)
        if "pending_assignment" in rows:
            return VerificationResult("pending")
        role = member.guild.get_role(settings.get("joinwatch_auto_role_id"))
        if role is None:
            return VerificationResult("unavailable")
        if role in member.roles:
            return VerificationResult("ambiguous")
        if rows.get("verified") is not None:
            return VerificationResult("verified")
        if self.cog._missing_role_assignment_permission(member.guild, role):
            return VerificationResult("unavailable")
        if settings.get("dry_run"):
            return VerificationResult("dry_run")
        return VerificationResult("eligible")

    async def prepare_enrollment(self, member, *, source="wave", reasons=(), wave_id=None, test_mode=None):  # noqa: PLR0911 - cancellation and enrollment refusal outcomes
        if test_mode is not None and source != "test":
            raise ValueError("Custom questions require a CAPTCHA test")
        async with joinwatch_state.member_lock(self.cog, member.guild.id, member.id):
            if source == "wave" and (member.guild.id, wave_id) in self._cancelled_waves:
                return VerificationResult("unavailable")
            allowed = await self.eligibility(member)
            if allowed.status == "active":
                active = await self._entry(member)
                if active and active.get("challenge") and active.get("incident_id"):
                    self.preparation.request(
                        self._key(member, active), active["challenge"], priority=0
                    )
            if allowed.status not in ("eligible", "verified") or (
                allowed.status == "verified" and source != "test"
            ):
                return allowed
            key = (member.guild.id, member.id)
            entry = self._planned.get(key)
            if entry is None:
                if len(self._planned) >= PREPARED_ENROLLMENT_CAPACITY:
                    return VerificationResult("preparing")
                settings = await self._settings(member.guild)
                if source == "wave" and (member.guild.id, wave_id) in self._cancelled_waves:
                    return VerificationResult("unavailable")
                entry = {
                    "incident_id": secrets.token_hex(16),
                    "source": source,
                    "reasons": list(reasons),
                    "wave_id": wave_id,
                    "test": source == "test",
                    "captcha_enabled": True,
                    "role_id": settings["joinwatch_auto_role_id"],
                    "failures": 0,
                    "challenge": await test_challenges(test_mode),
                    "stage": 0,
                }
                self._planned[key] = entry
            elif (entry["source"] != source or entry.get("wave_id") != wave_id
                  or mode_for(entry["challenge"][0]) is not test_mode):
                return self._result("active", entry)
            preparation_key = self._key(member, entry)
            ready = self.preparation.get(preparation_key)
            if ready is None:
                if self.preparation.failed(preparation_key):
                    await self._audit(member, entry, discord_text("honeypot_joinwatch.verification.image_preparation_failed"))
                    if source == "wave":
                        self.preparation.forget(preparation_key)
                        return self._result("error", entry)
                self.preparation.request(preparation_key, entry["challenge"])
            return self._result("ready" if ready else "preparing", entry)

    async def cancel_wave_preparation(self, guild, wave_id) -> int:
        """Retire this wave's unactivated work without changing any active penalty."""
        self._cancelled_waves.add((guild.id, wave_id))
        pending = (await joinwatch_state.open_maps(self.cog, guild))["pending_assignment"]
        keys = {key for key, entry in self._planned.items()
                if key[0] == guild.id and entry.get("source") == "wave" and entry.get("wave_id") == wave_id}
        keys.update((guild.id, int(user_id)) for user_id, entry in pending.items()
                    if entry.get("source") == "wave" and entry.get("wave_id") == wave_id)
        cancelled = 0
        for key in keys:
            async with joinwatch_state.member_lock(self.cog, guild.id, key[1]):
                discarded = []
                entry = self._planned.get(key)
                if entry is not None and entry.get("source") == "wave" and entry.get("wave_id") == wave_id:
                    discarded.append(self._planned.pop(key))
                entry = await joinwatch_state.read_row(
                    self.cog, guild, key[1], "pending_assignment"
                )
                if entry is not None and entry.get("source") == "wave" and entry.get("wave_id") == wave_id:
                    discarded.append(entry)
                    await joinwatch_state.delete_pending_assignment(self.cog, guild, key[1])
                for entry in discarded:
                    preparation_key = (guild.id, key[1], entry["incident_id"], entry.get("failures", 0))
                    self._deleted_challenges.add(preparation_key)
                    self.preparation.forget(preparation_key)
                cancelled += bool(discarded)
        return cancelled

    async def enroll_prepared(self, member, *, source="wave", reasons=(), wave_id=None, moderator_id=None, test_count=1):  # noqa: PLR0911 - enrollment validation precedes effects
        async with joinwatch_state.member_lock(self.cog, member.guild.id, member.id):
            if source == "wave" and (member.guild.id, wave_id) in self._cancelled_waves:
                return VerificationResult("unavailable")
            allowed = await self.eligibility(member)
            if allowed.status not in ("eligible", "verified") or (
                allowed.status == "verified" and source != "test"
            ):
                return allowed
            key = (member.guild.id, member.id)
            entry = self._planned.get(key)
            if entry is None or entry["source"] != source or entry.get("wave_id") != wave_id:
                return VerificationResult("unavailable")
            preparation_key = self._key(member, entry)
            if self.preparation.get(preparation_key) is None:
                if source == "test":
                    # No background job retries an unstarted moderator test.
                    self._planned.pop(key)
                    self.preparation.forget(preparation_key)
                return self._result("preparing", entry)
            settings = await self._settings(member.guild)
            if settings.get("joinwatch_auto_role_id") != entry["role_id"]:
                self._planned.pop(key, None)
                return VerificationResult("unavailable")
            if not await self.cog._punitive_effect_allowed(member.guild):
                return VerificationResult("dry_run")
            now = datetime.now(timezone.utc)
            entry = dict(entry)
            duration = timedelta(minutes=settings.get("joinwatch_auto_role_timer_minutes", 1440))
            if source == "test":
                duration = TEST_LIFETIME
                entry.update(test_round=1, test_count=test_count)
            entry.setdefault("expires_at", (now + duration).isoformat())
            if moderator_id is not None:
                entry["enrollment_moderator"] = moderator_id
            entry.update(
                {
                    "verification_state": "enrolling",
                    "member_id": member.id,
                }
            )
            await self.capture_enrollment(member, entry)
            self._planned[key] = entry
            await joinwatch_state.store_pending_assignment(
                self.cog, member, entry["role_id"], now,
                expires_at=datetime.fromisoformat(entry["expires_at"]), incident=entry,
            )
            role = member.guild.get_role(entry["role_id"])
            try:
                await for_bot(self.cog.bot).run(Priority.ENFORCEMENT, member.add_roles, role, reason=discord_text("honeypot_joinwatch.verification.automated_account_status_update"))
            except discord.HTTPException as error:
                if getattr(error, "status", None) in (400, 403, 404):
                    await joinwatch_state.delete_pending_assignment(self.cog, member.guild, member.id, outcome="action_failed")
                    self._planned.pop(key, None)
                    self.preparation.forget(self._key(member, entry))
                    await self._audit(member, entry, discord_text("honeypot_joinwatch.verification.restriction_application_failed"))
                else:
                    await self._audit(member, entry, discord_text("honeypot_joinwatch.verification.restriction_outcome_needs_moderator_review"))
                return self._result("error", entry)
            entry.update(
                {
                    "verification_state": "active",
                    "applied_at": now.isoformat(),
                    "effect_at": datetime.now(timezone.utc).isoformat(),
                }
            )
            self.event(entry, "enrolled")
            await self._save(member, entry)
            await joinwatch_state.delete_pending_assignment(self.cog, member.guild, member.id)
            self._planned.pop(key, None)
            await self._record_enrollment(member.guild, entry)
            await self._audit(member, entry, discord_text("honeypot_joinwatch.verification.awaiting_verification"))
            return self._result("enrolled", entry)

    async def reconcile_failed_wave_assignment(self, guild, user_id, wave_id, incident_id, role_id):
        """Check Discord before retiring an unconfirmed assignment. Never replay a role change."""
        def owned(row):
            return (row.get("source") == "wave" and row.get("wave_id") == wave_id
                    and row.get("incident_id") == incident_id and row.get("role_id") == role_id)

        async with joinwatch_state.member_lock(self.cog, guild.id, user_id):
            try:
                member = await for_bot(self.cog.bot).run(Priority.ENFORCEMENT, guild.fetch_member, user_id)
            except discord.HTTPException as error:
                if getattr(error, "code", None) != UNKNOWN_MEMBER:
                    return "uncertain"
                member = None

            has_role = member is not None and any(role.id == role_id for role in member.roles)
            rows = await joinwatch_state.rows_for_member(self.cog, guild, user_id)
            active = rows.get("pending_role")
            pending = rows.get("pending_assignment")
            if pending and not owned(pending):
                return "uncertain"
            if active:
                return "enrolled" if owned(active) and has_role and active.get("verification_state") == "active" else "uncertain"
            if has_role:
                return "uncertain"
            if pending and not await self.finish(
                guild, user_id, pending, "action_failed", store_name="joinwatch_pending_role_assignments"
            ):
                return "uncertain"
            key = (guild.id, user_id)
            planned = self._planned.get(key)
            if planned and owned(planned):
                self._planned.pop(key)
            prep_key = (guild.id, user_id, incident_id, (pending or {}).get("failures", 0))
            self._deleted_challenges.add(prep_key)
            self.preparation.forget(prep_key)
            return "skipped"

    async def enroll_test(self, member, *, moderator_id=None, count=1, test_mode=None):
        existing = await self._entry(member)
        if existing and existing.get("test") and existing.get("failures", 0) >= MAX_ATTEMPTS:
            released = await self.release(
                member,
                incident_id=existing.get("incident_id"),
                outcome="test_reset",
                moderator_id=moderator_id,
            )
            if released.status != "complete":
                return released
        return await self.enroll_member(member, source="test", moderator_id=moderator_id, test_count=count, test_mode=test_mode)

    async def enroll_member(self, member, *, source, moderator_id, test_count=1, test_mode=None):
        result = await self.prepare_enrollment(member, source=source, reasons=(source,), test_mode=test_mode)
        if result.status == "preparing" and result.incident_id:
            await self.preparation.wait_for((member.guild.id, member.id, result.incident_id, 0))
        elif result.status != "ready":
            return result
        return await self.enroll_prepared(
            member, source=source, reasons=(source,), moderator_id=moderator_id, test_count=test_count
        )

    async def admit_existing_raid(self, member, role_id):
        """Add verification to an age or group restriction without resetting a live check."""
        async with joinwatch_state.member_lock(self.cog, member.guild.id, member.id):
            rows = await joinwatch_state.rows_for_member(self.cog, member.guild, member.id)
            active, pending = rows.get("pending_role"), rows.get("pending_assignment")
            entry = active or pending
            if not entry:
                return VerificationResult("preparing")
            if not await self.cog._punitive_effect_allowed(member.guild):
                return VerificationResult("dry_run")
            if entry.get("source") == "raid" and active and entry.get("verification_state") == "active":
                # On rejoin the role restoration owns the ping, even if the raid worker runs first
                rejoined = entry.get("restore_incident") or (
                    member.joined_at and member.joined_at > datetime.fromisoformat(entry["applied_at"])
                )
                return self._result("active" if rejoined else "enrolled", entry)
            if (entry.get("test") or entry.get("history_terminal") or entry.get("verification_state") in ("release_pending", "enrolling")
                    or entry.get("role_id") != role_id or entry.get("source", "join") not in ("join", "group")):
                return VerificationResult("skipped")
            if entry.get("captcha_enabled"):
                # Automatic assignments send their own invitation once the role is applied
                return self._result("active" if active else "awaiting_role", entry)
            await self.prepare_assignment(member, entry)
            await joinwatch_state.write_row(self.cog, member.guild, member.id,
                                            "pending_role" if active else "pending_assignment", entry)
            return self._result("existing" if active and not pending else "awaiting_role", entry)

    async def invite_after_assignment(self, member, role, entry, deadline, *, ban_on_expiry):
        """Notify only after the restriction and its live verification timer are saved."""
        if (entry.get("test") or entry.get("history_terminal") or entry.get("punishment_started_at")
                or entry.get("verification_state") == "release_pending" or entry.get("failures", 0) >= MAX_ATTEMPTS
                or deadline <= datetime.now(timezone.utc)):
            return
        guild = member.guild
        config = self.cog.config.guild(guild)
        channel_id = await config.get_raw("captcha_channel")
        channel = self.cog._get_text_channel_or_thread(guild, channel_id)
        panel_ready = (
            channel is not None and channel.guild.id == guild.id
            and channel_id == await config.get_raw("captcha_panel_channel_id")
            and await config.get_raw("captcha_panel_message_id")
            and captcha_commands.can_read_panel_after_assignment(channel, member, role)
        )
        if panel_ready and await captcha_commands.send_invitation(
            self.cog, channel, member, f"<t:{int(deadline.timestamp())}:R>", ban_on_expiry=ban_on_expiry,
        ):
            return
        await self.cog._record_operational_failure(
            guild.id, "joinwatch_invitation",
            discord_text("honeypot_joinwatch.history_and_groups.verification_is_active_for_but_i_couldn", uid=member.id),
        )

    async def prepare_assignment(self, member, incident: dict) -> None:
        """Prepare during the existing delay without changing either timestamp."""
        if not incident.get("incident_id"):
            incident["incident_id"] = secrets.token_hex(16)
        incident["captcha_enabled"] = True
        incident.setdefault("source", "join")
        incident.setdefault("reasons", ["age"])
        incident.setdefault("failures", 0)
        incident.setdefault("stage", 0)
        await self.capture_enrollment(member, incident)
        if "challenge" not in incident:
            incident["challenge"] = [generate_challenge(), generate_challenge()]
        self.preparation.request(self._key(member, incident), incident["challenge"])

    async def schedule_group(self, member):
        """Use JoinWatch's existing delayed-assignment executor for live cohorts."""
        async with joinwatch_state.member_lock(self.cog, member.guild.id, member.id):
            settings = await self._settings(member.guild)
            if not settings.get("joinwatch_groups_enabled"):
                return VerificationResult("unavailable")
            allowed = await self.eligibility(member)
            if allowed.status not in ("eligible", "active", "pending"):
                return allowed
            rows = await joinwatch_state.rows_for_member(self.cog, member.guild, member.id)
            existing = rows.get("pending_role")
            assignment = rows.get("pending_assignment")
            if existing or assignment:
                entry = dict(existing or assignment)
                newly_enabled = not entry.get("captcha_enabled")
                reasons = set(entry.get("reasons", []))
                reasons.add("group")
                entry["reasons"] = sorted(reasons)
                await self.prepare_assignment(member, entry)
                if existing:
                    await self._save(member, entry)
                    if newly_enabled and not assignment and await self.cog._punitive_effect_allowed(member.guild):
                        role = member.guild.get_role(entry["role_id"])
                        if role in member.roles:
                            action = await self.cog.config.guild(member.guild).get_raw("joinwatch_auto_role_action")
                            await self.invite_after_assignment(
                                member, role, entry, datetime.fromisoformat(entry["expires_at"]), ban_on_expiry=action == "ban",
                            )
                else:
                    await joinwatch_state.write_row(
                        self.cog, member.guild, member.id, "pending_assignment", entry
                    )
                return self._result("active" if existing else "pending", entry)
            if not await self._group_configuration_ready(member.guild):
                return VerificationResult("unavailable")
            now = datetime.now(timezone.utc)
            expires_at = now + timedelta(
                minutes=settings.get("joinwatch_auto_role_timer_minutes", 1440)
            )
            delay = 0
            if settings.get("joinwatch_auto_role_random_delay_enabled"):
                minimum = max(1, settings.get("joinwatch_auto_role_random_delay_min_minutes", 1))
                maximum = max(
                    minimum, settings.get("joinwatch_auto_role_random_delay_max_minutes", 10)
                )
                delay = random.randint(minimum, maximum)
            incident = joinwatch_state.build_incident(
                member,
                now=now,
                expires_at=expires_at,
                account_age_hours=max(1, int((now - member.created_at).total_seconds() / 3600)),
            )
            incident.update({"source": "group", "reasons": ["group"]})
            await self.prepare_assignment(member, incident)
            await joinwatch_state.store_pending_assignment(
                self.cog,
                member,
                settings["joinwatch_auto_role_id"],
                now + timedelta(minutes=delay),
                expires_at=expires_at,
                incident=incident,
            )
            return self._result("scheduled", incident)

    async def _group_configuration_ready(self, guild) -> bool:
        try:
            await self.check_configuration(guild)
        except ValueError:
            await self.cog._record_operational_failure(
                guild.id, "joinwatch_group_configuration",
                discord_text("honeypot_joinwatch.verification.live_group_enrollment_stopped_because_captcha_configuration"),
            )
            return False
        return True

    async def check_scheduled_group_assignment(self, guild, user_id, entry) -> bool:
        """Discard an unfulfilled group-only assignment if its verification route is gone."""
        if (entry.get("test") or entry.get("applied_at")
                or entry.get("restore_incident") or "age" in entry.get("reasons", [])):
            return True
        if await self._group_configuration_ready(guild):
            return True
        await joinwatch_state.delete_pending_assignment(self.cog, guild, user_id)
        if entry.get("incident_id"):
            self.preparation.forget((guild.id, user_id, entry["incident_id"], entry.get("failures", 0)))
        return False

    async def _finished_check_result(self, member, entry, now):
        if entry.get("verification_state") == "release_pending":
            if entry.get("completion_outcome") == "expired":
                return VerificationResult("test_expired")
            return await self._release_locked(member, entry)
        # The minute loop releases expired tests. An open question must stop immediately.
        if joinwatch_state.test_expired(entry, now):
            return VerificationResult("test_expired")
        return None

    async def start(self, member, *, now=None) -> VerificationResult:  # noqa: PLR0911 - active incident guards precede session exposure
        now = now or datetime.now(timezone.utc)
        async with joinwatch_state.member_lock(self.cog, member.guild.id, member.id):
            entry = await self._entry(member)
            if entry is not None and entry.get("history_terminal"):
                return self._result("complete_restricted" if entry.get("independent_restriction") else "complete", entry)
            if entry is None or not entry.get("captcha_enabled"):
                return VerificationResult("unavailable")
            if result := await self._finished_check_result(member, entry, now):
                return result
            if member.bot or await self.cog._is_protected_member(member):
                return self._result("protected", entry)
            if not entry.get("test") and datetime.fromisoformat(entry["expires_at"]) <= now:
                return self._result("unavailable", entry)
            if entry.get("failures", 0) >= MAX_ATTEMPTS:
                return self._result("locked", entry)
            existing_id = entry.get("incident_id")
            entry.setdefault("incident_id", secrets.token_hex(16))
            entry.setdefault("stage", 0)
            if "challenge" not in entry:
                entry["challenge"] = [generate_challenge(), generate_challenge()]
            key = self._key(member, entry)
            questions = self.preparation.get(key)
            if questions is None:
                await self._save(member, entry)
                if self.preparation.failed(key):
                    await self._infrastructure_failure(member, entry, "preparation_failed")
                    await self._audit(member, entry, discord_text("honeypot_joinwatch.verification.image_preparation_failed"))
                self.preparation.request(key, entry["challenge"], priority=0)
                return self._result("preparing", entry)
            session_expiry = entry.get("session_expires_at")
            if (
                not entry.get("session_id")
                or not session_expiry
                or datetime.fromisoformat(session_expiry) <= now
            ):
                entry["session_id"] = secrets.token_hex(16)
                self.event(entry, "started", now=now)
            entry["session_expires_at"] = (now + QUESTION_TIMEOUT).isoformat()
            if not await self._save(member, entry, expected=existing_id):
                return VerificationResult("stale")
            return self._result(
                "question",
                entry,
                question=questions[question_index(entry)],
                session_id=entry["session_id"],
                stage=entry["stage"],
            )

    async def submit(self, member, session_id, stage, choice, *, now=None) -> VerificationResult:  # noqa: PLR0911 - atomic validation and attempt outcomes
        now = now or datetime.now(timezone.utc)
        async with joinwatch_state.member_lock(self.cog, member.guild.id, member.id):
            entry = await self._entry(member)
            if (
                entry is None
                or not entry.get("captcha_enabled")
                or entry.get("session_id") != session_id
                or entry.get("stage", 0) != stage
            ):
                return VerificationResult("stale")
            if result := await self._finished_check_result(member, entry, now):
                return result
            if entry.get("failures", 0) >= MAX_ATTEMPTS:
                return self._result("locked", entry)
            if (
                not entry.get("session_expires_at")
                or datetime.fromisoformat(entry["session_expires_at"]) <= now
                or (not entry.get("test") and datetime.fromisoformat(entry["expires_at"]) <= now)
            ):
                return self._result("stale", entry)
            if member.bot or await self.cog._is_protected_member(member):
                return self._result("protected", entry)
            if not await self.cog._punitive_effect_allowed(member.guild):
                return self._result("dry_run", entry)
            if choice not in range(6) or isinstance(choice, bool):
                return self._result("stale", entry)
            if choice != entry["challenge"][question_index(entry)]["answer"]:
                return await self._incorrect_answer(member, entry, now)
            more_rounds = entry.get("test") and entry.get("test_round", 1) < entry.get("test_count", 1)
            if entry.get("test") and (stage == 0 or more_rounds) and mode_for(entry["challenge"][0]):
                return await self._advance_test(member, entry, now)
            if stage == 0:
                key = self._key(member, entry)
                await self.preparation.wait_for(key)
                questions = self.preparation.get(key)
                if questions is None:
                    self.preparation.request(key, entry["challenge"], priority=0)
                    return self._result("preparing", entry)
                self._begin_second_question(entry, now)
                await self._save(member, entry, expected=entry["incident_id"])
                return self._result(
                    "question", entry, question=questions[1], session_id=session_id, stage=1
                )
            if more_rounds:
                return await self._next_test_round(member, entry, now)
            entry["verification_state"] = "release_pending"
            entry["completion_outcome"] = "passed"
            self.event(entry, "passed", now=now)
            await self._save(member, entry, expected=entry["incident_id"])
            return await self._release_locked(member, entry)

    async def _incorrect_answer(self, member, entry, now):
        old_key = self._key(member, entry)
        previous = entry["challenge"][question_index(entry)]
        entry["failures"] = entry.get("failures", 0) + 1
        entry["stage"] = 0
        entry.pop("session_id", None)
        entry.pop("session_expires_at", None)
        entry.pop("challenge", None)
        exhausted = entry["failures"] >= MAX_ATTEMPTS
        if not exhausted:
            entry["challenge"] = await test_challenges(mode_for(previous), previous=previous)
        elif entry.get("test"):
            entry.update(verification_state="release_pending", completion_outcome="failed")
        self.event(entry, "locked" if exhausted else "incorrect", now=now)
        if not await self._save(member, entry, expected=entry["incident_id"]):
            return VerificationResult("stale")
        self.preparation.forget(old_key)
        if not exhausted:
            self.preparation.request(self._key(member, entry), entry["challenge"], priority=0)
            return self._result("incorrect", entry)
        if entry.get("test"):
            return await self._release_locked(member, entry)
        await self._audit(member, entry, discord_text("honeypot_joinwatch.verification.failed"))
        return self._result("locked", entry)

    async def _advance_test(self, member, entry, now):
        old_key = self._key(member, entry)
        await self.preparation.wait_for(old_key)
        questions = self.preparation.get(old_key)
        upcoming = questions[1] if questions and len(questions) > 1 else None
        if entry["stage"] == 0:
            self._begin_second_question(entry, now)
        else:
            self._begin_round(entry, now)
        entry["challenge"] = await advance_test(
            entry["challenge"], last=entry["stage"] == 1 and entry["test_round"] == entry["test_count"]
        )
        if not await self._save(member, entry, expected=entry["incident_id"]):
            return VerificationResult("stale")
        self.preparation.forget(old_key)
        return await self._show_test_question(member, entry, upcoming)

    def _begin_second_question(self, entry, now):
        entry["stage"] = 1
        entry["session_expires_at"] = (now + QUESTION_TIMEOUT).isoformat()
        self.event(entry, "stage_passed", now=now)

    def _begin_round(self, entry, now):
        entry.update(
            test_round=entry["test_round"] + 1,
            failures=0,
            stage=0,
            session_id=secrets.token_hex(16),
            session_expires_at=(now + QUESTION_TIMEOUT).isoformat(),
        )
        self.event(entry, "started", now=now)

    async def _next_test_round(self, member, entry, now):
        self.preparation.forget(self._key(member, entry))
        self._begin_round(entry, now)
        entry["challenge"] = [generate_challenge(), generate_challenge()]
        if not await self._save(member, entry, expected=entry["incident_id"]):
            return VerificationResult("stale")
        return await self._show_test_question(member, entry)

    async def _show_test_question(self, member, entry, upcoming=None):
        key = self._key(member, entry)
        queued = self.preparation.request(key, entry["challenge"], priority=0, first=upcoming)
        if upcoming is None:
            if queued:
                await self.preparation.wait_for(key)
            questions = self.preparation.get(key)
            if not questions:
                return self._result("preparing", entry)
            upcoming = questions[0]
        return self._result(
            "question", entry, question=upcoming, session_id=entry["session_id"], stage=entry["stage"]
        )

    async def _interrupted_manual_assignment(self, guild, user_id):
        entry = await joinwatch_state.read_row(self.cog, guild, user_id, "pending_assignment")
        if entry and entry.get("source") in ("manual", "raid") and entry.get("verification_state") == "enrolling":
            return entry
        return None

    async def _resolve_interrupted_manual(self, member, moderator_id, reason):
        entry = await self._interrupted_manual_assignment(member.guild, member.id)
        if entry is None:
            return VerificationResult("stale")
        try:
            current = await for_bot(self.cog.bot).run(Priority.ENFORCEMENT, member.guild.fetch_member, member.id)
        except discord.HTTPException:
            return VerificationResult("unavailable")
        if any(role.id == entry["role_id"] for role in current.roles):
            return VerificationResult("role_review")
        entry.update(completion_moderator=moderator_id, completion_reason=reason)
        if not await self.finish(member.guild, member.id, entry, "manual", store_name="joinwatch_pending_role_assignments"):
            return VerificationResult("unavailable")
        self._planned.pop((member.guild.id, member.id), None)
        self.preparation.forget(self._key(member, entry))
        return VerificationResult("complete")

    async def release(
        self, member, *, incident_id=None, outcome="manual", moderator_id=None, reason=None
    ):
        async with joinwatch_state.member_lock(self.cog, member.guild.id, member.id):
            entry = await self._entry(member)
            if entry is None and outcome == "manual" and incident_id is None and moderator_id is not None:
                return await self._resolve_interrupted_manual(member, moderator_id, reason)
            if entry is None or (
                incident_id is not None and entry.get("incident_id") != incident_id
            ):
                return VerificationResult("stale")
            if not await self.cog._punitive_effect_allowed(member.guild):
                return self._result("dry_run", entry)
            entry.setdefault("incident_id", secrets.token_hex(16))
            entry.update(
                {
                    "verification_state": "release_pending",
                    "completion_outcome": "failed" if entry.get("completion_outcome") == "failed" else outcome,
                    "completion_moderator": moderator_id,
                    "completion_reason": reason,
                }
            )
            await self._save(member, entry)
            return await self._release_locked(member, entry)

    @staticmethod
    def _completion_status(entry):
        outcome = entry.get("completion_outcome", "manual")
        if outcome == "expired":
            return discord_text("honeypot_joinwatch.verification.test_expired")
        if outcome == "failed":
            return discord_text(
                "honeypot_joinwatch.verification.test_failed",
                current=reprlib.repr(entry.get("test_round", 1)),
                total=reprlib.repr(entry.get("test_count", 1)),
            )
        if outcome == "passed":
            return discord_text("honeypot_joinwatch.verification.passed")
        if not entry.get("history_terminal"):
            return discord_text("honeypot_joinwatch.verification.release_pending")
        return discord_text("honeypot_joinwatch.verification.completed", completion_outcome=outcome)

    async def _release_locked(self, member, entry):
        if not await self.cog._punitive_effect_allowed(member.guild):
            return self._result("dry_run", entry)
        role = member.guild.get_role(entry["role_id"])
        if (entry["role_id"] not in entry.get("manual_role_reasons", [])
                and role is not None and role in member.roles):
            store = getattr(self.cog, "_case_store", None)
            if store is not None:
                await asyncio.to_thread(store.transfer_joinwatch_role_to_pending_case,
                    member.guild.id, member.id, entry["role_id"], datetime.now(timezone.utc))
        retained = await self._independent_role_reason(member, entry["role_id"])
        needs_removal = role is not None and role in member.roles and not retained
        if needs_removal and not await self._remove_restriction(member, role, entry):
            await self._infrastructure_failure(member, entry, "release_failed")
            await self._audit(
                member, entry, self._completion_status(entry),
                role_status=discord_text("honeypot_joinwatch.verification.restriction_release_failed"),
            )
            return self._result("release_pending", entry)
        if not entry.get("test") and entry.get("completion_outcome") == "passed":
            await joinwatch_state.write_row(
                self.cog,
                member.guild,
                member.id,
                "verified",
                {
                    "incident_id": entry["incident_id"],
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                },
            )
        entry["independent_restriction"] = retained
        await joinwatch_state.delete_pending_assignment(self.cog, member.guild, member.id)
        await self.finish(member.guild, member.id, entry, entry.get("completion_outcome", "manual"))
        self.preparation.forget(self._key(member, entry))
        await self._audit(
            member,
            entry,
            self._completion_status(entry)
            + (discord_text("honeypot_joinwatch.verification.an_independent_restriction_remains") if retained else ""),
            role_status=discord_text("honeypot_joinwatch.verification.role_retained_label", role_id=entry["role_id"]) if retained else discord_text("honeypot_joinwatch.verification.removed"),
        )
        return self._result("complete_restricted" if retained else "complete", entry)

    async def _remove_restriction(self, member, role, entry):
        if self.cog._missing_role_assignment_permission(member.guild, role):
            return False
        outcome = entry.get("completion_outcome")
        if outcome == "expired":
            reason = discord_text("honeypot_joinwatch.verification.test_expired")
        elif outcome == "failed":
            reason = discord_text("honeypot_joinwatch.verification.test_ended")
        else:
            reason = discord_text("honeypot_joinwatch.verification.account_verification_completed")
        try:
            await for_bot(self.cog.bot).run(Priority.ENFORCEMENT, member.remove_roles, role, reason=reason)
        except (discord.HTTPException, discord.RateLimited, aiohttp.ClientError, OSError, asyncio.TimeoutError):
            return False
        return True

    async def _independent_role_reason(self, member, role_id):
        entry = await self._entry(member)
        if entry and role_id in entry.get("manual_role_reasons", []):
            return True
        store = getattr(self.cog, "_case_store", None)
        if store is None:
            return False
        return await asyncio.to_thread(
            store.role_required_by_case, member.guild.id, member.id, role_id
        )

    async def _record_enrollment(self, guild, entry):
        if entry.get("source") == "wave" and not entry.get("test"):
            await asyncio.to_thread(
                self.cog._case_store.record_wave_enrollment,
                guild.id,
                datetime.fromisoformat(entry["effect_at"]),
                entry["incident_id"],
            )

    async def inspect(self, member, *, include_interrupted=False) -> dict | None:
        active = await self.inspect_id(member.guild, member.id)
        if active is None and include_interrupted:
            pending = await self._interrupted_manual_assignment(member.guild, member.id)
            if pending:
                return {"verification_state": "enrolling", "role_id": pending["role_id"],
                        "next_step": discord_text("honeypot_joinwatch.verification.review_the_restriction_role_and_run_the")}
        return active

    async def inspect_id(self, guild, user_id) -> dict | None:
        entry = await joinwatch_state.read_row(self.cog, guild, user_id, "pending_role")
        if entry is None:
            return None
        projection = {
            key: entry.get(key)
            for key in (
                "incident_id",
                "source",
                "wave_id",
                "role_id",
                "verification_state",
                "test",
                "failures",
                "expires_at",
            )
        }
        if entry.get("test"):
            projection.update(test_round=entry.get("test_round", 1), test_count=entry.get("test_count", 1))
        key = (guild.id, user_id, entry.get("incident_id"), entry.get("failures", 0))
        projection["ready"] = bool(entry.get("incident_id") and self.preparation.get(key))
        return projection

    async def release_id(
        self,
        guild,
        user_id,
        *,
        incident_id=None,
        outcome="rollback",
        moderator_id=None,
        reason=None,
    ):
        confirmed, member = await self._confirm_membership(guild, user_id)
        if not confirmed:
            return VerificationResult("unavailable")
        if member is not None:
            return await self.release(
                member,
                incident_id=incident_id,
                outcome=outcome,
                moderator_id=moderator_id,
                reason=reason,
            )
        async with joinwatch_state.member_lock(self.cog, guild.id, user_id):
            entry = await joinwatch_state.read_row(self.cog, guild, user_id, "pending_role")
            if entry is None or (
                incident_id is not None and entry.get("incident_id") != incident_id
            ):
                return VerificationResult("stale")
            return await self._finish_absent(
                guild, user_id, entry, outcome, moderator_id=moderator_id, reason=reason
            )

    async def _confirm_membership(self, guild, user_id):
        """Tell a departed member apart from a failed lookup."""
        try:
            return True, await resolve_member(self.cog.bot, guild, user_id)
        except (discord.HTTPException, discord.RateLimited, aiohttp.ClientError, OSError, asyncio.TimeoutError):
            log.warning("Could not confirm a CAPTCHA member's presence in guild %s", guild.id, exc_info=True)
            return False, None

    async def _finish_absent(self, guild, user_id, entry, outcome, *, moderator_id=None, reason=None):
        """Close a check whose member is gone, so there is no role to remove. Caller holds member_lock."""
        await joinwatch_state.delete_pending_assignment(self.cog, guild, user_id)
        entry.update(completion_outcome=outcome, completion_moderator=moderator_id, completion_reason=reason)
        await self.finish(guild, user_id, entry, outcome)
        self._forget_challenge(guild.id, user_id, entry)
        entry["captcha_status"] = self._completion_status(entry)
        await joinwatch_publication.publish_joinwatch_incident(
            self.cog, guild, entry, discord_text("honeypot_joinwatch.activity.left_server")
        )
        return self._result("complete", entry)

    async def end_departed_test(self, guild, user_id) -> None:
        """End a test once its member is confirmed gone. Real checks keep their deadline."""
        async with joinwatch_state.member_lock(self.cog, guild.id, user_id):
            entry = await joinwatch_state.read_row(self.cog, guild, user_id, "pending_role")
            if entry is None or not entry.get("test") or entry.get("history_terminal"):
                return
            confirmed, member = await self._confirm_membership(guild, user_id)
            if confirmed and member is None:
                await self._finish_absent(guild, user_id, entry, "left")

    async def _audit(self, member, entry, text, *, role_status=None):
        settings = await self._settings(member.guild)
        channel = self.cog._get_text_channel_or_thread(
            member.guild, entry.get("alert_channel_id") or settings.get("captcha_log_channel")
        )
        if channel is None or not self.cog._channel_is_private(member.guild, channel):
            return
        entry.setdefault("member_id", member.id)
        entry.setdefault("account_age_hours", max(0, int((datetime.now(timezone.utc) - member.created_at).total_seconds() // 3600)))
        entry["captcha_status"] = text
        # Preserve CAPTCHA status when other JoinWatch events refresh the same embed.
        updates = {
            key: entry[key] for key in ("member_id", "account_age_hours", "captcha_status")
        }
        for kind in ("pending_role", "pending_assignment"):
            current = await joinwatch_state.read_row(
                self.cog, member.guild, member.id, kind
            )
            if current is not None and current.get("incident_id") == entry.get("incident_id"):
                current.update(updates)
                await joinwatch_state.write_row(
                    self.cog,
                    member.guild,
                    member.id,
                    kind,
                    current,
                    expected_incident_id=entry.get("incident_id"),
                    compare=True,
                )
        role = member.guild.get_role(entry["role_id"])
        if role_status is None:
            role_status = discord_text("honeypot_joinwatch.verification.not_confirmed")
            if entry.get("verification_state") == "active" or (role is not None and role in member.roles):
                if entry.get("verification_state") != "release_pending" and entry.get("expires_at"):
                    deadline = int(datetime.fromisoformat(entry["expires_at"]).timestamp())
                    role_status = discord_text("honeypot_joinwatch.verification.role_applied_until", role_id=entry["role_id"], deadline=deadline)
                else:
                    role_status = discord_text("honeypot_joinwatch.verification.role_applied", role_id=entry["role_id"])
        await joinwatch_publication.publish_joinwatch_incident(
            self.cog, member.guild, entry, role_status, destination=channel, member=member,
        )

    async def configuration_issues(self, guild, *, require_panel=True, restored_roles=()) -> tuple[str, ...]:
        settings = await self._settings(guild)
        issues = []
        role_id = settings.get("joinwatch_auto_role_id")
        role = guild.get_role(role_id) if role_id else None
        if role is None:
            issues.append(discord_text("honeypot_joinwatch.verification.configure_the_joinwatch_auto_role"))
        elif missing := self.cog._missing_role_assignment_permission(guild, role):
            issues.append(missing)
        for channel_id, label, private in (
            (settings.get("captcha_channel"), discord_text("honeypot_joinwatch.verification.captcha_channel"), False),
            (settings.get("captcha_log_channel"), discord_text("honeypot_joinwatch.verification.captcha_moderator_log"), True),
        ):
            channel = (
                self.cog._get_text_channel_or_thread(guild, channel_id) if channel_id else None
            )
            if channel is None:
                issues.append(discord_text("honeypot_joinwatch.verification.configure_the", label=label))
                continue
            if private and not self.cog._channel_is_private(guild, channel):
                issues.append(discord_text("honeypot_joinwatch.verification.the_captcha_moderator_log_must_be_private"))
            missing = self.cog._missing_channel_permissions(
                guild,
                channel,
                send_messages=True,
                read_history=not private,
                attach_files=not private,
                embed_links=private,
            )
            if missing:
                issues.append(missing)
            if not private:
                for required_id in {role_id, *restored_roles} - {None}:
                    required_role = guild.get_role(required_id)
                    if required_role is None:
                        continue
                    access = channel.permissions_for(required_role)
                    if not (access.view_channel and access.read_message_history):
                        issues.append(discord_text("honeypot_joinwatch.verification.joinwatch_role_must_be_able_to_view", required_id=required_id))
        if require_panel and (issue := await self._panel_issue(guild, settings)):
            issues.append(issue)
        return tuple(issues)

    async def _panel_issue(self, guild, settings):
        channel_id = settings.get("captcha_panel_channel_id")
        channel = self.cog._get_text_channel_or_thread(guild, channel_id) if channel_id else None
        message_id = settings.get("captcha_panel_message_id")
        if channel is None or channel_id != settings.get("captcha_channel") or message_id is None:
            return discord_text("honeypot_joinwatch.verification.publish_a_verify_panel_in_the_configured")
        try:
            message = await for_bot(self.cog.bot).run(Priority.BACKGROUND, channel.fetch_message, message_id)
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return discord_text("honeypot_joinwatch.verification.the_verify_panel_is_unavailable_check_permissions")
        components = [child for row in message.components for child in row.children]
        if not any(
            getattr(child, "custom_id", None) == "honeypot:captcha:verify" for child in components
        ):
            return discord_text("honeypot_joinwatch.verification.the_saved_verify_panel_has_no_verify")
        return None

    async def check_configuration(self, guild) -> None:
        issues = await self.configuration_issues(guild)
        if issues:
            raise ValueError("\n".join(issues))

    async def restore(self):
        started = self.cog.bot.uptime.replace(tzinfo=timezone.utc)
        recovered = await bot_activity.last_recovery(self.cog.bot, self.cog._support.config)
        guilds = approved_guilds(self.cog.bot)
        self._startup_grace_pending = {guild.id: _StartupTimers(started, recovered) for guild in guilds}
        for guild in guilds:
            await self.prepare_timers(guild)

    async def _restore_guild(self, guild):
        queued = []
        await self.settle_history(guild, adopt=True)
        pending = (await joinwatch_state.open_maps(self.cog, guild))["pending_role"]
        for user_id, entry in pending.items():
            if entry.get("history_terminal"):
                continue
            member = guild.get_member(int(user_id))
            if member is None:
                await self.end_departed_test(guild, int(user_id))
                continue
            if entry.get("verification_state") == "release_pending":
                await self.start(member)
            elif entry.get("challenge") and entry.get("incident_id"):
                queued.append((self._key(member, entry), entry["challenge"]))
            if entry.get("effect_at"):
                await self._record_enrollment(guild, entry)
        self._start_fill(queued)

    def timers_blocked(self, guild):
        restore = getattr(self.cog, "_joinwatch_restore_task", None)
        return guild.id in self._startup_grace_pending or (restore is not None and not restore.done())

    @staticmethod
    def _unfinished(entry):
        return isinstance(entry, dict) and not (
            entry.get("test") or entry.get("history_terminal")
            or entry.get("punishment_started_at")
            or entry.get("verification_state") == "release_pending"
        )

    async def _startup_incidents(self, guild, startup):
        open_cases = await joinwatch_state.open_maps(self.cog, guild)
        incidents = {}
        captcha_roles = set()
        for kind in ("pending_role", "pending_assignment"):
            for user_key, entry in open_cases[kind].items():
                if not self._unfinished(entry):
                    continue
                enrolled_at = (entry.get("history") or {}).get("enrolled_at")
                enrolled = datetime.fromisoformat(enrolled_at) if enrolled_at else None
                if enrolled and enrolled >= startup.started:
                    continue
                missing_role = entry.get("captcha_enabled") and guild.get_role(entry["role_id"]) is None
                if entry.get("captcha_enabled") and not missing_role:
                    captcha_roles.add(entry["role_id"])
                if not missing_role:
                    # An interrupted recovery still owes grace only to pre-outage cases
                    recovered = startup.recovered
                    if recovered is None or (enrolled and enrolled >= recovered):
                        continue
                    grace_until = entry.get("startup_grace_until")
                    if grace_until and datetime.fromisoformat(grace_until) >= recovered + STARTUP_GRACE:
                        continue
                incidents.setdefault(int(user_key), set()).add(entry["incident_id"])
        return incidents, captcha_roles

    async def prepare_timers(self, guild) -> bool:
        """Keep restored timers blocked until CAPTCHA and durable grace are ready."""
        startup = self._startup_grace_pending.get(guild.id)
        if startup is None:
            return True
        if getattr(guild, "unavailable", False):
            return False
        try:
            if not startup.restored:
                await self._restore_guild(guild)
                startup.restored = True
            incidents, captcha_roles = await self._startup_incidents(guild, startup)
            if captcha_roles:
                issues = await self.configuration_issues(guild, restored_roles=captcha_roles)
                if issues:
                    raise ValueError(", ".join(issues))
            grace_until = datetime.now(timezone.utc) + STARTUP_GRACE if startup.recovered else None
            protected = await self._protect_startup_deadlines(guild, incidents, grace_until)
        except Exception as error:
            reason = str(error)
            if startup.error != reason:
                startup.error = reason
                log.exception("JoinWatch timer startup is blocked for guild %s", guild.id)
                try:
                    await self.cog._record_operational_failure(
                        guild.id, "joinwatch_startup_grace", discord_text("honeypot_joinwatch.verification.joinwatch_timer_startup_is_blocked", reason=reason)
                    )
                except Exception:
                    log.exception("Could not report blocked JoinWatch startup for guild %s", guild.id)
            return False
        del self._startup_grace_pending[guild.id]
        if protected:
            log.info("Restored JoinWatch timers for %s accounts in guild %s until at least %s",
                     len(protected), guild.id, grace_until.isoformat())
            await self._publish_startup_grace(guild, len(protected), grace_until)
        return True

    async def _protect_startup_deadlines(self, guild, incidents, grace_until):
        protected = set()
        for user_id, incident_ids in incidents.items():
            async with joinwatch_state.member_lock(self.cog, guild.id, user_id):
                rows = await joinwatch_state.rows_for_member(self.cog, guild, user_id)
                for kind, store_name in (("pending_role", "joinwatch_pending_roles"),
                                         ("pending_assignment", "joinwatch_pending_role_assignments")):
                    entry = rows.get(kind)
                    if not self._unfinished(entry) or entry.get("incident_id") not in incident_ids:
                        continue
                    if entry.get("captcha_enabled") and guild.get_role(entry["role_id"]) is None:
                        if not await self.finish(guild, user_id, entry, "role_missing", store_name=store_name):
                            raise RuntimeError(discord_text("honeypot_joinwatch.verification.could_not_close_a_restored_joinwatch_case"))
                        continue
                    if grace_until is None:
                        continue
                    deadline = grace_until
                    if entry.get("expires_at"):
                        deadline = max(deadline, datetime.fromisoformat(entry["expires_at"]))
                    entry["expires_at"] = deadline.isoformat()
                    entry["startup_grace_until"] = grace_until.isoformat()
                    self.event(entry, "startup_grace", now=grace_until - STARTUP_GRACE)
                    if not await self.persist_history(guild, user_id, entry, store_name=store_name):
                        raise RuntimeError(discord_text("honeypot_joinwatch.verification.could_not_save_restored_joinwatch_deadlines"))
                    protected.add(user_id)
        return protected

    async def _publish_startup_grace(self, guild, count, grace_until):
        try:
            channel_id = await self.cog.config.guild(guild).get_raw("captcha_log_channel")
            channel = self.cog._get_text_channel_or_thread(guild, channel_id) if channel_id else None
            if channel is not None and self.cog._channel_is_private(guild, channel):
                await for_bot(self.cog.bot).send_message(Priority.REPLY, channel,
                    discord_text("honeypot_joinwatch.verification.joinwatch_restarted_active_verification_deadline_s_are", count=count, grace_until=grace_until),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        except Exception:
            log.exception("Could not publish JoinWatch startup grace for guild %s", guild.id)

    async def _settle_test(self, guild, user_id, entry, now, *, adopt, store_name):
        """Restore the fixed deadline or end an overdue test under the member lock."""
        if adopt:
            # Older tests stored an unused JoinWatch ban deadline.
            start = entry.get("applied_at") or (entry.get("history") or {}).get("enrolled_at") or now.isoformat()
            deadline = datetime.fromisoformat(start) + TEST_LIFETIME
            entry.update(applied_at=start, expires_at=deadline.isoformat())
        if not joinwatch_state.test_expired(entry, now):
            await self.persist_history(guild, user_id, entry, store_name=store_name)
            return
        interrupted = store_name == "joinwatch_pending_role_assignments"
        if interrupted:
            # A restart or an uncertain Discord response can interrupt role assignment.
            key = (guild.id, user_id)
            planned = self._planned.get(key)
            if planned and planned["incident_id"] == entry.get("incident_id"):
                self._planned.pop(key)
                self._forget_challenge(guild.id, user_id, entry)
            active = await joinwatch_state.read_row(self.cog, guild, user_id, "pending_role")
            if active:
                # The active incident owns the role and handles its own release.
                if active.get("incident_id") != entry.get("incident_id"):
                    await self.finish(guild, user_id, entry, "expired", store_name=store_name)
                return
        # Persist release work before dropping an interrupted assignment or contacting Discord.
        releasing = entry.get("verification_state") == "release_pending"
        if not releasing:
            entry.update(verification_state="release_pending", completion_outcome="expired")
        if not releasing or interrupted or adopt or entry.get("history_events"):
            await self.persist_history(guild, user_id, entry)
        if interrupted:
            await joinwatch_state.delete_pending_assignment(self.cog, guild, user_id)
        confirmed, member = await self._confirm_membership(guild, user_id)
        if not confirmed:
            return
        if member is None:
            await self._finish_absent(guild, user_id, entry, "left")
        # Waiting for dry run to end is not a new moderation action each minute.
        elif not await self.cog.config.guild(guild).get_raw("dry_run"):
            await self._release_locked(member, entry)

    async def settle_history(self, guild, *, adopt=False, tests_only=False):
        now = datetime.now(timezone.utc)
        open_cases = await joinwatch_state.open_maps(self.cog, guild)
        for store_name in ("joinwatch_pending_role_assignments", "joinwatch_pending_roles"):
            kind = joinwatch_state.kind_for_store(store_name)
            for user_id, saved in open_cases[kind].items():
                needs_history = (
                    adopt or saved.get("history_terminal") or saved.get("history_events") or saved.get("punishment_started_at")
                )
                if (tests_only or not needs_history) and not joinwatch_state.test_expired(saved, now):
                    continue
                async with joinwatch_state.member_lock(self.cog, guild.id, int(user_id)):
                    current = await joinwatch_state.read_row(self.cog, guild, int(user_id), kind)
                    if current is None or (tests_only and not current.get("test")):
                        continue
                    entry = dict(current)
                    if entry.get("history_terminal"):
                        await self.finish(guild, int(user_id), entry,
                                          entry["history_terminal"], store_name=store_name)
                    elif entry.get("test"):
                        await self._settle_test(guild, int(user_id), entry, now, adopt=adopt, store_name=store_name)
                    elif entry.get("punishment_started_at"):
                        await self.recover_punishment(guild, int(user_id), entry, store_name=store_name)
                    else:
                        await self.persist_history(guild, int(user_id), entry, store_name=store_name)

    async def recover_punishment(self, guild, user_id, entry, *, store_name):
        sanctions = self.cog.sanctions
        if sanctions is None or not sanctions.enabled(guild.id):
            return None
        action = entry["pre_action"]["action"]
        if action == "warning":
            request_id = f"{joinwatch_state.sanction_request_id(entry, user_id, 'kick')}:kick-avoidance"
        else:
            request_id = joinwatch_state.sanction_request_id(entry, user_id, action)
        number = await sanctions.completed_case(guild.id, request_id, user_id)
        outcome = "action_uncertain"
        if number is not None:
            entry["modlog_case_number"] = number
            outcome = {"kick": "timer_kicked", "ban": "timer_banned", "warning": "member_absent"}[action]
        await self.finish(guild, user_id, entry, outcome, store_name=store_name)
        return outcome

    async def enable_existing(self, guild) -> int:
        """Explicit moderator admission of existing timers, never a startup action."""
        queued = []
        count = 0
        pending = (await joinwatch_state.open_maps(self.cog, guild))["pending_role"]
        for user_id in pending:
            async with joinwatch_state.member_lock(self.cog, guild.id, int(user_id)):
                entry = await joinwatch_state.read_row(
                    self.cog, guild, int(user_id), "pending_role"
                )
                if entry is None:
                    continue
                entry["captcha_enabled"] = True
                entry.setdefault("incident_id", secrets.token_hex(16))
                entry.setdefault("stage", 0)
                if entry.get("failures", 0) < MAX_ATTEMPTS:
                    if "challenge" not in entry:
                        entry["challenge"] = [generate_challenge(), generate_challenge()]
                    queued.append(
                        (
                            (
                                guild.id,
                                int(user_id),
                                entry["incident_id"],
                                entry.get("failures", 0),
                            ),
                            entry["challenge"],
                        )
                    )
                await joinwatch_state.write_row(
                    self.cog, guild, int(user_id), "pending_role", entry
                )
                count += 1
        self._start_fill(queued)
        return count

    def _start_fill(self, entries):
        if (
            not entries
            or self.preparation.closed
            or getattr(self.cog, "_unloading", False)
        ):
            return
        task = asyncio.create_task(self._fill_preparation(entries))
        self._fill_tasks.add(task)
        task.add_done_callback(self._fill_tasks.discard)

    async def _fill_preparation(self, entries):
        for key, descriptors in entries:
            if (
                self.preparation.closed
                or getattr(self.cog, "_unloading", False)
            ):
                return
            if key in self._deleted_challenges:
                continue
            while not self.preparation.request(key, descriptors):
                if (
                    self.preparation.closed
                    or getattr(self.cog, "_unloading", False)
                ):
                    return
                await self.preparation.wait()
                if (
                    self.preparation.closed
                    or getattr(self.cog, "_unloading", False)
                ):
                    return
                if key in self._deleted_challenges:
                    break

    async def redact_user_context(self, user_id):
        """Erase optional snapshots without changing restriction or challenge state."""
        guilds = {guild.id: guild for guild in self.cog.bot.guilds}
        all_guilds = getattr(self.cog.config, "all_guilds", None)
        if callable(all_guilds):
            for guild_id in await all_guilds():
                guilds.setdefault(int(guild_id), SimpleNamespace(id=int(guild_id)))
        for guild in guilds.values():
            async with joinwatch_state.member_lock(self.cog, guild.id, user_id):
                await joinwatch_state.redact_member_context(self.cog, guild, user_id)
                planned = self._planned.get((guild.id, user_id))
                if isinstance(planned, dict) and isinstance(planned.get("history"), dict):
                    planned["history"]["profile"] = None
                    planned["history"]["activity"] = None
        await joinwatch_state.redact_sqlite_user_context(self.cog, user_id)
        await asyncio.to_thread(self.cog._case_store.redact_verification_user_context, user_id)

    async def delete_user_data(self, user_id):
        guilds = {guild.id: guild for guild in self.cog.bot.guilds}
        all_guilds = getattr(self.cog.config, "all_guilds", None)
        if callable(all_guilds):
            for guild_id in await all_guilds():
                guilds.setdefault(int(guild_id), SimpleNamespace(id=int(guild_id)))
        for guild in guilds.values():
            async with joinwatch_state.member_lock(self.cog, guild.id, user_id):
                await self._drop_member_rows(guild, user_id)
                self._planned.pop((guild.id, user_id), None)
            # Remove actor references from active state as well as the archive.
            # Otherwise the next outcome update would restore the erased identity.
            await self._scrub_moderator_references(guild, user_id)
        await self._delete_sqlite_live_rows(user_id)
        await asyncio.to_thread(self.cog._case_store.delete_verification_history, user_id=user_id)

    async def _drop_member_rows(self, guild, user_id) -> None:
        rows = await joinwatch_state.rows_for_member(self.cog, guild, user_id)
        for entry in rows.values():
            self._forget_challenge(guild.id, user_id, entry)
        for kind in ("verified", "pending_role", "pending_assignment"):
            await joinwatch_state.delete_row(self.cog, guild, int(user_id), kind)

    async def _scrub_moderator_references(self, guild, user_id) -> None:
        deleted = int(user_id)
        pending = await joinwatch_state.open_maps(self.cog, guild)
        member_ids = []
        seen = set()
        for entries in pending.values():
            for member_id in entries:
                try:
                    parsed = int(member_id)
                except (TypeError, ValueError):
                    continue
                if parsed == deleted or parsed in seen:
                    continue
                seen.add(parsed)
                member_ids.append(parsed)
        for member_id in member_ids:
            async with joinwatch_state.member_lock(self.cog, guild.id, member_id):
                for kind in ("pending_role", "pending_assignment"):
                    current = await joinwatch_state.read_row(self.cog, guild, member_id, kind)
                    if not isinstance(current, dict) or not joinwatch_state._clear_moderator_fields(
                        current, deleted
                    ):
                        continue
                    await joinwatch_state.write_row(self.cog, guild, member_id, kind, current)

    async def _delete_sqlite_live_rows(self, user_id) -> None:
        """Erase active and inactive SQLite copies, including guilds using Config."""
        store = getattr(self.cog, "_case_store", None)
        if store is None:
            return
        guild_ids = set()
        if hasattr(store, "live_guild_ids"):
            guild_ids.update(await asyncio.to_thread(store.live_guild_ids, int(user_id)))
        if hasattr(store, "pending_guild_ids"):
            guild_ids.update(await asyncio.to_thread(store.pending_guild_ids))
        for guild_id in guild_ids:
            async with joinwatch_state.member_lock(self.cog, guild_id, int(user_id)):
                await joinwatch_state.delete_sqlite_member(self.cog, guild_id, int(user_id))
            await joinwatch_state.scrub_sqlite_moderators(self.cog, guild_id, int(user_id))

    def _forget_challenge(self, guild_id, user_id, entry) -> None:
        if not isinstance(entry, dict) or not entry.get("incident_id"):
            return
        key = (guild_id, int(user_id), entry["incident_id"], entry.get("failures", 0))
        self._deleted_challenges.add(key)
        self.preparation.forget(key)

    async def delete_guild_data(self, guild):
        names = (
            "joinwatch_pending_roles",
            "joinwatch_pending_role_assignments",
            "joinwatch_verified_members",
        )
        store = getattr(self.cog, "_case_store", None)
        async with joinwatch_state._source_lock(self.cog):
            config = self.cog.config.guild(guild)
            if store is not None and hasattr(store, "config_maps"):
                for entries in (await asyncio.to_thread(store.config_maps, guild.id)).values():
                    for user_id, entry in entries.items():
                        self._forget_challenge(guild.id, user_id, entry)
            for name in names:
                entries = await config.get_raw(name, default={})
                if isinstance(entries, dict):
                    for user_id, entry in entries.items():
                        self._forget_challenge(guild.id, user_id, entry)
                await config.clear_raw(name)
            for key in tuple(self._planned):
                if key[0] == guild.id:
                    self._planned.pop(key)
            if store is not None and hasattr(store, "delete_guild"):
                await joinwatch_state.finish_thread(store.delete_guild, guild.id)
        await asyncio.to_thread(self.cog._case_store.delete_verification_history, guild_id=guild.id)

    async def close(self):
        self._planned.clear()
        self._deleted_challenges.clear()
        for task in tuple(self._fill_tasks):
            task.cancel()
        await asyncio.gather(*self._fill_tasks, return_exceptions=True)
        self._fill_tasks.clear()
        await self.preparation.close()
        self._cancelled_waves.clear()
