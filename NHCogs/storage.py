"""Shared SQLite connections, transactions and buffered writes for NHCogs stores."""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import sys
import threading
import types
import weakref
from collections.abc import AsyncIterator, Callable, Iterator, Sequence, Sized
from concurrent.futures import Executor
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Generic, TypeAlias, TypeVar

ConnectionFactory: TypeAlias = Callable[..., sqlite3.Connection]
Migration: TypeAlias = Callable[[sqlite3.Connection], None]
Migrations: TypeAlias = Sequence[Migration]
_T = TypeVar("_T")
_Batch = TypeVar("_Batch", bound=Sized)
_COORDINATION_MODULE = "_nhcogs_storage_coordination"
CLOSE_FLUSH_RETRY_DELAYS: tuple[float, ...] = (0.05, 0.1, 0.2, 0.4)


def is_transient_sqlite_lock(error: BaseException) -> bool:
    if not isinstance(error, sqlite3.OperationalError):
        return False
    message = str(error).lower()
    return "locked" in message or "busy" in message


async def wait_uninterruptible(delay: float) -> asyncio.CancelledError | None:
    """Wait ``delay`` seconds using a plain Future so task cancellation cannot abort cleanup."""
    loop = asyncio.get_running_loop()
    sleep_future: asyncio.Future[None] = loop.create_future()

    def _wake() -> None:
        if not sleep_future.done():
            sleep_future.set_result(None)

    handle = loop.call_later(delay, _wake)
    cancellation: asyncio.CancelledError | None = None
    try:
        while not sleep_future.done():
            try:
                await asyncio.shield(sleep_future)
            except asyncio.CancelledError as error:
                cancellation = error
    finally:
        handle.cancel()
    return cancellation


def get_path_coordination(path: str | Path) -> types.SimpleNamespace:
    """Return process-wide coordination state for a SQLite path across module reloads.

    Uses only stdlib objects stored outside the ``NHCogs.*`` module namespace so
    extension reloads that purge ``NHCogs.*`` from ``sys.modules`` still share
    write serialization and change generations for the same database file.
    """
    state = sys.modules.get(_COORDINATION_MODULE)
    if state is None:
        state = types.ModuleType(_COORDINATION_MODULE)
        state.lock = threading.Lock()  # type: ignore[attr-defined]
        state.entries = weakref.WeakValueDictionary()  # type: ignore[attr-defined]
        state.entry_cls = type(  # type: ignore[attr-defined]
            "PathCoordination",
            (types.SimpleNamespace,),
            {"__module__": _COORDINATION_MODULE},
        )
        sys.modules[_COORDINATION_MODULE] = state
    key = os.path.normcase(os.path.realpath(str(path)))
    with state.lock:
        entry = state.entries.get(key)
        if entry is None:
            entry = state.entry_cls(
                write_lock=threading.RLock(),
                state_lock=threading.Lock(),
                generation=0,
                in_flight=0,
                wave_generations={},
                wave_in_flight={},
                snapshot={},
            )
            state.entries[key] = entry
        else:
            for attr, default_factory in (
                ("wave_generations", dict),
                ("wave_in_flight", dict),
                ("snapshot", dict),
            ):
                if not hasattr(entry, attr):
                    setattr(entry, attr, default_factory())
        return entry


async def finish_thread(callback: Callable[..., _T], *args: object, executor: Executor | None = None) -> _T:
    """Keep the caller's locks until a worker thread finishes, even after cancellation."""
    worker = asyncio.get_running_loop().run_in_executor(executor, callback, *args)
    return await finish_worker(worker)


async def finish_worker(worker: asyncio.Future[_T]) -> _T:
    """Let submitted work settle before propagating caller cancellation."""
    cancellation: asyncio.CancelledError | None = None
    while True:
        try:
            result = await asyncio.shield(worker)
            break
        except asyncio.CancelledError as error:
            if worker.cancelled():
                raise
            cancellation = error
        except Exception:
            if cancellation is not None:
                raise cancellation from None
            raise
    if cancellation is not None:
        raise cancellation
    return result


async def close_sqlite_async(closer: Callable[[], None]) -> None:
    """Close a SQLite handle off the event loop when the executor is still active."""
    loop = asyncio.get_running_loop()
    try:
        worker = loop.run_in_executor(None, closer)
    except RuntimeError:
        closer()
        return
    cancellation: asyncio.CancelledError | None = None
    while True:
        try:
            await asyncio.shield(worker)
            break
        except asyncio.CancelledError as error:
            if worker.cancelled():
                raise
            cancellation = error
    if cancellation is not None:
        raise cancellation


