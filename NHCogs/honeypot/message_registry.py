"""Durable index of Discord messages observed by Honeypot."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TypeVar

from NHCogs.storage import Migrations, SQLiteConnectionManager, apply_migrations

log = logging.getLogger("red.Honeypot")
_T = TypeVar("_T")

MESSAGE_REGISTRY_RETENTION_DAYS = 14
MAX_BUFFERED_RECORDS = 256


def _create_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE observed_messages (
            message_id INTEGER PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            author_id INTEGER NOT NULL,
            created_at_utc INTEGER NOT NULL,
            pinned INTEGER NOT NULL CHECK (pinned IN (0, 1)),
            author_kind TEXT NOT NULL
                CHECK (author_kind IN ('member', 'bot', 'webhook')),
            fingerprint TEXT
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX idx_observed_messages_channel
        ON observed_messages (guild_id, channel_id, message_id DESC)
        """
    )
    connection.execute(
        """
        CREATE INDEX idx_observed_messages_author
        ON observed_messages (guild_id, author_id, message_id DESC)
        """
    )


MIGRATIONS: Migrations = (_create_schema,)


@dataclass(frozen=True, slots=True)
class MessageRecord:
    message_id: int
    guild_id: int
    channel_id: int
    author_id: int
    created_at: datetime
    pinned: bool
    author_kind: str
    fingerprint: str | None = None


def _to_timestamp(value: datetime) -> int:
    if value.tzinfo is None:
        raise ValueError("created_at must be timezone-aware")
    return int(value.timestamp() * 1_000_000)


def _record_from_row(row: sqlite3.Row) -> MessageRecord:
    return MessageRecord(
        message_id=row["message_id"],
        guild_id=row["guild_id"],
        channel_id=row["channel_id"],
        author_id=row["author_id"],
        created_at=datetime.fromtimestamp(
            row["created_at_utc"] / 1_000_000,
            tz=timezone.utc,
        ),
        pinned=bool(row["pinned"]),
        author_kind=row["author_kind"],
        fingerprint=row["fingerprint"],
    )


