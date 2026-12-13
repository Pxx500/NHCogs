"""Durable index of Discord messages observed by Honeypot."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TypeVar

from NHCogs.storage import (
    CLOSE_FLUSH_RETRY_DELAYS,
    Migrations,
    SQLiteConnectionManager,
    apply_migrations,
    close_sqlite_async,
    finish_thread,
    is_transient_sqlite_lock,
    wait_uninterruptible,
)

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


@dataclass
class _InflightRegistryFlush:
    batch: dict[int, MessageRecord]
    started: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    succeeded: bool = False
    error: BaseException | None = None
    future: asyncio.Future[None] | None = None


class MessageRegistry:
    CLOSE_FLUSH_RETRY_DELAYS = CLOSE_FLUSH_RETRY_DELAYS

    def __init__(self, database_path: str | Path) -> None:
        self.database_path = Path(database_path)
        self._db = SQLiteConnectionManager(self.database_path)
        self._lock = asyncio.Lock()
        self._pending: dict[int, MessageRecord] = {}
        self._flush_interval: float | None = None
        self._flush_handle: asyncio.TimerHandle | None = None
        self._flush_task: asyncio.Task[None] | None = None
        self._inflight_flush: _InflightRegistryFlush | None = None

    def open(self, *, flush_interval: float | None = None) -> None:
        self._db.open()
        self._flush_interval = flush_interval

    async def flush(self) -> None:
        async with self._lock:
            await self._flush_locked()

    async def _await_flush_task(self) -> asyncio.CancelledError | None:
        flush_task = self._flush_task
        self._flush_task = None
        if flush_task is None:
            return None
        cancellation: asyncio.CancelledError | None = None
        while not flush_task.done():
            try:
                await asyncio.wait({flush_task})
            except asyncio.CancelledError as error:
                cancellation = error
        if not flush_task.cancelled():
            flush_task.exception()
        return cancellation

    async def close(self) -> None:
        self._cancel_flush_timer()
        self._flush_interval = None
        cancellation: asyncio.CancelledError | None = None
        try:
            task_cancel = await self._await_flush_task()
            if task_cancel is not None:
                cancellation = task_cancel
            retry_index = 0
            while True:
                try:
                    async with self._lock:
                        await self._flush_locked()
                    break
                except asyncio.CancelledError as error:
                    cancellation = error
                except sqlite3.OperationalError as error:
                    if (
                        not is_transient_sqlite_lock(error)
                        or retry_index >= len(self.CLOSE_FLUSH_RETRY_DELAYS)
                    ):
                        raise
                    delay = self.CLOSE_FLUSH_RETRY_DELAYS[retry_index]
                    retry_index += 1
                    sleep_cancel = await wait_uninterruptible(delay)
                    if sleep_cancel is not None:
                        cancellation = sleep_cancel
        finally:
            try:
                await close_sqlite_async(self._db.close)
            except asyncio.CancelledError as error:
                cancellation = error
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

    def _run_inflight_batch(self, inflight: _InflightRegistryFlush) -> None:
        inflight.started.set()
        try:
            self._observe_batch_sync(tuple(inflight.batch.values()))
            inflight.succeeded = True
        except BaseException as error:
            inflight.error = error
            raise
        finally:
            inflight.done.set()

    def _on_inflight_done(self, inflight: _InflightRegistryFlush) -> None:
        future = inflight.future
        if future is None or future.cancelled():
            return
        error = future.exception()
        if self._inflight_flush is not inflight:
            return
        if error is None:
            self._inflight_flush = None
            return
        self._arm_flush_timer()

    async def _settle_inflight_locked(self, *, suppress_error: bool = False) -> None:
        inflight = self._inflight_flush
        if inflight is None or inflight.future is None:
            return
        future = inflight.future
        if future.cancelled():
            if inflight.started.is_set() and not inflight.done.is_set():
                await asyncio.get_running_loop().run_in_executor(
                    None, inflight.done.wait
                )
            if self._inflight_flush is inflight:
                self._inflight_flush = None
                if not inflight.succeeded:
                    self._restore_batch(inflight.batch)
                    self._arm_flush_timer()
                    if not suppress_error and inflight.error is not None:
                        raise inflight.error
            return
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            raise
        except Exception:
            if self._inflight_flush is inflight:
                self._inflight_flush = None
                if not inflight.succeeded:
                    self._restore_batch(inflight.batch)
                    self._arm_flush_timer()
            if not suppress_error:
                raise
            return
        if self._inflight_flush is inflight:
            self._inflight_flush = None

    async def _flush_locked(self) -> None:
        self._cancel_flush_timer()
        await self._settle_inflight_locked(suppress_error=True)
        if not self._pending:
            return
        batch = self._pending
        inflight = _InflightRegistryFlush(batch=batch)
        try:
            future = asyncio.get_running_loop().run_in_executor(
                None, self._run_inflight_batch, inflight
            )
        except BaseException:
            self._arm_flush_timer()
            raise
        self._pending = {}
        inflight.future = future
        self._inflight_flush = inflight

        def _done(_fut: asyncio.Future[None], item: _InflightRegistryFlush = inflight) -> None:
            self._on_inflight_done(item)

        future.add_done_callback(_done)
        await self._settle_inflight_locked()

    async def _run_sync(self, func: Callable[..., _T], *args: object) -> _T:
        async with self._lock:
            await self._flush_locked()
            return await finish_thread(func, *args)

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
        channel_ids: Collection[int] | None = None,
    ) -> tuple[MessageRecord, ...]:
        if channel_ids is not None and not channel_ids:
            return ()
        return await self._run_sync(
            self._recent_by_author_sync,
            guild_id,
            author_id,
            limit,
            since_utc,
            exclude_message_id,
            before_message_id,
            exclude_pinned,
            tuple(channel_ids) if channel_ids is not None else None,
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
        channel_ids: tuple[int, ...] | None,
    ) -> tuple[MessageRecord, ...]:
        conditions = ["guild_id = ?", "author_id = ?"]
        parameters: list[int] = [guild_id, author_id]
        if channel_ids is not None:
            placeholders = ", ".join("?" for _ in channel_ids)
            conditions.append(f"channel_id IN ({placeholders})")
            parameters.extend(channel_ids)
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
