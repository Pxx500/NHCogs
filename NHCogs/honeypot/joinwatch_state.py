"""Persisted incident and timer state for JoinWatch."""

from __future__ import annotations

import asyncio
import logging
import typing
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial

import discord

from ..storage import finish_thread

log = logging.getLogger("red.Honeypot")

_LIVE_KINDS = ("verified", "pending_role", "pending_assignment")
_LEGACY_KIND_CONFIG = {
    "verified": "joinwatch_verified_members",
    "pending_role": "joinwatch_pending_roles",
    "pending_assignment": "joinwatch_pending_role_assignments",
}
_STORE_KIND = {config_key: kind for kind, config_key in _LEGACY_KIND_CONFIG.items()}
LEGACY_CONFIG_KEYS = frozenset(_LEGACY_KIND_CONFIG.values())

JOINWATCH_RETRY_DELAY_MINUTES = 1
JOINWATCH_MAX_RETRIES = 5


@asynccontextmanager
async def member_lock(cog, guild_id: int, member_id: int):
    """Serialize timer, verification, and shared-role effects for one member."""
    locks = getattr(cog, "_joinwatch_member_locks", None)
    if locks is None:
        locks = cog._joinwatch_member_locks = {}
    owners = getattr(cog, "_joinwatch_lock_owners", None)
    if owners is None:
        owners = cog._joinwatch_lock_owners = {}
    key = (guild_id, member_id)
    task = asyncio.current_task()
    if owners.get(key) is task:
        yield
        return
    async with locks.setdefault(key, asyncio.Lock()):
        owners[key] = task
        try:
            yield
        finally:
            owners.pop(key, None)


def _source_lock(cog) -> asyncio.Lock:
    """Serialize one-way legacy Config import and guild removal with live SQLite access.

    Callers that also need member_lock take that lock first. The bot owns the
    lock so existing workers stay serialized with a reloaded cog.
    """
    owner = getattr(cog, "bot", cog)
    lock = getattr(owner, "_joinwatch_live_source_lock", None)
    if lock is None:
        lock = owner._joinwatch_live_source_lock = asyncio.Lock()
    cog._joinwatch_live_source_lock = lock
    return lock


def kind_for_store(store_name: str) -> str:
    """Map a legacy store name to a live-state kind."""
    return _STORE_KIND[store_name]


async def read_row(cog, guild, user_id: int, kind: str) -> dict | None:
    """Read one live row from SQLite."""
    async with _source_lock(cog):
        return await asyncio.to_thread(cog._case_store.get, int(guild.id), int(user_id), kind)


async def rows_for_member(cog, guild, user_id: int) -> dict[str, dict]:
    """Read one member's live rows from SQLite."""
    async with _source_lock(cog):
        return await asyncio.to_thread(
            cog._case_store.rows_for_member, int(guild.id), int(user_id)
        )


async def is_verified(cog, guild, user_id: int) -> bool:
    """Report a verified member without loading other accounts."""
    async with _source_lock(cog):
        return await asyncio.to_thread(
            cog._case_store.is_verified, int(guild.id), int(user_id)
        )


def _matches_user_key(key: object, user_id: int) -> bool:
    if isinstance(key, bool) or not isinstance(key, (int, str)):
        return False
    try:
        return int(key) == user_id
    except ValueError:
        return False


def _blocked_guilds(cog) -> set[int]:
    blocked = getattr(cog, "_joinwatch_import_blocked_guilds", None)
    if blocked is None:
        blocked = cog._joinwatch_import_blocked_guilds = set()
    return blocked


def is_guild_import_blocked(cog, guild_id: int) -> bool:
    """Return whether JoinWatch is paused for a guild until residual Config import succeeds."""
    return int(guild_id) in getattr(cog, "_joinwatch_import_blocked_guilds", ())


async def _guild_config_for_id(cog, guild_id: int):
    config = getattr(cog, "config", None)
    guild_from_id = getattr(config, "guild_from_id", None)
    if not callable(guild_from_id):
        return None
    return guild_from_id(int(guild_id))


