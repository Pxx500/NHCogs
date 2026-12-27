"""Frozen moderator-confirmed historical waves owned by JoinWatch."""

from __future__ import annotations

import asyncio
import copy
import math
import uuid
from dataclasses import asdict
from datetime import datetime, timedelta, timezone

import discord

from NHCogs.command_reply import expire_message
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as discord_text
from NHCogs.storage import finish_thread

from . import joinwatch_state
from .captcha_views import INVITATION_LIFETIME_SECONDS, VerifyPanelView
from .joinwatch_groups import (
    PREVIEW_LIFETIME_MINUTES,
    GroupCriteria,
    historical_matches,
    utc_timestamp,
)
from .settings import DEFAULTS

WAVE_BATCH_SIZE = 5
WAVE_INTERVAL_SECONDS = 10
WAVE_RETENTION_DAYS = 90
# This value is persisted and identifies restriction failures for reconciliation.
RESTRICTION_OUTCOME_UNCERTAIN = "Restriction outcome needs moderator reconciliation"
NOTIFICATION_TEXT = discord_text("honeypot_joinwatch.waves.please_complete_the_verification_below")
CRITICAL_CONFIGURATION = (
    "joinwatch_auto_role_id", "joinwatch_auto_role_timer_minutes", "joinwatch_auto_role_action",
    "joinwatch_auto_role_enabled",
    "captcha_channel", "captcha_log_channel", "captcha_panel_channel_id", "captcha_panel_message_id", "dry_run",
)
ACTIVE_WAVE_STATUSES = {"running", "paused", "rolling_back"}
ALREADY_HANDLED = {"active", "pending", "verified"}
SETTLED_ENTRY_STATUSES = {"notified", "notification_unknown", "skipped", "released", "error"}


