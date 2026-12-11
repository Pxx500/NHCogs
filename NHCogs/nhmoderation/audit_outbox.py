"""Durable identities and acknowledgements for sealed Discord audit posts."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from time import time

from ..storage import (
    SQLiteConnectionManager,
    apply_migrations,
    finish_thread,
    get_path_coordination,
)

RETENTION_SECONDS = 24 * 60 * 60
# Discord describes nonce deduplication as lasting a few minutes. Keep application
# retries short and anchor them to the first attempt across process restarts.
NONCE_RETRY_SECONDS = 30
BATCH_SECONDS = 10
MAX_RECORDS = 5
MAX_SUBJECTS = 3
MAX_ACTIVE_DESTINATIONS = 2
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


class UnconfirmedDelivery(Exception):
    """The first attempt may have succeeded. Leave the part for reconciliation."""


@dataclass(frozen=True)
class AuditPart:
    guild_id: int
    channel_id: int
    nonce: str
    payload: dict
    attempt_deadline: float


def render_descriptions(events: list[dict]) -> str:
    if len(events) == 1:
        return events[0]["details"]["description"]
    return "\n\n".join(f"<t:{int(item['at'])}:T> · {item['details']['description']}" for item in events)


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


class AuditOutbox:
    """SQLite operations run on the audit writer, with one sender per destination."""

    def __init__(self, path: Path, *, clock=time):
        self._database = SQLiteConnectionManager(path, persistent=True, enable_wal=False)
        self._clock = clock
        self._writer = None

    async def io(self, callback, *args):
        if self._writer is None:
            self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="nh-audit-storage")
        return await finish_thread(callback, *args, executor=self._writer)

    def open(self):
        self._database.open()
        with self._database.connection() as conn:
            # A confirmed post must disappear from the queue's SQLite files even
            # on a quiet server where no later writes would recycle old WAL pages.
            if conn.execute("PRAGMA journal_mode = TRUNCATE").fetchone()[0] != "truncate":
                raise RuntimeError("Cannot initialize the audit queue journal")
            conn.execute("PRAGMA secure_delete = ON")
            apply_migrations(conn, (_create_parts,), label="audit outbox")

    def close(self):
        self._database.close()
        if self._writer is not None:
            self._writer.shutdown(wait=False)
            self._writer = None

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

    def collect(self, event: AuditEvent) -> str:
        """Commit this event to the current compatible window or open its successor."""
        group_key = json.dumps([event.sources, event.private, event.presentation])
        record = {"id": secrets.token_hex(8), "subject": event.subject_id, "kind": event.kind,
                  "at": event.received_at, "details": event.details}
        with self._database.connection() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            now = self._clock()
            tail = conn.execute("""
                SELECT nonce, payload, ready_at, group_key FROM audit_parts
                WHERE guild_id = ? AND channel_id = ? AND group_key IS NOT NULL
            """, (event.guild_id, event.channel_id)).fetchone()
            if (tail is not None and tail["group_key"] == group_key
                    and max(now, event.received_at) < tail["ready_at"] and event.batchable):
                payload = json.loads(tail["payload"])
                events = payload["events"]
                subjects = {item["subject"] for item in events} | {event.subject_id}
                same_kind = all(item["kind"] == event.kind for item in events)
                if (None not in subjects and len(subjects) <= MAX_SUBJECTS and (len(subjects) == 1 or same_kind)
                        and event.received_at >= events[-1]["at"]):
                    events.append(record)
                    limit = 4096 if event.presentation[0] else 2000
                    if ("description" not in record["details"]
                            or len(render_descriptions(events).encode("utf-16-le")) <= 2 * limit):
                        conn.execute("UPDATE audit_parts SET payload = ? WHERE nonce = ?",
                                     (json.dumps(payload), tail["nonce"]))
                        if len(events) == MAX_RECORDS:
                            self._seal_open(conn, event.guild_id, event.channel_id)
                        return tail["nonce"]
            self._seal_open(conn, event.guild_id, event.channel_id)
            payload = {"sources": event.sources, "private": event.private, "presentation": event.presentation,
                       "events": [record]}
            return self._insert(conn, event.guild_id, event.channel_id, event.received_at, payload,
                                ready_at=event.received_at + BATCH_SECONDS, group_key=group_key if event.batchable else None)

    def begin_attempt(self, nonce: str) -> AuditPart | None:
        """Call after admission, immediately before submitting to the Discord client."""
        with self._database.connection() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            now = self._clock()
            row = conn.execute("""
                SELECT * FROM audit_parts AS part
                WHERE nonce = ? AND held = 0 AND expires_at > ? AND ready_at <= ? AND NOT EXISTS (
                    SELECT 1 FROM audit_parts AS older
                    WHERE older.guild_id = part.guild_id AND older.channel_id = part.channel_id
                      AND older.sequence < part.sequence AND older.held = 0 AND older.expires_at > ?
                )
            """, (nonce, now, now, now)).fetchone()
            if row is None:
                return None
            first_attempt = row["first_attempt"]
            ambiguous = first_attempt is not None and not 0 <= now - first_attempt < NONCE_RETRY_SECONDS
            if first_attempt is None:
                first_attempt = now
                conn.execute("UPDATE audit_parts SET first_attempt = ?, group_key = NULL WHERE nonce = ?", (now, nonce))
            elif ambiguous:
                conn.execute("UPDATE audit_parts SET held = 1 WHERE nonce = ?", (nonce,))
        if ambiguous:
            raise UnconfirmedDelivery("A previous audit send could not be confirmed")
        return AuditPart(row["guild_id"], row["channel_id"], nonce, json.loads(row["payload"]),
                         min(row["expires_at"], first_attempt + NONCE_RETRY_SECONDS))

    def inspect(self, nonce: str):
        with self._database.connection() as conn:
            row = conn.execute("SELECT payload FROM audit_parts WHERE nonce = ? AND held = 0 AND expires_at > ?",
                               (nonce, self._clock())).fetchone()
            return json.loads(row[0]) if row is not None else None

    @staticmethod
    def _retain(conn, row, events):
        if not events:
            conn.execute("DELETE FROM audit_parts WHERE nonce = ?", (row["nonce"],))
            return
        payload = json.loads(row["payload"])
        payload["events"] = events
        # A previously attempted nonce identifies its original content. A redacted
        # version can still be reconciled, but cannot be sent with that nonce.
        conn.execute("""
            UPDATE audit_parts SET payload = ?, group_key = NULL, held = (first_attempt IS NOT NULL)
            WHERE nonce = ?
        """, (json.dumps(payload), row["nonce"]))

    def restrict(self, nonce, permitted_ids):
        with self._database.connection() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM audit_parts WHERE nonce = ?", (nonce,)).fetchone()
            if row:
                events = json.loads(row["payload"])["events"]
                self._retain(conn, row, [event for event in events if event["id"] in permitted_ids])

    def forget_guild(self, guild_id):
        with self._database.connection() as conn, conn:
            conn.execute("DELETE FROM audit_parts WHERE guild_id = ?", (guild_id,))

    def forget_user(self, user_id):
        with self._database.connection() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute("""
                SELECT * FROM audit_parts WHERE EXISTS (
                    SELECT 1 FROM json_each(payload, '$.events') AS item
                    WHERE json_extract(item.value, '$.subject') = ?
                       OR json_extract(item.value, '$.details.actor') = ?
                )
            """, (user_id, user_id)).fetchall()
            for row in rows:
                events = json.loads(row["payload"])["events"]
                self._retain(conn, row, [event for event in events if event["subject"] != user_id
                                         and event["details"].get("actor") != user_id])

    def schedule(self, busy: set[tuple[int, int]], limit: int):
        """Return at most one due nonce per free destination and the next timed wakeup."""
        now = self._clock()
        with self._database.connection() as conn, conn:
            conn.execute("BEGIN")
            wake = conn.execute("SELECT MIN(expires_at) FROM audit_parts").fetchone()[0]
            due = []
            if limit:
                # Only placeholders are generated. The set is bounded by the sender count.
                exclude = ""
                params = [now]
                if busy:
                    placeholders = ", ".join("(?, ?)" for _ in busy)
                    exclude = f"AND (guild_id, channel_id) NOT IN (VALUES {placeholders})"
                    params.extend(value for route in busy for value in route)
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

    def retry_after(self, nonce: str, delay: float):
        with self._database.connection() as conn, conn:
            conn.execute("""
                UPDATE audit_parts SET ready_at = MIN(?, COALESCE(first_attempt + ?, expires_at))
                WHERE nonce = ? AND held = 0
            """, (self._clock() + delay, NONCE_RETRY_SECONDS, nonce))

    async def deliver(self, nonce, publish):
        """Publish one admitted part. Leave uncertain attempts on disk for recovery."""
        part = await self.io(self.begin_attempt, nonce)
        if part is None:
            return
        if self._clock() >= part.attempt_deadline:
            return
        # The window governs starting an application attempt. Let an admitted
        # discord.py call settle its own global and route waits before any retry.
        message = await publish(part)
        if (message is None or message.channel.id != part.channel_id or message.guild is None
                or message.guild.id != part.guild_id or not message.id):
            raise RuntimeError("Discord did not confirm the audit message in its destination")
        await self.io(self.confirm, part.guild_id, part.channel_id, part.nonce)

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
            counts = dict(conn.execute("""
                SELECT guild_id, COUNT(*) FROM audit_parts WHERE expires_at <= ? GROUP BY guild_id
            """, (now,)))
            conn.execute("DELETE FROM audit_parts WHERE expires_at <= ?", (now,))
            return counts


class AuditPublisher:
    """Discover pending routes on startup and run one send at a time per route."""

    def __init__(self, store, dispatch, report):
        self.store = store
        self._dispatch = dispatch
        self._report = report
        self._changed = asyncio.Event()
        self._stopping = False
        # A reloaded cog can receive new events while a previously submitted Discord
        # call settles. Keep those routes reserved until their actual tasks finish.
        self._coordination = get_path_coordination(store._database.path)
        self._active = vars(self._coordination).setdefault("audit_route_tasks", {})
        self._owned = set()

    def wake(self):
        self._changed.set()

    def stop(self):
        self._stopping = True
        self.wake()

    async def _send(self, guild_id, channel_id, nonce):
        try:
            await self._dispatch(guild_id, channel_id, nonce)
        except UnconfirmedDelivery:
            await self._report(guild_id, "A previous audit send could not be confirmed")
        except Exception:
            # The next attempt discovers a stale nonce before any new POST. For
            # preflight failures, keep the never-sent part eligible until expiry.
            await self.store.io(self.store.retry_after, nonce, 1.0)

    def _finished(self, route, task):
        del self._active[route]
        self._owned.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("Failed to settle audit delivery in guild %s (%s)", route[0], type(task.exception()).__name__)
        self.wake()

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
                expired = await self.store.io(self.store.expire)
                for guild_id, count in expired.items():
                    await self._report(guild_id, f"{count} pending audit posts expired")
                due, delay = await self.store.io(self.store.schedule, set(self._active),
                                                 MAX_ACTIVE_DESTINATIONS - len(self._active))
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
            if self._owned:
                await asyncio.wait(self._owned.copy())

    def _prior_finished(self, task):
        self.wake()