async def _redact_residual_config_member(cog, guild_id: int, user_id: int) -> None:
    guild_config = await _guild_config_for_id(cog, guild_id)
    if guild_config is None:
        return
    values = await guild_config.all()
    if not any(config_key in values for config_key in LEGACY_CONFIG_KEYS):
        return
    target = int(user_id)
    for config_key in _LEGACY_KIND_CONFIG.values():
        raw_map = values.get(config_key)
        if not isinstance(raw_map, dict):
            continue
        changed = False
        updated = dict(raw_map)
        for key, entry in raw_map.items():
            if not _matches_user_key(key, target) or not isinstance(entry, dict):
                continue
            history = entry.get("history")
            if isinstance(history, dict) and (
                history.get("profile") is not None or history.get("activity") is not None
            ):
                new_entry = dict(entry)
                new_history = dict(history)
                new_history["profile"] = None
                new_history["activity"] = None
                new_entry["history"] = new_history
                updated[key] = new_entry
                changed = True
        if changed:
            await guild_config.set_raw(config_key, value=updated)


async def redact_member_context(cog, guild, user_id: int) -> None:
    """Remove optional snapshots from live SQLite state and any residual Config copies."""
    async with _source_lock(cog):
        store = getattr(cog, "_case_store", None)
        if store is not None and hasattr(store, "rows_for_member"):
            rows = await asyncio.to_thread(store.rows_for_member, int(guild.id), int(user_id))
            for kind, entry in rows.items():
                if isinstance(entry.get("history"), dict):
                    entry["history"]["profile"] = None
                    entry["history"]["activity"] = None
                    await finish_thread(store.upsert, int(guild.id), int(user_id), kind, entry)
        await _redact_residual_config_member(cog, int(guild.id), int(user_id))


async def delete_residual_config_member(cog, guild_id: int, user_id: int) -> None:
    """Delete one member from any residual legacy JoinWatch Config maps."""
    async with _source_lock(cog):
        guild_config = await _guild_config_for_id(cog, guild_id)
        if guild_config is None:
            return
        values = await guild_config.all()
        if not any(config_key in values for config_key in LEGACY_CONFIG_KEYS):
            return
        target = int(user_id)
        for config_key in _LEGACY_KIND_CONFIG.values():
            raw_map = values.get(config_key)
            if not isinstance(raw_map, dict):
                continue
            updated = {
                key: entry
                for key, entry in raw_map.items()
                if not _matches_user_key(key, target)
            }
            if len(updated) != len(raw_map):
                await guild_config.set_raw(config_key, value=updated)


async def scrub_residual_config_moderators(cog, guild_id: int, user_id: int) -> None:
    """Scrub moderator references from any residual legacy JoinWatch Config maps."""
    async with _source_lock(cog):
        guild_config = await _guild_config_for_id(cog, guild_id)
        if guild_config is None:
            return
        values = await guild_config.all()
        target = int(user_id)
        for kind in ("pending_role", "pending_assignment"):
            config_key = _LEGACY_KIND_CONFIG[kind]
            raw_map = values.get(config_key)
            if not isinstance(raw_map, dict):
                continue
            changed = False
            updated = {}
            for key, entry in raw_map.items():
                if isinstance(entry, dict):
                    copied = dict(entry)
                    if isinstance(entry.get("history"), dict):
                        copied["history"] = dict(entry["history"])
                    if _clear_moderator_fields(copied, target):
                        updated[key] = copied
                        changed = True
                        continue
                updated[key] = entry
            if changed:
                await guild_config.set_raw(config_key, value=updated)


async def redact_sqlite_user_context(cog, user_id: int) -> None:
    """Scrub optional snapshots from all live SQLite copies for one user."""
    async with _source_lock(cog):
        await finish_thread(cog._case_store.redact_joinwatch_live_user_context, int(user_id))


async def write_row(
    cog,
    guild,
    user_id: int,
    kind: str,
    payload: dict,
    *,
    expected_incident_id: str | None = None,
    compare: bool = False,
) -> bool:
    """Write one live row to SQLite. A compare refuses a different incident."""
    stored = dict(payload)
    async with _source_lock(cog):
        return await finish_thread(
            partial(
                cog._case_store.upsert,
                int(guild.id),
                int(user_id),
                kind,
                stored,
                expected_incident_id=expected_incident_id,
                compare=compare,
            )
        )


