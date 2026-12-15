from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from ..storage import SQLiteConnectionManager, apply_migrations
from .case_ledger import (
    migrate_actions,
    migrate_event_posts,
    migrate_group_cases,
    migrate_recovery,
    migrate_transparency_posts,
    queue_revision,
)
from .models import (
    MigrationRun,
    StoredObservation,
    SynchronizationState,
)
from .profile_store import profile_settings_migration
from .projection import PROJECTION_VERSION, project_actions
from .report_store import migrate_reports

if TYPE_CHECKING:
    from .case_import import RedSnapshot


MIGRATION_STEP_COLUMNS = {
    "red_modlog": "red_modlog_complete",
    "audit_ban": "audit_ban_complete",
    "audit_unban": "audit_unban_complete",
    "ban_snapshot": "ban_snapshot_complete",
}


def _timestamp(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat() if value is not None else None


def _datetime(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


def _required_datetime(value: str | None, label: str) -> datetime:
    parsed = _datetime(value)
    if parsed is None:
        raise RuntimeError(f"{label} timestamp is missing")
    return parsed


def _migration_1(connection: sqlite3.Connection) -> None:
    schema = """
        CREATE TABLE moderation_observations (
            observation_id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            source_kind TEXT NOT NULL,
            source_key TEXT,
            action_hint TEXT NOT NULL,
            target_user_id INTEGER,
            executor_user_id INTEGER,
            credited_moderator_hint INTEGER,
            attribution_hint TEXT,
            occurred_at TEXT,
            observed_at TEXT NOT NULL,
            reason TEXT,
            expiry_at TEXT,
            channel_id INTEGER,
            import_batch_id TEXT,
            source_payload_version INTEGER NOT NULL,
            UNIQUE (guild_id, source_kind, source_key)
        );
        CREATE INDEX moderation_observations_guild_sequence
            ON moderation_observations(guild_id, observation_id);

        CREATE TABLE moderation_actions (
            action_id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            action_kind TEXT NOT NULL,
            action_variant TEXT,
            target_user_id INTEGER,
            credited_moderator_id INTEGER,
            attribution_kind TEXT NOT NULL,
            attribution_confidence TEXT NOT NULL,
            occurred_at TEXT,
            expiry_at TEXT,
            ended_at TEXT,
            reason TEXT,
            current_state TEXT,
            projection_version INTEGER NOT NULL
        );
        CREATE INDEX moderation_actions_chart
            ON moderation_actions(guild_id, action_kind, occurred_at, attribution_kind);

        CREATE TABLE moderation_action_observations (
            action_id INTEGER NOT NULL REFERENCES moderation_actions(action_id) ON DELETE CASCADE,
            observation_id INTEGER NOT NULL UNIQUE
                REFERENCES moderation_observations(observation_id) ON DELETE CASCADE,
            PRIMARY KEY (action_id, observation_id)
        );

        CREATE TABLE moderation_sync_state (
            guild_id INTEGER PRIMARY KEY,
            audit_ban_cursor INTEGER,
            audit_unban_cursor INTEGER,
            red_modlog_cursor INTEGER,
            last_sync_at TEXT,
            last_reconciliation_at TEXT,
            historical_gap INTEGER NOT NULL DEFAULT 0,
            migration_state TEXT NOT NULL DEFAULT 'pending',
            projection_checkpoint INTEGER NOT NULL DEFAULT 0,
            projection_version INTEGER NOT NULL DEFAULT 1
        );

        CREATE TABLE moderation_migration_runs (
            run_id TEXT PRIMARY KEY,
            guild_id INTEGER NOT NULL UNIQUE,
            state TEXT NOT NULL,
            started_at TEXT NOT NULL,
            completed_at TEXT,
            red_modlog_complete INTEGER NOT NULL DEFAULT 0,
            audit_ban_complete INTEGER NOT NULL DEFAULT 0,
            audit_unban_complete INTEGER NOT NULL DEFAULT 0,
            ban_snapshot_complete INTEGER NOT NULL DEFAULT 0,
            report TEXT
        );
        """
    for statement in schema.split(";"):
        if statement.strip():
            connection.execute(statement)


def _migration_2(connection: sqlite3.Connection) -> None:
    connection.execute("ALTER TABLE moderation_observations ADD COLUMN account_snapshot TEXT")


def _migration_3(connection: sqlite3.Connection) -> None:
    connection.execute("ALTER TABLE moderation_observations ADD COLUMN activity_summary TEXT")


def _migration_4(connection: sqlite3.Connection) -> None:
    connection.execute("DROP TABLE IF EXISTS operational_failures")


def _migration_5(connection: sqlite3.Connection) -> None:
    connection.execute("""
        CREATE TABLE role_audit_batches (
            batch_id INTEGER PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            member_id INTEGER NOT NULL,
            actor_id INTEGER,
            reason TEXT,
            deadline REAL NOT NULL,
            sealed INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            nonce TEXT NOT NULL UNIQUE,
            changes TEXT NOT NULL,
            context TEXT NOT NULL
        )
    """)
    connection.execute("""
        CREATE INDEX role_audit_batches_member
        ON role_audit_batches(guild_id, member_id, batch_id)
    """)
    connection.execute("""
        CREATE TABLE role_audit_seen (
            guild_id INTEGER NOT NULL,
            entry_id INTEGER NOT NULL,
            seen_at REAL NOT NULL,
            PRIMARY KEY (guild_id, entry_id)
        )
    """)


def _migration_6(connection: sqlite3.Connection) -> None:
    schema = """
        CREATE TABLE moderation_case_imports (
            guild_id INTEGER PRIMARY KEY,
            snapshot_hash TEXT NOT NULL,
            last_number INTEGER NOT NULL,
            imported_at TEXT NOT NULL
        );
        CREATE TABLE moderation_cases (
            guild_id INTEGER NOT NULL,
            case_number INTEGER NOT NULL,
            action TEXT NOT NULL,
            target_id INTEGER,
            moderator_id INTEGER,
            channel_id INTEGER,
            started_at REAL NOT NULL,
            expires_at REAL,
            ended_at REAL,
            reason TEXT,
            points INTEGER,
            warning_message_id INTEGER,
            warning_description TEXT,
            registry_actor_id INTEGER,
            status TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1,
            deleted_at REAL,
            PRIMARY KEY (guild_id, case_number),
            UNIQUE (guild_id, warning_message_id)
        );
        CREATE INDEX moderation_cases_member
            ON moderation_cases(guild_id, target_id, case_number DESC);
        CREATE INDEX moderation_cases_expiry
            ON moderation_cases(expires_at)
            WHERE status = 'active' AND expires_at IS NOT NULL AND deleted_at IS NULL;

        CREATE TABLE moderation_case_numbers (
            guild_id INTEGER NOT NULL,
            number INTEGER NOT NULL,
            case_number INTEGER,
            match_kind TEXT NOT NULL,
            PRIMARY KEY (guild_id, number),
            FOREIGN KEY (guild_id, case_number)
                REFERENCES moderation_cases(guild_id, case_number)
        );
        CREATE TABLE moderation_case_events (
            event_id INTEGER PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            number INTEGER NOT NULL,
            event_type TEXT NOT NULL,
            occurred_at REAL NOT NULL,
            target_id INTEGER,
            actor_id INTEGER,
            reason TEXT,
            expires_at REAL,
            channel_id INTEGER,
            modified_at REAL,
            amended_by INTEGER,
            last_known_username TEXT,
            FOREIGN KEY (guild_id, number)
                REFERENCES moderation_case_numbers(guild_id, number) ON DELETE CASCADE
        );
        CREATE INDEX moderation_case_events_number
            ON moderation_case_events(guild_id, number, event_id);
        CREATE TABLE moderation_publications (
            guild_id INTEGER NOT NULL,
            number INTEGER NOT NULL,
            channel_id INTEGER,
            message_id INTEGER,
            state TEXT NOT NULL,
            PRIMARY KEY (guild_id, number),
            FOREIGN KEY (guild_id, number)
                REFERENCES moderation_case_numbers(guild_id, number) ON DELETE CASCADE
        );
        CREATE TABLE moderation_name_history (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            category TEXT NOT NULL,
            position INTEGER NOT NULL,
            name TEXT,
            PRIMARY KEY (guild_id, user_id, category, position)
        ) WITHOUT ROWID;
    """
    for statement in schema.split(";"):
        if statement.strip():
            connection.execute(statement)


def _migration_7(connection: sqlite3.Connection) -> None:
    connection.execute("ALTER TABLE moderation_case_events ADD COLUMN previous_reason TEXT")
    connection.execute("ALTER TABLE moderation_publications ADD COLUMN desired_revision INTEGER")
    connection.execute("ALTER TABLE moderation_publications ADD COLUMN delivered_revision INTEGER")
    connection.execute("CREATE INDEX moderation_publications_state ON moderation_publications(state)")


MIGRATIONS = (
    _migration_1, _migration_2, _migration_3, _migration_4, _migration_5, _migration_6, _migration_7,
    migrate_actions, profile_settings_migration, migrate_reports, migrate_recovery, migrate_transparency_posts,
    migrate_event_posts, migrate_group_cases,
)


class ModerationStore:
    def __init__(self, path: Path):
        self._path = Path(path)
        self.database = SQLiteConnectionManager(self._path)

    async def initialize(self) -> None:
        await asyncio.to_thread(self._initialize_sync)

    def _initialize_sync(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self.database.connection() as connection:
            apply_migrations(connection, MIGRATIONS, label="NHModeration")

    def import_red_cases(self, snapshot: RedSnapshot) -> bool:
        """Load a frozen Red snapshot in one transaction on the offline importer thread."""
        self._initialize_sync()
        with self.database.transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            imported = snapshot.write(connection)
            if imported:
                for observation in snapshot.ban_observations():
                    self._insert_observation(connection, observation)
            return imported

    async def pending_role_batches(self) -> dict[int, int]:
        return await asyncio.to_thread(self._pending_role_batches)

    def _pending_role_batches(self) -> dict[int, int]:
        with self.database.connection() as connection:
            return dict(connection.execute("SELECT guild_id, COUNT(*) FROM role_audit_batches GROUP BY guild_id"))

    async def guilds_needing_projection(self, projection_version: int) -> tuple[int, ...]:
        return await asyncio.to_thread(
            self._guilds_needing_projection_sync,
            projection_version,
        )

    def _guilds_needing_projection_sync(
        self, projection_version: int
    ) -> tuple[int, ...]:
        with self.database.connection() as connection:
            rows = connection.execute(
                """SELECT observations.guild_id
                   FROM moderation_observations AS observations
                   LEFT JOIN moderation_sync_state AS state
                     ON state.guild_id = observations.guild_id
                   GROUP BY observations.guild_id
                   HAVING COALESCE(state.projection_version, 0) != ?
                      OR COALESCE(state.projection_checkpoint, 0)
                         != MAX(observations.observation_id)""",
                (projection_version,),
            ).fetchall()
        return tuple(int(row[0]) for row in rows)

    async def start_migration(
        self, guild_id: int, run_id: str, started_at: datetime
    ) -> MigrationRun:
        return await asyncio.to_thread(
            self._start_migration_sync, guild_id, run_id, started_at
        )

    def _start_migration_sync(
        self, guild_id: int, run_id: str, started_at: datetime
    ) -> MigrationRun:
        with self.database.transaction() as connection:
            connection.execute(
                """INSERT OR IGNORE INTO moderation_migration_runs
                   (run_id, guild_id, state, started_at)
                   VALUES (?, ?, 'running', ?)""",
                (run_id, guild_id, _timestamp(started_at)),
            )
            connection.execute(
                """INSERT INTO moderation_sync_state(guild_id, migration_state)
                   VALUES (?, 'running')
                   ON CONFLICT(guild_id) DO UPDATE SET
                     migration_state = CASE
                       WHEN moderation_sync_state.migration_state = 'complete'
                         THEN 'complete' ELSE 'running' END""",
                (guild_id,),
            )
            row = connection.execute(
                "SELECT * FROM moderation_migration_runs WHERE guild_id = ?",
                (guild_id,),
            ).fetchone()
        return self._migration_run_from_row(row)

    async def migration_run(self, guild_id: int) -> MigrationRun | None:
        return await asyncio.to_thread(self._migration_run_sync, guild_id)

    def _migration_run_sync(self, guild_id: int) -> MigrationRun | None:
        with self.database.connection() as connection:
            row = connection.execute(
                "SELECT * FROM moderation_migration_runs WHERE guild_id = ?",
                (guild_id,),
            ).fetchone()
        return self._migration_run_from_row(row) if row is not None else None

    @staticmethod
    def _migration_run_from_row(row: sqlite3.Row) -> MigrationRun:
        completed_steps = frozenset(
            step
            for step, column in MIGRATION_STEP_COLUMNS.items()
            if bool(row[column])
        )
        return MigrationRun(
            run_id=row["run_id"],
            guild_id=row["guild_id"],
            state=row["state"],
            started_at=_required_datetime(row["started_at"], "Migration start"),
            completed_at=_datetime(row["completed_at"]),
            completed_steps=completed_steps,
            report=row["report"],
        )

    async def mark_migration_step(
        self, guild_id: int, run_id: str, step: str
    ) -> MigrationRun:
        return await asyncio.to_thread(
            self._mark_migration_step_sync, guild_id, run_id, step
        )

    def _mark_migration_step_sync(
        self, guild_id: int, run_id: str, step: str
    ) -> MigrationRun:
        column = MIGRATION_STEP_COLUMNS.get(step)
        if column is None:
            raise ValueError(f"Unknown migration step: {step}")
        with self.database.transaction() as connection:
            cursor = connection.execute(
                f"UPDATE moderation_migration_runs SET {column} = 1 "
                "WHERE guild_id = ? AND run_id = ? AND state = 'running'",
                (guild_id, run_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Active moderation migration run was not found")
            row = connection.execute(
                "SELECT * FROM moderation_migration_runs WHERE guild_id = ?",
                (guild_id,),
            ).fetchone()
        return self._migration_run_from_row(row)

    async def complete_migration(
        self,
        guild_id: int,
        run_id: str,
        completed_at: datetime,
        report: str,
        historical_gap: bool,
    ) -> None:
        await asyncio.to_thread(
            self._complete_migration_sync,
            guild_id,
            run_id,
            completed_at,
            report,
            historical_gap,
        )

    def _complete_migration_sync(
        self,
        guild_id: int,
        run_id: str,
        completed_at: datetime,
        report: str,
        historical_gap: bool,
    ) -> None:
        with self.database.transaction() as connection:
            cursor = connection.execute(
                """UPDATE moderation_migration_runs
                   SET state = 'complete', completed_at = ?, report = ?
                   WHERE guild_id = ? AND run_id = ?
                     AND red_modlog_complete = 1
                     AND audit_ban_complete = 1
                     AND audit_unban_complete = 1
                     AND ban_snapshot_complete = 1""",
                (_timestamp(completed_at), report, guild_id, run_id),
            )
            if cursor.rowcount != 1:
                raise RuntimeError("Moderation migration has incomplete source steps")
            connection.execute(
                """INSERT INTO moderation_sync_state
                   (guild_id, migration_state, last_sync_at, historical_gap)
                   VALUES (?, 'complete', ?, ?)
                   ON CONFLICT(guild_id) DO UPDATE SET
                      migration_state = 'complete',
                      last_sync_at = excluded.last_sync_at,
                      historical_gap = MAX(
                        moderation_sync_state.historical_gap,
                        excluded.historical_gap
                      )""",
                (guild_id, _timestamp(completed_at), int(historical_gap)),
            )

    async def append(self, item: StoredObservation) -> bool:
        return await asyncio.to_thread(self._append_sync, item)

    def _append_sync(self, item: StoredObservation) -> bool:
        with self.database.transaction() as connection:
            return self._insert_observation(connection, item)

    @staticmethod
    def _insert_observation(connection: sqlite3.Connection, item: StoredObservation) -> bool:
        cursor = connection.execute(
            """INSERT OR IGNORE INTO moderation_observations
               (guild_id, source_kind, source_key, action_hint, target_user_id,
                executor_user_id, credited_moderator_hint, attribution_hint,
                occurred_at, observed_at, reason, expiry_at, channel_id,
                import_batch_id, source_payload_version, account_snapshot, activity_summary)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                item.guild_id, item.source_kind, item.source_key, item.action_hint,
                item.target_user_id, item.executor_user_id, item.credited_moderator_hint,
                item.attribution_hint, _timestamp(item.occurred_at), _timestamp(item.observed_at),
                item.reason, _timestamp(item.expiry_at), item.channel_id, item.import_batch_id,
                item.source_payload_version,
                json.dumps(item.account_snapshot) if item.account_snapshot is not None else None,
                json.dumps(item.activity_summary) if item.activity_summary is not None else None,
            ),
        )
        return cursor.rowcount > 0

    async def append_batch(
        self,
        items: list[StoredObservation],
    ) -> int:
        return await asyncio.to_thread(
            self._append_batch_sync,
            items=items,
        )

    def _append_batch_sync(
        self,
        *,
        items: list[StoredObservation],
    ) -> int:
        inserted = 0
        with self.database.transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for item in items:
                inserted += int(self._insert_observation(connection, item))
        return inserted

    async def update_sync_state(
        self,
        guild_id: int,
        *,
        audit_ban_cursor: int | None,
        audit_unban_cursor: int | None,
        red_modlog_cursor: int | None,
        completed_at: datetime | None,
        reconciliation: bool,
        migration_complete: bool,
        historical_gap: bool | None,
    ) -> None:
        await asyncio.to_thread(
            self._update_sync_state_sync,
            guild_id,
            audit_ban_cursor=audit_ban_cursor,
            audit_unban_cursor=audit_unban_cursor,
            red_modlog_cursor=red_modlog_cursor,
            completed_at=completed_at,
            reconciliation=reconciliation,
            migration_complete=migration_complete,
            historical_gap=historical_gap,
        )

    def _update_sync_state_sync(
        self,
        guild_id: int,
        *,
        audit_ban_cursor: int | None,
        audit_unban_cursor: int | None,
        red_modlog_cursor: int | None,
        completed_at: datetime | None,
        reconciliation: bool,
        migration_complete: bool,
        historical_gap: bool | None,
    ) -> None:
        timestamp = _timestamp(completed_at)
        with self.database.transaction() as connection:
            connection.execute(
                """INSERT INTO moderation_sync_state
                   (guild_id, audit_ban_cursor, audit_unban_cursor, red_modlog_cursor,
                     last_sync_at, last_reconciliation_at, historical_gap,
                     migration_state)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(guild_id) DO UPDATE SET
                     audit_ban_cursor = COALESCE(
                       excluded.audit_ban_cursor,
                       moderation_sync_state.audit_ban_cursor
                     ),
                     audit_unban_cursor = COALESCE(
                       excluded.audit_unban_cursor,
                       moderation_sync_state.audit_unban_cursor
                     ),
                     red_modlog_cursor = COALESCE(
                       excluded.red_modlog_cursor,
                       moderation_sync_state.red_modlog_cursor
                     ),
                     last_sync_at = COALESCE(
                       excluded.last_sync_at,
                       moderation_sync_state.last_sync_at
                     ),
                      last_reconciliation_at = COALESCE(
                        excluded.last_reconciliation_at,
                        moderation_sync_state.last_reconciliation_at
                      ),
                      historical_gap = MAX(
                        moderation_sync_state.historical_gap,
                        excluded.historical_gap
                      ),
                      migration_state = CASE
                       WHEN excluded.migration_state = 'complete' THEN 'complete'
                       ELSE moderation_sync_state.migration_state END""",
                (
                    guild_id,
                    audit_ban_cursor,
                    audit_unban_cursor,
                    red_modlog_cursor,
                    timestamp,
                    timestamp if reconciliation else None,
                    int(bool(historical_gap)),
                    "complete" if migration_complete else "pending",
                ),
            )

    async def observations(self, guild_id: int) -> list[StoredObservation]:
        return await asyncio.to_thread(self._observations_sync, guild_id)

    async def observation_count_for_batch(self, guild_id: int, batch_id: str) -> int:
        return await asyncio.to_thread(
            self._observation_count_for_batch_sync,
            guild_id,
            batch_id,
        )

    def _observation_count_for_batch_sync(self, guild_id: int, batch_id: str) -> int:
        with self.database.connection() as connection:
            row = connection.execute(
                """SELECT COUNT(*) AS count FROM moderation_observations
                   WHERE guild_id = ? AND import_batch_id = ?""",
                (guild_id, batch_id),
            ).fetchone()
        return int(row["count"]) if row is not None else 0

    def _observations_sync(self, guild_id: int) -> list[StoredObservation]:
        with self.database.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM moderation_observations WHERE guild_id = ? ORDER BY observation_id",
                (guild_id,),
            ).fetchall()
        return self._decode_observations(rows)

    @staticmethod
    def _decode_observations(rows: list[sqlite3.Row]) -> list[StoredObservation]:
        return [
            StoredObservation(
                observation_id=row["observation_id"],
                anonymous_group=row["anonymous_group"],
                guild_id=row["guild_id"],
                source_kind=row["source_kind"],
                source_key=row["source_key"],
                action_hint=row["action_hint"],
                target_user_id=row["target_user_id"],
                executor_user_id=row["executor_user_id"],
                credited_moderator_hint=row["credited_moderator_hint"],
                attribution_hint=row["attribution_hint"],
                occurred_at=_datetime(row["occurred_at"]),
                observed_at=_required_datetime(row["observed_at"], "observation"),
                reason=row["reason"],
                expiry_at=_datetime(row["expiry_at"]),
                channel_id=row["channel_id"],
                import_batch_id=row["import_batch_id"],
                source_payload_version=row["source_payload_version"],
                account_snapshot=json.loads(row["account_snapshot"]) if row["account_snapshot"] else None,
                activity_summary=json.loads(row["activity_summary"]) if row["activity_summary"] else None,
            )
            for row in rows
        ]

    async def refresh_projection(self, guild_id: int, *, full: bool) -> None:
        await asyncio.to_thread(self._refresh_projection_sync, guild_id, full)

    @staticmethod
    def _pending_targets(connection: sqlite3.Connection, guild_id: int) -> list[int] | None:
        """Return changed members, or None when the entire guild needs projection."""
        state = connection.execute(
            """SELECT projection_checkpoint FROM moderation_sync_state
               WHERE guild_id = ? AND projection_version = ?""",
            (guild_id, PROJECTION_VERSION),
        ).fetchone()
        if not state or not state[0]:
            return None
        rows = connection.execute(
            """SELECT DISTINCT target_user_id FROM moderation_observations
               WHERE guild_id = ? AND observation_id > ?""",
            (guild_id, state[0]),
        ).fetchall()
        # Anonymous evidence is grouped by action, not member ID
        if any(row[0] is None for row in rows):
            return None
        return [row[0] for row in rows]

    def _refresh_projection_sync(self, guild_id: int, full: bool) -> None:
        with self.database.transaction() as connection:
            # Sanctions can append evidence outside the history lock. Read and advance
            # the checkpoint in one transaction so a concurrent append stays pending.
            connection.execute("BEGIN IMMEDIATE")
            targets = None if full else self._pending_targets(connection, guild_id)
            if targets == []:
                return
            scope = "guild_id = ?"
            params: tuple[object, ...] = (guild_id,)
            if targets is not None:
                # Replay all evidence for each changed member, including prior bans
                scope += " AND target_user_id IN (SELECT value FROM json_each(?))"
                params = (guild_id, json.dumps(targets))

            rows = connection.execute(
                f"SELECT * FROM moderation_observations WHERE {scope} ORDER BY observation_id",
                params,
            ).fetchall()
            actions = project_actions(self._decode_observations(rows))
            if targets is None:
                # Full repairs also remove orphan links left by external changes
                connection.execute(
                    """DELETE FROM moderation_action_observations WHERE observation_id IN (
                           SELECT observation_id FROM moderation_observations WHERE guild_id = ?
                       )""",
                    (guild_id,),
                )
            connection.execute(f"DELETE FROM moderation_actions WHERE {scope}", params)
            for action in actions:
                cursor = connection.execute(
                    """INSERT INTO moderation_actions
                       (guild_id, action_kind, action_variant, target_user_id,
                        credited_moderator_id, attribution_kind, attribution_confidence,
                        occurred_at, expiry_at, ended_at, reason, current_state,
                        projection_version)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        guild_id,
                        action.action_kind,
                        action.action_variant,
                        action.target_user_id,
                        action.moderator_user_id,
                        action.attribution_kind,
                        action.attribution_confidence,
                        _timestamp(action.occurred_at),
                        _timestamp(action.expiry_at),
                        _timestamp(action.ended_at),
                        action.reason,
                        action.current_state,
                        PROJECTION_VERSION,
                    ),
                )
                connection.executemany(
                    """INSERT INTO moderation_action_observations
                       (action_id, observation_id) VALUES (?, ?)""",
                    ((cursor.lastrowid, observation_id) for observation_id in action.observation_ids),
                )
            checkpoint = connection.execute(
                """SELECT COALESCE(MAX(observation_id), 0) FROM moderation_observations
                   WHERE guild_id = ?""",
                (guild_id,),
            ).fetchone()[0]
            connection.execute(
                """INSERT INTO moderation_sync_state
                   (guild_id, projection_checkpoint, projection_version)
                   VALUES (?, ?, ?)
                   ON CONFLICT(guild_id) DO UPDATE SET
                     projection_checkpoint = excluded.projection_checkpoint,
                     projection_version = excluded.projection_version""",
                (guild_id, checkpoint, PROJECTION_VERSION),
            )

    def member_cases(self, guild_id: int, target_id: int) -> list[sqlite3.Row]:
        with self.database.connection() as db:
            return db.execute(
                """SELECT case_number, started_at, action, status, reason
                   FROM moderation_cases
                   WHERE guild_id = ? AND target_id = ? AND deleted_at IS NULL
                   UNION ALL
                   SELECT m.case_number, m.started_at, c.action,
                          CASE WHEN m.lifted_event_id IS NULL THEN 'active' ELSE 'lifted' END, c.reason
                   FROM moderation_case_members m JOIN moderation_cases c USING (guild_id, case_number)
                   WHERE m.guild_id = ? AND m.target_id = ? AND c.deleted_at IS NULL
                   ORDER BY started_at DESC, case_number DESC""",
                (guild_id, target_id, guild_id, target_id),
            ).fetchall()

    def deleted_cases(self, guild_id: int) -> list[sqlite3.Row]:
        with self.database.connection() as db:
            return db.execute(
                """SELECT c.case_number, c.action, c.target_id, c.deleted_at,
                          (SELECT COUNT(*) FROM moderation_case_members m WHERE m.guild_id = c.guild_id
                           AND m.case_number = c.case_number) AS group_size, e.actor_id, e.reason
                   FROM moderation_cases c JOIN moderation_case_events e
                     ON e.guild_id = c.guild_id AND e.number = c.case_number
                   WHERE c.guild_id = ? AND c.deleted_at IS NOT NULL AND e.event_type = 'deleted'
                   ORDER BY c.deleted_at DESC, c.case_number DESC""",
                (guild_id,),
            ).fetchall()

    def case_detail(self, guild_id: int, number: int, deleted: bool) -> dict | None:
        with self.database.connection() as db:
            db.execute("BEGIN")
            row = db.execute(
                """SELECT n.match_kind, n.case_number AS original, c.*
                   FROM moderation_case_numbers n LEFT JOIN moderation_cases c
                     ON c.guild_id = n.guild_id AND c.case_number = n.case_number
                   WHERE n.guild_id = ? AND n.number = ? AND (c.deleted_at IS NOT NULL) = ?""",
                (guild_id, number, deleted),
            ).fetchone()
            if row is None:
                return None
            if row["original"] is None:
                # An unresolved reversal has its own public number and no parent sanction
                event = db.execute(
                    """SELECT *, number AS case_number, event_type AS action,
                              occurred_at AS started_at, actor_id AS moderator_id,
                              'unresolved' AS status
                       FROM moderation_case_events WHERE guild_id = ? AND number = ?""",
                    (guild_id, number),
                ).fetchone()
                posts = db.execute(
                    "SELECT * FROM moderation_publications WHERE guild_id = ? AND number = ?", (guild_id, number),
                ).fetchall()
                return dict(event, events=[], publications=posts) if event else None
            key = (guild_id, row["original"])
            events = db.execute(
                """SELECT e.*, n.match_kind FROM moderation_case_numbers n
                   JOIN moderation_case_events e USING (guild_id, number)
                   WHERE n.guild_id = ? AND n.case_number = ?
                   ORDER BY e.occurred_at, e.event_id""", key,
            ).fetchall()
            publications = db.execute(
                """SELECT p.* FROM moderation_case_numbers n
                   JOIN moderation_publications p USING (guild_id, number)
                   WHERE n.guild_id = ? AND n.case_number = ? ORDER BY p.number, p.event_id""", key,
            ).fetchall()
            detail = dict(row, events=events, publications=publications)
            if row["group_key"] is not None:
                detail["members"] = db.execute(
                    """SELECT target_id, original_event_id, lifted_event_id, started_at
                       FROM moderation_case_members WHERE guild_id = ? AND case_number = ?
                       ORDER BY member_id""", key,
                ).fetchall()
            return detail

    def correct_reason(
        self, guild_id: int, number: int, revision: int, actor: int, reason: str,
    ) -> bool:
        with self.database.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            recorded = db.execute(
                """INSERT INTO moderation_case_events
                       (guild_id, number, event_type, occurred_at, target_id, actor_id, reason, previous_reason)
                   SELECT guild_id, case_number, 'reason', ?, target_id, ?, ?, reason
                   FROM moderation_cases
                   WHERE guild_id = ? AND case_number = ? AND revision = ?
                     AND deleted_at IS NULL AND reason IS NOT ?""",
                (datetime.now(timezone.utc).timestamp(), actor, reason, guild_id, number, revision, reason),
            )
            if not recorded.rowcount:
                return False
            db.execute(
                """UPDATE moderation_cases SET reason = ?, revision = revision + 1
                   WHERE guild_id = ? AND case_number = ?""",
                (reason, guild_id, number),
            )
            if db.execute(
                "SELECT 1 FROM moderation_cases WHERE guild_id = ? AND case_number = ? AND group_key IS NOT NULL",
                (guild_id, number),
            ).fetchone():
                db.execute(
                    """INSERT INTO moderation_publications
                       (event_id, guild_id, number, kind, channel_id, state, desired_revision)
                       SELECT ?, guild_id, number, 'reason', channel_id, 'creating', 1
                       FROM moderation_publications WHERE guild_id = ? AND number = ? AND kind = 'original'
                         AND channel_id IS NOT NULL AND state NOT IN ('post_failed','missing','absent')""",
                    (recorded.lastrowid, guild_id, number),
                )
            else:
                queue_revision(db, guild_id, number)
            return True

    def delete_case(
        self, guild_id: int, number: int, revision: int, actor: int, reason: str | None,
    ) -> bool:
        now = datetime.now(timezone.utc).timestamp()
        with self.database.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute(
                """UPDATE moderation_cases SET deleted_at = ?, revision = revision + 1
                   WHERE guild_id = ? AND case_number = ? AND revision = ?
                     AND status IN ('completed', 'lifted', 'inactive') AND deleted_at IS NULL
                     AND NOT EXISTS (SELECT 1 FROM moderation_operations o WHERE o.guild_id = moderation_cases.guild_id
                         AND o.group_key = moderation_cases.group_key AND o.state = 'pending')""",
                (now, guild_id, number, revision),
            )
            if not changed.rowcount:
                return False
            db.execute(
                """INSERT INTO moderation_case_events
                     (guild_id, number, event_type, occurred_at, target_id, actor_id, reason)
                   SELECT guild_id, case_number, 'deleted', ?, target_id, ?, ?
                   FROM moderation_cases WHERE guild_id = ? AND case_number = ?""",
                (now, actor, reason, guild_id, number),
            )
            db.execute(
                """UPDATE moderation_publications SET state = CASE
                       WHEN message_id IS NULL OR channel_id IS NULL THEN 'missing'
                       ELSE 'removing' END
                   WHERE guild_id = ? AND number IN (
                       SELECT number FROM moderation_case_numbers
                       WHERE guild_id = ? AND case_number = ?
                   )""",
                (guild_id, guild_id, number),
            )
            return True

    def pending_publications(self) -> list[sqlite3.Row]:
        with self.database.connection() as db:
            return db.execute(
                """SELECT * FROM moderation_publications WHERE state IN ('removing', 'editing', 'creating')
                   ORDER BY state DESC, event_id"""
            ).fetchall()

    def finish_publication(self, post: sqlite3.Row, state: str) -> None:
        with self.database.transaction() as db:
            db.execute(
                """UPDATE moderation_publications SET state = :result,
                       delivered_revision = CASE WHEN :result = 'updated' THEN desired_revision
                                                 ELSE delivered_revision END
                   WHERE event_id = :event_id AND guild_id = :guild_id
                     AND channel_id = :channel_id AND message_id IS :message_id
                     AND state = :state AND desired_revision IS :desired_revision""",
                dict(post, result=state),
            )

    async def chart_rows(
        self, guild_id: int, since: datetime | None, include_automation: bool
    ) -> list[sqlite3.Row]:
        return await asyncio.to_thread(
            self._chart_rows_sync, guild_id, since, include_automation
        )

    def _chart_rows_sync(
        self, guild_id: int, since: datetime | None, include_automation: bool
    ) -> list[sqlite3.Row]:
        clauses = [
            "guild_id = ?",
            "action_kind IN ('ban', 'tempban')",
            "occurred_at IS NOT NULL",
            # Look up the indexed integer key and require a canonical Red case number
            """NOT EXISTS (
                SELECT 1 FROM moderation_action_observations link
                JOIN moderation_observations o USING (observation_id)
                JOIN moderation_cases c ON c.guild_id = o.guild_id
                    AND c.case_number = CAST(o.source_key AS INTEGER)
                    AND (CAST(c.case_number AS TEXT) = o.source_key OR
                         (o.source_kind = 'nhmoderation' AND o.source_key GLOB c.case_number || ':member:[0-9]*'))
                WHERE link.action_id = moderation_actions.action_id
                    AND o.source_kind IN ('red_modlog', 'nhmoderation') AND c.deleted_at IS NOT NULL
            )""",
        ]
        params: list[object] = [guild_id]
        if since is not None:
            clauses.append("occurred_at >= ?")
            params.append(_timestamp(since))
        if not include_automation:
            clauses.append("attribution_kind != 'automation'")
        with self.database.connection() as connection:
            return connection.execute(
                f"""SELECT credited_moderator_id, attribution_kind, COUNT(*) AS count
                    FROM moderation_actions WHERE {' AND '.join(clauses)}
                    GROUP BY credited_moderator_id, attribution_kind""",
                params,
            ).fetchall()

    async def delete_user(self, user_id: int) -> set[int]:
        return await asyncio.to_thread(self._delete_user_sync, user_id)

    async def minimize_user(self, user_id: int) -> set[int]:
        """Remove optional profiles while keeping operational moderation identity."""
        return await asyncio.to_thread(self._minimize_user_sync, user_id)

    @staticmethod
    def _clear_case_names(connection: sqlite3.Connection, user_id: int) -> None:
        connection.execute("DELETE FROM moderation_name_history WHERE user_id = ?", (user_id,))
        connection.execute(
            "UPDATE moderation_case_events SET last_known_username = NULL WHERE target_id = ?",
            (user_id,),
        )

    def _minimize_user_sync(self, user_id: int) -> set[int]:
        with self.database.transaction() as connection:
            self._clear_case_names(connection, user_id)
            guild_ids = {
                row[0] for row in connection.execute(
                    "SELECT DISTINCT guild_id FROM moderation_observations WHERE target_user_id = ?",
                    (user_id,),
                )
            }
            connection.execute("DELETE FROM role_audit_batches WHERE member_id = ? OR actor_id = ?", (user_id, user_id))
            # Account and activity snapshots belong to the target. A moderator's
            # request must not erase another member's reason or evidence.
            connection.execute(
                """UPDATE moderation_observations SET
                     account_snapshot = NULL, activity_summary = NULL
                   WHERE target_user_id = ?""",
                (user_id,),
            )
        return guild_ids

    async def export_history(self, guild_id: int) -> dict:
        return await asyncio.to_thread(self._export_history_sync, guild_id)

    def _export_history_sync(self, guild_id: int) -> dict:
        with self.database.transaction() as connection:
            connection.execute("BEGIN")
            observations = [dict(row) for row in connection.execute(
                "SELECT * FROM moderation_observations WHERE guild_id = ? ORDER BY observation_id",
                (guild_id,),
            )]
            actions = [dict(row) for row in connection.execute(
                "SELECT * FROM moderation_actions WHERE guild_id = ? ORDER BY action_id",
                (guild_id,),
            )]
            links: dict[int, list[str]] = {}
            for row in connection.execute(
                """SELECT links.action_id, links.observation_id
                   FROM moderation_action_observations AS links
                   JOIN moderation_actions AS actions USING (action_id)
                   WHERE actions.guild_id = ? ORDER BY links.observation_id""",
                (guild_id,),
            ):
                links.setdefault(row["action_id"], []).append(str(row["observation_id"]))
            state_row = connection.execute(
                "SELECT * FROM moderation_sync_state WHERE guild_id = ?", (guild_id,),
            ).fetchone()
            read_at = datetime.now(timezone.utc).isoformat()

        id_fields = {
            "guild_id", "target_user_id", "executor_user_id", "credited_moderator_hint",
            "credited_moderator_id", "channel_id", "observation_id", "audit_ban_cursor",
            "audit_unban_cursor", "red_modlog_cursor",
        }
        for item in observations:
            item["activity_summary"] = (
                json.loads(item["activity_summary"]) if item["activity_summary"] else None
            )
            item["activity_availability"] = (
                item["activity_summary"]["availability"] if item["activity_summary"] else "unavailable"
            )
            item["account_snapshot"] = (
                json.loads(item["account_snapshot"]) if item["account_snapshot"] else None
            )
            item["snapshot_observed_at"] = (
                item["observed_at"] if item["account_snapshot"] is not None else None
            )
            item["snapshot_source"] = (
                item["source_kind"] if item["account_snapshot"] is not None else None
            )
        for number, item in enumerate(actions, 1):
            item["observation_ids"] = links[item["action_id"]]
            item["action_id"] = str(number)
        state = dict(state_row) if state_row is not None else None
        if state is not None:
            state["historical_gap"] = bool(state["historical_gap"])
        for item in [*observations, *actions, *([state] if state is not None else [])]:
            for key in id_fields & item.keys():
                if item[key] is not None:
                    item[key] = str(item[key])
        return {
            "schema_version": 1,
            "guild_id": str(guild_id),
            "read_at": read_at,
            "observations": observations,
            "actions": actions,
            "coverage": {
                "first_observed_at": min(
                    (item["observed_at"] for item in observations), default=None
                ),
                "available_sources": sorted({item["source_kind"] for item in observations}),
                "synchronization": state,
                "action_ids": "export_local",
                "snapshot_timing": "observation_time_not_action_time",
            },
        }

    def _delete_user_sync(self, user_id: int) -> set[int]:
        with self.database.transaction() as connection:
            self._clear_case_names(connection, user_id)
            connection.execute(
                """UPDATE moderation_case_events SET reason = NULL, previous_reason = NULL
                   WHERE event_id IN (SELECT lifted_event_id FROM moderation_case_members WHERE target_id = ?)
                      OR (event_type IN ('warning','ban','reason','deleted') AND (guild_id, number) IN (
                          SELECT guild_id, case_number FROM moderation_case_members WHERE target_id = ?))""",
                (user_id, user_id),
            )
            connection.execute(
                """UPDATE moderation_cases SET reason = NULL WHERE (guild_id, case_number) IN (
                       SELECT guild_id, case_number FROM moderation_case_members WHERE target_id = ?)""",
                (user_id,),
            )
            connection.execute("UPDATE moderation_case_members SET target_id = NULL WHERE target_id = ?", (user_id,))
            connection.execute(
                """UPDATE moderation_cases AS c SET status = 'inactive', revision = revision + 1
                   WHERE group_key IS NOT NULL AND status = 'active' AND NOT EXISTS (
                       SELECT 1 FROM moderation_case_members m WHERE m.guild_id = c.guild_id
                       AND m.case_number = c.case_number AND m.target_id IS NOT NULL AND m.lifted_event_id IS NULL)"""
            )
            connection.execute(
                """UPDATE moderation_operations SET actor_id = NULLIF(actor_id, :user),
                   joined_at = CASE WHEN target_id = :user THEN NULL ELSE joined_at END,
                   request_id = CASE WHEN target_id = :user THEN 'deleted:' || rowid ELSE request_id END,
                   target_id = NULLIF(target_id, :user), reason = NULL
                   WHERE target_id = :user OR actor_id = :user""", {"user": user_id},
            )
            connection.execute(
                '''UPDATE moderation_cases SET
                   joined_at = CASE WHEN target_id = :user THEN NULL ELSE joined_at END,
                   target_id = NULLIF(target_id, :user),
                   moderator_id = NULLIF(moderator_id, :user),
                   registry_actor_id = NULLIF(registry_actor_id, :user),
                   warning_description = NULL,
                   warning_message_id = CASE WHEN target_id = :user THEN NULL ELSE warning_message_id END,
                   reason = NULL
                   WHERE target_id = :user OR moderator_id = :user OR registry_actor_id = :user''',
                {"user": user_id},
            )
            connection.execute(
                '''UPDATE moderation_case_events SET
                   target_id = NULLIF(target_id, :user), actor_id = NULLIF(actor_id, :user),
                   amended_by = NULLIF(amended_by, :user), reason = NULL, previous_reason = NULL
                   WHERE target_id = :user OR actor_id = :user OR amended_by = :user''',
                {"user": user_id},
            )
            connection.execute(
                "DELETE FROM role_audit_batches WHERE member_id = ? OR actor_id = ?",
                (user_id, user_id),
            )
            guild_ids = {
                row[0]
                for row in connection.execute(
                    """SELECT DISTINCT guild_id FROM moderation_observations
                       WHERE target_user_id = ? OR executor_user_id = ?
                          OR credited_moderator_hint = ?""",
                    (user_id, user_id, user_id),
                )
            }
            # Keep each event's evidence together after removing the subject identifier
            connection.execute(
                """UPDATE moderation_observations AS o SET anonymous_group = (
                       SELECT MIN(sibling.observation_id) FROM moderation_action_observations link
                       JOIN moderation_action_observations sibling USING (action_id)
                       WHERE link.observation_id = o.observation_id)
                   WHERE target_user_id = ?""", (user_id,),
            )
            connection.execute(
                """UPDATE moderation_observations SET
                     source_key = CASE
                       WHEN source_kind = 'discord_ban_snapshot' AND target_user_id = ?
                         THEN 'deleted:' || observation_id ELSE source_key END,
                     target_user_id = CASE WHEN target_user_id = ? THEN NULL ELSE target_user_id END,
                     account_snapshot = CASE WHEN target_user_id = ? THEN NULL ELSE account_snapshot END,
                     activity_summary = CASE WHEN target_user_id = ? THEN NULL ELSE activity_summary END,
                     executor_user_id = CASE WHEN executor_user_id = ? THEN NULL ELSE executor_user_id END,
                     credited_moderator_hint = CASE
                       WHEN credited_moderator_hint = ? THEN NULL ELSE credited_moderator_hint END,
                     attribution_hint = CASE
                       WHEN credited_moderator_hint = ? THEN NULL ELSE attribution_hint END,
                     reason = CASE
                       WHEN target_user_id = ? OR executor_user_id = ?
                         OR credited_moderator_hint = ? THEN NULL ELSE reason END
                   WHERE target_user_id = ? OR executor_user_id = ?
                      OR credited_moderator_hint = ?""",
                (
                    user_id,
                    user_id,
                    user_id,
                    user_id,
                    user_id,
                    user_id,
                    user_id,
                    user_id,
                    user_id,
                    user_id,
                    user_id,
                    user_id,
                    user_id,
                ),
            )
        return guild_ids

    async def delete_guild(self, guild_id: int) -> None:
        await asyncio.to_thread(self._delete_guild_sync, guild_id)

    def _delete_guild_sync(self, guild_id: int) -> None:
        with self.database.transaction() as connection:
            connection.execute("DELETE FROM moderation_operations WHERE guild_id = ?", (guild_id,))
            connection.execute("DELETE FROM moderation_name_tracking WHERE guild_id = ?", (guild_id,))
            connection.execute("DELETE FROM moderation_case_members WHERE guild_id = ?", (guild_id,))
            connection.execute("DELETE FROM moderation_case_numbers WHERE guild_id = ?", (guild_id,))
            connection.execute("DELETE FROM moderation_cases WHERE guild_id = ?", (guild_id,))
            connection.execute("DELETE FROM moderation_case_imports WHERE guild_id = ?", (guild_id,))
            connection.execute("DELETE FROM moderation_name_history WHERE guild_id = ?", (guild_id,))
            connection.execute("DELETE FROM moderation_actions WHERE guild_id = ?", (guild_id,))
            connection.execute("DELETE FROM moderation_observations WHERE guild_id = ?", (guild_id,))
            connection.execute("DELETE FROM moderation_sync_state WHERE guild_id = ?", (guild_id,))
            connection.execute("DELETE FROM moderation_migration_runs WHERE guild_id = ?", (guild_id,))
            connection.execute("DELETE FROM role_audit_batches WHERE guild_id = ?", (guild_id,))
            connection.execute("DELETE FROM role_audit_seen WHERE guild_id = ?", (guild_id,))

    async def sync_state(self, guild_id: int) -> SynchronizationState:
        return await asyncio.to_thread(self._sync_state_sync, guild_id)

    def _sync_state_sync(self, guild_id: int) -> SynchronizationState:
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO moderation_sync_state(guild_id) VALUES (?)",
                (guild_id,),
            )
            row = connection.execute(
                "SELECT * FROM moderation_sync_state WHERE guild_id = ?", (guild_id,)
            ).fetchone()
        return SynchronizationState(
            guild_id=guild_id,
            audit_ban_cursor=row["audit_ban_cursor"],
            audit_unban_cursor=row["audit_unban_cursor"],
            red_modlog_cursor=row["red_modlog_cursor"],
            last_sync_at=_datetime(row["last_sync_at"]),
            last_reconciliation_at=_datetime(row["last_reconciliation_at"]),
            historical_gap=bool(row["historical_gap"]),
            migration_state=row["migration_state"],
            projection_checkpoint=row["projection_checkpoint"],
            projection_version=row["projection_version"],
        )
