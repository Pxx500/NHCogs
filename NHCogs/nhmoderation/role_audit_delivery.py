from __future__ import annotations

import asyncio
import json
import secrets
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from time import time

import discord

from ..storage import SQLiteConnectionManager, close_sqlite_async, finish_thread

ROLE_WINDOW_SECONDS = 1.0
ROLE_CHANGES_PER_POST = 30
AUDIT_REPLAY_SECONDS = 300
RETRY_DELAYS = (0.25, 1, 2, 4)


@dataclass(frozen=True)
class RoleChange:
    guild_id: int
    member_id: int
    channel_id: int
    received_at: float
    entry_id: int | None
    actor_id: int | None
    reason: str | None
    changes: list[tuple[str, int]]
    context: list[tuple[str, str]]


class RoleAuditDelivery:
    """Store pending role changes before sending and reuse a batch's nonce on retry."""

    def __init__(self, path: Path, send, report_failure) -> None:
        self._database = SQLiteConnectionManager(path)
        self._send = send
        self._report_failure = report_failure
        self._changed = asyncio.Event()

    async def enqueue(self, change: RoleChange) -> None:
        try:
            await finish_thread(self._write, change)
        finally:
            self._changed.set()

    async def has_recorded(self, guild_id: int, entry_id: int) -> bool:
        return await finish_thread(self._has_recorded, guild_id, entry_id)

    def _has_recorded(self, guild_id: int, entry_id: int) -> bool:
        with self._database.connection() as conn:
            return conn.execute(
                "SELECT 1 FROM role_audit_seen WHERE guild_id = ? AND entry_id = ? AND seen_at >= ?",
                (guild_id, entry_id, time() - AUDIT_REPLAY_SECONDS),
            ).fetchone() is not None

    async def remember(self, guild_id: int, entry_id: int) -> None:
        await finish_thread(self._remember, guild_id, entry_id)

    def _remember(self, guild_id: int, entry_id: int) -> None:
        with self._database.connection() as conn, conn:
            self._record_entry(conn, guild_id, entry_id)

    @staticmethod
    def _record_entry(conn, guild_id: int, entry_id: int) -> bool:
        now = time()
        conn.execute("DELETE FROM role_audit_seen WHERE seen_at < ?", (now - AUDIT_REPLAY_SECONDS,))
        return bool(conn.execute(
            "INSERT OR IGNORE INTO role_audit_seen VALUES (?, ?, ?)", (guild_id, entry_id, now),
        ).rowcount)

    def _write(self, change: RoleChange) -> None:
        with self._database.connection() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            if change.entry_id is not None and not self._record_entry(conn, change.guild_id, change.entry_id):
                return
            for start in range(0, len(change.changes), ROLE_CHANGES_PER_POST):
                part = change.changes[start:start + ROLE_CHANGES_PER_POST]
                self._append(conn, change, part, [] if start else change.context)

    @staticmethod
    def _append(conn, change: RoleChange, part: list[tuple[str, int]], context: list[tuple[str, str]]) -> None:
        tail = conn.execute("""
            SELECT * FROM role_audit_batches WHERE guild_id = ? AND member_id = ?
            ORDER BY batch_id DESC LIMIT 1
        """, (change.guild_id, change.member_id)).fetchone()
        can_group = change.actor_id is not None and not change.context
        if tail is not None and not tail["sealed"]:
            previous = json.loads(tail["changes"])
            same_stream = (
                can_group and tail["actor_id"] == change.actor_id and tail["reason"] == change.reason
                and tail["channel_id"] == change.channel_id
            )
            if (same_stream and change.received_at <= tail["deadline"]
                    and len(previous) + len(part) <= ROLE_CHANGES_PER_POST):
                conn.execute("UPDATE role_audit_batches SET changes = ? WHERE batch_id = ?",
                             (json.dumps(previous + part), tail["batch_id"]))
                return
            conn.execute("UPDATE role_audit_batches SET sealed = 1, deadline = MIN(deadline, ?) WHERE batch_id = ?",
                         (change.received_at, tail["batch_id"]))
        deadline = change.received_at + ROLE_WINDOW_SECONDS if can_group else change.received_at
        conn.execute("""
            INSERT INTO role_audit_batches
                (guild_id, channel_id, member_id, actor_id, reason, deadline, sealed, nonce, changes, context)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (change.guild_id, change.channel_id, change.member_id, change.actor_id, change.reason, deadline,
              not can_group, secrets.token_hex(10), json.dumps(part), json.dumps(context)))

    async def run(self) -> None:
        await finish_thread(self._database.open)
        try:
            while True:
                self._changed.clear()
                batch, delay = await finish_thread(self._next)
                if batch is None:
                    try:
                        await asyncio.wait_for(self._changed.wait(), timeout=delay)
                    except asyncio.TimeoutError:
                        pass
                    continue
                await self._deliver(batch)
        finally:
            await close_sqlite_async(self._database.close)

    def _next(self) -> tuple[dict | None, float | None]:
        now = time()
        with self._database.connection() as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            batch = conn.execute("""
                SELECT batch.* FROM role_audit_batches AS batch
                WHERE NOT EXISTS (
                    SELECT 1 FROM role_audit_batches AS earlier
                    WHERE earlier.guild_id = batch.guild_id AND earlier.member_id = batch.member_id
                    AND earlier.batch_id < batch.batch_id
                )
                ORDER BY batch.deadline, batch.batch_id LIMIT 1
            """).fetchone()
            if batch is not None and batch["deadline"] <= now:
                conn.execute("UPDATE role_audit_batches SET sealed = 1 WHERE batch_id = ?", (batch["batch_id"],))
                return dict(batch), None
        return None, batch["deadline"] - now if batch is not None else None

    async def _deliver(self, batch: dict) -> None:
        try:
            await self._send(batch)
        except Exception as error:
            attempt = batch["attempts"]
            if attempt < len(RETRY_DELAYS) and _is_retryable(error):
                delay = max(RETRY_DELAYS[attempt], getattr(error, "retry_after", 0))
                await finish_thread(self._retry, batch["batch_id"], time() + delay)
                return
            await self._report_failure(batch["guild_id"], type(error).__name__)
        await finish_thread(self._finish, batch["batch_id"])

    def _retry(self, batch_id: int, deadline: float) -> None:
        with self._database.connection() as conn, conn:
            conn.execute(
                "UPDATE role_audit_batches SET deadline = ?, attempts = attempts + 1 WHERE batch_id = ?",
                (deadline, batch_id),
            )

    def _finish(self, batch_id: int) -> None:
        with self._database.connection() as conn, conn:
            conn.execute("DELETE FROM role_audit_batches WHERE batch_id = ?", (batch_id,))


def _is_retryable(error: Exception) -> bool:
    if isinstance(error, discord.HTTPException):
        return error.status == HTTPStatus.TOO_MANY_REQUESTS or error.status >= HTTPStatus.INTERNAL_SERVER_ERROR
    return isinstance(error, (discord.RateLimited, OSError, asyncio.TimeoutError))