async def delete_row(
    cog,
    guild,
    user_id: int,
    kind: str,
    *,
    expected_incident_id: str | None = None,
    compare: bool = False,
) -> bool:
    """Delete one live row from SQLite. A compare refuses a different incident."""
    async with _source_lock(cog):
        return await finish_thread(
            cog._case_store.delete,
            int(guild.id),
            int(user_id),
            kind,
            expected_incident_id,
            compare,
        )


async def open_maps(cog, guild) -> dict[str, dict]:
    """Read open rows for the timer and restore, never the verified map."""
    guild_id = getattr(guild, "id", None)
    if guild_id is None:
        return {"pending_role": {}, "pending_assignment": {}}
    async with _source_lock(cog):
        return await asyncio.to_thread(cog._case_store.list_open, int(guild_id))


async def live_counts(cog, guild) -> dict[str, int]:
    """Count live rows for status commands."""
    guild_id = getattr(guild, "id", None)
    if guild_id is None:
        return dict.fromkeys(_LIVE_KINDS, 0)
    async with _source_lock(cog):
        return await asyncio.to_thread(cog._case_store.counts, int(guild_id))


async def _clear_config_maps(cog, guild_id: int) -> None:
    config = cog.config.guild_from_id(guild_id)
    for config_key in _LEGACY_KIND_CONFIG.values():
        await config.clear_raw(config_key)


async def _import_guild_under_lock(
    cog, guild_id: int
) -> tuple[bool, bool, tuple[int, str, str] | None]:
    async with _source_lock(cog):
        return await _import_config_guild(cog, guild_id)


async def cutover_guild(cog, guild_id: int) -> bool:
    """Import any residual legacy Config rows for one guild into SQLite and clear Config."""
    copied, cleared, _failure = await _import_guild_under_lock(cog, guild_id)
    if copied:
        _blocked_guilds(cog).discard(int(guild_id))
    else:
        _blocked_guilds(cog).add(int(guild_id))
    return copied and cleared


async def ensure_guild_imported(cog, guild_id: int) -> bool:
    """Ensure a guild paused by a residual Config import failure has completed SQLite import."""
    guild_key = int(guild_id)
    if not is_guild_import_blocked(cog, guild_key):
        return True
    try:
        copied, _cleared, _failure = await _import_guild_under_lock(cog, guild_key)
    except Exception:
        log.exception("JoinWatch residual Config import retry failed for guild %s", guild_key)
        return False
    if copied:
        _blocked_guilds(cog).discard(guild_key)
    return copied


async def _import_config_guild(
    cog, guild_id: int
) -> tuple[bool, bool, tuple[int, str, str] | None]:
    """Return (sqlite_imported, config_cleared, optional_operational_failure)."""
    store = cog._case_store
    config = cog.config.guild_from_id(guild_id)
    values = await config.all()
    maps: dict[str, dict[str, typing.Any]] = {}
    has_legacy_keys = False
    for kind, config_key in _LEGACY_KIND_CONFIG.items():
        if config_key not in values:
            maps[kind] = {}
            continue
        has_legacy_keys = True
        raw_map = values.get(config_key, {})
        if not isinstance(raw_map, dict):
            return (
                False,
                False,
                (
                    guild_id,
                    "joinwatch_live_cutover",
                    "JoinWatch residual Config rows could not be imported because a map was unreadable",
                ),
            )
        maps[kind] = raw_map
    if not has_legacy_keys:
        return True, True, None
    already_imported = (
        await asyncio.to_thread(store.has_config_import, int(guild_id))
        if hasattr(store, "has_config_import")
        else False
    )
    if not already_imported:
        copied = await finish_thread(store.import_from_config, int(guild_id), maps)
        if not copied:
            return (
                False,
                False,
                (
                    guild_id,
                    "joinwatch_live_cutover",
                    "JoinWatch residual Config rows could not be imported because the SQLite copy did not match",
                ),
            )
    try:
        await _clear_config_maps(cog, guild_id)
    except Exception as error:
        log.exception("JoinWatch Config clear failed for guild %s", guild_id)
        return (
            True,
            False,
            (
                guild_id,
                "joinwatch_live_cutover",
                "JoinWatch live state is in SQLite but Config was not cleared: "
                f"{type(error).__name__}",
            ),
        )
    return True, True, None


