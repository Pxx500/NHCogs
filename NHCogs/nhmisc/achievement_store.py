from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from NHCogs.messages import message as discord_text
from NHCogs.storage import SQLiteConnectionManager, SQLiteStore

from .achievements_schema import initialize_achievements_schema

STARGATE_COMPLETED_KEY = "stargate_completed"
SYSTEM_ACHIEVEMENT_KEYS = frozenset((STARGATE_COMPLETED_KEY, "solo_gater"))


class AchievementKind(str, Enum):
    BOOLEAN = "boolean"
    REPEATABLE = "repeatable"


@dataclass(frozen=True, slots=True)
class AchievementDefinition:
    key: str
    display_name: str
    kind: AchievementKind
    role_id: int | None = None
    grantable: bool = True
    revocable: bool = True
    display_order: int = 0

    @property
    def public_id(self) -> str:
        """A copyable ID independent of the display name, order and role binding."""
        return "#" + hashlib.sha256(self.key.encode("utf-8")).hexdigest()[:8].upper()


@dataclass(frozen=True, slots=True)
class AchievementDeletionPreview:
    definition: AchievementDefinition
    award_count: int


@dataclass(frozen=True, slots=True)
class RoleBindingResult:
    definition: AchievementDefinition
    imported_count: int


@dataclass(frozen=True, slots=True)
class DiscordSnapshotResult:
    changed_users: int
    gate_users_changed: int
    boolean_grants: int
    boolean_revocations: int


@dataclass(frozen=True, slots=True)
class AchievementAward:
    award_id: int
    guild_id: int
    user_id: int
    achievement_key: str
    ordinal: int | None
    awarded_at: str
    source_channel_id: int | None
    source_message_id: int | None


@dataclass(frozen=True, slots=True)
class AwardResult:
    created: bool
    award: AchievementAward


@dataclass(frozen=True, slots=True)
class GateRevokeResult:
    removed: AchievementAward
    remaining: tuple[AchievementAward, ...]
    ordinal_changes: tuple[tuple[int, int, int], ...]


@dataclass(frozen=True, slots=True)
class StargateProof:
    ordinal: int
    source_channel_id: int
    source_message_id: int


@dataclass(frozen=True, slots=True)
class StargateProofAssignment:
    user_id: int
    proof: StargateProof


@dataclass(frozen=True, slots=True)
class HistoricalAchievementTotal:
    definition: AchievementDefinition
    before: int
    requested: int
    highest_ordinal: int

    @property
    def after(self) -> int:
        return max(self.before, self.requested)


@dataclass(frozen=True, slots=True)
class HistoricalGateRestore:
    before: int
    after: int
    proofs: tuple[StargateProof, ...]
    missing_proofs: tuple[StargateProof, ...]
    awards: tuple[AchievementAward, ...]
    totals: tuple[HistoricalAchievementTotal, ...]


class GateProofConflict(RuntimeError):
    """A selected Gate can no longer accept the requested proof."""


@dataclass(frozen=True, slots=True)
class AchievementProfile:
    stargate_count: int
    stargate_proofs: tuple[StargateProof, ...]
    award_counts: Mapping[str, int]