class MessageRegistry:
    def __init__(self, database_path: str | Path) -> None:
        self.database_path = Path(database_path)
        self._db = SQLiteConnectionManager(self.database_path)
        self._lock = asyncio.Lock()
        self._pending: dict[int, MessageRecord] = {}
        self._flush_interval: float | None = None
        self._flush_handle: asyncio.TimerHandle | None = None
        self._flush_task: asyncio.Task[None] | None = None
        self._inflight_flush: (
            tuple[asyncio.Future[None], dict[int, MessageRecord]] | None
        ) = None

    def open(self, *, flush_interval: float | None = None) -> None:
        self._db.open()
        self._flush_interval = flush_interval

    async def flush(self) -> None:
        async with self._lock:
            await self._flush_locked()

    async def close(self) -> None:
        self._cancel_flush_timer()
        self._flush_interval = None
        cancellation: asyncio.CancelledError | None = None
        try:
            flush_task = self._flush_task
            self._flush_task = None
            if flush_task is not None:
                while True:
                    try:
                        await asyncio.shield(flush_task)
                        break
                    except asyncio.CancelledError as error:
                        if flush_task.cancelled():
                            break
                        cancellation = error
                    except Exception:
                        break
            while True:
                try:
                    async with self._lock:
                        await self._flush_locked()
                    break
                except asyncio.CancelledError as error:
                    cancellation = error
        finally:
            self._db.close()
        if cancellation is not None:
            raise cancellation

    def _cancel_flush_timer(self) -> None:
        if self._flush_handle is not None:
            self._flush_handle.cancel()
            self._flush_handle = None

    def _arm_flush_timer(self) -> None:
        if self._flush_interval is None or self._flush_handle is not None:
            return
        loop = asyncio.get_running_loop()
        self._flush_handle = loop.call_later(
            self._flush_interval,
            self._trigger_scheduled_flush,
        )

    def _trigger_scheduled_flush(self) -> None:
        self._flush_handle = None
        if not self._pending and self._inflight_flush is None:
            return
        if self._flush_task is not None and not self._flush_task.done():
            return
        self._flush_task = asyncio.create_task(self._background_flush())

    async def _background_flush(self) -> None:
        try:
            async with self._lock:
                await self._flush_locked()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Failed to flush buffered message registry records")
            if self._pending or self._inflight_flush is not None:
                self._arm_flush_timer()

    def _restore_batch(self, batch: dict[int, MessageRecord]) -> None:
        # Preserve first-observed entries when re-queuing on failure
        restored = dict(batch)
        for message_id, record in self._pending.items():
            restored.setdefault(message_id, record)
        self._pending = restored

    def _on_inflight_done(self, future: asyncio.Future[None]) -> None:
        if future.cancelled():
            return
        error = future.exception()
        if self._inflight_flush is None or self._inflight_flush[0] is not future:
            return
        if error is None:
            self._inflight_flush = None
            return
        self._arm_flush_timer()

    async def _settle_inflight_locked(self, *, suppress_error: bool = False) -> None:
        if self._inflight_flush is None:
            return
        future, inflight_batch = self._inflight_flush
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            raise
        except Exception:
            if self._inflight_flush is not None and self._inflight_flush[0] is future:
                self._inflight_flush = None
                self._restore_batch(inflight_batch)
                self._arm_flush_timer()
            if not suppress_error:
                raise
            return
        if self._inflight_flush is not None and self._inflight_flush[0] is future:
            self._inflight_flush = None

    async def _flush_locked(self) -> None:
        self._cancel_flush_timer()
        await self._settle_inflight_locked(suppress_error=True)
        if not self._pending:
            return
        batch = self._pending
        self._pending = {}
        future = asyncio.ensure_future(
            asyncio.to_thread(self._observe_batch_sync, tuple(batch.values()))
        )
        self._inflight_flush = (future, batch)
        future.add_done_callback(self._on_inflight_done)
        await self._settle_inflight_locked()

    async def _run_sync(self, func: Callable[..., _T], *args: object) -> _T:
        async with self._lock:
            await self._flush_locked()
            return await asyncio.to_thread(func, *args)

    async def initialize(self) -> None:
        await self._run_sync(self._initialize_sync)

    def _initialize_sync(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._db.connection() as connection:
            apply_migrations(connection, MIGRATIONS, label="message registry")

    async def observe(self, record: MessageRecord) -> None:
        async with self._lock:
            self._pending.setdefault(record.message_id, record)
            if (
                self._flush_interval is None
                or len(self._pending) >= MAX_BUFFERED_RECORDS
            ):
                await self._flush_locked()
            else:
                self._arm_flush_timer()

    def _observe_batch_sync(self, records: tuple[MessageRecord, ...]) -> None:
        rows = [
            (
                record.message_id,
                record.guild_id,
                record.channel_id,
                record.author_id,
                _to_timestamp(record.created_at),
                int(record.pinned),
                record.author_kind,
                record.fingerprint,
            )
            for record in records
        ]
        with self._db.transaction() as connection:
            connection.executemany(
                """
                INSERT OR IGNORE INTO observed_messages (
                    message_id,
                    guild_id,
                    channel_id,
                    author_id,
                    created_at_utc,
                    pinned,
                    author_kind,
                    fingerprint
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )

    async def recent_by_author(
        self,
        guild_id: int,
        author_id: int,
        *,
        limit: int | None = None,
        since_utc: datetime | None = None,
        exclude_message_id: int | None = None,
        before_message_id: int | None = None,
        exclude_pinned: bool = True,
    ) -> tuple[MessageRecord, ...]:
        return await self._run_sync(
            self._recent_by_author_sync,
            guild_id,
            author_id,
            limit,
            since_utc,
            exclude_message_id,
            before_message_id,
            exclude_pinned,
        )

    def _recent_by_author_sync(  # noqa: PLR0917 - mirrors the public query contract
        self,
        guild_id: int,
        author_id: int,
        limit: int | None,
        since_utc: datetime | None,
        exclude_message_id: int | None,
        before_message_id: int | None,
        exclude_pinned: bool,
    ) -> tuple[MessageRecord, ...]:
        conditions = ["guild_id = ?", "author_id = ?"]
        parameters: list[int] = [guild_id, author_id]
        if since_utc is not None:
            conditions.append("created_at_utc >= ?")
            parameters.append(_to_timestamp(since_utc))
        if exclude_message_id is not None:
            conditions.append("message_id != ?")
            parameters.append(exclude_message_id)
        if before_message_id is not None:
            conditions.append("message_id < ?")
            parameters.append(before_message_id)
        if exclude_pinned:
            conditions.append("pinned = 0")
        query = f"""
            SELECT *
            FROM observed_messages
            WHERE {" AND ".join(conditions)}
            ORDER BY message_id DESC
        """
        if limit is not None:
            query += " LIMIT ?"
            parameters.append(limit)
        with self._db.connection() as connection:
            rows = connection.execute(query, parameters).fetchall()
        return tuple(_record_from_row(row) for row in rows)

    async def recent_in_channel(
        self,
        guild_id: int,
        channel_id: int,
        *,
        limit: int,
        before_message_id: int | None = None,
        after_message_id: int | None = None,
        since_utc: datetime | None = None,
        exclude_pinned: bool = True,
    ) -> tuple[MessageRecord, ...]:
        return await self._run_sync(
            self._recent_in_channel_sync,
            guild_id,
            channel_id,
            limit,
            before_message_id,
            after_message_id,
            since_utc,
            exclude_pinned,
        )

    def _recent_in_channel_sync(  # noqa: PLR0917 - mirrors the public query contract
        self,
        guild_id: int,
        channel_id: int,
        limit: int,
        before_message_id: int | None,
        after_message_id: int | None,
        since_utc: datetime | None,
        exclude_pinned: bool,
    ) -> tuple[MessageRecord, ...]:
        conditions = ["guild_id = ?", "channel_id = ?"]
        parameters: list[int] = [guild_id, channel_id]
        if before_message_id is not None:
            conditions.append("message_id < ?")
            parameters.append(before_message_id)
        if after_message_id is not None:
            conditions.append("message_id > ?")
            parameters.append(after_message_id)
        if since_utc is not None:
            conditions.append("created_at_utc >= ?")
            parameters.append(_to_timestamp(since_utc))
        if exclude_pinned:
            conditions.append("pinned = 0")
        parameters.append(limit)
        with self._db.connection() as connection:
            rows = connection.execute(
                f"""
                SELECT *
                FROM observed_messages
                WHERE {" AND ".join(conditions)}
                ORDER BY message_id DESC
                LIMIT ?
                """,
                parameters,
            ).fetchall()
        return tuple(_record_from_row(row) for row in rows)

    async def get_in_channel(
        self,
        guild_id: int,
        channel_id: int,
        message_id: int,
        *,
        since_utc: datetime | None = None,
    ) -> MessageRecord | None:
        return await self._run_sync(
            self._get_in_channel_sync,
            guild_id,
            channel_id,
            message_id,
            since_utc,
        )

    def _get_in_channel_sync(
        self,
        guild_id: int,
        channel_id: int,
        message_id: int,
        since_utc: datetime | None,
    ) -> MessageRecord | None:
        conditions = ["guild_id = ?", "channel_id = ?", "message_id = ?"]
        parameters = [guild_id, channel_id, message_id]
        if since_utc is not None:
            conditions.append("created_at_utc >= ?")
            parameters.append(_to_timestamp(since_utc))
        with self._db.connection() as connection:
            row = connection.execute(
                f"""
                SELECT *
                FROM observed_messages
                WHERE {" AND ".join(conditions)}
                """,
                parameters,
            ).fetchone()
        return None if row is None else _record_from_row(row)

    async def matching_channel_count(
        self,
        guild_id: int,
        author_id: int,
        fingerprint: str,
        *,
        since_utc: datetime,
        through_utc: datetime | None = None,
    ) -> int:
        return await self._run_sync(
            self._matching_channel_count_sync,
            guild_id,
            author_id,
            fingerprint,
            since_utc,
            through_utc,
        )

    def _matching_channel_count_sync(
        self,
        guild_id: int,
        author_id: int,
        fingerprint: str,
        since_utc: datetime,
        through_utc: datetime | None = None,
    ) -> int:
        upper_bound = " AND created_at_utc <= ?" if through_utc is not None else ""
        parameters: list[int | str] = [guild_id, author_id, fingerprint, _to_timestamp(since_utc)]
        if through_utc is not None:
            parameters.append(_to_timestamp(through_utc))
        with self._db.connection() as connection:
            row = connection.execute(
                f"""
                SELECT COUNT(DISTINCT channel_id)
                FROM observed_messages
                WHERE guild_id = ?
                  AND author_id = ?
                  AND fingerprint = ?
                  AND created_at_utc >= ?
                  {upper_bound}
                """,
                parameters,
            ).fetchone()
        return int(row[0])

    async def set_pinned(self, message_id: int, pinned: bool) -> None:
        await self._run_sync(self._set_pinned_sync, message_id, pinned)

    def _set_pinned_sync(self, message_id: int, pinned: bool) -> None:
        with self._db.transaction() as connection:
            connection.execute(
                "UPDATE observed_messages SET pinned = ? WHERE message_id = ?",
                (int(pinned), message_id),
            )

    async def forget(self, message_id: int) -> None:
        await self._delete_where("message_id = ?", (message_id,))

    async def forget_many(self, message_ids: Collection[int]) -> None:
        ids = tuple(message_ids)
        if not ids:
            return
        placeholders = ", ".join("?" for _ in ids)
        await self._delete_where(f"message_id IN ({placeholders})", ids)

    async def forget_channel(self, guild_id: int, channel_id: int) -> None:
        await self._delete_where(
            "guild_id = ? AND channel_id = ?",
            (guild_id, channel_id),
        )

    async def forget_user(self, user_id: int) -> None:
        await self._delete_where("author_id = ?", (user_id,))

    async def forget_guild(self, guild_id: int) -> None:
        await self._delete_where("guild_id = ?", (guild_id,))

    async def _delete_where(
        self,
        condition: str,
        parameters: tuple[int, ...],
    ) -> int:
        return await self._run_sync(self._delete_where_sync, condition, parameters)

    def _delete_where_sync(
        self,
        condition: str,
        parameters: tuple[int, ...],
    ) -> int:
        with self._db.transaction() as connection:
            cursor = connection.execute(
                f"DELETE FROM observed_messages WHERE {condition}",
                parameters,
            )
            return cursor.rowcount

    async def prune(self, before_utc: datetime) -> int:
        return await self._delete_where(
            "created_at_utc < ?",
            (_to_timestamp(before_utc),),
        )