async def cutover_live_state(cog) -> set[int]:
    """Import residual JoinWatch Config maps into SQLite on cog load.

    Returns guild IDs whose legacy Config maps must be preserved from unknown-key
    pruning. Guilds whose SQLite copy itself failed are also recorded in
    ``cog._joinwatch_import_blocked_guilds`` so JoinWatch pauses handling for them
    until a later import succeeds.
    """
    preserve_guilds: set[int] = set()
    blocked_guilds = _blocked_guilds(cog)
    blocked_guilds.clear()
    store = getattr(cog, "_case_store", None)
    if store is None or not hasattr(store, "import_from_config"):
        return preserve_guilds
    for guild_id in await cog.config.all_guilds():
        guild_key = int(guild_id)
        try:
            copied, cleared, failure = await _import_guild_under_lock(cog, guild_key)
        except Exception as error:
            log.exception("JoinWatch residual Config import failed for guild %s", guild_key)
            copied = False
            cleared = False
            failure = (
                guild_key,
                "joinwatch_live_cutover",
                f"JoinWatch residual Config import failed: {type(error).__name__}",
            )
        if not copied:
            blocked_guilds.add(guild_key)
            preserve_guilds.add(guild_key)
        elif not cleared:
            preserve_guilds.add(guild_key)
        if failure is not None:
            await cog._record_operational_failure(*failure)
    return preserve_guilds


async def delete_sqlite_member(cog, guild_id: int, user_id: int) -> None:
    """Delete one member's SQLite live rows. Caller holds member_lock."""
    store = getattr(cog, "_case_store", None)
    if store is None or not hasattr(store, "delete"):
        return
    async with _source_lock(cog):
        for kind in _LIVE_KINDS:
            await finish_thread(store.delete, int(guild_id), int(user_id), kind)


def _clear_moderator_fields(payload: dict, user_id: int) -> bool:
    changed = False
    for key in ("enrollment_moderator", "completion_moderator"):
        if payload.get(key) in (user_id, str(user_id)):
            payload[key] = None
            payload["completion_reason"] = None
            changed = True
    return changed


async def scrub_sqlite_moderators(cog, guild_id: int, user_id: int) -> None:
    """Clear moderator ids on pending rows from a fresh read. See Honeypot stored data."""
    store = getattr(cog, "_case_store", None)
    if store is None or not hasattr(store, "list_open"):
        return
    pending = await asyncio.to_thread(store.list_open, int(guild_id))
    deleted = int(user_id)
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
        async with member_lock(cog, int(guild_id), member_id), _source_lock(cog):
            for kind in ("pending_role", "pending_assignment"):
                current = await asyncio.to_thread(store.get, int(guild_id), member_id, kind)
                if not isinstance(current, dict) or not _clear_moderator_fields(current, deleted):
                    continue
                await finish_thread(
                    partial(store.upsert, int(guild_id), member_id, kind, current)
                )


@dataclass(frozen=True, slots=True)
class JoinwatchSelectedAction:
    action: typing.Literal["discard_assignment", "apply_role", "discard_role", "expire_role"]
    member_key: str
    member_id: int | None
    role_id: int | None
    due_at: datetime | None
    data: typing.Any


@dataclass(frozen=True, slots=True)
class JoinwatchSelection:
    clear_assignments: bool
    assignment_actions: tuple[JoinwatchSelectedAction, ...]
    role_actions: tuple[JoinwatchSelectedAction, ...]


@dataclass(frozen=True, slots=True)
class JoinwatchRetryTransition:
    attempts: int
    retry_at: datetime | None

    @property
    def terminal(self) -> bool:
        return self.retry_at is None