def connect(
    path: str | Path,
    *,
    connection_factory: ConnectionFactory = sqlite3.connect,
    enable_wal: bool = True,
    configure: Callable[[sqlite3.Connection], None] | None = None,
    check_same_thread: bool = True,
    timeout: float = 5,
) -> sqlite3.Connection:
    if connection_factory is sqlite3.connect:
        connection = connection_factory(
            str(path),
            timeout=timeout,
            check_same_thread=check_same_thread,
        )
    else:
        connection = connection_factory(str(path), timeout=timeout)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
        if enable_wal:
            connection.execute("PRAGMA journal_mode = WAL")
        if configure is not None:
            configure(connection)
    except BaseException:
        connection.close()
        raise
    return connection


def apply_migrations(
    connection: sqlite3.Connection,
    migrations: Migrations,
    *,
    label: str,
) -> None:
    current_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    supported_version = len(migrations)
    if current_version < 0:
        raise ValueError(f"{label} schema version {current_version} is invalid")
    if current_version > supported_version:
        raise ValueError(
            f"{label} schema version {current_version} is newer than supported "
            f"version {supported_version}"
        )

    for index in range(current_version, supported_version):
        try:
            connection.execute("BEGIN")
            migrations[index](connection)
            connection.execute(f"PRAGMA user_version = {index + 1}")
            connection.commit()
        except Exception as error:
            connection.rollback()
            raise RuntimeError(f"{label} migration {index} failed") from error


