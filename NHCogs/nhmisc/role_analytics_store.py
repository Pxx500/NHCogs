from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from functools import partial
from pathlib import Path

from NHCogs.messages import message as discord_text
from NHCogs.storage import BufferedSQLiteStore, SQLiteConnectionManager, apply_migrations


def _create_role_analytics_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS role_analytics_state (
            guild_id INTEGER PRIMARY KEY,
            enabled INTEGER NOT NULL,
            status TEXT NOT NULL,
            active_generation INTEGER,
            last_completed_at TEXT,
            source_member_count INTEGER,
            last_error_code TEXT
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS role_analytics_members (
            guild_id INTEGER NOT NULL,
            generation INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            is_bot INTEGER NOT NULL,
            PRIMARY KEY (guild_id, generation, user_id)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS role_analytics_memberships (
            guild_id INTEGER NOT NULL,
            generation INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            role_id INTEGER NOT NULL,
            PRIMARY KEY (guild_id, generation, user_id, role_id),
            FOREIGN KEY (guild_id, generation, user_id)
                REFERENCES role_analytics_members
                    (guild_id, generation, user_id)
                ON DELETE CASCADE
        )
        """
    )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_role_analytics_memberships_role
            ON role_analytics_memberships
                (guild_id, generation, role_id, user_id)
        """
    )


_ROLE_ANALYTICS_MIGRATIONS = (_create_role_analytics_schema,)


class SyncStatus(str, Enum):
    DISABLED = "DISABLED"
    NEEDS_RECONCILIATION = "NEEDS_RECONCILIATION"
    SYNCING = "SYNCING"
    READY = "READY"
    RETRYING = "RETRYING"
    FAILED = "FAILED"


class AnalyticsUnavailableError(RuntimeError):
    """Raised when a guild has no analytics generation suitable for the operation."""


@dataclass(frozen=True, slots=True)
class RoleAnalyticsState:
    guild_id: int
    enabled: bool
    status: SyncStatus
    active_generation: int | None
    last_completed_at: str | None
    source_member_count: int | None
    last_error_code: str | None


@dataclass(frozen=True, slots=True)
class MemberSnapshot:
    user_id: int
    is_bot: bool
    role_ids: tuple[int, ...]


RoleChange = Callable[[sqlite3.Connection], None]


class RoleAnalyticsStore(BufferedSQLiteStore[list[RoleChange]]):
    def __init__(self, path: Path) -> None:
        self._path = path
        super().__init__(SQLiteConnectionManager(path, timeout=30), list, 256, logging.getLogger("red.NHMisc"))
        self._state_cache: dict[int, RoleAnalyticsState] = {}

    async def _write_change(self, change: RoleChange, *, buffered: bool) -> None:
        if not buffered:
            # Resolve the current generation in the caller's transaction. An unavailable
            # guild must never put a permanent failure into the shared retry queue.
            await self._run_sync(self._apply_batch_sync, [change])
            return
        async with self._buffer_write() as batch:
            batch.append(change)

    def _restore_batch(self, batch: list[RoleChange]) -> None:
        self._pending[:0] = batch

    def _apply_batch_sync(self, batch: list[RoleChange]) -> None:
        with self._db.transaction() as connection:
            for change in batch:
                change(connection)

    async def initialize(self) -> None:
        async with self._lock:
            await self._flush_locked()
            self._state_cache.clear()
            await asyncio.to_thread(self._initialize_sync)

    async def get_state(self, guild_id: int) -> RoleAnalyticsState:
        guild_id = int(guild_id)
        async with self._lock:
            cached = self._state_cache.get(guild_id)
            if cached is not None:
                return cached
            state = await asyncio.to_thread(self._get_state_sync, guild_id)
            self._state_cache[guild_id] = state
            return state

    async def set_status(
        self,
        guild_id: int,
        status: SyncStatus,
        error_code: str | None = None,
    ) -> None:
        async with self._lock:
            await self._flush_locked()
            self._state_cache.pop(int(guild_id), None)
            await asyncio.to_thread(
                self._set_status_sync,
                guild_id,
                status,
                error_code,
            )

    async def mark_needs_reconciliation_if_enabled(self, guild_id: int) -> bool:
        async with self._lock:
            await self._flush_locked()
            self._state_cache.pop(int(guild_id), None)
            return await asyncio.to_thread(
                self._mark_needs_reconciliation_if_enabled_sync,
                guild_id,
            )

    async def next_generation(self, guild_id: int) -> int:
        async with self._lock:
            await self._flush_locked()
            self._state_cache.pop(int(guild_id), None)
            return await asyncio.to_thread(self._next_generation_sync, guild_id)

    async def write_generation(
        self,
        guild_id: int,
        generation: int,
        members: Sequence[MemberSnapshot],
    ) -> None:
        await self._run_sync(
            self._write_generation_sync,
            guild_id,
            generation,
            tuple(members),
        )

    async def activate_generation(
        self,
        guild_id: int,
        generation: int,
        source_member_count: int,
    ) -> None:
        async with self._lock:
            await self._flush_locked()
            self._state_cache.pop(int(guild_id), None)
            await asyncio.to_thread(
                self._activate_generation_sync,
                guild_id,
                generation,
                source_member_count,
            )

    async def count_matching(
        self,
        guild_id: int,
        predicate_sql: str,
        parameters: Sequence[int],
    ) -> int:
        return await self._run_sync(
            self._count_matching_sync,
            guild_id,
            predicate_sql,
            tuple(parameters),
        )

    async def matching_user_ids(
        self,
        guild_id: int,
        predicate_sql: str,
        parameters: Sequence[int],
    ) -> tuple[int, ...]:
        return await self._run_sync(
            self._matching_user_ids_sync,
            guild_id,
            predicate_sql,
            tuple(parameters),
        )

    async def ready_role_roster(
        self, guild_id: int, role_ids: Sequence[int]
    ) -> tuple[set[int], dict[int, set[int]]]:
        """Return the active non-bot roster and requested role holders from one READY snapshot."""
        return await self._run_sync(self._ready_role_roster_sync, guild_id, tuple(role_ids))

    async def replace_member(
        self,
        guild_id: int,
        member: MemberSnapshot,
        generation: int | None = None,
    ) -> None:
        await self._write_change(
            partial(self._replace_member_sync, guild_id, member, generation), buffered=generation is not None,
        )

    async def remove_member(
        self,
        guild_id: int,
        user_id: int,
        generation: int | None = None,
    ) -> None:
        await self._write_change(
            partial(self._remove_member_sync, guild_id, user_id, generation), buffered=generation is not None,
        )

    async def remove_role(
        self,
        guild_id: int,
        role_id: int,
        generation: int | None = None,
    ) -> None:
        await self._write_change(
            partial(self._remove_role_sync, guild_id, role_id, generation), buffered=generation is not None,
        )

    async def clear_guild(self, guild_id: int) -> None:
        async with self._lock:
            await self._flush_locked()
            self._state_cache.pop(int(guild_id), None)
            await asyncio.to_thread(self._clear_guild_sync, guild_id)

    async def discard_generation(self, guild_id: int, generation: int) -> None:
        await self._run_sync(
            self._discard_generation_sync,
            guild_id,
            generation,
        )

    async def delete_inactive_generations(self, guild_id: int) -> None:
        await self._run_sync(
            self._delete_inactive_generations_sync,
            guild_id,
        )

    async def delete_user_everywhere(self, user_id: int) -> None:
        await self._run_sync(self._delete_user_everywhere_sync, user_id)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with self._db.transaction() as connection:
            yield connection

    def _initialize_sync(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._db.connection() as connection:
            apply_migrations(
                connection,
                _ROLE_ANALYTICS_MIGRATIONS,
                label="NHMisc role analytics",
            )

    def _get_state_sync(self, guild_id: int) -> RoleAnalyticsState:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT guild_id, enabled, status, active_generation,
                       last_completed_at, source_member_count, last_error_code
                FROM role_analytics_state
                WHERE guild_id = ?
                """,
                (guild_id,),
            ).fetchone()
        if row is None:
            return RoleAnalyticsState(
                guild_id=guild_id,
                enabled=False,
                status=SyncStatus.DISABLED,
                active_generation=None,
                last_completed_at=None,
                source_member_count=None,
                last_error_code=None,
            )
        return RoleAnalyticsState(
            guild_id=int(row["guild_id"]),
            enabled=bool(row["enabled"]),
            status=SyncStatus(row["status"]),
            active_generation=row["active_generation"],
            last_completed_at=row["last_completed_at"],
            source_member_count=row["source_member_count"],
            last_error_code=row["last_error_code"],
        )

    def _set_status_sync(
        self,
        guild_id: int,
        status: SyncStatus,
        error_code: str | None,
    ) -> None:
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO role_analytics_state (
                    guild_id, enabled, status, last_error_code
                ) VALUES (?, 0, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    status = excluded.status,
                    last_error_code = excluded.last_error_code
                """,
                (guild_id, status.value, error_code),
            )

    def _next_generation_sync(self, guild_id: int) -> int:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT MAX(generation) AS maximum_generation
                FROM role_analytics_members
                WHERE guild_id = ?
                """,
                (guild_id,),
            ).fetchone()
            state = connection.execute(
                """
                SELECT active_generation
                FROM role_analytics_state
                WHERE guild_id = ?
                """,
                (guild_id,),
            ).fetchone()
            candidates = [0]
            if row is not None and row["maximum_generation"] is not None:
                candidates.append(int(row["maximum_generation"]))
            if state is not None and state["active_generation"] is not None:
                candidates.append(int(state["active_generation"]))
            generation = max(candidates) + 1
            connection.execute(
                """
                INSERT INTO role_analytics_state (guild_id, enabled, status)
                VALUES (?, 0, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    status = excluded.status,
                    last_error_code = NULL
                """,
                (guild_id, SyncStatus.SYNCING.value),
            )
            return generation

    def _mark_needs_reconciliation_if_enabled_sync(self, guild_id: int) -> bool:
        with self._connection() as connection:
            cursor = connection.execute(
                """
                UPDATE role_analytics_state
                SET status = ?, last_error_code = NULL
                WHERE guild_id = ? AND enabled = 1
                """,
                (SyncStatus.NEEDS_RECONCILIATION.value, guild_id),
            )
            return cursor.rowcount > 0

    def _write_generation_sync(
        self,
        guild_id: int,
        generation: int,
        members: tuple[MemberSnapshot, ...],
    ) -> None:
        member_rows = [
            (guild_id, generation, member.user_id, int(member.is_bot))
            for member in members
        ]
        membership_rows = [
            (guild_id, generation, member.user_id, role_id)
            for member in members
            for role_id in sorted(set(member.role_ids))
        ]
        with self._connection() as connection:
            connection.execute(
                """
                DELETE FROM role_analytics_members
                WHERE guild_id = ? AND generation = ?
                """,
                (guild_id, generation),
            )
            for start in range(0, len(member_rows), 5_000):
                connection.executemany(
                    """
                    INSERT INTO role_analytics_members
                        (guild_id, generation, user_id, is_bot)
                    VALUES (?, ?, ?, ?)
                    """,
                    member_rows[start : start + 5_000],
                )
            for start in range(0, len(membership_rows), 20_000):
                connection.executemany(
                    """
                    INSERT INTO role_analytics_memberships
                        (guild_id, generation, user_id, role_id)
                    VALUES (?, ?, ?, ?)
                    """,
                    membership_rows[start : start + 20_000],
                )

    def _activate_generation_sync(
        self,
        guild_id: int,
        generation: int,
        source_member_count: int,
    ) -> None:
        completed_at = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            exists = connection.execute(
                """
                SELECT 1
                FROM role_analytics_members
                WHERE guild_id = ? AND generation = ?
                LIMIT 1
                """,
                (guild_id, generation),
            ).fetchone()
            if exists is None and source_member_count:
                raise ValueError("Cannot activate a missing generation")
            connection.execute(
                """
                INSERT INTO role_analytics_state (
                    guild_id, enabled, status, active_generation,
                    last_completed_at, source_member_count, last_error_code
                ) VALUES (?, 1, ?, ?, ?, ?, NULL)
                ON CONFLICT(guild_id) DO UPDATE SET
                    enabled = 1,
                    status = excluded.status,
                    active_generation = excluded.active_generation,
                    last_completed_at = excluded.last_completed_at,
                    source_member_count = excluded.source_member_count,
                    last_error_code = NULL
                """,
                (
                    guild_id,
                    SyncStatus.READY.value,
                    generation,
                    completed_at,
                    source_member_count,
                ),
            )

    @staticmethod
    def _active_generation(
        connection: sqlite3.Connection,
        guild_id: int,
        *,
        require_ready: bool = False,
    ) -> int:
        """Ordinary analytics queries can keep serving a previously active generation."""
        row = connection.execute(
            """
            SELECT enabled, active_generation, status
            FROM role_analytics_state
            WHERE guild_id = ?
            """,
            (guild_id,),
        ).fetchone()
        if (
            row is None
            or not row["enabled"]
            or row["active_generation"] is None
            or (require_ready and row["status"] != SyncStatus.READY.value)
        ):
            raise AnalyticsUnavailableError(discord_text('nhmisc_role_analytics.role_analytics_store.role_analytics_are_not_ready'))
        return int(row["active_generation"])

    def _count_matching_sync(
        self,
        guild_id: int,
        predicate_sql: str,
        parameters: tuple[int, ...],
    ) -> int:
        with self._connection() as connection:
            generation = self._active_generation(connection, guild_id)
            row = connection.execute(
                f"""
                SELECT COUNT(*) AS matching_count
                FROM role_analytics_members AS member
                WHERE member.guild_id = ?
                  AND member.generation = ?
                  AND member.is_bot = 0
                  AND ({predicate_sql})
                """,
                (guild_id, generation, *parameters),
            ).fetchone()
            return int(row["matching_count"])

    def _matching_user_ids_sync(
        self,
        guild_id: int,
        predicate_sql: str,
        parameters: tuple[int, ...],
    ) -> tuple[int, ...]:
        with self._connection() as connection:
            generation = self._active_generation(connection, guild_id)
            rows = connection.execute(
                f"""
                SELECT member.user_id
                FROM role_analytics_members AS member
                WHERE member.guild_id = ?
                  AND member.generation = ?
                  AND member.is_bot = 0
                  AND ({predicate_sql})
                ORDER BY member.user_id
                """,
                (guild_id, generation, *parameters),
            ).fetchall()
            return tuple(int(row["user_id"]) for row in rows)

    def _ready_role_roster_sync(
        self, guild_id: int, role_ids: tuple[int, ...]
    ) -> tuple[set[int], dict[int, set[int]]]:
        users_by_role: dict[int, set[int]] = {role_id: set() for role_id in role_ids}
        placeholders = ", ".join("?" for _ in users_by_role)
        with self._connection() as connection:
            connection.execute("BEGIN")
            generation = self._active_generation(connection, guild_id, require_ready=True)
            member_ids = {
                row["user_id"]
                for row in connection.execute(
                    """
                    SELECT user_id
                    FROM role_analytics_members
                    WHERE guild_id = ? AND generation = ? AND is_bot = 0
                    """,
                    (guild_id, generation),
                )
            }
            for row in connection.execute(
                f"""
                SELECT user_id, role_id
                FROM role_analytics_memberships
                WHERE guild_id = ? AND generation = ? AND role_id IN ({placeholders})
                """,
                (guild_id, generation, *users_by_role),
            ):
                if row["user_id"] in member_ids:
                    users_by_role[row["role_id"]].add(row["user_id"])
        return member_ids, users_by_role

    def _replace_member_sync(
        self,
        guild_id: int,
        member: MemberSnapshot,
        generation: int | None,
        connection: sqlite3.Connection,
    ) -> None:
        target_generation = (
            self._active_generation(connection, guild_id)
            if generation is None
            else generation
        )
        connection.execute(
            """
            INSERT INTO role_analytics_members
                (guild_id, generation, user_id, is_bot)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(guild_id, generation, user_id) DO UPDATE SET
                is_bot = excluded.is_bot
            """,
            (
                guild_id,
                target_generation,
                member.user_id,
                int(member.is_bot),
            ),
        )
        connection.execute(
            """
            DELETE FROM role_analytics_memberships
            WHERE guild_id = ? AND generation = ? AND user_id = ?
            """,
            (guild_id, target_generation, member.user_id),
        )
        connection.executemany(
            """
            INSERT INTO role_analytics_memberships
                (guild_id, generation, user_id, role_id)
            VALUES (?, ?, ?, ?)
            """,
            (
                (guild_id, target_generation, member.user_id, role_id)
                for role_id in sorted(set(member.role_ids))
            ),
        )

    def _remove_member_sync(
        self,
        guild_id: int,
        user_id: int,
        generation: int | None,
        connection: sqlite3.Connection,
    ) -> None:
        target_generation = (
            self._active_generation(connection, guild_id)
            if generation is None
            else generation
        )
        connection.execute(
            """
            DELETE FROM role_analytics_members
            WHERE guild_id = ? AND generation = ? AND user_id = ?
            """,
            (guild_id, target_generation, user_id),
        )

    def _remove_role_sync(
        self,
        guild_id: int,
        role_id: int,
        generation: int | None,
        connection: sqlite3.Connection,
    ) -> None:
        target_generation = (
            self._active_generation(connection, guild_id)
            if generation is None
            else generation
        )
        connection.execute(
            """
            DELETE FROM role_analytics_memberships
            WHERE guild_id = ? AND generation = ? AND role_id = ?
            """,
            (guild_id, target_generation, role_id),
        )

    def _clear_guild_sync(self, guild_id: int) -> None:
        with self._connection() as connection:
            connection.execute(
                "DELETE FROM role_analytics_members WHERE guild_id = ?",
                (guild_id,),
            )
            connection.execute(
                "DELETE FROM role_analytics_state WHERE guild_id = ?",
                (guild_id,),
            )

    def _discard_generation_sync(self, guild_id: int, generation: int) -> None:
        with self._connection() as connection:
            connection.execute(
                """
                DELETE FROM role_analytics_members
                WHERE guild_id = ? AND generation = ?
                  AND NOT EXISTS (
                      SELECT 1 FROM role_analytics_state
                      WHERE guild_id = ? AND active_generation = ?
                  )
                """,
                (guild_id, generation, guild_id, generation),
            )

    def _delete_inactive_generations_sync(self, guild_id: int) -> None:
        with self._connection() as connection:
            state = connection.execute(
                """
                SELECT active_generation
                FROM role_analytics_state
                WHERE guild_id = ?
                """,
                (guild_id,),
            ).fetchone()
            if state is None or state["active_generation"] is None:
                return
            connection.execute(
                """
                DELETE FROM role_analytics_members
                WHERE guild_id = ? AND generation <> ?
                """,
                (guild_id, int(state["active_generation"])),
            )

    def _delete_user_everywhere_sync(self, user_id: int) -> None:
        with self._connection() as connection:
            connection.execute(
                "DELETE FROM role_analytics_members WHERE user_id = ?",
                (user_id,),
            )
