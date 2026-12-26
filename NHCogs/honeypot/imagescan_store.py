"""Synchronous persistence for image-scan samples and reporting data."""

import logging
import os
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

from NHCogs.storage import (
    BufferedSQLiteStore,
    Migrations,
    SQLiteConnectionManager,
    apply_migrations,
    get_path_coordination,
)

from .image_detector import ImageSample, rebuild_model_state, sample_classes_overlap

IMAGE_SCAN_PROFILE_COLUMNS = (
    "messages_scanned",
    "messages_with_images",
    "images_considered",
    "images_ignored_over_limit",
    "exact_tp_hits",
    "flagged_tp_hits",
    "download_ms_total",
    "download_ms_count",
    "hash_ms_total",
    "hash_ms_count",
    "compare_ms_total",
    "compare_ms_count",
    "decision_ms_total",
    "decision_ms_count",
)


def _create_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS imagescan_events (
            event_id TEXT PRIMARY KEY,
            guild_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            channel_id TEXT NOT NULL,
            message_id TEXT NOT NULL,
            message_jump_url TEXT NOT NULL,
            review_channel_id TEXT,
            review_message_id TEXT,
            created_at INTEGER NOT NULL,
            image_count INTEGER NOT NULL,
            content TEXT,
            decision TEXT NOT NULL DEFAULT 'pending',
            moderator_id TEXT,
            decided_at INTEGER
        )
        """
    )
    connection.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS imagescan_events_message_idx
        ON imagescan_events (guild_id, message_id)
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS imagescan_files (
            event_id TEXT NOT NULL,
            file_index INTEGER NOT NULL,
            filename TEXT NOT NULL,
            path TEXT NOT NULL,
            size INTEGER NOT NULL,
            content_type TEXT,
            sha256 TEXT NOT NULL,
            width INTEGER,
            height INTEGER,
            PRIMARY KEY (event_id, file_index)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS imagescan_samples (
            sample_id TEXT PRIMARY KEY,
            guild_id TEXT NOT NULL,
            decision TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            phash TEXT NOT NULL,
            dhash TEXT NOT NULL,
            ahash TEXT NOT NULL,
            source_message_id TEXT,
            source_channel_id TEXT,
            source_jump_url TEXT,
            file_path TEXT,
            file_size_bytes INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            moderator_id TEXT,
            active INTEGER NOT NULL DEFAULT 1
        )
        """
    )
    connection.execute("DROP INDEX IF EXISTS imagescan_samples_sha_idx")
    connection.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS imagescan_samples_sha_idx
        ON imagescan_samples (guild_id, sha256)
        WHERE active = 1
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS imagescan_model_state (
            guild_id TEXT PRIMARY KEY,
            configured_threshold INTEGER NOT NULL DEFAULT 20,
            effective_threshold INTEGER NOT NULL DEFAULT 20,
            max_tp_nearest_score INTEGER,
            min_fp_to_tp_score INTEGER,
            gap INTEGER,
            sample_count_tp INTEGER NOT NULL DEFAULT 0,
            sample_count_fp INTEGER NOT NULL DEFAULT 0,
            stored_size_bytes INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS imagescan_profile (
            guild_id TEXT PRIMARY KEY,
            messages_scanned INTEGER NOT NULL DEFAULT 0,
            messages_with_images INTEGER NOT NULL DEFAULT 0,
            images_considered INTEGER NOT NULL DEFAULT 0,
            images_ignored_over_limit INTEGER NOT NULL DEFAULT 0,
            exact_tp_hits INTEGER NOT NULL DEFAULT 0,
            flagged_tp_hits INTEGER NOT NULL DEFAULT 0,
            download_ms_total INTEGER NOT NULL DEFAULT 0,
            download_ms_count INTEGER NOT NULL DEFAULT 0,
            hash_ms_total INTEGER NOT NULL DEFAULT 0,
            hash_ms_count INTEGER NOT NULL DEFAULT 0,
            compare_ms_total INTEGER NOT NULL DEFAULT 0,
            compare_ms_count INTEGER NOT NULL DEFAULT 0,
            decision_ms_total INTEGER NOT NULL DEFAULT 0,
            decision_ms_count INTEGER NOT NULL DEFAULT 0
        )
        """
    )


MIGRATIONS: Migrations = (_create_schema,)


StagedSample = tuple[Mapping[str, Any], Path | None]
ProfileBatch = list[tuple[int, dict[str, int]]]


class SampleCleanupPending(OSError):
    """The detector change committed but the file removal needs a retry."""


class ImageScanStore(BufferedSQLiteStore[ProfileBatch]):
    def __init__(
        self,
        database_path: str | Path,
        files_path: str | Path,
        connection_factory: Callable[..., sqlite3.Connection] | None = None,
    ):
        self._models: dict[int, dict[str, Any]] = {}
        self._coordination = get_path_coordination(database_path)
        self._sample_lock = self._coordination.write_lock
        self.database_path = Path(database_path)
        self.files_path = Path(files_path)
        database = SQLiteConnectionManager(
            self.database_path, connection_factory=connection_factory or sqlite3.connect
        )
        super().__init__(database, list, 256, logging.getLogger("red.Honeypot"))

    def initialize(self) -> None:
        self._models.clear()
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.files_path.mkdir(parents=True, exist_ok=True)
        with self._sample_lock, self._db.connection() as connection:
            apply_migrations(connection, MIGRATIONS, label="imagescan storage")
            self._recover_removals(connection)

    def _pending_removal(self, sample_id: str) -> Path:
        # Keep names short even for deep sample paths and long attachment identifiers.
        key = sha256(sample_id.encode()).hexdigest()[:32]
        return self.files_path / f".remove-sample-{key}.tmp"

    def _recover_removals(self, connection: sqlite3.Connection) -> None:
        pending = {
            path for path in self.files_path.glob(".remove-sample-*.tmp")
            if re.fullmatch(r"\.remove-sample-[a-f0-9]{32}\.tmp", path.name) and path.is_file()
        }
        if not pending:
            return

        # A rolled-back delete still has a row. Never overwrite another file on recovery.
        for row in connection.execute("SELECT sample_id, file_path FROM imagescan_samples"):
            source = self._pending_removal(row["sample_id"])
            if source not in pending:
                continue
            pending.remove(source)
            try:
                if not row["file_path"]:
                    raise OSError("Original sample path is missing")
                path = Path(row["file_path"])
                if path.exists() or not path.resolve().is_relative_to(self.files_path.resolve()):
                    raise OSError("Cannot restore sample to its original path")
                source.rename(path)
            except OSError:
                self._logger.exception("Could not restore a sample after interrupted removal")

        # The remaining deletes committed. A locked file stays pending for the next load.
        for source in pending:
            try:
                source.unlink()
            except OSError:
                self._logger.exception("Could not finish a committed sample removal")

    @staticmethod
    def _sample_from_row(row: sqlite3.Row | Mapping[str, Any]) -> ImageSample:
        return ImageSample(
            sample_id=str(row["sample_id"]),
            decision=str(row["decision"]),
            sha256=str(row["sha256"]),
            phash=str(row["phash"]),
            dhash=str(row["dhash"]),
            ahash=str(row["ahash"]),
        )

    def load_active(self, guild_id: int) -> list[ImageSample]:
        with self._db.connection() as connection:
            rows = connection.execute(
                """
                SELECT sample_id, decision, sha256, phash, dhash, ahash
                FROM imagescan_samples
                WHERE guild_id = ? AND active = 1
                """,
                (str(guild_id),),
            ).fetchall()
        return [self._sample_from_row(row) for row in rows]

    def verify(self, guild_id: int, configured_threshold: int, force: bool = False) -> dict[str, Any]:
        """Return the samples and thresholds from the same committed revision."""
        with self._sample_lock:
            state = self._models.get(guild_id)
            if force or state is None or state["configured_threshold"] != configured_threshold:
                samples = tuple(self.load_active(guild_id))
                state = rebuild_model_state(samples, configured_threshold)
                state["samples"] = samples
                state["stored_size_bytes"] = self.stored_size(guild_id)
                self._save_model(guild_id, state)
                self._models[guild_id] = state
            return state.copy()

    def _save_model(self, guild_id: int, state: dict[str, Any]) -> None:
        with self._db.transaction() as connection:
            connection.execute(
                """
                INSERT INTO imagescan_model_state (
                    guild_id, configured_threshold, effective_threshold,
                    max_tp_nearest_score, min_fp_to_tp_score, gap,
                    sample_count_tp, sample_count_fp, stored_size_bytes
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    configured_threshold = excluded.configured_threshold,
                    effective_threshold = excluded.effective_threshold,
                    max_tp_nearest_score = excluded.max_tp_nearest_score,
                    min_fp_to_tp_score = excluded.min_fp_to_tp_score,
                    gap = excluded.gap,
                    sample_count_tp = excluded.sample_count_tp,
                    sample_count_fp = excluded.sample_count_fp,
                    stored_size_bytes = excluded.stored_size_bytes
                """,
                (
                    str(guild_id),
                    int(state["configured_threshold"]),
                    int(state["effective_threshold"]),
                    state.get("max_tp_nearest_score"),
                    state.get("min_fp_to_tp_score"),
                    state.get("gap"),
                    int(state["sample_count_tp"]),
                    int(state["sample_count_fp"]),
                    int(state["stored_size_bytes"]),
                ),
            )

    def stored_size(self, guild_id: int) -> int:
        with self._db.connection() as connection:
            row = connection.execute(
                """
                SELECT COALESCE(SUM(file_size_bytes), 0)
                FROM imagescan_samples
                WHERE guild_id = ? AND active = 1
                """,
                (str(guild_id),),
            ).fetchone()
        return int(row[0] or 0)

    def profile(self, guild_id: int) -> dict[str, int]:
        with self._db.connection() as connection:
            row = connection.execute(
                f"SELECT {', '.join(IMAGE_SCAN_PROFILE_COLUMNS)} "
                "FROM imagescan_profile WHERE guild_id = ?",
                (str(guild_id),),
            ).fetchone()
        if row is None:
            return dict.fromkeys(IMAGE_SCAN_PROFILE_COLUMNS, 0)
        return {column: int(row[column] or 0) for column in IMAGE_SCAN_PROFILE_COLUMNS}

    async def record_profile(self, guild_id: int, increments: Mapping[str, int]) -> None:
        async with self._buffer_write() as batch:
            batch.append((guild_id, dict(increments)))

    def _restore_batch(self, batch: ProfileBatch) -> None:
        self._pending[:0] = batch

    def _apply_batch_sync(self, batch: ProfileBatch) -> None:
        totals: dict[int, Counter[str]] = defaultdict(Counter)
        for guild_id, increments in batch:
            totals[guild_id].update(increments)
        with self._db.transaction() as connection:
            for guild_id, counts in totals.items():
                self._increment_profile(connection, guild_id, counts)

    @staticmethod
    def _increment_profile(connection: sqlite3.Connection, guild_id: int, increments: Mapping[str, int]) -> None:
        filtered = {
            key: int(value)
            for key, value in increments.items()
            if key in IMAGE_SCAN_PROFILE_COLUMNS and value
        }
        if not filtered:
            return
        columns = ["guild_id", *filtered.keys()]
        placeholders = ", ".join("?" for _ in columns)
        updates = ", ".join(f"{key} = {key} + excluded.{key}" for key in filtered)
        connection.execute(
            f"""
            INSERT INTO imagescan_profile ({", ".join(columns)})
            VALUES ({placeholders})
            ON CONFLICT(guild_id) DO UPDATE SET {updates}
            """,
            (str(guild_id), *filtered.values()),
        )

    def insert(self, sample: Mapping[str, Any]) -> str:
        counts = self.publish_samples(int(sample["guild_id"]), [(sample, None)])
        return next(iter(counts))

    @staticmethod
    def _insert_row(connection: sqlite3.Connection, sample: Mapping[str, Any]) -> None:
        connection.execute(
            """
            INSERT INTO imagescan_samples (
                sample_id, guild_id, decision, sha256, phash, dhash, ahash,
                source_message_id, source_channel_id, source_jump_url,
                file_path, file_size_bytes, created_at, moderator_id, active
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            """,
            (
                sample["sample_id"],
                sample["guild_id"],
                sample["decision"],
                sample["sha256"],
                sample["phash"],
                sample["dhash"],
                sample["ahash"],
                sample.get("source_message_id"),
                sample.get("source_channel_id"),
                sample.get("source_jump_url"),
                sample.get("file_path"),
                int(sample.get("file_size_bytes") or 0),
                int(sample["created_at"]),
                sample.get("moderator_id"),
            ),
        )

    def _existing_sample_ids(self, staged: list[StagedSample]) -> set[str]:
        # IDs are globally unique, including rows that are no longer active
        ids = list({sample["sample_id"] for sample, _ in staged})
        existing = set()
        with self._db.connection() as connection:
            for start in range(0, len(ids), 500):
                batch = ids[start:start + 500]
                placeholders = ",".join("?" for _ in batch)
                existing.update(row[0] for row in connection.execute(
                    f"SELECT sample_id FROM imagescan_samples WHERE sample_id IN ({placeholders})", batch
                ))
        return existing

    def publish_samples(
        self, guild_id: int, staged: list[StagedSample], require_all: bool = False
    ) -> Counter[str]:
        """Validate a whole review or import before making any sample visible."""
        counts: Counter[str] = Counter()
        with self._sample_lock:
            candidates = self.load_active(guild_id)
            known = {item.sha256: item.decision for item in candidates}
            reserved_ids = self._existing_sample_ids(staged)
            with self._db.connection() as connection:
                retired_rows = connection.execute(
                    "SELECT file_path FROM imagescan_samples "
                    "WHERE guild_id = ? AND active = 0 AND file_path IS NOT NULL",
                    (str(guild_id),),
                ).fetchall()
            retired = {Path(os.path.realpath(row[0])) for row in retired_rows}
            additions: list[StagedSample] = []
            for original, temporary in staged:
                sample = original
                if int(sample["guild_id"]) != guild_id:
                    raise ValueError("sample belongs to another guild")
                digest = sample["sha256"]
                if digest in known:
                    counts["duplicate" if known[digest] == sample["decision"] else "conflict"] += 1
                    continue
                if temporary is not None and retired and Path(os.path.realpath(sample["file_path"])) in retired:
                    # Preserve the retired row and its file, even if the image has the same name.
                    path = temporary.with_name(f"{uuid4().hex}{Path(sample['file_path']).suffix}")
                    sample = dict(sample, file_path=str(path))
                if sample["sample_id"] in reserved_ids or (
                    temporary is not None and Path(sample["file_path"]).exists()
                ):
                    counts["conflict"] += 1
                else:
                    reserved_ids.add(sample["sample_id"])
                    known[digest] = sample["decision"]
                    candidates.append(self._sample_from_row(sample))
                    additions.append((sample, temporary))
            if not additions or (require_all and counts["conflict"]):
                return counts
            if sample_classes_overlap(candidates):
                counts["overlap"] = len(additions)
                return counts
            self._commit_samples(guild_id, additions)
            self._models.pop(guild_id, None)
            counts["inserted"] = len(additions)
            return counts

    @staticmethod
    def _discard_model_row(connection: sqlite3.Connection, guild_id: int) -> None:
        # A dump between a mutation and the next scan must not export obsolete thresholds
        connection.execute("DELETE FROM imagescan_model_state WHERE guild_id = ?", (str(guild_id),))

    def _commit_samples(self, guild_id: int, additions: list[StagedSample]) -> None:
        # Files are already staged. Only their publication belongs in the transaction.
        published: list[Path] = []
        with self._db.connection() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                self._discard_model_row(connection, guild_id)
                for sample, temporary in additions:
                    self._insert_row(connection, sample)
                    if temporary is not None:
                        path = Path(sample["file_path"])
                        if path.exists():
                            raise FileExistsError(path)
                        temporary.replace(path)
                        published.append(path)
                connection.commit()
            except BaseException:
                try:
                    connection.rollback()
                finally:
                    for path in published:
                        path.unlink(missing_ok=True)
                raise

    def rows(
        self,
        guild_id: int,
        include_inactive: bool = False,
    ) -> list[dict[str, Any]]:
        where = "guild_id = ?" if include_inactive else "guild_id = ? AND active = 1"
        with self._db.connection() as connection:
            rows = connection.execute(
                f"""
                SELECT sample_id, guild_id, decision, sha256, phash, dhash, ahash,
                       source_message_id, source_channel_id, source_jump_url,
                       file_path, file_size_bytes, created_at, moderator_id, active
                FROM imagescan_samples
                WHERE {where}
                ORDER BY created_at DESC
                """,
                (str(guild_id),),
            ).fetchall()
        return [dict(row) for row in rows]

    def update_file(
        self,
        guild_id: int,
        sample_id: str,
        file_path: str | None,
        file_size: int,
    ) -> None:
        with self._sample_lock:
            with self._db.transaction() as connection:
                self._discard_model_row(connection, guild_id)
                connection.execute(
                    """
                    UPDATE imagescan_samples
                    SET file_path = ?, file_size_bytes = ?
                    WHERE guild_id = ? AND sample_id = ?
                    """,
                    (file_path, file_size, str(guild_id), sample_id),
                )
            self._models.pop(guild_id, None)

    def delete(self, guild_id: int, sample_id: str, file_path: Path | None = None) -> bool:
        return self._remove_sample(guild_id, sample_id, delete=True, file_path=file_path)

    def deactivate(self, guild_id: int, sample_id: str) -> bool:
        return self._remove_sample(guild_id, sample_id, delete=False)

    def _remove_sample(
        self, guild_id: int, sample_id: str, *, delete: bool, file_path: Path | None = None
    ) -> bool:
        with self._sample_lock:
            active = self.load_active(guild_id)
            remaining = [s for s in active if s.sample_id != sample_id]
            # An invalid set can need several removals before the detector works again
            if sample_classes_overlap(remaining) and not sample_classes_overlap(active):
                return False
            operation = "DELETE FROM imagescan_samples" if delete else "UPDATE imagescan_samples SET active = 0"
            # Keep the original contents recoverable until SQLite confirms the delete
            pending = None
            try:
                with self._db.transaction() as connection:
                    self._discard_model_row(connection, guild_id)
                    result = connection.execute(
                        f"{operation} WHERE guild_id = ? AND sample_id = ?",
                        (str(guild_id), sample_id),
                    )
                    if result.rowcount and file_path is not None and file_path.exists():
                        # Move outside guild exports until the database commits.
                        target = self._pending_removal(sample_id)
                        if target.exists():
                            raise FileExistsError(target)
                        pending = file_path.rename(target)
            except BaseException:
                if pending is not None:
                    pending.rename(file_path)
                raise
            self._models.pop(guild_id, None)
            if pending is not None:
                try:
                    pending.unlink()
                except OSError as error:
                    raise SampleCleanupPending from error
            return True

    def export_rows(self, guild_id: int) -> list[dict[str, Any]]:
        with self._db.connection() as connection:
            events = connection.execute(
                """
                SELECT *
                FROM imagescan_events
                WHERE guild_id = ?
                ORDER BY created_at ASC
                """,
                (str(guild_id),),
            ).fetchall()
            files = connection.execute(
                """
                SELECT *
                FROM imagescan_files
                WHERE event_id IN (
                    SELECT event_id FROM imagescan_events WHERE guild_id = ?
                )
                ORDER BY event_id ASC, file_index ASC
                """,
                (str(guild_id),),
            ).fetchall()
        files_by_event: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in files:
            files_by_event[str(row["event_id"])].append(dict(row))
        rows: list[dict[str, Any]] = []
        for row in events:
            item = dict(row)
            item["files"] = files_by_event.get(str(row["event_id"]), [])
            rows.append(item)
        return rows

    def export_samples(self, guild_id: int) -> list[dict[str, Any]]:
        return self.rows(guild_id, include_inactive=True)

    def export_guild_snapshot(
        self, guild_id: int, destination: Path
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Create a fresh, standalone database containing only one guild's data."""
        if destination.exists():
            raise ValueError("Image scan snapshot destination already exists")
        with self._db.connection() as source, closing(sqlite3.connect(destination)) as target:
            apply_migrations(target, MIGRATIONS, label="imagescan export")
            source.execute("BEGIN")
            with target:
                for table in (
                    "imagescan_events",
                    "imagescan_files",
                    "imagescan_samples",
                    "imagescan_model_state",
                    "imagescan_profile",
                ):
                    predicate = (
                        "event_id IN (SELECT event_id FROM imagescan_events WHERE guild_id = ?)"
                        if table == "imagescan_files"
                        else "guild_id = ?"
                    )
                    cursor = source.execute(
                        f"SELECT * FROM {table} WHERE {predicate}", (str(guild_id),)
                    )
                    columns = ", ".join(f'"{column[0]}"' for column in cursor.description)
                    placeholders = ", ".join("?" for _ in cursor.description)
                    target.executemany(
                        f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", cursor
                    )
        snapshot = ImageScanStore(destination, self.files_path)
        rows = snapshot.export_rows(guild_id)
        samples = snapshot.export_samples(guild_id)
        # Keep the exported database readable without a separate WAL file.
        with closing(sqlite3.connect(destination)) as connection:
            connection.execute("PRAGMA journal_mode = DELETE")
        return rows, samples