class JoinwatchWaves:
    """Freeze candidates, pace execution, and release only exact owned incidents."""

    def __init__(self, cog):
        self.cog = cog
        self._locks: dict[int, asyncio.Lock] = {}
        self._tick_locks: dict[int, asyncio.Lock] = {}
        self._idle_guilds: dict[int, int] = {}

    def _case_coord(self):
        return getattr(self.cog._case_store, "_coord", None)

    def _lock(self, guild):
        return self._locks.setdefault(guild.id, asyncio.Lock())

    async def _configuration(self, guild):
        group = self.cog.config.guild(guild)
        return {
            name: await group.get_raw(name, default=DEFAULTS[name])
            for name in CRITICAL_CONFIGURATION
        }

    async def _records(self, guild):
        return await asyncio.to_thread(self.cog._case_store.get_joinwatch_waves, guild.id)

    async def _history(self, guild):
        return await asyncio.to_thread(self.cog._case_store.all_observations, guild.id)

    async def _save(self, guild, record):
        is_running = record.get("status") == "running"
        if is_running:
            self._idle_guilds.pop(guild.id, None)
        try:
            await finish_thread(self.cog._case_store.save_joinwatch_wave, guild.id, record)
        finally:
            if is_running:
                self._idle_guilds.pop(guild.id, None)

    async def status(self, guild, wave_id):
        record = (await self._records(guild)).get(wave_id)
        if record is None:
            raise ValueError(discord_text("honeypot_joinwatch.waves.this_wave_is_no_longer_available"))
        return record

    @staticmethod
    def _authorize(record, moderator_id, can_manage_messages):
        if record["moderator_id"] != moderator_id or not can_manage_messages:
            raise PermissionError(discord_text("honeypot_joinwatch.waves.only_the_moderator_who_opened_this_preview"))

    async def preview(self, guild, criteria: GroupCriteria, moderator_id, *, now=None, persist=True):
        observed = now or datetime.now(timezone.utc)
        history = await self._history(guild)
        if not history["observations"] and persist:
            raise ValueError(discord_text("honeypot_joinwatch.waves.import_first_join_history_before_preparing_a"))
        matching = await asyncio.to_thread(historical_matches, history, criteria)
        record = {
            "id": uuid.uuid4().hex, "moderator_id": moderator_id, "status": "preview",
            "criteria": asdict(criteria), "created_at": observed.isoformat(),
            "expires_at": (observed + timedelta(minutes=PREVIEW_LIFETIME_MINUTES)).isoformat(),
            "history_revision": history.get("import_revision", 0),
            "configuration": await self._configuration(guild),
            "sources": copy.deepcopy(history["sources"]),
            "source": ", ".join(item["source"] for item in history["sources"]) or discord_text("honeypot_joinwatch.waves.live_observations"),
            "complete": bool(history["sources"]) and all(item["complete"] for item in history["sources"]),
            "matching_present": 0, "already": 0, "excluded": 0, "new": 0,
            "excluded_reasons": {}, "targets": [], "entries": {},
            "notifications": {"batch_size": WAVE_BATCH_SIZE, "interval_seconds": WAVE_INTERVAL_SECONDS},
        }
        lifecycle = self.cog._joinwatch_verification
        records = await self._records(guild)
        reserved = {uid for wave in records.values() if wave["status"] in ACTIVE_WAVE_STATUSES
                    for uid in wave["targets"]}
        present = [member for uid in matching if (member := guild.get_member(uid)) is not None]
        eligibility = await lifecycle.eligibility_many(present)
        for member in present:
            uid = member.id
            record["matching_present"] += 1
            result = eligibility[uid]
            if result.status in ALREADY_HANDLED or str(uid) in reserved:
                record["already"] += 1
            elif result.status != "eligible":
                record["excluded"] += 1
                record["excluded_reasons"][str(uid)] = result.status
            else:
                record["targets"].append(str(uid))
        record["new"] = len(record["targets"])
        record["notifications"]["estimated_seconds"] = math.ceil(record["new"] / WAVE_BATCH_SIZE) * WAVE_INTERVAL_SECONDS
        if persist:
            async with self._lock(guild):
                await self._save(guild, record)
        return record

    async def validate_preview(self, guild, record, moderator_id, can_manage_messages, *, now=None):
        self._authorize(record, moderator_id, can_manage_messages)
        observed = now or datetime.now(timezone.utc)
        if utc_timestamp(record["expires_at"]) <= observed:
            raise ValueError(discord_text("honeypot_joinwatch.waves.this_preview_expired_prepare_a_fresh_preview"))
        history = await self._history(guild)
        if record["history_revision"] != history.get("import_revision", 0):
            raise ValueError(discord_text("honeypot_joinwatch.waves.imported_history_changed_prepare_a_fresh_preview"))
        if record["configuration"] != await self._configuration(guild):
            raise ValueError(discord_text("honeypot_joinwatch.waves.verification_settings_changed_prepare_a_fresh_preview"))

    async def confirm(self, guild, wave_id, moderator_id, can_manage_messages, *, now=None):
        async with self._lock(guild):
            record = await self.status(guild, wave_id)
            self._authorize(record, moderator_id, can_manage_messages)
            if record["status"] != "preview":
                return record
            await self.validate_preview(guild, record, moderator_id, can_manage_messages, now=now)
            await self.cog._joinwatch_verification.check_configuration(guild)
            if any(wave["status"] in ACTIVE_WAVE_STATUSES for wave in (await self._records(guild)).values()):
                raise ValueError(discord_text("honeypot_joinwatch.waves.another_historical_wave_owns_the_queue_finish"))
            record["status"] = "running" if record["targets"] else "completed"
            record["confirmed_at"] = (now or datetime.now(timezone.utc)).isoformat()
            record["entries"] = {uid: {"status": "queued"} for uid in record["targets"]}
            await self._save(guild, record)
            return record

    async def cancel(self, guild, wave_id, moderator_id, can_manage_messages, *, now=None):
        async with self._lock(guild):
            record = await self.status(guild, wave_id)
            self._authorize(record, moderator_id, can_manage_messages)
            if record["status"] == "preview":
                record["status"] = "cancelled"
                await self._save(guild, record)
            return record

    async def pause(self, guild, wave_id, moderator_id, can_manage_messages, *, now=None):
        async with self._lock(guild):
            record = await self.status(guild, wave_id)
            self._authorize(record, moderator_id, can_manage_messages)
            if record["status"] == "running":
                record["status"] = "paused"
                await self._save(guild, record)
            return record

    async def finish(self, guild, wave_id, moderator_id, can_manage_messages, *, now=None):
        """Close a completed wave's controls without settling its member restrictions."""
        async with self._lock(guild):
            record = await self.status(guild, wave_id)
            self._authorize(record, moderator_id, can_manage_messages)
            if record["status"] == "finished":
                return record
            if record["status"] != "completed":
                raise ValueError(discord_text("honeypot_joinwatch.waves.wait_for_the_wave_to_complete_before"))
            record["status"] = "finished"
            record.pop("rollback", None)
            await self._save(guild, record)
            return record

    async def resume(self, guild, wave_id, moderator_id, can_manage_messages, *, now=None):
        async with self._lock(guild):
            record = await self.status(guild, wave_id)
            self._authorize(record, moderator_id, can_manage_messages)
            if record["status"] != "paused":
                return record
            if record["configuration"] != await self._configuration(guild):
                raise ValueError(discord_text("honeypot_joinwatch.waves.verification_settings_changed_restore_the_confirmed_configuration"))
            await self.cog._joinwatch_verification.check_configuration(guild)
            await self._reconcile(guild, record)
            for uid, entry in record["entries"].items():
                if entry["status"] in {"uncertain", "notifying", "enrolling", "releasing"}:
                    await self._save(guild, record)
                    raise ValueError(discord_text("honeypot_joinwatch.waves.an_interrupted_effect_for_member_needs_moderator", uid=uid))
            record["status"] = "running"
            record.pop("error", None)
            record.pop("rollback", None)
            await self._save(guild, record)
            return record

    async def _reconcile(self, guild, record):
        for uid, entry in record["entries"].items():
            if entry["status"] == "notifying" or entry.get("reason") == "notification_outcome_unknown":
                entry.update(status="notification_unknown", reason="notification_outcome_unknown")
                continue
            if entry["status"] not in {"uncertain", "enrolling"}:
                continue
            if (entry.get("reason") == "error" and entry.get("incident_id")
                    and record.get("error") == RESTRICTION_OUTCOME_UNCERTAIN):
                outcome = await self.cog._joinwatch_verification.reconcile_failed_wave_assignment(
                    guild, int(uid), record["id"], entry.get("incident_id"), record["configuration"]["joinwatch_auto_role_id"]
                )
                if outcome == "skipped":
                    entry.update(status="skipped", reason="restriction_not_applied")
                elif outcome == "enrolled":
                    entry.update(status="enrolled")
                    entry.pop("reason", None)
                continue
            member = guild.get_member(int(uid))
            active = await self.cog._joinwatch_verification.inspect(member) if member else None
            if active and active.get("incident_id") == entry.get("incident_id") and active.get("wave_id") == record["id"] and active.get("source") == "wave" and any(role.id == active["role_id"] for role in member.roles):
                entry["status"] = "enrolled"

    async def attach_message(self, guild, wave_id, channel_id, message_id):
        async with self._lock(guild):
            record = await self.status(guild, wave_id)
            record.update(channel_id=channel_id, message_id=message_id)
            await self._save(guild, record)

    async def detach_message(self, guild, wave_id, channel_id, message_id):
        async with self._lock(guild):
            await finish_thread(
                self.cog._case_store.detach_joinwatch_wave_message, guild.id, wave_id, channel_id, message_id
            )

    async def restore(self, guild):
        coord = self._case_coord()
        async with self._lock(guild):
            before_gen = self._snapshot_idle_generation(guild.id, coord)
            records = await self._records(guild)
            for record in records.values():
                if record["status"] in {"running", "rolling_back"}:
                    record["status"] = "paused"
                # The ephemeral confirmation view does not survive a restart
                record.pop("rollback", None)
                for entry in record["entries"].values():
                    if entry["status"] in {"enrolling", "notifying", "releasing"}:
                        if entry["status"] == "notifying":
                            entry["reason"] = "notification_outcome_unknown"
                        entry["status"] = "uncertain"
                        record["error"] = discord_text("honeypot_joinwatch.waves.interrupted_effect_needs_moderator_reconciliation")
                await self._save(guild, record)
            if not records:
                self._mark_guild_idle(guild.id, coord, before_gen)
            else:
                self._idle_guilds.pop(guild.id, None)
            return list(records.values())

    async def _advance(self, guild, wave_id, uid, *, activate=True, now=None):
        lifecycle = self.cog._joinwatch_verification
        member = guild.get_member(int(uid))
        result_status = "absent" if member is None else (await lifecycle.eligibility(member)).status
        async with self._lock(guild):
            record = await self.status(guild, wave_id)
            if record["configuration"] != await self._configuration(guild):
                record.update(status="paused", error=discord_text("honeypot_joinwatch.waves.verification_settings_changed"))
                await self._save(guild, record)
            if record["status"] != "running":
                return False
            entry = record["entries"][uid]
            if result_status != "eligible":
                entry.update(status="skipped", reason=result_status)
                await self._save(guild, record)
                return False
            entry["status"] = "preparing"
            await self._save(guild, record)
        prepared = await lifecycle.prepare_enrollment(member, source="wave", reasons=("group",), wave_id=wave_id)
        async with self._lock(guild):
            record = await self.status(guild, wave_id)
            if record["status"] != "running" or prepared.status == "preparing":
                return False
            entry = record["entries"][uid]
            if record["configuration"] != await self._configuration(guild):
                record.update(status="paused", error=discord_text("honeypot_joinwatch.waves.verification_settings_changed"))
                await self._save(guild, record)
                return False
            if prepared.status != "ready" or not activate:
                if prepared.status != "ready":
                    record.update(status="paused", error=discord_text("honeypot_joinwatch.waves.question_preparation", status=prepared.status))
                    await self._save(guild, record)
                return False
            await lifecycle.check_configuration(guild)
            # Persist before any role effect. A crash here is never silently retried.
            entry.update(status="enrolling", incident_id=prepared.incident_id)
            record["last_batch_at"] = (now or datetime.now(timezone.utc)).isoformat()
            await self._save(guild, record)
            result = await lifecycle.enroll_prepared(member, source="wave", reasons=("group",), wave_id=wave_id)
            if result.status == "enrolled":
                entry.update(status="enrolled", incident_id=result.incident_id)
            elif result.status in ALREADY_HANDLED or result.status in {"protected", "absent"}:
                entry.update(status="skipped", reason=result.status)
            else:
                entry.update(status="uncertain", reason=result.status)
                record.update(status="paused", error=RESTRICTION_OUTCOME_UNCERTAIN)
            await self._save(guild, record)
            return result.status == "enrolled"

    async def _notification_targets(self, guild, record):
        selected = []
        for uid, entry in record["entries"].items():
            if entry["status"] != "enrolled":
                continue
            member = guild.get_member(int(uid))
            active = await self.cog._joinwatch_verification.inspect(member) if member else None
            if not active or active["incident_id"] != entry["incident_id"] or active.get("wave_id") != record["id"]:
                entry.update(status="skipped", reason="no_longer_active_or_ready")
            elif not active.get("ready"):
                await self.cog._joinwatch_verification.prepare_enrollment(member, source="wave", reasons=("group",), wave_id=record["id"])
            elif not any(role.id == active["role_id"] for role in member.roles):
                entry.update(status="uncertain", reason="active_role_missing")
                record.update(status="paused", error=discord_text("honeypot_joinwatch.waves.an_active_restriction_needs_moderator_reconciliation"))
                break
            else:
                selected.append(uid)
            if len(selected) == WAVE_BATCH_SIZE:
                break
        return selected

    async def _notify(self, guild, wave_id, *, now=None) -> bool:
        async with self._lock(guild):
            record = await self.status(guild, wave_id)
            if record["status"] != "running":
                return False
            selected = await self._notification_targets(guild, record)
            if record["status"] != "running":
                await self._save(guild, record)
                return False
            await self.cog._joinwatch_verification.check_configuration(guild)
            if not selected:
                await self._save(guild, record)
                return False
            channel = guild.get_channel(record["configuration"]["captcha_channel"])
            if channel is None:
                record.update(status="paused", error=discord_text("honeypot_joinwatch.waves.verification_channel_unavailable"))
                await self._save(guild, record)
                return False
            for uid in selected:
                record["entries"][uid]["status"] = "notifying"
            record["last_batch_at"] = (now or datetime.now(timezone.utc)).isoformat()
            await self._save(guild, record)
            content = " ".join(f"<@{uid}>" for uid in selected) + "\n" + NOTIFICATION_TEXT
            kwargs = {"allowed_mentions": discord.AllowedMentions(
                everyone=False, roles=False, users=[discord.Object(id=int(uid)) for uid in selected], replied_user=False)}
            # The same persistent Verify handler handles invitations and the main panel.
            kwargs["view"] = VerifyPanelView(self.cog)
            try:
                message = await for_bot(self.cog.bot).send_message(Priority.REPLY, channel, content, **kwargs)
                expire_message(self.cog.bot, message, INVITATION_LIFETIME_SECONDS)
            except Exception:
                for uid in selected:
                    record["entries"][uid].update(status="uncertain", reason="notification_outcome_unknown")
                record.update(status="paused", error=discord_text("honeypot_joinwatch.waves.notification_outcome_unknown_do_not_retry_the"))
                await self._save(guild, record)
                raise
            for uid in selected:
                record["entries"][uid].update(status="notified", notification_message_id=message.id)
            await self._save(guild, record)
            return True

    def _is_guild_idle(self, guild_id: int, coord) -> bool:
        idle_gen = self._idle_guilds.get(guild_id)
        if idle_gen is None:
            return False
        if coord is None:
            return True
        with coord.state_lock:
            return (
                coord.wave_in_flight.get(guild_id, 0) == 0
                and coord.wave_generations.get(guild_id, 0) == idle_gen
            )

    @staticmethod
    def _snapshot_idle_generation(guild_id: int, coord) -> int | None:
        if coord is None:
            return -1
        with coord.state_lock:
            if coord.wave_in_flight.get(guild_id, 0) > 0:
                return None
            return coord.wave_generations.get(guild_id, 0)

    def _mark_guild_idle(self, guild_id: int, coord, before_gen: int | None) -> None:
        if before_gen is None:
            return
        if coord is None:
            self._idle_guilds[guild_id] = -1
            return
        with coord.state_lock:
            if (
                coord.wave_in_flight.get(guild_id, 0) == 0
                and coord.wave_generations.get(guild_id, 0) == before_gen
            ):
                self._idle_guilds[guild_id] = before_gen

    async def tick(self, guild, *, now=None, on_error_pause=None):
        async def pause_on_error(record, message):
            record.update(status="paused", error=message)
            await self._save(guild, record)
            if on_error_pause is not None:
                on_error_pause(record)

        coord = self._case_coord()
        if self._is_guild_idle(guild.id, coord):
            return None
        tick_lock = self._tick_locks.setdefault(guild.id, asyncio.Lock())
        if tick_lock.locked():
            return None
        async with tick_lock:
            observed = now or datetime.now(timezone.utc)
            async with self._lock(guild):
                before_gen = self._snapshot_idle_generation(guild.id, coord)
                record = next((wave for wave in (await self._records(guild)).values() if wave["status"] == "running"), None)
                if record is None:
                    self._mark_guild_idle(guild.id, coord, before_gen)
                    return None
                self._idle_guilds.pop(guild.id, None)
                cooling_down = bool(record.get("last_batch_at")) and (observed - utc_timestamp(record["last_batch_at"])).total_seconds() < WAVE_INTERVAL_SECONDS
                if record["configuration"] != await self._configuration(guild):
                    record.update(status="paused", error=discord_text("honeypot_joinwatch.waves.verification_settings_changed"))
                    await self._save(guild, record)
                    return record
                try:
                    await self.cog._joinwatch_verification.check_configuration(guild)
                except Exception:
                    await pause_on_error(
                        record, discord_text("honeypot_joinwatch.waves.verification_configuration_is_unavailable")
                    )
                    raise
                queued = [] if any(entry["status"] == "enrolled" for entry in record["entries"].values()) else [uid for uid, entry in record["entries"].items() if entry["status"] in {"queued", "preparing"}][:WAVE_BATCH_SIZE]
            try:
                activated = False
                for uid in queued:
                    activated = await self._advance(guild, record["id"], uid, activate=not cooling_down, now=now) or activated
                notified = await self._notify(guild, record["id"], now=now) if not cooling_down else False
            except Exception:
                async with self._lock(guild):
                    failed = await self.status(guild, record["id"])
                    await pause_on_error(
                        failed, discord_text("honeypot_joinwatch.waves.wave_execution_failed_check_moderator_diagnostics")
                    )
                raise
            async with self._lock(guild):
                record = await self.status(guild, record["id"])
                # Preparation uses the pause between batches without consuming it.
                if activated or notified:
                    record["last_batch_at"] = (now or datetime.now(timezone.utc)).isoformat()
                if record["status"] == "running" and all(entry["status"] in SETTLED_ENTRY_STATUSES for entry in record["entries"].values()):
                    record.update(status="completed", completed_at=observed.isoformat())
                await self._save(guild, record)
                return record

    async def rollback_preview(self, guild, wave_id, moderator_id, can_manage_messages, *, now=None):
        async with self._lock(guild):
            record = await self.status(guild, wave_id)
            self._authorize(record, moderator_id, can_manage_messages)
            if record["status"] == "finished":
                raise ValueError(discord_text("honeypot_joinwatch.waves.this_wave_is_finished_and_can_no"))
            if record["status"] not in {"running", "paused", "completed"}:
                raise ValueError(discord_text("honeypot_joinwatch.waves.rollback_confirmation_expired_or_changed"))
            targets = []
            for uid, entry in record["entries"].items():
                active = await self.cog._joinwatch_verification.inspect_id(guild, int(uid))
                if active and active.get("wave_id") == wave_id and active["incident_id"] == entry.get("incident_id"):
                    targets.append({"user_id": uid, "incident_id": active["incident_id"]})
            token = uuid.uuid4().hex
            record["rollback"] = {"token": token, "targets": targets,
                                  "expires_at": ((now or datetime.now(timezone.utc)) + timedelta(minutes=PREVIEW_LIFETIME_MINUTES)).isoformat()}
            if record["status"] == "running":
                record["status"] = "paused"
            await self._save(guild, record)
            return {"id": wave_id, "rollback_count": len(targets), "confirmation_token": token}

    @staticmethod
    def _take_rollback(record, confirmation_token, now):
        if record["status"] == "finished":
            raise ValueError(discord_text("honeypot_joinwatch.waves.this_wave_is_finished_and_can_no"))
        rollback = record.get("rollback")
        if (record["status"] not in {"paused", "completed"} or not rollback
                or rollback["token"] != confirmation_token
                or utc_timestamp(rollback["expires_at"]) <= (now or datetime.now(timezone.utc))):
            raise ValueError(discord_text("honeypot_joinwatch.waves.rollback_confirmation_expired_or_changed"))
        return record.pop("rollback")

    async def cancel_rollback(self, guild, wave_id, moderator_id, can_manage_messages, confirmation_token, *, now=None):
        async with self._lock(guild):
            record = await self.status(guild, wave_id)
            self._authorize(record, moderator_id, can_manage_messages)
            self._take_rollback(record, confirmation_token, now)
            await self._save(guild, record)
            return record

    async def rollback(self, guild, wave_id, moderator_id, can_manage_messages, confirmation_token, *, now=None):
        async with self._lock(guild):
            record = await self.status(guild, wave_id)
            self._authorize(record, moderator_id, can_manage_messages)
            rollback = self._take_rollback(record, confirmation_token, now)
            record["status"] = "rolling_back"
            await self._save(guild, record)
            await self.cog._joinwatch_verification.cancel_wave_preparation(guild, wave_id)
            for target in rollback["targets"]:
                uid = target["user_id"]
                active = await self.cog._joinwatch_verification.inspect_id(guild, int(uid))
                if not active or active.get("wave_id") != wave_id or active["incident_id"] != target["incident_id"]:
                    continue
                record["entries"][uid]["status"] = "releasing"
                await self._save(guild, record)
                try:
                    result = await self.cog._joinwatch_verification.release_id(guild, int(uid), incident_id=target["incident_id"], outcome="rollback")
                except Exception:
                    record.update(status="paused", error=discord_text("honeypot_joinwatch.waves.rollback_outcome_needs_moderator_reconciliation"))
                    record["entries"][uid]["status"] = "uncertain"
                    await self._save(guild, record)
                    raise
                if result.status not in {"released", "retained", "complete", "complete_restricted", "completed", "verified", "stale"}:
                    record["entries"][uid].update(status="uncertain", reason=result.status)
                    record.update(status="paused", error=discord_text("honeypot_joinwatch.waves.rollback_release_needs_moderator_reconciliation"))
                    await self._save(guild, record)
                    return record
                record["entries"][uid]["status"] = "released"
                await self._save(guild, record)
            record.update(status="rolled_back", completed_at=(now or datetime.now(timezone.utc)).isoformat())
            await self._save(guild, record)
            return record

    async def delete_user(self, guild, user_id):
        async with self._lock(guild):
            records = await self._records(guild)
            uid = str(user_id)
            for record in records.values():
                if record["moderator_id"] == user_id:
                    record["moderator_id"] = 0
                    if record["status"] == "running":
                        record.update(status="paused", error=discord_text("honeypot_joinwatch.waves.wave_moderator_data_was_deleted"))
                record["targets"] = [target for target in record["targets"] if target != uid]
                record["entries"].pop(uid, None)
                record["excluded_reasons"].pop(uid, None)
                if "rollback" in record:
                    record["rollback"]["targets"] = [target for target in record["rollback"]["targets"] if target["user_id"] != uid]
                await self._save(guild, record)

    async def delete_guild(self, guild):
        async with self._lock(guild):
            await finish_thread(self.cog._case_store.clear_joinwatch_auxiliary, guild.id)
            self._idle_guilds.pop(guild.id, None)

    async def prune(self, guild, *, now=None):
        observed = now or datetime.now(timezone.utc)
        cutoff = observed - timedelta(days=WAVE_RETENTION_DAYS)
        async with self._lock(guild):
            records = await self._records(guild)
            active_roles = (await joinwatch_state.open_maps(self.cog, guild))["pending_role"]
            owned_waves = {entry.get("wave_id") for entry in active_roles.values()}
            stale = [key for key, record in records.items()
                     if key not in owned_waves and ((record["status"] in {"preview", "cancelled"} and utc_timestamp(record["expires_at"]) < observed)
                     or (record["status"] in {"completed", "finished", "rolled_back"} and utc_timestamp(record.get("completed_at", record["created_at"])) < cutoff))]
            for key in stale:
                await asyncio.to_thread(self.cog._case_store.delete_joinwatch_wave, guild.id, key)
            return len(stale)