def select_due_joinwatch_assignments(
    *,
    now: datetime,
    assignments_enabled: bool,
    pending_assignments: typing.Mapping[str, typing.Any],
    pending_roles: typing.Mapping[str, typing.Any],
) -> JoinwatchSelection:
    assignment_actions: list[JoinwatchSelectedAction] = []
    has_group_assignments = any(
        isinstance(data, dict) and (data.get("source") in ("group", "wave", "test") or data.get("restore_incident"))
        for data in pending_assignments.values()
    )
    if assignments_enabled or has_group_assignments:
        for member_key_value, data in pending_assignments.items():
            if isinstance(data, dict) and data.get("history_terminal"):
                continue
            member_key = str(member_key_value)
            active = pending_roles.get(member_key)
            if isinstance(data, dict) and (
                data.get("verification_state") == "enrolling"
                or (data.get("source") in ("wave", "test") and (
                    not isinstance(active, dict) or active.get("incident_id") != data.get("incident_id")
                ))
            ):
                continue
            if not assignments_enabled and (
                not isinstance(data, dict) or (data.get("source") != "group" and not data.get("restore_incident"))
            ):
                assignment_actions.append(
                    JoinwatchSelectedAction(
                        "discard_assignment", member_key, None, None, None, data
                    )
                )
                continue
            try:
                member_id = int(member_key_value)
                role_id = int(typing.cast(typing.Any, data["role_id"]))
                due_at = datetime.fromisoformat(typing.cast(str, data["apply_at"]))
            except (KeyError, TypeError, ValueError):
                assignment_actions.append(
                    JoinwatchSelectedAction(
                        "discard_assignment",
                        member_key,
                        None,
                        None,
                        None,
                        data,
                    )
                )
                continue
            if due_at <= now:
                assignment_actions.append(
                    JoinwatchSelectedAction(
                        "apply_role",
                        member_key,
                        member_id,
                        role_id,
                        due_at,
                        data,
                    )
                )

    role_actions: list[JoinwatchSelectedAction] = []
    for member_key_value, data in pending_roles.items():
        if isinstance(data, dict) and (
            data.get("test") or data.get("history_terminal")
            or data.get("verification_state") == "release_pending"
        ):
            continue
        member_key = str(member_key_value)
        try:
            member_id = int(member_key_value)
            role_id = int(typing.cast(typing.Any, data["role_id"]))
            due_at = datetime.fromisoformat(typing.cast(str, data["expires_at"]))
        except (KeyError, TypeError, ValueError):
            role_actions.append(
                JoinwatchSelectedAction(
                    "discard_role",
                    member_key,
                    None,
                    None,
                    None,
                    data,
                )
            )
            continue
        if due_at <= now:
            role_actions.append(
                JoinwatchSelectedAction(
                    "expire_role",
                    member_key,
                    member_id,
                    role_id,
                    due_at,
                    data,
                )
            )

    return JoinwatchSelection(
        clear_assignments=bool(
            pending_assignments and not assignments_enabled and not has_group_assignments
        ),
        assignment_actions=tuple(assignment_actions),
        role_actions=tuple(role_actions),
    )


def build_incident(
    member: discord.Member,
    *,
    now: datetime,
    expires_at: datetime,
    account_age_hours: int,
    existing: typing.Mapping[str, typing.Any] | None = None,
) -> dict[str, typing.Any]:
    joined_at = member.joined_at or now
    incident = dict(existing or {})
    first_joined_at = incident.get("first_joined_at")
    if not isinstance(first_joined_at, str):
        first_joined_at = incident.get("applied_at")
    if not isinstance(first_joined_at, str):
        first_joined_at = joined_at.isoformat()
    try:
        previous_count = max(0, int(incident.get("join_count", 0)))
    except (TypeError, ValueError):
        previous_count = 0
    if existing is not None and previous_count == 0:
        previous_count = 1
    stored_deadline = incident.get("expires_at")
    if not isinstance(stored_deadline, str):
        stored_deadline = expires_at.isoformat()
    incident.update(
        {
            "first_joined_at": first_joined_at,
            "last_joined_at": joined_at.isoformat(),
            "join_count": previous_count + 1,
            "expires_at": stored_deadline,
            "member_label": incident.get("member_label") or f"{member.display_name} ({member})",
            "member_id": member.id,
            "member_mention": member.mention,
            "member_display_name": incident.get("member_display_name") or member.display_name,
            "member_avatar_url": incident.get("member_avatar_url")
            or (str(member.display_avatar) if member.display_avatar else None),
            "account_age_hours": incident.get("account_age_hours") or account_age_hours,
        }
    )
    return incident


