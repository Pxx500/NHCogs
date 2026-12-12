"""Durable identities and acknowledgements for sealed Discord audit posts."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from http import HTTPStatus
from pathlib import Path
from time import time

from ..messages import message as text
from ..storage import (
    SQLiteConnectionManager,
    apply_migrations,
    finish_worker,
    get_path_coordination,
)

RETENTION_SECONDS = 24 * 60 * 60
# Discord describes nonce deduplication as lasting a few minutes. Keep application
# retries short and anchor them to the first attempt across process restarts.
NONCE_RETRY_SECONDS = 30
BATCH_SECONDS = 10
MAX_RECORDS = 5
MAX_SUBJECTS = 3
MAX_OPTIONAL_LOOKUPS = 8
ROUTE_PAGE_SIZE = 32
MAX_ACTIVE_NOTICES = 2
log = logging.getLogger("red.NHModeration.audit")


@dataclass(frozen=True)
class AuditEvent:
    guild_id: int
    channel_id: int
    subject_id: int | None
    kind: str
    received_at: float
    sources: tuple[tuple[int, bool], ...]
    private: bool
    presentation: tuple[bool, int | None, str]
    details: dict
    batchable: bool = True
    record_id: str | None = None


@dataclass(eq=False)
class _ActiveIntake:
    users: set[int] = field(default_factory=set)
    guilds: set[int] = field(default_factory=set)


class AuditPreflightError(PermissionError):
    """The local checks stopped this attempt before giving it to the Discord client."""


class _DiscordRejection(Exception):
    """Only raised for a response to this audit post, after handing it to the client."""

    def __init__(self, status, retry_after):
        self.status = status
        self.retry_after = retry_after


class UnconfirmedDelivery(Exception):
    """The first attempt may have succeeded. Leave the part for reconciliation."""


@dataclass(frozen=True)
class AuditPart:
    guild_id: int
    channel_id: int
    nonce: str
    payload: dict
    attempt_deadline: float


def _display_groups(events, compact_members):
    group = []
    for item in events:
        if group and not (
            compact_members and item["kind"] == group[0]["kind"] == "user_change"
            and item["subject"] == group[0]["subject"] and item["details"].get("member_label")
            and group[-1]["at"] <= item["at"]
        ):
            yield group
            group = []
        group.append(item)
    if group:
        yield group


def _member_sections(group):
    sections = []
    for item in group:
        data = item["details"]
        previous = sections[-1] if sections else {}
        if previous.get("flag_transition") and data.get("flag_transition"):
            start, middle = previous["flag_transition"]
            before, end = data["flag_transition"]
            # Keep each step if a flag changed twice or the attribution changed.
            changed_twice = (start ^ middle) & (before ^ end)
            if (middle == before and not changed_twice
                    and previous["fields"][2:] == data["fields"][2:]):
                sections[-1] = {**data, "flag_transition": (start, end),
                                "fields": [previous["fields"][0], *data["fields"][1:]]}
                continue
        sections.append(data)
    return sections


def display_fields(record: dict, details: dict) -> list:
    fields = details["fields"]
    if record["kind"] == "user_change" and record["subject"] is not None and details.get("actor") == record["subject"]:
        actor_label = text("audit.resource.actor")
        return [field for field in fields if field[0] != actor_label]
    return fields


def render_descriptions(events: list[dict], *, compact_members=True) -> str:
    grouped = len(events) > 1

    def description(record, data, *, show_title=True):
        body = data["description"]
        if "title" not in data:
            return body
        if grouped and data.get("member_label"):
            body = body.partition("\n")[2]
        title = f"**{data['title']}**" if show_title else None
        fields = display_fields(record, data)
        return "\n".join(filter(None, (title, body, *(f"{name}: {value}" for name, value in fields))))

    rows = []
    previous_member = None
    for group in _display_groups(events, compact_members):
        item = group[0]
        data = item["details"]
        if len(group) > 1:
            row = "\n".join(description(item, section, show_title=index == 0)
                            for index, section in enumerate(_member_sections(group)))
        else:
            row = description(item, data)
        member = None
        if grouped:
            start, end = int(item["at"]), int(group[-1]["at"])
            timestamp = f"<t:{start}:T>"
            if end != start:
                timestamp += f"–<t:{end}:T>"
            row = f"{timestamp} · {row}"
            member = data.get("member_label")
        if item["kind"] == "commands_used":
            member = text("audit.command.caller", id=item["subject"])
        if member and member != previous_member:
            row = member + "\n" + row
        rows.append(row)
        previous_member = member
    return "\n\n".join(rows)


def _create_parts(conn):
    conn.execute("""
        CREATE TABLE audit_parts (
            sequence INTEGER PRIMARY KEY,
            nonce TEXT NOT NULL UNIQUE,
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            ready_at REAL NOT NULL,
            group_key TEXT,
            expires_at REAL NOT NULL,
            first_attempt REAL,
            held INTEGER NOT NULL DEFAULT 0,
            payload TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX audit_route ON audit_parts(guild_id, channel_id, sequence) WHERE held = 0")
    conn.execute("CREATE INDEX audit_expiry ON audit_parts(expires_at)")
    conn.execute("CREATE UNIQUE INDEX audit_open ON audit_parts(guild_id, channel_id) WHERE group_key IS NOT NULL")


def _create_role_receipts(conn):
    conn.execute("""
        CREATE TABLE role_receipts (
            guild_id INTEGER NOT NULL, entry_id INTEGER NOT NULL, seen_at REAL NOT NULL,
            PRIMARY KEY (guild_id, entry_id)
        )
    """)
    conn.execute("CREATE INDEX role_receipt_age ON role_receipts(seen_at)")


def _add_failure_count(conn):
    conn.execute("ALTER TABLE audit_parts ADD COLUMN failures INTEGER NOT NULL DEFAULT 0")
    conn.execute("ALTER TABLE audit_parts ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
    conn.execute("UPDATE audit_parts SET attempts = 1 WHERE first_attempt IS NOT NULL")


def _configure_audit_connection(conn):
    # Clear removed content from both the database and rollback journal on commit,
    # including privacy requests that open a temporary connection after unload.
    if conn.execute("PRAGMA journal_mode = TRUNCATE").fetchone()[0] != "truncate":
        raise RuntimeError("Cannot initialize the audit queue journal")
    conn.execute("PRAGMA secure_delete = ON")


class AuditOutbox:
    """SQLite operations run on the audit writer, with one sender per destination."""

    def __init__(self, path: Path, *, clock=time):
        self._database = SQLiteConnectionManager(path, enable_wal=False, configure=_configure_audit_connection)
        self._coordination = get_path_coordination(path)
        self._sends = vars(self._coordination).setdefault("audit_inflight_claims", {})
        self._intakes = vars(self._coordination).setdefault("audit_active_intakes", set())
        self._lookups: dict[str, asyncio.Event] = vars(self._coordination).setdefault("audit_active_lookups", {})
        self._clock = clock
        self.blocked_guilds: frozenset[int] = frozenset()
        self._writer_lock = threading.Lock()
        self._writer: ThreadPoolExecutor | None = None

    @contextmanager
    def track_lookup(self, record_id):
        """Register before the SQLite write so even a full batch waits for its lookup."""
        if record_id is None or len(self._lookups) >= MAX_OPTIONAL_LOOKUPS:
            yield False
            return
        pending = self._lookups[record_id] = asyncio.Event()
        try:
            yield True
        finally:
            self._lookups.pop(record_id)
            pending.set()

    async def wait_for_lookups(self, records):
        for record in records:
            pending = self._lookups.get(record["id"])
            if pending is not None:
                await pending.wait()

    @contextmanager
    def track_intake(self):
        token = _ActiveIntake()
        with self._coordination.state_lock:
            self._intakes.add(token)
        try:
            yield token
        finally:
            with self._coordination.state_lock:
                self._intakes.discard(token)

    async def io(self, callback, *args):
        # Submit before close can detach and shut down the same executor.
        with self._writer_lock:
            worker = asyncio.get_running_loop().run_in_executor(self._writer, callback, *args)
        return await finish_worker(worker)

    def open(self):
        self._database.open()
        try:
            with self._database.connection() as conn:
                apply_migrations(conn, (_create_parts, _create_role_receipts, _add_failure_count), label="audit outbox")
        except BaseException:
            self.close()
            raise
        with self._writer_lock:
            if self._writer is None:
                self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="nh-audit-storage")

    def close(self):
        self._database.close()
        with self._writer_lock:
            writer, self._writer = self._writer, None
        if writer is not None:
            writer.shutdown(wait=False)

    @staticmethod
    def _insert(conn, guild_id, channel_id, received_at, payload, *, ready_at, group_key):
        nonce = "nh-" + secrets.token_hex(11)
        conn.execute("""
            INSERT INTO audit_parts (nonce, guild_id, channel_id, expires_at, payload, ready_at, group_key)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (nonce, guild_id, channel_id, received_at + RETENTION_SECONDS, json.dumps(payload), ready_at, group_key))
        return nonce

    def append(self, guild_id: int, channel_id: int, received_at: float, payload: dict) -> str:
        """Queue a sealed part whose content and destination are already final."""
        with self._database.connection() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            self._seal_open(conn, guild_id, channel_id)
            return self._insert(conn, guild_id, channel_id, received_at, payload, ready_at=received_at, group_key=None)

    def _seal_open(self, conn, guild_id, channel_id):
        conn.execute("""
            UPDATE audit_parts SET group_key = NULL, ready_at = MIN(ready_at, ?)
            WHERE guild_id = ? AND channel_id = ? AND group_key IS NOT NULL
        """, (self._clock(), guild_id, channel_id))

    def _claim_role(self, conn, guild_id, entry_id):
        now = self._clock()
        conn.execute("DELETE FROM role_receipts WHERE seen_at < ?", (now - 300,))
        return bool(conn.execute("INSERT OR IGNORE INTO role_receipts VALUES (?, ?, ?)",
                                 (guild_id, entry_id, now)).rowcount)

    def has_recorded(self, guild_id, entry_id):
        with self._database.connection() as conn:
            return conn.execute(
                "SELECT 1 FROM role_receipts WHERE guild_id = ? AND entry_id = ? AND seen_at >= ?",
                (guild_id, entry_id, self._clock() - 300),
            ).fetchone() is not None

    def remember_role(self, guild_id, entry_id):
        with self._database.connection() as conn, conn:
            self._claim_role(conn, guild_id, entry_id)

    def resolve_record(self, nonce, record_id, updates, suppress=False, entry_id=None, *, intake=None):
        """Finalize optional attribution before the first attempt, preserving the original delivery identity."""
        with self._database.connection() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM audit_parts WHERE nonce = ? AND first_attempt IS NULL AND expires_at > ?",
                               (nonce, self._clock())).fetchone()
            if row is None:
                return False
            payload = json.loads(row["payload"])
            events = payload["events"]
            record = next((item for item in events if item["id"] == record_id), None)
            if (record is None or record["details"].get("lookup_closed")
                    or (entry_id is not None and not self._claim_role(conn, row["guild_id"], entry_id))):
                return False
            if "fields" in updates:
                updates["user_refs"] = self._field_users(updates["fields"])
            if intake is not None and (updates.get("actor") in intake.users or updates.get("inviter") in intake.users
                                       or intake.users.intersection(updates.get("user_refs", ()))):
                suppress = True
            series = record["details"].get("role_series")
            if series:
                # A large role change is saved atomically in standalone parts. Its
                # attribution and suppression apply to every part before the first send.
                parts = conn.execute("""
                    SELECT nonce, payload FROM audit_parts WHERE guild_id = ? AND channel_id = ?
                    AND first_attempt IS NULL AND json_extract(payload, '$.events[0].details.role_series') = ?
                """, (row["guild_id"], row["channel_id"], series)).fetchall()
                for part in parts:
                    if suppress:
                        conn.execute("DELETE FROM audit_parts WHERE nonce = ?", (part["nonce"],))
                    else:
                        content = json.loads(part["payload"])
                        content["events"][0]["details"].update(updates)
                        conn.execute("UPDATE audit_parts SET payload = ? WHERE nonce = ?",
                                     (json.dumps(content), part["nonce"]))
                return True
            if suppress:
                events.remove(record)
            else:
                record["details"].update(updates)
            if events:
                conn.execute("UPDATE audit_parts SET payload = ? WHERE nonce = ?", (json.dumps(payload), nonce))
            else:
                conn.execute("DELETE FROM audit_parts WHERE nonce = ?", (nonce,))
            return True

    def collect(self, event: AuditEvent, entry_id=None, intake=None) -> str | None:
        """Commit this event to the current compatible window or open its successor."""
        with self._database.connection() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if "fields" in event.details:
                refs = self._field_users(event.details["fields"])
                event = replace(event, details={**event.details, "user_refs": refs})
            if intake is not None:
                # The SQLite write transaction orders an overlapping deletion with this intake,
                # including intake still running in a cog that was reloaded.
                if (event.guild_id in intake.guilds or event.subject_id in intake.users
                        or event.details.get("actor") in intake.users
                        or event.details.get("inviter") in intake.users
                        or intake.users.intersection(event.details.get("user_refs", ()))):
                    return None
                if intake.users and self._pending_lookup(event.details):
                    event = replace(event, details=self._close_lookup(event.details))
            if entry_id is not None and not self._claim_role(conn, event.guild_id, entry_id):
                return None
            descriptions = event.details.get("role_sections")
            if descriptions:
                details = dict(event.details)
                del details["role_sections"]
                series = secrets.token_hex(8)
                for index, description in enumerate(descriptions):
                    section = replace(event, batchable=False, details={**details, "description": description,
                                                                       "role_series": series})
                    nonce = self._collect_one(conn, section)
                    if index == 0:
                        first = nonce
                return first
            return self._collect_one(conn, event)

    def _collect_one(self, conn, event):
        group_key = json.dumps([event.sources, event.private, event.presentation])
        record = {"id": event.record_id or secrets.token_hex(8), "subject": event.subject_id, "kind": event.kind,
                  "at": event.received_at, "details": event.details}
        now = self._clock()
        tail = conn.execute("""
            SELECT nonce, payload, ready_at, group_key FROM audit_parts
            WHERE guild_id = ? AND channel_id = ? AND group_key IS NOT NULL
        """, (event.guild_id, event.channel_id)).fetchone()
        if (tail is not None and tail["group_key"] == group_key
                and max(now, event.received_at) < tail["ready_at"] and event.batchable):
            payload = json.loads(tail["payload"])
            events = payload["events"]
            # Commit order remains authoritative for consecutive gateway changes.
            # A clock correction or a slow listener may produce an earlier timestamp;
            # its original deadline may shorten the window, never extend it.
            deadline = min(tail["ready_at"], event.received_at + BATCH_SECONDS)
            latest = max(now, event.received_at, *(item["at"] for item in events))
            subjects = {item["subject"] for item in events} | {event.subject_id}
            same_kind = all(item["kind"] == event.kind for item in events)
            if (None not in subjects and len(subjects) <= MAX_SUBJECTS and (len(subjects) == 1 or same_kind)
                    and latest < deadline):
                events.append(record)
                limit = 4096 if event.presentation[0] else 2000
                reserve = sum(item["details"].get("lookup_reserve", 0) for item in events)
                # Reserve the full size until lookups and ignore rules settle each record.
                expanded = render_descriptions(events, compact_members=False)
                if len(expanded.encode("utf-16-le")) <= 2 * (limit - reserve):
                    conn.execute("""
                        UPDATE audit_parts SET payload = ?, ready_at = ?, expires_at = MIN(expires_at, ?)
                        WHERE nonce = ?
                    """, (json.dumps(payload), deadline, event.received_at + RETENTION_SECONDS, tail["nonce"]))
                    if len(events) == MAX_RECORDS:
                        self._seal_open(conn, event.guild_id, event.channel_id)
                    return tail["nonce"]
        self._seal_open(conn, event.guild_id, event.channel_id)
        payload = {"sources": event.sources, "private": event.private, "presentation": event.presentation,
                   "events": [record]}
        return self._insert(conn, event.guild_id, event.channel_id, event.received_at, payload,
                            ready_at=event.received_at + BATCH_SECONDS, group_key=group_key if event.batchable else None)

    def begin_attempt(self, nonce: str, expected_payload=None) -> AuditPart | None:
        """Call after admission, immediately before submitting to the Discord client."""
        with self._database.connection() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            now = self._clock()
            row = conn.execute("""
                SELECT * FROM audit_parts AS part
                WHERE nonce = ? AND held = 0 AND expires_at > ? AND ready_at <= ? AND NOT EXISTS (
                    SELECT 1 FROM audit_parts AS older
                    WHERE older.guild_id = part.guild_id AND older.channel_id = part.channel_id
                      AND older.sequence < part.sequence AND older.held = 0
                )
            """, (nonce, now, now)).fetchone()
            if row is None:
                return None
            payload = json.loads(row["payload"])
            if expected_payload is not None and payload != expected_payload:
                return None
            first_attempt = row["first_attempt"]
            ambiguous = first_attempt is not None and not 0 <= now - first_attempt < NONCE_RETRY_SECONDS
            if first_attempt is None:
                first_attempt = now
                conn.execute("UPDATE audit_parts SET first_attempt = ?, group_key = NULL WHERE nonce = ?", (now, nonce))
            elif ambiguous:
                conn.execute("UPDATE audit_parts SET held = 1 WHERE nonce = ?", (nonce,))
            if not ambiguous:
                conn.execute("UPDATE audit_parts SET attempts = attempts + 1 WHERE nonce = ?", (nonce,))
        if ambiguous:
            raise UnconfirmedDelivery(text("audit.delivery.unconfirmed"))
        return AuditPart(row["guild_id"], row["channel_id"], nonce, payload,
                         min(row["expires_at"], first_attempt + NONCE_RETRY_SECONDS))

    def inspect(self, nonce: str):
        with self._database.connection() as conn:
            row = conn.execute("SELECT payload FROM audit_parts WHERE nonce = ? AND held = 0 AND expires_at > ?",
                               (nonce, self._clock())).fetchone()
            return json.loads(row[0]) if row is not None else None

    def guild_status(self, guild_id):
        now = self._clock()
        with self._database.connection() as conn:
            count, held, expiry, size = conn.execute("""
                SELECT COUNT(*), COALESCE(SUM(held), 0), MIN(expires_at),
                       COALESCE(SUM(length(CAST(payload AS BLOB))), 0)
                FROM audit_parts WHERE guild_id = ? AND expires_at > ?
            """, (guild_id, now)).fetchone()
        age = max(0, int(now + RETENTION_SECONDS - expiry)) if expiry else 0
        return count - held, held, age, size

    def _invalidate(self, nonce):
        with self._coordination.state_lock:
            if claim := self._sends.get(nonce):
                claim.set()

    def _retain(self, conn, row, events):
        self._invalidate(row["nonce"])
        if not events:
            conn.execute("DELETE FROM audit_parts WHERE nonce = ?", (row["nonce"],))
            return
        payload = json.loads(row["payload"])
        payload["events"] = events
        # A previously attempted nonce identifies its original content. A redacted
        # version can still be reconciled, but cannot be sent with that nonce.
        conn.execute("""
            UPDATE audit_parts SET payload = ?, expires_at = ?, group_key = NULL, held = (first_attempt IS NOT NULL)
            WHERE nonce = ?
        """, (json.dumps(payload), min(event["at"] for event in events) + RETENTION_SECONDS, row["nonce"]))

    def restrict(self, nonce, permitted_ids):
        with self._database.connection() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM audit_parts WHERE nonce = ?", (nonce,)).fetchone()
            if row:
                events = json.loads(row["payload"])["events"]
                self._retain(conn, row, [event for event in events if event["id"] in permitted_ids])

    def forget_guild(self, guild_id):
        with self._database.connection() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            with self._coordination.state_lock:
                for token in self._intakes:
                    token.guilds.add(guild_id)
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'audit_parts'").fetchone():
                return
            for nonce, in conn.execute("SELECT nonce FROM audit_parts WHERE guild_id = ?", (guild_id,)):
                self._invalidate(nonce)
            conn.execute("DELETE FROM audit_parts WHERE guild_id = ?", (guild_id,))
            conn.execute("DELETE FROM role_receipts WHERE guild_id = ?", (guild_id,))

    @staticmethod
    def _field_users(fields):
        # Discord user mentions identify inviters, thread owners and individual
        # channel-overwrite targets. Role and channel mentions have different prefixes.
        return sorted({int(match) for _, value in fields for match in re.findall(r"<@!?(\d{1,20})>", value)})

    @staticmethod
    def _pending_lookup(details):
        return not details.get("lookup_closed") and bool(details.get("role_lookup"))

    @staticmethod
    def _close_lookup(details):
        # A late lookup could reattach the erased actor. Keep the unattributed change.
        return {**details, "role_lookup": None, "lookup_reserve": 0, "lookup_closed": True}

    def forget_user(self, user_id):
        with self._database.connection() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            with self._coordination.state_lock:
                for token in self._intakes:
                    token.users.add(user_id)
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'audit_parts'").fetchone():
                return
            rows = conn.execute("""
                SELECT * FROM audit_parts WHERE EXISTS (
                    SELECT 1 FROM json_each(payload, '$.events') AS item
                    WHERE json_extract(item.value, '$.subject') = ?
                       OR json_extract(item.value, '$.details.actor') = ?
                       OR json_extract(item.value, '$.details.inviter') = ?
                       OR (json_extract(item.value, '$.details.lookup_closed') IS NULL AND
                           json_extract(item.value, '$.details.role_lookup') IS NOT NULL)
                       OR EXISTS (SELECT 1 FROM json_each(item.value, '$.details.user_refs') WHERE value = ?)
                )
            """, (user_id, user_id, user_id, user_id)).fetchall()
            for row in rows:
                retained = []
                for event in json.loads(row["payload"])["events"]:
                    details = event["details"]
                    if user_id in (event["subject"], details.get("actor"), details.get("inviter"), *details.get("user_refs", ())):
                        continue
                    if self._pending_lookup(details):
                        event["details"] = self._close_lookup(details)
                    retained.append(event)
                self._retain(conn, row, retained)

    def schedule(self, busy: set[tuple[int, int]], limit: int):
        """Return at most one due nonce per free destination and the next timed wakeup."""
        now = self._clock()
        with self._database.connection() as conn, conn:
            conn.execute("BEGIN")
            wake = conn.execute("SELECT MIN(expires_at) FROM audit_parts").fetchone()[0]
            due = []
            if limit:
                exclude = ""
                params = [now]
                if busy:
                    exclude = """AND (guild_id, channel_id) NOT IN (
                        SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') FROM json_each(?)
                    )"""
                    params.append(json.dumps(list(busy)))
                if self.blocked_guilds:
                    exclude += " AND guild_id NOT IN (SELECT value FROM json_each(?))"
                    params.append(json.dumps(sorted(self.blocked_guilds)))
                rows = conn.execute(f"""
                    SELECT guild_id, channel_id, nonce, ready_at FROM audit_parts WHERE sequence IN (
                        SELECT MIN(sequence) FROM audit_parts
                        WHERE held = 0 AND expires_at > ? {exclude} GROUP BY guild_id, channel_id
                    ) ORDER BY ready_at, sequence LIMIT ?
                """, (*params, limit))
                for guild_id, channel_id, nonce, ready_at in rows:
                    if ready_at > now:
                        wake = min(ready_at, wake)
                        break
                    due.append((guild_id, channel_id, nonce))
        return due, None if wake is None else max(0, wake - now)

    def switch_to_text(self, nonce, expected_payload):
        """Keep the text representation stable even if embed permissions return during a retry."""
        with self._database.connection() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT payload FROM audit_parts WHERE nonce = ? AND first_attempt IS NULL",
                               (nonce,)).fetchone()
            if row is None or json.loads(row["payload"]) != expected_payload:
                return None
            payload = json.loads(row["payload"])
            if len(render_descriptions(payload["events"]).encode("utf-16-le")) > 2 * 2000:
                return None
            payload["presentation"][0] = False
            conn.execute("UPDATE audit_parts SET payload = ?, group_key = NULL WHERE nonce = ?",
                         (json.dumps(payload), nonce))
            return payload

    def cancel_reservation(self, nonce):
        """Undo only an attempt proven never to have entered the transport."""
        with self._database.connection() as conn, conn:
            conn.execute("""
                UPDATE audit_parts SET attempts = attempts - 1,
                    first_attempt = CASE WHEN attempts = 1 THEN NULL ELSE first_attempt END,
                    held = CASE WHEN attempts = 1 THEN 0 ELSE held END
                WHERE nonce = ? AND attempts > 0
            """, (nonce,))

    def record_failure(self, nonce, status, retry_after=0, preflight=False):
        """Classify a completed attempt or preflight failure. Never retry a stale uncertain send."""
        now = self._clock()
        with self._database.connection() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT first_attempt, failures, attempts, expires_at FROM audit_parts WHERE nonce = ? AND held = 0",
                               (nonce,)).fetchone()
            if row is None:
                return None
            first, failures, attempts, expiry = row
            temporary_denial = status in (HTTPStatus.FORBIDDEN, HTTPStatus.TOO_MANY_REQUESTS)
            rejected = (status is not None and HTTPStatus.BAD_REQUEST <= status < HTTPStatus.INTERNAL_SERVER_ERROR
                        and not temporary_denial)
            if rejected and attempts <= 1:
                conn.execute("DELETE FROM audit_parts WHERE nonce = ?", (nonce,))
                return text("audit.delivery.rejected", status=status)
            if temporary_denial and attempts == 1 and not preflight:
                # A definite rejection of our only submitted operation permits a later retry.
                conn.execute("UPDATE audit_parts SET first_attempt = NULL, attempts = 0 WHERE nonce = ?", (nonce,))
                first = None
            if first is not None and (rejected or not 0 <= now - first < NONCE_RETRY_SECONDS):
                conn.execute("UPDATE audit_parts SET held = 1, group_key = NULL WHERE nonce = ?", (nonce,))
                return text("audit.delivery.unconfirmed")
            delay = max(min(60, 2 ** min(failures, 6)), retry_after)
            deadline = min(now + delay, expiry)
            if first is not None:
                deadline = min(deadline, first + NONCE_RETRY_SECONDS)
            conn.execute("UPDATE audit_parts SET group_key = NULL, ready_at = ?, failures = failures + 1 WHERE nonce = ?",
                         (deadline, nonce))
            if status == HTTPStatus.FORBIDDEN and failures == 0:
                return text("audit.delivery.permission")
            return None

    async def deliver(self, nonce, publish, expected_payload=None):
        """Publish one admitted part. Leave uncertain attempts on disk for recovery."""
        claim = threading.Event()
        with self._coordination.state_lock:
            if nonce in self._sends:
                return
            self._sends[nonce] = claim
        try:
            part = await self.io(self.begin_attempt, nonce, expected_payload)
            if part is None:
                return
            if claim.is_set() or self._clock() >= part.attempt_deadline:
                await self.io(self.cancel_reservation, nonce)
                return
            # From here the Discord call owns its retries; a purge cannot recall an in-flight call.
            try:
                message = await publish(part)
            except AuditPreflightError:
                await self.io(self.cancel_reservation, nonce)
                raise
            except Exception as error:
                status = getattr(error, "status", None)
                if status is None and hasattr(error, "retry_after"):
                    status = HTTPStatus.TOO_MANY_REQUESTS
                if status is None:
                    raise
                raise _DiscordRejection(status, getattr(error, "retry_after", 0)) from None
            if (message is None or message.channel.id != part.channel_id or message.guild is None
                    or message.guild.id != part.guild_id or not message.id):
                raise RuntimeError("Discord did not confirm the audit message in its destination")
            await self.io(self.confirm, part.guild_id, part.channel_id, part.nonce)
        finally:
            with self._coordination.state_lock:
                self._sends.pop(nonce, None)

    def confirm(self, guild_id: int, channel_id: int, nonce: str) -> bool:
        with self._database.connection() as conn, conn:
            return bool(conn.execute("""
                DELETE FROM audit_parts WHERE guild_id = ? AND channel_id = ? AND nonce = ?
                AND first_attempt IS NOT NULL
            """, (guild_id, channel_id, nonce)).rowcount)

    async def confirm_message(self, message, bot_id: int) -> bool:
        if (message.author.id != bot_id or message.webhook_id is not None or message.guild is None
                or not isinstance(message.nonce, str) or not message.nonce.startswith("nh-")):
            return False
        return await self.io(self.confirm, message.guild.id, message.channel.id, message.nonce)

    def expire(self) -> dict[int, int]:
        with self._database.connection() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            now = self._clock()
            counts: dict[int, int] = {}
            rows = conn.execute("SELECT * FROM audit_parts WHERE expires_at <= ?", (now,)).fetchall()
            for row in rows:
                payload = json.loads(row["payload"])
                events = payload.get("events", [])
                retained = [event for event in events if event["at"] + RETENTION_SECONDS > now]
                removed = len(events) - len(retained) if events else 1
                counts[row["guild_id"]] = counts.get(row["guild_id"], 0) + removed
                self._retain(conn, row, retained)
            conn.execute("DELETE FROM role_receipts WHERE seen_at < ?", (now - 300,))
            return counts


class AuditPublisher:
    """Discover pending routes on startup and run one send at a time per route."""

    def __init__(self, store, dispatch, report):
        self.store = store
        self._dispatch = dispatch
        self._report = report
        self._changed = asyncio.Event()
        self._stopping = False
        self._stopped = asyncio.Event()
        # A reloaded cog can receive new events while a previously submitted Discord
        # call settles. Keep those routes reserved until their actual tasks finish.
        self._coordination = get_path_coordination(store._database.path)
        self._active = vars(self._coordination).setdefault("audit_route_tasks", {})
        self._owned = set()
        self._notices = set()
        self._storage_delayed = False

    def wake(self):
        self._changed.set()

    def stop(self, admission=None):
        self._stopping = True
        self._stopped.set()
        if admission is not None:
            admission.cancel_waiting(self._owned | self._notices)
        self.wake()

    def notice(self, guild_id, detail):
        log.warning("Audit delivery in guild %s: %s", guild_id, detail)
        if len(self._notices) < MAX_ACTIVE_NOTICES:
            task = asyncio.create_task(self._notify(guild_id, detail))
            self._notices.add(task)
            task.add_done_callback(self._notices.discard)

    async def _notify(self, guild_id, detail):
        try:
            await self._report(guild_id, detail)
        except Exception as error:
            log.warning("Failed to report audit delivery in guild %s (%s)", guild_id, type(error).__name__)

    async def _send(self, guild_id, channel_id, nonce):
        try:
            await self._dispatch(guild_id, channel_id, nonce)
        except UnconfirmedDelivery as error:
            self.notice(guild_id, str(error))
        except Exception as error:
            preflight = isinstance(error, AuditPreflightError)
            status = error.status if isinstance(error, _DiscordRejection) else HTTPStatus.FORBIDDEN if preflight else None
            detail = await self.store.io(self.store.record_failure, nonce, status, getattr(error, "retry_after", 0), preflight)
            if detail:
                self.notice(guild_id, detail)

    def _finished(self, route, task):
        del self._active[route]
        self._owned.discard(task)
        if not task.cancelled() and task.exception() is not None:
            self._storage_delayed = True
            log.error("Failed to settle audit delivery in guild %s (%s)", route[0], type(task.exception()).__name__)
        self.wake()

    async def _next(self):
        try:
            expired = await self.store.io(self.store.expire)
            for guild_id, count in expired.items():
                self.notice(guild_id, text("audit.delivery.expired", count=count))
            # Only the shared scheduler limits active HTTP calls. Keep one
            # candidate per destination, even when other channels are parked.
            due, delay = await self.store.io(self.store.schedule, set(self._active), ROUTE_PAGE_SIZE)
            if len(due) == ROUTE_PAGE_SIZE:
                self.wake()
            return due, delay
        except (sqlite3.Error, OSError) as error:
            log.warning("Audit storage unavailable (%s)", type(error).__name__)
            self._storage_delayed = True
            return [], 0

    async def run(self):
        owner = getattr(self._coordination, "audit_publisher", None)
        if owner is not None and not owner._stopping:
            raise RuntimeError("The audit queue already has an active publisher")
        self._coordination.audit_publisher = self
        for task in self._active.values():
            task.add_done_callback(self._prior_finished)
        try:
            while not self._stopping:
                self._changed.clear()
                if self._storage_delayed:
                    self._storage_delayed = False
                    try:
                        await asyncio.wait_for(self._stopped.wait(), timeout=1)
                    except asyncio.TimeoutError:
                        pass
                    if self._stopping:
                        break
                due, delay = await self._next()
                if self._stopping:
                    break
                for guild_id, channel_id, nonce in due:
                    route = (guild_id, channel_id)
                    task = asyncio.create_task(self._send(guild_id, channel_id, nonce))
                    self._active[route] = task
                    self._owned.add(task)
                    task.add_done_callback(partial(self._finished, route))
                try:
                    await asyncio.wait_for(self._changed.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
        finally:
            self.stop()
            if self._coordination.audit_publisher is self:
                self._coordination.audit_publisher = None
            if pending := self._owned | self._notices:
                await asyncio.wait(pending)

    def _prior_finished(self, task):
        self.wake()
