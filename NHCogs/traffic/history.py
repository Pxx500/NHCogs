"""Bounded local history of authenticated Discord REST observations."""

from __future__ import annotations

import asyncio
import csv
import logging
import math
import platform
import sqlite3
import time
from collections.abc import Iterator
from concurrent.futures import Future
from contextlib import ExitStack, closing, suppress
from datetime import datetime, timedelta, timezone
from importlib import metadata
from io import StringIO
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
from typing import NamedTuple
from uuid import uuid4

from NHCogs.storage import connect, finish_thread, get_path_coordination

logger = logging.getLogger(__name__)

RETENTION_DAYS = 14
_MICROSECONDS = 1_000_000
_EVENT_LIMIT = 8192
_CONTROL_RESERVE = 32
_ROW_LIMIT = 2_000_000
_BATCH_SIZE = 256
_COMMIT_DELAY_SECONDS = 0.025
_EVICTION_CHUNK = 20_000
_WAIT_SECONDS = 3
_RETRY_SECONDS = 1
_MAINTENANCE_SECONDS = 60
_WARNING_SECONDS = 60
_POLL_SECONDS = 0.1
_COVERAGE_EVENTS = {
    "transport_unavailable",
    "transport_logical_only",
    "transport_traced",
    "transport_changed",
    "transport_closed",
    "transport_observer_failed",
}
_TRAFFIC_EVENTS = {
    "operation_started",
    "operation_finished",
    "operation_failed",
    "operation_cancelled",
    "http_attempt_started",
    "http_attempt_response",
    "http_attempt_failed",
    "http_attempt_cancelled",
}
_FIELDS = (
    "guild_id",
    "channel_id",
    "operation_id",
    "task_id",
    "cog",
    "handler",
    "trigger",
    "method",
    "route",
    "attempt",
    "status",
    "duration_ms",
    "retry_after_ms",
)
_COLUMNS = (
    "timestamp",
    "run",
    "event",
    *_FIELDS,
    "reason",
    "dropped_events",
    "gap_start",
    "gap_end",
)
_RUN_COLUMNS = ("capture_started_at", "red_version", "discord_py_version", "python_version")
_CSV_SCOPE = (
    "Guild-scoped authenticated REST and global coverage only "
    "(excludes webhook adapter sends, interactions, CDN, Gateway and unscoped REST)"
)
_INSERT = f"INSERT INTO events ({', '.join(_COLUMNS)}) VALUES ({', '.join('?' for _ in _COLUMNS)})"
_EXPORT_EVENTS = (
    f"SELECT events.*, {', '.join(_RUN_COLUMNS)} FROM events JOIN runs ON runs.run_id = events.run"
)
_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY NOT NULL,
    capture_started_at INTEGER NOT NULL,
    red_version TEXT NOT NULL,
    discord_py_version TEXT NOT NULL,
    python_version TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp INTEGER NOT NULL,
    run TEXT NOT NULL REFERENCES runs(run_id),
    event TEXT NOT NULL,
    guild_id INTEGER,
    channel_id INTEGER,
    operation_id INTEGER,
    task_id INTEGER,
    cog TEXT,
    handler TEXT,
    trigger TEXT,
    method TEXT,
    route TEXT,
    attempt INTEGER,
    status INTEGER,
    duration_ms REAL,
    retry_after_ms REAL,
    reason TEXT,
    dropped_events INTEGER,
    gap_start INTEGER,
    gap_end INTEGER
);
CREATE INDEX IF NOT EXISTS events_time ON events(timestamp);
CREATE INDEX IF NOT EXISTS events_guild_time ON events(guild_id, timestamp);
CREATE INDEX IF NOT EXISTS events_gap_end ON events(gap_end) WHERE gap_end IS NOT NULL;
CREATE INDEX IF NOT EXISTS events_run ON events(run);
CREATE TABLE IF NOT EXISTS capture (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    revision INTEGER NOT NULL,
    run TEXT NOT NULL REFERENCES runs(run_id),
    recorded_at INTEGER NOT NULL,
    active INTEGER NOT NULL
);
"""

_Row = tuple
_Gap = tuple[int, int, int]
_Fence = tuple[int, int]


class _Request(NamedTuple):
    guild_id: int | None
    result: Future[_Fence | None]


def _now() -> int:
    return time.time_ns() // 1000


def _retention_start() -> int:
    return _now() - int(timedelta(days=RETENTION_DAYS).total_seconds()) * _MICROSECONDS


def _timestamp(value: datetime) -> int:
    if value.utcoffset() is None:
        message = "Use timezone-aware timestamps"
        raise ValueError(message)
    utc_epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    delta = value - utc_epoch
    return (delta.days * 86_400 + delta.seconds) * _MICROSECONDS + delta.microseconds


def _format_timestamp(value: int) -> str:
    seconds, microseconds = divmod(value, _MICROSECONDS)
    return (
        datetime.fromtimestamp(seconds, timezone.utc)
        .replace(microsecond=microseconds)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def _installed_version(project: str) -> str:
    try:
        return metadata.version(project)
    except metadata.PackageNotFoundError:
        return "unknown"


def _bounded_value(field: str, value: object) -> str | int | float | None:
    if field in {"cog", "handler", "trigger", "method", "route"}:
        if type(value) is str:
            return value[:192].encode("utf-8", errors="replace").decode()
        return None
    if type(value) is int and 0 <= value <= 2**63 - 1:
        return value
    if field in {"duration_ms", "retry_after_ms"} and type(value) is float:
        return value if math.isfinite(value) and value >= 0 else None
    return None


class TrafficHistory:
    """Own capture, retention and tenant-scoped CSV export for one SQLite path."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._run = uuid4().hex
        self._queue: Queue[_Row | _Request] = Queue(_EVENT_LIMIT + _CONTROL_RESERVE)
        self._stop = Event()
        self._ready: Future[None] = Future()
        self._done: Future[None] = Future()
        self._thread: Thread | None = None
        self._state = "starting"
        self._capture_lock = Lock()
        self._guild_cutoffs: dict[int, int | None] = {}
        self._last_operation_id = 0
        self._drops: dict[str, _Gap] = {}
        self._drop_lock = Lock()
        self._retry_removal: int | None = None

    @property
    def health(self) -> str:
        """Return writer state without traffic details or tenant counts."""
        if self._state == "capturing" and self._drops:
            return "degraded"
        return self._state

    async def start(self) -> None:
        if self._stop.is_set():
            return
        if self._thread is None:
            self._thread = Thread(target=self._writer, name="discord-traffic-history", daemon=True)
            self._thread.start()
        try:
            await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(self._ready)), _WAIT_SECONDS)
        except asyncio.TimeoutError:
            if self._state == "starting":
                self._state = "unavailable"

    async def close(self) -> None:
        with self._capture_lock:
            self._stop.set()
        if self._thread is None:
            self._state = "stopped"
            return
        try:
            await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(self._done)), _WAIT_SECONDS)
        except asyncio.TimeoutError:
            self._state = "unavailable"
            logger.warning("Discord traffic history could not flush before shutdown")

    def emit(self, event: str, **fields: object) -> None:
        """Offer a capture event without waiting for SQLite or queue capacity."""
        if self._stop.is_set() or self._thread is None:
            return
        now = _now()
        guild_id = operation_id = None
        if event in _COVERAGE_EVENTS:
            row = self._marker(now, event)
        elif event in _TRAFFIC_EVENTS:
            values = tuple(_bounded_value(field, fields.get(field)) for field in _FIELDS)
            guild_id, operation_id = values[0], values[2]
            if guild_id == 0:
                # Zero is reserved for process-wide coverage rows
                return
            row = (now, self._run, event, *values, None, None, None, None)
        else:
            return
        with self._capture_lock:
            if self._stop.is_set() or self._guild_excludes(guild_id, operation_id):
                return
            try:
                if self._queue.qsize() >= _EVENT_LIMIT:
                    raise Full
                self._queue.put_nowait(row)
            except Full:
                self._record_drops("queue_overflow", (1, now, now))

    def _guild_excludes(self, guild_id: object, operation_id: object) -> bool:
        if isinstance(operation_id, int):
            self._last_operation_id = max(self._last_operation_id, operation_id)
        if not isinstance(guild_id, int) or guild_id not in self._guild_cutoffs:
            return False
        cutoff = self._guild_cutoffs[guild_id]
        return cutoff is None or not isinstance(operation_id, int) or operation_id <= cutoff

    async def export(  # noqa: PLR0917
        self,
        guild_id: int,
        start: datetime,
        end: datetime,
        directory: Path,
        part_bytes: int,
        max_parts: int,
    ) -> list[Path]:
        begin, finish = _timestamp(start), _timestamp(end)
        if guild_id <= 0 or begin >= finish or part_bytes <= 0 or max_parts <= 0:
            message = "Invalid Discord traffic export bounds"
            raise ValueError(message)
        fence = await self._request(None)
        if fence is None:
            message = "Discord traffic export could not obtain a capture boundary"
            raise RuntimeError(message)
        return await finish_thread(
            _export_parts,
            self._path,
            guild_id,
            (begin, finish),
            directory,
            (part_bytes, max_parts),
            fence,
        )

    async def forget_guild(self, guild_id: int) -> None:
        if guild_id <= 0:
            message = "Invalid guild for Discord traffic deletion"
            raise ValueError(message)
        with self._capture_lock:
            self._guild_cutoffs[guild_id] = None
        await self._request(guild_id)

    def allow_guild(self, guild_id: int) -> None:
        """Resume capture after joining while ignoring spans from a prior membership."""
        with self._capture_lock:
            if self._guild_cutoffs.get(guild_id, 0) is None:
                # Operation IDs increase for the observer paired with this history instance
                self._guild_cutoffs[guild_id] = self._last_operation_id

    async def _request(self, guild_id: int | None) -> _Fence | None:
        if (
            self._thread is None
            or self._stop.is_set()
            or (guild_id is None and self._state != "capturing")
        ):
            message = "Discord traffic history is unavailable"
            raise RuntimeError(message)
        result: Future[_Fence | None] = Future()
        try:
            self._queue.put_nowait(_Request(guild_id, result))
        except Full as error:
            message = "Discord traffic history is busy"
            raise RuntimeError(message) from error
        return await asyncio.wait_for(asyncio.wrap_future(result), _WAIT_SECONDS)

    def _marker(
        self,
        timestamp: int,
        event: str,
        reason: str | None = None,
        gap: _Gap | None = None,
    ) -> _Row:
        return (
            timestamp,
            self._run,
            event,
            0,
            *([None] * (len(_FIELDS) - 1)),
            reason,
            *(gap or (None, None, None)),
        )

    def _record_drops(self, reason: str, gap: _Gap) -> None:
        count, start, end = gap
        with self._drop_lock:
            current = self._drops.get(reason)
            if current is None:
                self._drops[reason] = gap
            else:
                self._drops[reason] = (
                    current[0] + count,
                    min(current[1], start),
                    max(current[2], end),
                )

    def _writer(self) -> None:
        coordination = get_path_coordination(self._path)
        lock = coordination.write_lock
        try:
            while not self._stop.is_set():
                if lock.acquire(timeout=_POLL_SECONDS):
                    try:
                        self._run_writer()
                    finally:
                        lock.release()
                    return
        finally:
            self._state = "stopped"
            self._signal_ready()
            self._done.set_result(None)

    def _signal_ready(self) -> None:
        if not self._ready.done():
            self._ready.set_result(None)

    def _run_writer(self) -> None:
        last_warning = float("-inf")
        while not self._stop.is_set():
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with closing(connect(self._path, enable_wal=False, timeout=_POLL_SECONDS)) as db:
                    self._prepare(db)
                    self._state = "capturing"
                    self._signal_ready()
                    self._serve(db)
                    return
            except (OSError, sqlite3.Error):
                if time.monotonic() - last_warning >= _WARNING_SECONDS:
                    logger.warning("Discord traffic history storage is unavailable")
                    last_warning = time.monotonic()
                now = _now()
                self._record_drops("writer_failure", (0, now, now))
                self._state = "unavailable"
                self._signal_ready()
                self._stop.wait(_RETRY_SECONDS)

    def _prepare(self, db: sqlite3.Connection) -> None:
        db.execute("PRAGMA auto_vacuum = INCREMENTAL")
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA journal_size_limit = 4194304")
        db.execute("PRAGMA wal_autocheckpoint = 256")
        db.execute("PRAGMA secure_delete = ON")
        db.executescript(_SCHEMA)
        with db:
            previous = db.execute("SELECT run, recorded_at, active FROM capture WHERE id = 1")
            state = previous.fetchone()
            previous.close()
            now = _now()
            starting = state is None or state["run"] != self._run
            if starting:
                db.execute(
                    "INSERT INTO runs VALUES (?, ?, ?, ?, ?)",
                    (
                        self._run,
                        now,
                        _installed_version("Red-DiscordBot"),
                        _installed_version("discord.py"),
                        platform.python_version(),
                    ),
                )
            if state is None:
                db.execute("INSERT INTO capture VALUES (1, 0, ?, ?, 1)", (self._run, now))
            elif state["run"] != self._run:
                reason = "unclean_stop" if state["active"] else "capture_stopped"
                gap = (0, min(state["recorded_at"], now), max(state["recorded_at"], now))
                db.execute(_INSERT, self._marker(now, "capture_gap", reason, gap))
                db.execute(
                    "UPDATE capture SET run = ?, recorded_at = ?, active = 1 WHERE id = 1",
                    (self._run, now),
                )
            if starting:
                db.execute(_INSERT, self._marker(now, "capture_start"))
            if self._retry_removal is not None:
                self._forget_on_disk(db, self._retry_removal)
                db.execute("UPDATE capture SET revision = revision + 1 WHERE id = 1")
        self._retry_removal = None
        with self._drop_lock:
            if "writer_failure" in self._drops:
                count, start, end = self._drops["writer_failure"]
                self._drops["writer_failure"] = (count, start, max(end, _now()))

    def _serve(self, db: sqlite3.Connection) -> None:
        row_count = db.execute("SELECT count(*) FROM events").fetchone()[0]
        maintenance_at = time.monotonic()
        while True:
            batch, request = self._dequeue()
            stopping = self._stop.is_set() and self._queue.empty()
            maintenance = time.monotonic() >= maintenance_at
            try:
                row_count = self._persist(
                    db,
                    batch,
                    request,
                    row_count,
                    stopping=stopping,
                    maintenance=maintenance,
                )
                if request is not None:
                    self._reply(db, request)
            except sqlite3.Error:
                if batch:
                    timestamps = [row[0] for row in batch]
                    self._record_drops(
                        "writer_failure", (len(batch), min(timestamps), max(timestamps))
                    )
                if request is not None:
                    self._retry_removal = request.guild_id
                    if request.result.set_running_or_notify_cancel():
                        request.result.set_exception(
                            RuntimeError("Discord traffic history could not complete its write"),
                        )
                raise
            if request is not None and request.guild_id is not None:
                # Reclaim pages containing the former guild's data from the WAL
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            if maintenance:
                db.execute("PRAGMA wal_checkpoint(PASSIVE)")
                db.execute("PRAGMA incremental_vacuum(256)")
                maintenance_at = time.monotonic() + _MAINTENANCE_SECONDS
            if stopping:
                db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                return

    def _dequeue(self) -> tuple[list[_Row], _Request | None]:
        rows = []
        deadline = 0.0
        with suppress(Empty):
            while len(rows) < _BATCH_SIZE:
                if not rows:
                    item = self._queue.get(timeout=_POLL_SECONDS)
                    deadline = time.monotonic() + _COMMIT_DELAY_SECONDS
                elif self._stop.is_set():
                    item = self._queue.get_nowait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    item = self._queue.get(timeout=remaining)
                if isinstance(item, _Request):
                    return rows, item
                rows.append(item)
        return rows, None

    @staticmethod
    def _reply(db: sqlite3.Connection, request: _Request) -> None:
        fence = None
        if request.guild_id is None:
            row = db.execute(
                "SELECT (SELECT coalesce(max(seq), 0) FROM events), revision FROM capture",
            ).fetchone()
            fence = (row[0], row[1])
        if request.result.set_running_or_notify_cancel():
            request.result.set_result(fence)

    def _persist(
        self,
        db: sqlite3.Connection,
        batch: list[_Row],
        request: _Request | None,
        row_count: int,
        *,
        stopping: bool,
        maintenance: bool,
    ) -> int:
        with self._drop_lock:
            drops, self._drops = self._drops, {}
        if not (batch or request or drops or stopping or maintenance):
            return row_count
        try:
            with db:
                now = _now()
                db.executemany(_INSERT, batch)
                db.executemany(
                    _INSERT,
                    (
                        self._marker(now, "capture_gap", reason, gap)
                        for reason, gap in drops.items()
                    ),
                )
                row_count += len(batch) + len(drops)
                if stopping:
                    db.execute(_INSERT, self._marker(now, "capture_end"))
                    row_count += 1
                removed = self._delete_expired(db, request, maintenance)
                row_count -= removed
                if row_count > _ROW_LIMIT:
                    # Trim a chunk to amortize pruning during sustained traffic
                    headroom = max(1, min(_EVICTION_CHUNK, _ROW_LIMIT // 10))
                    remove_count = row_count - _ROW_LIMIT + headroom
                    self._evict(db, now, remove_count)
                    removed += remove_count
                    row_count -= remove_count - 1
                if removed:
                    db.execute("UPDATE capture SET revision = revision + 1 WHERE id = 1")
                    db.execute(
                        "DELETE FROM runs WHERE run_id != ? AND NOT EXISTS "
                        "(SELECT 1 FROM events WHERE events.run = runs.run_id)",
                        (self._run,),
                    )
                db.execute(
                    "UPDATE capture SET recorded_at = ?, active = ? WHERE id = 1",
                    (now, not stopping),
                )
        except sqlite3.Error:
            for reason, gap in drops.items():
                self._record_drops(reason, gap)
            raise
        return row_count

    @staticmethod
    def _delete_expired(
        db: sqlite3.Connection,
        request: _Request | None,
        maintenance: bool,
    ) -> int:
        removed = 0
        if request is not None and request.guild_id is not None:
            removed += TrafficHistory._forget_on_disk(db, request.guild_id)
        if maintenance:
            removed += db.execute(
                "DELETE FROM events WHERE timestamp < ?", (_retention_start(),)
            ).rowcount
        return removed

    @staticmethod
    def _forget_on_disk(db: sqlite3.Connection, guild_id: int) -> int:
        return db.execute("DELETE FROM events WHERE guild_id = ?", (guild_id,)).rowcount

    def _evict(self, db: sqlite3.Connection, now: int, remove_count: int) -> None:
        # Delete by capture time, preserving chronological retention through clock changes
        oldest = db.execute(
            "SELECT timestamp, seq, gap_start, gap_end FROM events ORDER BY timestamp, seq LIMIT ?",
            (remove_count,),
        ).fetchall()
        start = min(row[2] if row[2] is not None else row[0] for row in oldest)
        end = max(row[3] if row[3] is not None else row[0] for row in oldest)
        db.execute("DELETE FROM events WHERE (timestamp, seq) <= (?, ?)", tuple(oldest[-1][:2]))
        db.execute(
            _INSERT, self._marker(now, "capture_gap", "storage_limit", (remove_count, start, end))
        )


def _read_scope(
    db: sqlite3.Connection,
    guild_id: int,
    bounds: tuple[int, int],
    fence: _Fence,
    after: tuple[int, int],
) -> list[sqlite3.Row]:
    begin, end = bounds
    sequence, _ = fence
    # Read each tenant via its own index range, then merge the two bounded pages
    with closing(
        db.execute(
            f"{_EXPORT_EVENTS} WHERE guild_id = ? AND timestamp >= ? AND timestamp < ? "
            "AND seq <= ? AND (timestamp, seq) > (?, ?) ORDER BY timestamp, seq LIMIT ?",
            (guild_id, max(begin, after[0]), end, sequence, *after, _BATCH_SIZE),
        )
    ) as cursor:
        return cursor.fetchall()


def _read_page(
    db: sqlite3.Connection,
    guild_id: int,
    bounds: tuple[int, int],
    fence: _Fence,
    after: tuple[int, int],
) -> list[sqlite3.Row]:
    with db:
        db.execute("BEGIN")
        revision = db.execute("SELECT revision FROM capture WHERE id = 1").fetchone()[0]
        if revision != fence[1]:
            message = "Discord traffic history changed during export"
            raise RuntimeError(message)
        rows = _read_scope(db, guild_id, bounds, fence, after)
        rows.extend(_read_scope(db, 0, bounds, fence, after))
        # A marker logged after the requested interval can still describe a gap in it
        with closing(
            db.execute(
                f"{_EXPORT_EVENTS} WHERE guild_id = 0 AND gap_end >= ? AND gap_start < ? "
                "AND seq <= ? AND (timestamp, seq) > (?, ?) "
                "AND timestamp >= ? ORDER BY timestamp, seq LIMIT ?",
                (bounds[0], bounds[1], fence[0], *after, max(bounds[1], after[0]), _BATCH_SIZE),
            )
        ) as cursor:
            rows.extend(cursor.fetchall())
    return sorted(rows, key=lambda row: (row["timestamp"], row["seq"]))[:_BATCH_SIZE]


def _safe_cell(value: object) -> object:
    if isinstance(value, str) and (
        value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n"))
    ):
        return "'" + value
    return value


def _csv_value(row: sqlite3.Row, name: str) -> object:
    value = row[name]
    if name == "guild_id" and value == 0:
        return None
    if name in {"timestamp", "gap_start", "gap_end", "capture_started_at"} and value is not None:
        return _format_timestamp(value)
    return _safe_cell(value)


def _export_parts(  # noqa: PLR0917
    path: Path,
    guild_id: int,
    bounds: tuple[int, int],
    directory: Path,
    limits: tuple[int, int],
    fence: _Fence,
) -> list[Path]:
    parts: list[Path] = []
    begin, end = bounds
    begin = max(begin, _retention_start())
    if begin >= end:
        return parts
    try:
        with closing(connect(path, enable_wal=False, timeout=_POLL_SECONDS)) as db:
            db.execute("PRAGMA query_only = ON")
            _write_parts(_events(db, guild_id, (begin, end), fence), directory, limits, parts)
    except BaseException:
        for part in parts:
            part.unlink(missing_ok=True)
        raise
    return parts


def _events(
    db: sqlite3.Connection,
    guild_id: int,
    bounds: tuple[int, int],
    fence: _Fence,
) -> Iterator[sqlite3.Row]:
    after = (bounds[0], 0)
    while rows := _read_page(db, guild_id, bounds, fence, after):
        yield from rows
        after = (rows[-1]["timestamp"], rows[-1]["seq"])


def _write_parts(
    events: Iterator[sqlite3.Row],
    directory: Path,
    limits: tuple[int, int],
    parts: list[Path],
) -> None:
    columns = ("timestamp", "seq", *_COLUMNS[1:], *_RUN_COLUMNS, "coverage_scope")
    part_bytes, max_parts = limits
    with StringIO(newline="") as buffer, ExitStack() as files:
        writer = csv.writer(buffer)
        writer.writerow(columns)
        header = buffer.getvalue().encode()
        stream = None
        size = 0
        for row in events:
            buffer.seek(0)
            buffer.truncate()
            writer.writerow([*(_csv_value(row, name) for name in columns[:-1]), _CSV_SCOPE])
            data = buffer.getvalue().encode()
            if stream is None or size + len(data) > part_bytes:
                if len(header) + len(data) > part_bytes or len(parts) == max_parts:
                    message = "Discord traffic export is too large for this window"
                    raise ValueError(message)
                files.close()
                part = directory / f"discord-traffic-{len(parts) + 1}.csv"
                stream = files.enter_context(part.open("xb"))
                parts.append(part)
                stream.write(header)
                size = len(header)
            stream.write(data)
            size += len(data)
