"""Shared synchronous SQLite plumbing for NHCogs stores."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import threading
import types
import weakref
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Executor
from contextlib import contextmanager
from pathlib import Path
from typing import TypeAlias, TypeVar

ConnectionFactory: TypeAlias = Callable[..., sqlite3.Connection]
Migration: TypeAlias = Callable[[sqlite3.Connection], None]
Migrations: TypeAlias = Sequence[Migration]
_T = TypeVar("_T")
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
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
    if enable_wal:
        connection.execute("PRAGMA journal_mode = WAL")
    if configure is not None:
        try:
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