class SQLiteConnectionManager:
    """Serialized SQLite access with optional persistent connection reuse.

    Call ``open()`` during cog load to reuse a single WAL connection across
    worker threads without repeating ``connect()`` and PRAGMA setup on hot
    paths, and call ``close()`` during cog unload to release file handles.
    When ``open()`` has not been called, connections are closed at context exit
    while still skipping redundant ``PRAGMA journal_mode = WAL`` writes after
    initial setup.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        connection_factory: ConnectionFactory = sqlite3.connect,
        persistent: bool = False,
        timeout: float = 5,
        enable_wal: bool = True,
        configure: Callable[[sqlite3.Connection], None] | None = None,
    ) -> None:
        self.path = Path(path)
        self._connection_factory = connection_factory
        self._timeout = timeout
        self._configure = configure
        self._enable_wal = enable_wal
        self._lock = threading.RLock()
        self._persistent = persistent and connection_factory is sqlite3.connect
        self._connection: sqlite3.Connection | None = None
        self._wal_configured = False
        self._depth = 0
        self._transaction_depth = 0

    @property
    def connection_factory(self) -> ConnectionFactory:
        return self._connection_factory

    @connection_factory.setter
    def connection_factory(self, factory: ConnectionFactory) -> None:
        with self._lock:
            self._connection_factory = factory
            if factory is not sqlite3.connect:
                self._close_persistent_locked()
                self._persistent = False

    @property
    def is_persistent(self) -> bool:
        return self._persistent

    def open(self) -> None:
        with self._lock:
            self._persistent = self._connection_factory is sqlite3.connect

    def close(self) -> None:
        with self._lock:
            self._persistent = False
            self._close_persistent_locked()

    def _close_persistent_locked(self) -> None:
        connection = self._connection
        self._connection = None
        if connection is None:
            return
        try:
            if connection.in_transaction:
                connection.rollback()
        except sqlite3.Error:
            pass
        try:
            connection.close()
        except sqlite3.Error:
            pass

    def _ensure_persistent_locked(self) -> sqlite3.Connection:
        if self._connection is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._connection = connect(
                self.path,
                connection_factory=self._connection_factory,
                enable_wal=self._enable_wal,
                configure=self._configure,
                check_same_thread=False,
                timeout=self._timeout,
            )
            self._wal_configured = True
        return self._connection

    def _open_ephemeral_locked(self) -> sqlite3.Connection:
        need_wal = (
            self._connection_factory is not sqlite3.connect
            or not self._wal_configured
            or not self.path.exists()
        )
        connection = connect(
            self.path,
            connection_factory=self._connection_factory,
            enable_wal=self._enable_wal and need_wal,
            configure=self._configure,
            timeout=self._timeout,
        )
        if need_wal and self._connection_factory is sqlite3.connect:
            self._wal_configured = True
        return connection

    def _rollback_quietly_locked(self, connection: sqlite3.Connection) -> None:
        try:
            if connection.in_transaction:
                connection.rollback()
        except sqlite3.Error:
            self._close_persistent_locked()

    @contextmanager
    def connection(self) -> Iterator[sqlite3.Connection]:
        ephemeral: sqlite3.Connection | None = None
        with self._lock:
            if self._persistent and self._connection_factory is sqlite3.connect:
                conn = self._ensure_persistent_locked()
                self._depth += 1
                try:
                    yield conn
                except BaseException:
                    if self._depth == 1 and self._connection is conn:
                        self._rollback_quietly_locked(conn)
                    raise
                finally:
                    self._depth -= 1
                    if (
                        self._depth == 0
                        and self._connection is conn
                        and conn.in_transaction
                    ):
                        self._rollback_quietly_locked(conn)
                return
            ephemeral = self._open_ephemeral_locked()
        try:
            yield ephemeral
        finally:
            ephemeral.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self.connection() as conn:
            if self._depth == 0:
                with conn:
                    yield conn
                return
            self._transaction_depth += 1
            try:
                if self._transaction_depth == 1:
                    with conn:
                        yield conn
                elif conn.in_transaction:
                    savepoint = f"nhcogs_sp_{self._transaction_depth}"
                    conn.execute(f"SAVEPOINT {savepoint}")
                    try:
                        yield conn
                    except BaseException:
                        conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                        conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                        raise
                    else:
                        conn.execute(f"RELEASE SAVEPOINT {savepoint}")
                else:
                    try:
                        yield conn
                    except BaseException:
                        self._rollback_quietly_locked(conn)
                        raise
            finally:
                self._transaction_depth -= 1


class SQLiteStore:
    """Runtime stores opt into reuse for the lifetime of their owning cog."""

    _db: SQLiteConnectionManager

    def open(self) -> None:
        self._db.open()

    def close(self) -> None:
        self._db.close()


@dataclass
class _InflightFlush(Generic[_Batch]):
    batch: _Batch
    started: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    succeeded: bool = False
    error: BaseException | None = None
    future: asyncio.Future[None] | None = None


class BufferedSQLiteStore(Generic[_Batch]):
    """Serialize buffered writes, dependent reads and shutdown for one store."""

    CLOSE_FLUSH_RETRY_DELAYS = CLOSE_FLUSH_RETRY_DELAYS

    def __init__(
        self,
        database: SQLiteConnectionManager,
        new_batch: Callable[[], _Batch],
        batch_limit: int,
        logger: logging.Logger,
    ) -> None:
        self._db = database
        self._new_batch = new_batch
        self._batch_limit = batch_limit
        self._logger = logger
        self._lock = asyncio.Lock()
        self._pending = new_batch()
        self._flush_interval: float | None = None
        self._flush_handle: asyncio.TimerHandle | None = None
        self._flush_task: asyncio.Task[None] | None = None
        self._inflight_flush: _InflightFlush[_Batch] | None = None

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
            self._logger.exception("Failed to flush %s", type(self).__name__)
            if self._pending or self._inflight_flush is not None:
                self._arm_flush_timer()

    def _restore_batch(self, batch: _Batch) -> None:
        """Merge a failed batch ahead of newer records while holding the lock."""
        raise NotImplementedError

    def _apply_batch_sync(self, batch: _Batch) -> None:
        """Write one complete batch in a worker thread."""
        raise NotImplementedError

    @asynccontextmanager
    async def _buffer_write(self) -> AsyncIterator[_Batch]:
        async with self._lock:
            # Retry a full failed batch before accepting another event
            if len(self._pending) >= self._batch_limit:
                await self._flush_locked()
            yield self._pending
            if self._flush_interval is None or len(self._pending) >= self._batch_limit:
                await self._flush_locked()
            else:
                self._arm_flush_timer()

    def _run_inflight_batch(self, inflight: _InflightFlush[_Batch]) -> None:
        inflight.started.set()
        try:
            self._apply_batch_sync(inflight.batch)
            inflight.succeeded = True
        except BaseException as error:
            inflight.error = error
            raise
        finally:
            inflight.done.set()

    def _on_inflight_done(self, inflight: _InflightFlush[_Batch]) -> None:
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
        inflight = _InflightFlush(batch=batch)
        try:
            future = asyncio.get_running_loop().run_in_executor(
                None, self._run_inflight_batch, inflight
            )
        except BaseException:
            self._arm_flush_timer()
            raise
        self._pending = self._new_batch()
        inflight.future = future
        self._inflight_flush = inflight

        def _done(_fut: asyncio.Future[None], item: _InflightFlush[_Batch] = inflight) -> None:
            self._on_inflight_done(item)

        future.add_done_callback(_done)
        await self._settle_inflight_locked()

    async def _run_sync(self, func: Callable[..., _T], *args: object) -> _T:
        async with self._lock:
            await self._flush_locked()
            return await finish_thread(func, *args)