async def store_pending_role(
    cog,
    member: discord.Member,
    role_id: int,
    expires_at: datetime,
    *,
    applied_at: datetime | None = None,
    alert_channel_id: int | None = None,
    alert_message_id: int | None = None,
    incident: typing.Mapping[str, typing.Any] | None = None,
) -> None:
    pending_role = dict(incident or {})
    pending_role.update(
        {
            "role_id": role_id,
            "applied_at": (applied_at or datetime.now(timezone.utc)).isoformat(),
            "expires_at": expires_at.isoformat(),
        }
    )
    owner = getattr(cog, "_joinwatch_verification", None)
    if owner is not None:
        await owner.capture_enrollment(member, pending_role)
        pending_role.setdefault("verification_state", "active")
        if not (incident or {}).get("applied_at"):
            owner.event(pending_role, "enrolled")
    if alert_channel_id is not None and alert_message_id is not None:
        pending_role["alert_channel_id"] = alert_channel_id
        pending_role["alert_message_id"] = alert_message_id
    await write_row(cog, member.guild, member.id, "pending_role", pending_role)
    if owner is not None:
        await owner.persist_history(member.guild, member.id, pending_role)


async def delete_pending_role(cog, guild: discord.Guild, member_id: int | str, *, outcome="cancelled") -> None:
    owner = getattr(cog, "_joinwatch_verification", None)
    if owner is not None:
        entry = await read_row(cog, guild, int(member_id), "pending_role")
        if entry is not None:
            await owner.finish(guild, int(member_id), entry, outcome)
        return
    await delete_row(cog, guild, int(member_id), "pending_role")


async def mark_manual_role_reason(cog, member, role_ids, *, remove=False) -> set[int]:
    current = await read_row(cog, member.guild, member.id, "pending_role")
    if current is None or current.get("role_id") not in role_ids:
        return set()
    reasons = set(current.get("manual_role_reasons", []))
    added = {current["role_id"]} - reasons
    if remove:
        reasons.difference_update(role_ids)
    else:
        reasons.add(current["role_id"])
    current["manual_role_reasons"] = sorted(reasons)
    await write_row(cog, member.guild, member.id, "pending_role", current)
    return added


async def store_pending_assignment(
    cog,
    member: discord.Member,
    role_id: int,
    apply_at: datetime,
    *,
    expires_at: datetime | None = None,
    incident: typing.Mapping[str, typing.Any] | None = None,
) -> None:
    pending_assignment = dict(incident or {})
    pending_assignment.update(
        {
            "role_id": role_id,
            "apply_at": apply_at.isoformat(),
        }
    )
    if expires_at is not None:
        pending_assignment["expires_at"] = expires_at.isoformat()
    await write_row(cog, member.guild, member.id, "pending_assignment", pending_assignment)
    owner = getattr(cog, "_joinwatch_verification", None)
    if owner is not None:
        await owner.capture_enrollment(member, pending_assignment)
        await owner.persist_history(member.guild, member.id, pending_assignment,
                                    store_name="joinwatch_pending_role_assignments")


async def delete_pending_assignment(cog, guild: discord.Guild, member_id: int | str, *, outcome="cancelled") -> None:
    owner = getattr(cog, "_joinwatch_verification", None)
    if owner is not None:
        entry = await read_row(cog, guild, int(member_id), "pending_assignment")
        active = await read_row(cog, guild, int(member_id), "pending_role")
        if entry is not None and not (active and active.get("incident_id") == entry.get("incident_id")):
            await owner.finish(guild, int(member_id), entry, outcome,
                               store_name="joinwatch_pending_role_assignments")
            return
    await delete_row(cog, guild, int(member_id), "pending_assignment")


async def clear_pending_assignments(cog, guild: discord.Guild) -> None:
    pending = (await open_maps(cog, guild))["pending_assignment"]
    for member_id in tuple(pending):
        async with member_lock(cog, guild.id, int(member_id)):
            await delete_pending_assignment(cog, guild, member_id)


async def store_alert_reference(
    cog,
    guild: discord.Guild,
    member_id: int,
    channel_id: int,
    message_id: int,
) -> bool:
    stored = False
    async with member_lock(cog, guild.id, member_id):
        for kind in ("pending_assignment", "pending_role"):
            incident = await read_row(cog, guild, member_id, kind)
            if incident is None:
                continue
            incident["alert_channel_id"] = channel_id
            incident["alert_message_id"] = message_id
            await write_row(cog, guild, member_id, kind, incident)
            stored = True
    return stored


