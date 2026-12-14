"""Translate a frozen Red Config snapshot into the NHModeration case ledger."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from .models import StoredObservation
from .profile_store import import_tracking_settings
from .projection import BAN_ACTIONS
from .synchronization import DISCORD_EPOCH_MS, RED_DELETED_USER_ID, modlog_observation

# Red Config identifiers, including the current Mod namespace rather than its old mute settings
CONFIG_IDS = {
    "ModLog": "1354799444",
    "Warnings": "5757575755",
    "Mutes": "49615220001",
    "Mod": "4961522000",
}
WARNING_SUFFIX = re.compile(
    r"\nPoints: (-?\d+)\n\nUse `[^\n`]*?unwarn (\d+) (\d+)` to remove this warning\.\Z"
)
REVERSALS = {
    **dict.fromkeys(BAN_ACTIONS, "unban"),
    "smute": "sunmute",
    "cmute": "cunmute",
    "vmute": "vunmute",
    "voiceban": "voiceunban",
    "warning": "unwarned",
}
REVERSAL_TYPES = frozenset(REVERSALS.values())
Record = dict[str, Any]


def ensure_empty_case_ledger(db: sqlite3.Connection, guild_id: int) -> None:
    occupied = db.execute(
        """SELECT 1 FROM moderation_case_numbers WHERE guild_id = ?
           UNION ALL SELECT 1 FROM moderation_cases WHERE guild_id = ?
           UNION ALL SELECT 1 FROM moderation_operations WHERE guild_id = ?
           LIMIT 1""",
        (guild_id, guild_id, guild_id),
    ).fetchone()
    if occupied is not None:
        raise ValueError("The selected guild already has case ledger data")


def snapshot_id(value: object, setting: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError(f"{setting} must be a positive Discord ID")
    return value


@dataclass(frozen=True)
class RedSnapshot:
    guild_id: int
    bot_id: int
    digest: str
    imported_at: datetime
    cases: dict[int, Record]
    log_settings: Record
    warnings: Record
    mutes: Record
    mod: Record
    mute_settings: Record = field(default_factory=dict)

    @property
    def mute_role_id(self) -> int | None:
        return snapshot_id(self.mute_settings.get("mute_role"), "Red mute role")

    @classmethod
    def load(cls, directory: Path, guild_id: int, bot_id: int) -> RedSnapshot:
        """Read only the four cog settings files for a single frozen import."""
        if guild_id <= 0 or bot_id <= 0:
            raise ValueError("Guild and bot IDs must be positive")
        config = {}
        digest = hashlib.sha256(f"{guild_id}:{bot_id}".encode())
        for cog, identifier in CONFIG_IDS.items():
            raw = (directory / cog / "settings.json").read_bytes()
            digest.update(hashlib.sha256(raw).digest())
            config[cog] = json.loads(raw)[identifier]

        guild = str(guild_id)
        log = config["ModLog"]
        cases = {}
        for key, case in log["CASES"][guild].items():
            number = case["case_number"]
            if case["guild"] != guild_id or str(number) != key or number <= 0:
                raise ValueError("Inconsistent ModLog case identity")
            cases[number] = case
        settings = log["GUILD"][guild]
        mute_settings = config["Mutes"].get("GUILD", {}).get(guild, {})
        if settings["latest_case_number"] < max(cases, default=0):
            raise ValueError("ModLog counter is behind its case numbers")
        return cls(
            guild_id, bot_id, digest.hexdigest(), datetime.now(timezone.utc), cases, settings,
            config["Warnings"].get("MEMBER", {}).get(guild, {}),
            mute_settings.get("muted_users", {}), config["Mod"], mute_settings,
        )

    def write(self, db: sqlite3.Connection) -> bool:
        """Import once per guild. Replaying a snapshot must preserve later edits and deletions."""
        previous = db.execute(
            "SELECT snapshot_hash FROM moderation_case_imports WHERE guild_id = ?",
            (self.guild_id,),
        ).fetchone()
        if previous:
            if previous[0] != self.digest:
                raise ValueError("This guild already has an import from a different snapshot")
            import_tracking_settings(db, self.guild_id, self.mod)
            return False

        ensure_empty_case_ledger(db, self.guild_id)
        warnings = _warnings(self)
        links = _reversal_links(self, warnings)
        ends = {original: self.cases[n]["created_at"] for n, original in links.items()}
        restrictions = _active_restrictions(self, set(ends))
        mute_role_id = self.mute_role_id
        for number, row in self.cases.items():
            action = row["action_type"]
            if action not in REVERSAL_TYPES:
                restriction = restrictions.get(number)
                role_id = mute_role_id if action == "smute" and restriction is not None else None
                _insert_case(db, row, warnings.get(number), ends.get(number), restriction, role_id=role_id)
        for number, row in self.cases.items():
            _insert_record(db, row, links.get(number), self.log_settings.get("mod_log"))

        import_tracking_settings(db, self.guild_id, self.mod)
        db.executemany(
            """INSERT INTO moderation_name_history (guild_id, user_id, category, position, name)
               VALUES (?, ?, ?, ?, ?) ON CONFLICT DO NOTHING""",
            self.names(),
        )
        db.execute(
            """INSERT INTO moderation_case_imports (guild_id, snapshot_hash, last_number, imported_at)
               VALUES (?, ?, ?, ?)""",
            (
                self.guild_id, self.digest, self.log_settings["latest_case_number"],
                self.imported_at.isoformat(),
            ),
        )
        return True

    def ban_observations(self) -> Iterator[StoredObservation]:
        for number in sorted(self.cases):
            row = self.cases[number]
            observation = modlog_observation(
                self.guild_id, SimpleNamespace(**row), self.bot_id, self.imported_at
            )
            if observation is not None:
                yield StoredObservation(**vars(observation))

    def names(self) -> Iterator[tuple[int, int, str, int, str | None]]:
        # Guild zero is the global scope for Discord account names
        members = self.mod.get("MEMBER", {}).get(str(self.guild_id), {})
        for scope, records, categories in (
            (0, self.mod.get("USER", {}), ("past_names", "past_display_names")),
            (self.guild_id, members, ("past_nicks",)),
        ):
            for user_id, member in records.items():
                for category in categories:
                    for position, name in enumerate(member.get(category, [])):
                        yield scope, int(user_id), category, position, name


@dataclass(frozen=True)
class Warning:
    message_id: int
    points: int
    reason: str | None
    record: Record | None

    @property
    def active(self) -> bool:
        return self.record is not None


def _warnings(snapshot: RedSnapshot) -> dict[int, Warning]:
    """Prefer the original command ID. Older cases need a unique actor, target and second."""
    active = {}
    for user, member in snapshot.warnings.items():
        records = member.get("warnings", {})
        if sum(item["points"] for item in records.values()) != member.get("total_points", 0):
            raise ValueError("Warning balance differs from active points")
        for message_id, item in records.items():
            active[int(user), int(message_id)] = item

    result = {}
    unmatched = defaultdict(list)
    for number, case in snapshot.cases.items():
        if case["action_type"] != "warning":
            continue
        reason = case.get("reason") or ""
        match = WARNING_SUFFIX.search(reason)
        if not match or int(match[2]) != case["user"]:
            unmatched[case["user"], case.get("moderator"), case["created_at"]].append(number)
            continue
        message = int(match[3])
        record = active.pop((case["user"], message), None)
        points = record["points"] if record else int(match[1])
        result[number] = Warning(message, points, reason[:match.start()], record)

    for (user, message), item in active.items():
        second = ((message >> 22) + DISCORD_EPOCH_MS) // 1000
        matches = unmatched.pop((user, item["mod"], second), [])
        if len(matches) != 1:
            raise ValueError("Active warning needs manual reconciliation")
        number = matches[0]
        result[number] = Warning(
            message, item["points"], snapshot.cases[number].get("reason"), item
        )
    return result


def _candidates(ordered: list[Record], warnings: dict[int, Warning]) -> dict[int, int]:
    pending = defaultdict(list)
    links = {}
    for row in ordered:
        action = row["action_type"]
        target = row["user"]
        if target in (None, RED_DELETED_USER_ID):
            continue
        number = row["case_number"]
        reversal = REVERSALS.get(action, action)
        channel = row.get("channel") if reversal in ("cunmute", "vunmute") else None
        key = target, reversal, channel
        if action in REVERSAL_TYPES:
            candidates = pending.pop(key, [])
            if len(candidates) == 1:
                links[number] = candidates[0]
        elif action in REVERSALS:
            if action == "warning" and number in warnings and warnings[number].active:
                continue
            pending[key].append(number)
    return links


def _reversal_links(snapshot: RedSnapshot, warnings: dict[int, Warning]) -> dict[int, int]:
    records = snapshot.cases.values()
    by_number = _candidates(sorted(records, key=lambda row: row["case_number"]), warnings)
    chronological = sorted(records, key=lambda row: (row["created_at"], row["case_number"]))
    by_time = _candidates(chronological, warnings)
    return {n: case for n, case in by_time.items() if by_number.get(n) == case}


def _active_restrictions(snapshot: RedSnapshot, ended: set[int]) -> dict[int, Record]:
    """Only explicit Red restriction registries identify active mutes and tempbans."""
    guild = str(snapshot.guild_id)
    members = snapshot.mod.get("MEMBER", {}).get(guild, {})
    settings = snapshot.mod.get("GUILD", {}).get(guild, {})
    active = {}
    for user, mute in snapshot.mutes.items():
        if int(user) != mute["member"]:
            raise ValueError("Inconsistent mute target")
        active[int(user), "smute"] = mute
    for user in settings.get("current_tempbans", []):
        active[int(user), "tempban"] = {"until": members[str(user)]["banned_until"]}

    candidates = defaultdict(list)
    for row in sorted(snapshot.cases.values(), key=lambda item: item["case_number"]):
        target, action = row["user"], row["action_type"]
        if action == "sunmute":
            candidates[target, "smute"].clear()
        elif action == "unban":
            candidates[target, "tempban"].clear()
        elif (target, action) in active and row["case_number"] not in ended:
            deadline = active[target, action]["until"]
            until = row.get("until")
            if (deadline is None and until is None) or (
                deadline is not None and until is not None and int(deadline) == int(until)
            ):
                candidates[target, action].append(row["case_number"])
    if any(len(candidates[key]) != 1 for key in active):
        raise ValueError("Active restriction needs manual reconciliation")
    return {candidates[key][0]: record for key, record in active.items()}


def _insert_case(
    db: sqlite3.Connection,
    row: Record,
    warning: Warning | None,
    ended_at: int | None,
    restriction: Record | None,
    *,
    role_id: int | None,
) -> None:
    number = row["case_number"]
    registry = warning.record if warning else restriction
    registry = registry or {}
    status = "unknown"
    if ended_at is not None:
        status = "lifted"
    elif warning:
        status = "active" if warning.active else "inactive"
    elif restriction is not None:
        status = "active"
    elif row["action_type"] in ("kick", "softban"):
        status = "completed"
    db.execute(
        """INSERT INTO moderation_cases
           (guild_id, case_number, action, target_id, moderator_id, channel_id, started_at,
            expires_at, ended_at, reason, points, warning_message_id, warning_description,
            registry_actor_id, status, role_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            row["guild"], number, row["action_type"], row["user"], row.get("moderator"),
            row.get("channel"), row["created_at"], registry.get("until", row.get("until")),
            ended_at, warning.reason if warning else row.get("reason"),
            warning.points if warning else None, warning.message_id if warning else None,
            registry.get("description"), registry.get("mod", registry.get("author")), status, role_id,
        ),
    )