def record_achievement(
    connection: sqlite3.Connection,
    guild_id: int,
    user_id: int,
    key: str,
    now: str,
    *,
    channel_id: int | None,
    message_id: int | None,
    gate_operation_id: int | None = None,
) -> tuple[int, bool]:
    """Record one award per source under the caller's write transaction."""
    existing_id, highest = connection.execute(
        """
        SELECT MAX(CASE WHEN source_message_id IS ? THEN award_id END),
               MAX(COALESCE(ordinal, 1))
        FROM achievement_awards
        WHERE guild_id = ? AND user_id = ? AND achievement_key = ?
            AND state IN ('pending', 'active')
        """,
        (message_id, guild_id, user_id, key),
    ).fetchone()
    if existing_id is not None:
        return existing_id, False

    # The first award uses the unique role-holder slot. Repeats start at 2.
    ordinal = highest + 1 if highest is not None else None
    cursor = connection.execute(
        """
        INSERT INTO achievement_awards (
            guild_id, user_id, achievement_key, ordinal, awarded_at,
            source_channel_id, source_message_id, gate_operation_id, state
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (guild_id, user_id, key, ordinal, now, channel_id, message_id, gate_operation_id,
         "pending" if gate_operation_id is not None else "active"),
    )
    return int(cursor.lastrowid), True


class AchievementStore(SQLiteStore):
    """Durable achievement history shared by every achievement workflow."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._db = SQLiteConnectionManager(self._path, timeout=30)
        self._lock = asyncio.Lock()

    async def initialize(self) -> None:
        async with self._lock:
            await asyncio.to_thread(self._initialize_sync)

    async def backup_database(self) -> bytes:
        async with self._lock:
            return await asyncio.to_thread(self._backup_database_sync)

    async def grant_boolean(
        self,
        guild_id: int,
        user_id: int,
        achievement_key: str,
        *,
        source_channel_id: int | None = None,
        source_message_id: int | None = None,
    ) -> AwardResult:
        async with self._lock:
            return await asyncio.to_thread(
                self._grant_boolean_sync,
                guild_id,
                user_id,
                achievement_key,
                source_channel_id,
                source_message_id,
            )

    async def grant_stargate(
        self,
        guild_id: int,
        user_id: int,
        *,
        source_channel_id: int | None = None,
        source_message_id: int | None = None,
    ) -> AwardResult:
        async with self._lock:
            return await asyncio.to_thread(
                self._grant_stargate_sync,
                guild_id,
                user_id,
                source_channel_id,
                source_message_id,
            )

    async def attach_stargate_proofs(
        self,
        guild_id: int,
        assignments: Mapping[int, int],
        *,
        source_channel_id: int,
        source_message_id: int,
    ) -> tuple[StargateProof, ...]:
        async with self._lock:
            return await asyncio.to_thread(
                self._attach_stargate_proofs_sync,
                guild_id,
                tuple(
                    (
                        user_id,
                        ordinal,
                        source_channel_id,
                        source_message_id,
                        None,
                        None,
                    )
                    for user_id, ordinal in assignments.items()
                ),
            )

    async def attach_stargate_proof_links(
        self,
        guild_id: int,
        user_id: int,
        proofs: tuple[StargateProof, ...],
    ) -> tuple[StargateProof, ...]:
        async with self._lock:
            return await asyncio.to_thread(
                self._attach_stargate_proofs_sync,
                guild_id,
                tuple(
                    (
                        user_id,
                        proof.ordinal,
                        proof.source_channel_id,
                        proof.source_message_id,
                        None,
                        None,
                    )
                    for proof in proofs
                ),
            )

    async def replace_stargate_proof_links(
        self,
        guild_id: int,
        user_id: int,
        proofs: tuple[StargateProof, ...],
        *,
        expected_proofs: Mapping[int, StargateProof | None],
    ) -> tuple[StargateProof, ...]:
        if set(expected_proofs) != {proof.ordinal for proof in proofs}:
            raise GateProofConflict(discord_text('nhmisc_achievements.achievement_store.reviewed_gate_proofs_do_not_match_the'))
        replacements = []
        for proof in proofs:
            expected = expected_proofs[proof.ordinal]
            replacements.append(
                (
                    user_id,
                    proof.ordinal,
                    proof.source_channel_id,
                    proof.source_message_id,
                    expected.source_channel_id if expected is not None else None,
                    expected.source_message_id if expected is not None else None,
                )
            )
        async with self._lock:
            return await asyncio.to_thread(
                self._attach_stargate_proofs_sync,
                guild_id,
                tuple(replacements),
            )

    async def apply_stargate_proof_batch(
        self,
        guild_id: int,
        assignments: tuple[StargateProofAssignment, ...],
        *,
        expected_proofs: Mapping[tuple[int, int], StargateProof | None],
        replace_existing: bool,
    ) -> tuple[StargateProof, ...]:
        assignment_keys = tuple(
            (assignment.user_id, assignment.proof.ordinal)
            for assignment in assignments
        )
        if len(set(assignment_keys)) != len(assignment_keys):
            raise GateProofConflict(discord_text('nhmisc_achievements.achievement_store.a_gate_proof_was_assigned_more_than'))
        if set(expected_proofs) != set(assignment_keys):
            raise GateProofConflict(discord_text('nhmisc_achievements.achievement_store.reviewed_gate_proofs_do_not_match_the_2'))

        replacements = []
        for assignment in assignments:
            key = (assignment.user_id, assignment.proof.ordinal)
            expected = expected_proofs[key]
            if expected is not None and expected.ordinal != assignment.proof.ordinal:
                raise GateProofConflict(discord_text('nhmisc_achievements.achievement_store.reviewed_gate_proof_ordinal_does_not_match'))
            target = (
                assignment.proof
                if replace_existing or expected is None
                else expected
            )
            replacements.append(
                (
                    assignment.user_id,
                    target.ordinal,
                    target.source_channel_id,
                    target.source_message_id,
                    expected.source_channel_id if expected is not None else None,
                    expected.source_message_id if expected is not None else None,
                )
            )

        async with self._lock:
            return await asyncio.to_thread(
                self._attach_stargate_proofs_sync,
                guild_id,
                tuple(replacements),
            )

    async def review_gate_restore(
        self, guild_id: int, user_id: int, proofs: tuple[StargateProof, ...], tier_limit: int,
        *, totals: Mapping[AchievementDefinition, int] | None = None,
    ) -> HistoricalGateRestore:
        async with self._lock:
            return await asyncio.to_thread(
                self._historical_gates_sync, guild_id, user_id, proofs, tier_limit, dict(totals or {}), None
            )

    async def apply_gate_restore(
        self, guild_id: int, user_id: int, review: HistoricalGateRestore, tier_limit: int,
    ) -> None:
        async with self._lock:
            await asyncio.to_thread(
                self._historical_gates_sync, guild_id, user_id, review.proofs, tier_limit,
                {total.definition: total.requested for total in review.totals}, review,
            )

    def _historical_achievement_total(
        self, connection: sqlite3.Connection, guild_id: int, user_id: int,
        definition: AchievementDefinition, requested: int,
    ) -> HistoricalAchievementTotal:
        row = connection.execute(
            """SELECT d.*, COUNT(a.award_id) AS quantity,
                      MAX(CASE WHEN a.state = 'pending' THEN 1 ELSE 0 END) AS pending,
                      MAX(COALESCE(a.ordinal, 1)) FILTER (WHERE a.award_id IS NOT NULL) AS highest
               FROM achievement_definitions d
               LEFT JOIN achievement_awards a
                 ON a.guild_id = d.guild_id AND a.achievement_key = d.achievement_key
                 AND a.user_id = ? AND a.state IN ('active', 'pending')
               WHERE d.guild_id = ? AND d.achievement_key = ?
               GROUP BY d.guild_id, d.achievement_key""",
            (user_id, guild_id, definition.key),
        ).fetchone()
        if (
            row is None or self._definition_from_row(row) != definition
            or not definition.grantable or definition.kind != AchievementKind.BOOLEAN
        ):
            raise GateProofConflict(discord_text('nhmisc_achievements.achievement_configuration_changed_start_again'))
        if row["pending"]:
            raise GateProofConflict(discord_text('nhmisc_achievements.achievement_store.a_gate_increment_is_pending'))
        return HistoricalAchievementTotal(definition, row["quantity"], requested, row["highest"] or 0)

    def _historical_gates_sync(
        self, guild_id: int, user_id: int, proofs: tuple[StargateProof, ...],
        tier_limit: int, totals: Mapping[AchievementDefinition, int], expected: HistoricalGateRestore | None,
    ) -> HistoricalGateRestore:
        with self._connection() as connection:
            if expected is not None:
                connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """SELECT * FROM achievement_awards WHERE guild_id = ? AND user_id = ?
                   AND achievement_key = ? AND state IN ('active', 'pending') ORDER BY ordinal""",
                (guild_id, user_id, STARGATE_COMPLETED_KEY),
            ).fetchall()
            if any(row["state"] == "pending" for row in rows):
                raise GateProofConflict(discord_text('nhmisc_achievements.achievement_store.a_gate_increment_is_pending'))
            awards = tuple(self._award_from_row(row) for row in rows)
            before = len(awards)
            if [award.ordinal for award in awards] != list(range(1, before + 1)):
                raise GateProofConflict(discord_text('nhmisc_achievements.achievement_store.existing_gate_numbering_has_gaps'))
            if not proofs or any(not 1 <= proof.ordinal <= tier_limit for proof in proofs):
                raise GateProofConflict(discord_text('nhmisc_achievements.achievement_store.gate_outside_the_configured_tiers'))
            after = max(before, *(proof.ordinal for proof in proofs))
            if after > tier_limit:
                raise GateProofConflict(discord_text('nhmisc_achievements.achievement_store.existing_count_exceeds_the_configured_tiers'))
            by_source = {a.source_message_id: a.ordinal for a in awards if a.source_message_id}
            missing = []
            for proof in proofs:
                if by_source.setdefault(proof.source_message_id, proof.ordinal) != proof.ordinal:
                    raise GateProofConflict(discord_text('nhmisc_achievements.achievement_store.same_proof_used_for_different_gates'))
                award = awards[proof.ordinal - 1] if proof.ordinal <= before else None
                if award is None or award.source_message_id is None:
                    missing.append(proof)
                elif (award.source_channel_id, award.source_message_id) != (
                    proof.source_channel_id, proof.source_message_id
                ):
                    raise GateProofConflict(discord_text('nhmisc_achievements.achievement_store.gate_already_has_another_proof', ordinal=proof.ordinal))
            reviewed_totals = tuple(
                self._historical_achievement_total(connection, guild_id, user_id, definition, requested)
                for definition, requested in totals.items()
            )
            result = HistoricalGateRestore(before, after, proofs, tuple(missing), awards, reviewed_totals)
            if expected is None:
                return result
            if result != expected:
                raise GateProofConflict(discord_text('nhmisc_achievements.achievement_store.gate_history_changed_since_review'))
            now = datetime.now(timezone.utc).isoformat()
            connection.executemany(
                """INSERT INTO achievement_awards
                   (guild_id, user_id, achievement_key, ordinal, awarded_at, state)
                   VALUES (?, ?, ?, ?, ?, 'active')""",
                [(guild_id, user_id, STARGATE_COMPLETED_KEY, n, now) for n in range(before + 1, after + 1)],
            )
            connection.executemany(
                """UPDATE achievement_awards SET source_channel_id = ?, source_message_id = ?
                   WHERE guild_id = ? AND user_id = ? AND achievement_key = ? AND ordinal = ?
                   AND state = 'active'""",
                [(p.source_channel_id, p.source_message_id, guild_id, user_id,
                  STARGATE_COMPLETED_KEY, p.ordinal) for p in missing],
            )
            # Imported totals have no individual proof. Preserve existing awards and their sources.
            for total in reviewed_totals:
                first = total.highest_ordinal + 1
                missing_count = total.after - total.before
                connection.executemany(
                    """INSERT INTO achievement_awards
                       (guild_id, user_id, achievement_key, ordinal, awarded_at, state)
                       VALUES (?, ?, ?, ?, ?, 'active')""",
                    (
                        (guild_id, user_id, total.definition.key, None if ordinal == 1 else ordinal, now)
                        for ordinal in range(first, first + missing_count)
                    ),
                )
            connection.commit()
            return result

    async def missing_stargate_proofs(
        self,
        guild_id: int,
        user_ids: tuple[int, ...],
    ) -> dict[int, tuple[int, ...]]:
        async with self._lock:
            return await asyncio.to_thread(
                self._missing_stargate_proofs_sync,
                guild_id,
                tuple(dict.fromkeys(user_ids)),
            )

    async def list_missing_stargate_proofs(
        self,
        guild_id: int,
    ) -> dict[int, tuple[int, ...]]:
        async with self._lock:
            return await asyncio.to_thread(
                self._list_missing_stargate_proofs_sync,
                guild_id,
            )

    async def get_active_stargates(
        self, guild_id: int, user_id: int
    ) -> tuple[AchievementAward, ...]:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_active_stargates_sync,
                guild_id,
                user_id,
            )

    async def revoke_stargate(
        self,
        guild_id: int,
        user_id: int,
        *,
        expected_awards: tuple[AchievementAward, ...],
        selected_award_id: int,
        compact: bool,
    ) -> GateRevokeResult | None:
        async with self._lock:
            return await asyncio.to_thread(
                self._revoke_stargate_sync,
                guild_id,
                user_id,
                expected_awards,
                selected_award_id,
                compact,
            )

    async def import_gate_progress(
        self, guild_id: int, user_id: int, completed_count: int
    ) -> None:
        async with self._lock:
            await asyncio.to_thread(
                self._import_gate_progress_sync,
                guild_id,
                user_id,
                completed_count,
            )

    async def get_profile(
        self, guild_id: int, user_id: int
    ) -> AchievementProfile:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_profile_sync,
                guild_id,
                user_id,
            )

    async def shared_boolean_keys(
        self, guild_id: int, user_ids: tuple[int, ...]
    ) -> tuple[str, ...]:
        if not user_ids:
            return ()
        async with self._lock:
            return await asyncio.to_thread(
                self._shared_boolean_keys_sync,
                guild_id,
                user_ids,
            )

    async def revoke_booleans(
        self,
        guild_id: int,
        user_ids: tuple[int, ...],
        achievement_keys: tuple[str, ...],
        *,
        source_message_id: int | None = None,
    ) -> int:
        if not user_ids or not achievement_keys:
            return 0
        async with self._lock:
            return await asyncio.to_thread(
                self._revoke_booleans_sync,
                guild_id,
                user_ids,
                achievement_keys,
                source_message_id=source_message_id,
            )

    async def is_bootstrapped(self, guild_id: int) -> bool:
        async with self._lock:
            return await asyncio.to_thread(self._is_bootstrapped_sync, guild_id)

    async def mark_bootstrapped(self, guild_id: int) -> None:
        async with self._lock:
            await asyncio.to_thread(self._mark_bootstrapped_sync, guild_id)

    async def bootstrap_guild(
        self,
        guild_id: int,
        *,
        gate_tiers: Mapping[int, int],
        boolean_definitions: tuple[AchievementDefinition, ...],
        boolean_users: Mapping[str, tuple[int, ...]],
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._bootstrap_guild_sync,
                guild_id,
                dict(gate_tiers),
                boolean_definitions,
                dict(boolean_users),
            )

    async def list_definitions(
        self, guild_id: int
    ) -> tuple[AchievementDefinition, ...]:
        async with self._lock:
            return await asyncio.to_thread(self._list_definitions_sync, guild_id)

    async def unbind_role(
        self, guild_id: int, role_id: int
    ) -> AchievementDefinition:
        async with self._lock:
            return await asyncio.to_thread(
                self._unbind_role_sync,
                guild_id,
                role_id,
            )

    async def create_boolean_definition(
        self, guild_id: int, display_name: str
    ) -> AchievementDefinition:
        async with self._lock:
            return await asyncio.to_thread(
                self._create_boolean_definition_sync,
                guild_id,
                display_name,
            )

    async def rename_definition(
        self,
        guild_id: int,
        achievement_key: str,
        display_name: str,
    ) -> AchievementDefinition:
        async with self._lock:
            return await asyncio.to_thread(
                self._rename_definition_sync,
                guild_id,
                achievement_key,
                display_name,
            )

    async def prepare_definition_deletion(
        self,
        guild_id: int,
        achievement_key: str,
    ) -> AchievementDeletionPreview:
        async with self._lock:
            return await asyncio.to_thread(
                self._prepare_definition_deletion_sync,
                guild_id,
                achievement_key,
            )

    async def delete_definition(
        self,
        guild_id: int,
        achievement_key: str,
        *,
        expected_award_count: int,
    ) -> AchievementDeletionPreview:
        async with self._lock:
            return await asyncio.to_thread(
                self._delete_definition_sync,
                guild_id,
                achievement_key,
                expected_award_count,
            )

    async def bind_role(
        self,
        guild_id: int,
        achievement_key: str,
        *,
        role_id: int,
        user_ids: tuple[int, ...],
    ) -> RoleBindingResult:
        async with self._lock:
            return await asyncio.to_thread(
                self._bind_role_sync,
                guild_id,
                achievement_key,
                role_id,
                user_ids,
            )

    async def replace_role(
        self,
        guild_id: int,
        *,
        achievement_key: str,
        old_role_id: int,
        new_role_id: int,
        user_ids: tuple[int, ...],
    ) -> RoleBindingResult:
        async with self._lock:
            return await asyncio.to_thread(
                self._replace_role_sync,
                guild_id,
                achievement_key,
                old_role_id,
                new_role_id,
                user_ids,
            )

    async def apply_discord_snapshot(
        self,
        guild_id: int,
        *,
        gate_tiers: Mapping[int, int],
        boolean_users: Mapping[str, tuple[int, ...]],
    ) -> DiscordSnapshotResult:
        async with self._lock:
            return await asyncio.to_thread(
                self._apply_discord_snapshot_sync,
                guild_id,
                dict(gate_tiers),
                dict(boolean_users),
            )

    async def get_gate_projection(self, guild_id: int, user_id: int) -> int:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_gate_projection_sync,
                guild_id,
                user_id,
            )

    async def list_gate_projections(self, guild_id: int) -> dict[int, int]:
        async with self._lock:
            return await asyncio.to_thread(
                self._list_gate_projections_sync,
                guild_id,
            )

    async def active_users_for_boolean(
        self, guild_id: int, achievement_key: str
    ) -> tuple[int, ...]:
        async with self._lock:
            return await asyncio.to_thread(
                self._active_users_for_boolean_sync,
                guild_id,
                achievement_key,
            )

    async def projected_users_for_boolean(
        self, guild_id: int, achievement_key: str
    ) -> tuple[int, ...]:
        async with self._lock:
            return await asyncio.to_thread(
                self._projected_users_for_boolean_sync,
                guild_id,
                achievement_key,
            )

    async def projected_role_ids(self, guild_id: int, user_id: int) -> set[int]:
        """Include roles reserved by unfinished Gate increments, just like role reconciliation."""
        async with self._lock:
            return await asyncio.to_thread(self._projected_role_ids_sync, guild_id, user_id)

    async def delete_user_everywhere(self, user_id: int) -> None:
        async with self._lock:
            await asyncio.to_thread(self._delete_user_everywhere_sync, user_id)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with self._db.connection() as connection:
            yield connection

    def _backup_database_sync(self) -> bytes:
        with TemporaryDirectory() as directory:
            backup_path = Path(directory) / "achievements.sqlite"
            with self._connection() as source, closing(sqlite3.connect(backup_path)) as destination:
                source.backup(destination)
            return backup_path.read_bytes()

    def _initialize_sync(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as connection:
            initialize_achievements_schema(connection)

    def _grant_boolean_sync(
        self,
        guild_id: int,
        user_id: int,
        achievement_key: str,
        source_channel_id: int | None,
        source_message_id: int | None,
    ) -> AwardResult:
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            definition = connection.execute(
                """
                SELECT kind, grantable
                FROM achievement_definitions
                WHERE guild_id = ? AND achievement_key = ?
                """,
                (guild_id, achievement_key),
            ).fetchone()
            if definition is None:
                connection.rollback()
                raise LookupError(discord_text('nhmisc_achievements.achievement_store.achievement_does_not_exist'))
            if definition["kind"] != AchievementKind.BOOLEAN.value:
                connection.rollback()
                raise ValueError(discord_text('nhmisc_achievements.achievement_store.only_boolean_achievements_can_be_granted'))
            if not bool(definition["grantable"]):
                connection.rollback()
                raise ValueError(discord_text('nhmisc_achievements.achievement_store.achievement_cannot_be_granted_directly'))
            award_id, created = record_achievement(
                connection, guild_id, user_id, achievement_key, now,
                channel_id=source_channel_id, message_id=source_message_id,
            )
            row = connection.execute(
                "SELECT * FROM achievement_awards WHERE award_id = ?", (award_id,)
            ).fetchone()
            connection.commit()
        return AwardResult(created, self._award_from_row(row))

    def _grant_stargate_sync(
        self,
        guild_id: int,
        user_id: int,
        source_channel_id: int | None,
        source_message_id: int | None,
    ) -> AwardResult:
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT ordinal
                FROM achievement_awards
                WHERE guild_id = ? AND user_id = ?
                    AND achievement_key = ?
                    AND state IN ('pending', 'active')
                """,
                (guild_id, user_id, STARGATE_COMPLETED_KEY),
            ).fetchall()
            occupied_ordinals = {int(row["ordinal"]) for row in rows}
            next_ordinal = 1
            while next_ordinal in occupied_ordinals:
                next_ordinal += 1
            cursor = connection.execute(
                """
                INSERT INTO achievement_awards (
                    guild_id, user_id, achievement_key, ordinal, awarded_at,
                    source_channel_id, source_message_id, state
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'active')
                """,
                (
                    guild_id,
                    user_id,
                    STARGATE_COMPLETED_KEY,
                    next_ordinal,
                    now,
                    source_channel_id,
                    source_message_id,
                ),
            )
            row = connection.execute(
                "SELECT * FROM achievement_awards WHERE award_id = ?",
                (cursor.lastrowid,),
            ).fetchone()
            connection.commit()
        return AwardResult(True, self._award_from_row(row))

    def _attach_stargate_proofs_sync(
        self,
        guild_id: int,
        assignments: tuple[
            tuple[int, int, int, int, int | None, int | None], ...
        ],
    ) -> tuple[StargateProof, ...]:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows: list[tuple[sqlite3.Row, int, int]] = []
            for (
                user_id,
                ordinal,
                source_channel_id,
                source_message_id,
                expected_channel_id,
                expected_message_id,
            ) in assignments:
                row = connection.execute(
                    """
                    SELECT award_id, ordinal, source_channel_id, source_message_id
                    FROM achievement_awards
                    WHERE guild_id = ? AND user_id = ?
                        AND achievement_key = ? AND ordinal = ?
                        AND state = 'active'
                    """,
                    (guild_id, user_id, STARGATE_COMPLETED_KEY, ordinal),
                ).fetchone()
                if (
                    row is None
                    or row["source_channel_id"] != expected_channel_id
                    or row["source_message_id"] != expected_message_id
                ):
                    raise GateProofConflict(
                        discord_text(
                            'nhmisc_achievements.achievement_store.gate_for_user_cannot_accept_a_proof',
                            ordinal=ordinal,
                            user_id=user_id,
                        )
                    )
                rows.append((row, source_channel_id, source_message_id))
            for row, source_channel_id, source_message_id in rows:
                connection.execute(
                    """
                    UPDATE achievement_awards
                    SET source_channel_id = ?, source_message_id = ?
                    WHERE award_id = ?
                    """,
                    (source_channel_id, source_message_id, row["award_id"]),
                )
            connection.commit()
        return tuple(
            StargateProof(
                ordinal=int(row["ordinal"]),
                source_channel_id=source_channel_id,
                source_message_id=source_message_id,
            )
            for row, source_channel_id, source_message_id in rows
        )

    def _missing_stargate_proofs_sync(
        self,
        guild_id: int,
        user_ids: tuple[int, ...],
    ) -> dict[int, tuple[int, ...]]:
        missing: dict[int, list[int]] = {user_id: [] for user_id in user_ids}
        if not user_ids:
            return {}
        placeholders = ", ".join("?" for _ in user_ids)
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT user_id, ordinal
                FROM achievement_awards
                WHERE guild_id = ? AND achievement_key = ?
                    AND user_id IN ({placeholders})
                    AND ordinal IS NOT NULL AND state = 'active'
                    AND source_channel_id IS NULL
                    AND source_message_id IS NULL
                ORDER BY user_id, ordinal
                """,  # noqa: S608 - placeholders are generated, never user-provided
                (guild_id, STARGATE_COMPLETED_KEY, *user_ids),
            ).fetchall()
        for row in rows:
            missing[int(row["user_id"])].append(int(row["ordinal"]))
        return {
            user_id: tuple(ordinals) for user_id, ordinals in missing.items()
        }

    def _list_missing_stargate_proofs_sync(
        self,
        guild_id: int,
    ) -> dict[int, tuple[int, ...]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT user_id, ordinal
                FROM achievement_awards
                WHERE guild_id = ? AND achievement_key = ?
                    AND ordinal IS NOT NULL AND state = 'active'
                    AND source_channel_id IS NULL
                    AND source_message_id IS NULL
                ORDER BY user_id, ordinal
                """,
                (guild_id, STARGATE_COMPLETED_KEY),
            ).fetchall()
        missing: dict[int, list[int]] = {}
        for row in rows:
            missing.setdefault(int(row["user_id"]), []).append(int(row["ordinal"]))
        return {
            user_id: tuple(ordinals) for user_id, ordinals in missing.items()
        }

    def _get_active_stargates_sync(
        self, guild_id: int, user_id: int
    ) -> tuple[AchievementAward, ...]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT *
                FROM achievement_awards
                WHERE guild_id = ? AND user_id = ?
                    AND achievement_key = ?
                    AND ordinal IS NOT NULL
                    AND state = 'active'
                ORDER BY ordinal, award_id
                """,
                (guild_id, user_id, STARGATE_COMPLETED_KEY),
            ).fetchall()
        return tuple(self._award_from_row(row) for row in rows)

    def _revoke_stargate_sync(
        self,
        guild_id: int,
        user_id: int,
        expected_awards: tuple[AchievementAward, ...],
        selected_award_id: int,
        compact: bool,
    ) -> GateRevokeResult | None:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            pending_increment = connection.execute(
                """
                SELECT 1
                FROM achievement_awards
                WHERE guild_id = ? AND user_id = ?
                    AND achievement_key = ?
                    AND ordinal IS NOT NULL
                    AND state = 'pending'
                LIMIT 1
                """,
                (guild_id, user_id, STARGATE_COMPLETED_KEY),
            ).fetchone()
            if pending_increment is not None:
                connection.rollback()
                return None
            rows = connection.execute(
                """
                SELECT *
                FROM achievement_awards
                WHERE guild_id = ? AND user_id = ?
                    AND achievement_key = ?
                    AND ordinal IS NOT NULL
                    AND state = 'active'
                ORDER BY ordinal, award_id
                """,
                (guild_id, user_id, STARGATE_COMPLETED_KEY),
            ).fetchall()
            current_awards = tuple(self._award_from_row(row) for row in rows)
            if current_awards != expected_awards:
                connection.rollback()
                return None
            selected = next(
                (
                    award
                    for award in current_awards
                    if award.award_id == selected_award_id
                ),
                None,
            )
            if selected is None:
                connection.rollback()
                return None
            cursor = connection.execute(
                "DELETE FROM achievement_awards WHERE award_id = ? AND state = 'active'",
                (selected_award_id,),
            )
            if cursor.rowcount != 1:
                connection.rollback()
                return None
            survivors = tuple(
                award for award in current_awards if award.award_id != selected_award_id
            )
            ordinal_changes_list = []
            if compact:
                for new_ordinal, award in enumerate(survivors, start=1):
                    if award.ordinal is None:
                        raise RuntimeError("Stored Stargate ordinal is missing")
                    if award.ordinal != new_ordinal:
                        ordinal_changes_list.append(
                            (award.award_id, award.ordinal, new_ordinal)
                        )
            ordinal_changes = tuple(ordinal_changes_list)
            for award_id, _old_ordinal, _new_ordinal in ordinal_changes:
                connection.execute(
                    "UPDATE achievement_awards SET ordinal = ? WHERE award_id = ?",
                    (-award_id, award_id),
                )
            for award_id, _old_ordinal, new_ordinal in ordinal_changes:
                connection.execute(
                    "UPDATE achievement_awards SET ordinal = ? WHERE award_id = ?",
                    (new_ordinal, award_id),
                )
            remaining_rows = connection.execute(
                """
                SELECT *
                FROM achievement_awards
                WHERE guild_id = ? AND user_id = ?
                    AND achievement_key = ?
                    AND ordinal IS NOT NULL
                    AND state = 'active'
                ORDER BY ordinal, award_id
                """,
                (guild_id, user_id, STARGATE_COMPLETED_KEY),
            ).fetchall()
            connection.commit()
        return GateRevokeResult(
            selected,
            tuple(self._award_from_row(row) for row in remaining_rows),
            ordinal_changes,
        )

    def _import_gate_progress_sync(
        self, guild_id: int, user_id: int, completed_count: int
    ) -> None:
        if completed_count < 0:
            raise ValueError("completed_count cannot be negative")
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for ordinal in range(1, completed_count + 1):
                connection.execute(
                    """
                    INSERT OR IGNORE INTO achievement_awards (
                        guild_id, user_id, achievement_key, ordinal,
                        awarded_at, state
                    ) VALUES (?, ?, ?, ?, ?, 'active')
                    """,
                    (
                        guild_id,
                        user_id,
                        STARGATE_COMPLETED_KEY,
                        ordinal,
                        now,
                    ),
                )
            connection.commit()

    def _get_profile_sync(
        self, guild_id: int, user_id: int
    ) -> AchievementProfile:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT achievement_key, ordinal, source_channel_id, source_message_id,
                    COUNT(*) AS award_count
                FROM achievement_awards
                WHERE guild_id = ? AND user_id = ? AND state = 'active'
                GROUP BY achievement_key, CASE WHEN achievement_key = ? THEN ordinal END
                ORDER BY MIN(award_id)
                """,
                (guild_id, user_id, STARGATE_COMPLETED_KEY),
            ).fetchall()
        gates = [
            row
            for row in rows
            if row["achievement_key"] == STARGATE_COMPLETED_KEY
            and row["ordinal"] is not None
        ]
        proofs = tuple(
            StargateProof(
                int(row["ordinal"]),
                int(row["source_channel_id"]),
                int(row["source_message_id"]),
            )
            for row in gates
            if row["source_channel_id"] is not None
            and row["source_message_id"] is not None
        )
        counts = {
            str(row["achievement_key"]): int(row["award_count"])
            for row in rows
            if row["achievement_key"] != STARGATE_COMPLETED_KEY
        }
        return AchievementProfile(len(gates), proofs, counts)

    def _shared_boolean_keys_sync(
        self, guild_id: int, user_ids: tuple[int, ...]
    ) -> tuple[str, ...]:
        placeholders = ", ".join("?" for _ in user_ids)
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT achievement_key
                FROM achievement_awards
                WHERE guild_id = ? AND user_id IN ({placeholders})
                    AND achievement_key != 'stargate_completed' AND state = 'active'
                GROUP BY achievement_key
                HAVING COUNT(DISTINCT user_id) = ?
                ORDER BY MIN(award_id)
                """,  # noqa: S608 - placeholders are generated, not user input
                (guild_id, *user_ids, len(set(user_ids))),
            ).fetchall()
        return tuple(str(row["achievement_key"]) for row in rows)

    def _revoke_booleans_sync(
        self,
        guild_id: int,
        user_ids: tuple[int, ...],
        achievement_keys: tuple[str, ...],
        *,
        source_message_id: int | None = None,
    ) -> int:
        user_placeholders = ", ".join("?" for _ in user_ids)
        key_placeholders = ", ".join("?" for _ in achievement_keys)
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                f"""
                UPDATE achievement_awards
                SET state = 'revoked', revoked_at = ?
                WHERE award_id IN (
                    SELECT MAX(award_id) FROM achievement_awards
                    WHERE guild_id = ? AND user_id IN ({user_placeholders})
                        AND achievement_key IN ({key_placeholders})
                        AND achievement_key != 'stargate_completed' AND state = 'active'
                        AND (? IS NULL OR source_message_id = ?)
                    GROUP BY user_id, achievement_key
                )
                """,  # noqa: S608 - placeholders are generated, not user input
                (now, guild_id, *user_ids, *achievement_keys, source_message_id, source_message_id),
            )
            connection.commit()
        return int(cursor.rowcount)

    def _is_bootstrapped_sync(self, guild_id: int) -> bool:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT 1 FROM achievement_bootstrap WHERE guild_id = ?",
                (guild_id,),
            ).fetchone()
        return row is not None

    def _mark_bootstrapped_sync(self, guild_id: int) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute(
                """
                INSERT INTO achievement_bootstrap (guild_id, completed_at)
                VALUES (?, ?)
                ON CONFLICT (guild_id) DO NOTHING
                """,
                (guild_id, now),
            )
            connection.commit()

    def _bootstrap_guild_sync(
        self,
        guild_id: int,
        gate_tiers: dict[int, int],
        boolean_definitions: tuple[AchievementDefinition, ...],
        boolean_users: dict[str, tuple[int, ...]],
    ) -> bool:
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "SELECT 1 FROM achievement_bootstrap WHERE guild_id = ?",
                (guild_id,),
            ).fetchone() is not None:
                connection.commit()
                return False
            connection.executemany(
                """
                INSERT INTO achievement_definitions (
                    guild_id, achievement_key, display_name, kind, role_id,
                    grantable, revocable, display_order
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    (
                        guild_id,
                        definition.key,
                        definition.display_name,
                        definition.kind.value,
                        definition.role_id,
                        int(definition.grantable),
                        int(definition.revocable),
                        definition.display_order,
                    )
                    for definition in boolean_definitions
                ),
            )
            for user_id, completed_count in gate_tiers.items():
                if completed_count < 0:
                    connection.rollback()
                    raise ValueError(discord_text('nhmisc_achievements.achievement_store.gate_tiers_cannot_be_negative'))
                connection.executemany(
                    """
                    INSERT OR IGNORE INTO achievement_awards (
                        guild_id, user_id, achievement_key, ordinal,
                        awarded_at, state
                    ) VALUES (?, ?, 'stargate_completed', ?, ?, 'active')
                    """,
                    (
                        (guild_id, user_id, ordinal, now)
                        for ordinal in range(1, completed_count + 1)
                    ),
                )
            for achievement_key, user_ids in boolean_users.items():
                self._import_role_holders(connection, guild_id, achievement_key, user_ids, now)
            connection.execute(
                """
                INSERT INTO achievement_bootstrap (guild_id, completed_at)
                VALUES (?, ?)
                """,
                (guild_id, now),
            )
            connection.commit()
        return True

    def _list_definitions_sync(
        self, guild_id: int
    ) -> tuple[AchievementDefinition, ...]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT achievement_key, display_name, kind, role_id,
                       grantable, revocable, display_order
                FROM achievement_definitions
                WHERE guild_id = ?
                ORDER BY display_order, achievement_key
                """,
                (guild_id,),
            ).fetchall()
        return tuple(self._definition_from_row(row) for row in rows)

    def _unbind_role_sync(
        self, guild_id: int, role_id: int
    ) -> AchievementDefinition:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT achievement_key, display_name, kind, role_id,
                       grantable, revocable, display_order
                FROM achievement_definitions
                WHERE guild_id = ? AND role_id = ?
                """,
                (guild_id, role_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise LookupError(discord_text('nhmisc_achievements.achievement_store.role_is_not_bound_to_an_achievement'))
            connection.execute(
                """
                UPDATE achievement_definitions
                SET role_id = NULL
                WHERE guild_id = ? AND role_id = ?
                """,
                (guild_id, role_id),
            )
            connection.commit()
        return AchievementDefinition(
            key=str(row["achievement_key"]),
            display_name=str(row["display_name"]),
            kind=AchievementKind(str(row["kind"])),
            role_id=None,
            grantable=bool(row["grantable"]),
            revocable=bool(row["revocable"]),
            display_order=int(row["display_order"]),
        )

    def _create_boolean_definition_sync(
        self, guild_id: int, display_name: str
    ) -> AchievementDefinition:
        normalized_name = display_name.strip()
        if not normalized_name:
            raise ValueError(discord_text('nhmisc_achievements.achievement_store.achievement_name_cannot_be_empty'))
        definition = AchievementDefinition(
            key=f"achievement_{uuid4().hex}",
            display_name=normalized_name,
            kind=AchievementKind.BOOLEAN,
        )
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT COALESCE(MAX(display_order), -1) + 1 AS next_order
                FROM achievement_definitions
                WHERE guild_id = ?
                """,
                (guild_id,),
            ).fetchone()
            definition = AchievementDefinition(
                key=definition.key,
                display_name=definition.display_name,
                kind=definition.kind,
                display_order=int(row["next_order"]),
            )
            connection.execute(
                """
                INSERT INTO achievement_definitions (
                    guild_id, achievement_key, display_name, kind, role_id,
                    grantable, revocable, display_order
                ) VALUES (?, ?, ?, ?, NULL, 1, 1, ?)
                """,
                (
                    guild_id,
                    definition.key,
                    definition.display_name,
                    definition.kind.value,
                    definition.display_order,
                ),
            )
            connection.commit()
        return definition

    def _rename_definition_sync(
        self,
        guild_id: int,
        achievement_key: str,
        display_name: str,
    ) -> AchievementDefinition:
        normalized_name = display_name.strip()
        if not normalized_name:
            raise ValueError(discord_text('nhmisc_achievements.achievement_store.achievement_name_cannot_be_empty'))
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT achievement_key, display_name, kind, role_id,
                       grantable, revocable, display_order
                FROM achievement_definitions
                WHERE guild_id = ? AND achievement_key = ?
                """,
                (guild_id, achievement_key),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise LookupError(discord_text('nhmisc_achievements.achievement_store.achievement_does_not_exist'))
            connection.execute(
                """
                UPDATE achievement_definitions
                SET display_name = ?
                WHERE guild_id = ? AND achievement_key = ?
                """,
                (normalized_name, guild_id, achievement_key),
            )
            connection.commit()
        return AchievementDefinition(
            key=str(row["achievement_key"]),
            display_name=normalized_name,
            kind=AchievementKind(str(row["kind"])),
            role_id=int(row["role_id"]) if row["role_id"] is not None else None,
            grantable=bool(row["grantable"]),
            revocable=bool(row["revocable"]),
            display_order=int(row["display_order"]),
        )

    @staticmethod
    def _deletion_preview(
        connection: sqlite3.Connection,
        guild_id: int,
        achievement_key: str,
    ) -> AchievementDeletionPreview:
        row = connection.execute(
            """
            SELECT achievement_key, display_name, kind, role_id,
                   grantable, revocable, display_order
            FROM achievement_definitions
            WHERE guild_id = ? AND achievement_key = ?
            """,
            (guild_id, achievement_key),
        ).fetchone()
        if row is None:
            raise LookupError(discord_text('nhmisc_achievements.achievement_store.achievement_does_not_exist'))
        if achievement_key in SYSTEM_ACHIEVEMENT_KEYS:
            raise ValueError(discord_text('nhmisc_achievements.achievement_store.system_achievements_cannot_be_deleted'))
        if row["role_id"] is not None:
            raise ValueError(discord_text('nhmisc_achievements.achievement_store.unbind_the_discord_role_before_deleting_this'))
        award_count = int(
            connection.execute(
                """
                SELECT COUNT(*)
                FROM achievement_awards
                WHERE guild_id = ? AND achievement_key = ?
                """,
                (guild_id, achievement_key),
            ).fetchone()[0]
        )
        return AchievementDeletionPreview(
            definition=AchievementDefinition(
                key=str(row["achievement_key"]),
                display_name=str(row["display_name"]),
                kind=AchievementKind(str(row["kind"])),
                role_id=None,
                grantable=bool(row["grantable"]),
                revocable=bool(row["revocable"]),
                display_order=int(row["display_order"]),
            ),
            award_count=award_count,
        )

    def _prepare_definition_deletion_sync(
        self,
        guild_id: int,
        achievement_key: str,
    ) -> AchievementDeletionPreview:
        with self._connection() as connection:
            return self._deletion_preview(connection, guild_id, achievement_key)

    def _delete_definition_sync(
        self,
        guild_id: int,
        achievement_key: str,
        expected_award_count: int,
    ) -> AchievementDeletionPreview:
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            preview = self._deletion_preview(connection, guild_id, achievement_key)
            if preview.award_count != expected_award_count:
                connection.rollback()
                raise RuntimeError(discord_text('nhmisc_achievements.achievement_store.achievement_changed_during_deletion_review'))
            connection.execute(
                """
                DELETE FROM achievement_awards
                WHERE guild_id = ? AND achievement_key = ?
                """,
                (guild_id, achievement_key),
            )
            connection.execute(
                """
                DELETE FROM achievement_definitions
                WHERE guild_id = ? AND achievement_key = ?
                """,
                (guild_id, achievement_key),
            )
            connection.commit()
        return preview

    @staticmethod
    def _import_role_holders(connection, guild_id, key, user_ids, now) -> int:
        # A Discord role establishes ownership but cannot express a count.
        cursor = connection.executemany(
            """
            INSERT INTO achievement_awards (
                guild_id, user_id, achievement_key, awarded_at, state
            )
            SELECT ?1, ?2, ?3, ?4, 'active'
            WHERE NOT EXISTS (
                SELECT 1 FROM achievement_awards
                WHERE guild_id = ?1 AND user_id = ?2 AND achievement_key = ?3
                    AND state IN ('pending', 'active')
            )
            """,
            ((guild_id, user_id, key, now) for user_id in user_ids),
        )
        return cursor.rowcount

    def _bind_role_sync(
        self,
        guild_id: int,
        achievement_key: str,
        role_id: int,
        user_ids: tuple[int, ...],
    ) -> RoleBindingResult:
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT achievement_key, display_name, kind, role_id,
                       grantable, revocable, display_order
                FROM achievement_definitions
                WHERE guild_id = ? AND achievement_key = ?
                """,
                (guild_id, achievement_key),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise LookupError(discord_text('nhmisc_achievements.achievement_store.achievement_does_not_exist'))
            if row["kind"] != AchievementKind.BOOLEAN.value:
                connection.rollback()
                raise ValueError(discord_text('nhmisc_achievements.achievement_store.only_boolean_achievements_can_bind_roles'))
            if row["role_id"] is not None:
                connection.rollback()
                raise ValueError(discord_text('nhmisc_achievements.achievement_store.achievement_already_has_a_role_binding'))
            role_owner = connection.execute(
                """
                SELECT 1
                FROM achievement_definitions
                WHERE guild_id = ? AND role_id = ?
                """,
                (guild_id, role_id),
            ).fetchone()
            if role_owner is not None:
                connection.rollback()
                raise ValueError(discord_text('nhmisc_achievements.achievement_store.role_is_already_bound_to_an_achievement'))
            connection.execute(
                """
                UPDATE achievement_definitions
                SET role_id = ?
                WHERE guild_id = ? AND achievement_key = ?
                """,
                (role_id, guild_id, achievement_key),
            )
            imported_count = self._import_role_holders(connection, guild_id, achievement_key, user_ids, now)
            connection.commit()
        return RoleBindingResult(
            definition=AchievementDefinition(
                key=str(row["achievement_key"]),
                display_name=str(row["display_name"]),
                kind=AchievementKind(str(row["kind"])),
                role_id=role_id,
                grantable=bool(row["grantable"]),
                revocable=bool(row["revocable"]),
                display_order=int(row["display_order"]),
            ),
            imported_count=imported_count,
        )

    def _replace_role_sync(
        self,
        guild_id: int,
        achievement_key: str,
        old_role_id: int,
        new_role_id: int,
        user_ids: tuple[int, ...],
    ) -> RoleBindingResult:
        now = datetime.now(timezone.utc).isoformat()
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT achievement_key, display_name, kind, role_id,
                       grantable, revocable, display_order
                FROM achievement_definitions
                WHERE guild_id = ? AND achievement_key = ? AND role_id = ?
                """,
                (guild_id, achievement_key, old_role_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                raise LookupError(discord_text('nhmisc_achievements.achievement_store.role_is_not_bound_to_an_achievement'))
            target_owner = connection.execute(
                """
                SELECT 1
                FROM achievement_definitions
                WHERE guild_id = ? AND role_id = ?
                """,
                (guild_id, new_role_id),
            ).fetchone()
            if target_owner is not None:
                connection.rollback()
                raise ValueError(discord_text('nhmisc_achievements.achievement_store.role_is_already_bound_to_an_achievement'))
            connection.execute(
                """
                UPDATE achievement_definitions
                SET role_id = ?
                WHERE guild_id = ? AND role_id = ?
                """,
                (new_role_id, guild_id, old_role_id),
            )
            imported_count = self._import_role_holders(connection, guild_id, str(row["achievement_key"]), user_ids, now)
            connection.commit()
        return RoleBindingResult(
            definition=AchievementDefinition(
                key=str(row["achievement_key"]),
                display_name=str(row["display_name"]),
                kind=AchievementKind(str(row["kind"])),
                role_id=new_role_id,
                grantable=bool(row["grantable"]),
                revocable=bool(row["revocable"]),
                display_order=int(row["display_order"]),
            ),
            imported_count=imported_count,
        )

    def _apply_discord_snapshot_sync(
        self,
        guild_id: int,
        gate_tiers: dict[int, int],
        boolean_users: dict[str, tuple[int, ...]],
    ) -> DiscordSnapshotResult:
        if any(count < 0 for count in gate_tiers.values()):
            raise ValueError(discord_text('nhmisc_achievements.achievement_store.gate_tiers_cannot_be_negative'))
        now = datetime.now(timezone.utc).isoformat()
        changed_user_ids: set[int] = set()
        gate_users_changed = 0
        boolean_grants = 0
        boolean_revocations = 0
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT user_id, COUNT(*) AS completed_count
                FROM achievement_awards
                WHERE guild_id = ?
                    AND achievement_key = ?
                    AND ordinal IS NOT NULL
                    AND state IN ('pending', 'active')
                GROUP BY user_id
                """,
                (guild_id, STARGATE_COMPLETED_KEY),
            ).fetchall()
            stored_gate_tiers = {
                int(row["user_id"]): int(row["completed_count"])
                for row in rows
            }
            for user_id in set(stored_gate_tiers) | set(gate_tiers):
                current_count = stored_gate_tiers.get(user_id, 0)
                desired_count = gate_tiers.get(user_id, 0)
                if current_count == desired_count:
                    continue
                gate_users_changed += 1
                changed_user_ids.add(user_id)
                connection.execute(
                    """
                    UPDATE achievement_awards
                    SET state = 'revoked', revoked_at = ?
                    WHERE guild_id = ? AND user_id = ?
                        AND achievement_key = ? AND ordinal > ?
                        AND state IN ('pending', 'active')
                    """,
                    (
                        now,
                        guild_id,
                        user_id,
                        STARGATE_COMPLETED_KEY,
                        desired_count,
                    ),
                )
                for ordinal in range(1, desired_count + 1):
                    active = connection.execute(
                        """
                        SELECT 1
                        FROM achievement_awards
                        WHERE guild_id = ? AND user_id = ?
                            AND achievement_key = ? AND ordinal = ?
                            AND state IN ('pending', 'active')
                        LIMIT 1
                        """,
                        (guild_id, user_id, STARGATE_COMPLETED_KEY, ordinal),
                    ).fetchone()
                    if active is not None:
                        continue
                    historical = connection.execute(
                        """
                        SELECT award_id
                        FROM achievement_awards
                        WHERE guild_id = ? AND user_id = ?
                            AND achievement_key = ? AND ordinal = ?
                            AND state = 'revoked'
                        ORDER BY award_id DESC
                        LIMIT 1
                        """,
                        (guild_id, user_id, STARGATE_COMPLETED_KEY, ordinal),
                    ).fetchone()
                    if historical is not None:
                        connection.execute(
                            """
                            UPDATE achievement_awards
                            SET state = 'active', revoked_at = NULL
                            WHERE award_id = ?
                            """,
                            (historical["award_id"],),
                        )
                        continue
                    connection.execute(
                        """
                        INSERT INTO achievement_awards (
                            guild_id, user_id, achievement_key, ordinal,
                            awarded_at, state
                        ) VALUES (?, ?, ?, ?, ?, 'active')
                        """,
                        (
                            guild_id,
                            user_id,
                            STARGATE_COMPLETED_KEY,
                            ordinal,
                            now,
                        ),
                    )

            for achievement_key, desired_user_ids in boolean_users.items():
                desired_users = set(desired_user_ids)
                rows = connection.execute(
                    """
                    SELECT user_id
                    FROM achievement_awards
                    WHERE guild_id = ? AND achievement_key = ?
                        AND state = 'active'
                    """,
                    (guild_id, achievement_key),
                ).fetchall()
                stored_users = {int(row["user_id"]) for row in rows}
                users_to_revoke = stored_users - desired_users
                users_to_grant = desired_users - stored_users
                connection.executemany(
                    """
                        UPDATE achievement_awards
                        SET state = 'revoked', revoked_at = ?
                        WHERE guild_id = ? AND achievement_key = ?
                            AND state = 'active'
                            AND user_id = ?
                    """,
                    (
                        (now, guild_id, achievement_key, user_id)
                        for user_id in users_to_revoke
                    ),
                )
                connection.executemany(
                    """
                    INSERT INTO achievement_awards (
                        guild_id, user_id, achievement_key, awarded_at, state
                    ) VALUES (?, ?, ?, ?, 'active')
                    """,
                    (
                        (guild_id, user_id, achievement_key, now)
                        for user_id in users_to_grant
                    ),
                )
                boolean_revocations += len(users_to_revoke)
                boolean_grants += len(users_to_grant)
                changed_user_ids.update(users_to_revoke)
                changed_user_ids.update(users_to_grant)
            connection.commit()
        return DiscordSnapshotResult(
            changed_users=len(changed_user_ids),
            gate_users_changed=gate_users_changed,
            boolean_grants=boolean_grants,
            boolean_revocations=boolean_revocations,
        )

    def _get_gate_projection_sync(self, guild_id: int, user_id: int) -> int:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*)
                FROM achievement_awards
                WHERE guild_id = ? AND user_id = ?
                    AND achievement_key = 'stargate_completed'
                    AND ordinal IS NOT NULL
                    AND state IN ('pending', 'active')
                """,
                (guild_id, user_id),
            ).fetchone()
        return int(row[0])

    def _list_gate_projections_sync(self, guild_id: int) -> dict[int, int]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT user_id, COUNT(*) AS completed_count
                FROM achievement_awards
                WHERE guild_id = ?
                    AND achievement_key = 'stargate_completed'
                    AND ordinal IS NOT NULL
                    AND state IN ('pending', 'active')
                GROUP BY user_id
                """,
                (guild_id,),
            ).fetchall()
        return {
            int(row["user_id"]): int(row["completed_count"])
            for row in rows
        }

    def _active_users_for_boolean_sync(
        self, guild_id: int, achievement_key: str
    ) -> tuple[int, ...]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT user_id
                FROM achievement_awards
                WHERE guild_id = ? AND achievement_key = ?
                    AND state = 'active'
                ORDER BY user_id
                """,
                (guild_id, achievement_key),
            ).fetchall()
        return tuple(int(row["user_id"]) for row in rows)

    def _projected_users_for_boolean_sync(
        self, guild_id: int, achievement_key: str
    ) -> tuple[int, ...]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT user_id
                FROM achievement_awards
                WHERE guild_id = ? AND achievement_key = ?
                    AND state IN ('pending', 'active')
                ORDER BY user_id
                """,
                (guild_id, achievement_key),
            ).fetchall()
        return tuple(int(row["user_id"]) for row in rows)

    def _projected_role_ids_sync(self, guild_id: int, user_id: int) -> set[int]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT d.role_id
                FROM achievement_awards AS a
                JOIN achievement_definitions AS d USING (guild_id, achievement_key)
                WHERE a.guild_id = ? AND a.user_id = ?
                    AND a.state IN ('pending', 'active') AND d.role_id IS NOT NULL
                """,
                (guild_id, user_id),
            )
            return {int(row["role_id"]) for row in rows}

    def _delete_user_everywhere_sync(self, user_id: int) -> None:
        with self._connection() as connection:
            connection.execute(
                "DELETE FROM achievement_awards WHERE user_id = ?",
                (user_id,),
            )
            connection.commit()

    @staticmethod
    def _award_from_row(row: sqlite3.Row) -> AchievementAward:
        return AchievementAward(
            award_id=int(row["award_id"]),
            guild_id=int(row["guild_id"]),
            user_id=int(row["user_id"]),
            achievement_key=str(row["achievement_key"]),
            ordinal=int(row["ordinal"]) if row["ordinal"] is not None else None,
            awarded_at=str(row["awarded_at"]),
            source_channel_id=(
                int(row["source_channel_id"])
                if row["source_channel_id"] is not None
                else None
            ),
            source_message_id=(
                int(row["source_message_id"])
                if row["source_message_id"] is not None
                else None
            ),
        )

    @staticmethod
    def _definition_from_row(row: sqlite3.Row) -> AchievementDefinition:
        return AchievementDefinition(
            key=str(row["achievement_key"]),
            display_name=str(row["display_name"]),
            kind=AchievementKind(str(row["kind"])),
            role_id=int(row["role_id"]) if row["role_id"] is not None else None,
            grantable=bool(row["grantable"]),
            revocable=bool(row["revocable"]),
            display_order=int(row["display_order"]),
        )