async def disable_alert_updates(
    cog,
    guild: discord.Guild,
    member_id: int,
    *,
    incident: dict[str, typing.Any] | None = None,
) -> None:
    async with member_lock(cog, guild.id, member_id):
        for kind in ("pending_assignment", "pending_role"):
            stored_incident = await read_row(cog, guild, member_id, kind)
            if stored_incident is None:
                continue
            stored_incident["alert_updates_disabled"] = True
            await write_row(cog, guild, member_id, kind, stored_incident)
        if incident is not None:
            incident["alert_updates_disabled"] = True


def next_retry_count(data: typing.Mapping[str, typing.Any]) -> int | None:
    try:
        retry_count = int(data.get("retry_count", 0)) + 1
    except (TypeError, ValueError):
        retry_count = 1
    return retry_count if retry_count <= JOINWATCH_MAX_RETRIES else None


async def _reschedule_retry(
    cog,
    guild: discord.Guild,
    member_key: str,
    data: dict[str, typing.Any],
    now: datetime,
    *,
    store_name: str,
    deadline_key: str,
) -> JoinwatchRetryTransition:
    retry_count = next_retry_count(data)
    kind = kind_for_store(store_name)
    if retry_count is None:
        owner = getattr(cog, "_joinwatch_verification", None)
        if owner is not None:
            await owner.finish(guild, int(member_key), data, "action_failed", store_name=store_name)
        else:
            await delete_row(cog, guild, int(member_key), kind)
        return JoinwatchRetryTransition(
            attempts=JOINWATCH_MAX_RETRIES + 1,
            retry_at=None,
        )

    retry_at = now + timedelta(minutes=JOINWATCH_RETRY_DELAY_MINUTES)
    current = await read_row(cog, guild, int(member_key), kind)
    if current is not None:
        current[deadline_key] = retry_at.isoformat()
        current["retry_count"] = retry_count
        await write_row(cog, guild, int(member_key), kind, current)
    data[deadline_key] = retry_at.isoformat()
    data["retry_count"] = retry_count
    return JoinwatchRetryTransition(
        attempts=retry_count,
        retry_at=retry_at,
    )


async def reschedule_assignment_retry(
    cog,
    guild: discord.Guild,
    member_key: str,
    data: dict[str, typing.Any],
    now: datetime,
) -> JoinwatchRetryTransition:
    return await _reschedule_retry(
        cog,
        guild,
        member_key,
        data,
        now,
        store_name="joinwatch_pending_role_assignments",
        deadline_key="apply_at",
    )


async def reschedule_role_retry(
    cog,
    guild: discord.Guild,
    member_key: str,
    data: dict[str, typing.Any],
    now: datetime,
) -> JoinwatchRetryTransition:
    return await _reschedule_retry(
        cog,
        guild,
        member_key,
        data,
        now,
        store_name="joinwatch_pending_roles",
        deadline_key="expires_at",
    )


async def reschedule_pending_roles(
    cog,
    guild: discord.Guild,
    old_timer_minutes: int,
    new_timer_minutes: int,
) -> tuple[tuple[dict[str, typing.Any], int, datetime], ...]:
    updates: list[tuple[dict[str, typing.Any], int, datetime]] = []
    pending_roles = (await open_maps(cog, guild))["pending_role"]
    for member_key in tuple(pending_roles):
        try:
            member_id = int(member_key)
        except (TypeError, ValueError):
            continue
        async with member_lock(cog, guild.id, member_id):
            data = await read_row(cog, guild, member_id, "pending_role")
            if data is None:
                continue
            try:
                role_id = int(data["role_id"])
                if data.get("applied_at") is not None:
                    applied_at = datetime.fromisoformat(data["applied_at"])
                else:
                    old_expires_at = datetime.fromisoformat(data["expires_at"])
                    applied_at = old_expires_at - timedelta(minutes=old_timer_minutes)
            except (KeyError, TypeError, ValueError):
                continue
            expires_at = applied_at + timedelta(minutes=new_timer_minutes)
            if data.get("startup_grace_until"):
                expires_at = max(expires_at, datetime.fromisoformat(data["startup_grace_until"]))
            data["applied_at"] = applied_at.isoformat()
            data["expires_at"] = expires_at.isoformat()
            await write_row(cog, guild, member_id, "pending_role", data)
            published = (dict(data), role_id, expires_at)
        updates.append(published)
    return tuple(updates)