def _insert_record(
    db: sqlite3.Connection, row: Record, linked: int | None, destination: int | None
) -> None:
    guild, number = row["guild"], row["case_number"]
    if row["action_type"] in REVERSAL_TYPES:
        match = "candidate" if linked is not None else "unresolved"
    else:
        linked, match = number, "original"
    db.execute(
        """INSERT INTO moderation_case_numbers (guild_id, number, case_number, match_kind)
           VALUES (?, ?, ?, ?)""",
        (guild, number, linked, match),
    )
    event = db.execute(
        """INSERT INTO moderation_case_events
           (guild_id, number, event_type, occurred_at, target_id, actor_id, reason,
            expires_at, channel_id, modified_at, amended_by, last_known_username)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            guild, number, row["action_type"], row["created_at"], row["user"],
            row.get("moderator"), row.get("reason"), row.get("until"), row.get("channel"),
            row.get("modified_at"), row.get("amended_by"), row.get("last_known_username"),
        ),
    )
    message = row.get("message")
    # The configured channel is a hint. Older posts may belong to another destination.
    db.execute(
        """INSERT INTO moderation_publications (event_id, guild_id, number, kind, channel_id, message_id, state)
           VALUES (?, ?, ?, 'original', ?, ?, ?)""",
        (event.lastrowid, guild, number, destination, message, "unverified" if message else "missing"),
    )
