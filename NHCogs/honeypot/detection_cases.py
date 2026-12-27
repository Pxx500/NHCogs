"""Discord-independent domain vocabulary for detection cases."""

import json
import logging
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from types import MappingProxyType
from uuid import uuid4

from NHCogs.messages import message as discord_text
from NHCogs.storage import (
    SQLiteConnectionManager,
    SQLiteStore,
    apply_migrations,
    get_path_coordination,
)

log = logging.getLogger(__name__)

DAILY_STATS_METRICS = frozenset(
    {"detections", "automated_bans", "manual_bans", "shadowbans", "joinwatch_bans"}
)
JOINWATCH_HISTORY_ACCOUNT_LIMIT = 200_000
JOINWATCH_HISTORY_SOURCE_LIMIT = 100
_LIVE_KINDS = ("verified", "pending_role", "pending_assignment")
_OPEN_KINDS = ("pending_role", "pending_assignment")
_HISTORY_SOURCE_FIELDS = ("source", "generated_at", "range_start", "range_end", "complete")
# These values identify queued notices in SQLite.
RAID_NOTICE_DETECTED = "JoinWatch raid detected"
RAID_NOTICE_ENDED = "JoinWatch raid ended"
# These persisted reasons represent signals that the case review renders specially.
HONEYPOT_CHANNEL_SIGNAL = "Message posted in a configured honeypot channel"
HONEYPOT_IMAGE_SIGNAL = "Known suspicious image match"

# This marker classifies persisted attachment publication errors.
REVIEW_UPLOAD_LIMIT_ERROR = "review destination upload limit"

_CAPABILITY_WAIT_ERRORS = (
    "Waiting for Gateway message_content data",
    "Waiting for Gateway members data",
    "Waiting for Gateway presences data",
)
_NO_CAPABILITY_WAIT = """NOT EXISTS (
    SELECT 1 FROM detection_operations deferred_operation
    WHERE deferred_operation.case_id = detection_cases.case_id
      AND deferred_operation.status IN ('pending', 'running', 'failed')
      AND deferred_operation.last_error IN (
        'Waiting for Gateway message_content data',
        'Waiting for Gateway members data',
        'Waiting for Gateway presences data'
      )
)"""
_NO_PENDING_CAPTURE = """NOT EXISTS (
    SELECT 1 FROM detection_attachments pending_attachment
    WHERE pending_attachment.case_id = detection_cases.case_id
      AND pending_attachment.capture_status = 'pending'
)"""


def _execute_script(connection: sqlite3.Connection, script: str) -> None:
    statement = ""
    for line in script.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            connection.execute(statement)
            statement = ""
    if statement.strip():
        raise ValueError("incomplete detection case schema statement")


def _freeze(value: object) -> object:
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze(item) for item in value)
    return value


class CaseStatus(str, Enum):
    PENDING = "pending"
    RESOLVING = "resolving"
    RESOLVED = "resolved"
    EXPIRED = "expired"


class ActionIntent(str, Enum):
    NONE = "none"
    REVIEW = "review"
    KICK = "kick"
    BAN = "ban"


class DeleteStatus(str, Enum):
    PENDING = "pending"
    PLANNED = "planned"
    DELETED = "deleted"
    ALREADY_GONE = "already_gone"
    FORBIDDEN = "forbidden"
    TRANSIENT_FAILURE = "transient_failure"


class OperationStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    ABANDONED = "abandoned"


class OperationType(str, Enum):
    MESSAGE_PROCESS = "message_process"
    ROLE_APPLY = "role_apply"
    ROLE_RELEASE = "role_release"
    REVIEW_UPDATE = "review_update"
    REVIEW_PUBLISH = "review_publish"
    SOURCE_DELETE = "source_delete"
    EVIDENCE_CLEANUP = "evidence_cleanup"
    CACHED_PURGE = "cached_purge"
    MODERATION_ACTION = "moderation_action"
    MODERATOR_BAN = "moderator_ban"
    MODERATOR_KICK = "moderator_kick"
    MODERATOR_IGNORE = "moderator_ignore"


OPERATION_RESULT_CASE_TERMINAL = "case_terminal"
OPERATION_RESULT_SUPERSEDED_BY_MODERATION = "superseded_by_moderation"
OPERATION_RESULT_MEMBER_UNAVAILABLE = "member_unavailable"
OPERATION_RESULT_AMBIGUOUS_ROLE_OWNERSHIP = "ambiguous_role_ownership"
OPERATION_RESULT_TRANSFERRED_ROLE_OWNERSHIP = "transferred_role_ownership"
OPERATION_RESULT_ROLE_ALREADY_OWNED = "role_already_owned"
OPERATION_RESULT_PREEXISTING_ROLE = "preexisting_role"
OPERATION_RESULT_KICK_MISSING = "kick_missing"
OPERATION_RESULT_KICK_WARNING_PROMPT = "kick_warning_prompt"
OPERATION_RESULT_KICK_WARNING_REQUESTED = "kick_warning_requested"
OPERATION_RESULT_KICK_OUTCOME_UNKNOWN = "kick_outcome_unknown"
OPERATION_RESULT_KICK_AVOIDANCE_WARNING = "kick_avoidance_warning"
OPERATION_RESULT_BAN_OUTCOME_UNKNOWN = "ban_outcome_unknown"
OPERATION_RESULT_CHANNEL_UNAVAILABLE = "channel_unavailable"
OPERATION_RESULT_UNSUPPORTED_CHANNEL = "unsupported_channel"
OPERATION_RESULT_OWNERSHIP_TRANSFERRED = "ownership_transferred"
PLANNED_PREFIX = "planned_"

MODERATOR_DECISION_TYPES = frozenset(
    {
        OperationType.MODERATOR_BAN,
        OperationType.MODERATOR_KICK,
        OperationType.MODERATOR_IGNORE,
    }
)
MODERATION_SUPERSEDING_TYPES = MODERATOR_DECISION_TYPES | {
    OperationType.MODERATION_ACTION
}
MODERATION_SUPERSEDING_RESULTS = frozenset(
    {
        "ban",
        "kick",
        OPERATION_RESULT_KICK_MISSING,
        OPERATION_RESULT_KICK_AVOIDANCE_WARNING,
        OPERATION_RESULT_KICK_OUTCOME_UNKNOWN,
        OPERATION_RESULT_BAN_OUTCOME_UNKNOWN,
        "ignore",
        "planned_ban",
        "planned_kick",
    }
)


@dataclass(frozen=True)
class AttachmentKey:
    case_id: str
    message_sequence: int
    position: int


@dataclass(frozen=True)
class DetectionSignal:
    detector: str
    reason: str
    action: ActionIntent
    decisive: bool
    metadata: Mapping[str, object]

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", _freeze(self.metadata))


@dataclass(frozen=True)
class CaseRecord:
    case_id: str
    guild_id: int
    user_id: int
    status: CaseStatus
    created_at: datetime
    expires_at: datetime
    resolution: str | None
    moderator_id: int | None
    resolved_at: datetime | None
    review_channel_id: int | None
    review_message_id: int | None
    resolving_since: datetime | None
    needs_attention: bool


@dataclass(frozen=True)
class ResolutionLease:
    case_id: str
    token: str
    claimed_at: datetime


@dataclass(frozen=True)
class EvidenceReservation:
    key: AttachmentKey
    status: str
    claim_token: str | None
    reserved_bytes: int
    error: str | None


@dataclass(frozen=True)
class MessageRecord:
    case_id: str
    sequence: int
    guild_id: int
    channel_id: int
    message_id: int
    content: str
    created_at: datetime
    jump_url: str | None
    admitted_by: str
    capture_status: str
    delete_status: DeleteStatus
    error: str | None


@dataclass(frozen=True)
class AttachmentRecord:
    key: AttachmentKey
    filename: str
    size: int
    content_type: str | None
    width: int | None
    height: int | None
    source_url: str
    evidence_path: str | None
    capture_status: str
    sha256: str | None
    perceptual_hash: str | None
    match_metadata: Mapping[str, object]
    learning_decision: str | None
    learning_metadata: Mapping[str, object]
    error: str | None
    publication_error: str | None = None
    description: str | None = None
    spoiler: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "match_metadata", _freeze(self.match_metadata))
        object.__setattr__(self, "learning_metadata", _freeze(self.learning_metadata))

    @property
    def case_id(self) -> str:
        return self.key.case_id

    @property
    def message_sequence(self) -> int:
        return self.key.message_sequence

    @property
    def position(self) -> int:
        return self.key.position


@dataclass(frozen=True)
class OperationRecord:
    operation_id: str
    case_id: str
    message_sequence: int | None
    operation_type: OperationType | str
    status: OperationStatus
    attempts: int
    created_at: datetime
    updated_at: datetime
    retry_at: datetime | None
    last_error: str | None
    result: str | None
    actor_id: int | None
    idempotency_key: str
    claim_token: str | None
    claimed_at: datetime | None


@dataclass(frozen=True)
class OperationalFailureRecord:
    failure_id: str
    guild_id: int
    source: OperationType | str
    summary: str
    first_seen_at: datetime
    last_seen_at: datetime
    occurrences: int
    case_id: str | None
    operation_id: str | None
    resolved_at: datetime | None
    acknowledged_at: datetime | None


@dataclass(frozen=True)
class EvidencePublicationRecord:
    case_id: str
    batch_index: int
    channel_id: int
    message_id: int
    attachment_keys: tuple[AttachmentKey, ...]


@dataclass(frozen=True)
class ProjectionEndpointRecord:
    case_id: str
    generation: int
    parent_channel_id: int | None
    summary_message_id: int | None
    thread_id: int | None
    state: str
    projected_revision: int
    last_verified_at: datetime | None
    last_error: str | None


@dataclass(frozen=True)
class TimelinePublicationRecord:
    logical_key: str
    case_id: str
    kind: str
    message_sequence: int
    chunk_index: int
    state: str
    revision: int
    channel_id: int | None
    message_id: int | None
    last_error: str | None
    claim_token: str | None
    claimed_at: datetime | None
    render_fingerprint: str | None


@dataclass(frozen=True)
class CaseDeletionJob:
    case_id: str
    guild_id: int
    parent_channel_id: int | None
    summary_message_id: int | None
    thread_id: int | None
    legacy_publications: tuple[tuple[int, int], ...]
    remote_deleted: bool
    local_deleted: bool
    rows_deleted: bool
    attempts: int
    last_error: str | None


@dataclass(frozen=True)
class NewAttachment:
    position: int
    filename: str
    size: int
    content_type: str | None
    width: int | None
    height: int | None
    url: str
    description: str | None = None
    spoiler: bool = False


@dataclass(frozen=True)
class NewMessage:
    guild_id: int
    user_id: int
    channel_id: int
    message_id: int
    content: str
    created_at: datetime
    jump_url: str | None
    attachments: tuple[NewAttachment, ...]
    display_name: str | None = None
    avatar_url: str | None = None
    account_created_at: datetime | None = None
    guild_joined_at: datetime | None = None
    account_snapshot: dict | None = None
    activity_summary: dict | None = None
    context_captured_at: datetime | None = None


@dataclass(frozen=True)
class CaseSubjectRecord:
    case_id: str
    display_name: str | None
    avatar_url: str | None
    account_created_at: datetime | None
    guild_joined_at: datetime | None


@dataclass(frozen=True)
class SignalRecord:
    case_id: str
    message_sequence: int
    signal: DetectionSignal


@dataclass(frozen=True)
class AppendResult:
    case: CaseRecord
    message: MessageRecord
    case_created: bool
    message_created: bool


@dataclass(frozen=True)
class DailyStatsSnapshot:
    guild_id: int
    date_utc: date
    observed: bool = False
    detections: int = 0
    automated_bans: int = 0
    manual_bans: int = 0
    shadowbans: int = 0
    joinwatch_bans: int = 0
    wave_guests: int = 0
    published_at: datetime | None = None
    publication_channel_id: int | None = None
    publication_message_id: int | None = None


@dataclass(frozen=True)
class CaseSnapshot:
    case: CaseRecord
    messages: tuple[MessageRecord, ...]
    attachments: tuple[AttachmentRecord, ...]
    signals: tuple[SignalRecord, ...]
    operations: tuple[OperationRecord, ...]
    publications: tuple[EvidencePublicationRecord, ...] = ()
    subject: CaseSubjectRecord | None = None


ACTION_PRIORITY = MappingProxyType({
    ActionIntent.NONE: 0,
    ActionIntent.REVIEW: 1,
    ActionIntent.KICK: 2,
    ActionIntent.BAN: 3,
})


def effective_action(signals: tuple[DetectionSignal, ...]) -> ActionIntent:
    return max(
        (signal.action for signal in signals),
        key=ACTION_PRIORITY.__getitem__,
        default=ActionIntent.NONE,
    )


def new_case_expiry(created_at: datetime) -> datetime:
    if created_at.tzinfo is None or created_at.utcoffset() is None:
        raise ValueError("created_at must be timezone-aware")
    return created_at.astimezone(timezone.utc) + timedelta(hours=24)


def _to_timestamp(value: datetime) -> int:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    delta = value.astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (
        delta.days * 86_400 * 1_000_000
        + delta.seconds * 1_000_000
        + delta.microseconds
    )


def _from_timestamp(value: int | None) -> datetime | None:
    if value is None:
        return None
    return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=value)


def _parse_join_time(value: object) -> datetime:
    if not isinstance(value, str):
        raise TypeError("History timestamps must be timezone-aware ISO 8601 strings")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError("Invalid history timestamp") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("History timestamps need an explicit timezone")
    return parsed.astimezone(timezone.utc)


def _canonical_join_time(value: datetime) -> str:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Join time needs an explicit timezone")
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _history_source_fields(source: object, guild_id: int) -> tuple[str, str, str, str, int]:
    if not isinstance(source, Mapping):
        raise TypeError(f"joinwatch history source for guild {guild_id} is incomplete")
    if any(key not in source for key in _HISTORY_SOURCE_FIELDS):
        raise ValueError(f"joinwatch history source for guild {guild_id} is incomplete")
    label = source["source"]
    generated_at = source["generated_at"]
    range_start = source["range_start"]
    range_end = source["range_end"]
    complete = source["complete"]
    if (
        not isinstance(label, str)
        or not isinstance(generated_at, str)
        or not isinstance(range_start, str)
        or not isinstance(range_end, str)
        or not isinstance(complete, bool)
    ):
        raise TypeError(f"joinwatch history source for guild {guild_id} is incomplete")
    return (label, generated_at, range_start, range_end, int(complete))


def _require_live_kind(kind: str) -> None:
    if kind not in _LIVE_KINDS:
        raise ValueError(f"unknown joinwatch live kind: {kind}")


def _live_columns(kind: str, payload: Mapping) -> tuple[str | None, int | None, str | None, str]:
    incident = payload.get("incident_id")
    incident_id = incident if isinstance(incident, str) else None
    role = payload.get("role_id")
    role_id = role if isinstance(role, int) and not isinstance(role, bool) else None
    if kind == "pending_role":
        due = payload.get("expires_at")
    elif kind == "pending_assignment":
        due = payload.get("apply_at")
    else:
        due = None
    due_at = due if isinstance(due, str) else None
    encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return incident_id, role_id, due_at, encoded


def _json_value(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_json_value(item) for item in value), key=repr)
    return value


def _create_raid_tables(connection: sqlite3.Connection) -> None:
    connection.execute("""CREATE TABLE IF NOT EXISTS joinwatch_raids (
        guild_id INTEGER PRIMARY KEY, active_until INTEGER NOT NULL DEFAULT 0)""")
    connection.execute("""CREATE TABLE IF NOT EXISTS joinwatch_raid_members (
        guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, joined INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'observed', PRIMARY KEY (guild_id, user_id))""")
    connection.execute("""CREATE INDEX IF NOT EXISTS raid_queue ON joinwatch_raid_members
        (guild_id, state, joined, user_id)""")


def _create_raid_notices(connection: sqlite3.Connection) -> None:
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(joinwatch_raid_members)")}
    if "arrival_token" not in columns:
        connection.execute("ALTER TABLE joinwatch_raid_members ADD COLUMN arrival_token TEXT NOT NULL DEFAULT ''")
    connection.execute("""CREATE TABLE IF NOT EXISTS joinwatch_raid_notices (
        id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, message TEXT NOT NULL)""")
    connection.execute("CREATE INDEX IF NOT EXISTS raid_notices_by_guild ON joinwatch_raid_notices (guild_id, id)")


def _drop_joinwatch_history_snapshot(connection: sqlite3.Connection) -> None:
    connection.execute("DROP TABLE IF EXISTS joinwatch_history")


def _raid_notice(db, guild_id, message):
    db.execute("INSERT INTO joinwatch_raid_notices (guild_id, message) VALUES (?, ?)", (guild_id, message))


class DetectionCaseStore(SQLiteStore):
    """SQLite repository for atomic detection-case admission."""

    def __init__(
        self,
        database_path: str | Path,
        connection_factory: Callable[..., sqlite3.Connection] = sqlite3.connect,
    ):
        self.database_path = str(database_path)
        self._db = SQLiteConnectionManager(
            database_path,
            connection_factory=connection_factory,
        )
        self._coord = get_path_coordination(database_path)
        self._idle_checked_version: int | None = None

    @property
    def connection_factory(self) -> Callable[..., sqlite3.Connection]:
        return self._db.connection_factory

    @connection_factory.setter
    def connection_factory(
        self, factory: Callable[..., sqlite3.Connection]
    ) -> None:
        self._db.connection_factory = factory

    def should_run_reconciliation(self) -> bool:
        with self._coord.state_lock:
            return (
                self._coord.in_flight > 0
                or self._idle_checked_version != self._coord.generation
            )

    def refresh_reconciliation_idle(self) -> bool:
        with self._coord.state_lock:
            if self._coord.in_flight > 0:
                self._idle_checked_version = None
                return False
            version = self._coord.generation
        with self._connection() as connection:
            busy = connection.execute(
                """SELECT
                    EXISTS(SELECT 1 FROM detection_orphan_publications)
                    OR EXISTS(SELECT 1 FROM detection_case_deletion_jobs)
                    OR EXISTS(
                        SELECT 1 FROM detection_operations
                        WHERE status IN ('pending', 'running')
                           OR (status = 'failed' AND retry_at IS NOT NULL)
                    )
                    OR EXISTS(
                        SELECT 1 FROM detection_cases
                        WHERE status IN ('pending', 'resolving')
                    )"""
            ).fetchone()[0]
        with self._coord.state_lock:
            if (
                not busy
                and self._coord.in_flight == 0
                and self._coord.generation == version
            ):
                self._idle_checked_version = version
                return True
            self._idle_checked_version = None
            return False

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with self._db.connection() as connection:
            yield connection

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._coord.state_lock:
            self._coord.in_flight += 1
            self._idle_checked_version = None
        try:
            with self._db.transaction() as connection:
                yield connection
        finally:
            with self._coord.state_lock:
                self._coord.in_flight -= 1
                self._coord.generation += 1
                self._idle_checked_version = None

    @contextmanager
    def _wave_transaction(self, guild_id: int) -> Iterator[sqlite3.Connection]:
        with self._coord.state_lock:
            self._coord.wave_in_flight[guild_id] = (
                self._coord.wave_in_flight.get(guild_id, 0) + 1
            )
        try:
            with self._transaction() as connection:
                yield connection
        finally:
            with self._coord.state_lock:
                remaining = self._coord.wave_in_flight.get(guild_id, 0) - 1
                if remaining > 0:
                    self._coord.wave_in_flight[guild_id] = remaining
                else:
                    self._coord.wave_in_flight.pop(guild_id, None)
                self._coord.wave_generations[guild_id] = (
                    self._coord.wave_generations.get(guild_id, 0) + 1
                )

    def initialize(self, *, startup=False) -> None:
        def migrate_schema_0(connection: sqlite3.Connection) -> None:
            _execute_script(
                connection,
                """
                CREATE TABLE IF NOT EXISTS detection_cases (
                    case_id TEXT PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    resolution TEXT,
                    moderator_id INTEGER,
                    resolved_at INTEGER,
                    review_channel_id INTEGER,
                    review_message_id INTEGER,
                    resolving_since INTEGER,
                    resolving_token TEXT,
                    needs_attention INTEGER NOT NULL DEFAULT 0
                );
                DROP INDEX IF EXISTS one_pending_case_per_user;
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_case_per_user
                    ON detection_cases(guild_id, user_id)
                    WHERE status IN ('pending', 'resolving');

                CREATE TABLE IF NOT EXISTS detection_case_subjects (
                    case_id TEXT PRIMARY KEY,
                    display_name TEXT,
                    avatar_url TEXT,
                    account_created_at INTEGER,
                    guild_joined_at INTEGER,
                    FOREIGN KEY(case_id) REFERENCES detection_cases(case_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS detection_messages (
                    case_id TEXT NOT NULL,
                    sequence INTEGER NOT NULL,
                    guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    jump_url TEXT,
                    admitted_by TEXT NOT NULL,
                    capture_status TEXT NOT NULL,
                    delete_status TEXT NOT NULL,
                    error TEXT,
                    UNIQUE(guild_id, message_id),
                    UNIQUE(case_id, sequence),
                    FOREIGN KEY(case_id) REFERENCES detection_cases(case_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS detection_signals (
                    case_id TEXT NOT NULL,
                    message_sequence INTEGER NOT NULL,
                    position INTEGER NOT NULL,
                    detector TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    action TEXT NOT NULL,
                    decisive INTEGER NOT NULL,
                    metadata TEXT NOT NULL,
                    PRIMARY KEY(case_id, message_sequence, position),
                    FOREIGN KEY(case_id, message_sequence)
                        REFERENCES detection_messages(case_id, sequence) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS detection_attachments (
                    case_id TEXT NOT NULL,
                    message_sequence INTEGER NOT NULL,
                    position INTEGER NOT NULL,
                    filename TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    content_type TEXT,
                    width INTEGER,
                    height INTEGER,
                    source_url TEXT NOT NULL,
                    evidence_path TEXT,
                    capture_status TEXT NOT NULL,
                    sha256 TEXT,
                    perceptual_hash TEXT,
                    match_metadata TEXT NOT NULL,
                    learning_decision TEXT,
                    learning_metadata TEXT NOT NULL,
                    error TEXT,
                    publication_error TEXT,
                    description TEXT,
                    spoiler INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(case_id, message_sequence, position),
                    FOREIGN KEY(case_id, message_sequence)
                        REFERENCES detection_messages(case_id, sequence) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS detection_operations (
                    operation_id TEXT PRIMARY KEY,
                    case_id TEXT NOT NULL,
                    message_sequence INTEGER,
                    operation_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    retry_at INTEGER,
                    last_error TEXT,
                    result TEXT,
                    actor_id INTEGER,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    claim_token TEXT,
                    claimed_at INTEGER,
                    effect_started_at INTEGER,
                    FOREIGN KEY(case_id) REFERENCES detection_cases(case_id) ON DELETE CASCADE,
                    FOREIGN KEY(case_id, message_sequence)
                        REFERENCES detection_messages(case_id, sequence) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS operational_failures (
                    failure_id TEXT PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    first_seen_at INTEGER NOT NULL,
                    last_seen_at INTEGER NOT NULL,
                    occurrences INTEGER NOT NULL DEFAULT 1,
                    case_id TEXT,
                    operation_id TEXT,
                    resolved_at INTEGER,
                    acknowledged_at INTEGER
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_operational_failure
                    ON operational_failures(guild_id, source, COALESCE(operation_id, ''),
                                            COALESCE(case_id, ''))
                    WHERE resolved_at IS NULL;
                CREATE INDEX IF NOT EXISTS operational_failures_visible
                    ON operational_failures(guild_id, acknowledged_at, resolved_at, last_seen_at);

                CREATE TABLE IF NOT EXISTS detection_evidence_reservations (
                    case_id TEXT NOT NULL,
                    message_sequence INTEGER NOT NULL,
                    position INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    claim_token TEXT,
                    reserved_bytes INTEGER NOT NULL,
                    actual_bytes INTEGER,
                    claimed_at INTEGER,
                    PRIMARY KEY(case_id, message_sequence, position),
                    FOREIGN KEY(case_id, message_sequence, position)
                        REFERENCES detection_attachments(case_id, message_sequence, position)
                        ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS detection_role_ownership (
                    case_id TEXT NOT NULL,
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    role_id INTEGER NOT NULL,
                    applied_at INTEGER NOT NULL,
                    PRIMARY KEY(case_id, role_id),
                    UNIQUE(guild_id, user_id, role_id),
                    FOREIGN KEY(case_id) REFERENCES detection_cases(case_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS detection_evidence_publications (
                    case_id TEXT NOT NULL,
                    batch_index INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    attachment_keys TEXT NOT NULL,
                    PRIMARY KEY(case_id, batch_index),
                    UNIQUE(channel_id, message_id),
                    FOREIGN KEY(case_id) REFERENCES detection_cases(case_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS detection_projection_endpoints (
                    case_id TEXT PRIMARY KEY,
                    generation INTEGER NOT NULL DEFAULT 1,
                    parent_channel_id INTEGER,
                    summary_message_id INTEGER,
                    thread_id INTEGER,
                    state TEXT NOT NULL DEFAULT 'unpublished',
                    projected_revision INTEGER NOT NULL DEFAULT 0,
                    last_verified_at INTEGER,
                    last_error TEXT,
                    FOREIGN KEY(case_id) REFERENCES detection_cases(case_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS detection_timeline_publications (
                    logical_key TEXT PRIMARY KEY,
                    case_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    message_sequence INTEGER NOT NULL DEFAULT 0,
                    chunk_index INTEGER NOT NULL DEFAULT 0,
                    state TEXT NOT NULL DEFAULT 'pending',
                    revision INTEGER NOT NULL DEFAULT 0,
                    channel_id INTEGER,
                    message_id INTEGER,
                    last_error TEXT,
                    claim_token TEXT,
                    claimed_at INTEGER,
                    UNIQUE(case_id, kind, message_sequence, chunk_index),
                    UNIQUE(channel_id, message_id),
                    FOREIGN KEY(case_id) REFERENCES detection_cases(case_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS detection_timeline_by_case
                    ON detection_timeline_publications(
                        case_id, message_sequence, kind, chunk_index, logical_key
                    );

                CREATE TABLE IF NOT EXISTS detection_publication_claims (
                    case_id TEXT NOT NULL,
                    slot TEXT NOT NULL,
                    claim_token TEXT NOT NULL,
                    claimed_at INTEGER NOT NULL,
                    PRIMARY KEY(case_id, slot),
                    FOREIGN KEY(case_id) REFERENCES detection_cases(case_id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS detection_case_deletions (
                    case_id TEXT PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    scope_kind TEXT NOT NULL,
                    scope_id INTEGER NOT NULL,
                    requested_at INTEGER NOT NULL,
                    FOREIGN KEY(case_id) REFERENCES detection_cases(case_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS detection_case_deletions_by_scope
                    ON detection_case_deletions(scope_kind, scope_id, guild_id, case_id);

                CREATE TABLE IF NOT EXISTS detection_case_deletion_jobs (
                    case_id TEXT PRIMARY KEY,
                    guild_id INTEGER NOT NULL,
                    parent_channel_id INTEGER,
                    summary_message_id INTEGER,
                    thread_id INTEGER,
                    legacy_publications TEXT NOT NULL DEFAULT '[]',
                    remote_deleted INTEGER NOT NULL DEFAULT 0,
                    local_deleted INTEGER NOT NULL DEFAULT 0,
                    rows_deleted INTEGER NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    requested_at INTEGER NOT NULL
                );
                CREATE INDEX IF NOT EXISTS detection_case_deletion_jobs_due
                    ON detection_case_deletion_jobs(
                        remote_deleted, local_deleted, rows_deleted,
                        requested_at, guild_id, case_id
                    );

                CREATE TABLE IF NOT EXISTS detection_orphan_publications (
                    case_id TEXT NOT NULL,
                    channel_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    created_at INTEGER NOT NULL,
                    PRIMARY KEY(case_id, channel_id, message_id),
                    FOREIGN KEY(case_id) REFERENCES detection_cases(case_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS detection_orphan_publications_due
                    ON detection_orphan_publications(created_at, case_id);
                """,
            )
            attachment_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(detection_attachments)")
            }
            if "description" not in attachment_columns:
                connection.execute(
                    "ALTER TABLE detection_attachments ADD COLUMN description TEXT"
                )
            if "spoiler" not in attachment_columns:
                connection.execute(
                    """ALTER TABLE detection_attachments
                       ADD COLUMN spoiler INTEGER NOT NULL DEFAULT 0"""
                )

        def migrate_schema_1(connection: sqlite3.Connection) -> None:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS public_daily_stats (
                       guild_id INTEGER NOT NULL,
                       date_utc TEXT NOT NULL,
                       detections INTEGER NOT NULL DEFAULT 0,
                       automated_bans INTEGER NOT NULL DEFAULT 0,
                       manual_bans INTEGER NOT NULL DEFAULT 0,
                       shadowbans INTEGER NOT NULL DEFAULT 0,
                       joinwatch_bans INTEGER NOT NULL DEFAULT 0,
                       published_at INTEGER,
                       publication_channel_id INTEGER,
                       publication_message_id INTEGER,
                       PRIMARY KEY(guild_id, date_utc)
                   )"""
            )

        def migrate_schema_2(connection: sqlite3.Connection) -> None:
            columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(detection_timeline_publications)"
                )
            }
            if "render_fingerprint" not in columns:
                connection.execute(
                    "ALTER TABLE detection_timeline_publications "
                    "ADD COLUMN render_fingerprint TEXT"
                )

        def migrate_schema_3(connection: sqlite3.Connection) -> None:
            columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(public_daily_stats)")
            }
            if "wave_guests" not in columns:
                connection.execute(
                    "ALTER TABLE public_daily_stats "
                    "ADD COLUMN wave_guests INTEGER NOT NULL DEFAULT 0"
                )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS public_wave_enrollments (
                       guild_id INTEGER NOT NULL,
                       enrollment_id TEXT NOT NULL,
                       occurred_at INTEGER NOT NULL,
                       PRIMARY KEY(guild_id, enrollment_id)
                   )"""
            )

        def migrate_schema_4(connection: sqlite3.Connection) -> None:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS joinwatch_history (
                       guild_id INTEGER PRIMARY KEY,
                       history TEXT NOT NULL
                   )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS joinwatch_waves (
                       guild_id INTEGER NOT NULL,
                       wave_id TEXT NOT NULL,
                       record TEXT NOT NULL,
                       PRIMARY KEY(guild_id, wave_id)
                   )"""
            )

        def migrate_schema_5(connection: sqlite3.Connection) -> None:
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(public_wave_enrollments)")}
            if "rolled_back" not in columns:
                connection.execute(
                    "ALTER TABLE public_wave_enrollments "
                    "ADD COLUMN rolled_back INTEGER NOT NULL DEFAULT 0"
                )
            for row in connection.execute("SELECT guild_id, record FROM joinwatch_waves").fetchall():
                self._retract_wave_guests(connection, row["guild_id"], json.loads(row["record"]))

        def migrate_schema_6(connection: sqlite3.Connection) -> None:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS verification_incidents (
                       incident_id TEXT PRIMARY KEY,
                       guild_id INTEGER NOT NULL,
                       user_id INTEGER NOT NULL,
                       record TEXT NOT NULL
                   )"""
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS verification_incidents_by_member "
                "ON verification_incidents(guild_id, user_id)"
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS verification_events (
                       event_id TEXT PRIMARY KEY,
                       incident_id TEXT NOT NULL,
                       record TEXT NOT NULL,
                       FOREIGN KEY(incident_id) REFERENCES verification_incidents(incident_id)
                           ON DELETE CASCADE
                   )"""
            )
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(detection_case_subjects)")}
            for name, kind in (("account_snapshot", "TEXT"), ("activity_summary", "TEXT"), ("context_captured_at", "INTEGER")):
                if name not in columns:
                    connection.execute(f"ALTER TABLE detection_case_subjects ADD COLUMN {name} {kind}")

        def migrate_schema_7(connection: sqlite3.Connection) -> None:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS joinwatch_history_meta (
                       guild_id INTEGER PRIMARY KEY,
                       revision INTEGER NOT NULL,
                       import_revision INTEGER NOT NULL
                   )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS joinwatch_history_sources (
                       guild_id INTEGER NOT NULL,
                       position INTEGER NOT NULL,
                       source TEXT NOT NULL,
                       generated_at TEXT NOT NULL,
                       range_start TEXT NOT NULL,
                       range_end TEXT NOT NULL,
                       complete INTEGER NOT NULL,
                       PRIMARY KEY (guild_id, position)
                   )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS joinwatch_observations (
                       guild_id INTEGER NOT NULL,
                       user_id INTEGER NOT NULL,
                       first_joined_at TEXT NOT NULL,
                       imported INTEGER NOT NULL,
                       PRIMARY KEY (guild_id, user_id)
                   )"""
            )
            connection.execute(
                """CREATE INDEX IF NOT EXISTS joinwatch_observations_by_join
                   ON joinwatch_observations (guild_id, first_joined_at, user_id)"""
            )
            for row in connection.execute("SELECT guild_id, history FROM joinwatch_history"):
                self._copy_joinwatch_history(connection, int(row["guild_id"]), row["history"])

        def migrate_schema_8(connection: sqlite3.Connection) -> None:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS joinwatch_live_state (
                       guild_id INTEGER NOT NULL,
                       user_id INTEGER NOT NULL,
                       kind TEXT NOT NULL,
                       incident_id TEXT,
                       role_id INTEGER,
                       due_at TEXT,
                       payload TEXT NOT NULL,
                       PRIMARY KEY (guild_id, user_id, kind)
                   )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS joinwatch_cutover (
                       guild_id INTEGER PRIMARY KEY,
                       source TEXT NOT NULL
                   )"""
            )
            connection.execute(
                """CREATE TABLE IF NOT EXISTS joinwatch_live_backup (
                       guild_id INTEGER PRIMARY KEY,
                       written_at INTEGER NOT NULL,
                       payload TEXT NOT NULL
                   )"""
            )

        def migrate_schema_9(connection: sqlite3.Connection) -> None:
            connection.execute("DROP TABLE IF EXISTS joinwatch_live_backup")
            connection.execute("DROP TABLE IF EXISTS joinwatch_cutover")

        with self._connection() as connection:
            apply_migrations(
                connection,
                (migrate_schema_0, migrate_schema_1, migrate_schema_2,
                 migrate_schema_3, migrate_schema_4, migrate_schema_5, migrate_schema_6,
                 migrate_schema_7, migrate_schema_8, migrate_schema_9, _create_raid_tables, _create_raid_notices,
                 _drop_joinwatch_history_snapshot),
                label="detection case storage",
            )
        # Announce live expirations only after clearing deadlines that passed before startup
        if startup:
            self._settle_offline_raids(int(datetime.now(timezone.utc).timestamp()))

    def _settle_offline_raids(self, now):
        with self._transaction() as connection:
            # A queued start for a raid that ended offline would announce an inactive raid
            connection.execute("""DELETE FROM joinwatch_raid_notices WHERE message=?
                AND id IN (SELECT MAX(n.id) FROM joinwatch_raid_notices n JOIN joinwatch_raids r USING (guild_id)
                           WHERE r.active_until BETWEEN 1 AND ? GROUP BY n.guild_id)""", (RAID_NOTICE_DETECTED, now))
            connection.execute("UPDATE joinwatch_raids SET active_until=0 WHERE active_until BETWEEN 1 AND ?", (now,))

    def save_verification_history(self, incident: Mapping, events: Iterable[Mapping]) -> None:
        """Atomically retain an incident projection and idempotent factual events."""
        with self._transaction() as connection:
            connection.execute(
                """INSERT INTO verification_incidents(incident_id, guild_id, user_id, record)
                   VALUES (?, ?, ?, ?) ON CONFLICT(incident_id)
                   DO UPDATE SET record = excluded.record""",
                (incident["incident_id"], int(incident["guild_id"]), int(incident["user_id"]),
                 json.dumps({key: value for key, value in incident.items()
                             if key not in {"incident_id", "guild_id", "user_id"}}, separators=(",", ":"))),
            )
            connection.executemany(
                """INSERT INTO verification_events(event_id, incident_id, record)
                   VALUES (?, ?, ?) ON CONFLICT(event_id) DO NOTHING""",
                [(event["event_id"], incident["incident_id"], json.dumps(
                    {key: value for key, value in event.items() if key not in {"event_id", "incident_id"}},
                    separators=(",", ":")))
                 for event in events],
            )

    def export_verification_history(self, guild_id: int) -> dict:
        with self._connection() as connection:
            connection.execute("BEGIN")
            incidents = [{**json.loads(row["record"]), "incident_id": row["incident_id"],
                          "guild_id": str(row["guild_id"]), "user_id": str(row["user_id"])}
                         for row in connection.execute(
                "SELECT * FROM verification_incidents WHERE guild_id = ? ORDER BY incident_id",
                (guild_id,),
            )]
            events = [{**json.loads(row["record"]), "event_id": row["event_id"], "incident_id": row["incident_id"]}
                      for row in connection.execute(
                """SELECT e.* FROM verification_events e JOIN verification_incidents i
                   ON e.incident_id = i.incident_id WHERE i.guild_id = ? ORDER BY e.event_id""",
                (guild_id,),
            )]
        return {"incidents": incidents, "events": events, "coverage": {
            "earliest_capture_at": min((row["captured_at"] for row in incidents), default=None),
            "adopted_incidents": sum(row.get("history_origin") == "adopted_active_state" for row in incidents),
            "prior_completed_history_available": False,
            "read_at": datetime.now(timezone.utc).isoformat(),
        }}

    def redact_verification_user_context(self, user_id: int) -> None:
        """Remove optional profile/activity snapshots, retaining verification facts."""
        with self._transaction() as connection:
            connection.execute(
                """UPDATE verification_incidents
                   SET record = json_set(record, '$.profile', NULL, '$.activity', NULL)
                   WHERE user_id = ?""",
                (user_id,),
            )

    def delete_verification_history(self, *, user_id: int | None = None, guild_id: int | None = None) -> None:
        if (user_id is None) == (guild_id is None):
            raise ValueError("specify exactly one privacy scope")
        with self._transaction() as connection:
            if guild_id is not None:
                connection.execute("DELETE FROM verification_incidents WHERE guild_id = ?", (guild_id,))
            else:
                connection.execute("DELETE FROM verification_incidents WHERE user_id = ?", (user_id,))
                # A moderator can also occur on another member's retained incident.
                for row in connection.execute("SELECT incident_id, record FROM verification_incidents").fetchall():
                    record = json.loads(row["record"])
                    changed = False
                    for key in ("enrollment_moderator", "completion_moderator"):
                        if record.get(key) == str(user_id):
                            record[key] = None
                            changed = True
                    if changed:
                        record["completion_reason"] = None
                        connection.execute("UPDATE verification_incidents SET record = ? WHERE incident_id = ?",
                                           (json.dumps(record), row["incident_id"]))

    def export_detection_history(self, guild_id: int) -> list[dict]:
        """Export retained case context without message content or media."""
        with self._connection() as connection:
            connection.execute("BEGIN")
            records = []
            for row in connection.execute(
                """SELECT c.case_id, c.guild_id, c.user_id, c.status, c.created_at,
                          c.resolved_at, c.resolution, c.moderator_id, s.display_name,
                          s.account_created_at, s.guild_joined_at, s.account_snapshot,
                          s.activity_summary, s.context_captured_at
                   FROM detection_cases c LEFT JOIN detection_case_subjects s
                   ON c.case_id = s.case_id WHERE c.guild_id = ? ORDER BY c.created_at, c.case_id""",
                (guild_id,),
            ):
                record = dict(row)
                for key in ("guild_id", "user_id", "moderator_id"):
                    record[key] = str(record[key]) if record[key] is not None else None
                for key in ("created_at", "resolved_at", "account_created_at", "guild_joined_at", "context_captured_at"):
                    record[key] = _from_timestamp(record[key]).isoformat() if record[key] is not None else None
                for key in ("account_snapshot", "activity_summary"):
                    record[key] = json.loads(record[key]) if record[key] is not None else None
                record["signals"] = [
                    {**dict(signal), "decisive": bool(signal["decisive"])}
                    for signal in connection.execute(
                        "SELECT detector, reason, action, decisive FROM detection_signals "
                        "WHERE case_id = ? ORDER BY message_sequence, position", (row["case_id"],))
                ]
                records.append(record)
        return records

    def _copy_joinwatch_history(
        self, connection: sqlite3.Connection, guild_id: int, payload: str
    ) -> None:
        """Copy one legacy JSON document into rows."""
        if connection.execute(
            "SELECT 1 FROM joinwatch_history_meta WHERE guild_id = ?",
            (guild_id,),
        ).fetchone() is not None:
            return
        try:
            document = json.loads(payload)
        except json.JSONDecodeError as error:
            raise ValueError(f"joinwatch history for guild {guild_id} is not valid JSON") from error
        if not isinstance(document, dict):
            raise TypeError(f"joinwatch history for guild {guild_id} is not a document")
        observations = document.get("observations", {})
        sources = document.get("sources", [])
        if not isinstance(observations, dict) or not isinstance(sources, list):
            raise TypeError(f"joinwatch history for guild {guild_id} is not a document")
        revision = document.get("revision", 0)
        import_revision = document.get("import_revision", 0)
        if (
            isinstance(revision, bool) or not isinstance(revision, int)
            or isinstance(import_revision, bool) or not isinstance(import_revision, int)
        ):
            raise TypeError(f"joinwatch history revisions for guild {guild_id} are invalid")
        connection.execute(
            """INSERT INTO joinwatch_history_meta (guild_id, revision, import_revision)
               VALUES (?, ?, ?)""",
            (guild_id, revision, import_revision),
        )
        for position, source in enumerate(sources):
            connection.execute(
                """INSERT INTO joinwatch_history_sources (
                       guild_id, position, source, generated_at, range_start, range_end, complete
                   ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (guild_id, position, *_history_source_fields(source, guild_id)),
            )
        copied_ids: list[int] = []
        for key, row in observations.items():
            if not isinstance(key, str) or not isinstance(row, dict):
                raise TypeError(f"joinwatch history for guild {guild_id} has an invalid observation")
            try:
                user_id = int(key)
            except ValueError as error:
                raise ValueError(
                    f"joinwatch history for guild {guild_id} has an invalid observation"
                ) from error
            if "first_joined_at" not in row:
                raise ValueError(f"joinwatch history for guild {guild_id} has an invalid observation")
            connection.execute(
                """INSERT INTO joinwatch_observations (
                       guild_id, user_id, first_joined_at, imported
                   ) VALUES (?, ?, ?, ?)""",
                (
                    guild_id,
                    user_id,
                    _canonical_join_time(_parse_join_time(row["first_joined_at"])),
                    int(bool(row.get("imported"))),
                ),
            )
            copied_ids.append(user_id)
        copied = connection.execute(
            "SELECT COUNT(*) FROM joinwatch_observations WHERE guild_id = ?",
            (guild_id,),
        ).fetchone()[0]
        source_count = connection.execute(
            "SELECT COUNT(*) FROM joinwatch_history_sources WHERE guild_id = ?",
            (guild_id,),
        ).fetchone()[0]
        if copied != len(observations) or source_count != len(sources) or len(copied_ids) != len(set(copied_ids)):
            raise ValueError(
                f"joinwatch history copy for guild {guild_id} counted {copied} observations, "
                f"expected {len(observations)}"
            )

    def _ensure_history_meta(self, connection: sqlite3.Connection, guild_id: int) -> sqlite3.Row:
        connection.execute(
            """INSERT INTO joinwatch_history_meta (guild_id, revision, import_revision)
               VALUES (?, 0, 0)
               ON CONFLICT(guild_id) DO NOTHING""",
            (guild_id,),
        )
        return connection.execute(
            "SELECT revision, import_revision FROM joinwatch_history_meta WHERE guild_id = ?",
            (guild_id,),
        ).fetchone()

    def _history_sources(self, connection: sqlite3.Connection, guild_id: int) -> list[dict[str, object]]:
        return [
            {
                "source": row["source"],
                "generated_at": row["generated_at"],
                "range_start": row["range_start"],
                "range_end": row["range_end"],
                "complete": bool(row["complete"]),
            }
            for row in connection.execute(
                """SELECT source, generated_at, range_start, range_end, complete
                   FROM joinwatch_history_sources WHERE guild_id = ? ORDER BY position""",
                (guild_id,),
            )
        ]

    def record_first_join(self, guild_id: int, user_id: int, joined_at: datetime) -> bool:
        """Record a member's earliest live join. See Honeypot stored data."""
        stamp = _canonical_join_time(joined_at)
        member_id = int(user_id)
        with self._transaction() as connection:
            existing = connection.execute(
                "SELECT 1 FROM joinwatch_observations WHERE guild_id = ? AND user_id = ?",
                (guild_id, member_id),
            ).fetchone()
            if existing is not None:
                return False
            count = connection.execute(
                "SELECT COUNT(*) FROM joinwatch_observations WHERE guild_id = ?",
                (guild_id,),
            ).fetchone()[0]
            if count >= JOINWATCH_HISTORY_ACCOUNT_LIMIT:
                raise ValueError(discord_text("honeypot_detection.case_storage.history_account_limit_reached_no_observations_were"))
            connection.execute(
                """INSERT INTO joinwatch_observations (
                       guild_id, user_id, first_joined_at, imported
                   ) VALUES (?, ?, ?, 0)""",
                (guild_id, member_id, stamp),
            )
            self._ensure_history_meta(connection, guild_id)
            connection.execute(
                "UPDATE joinwatch_history_meta SET revision = revision + 1 WHERE guild_id = ?",
                (guild_id,),
            )
        return True

    def set_raid(self, guild_id, enabled, since):
        with self._transaction() as db:
            if enabled:
                inserted = db.execute("INSERT OR IGNORE INTO joinwatch_raids (guild_id) VALUES (?)", (guild_id,))
                if inserted.rowcount:
                    db.execute("""INSERT OR IGNORE INTO joinwatch_raid_members (guild_id, user_id, joined)
                        SELECT guild_id, user_id, CAST(strftime('%s', first_joined_at) AS INTEGER)
                        FROM joinwatch_observations WHERE guild_id=? AND imported=0 AND first_joined_at>=?""",
                        (guild_id, _canonical_join_time(since)))
            else:
                until = db.execute("SELECT active_until FROM joinwatch_raids WHERE guild_id=?", (guild_id,)).fetchone()
                db.execute("DELETE FROM joinwatch_raids WHERE guild_id=?", (guild_id,))
                db.execute("DELETE FROM joinwatch_raid_members WHERE guild_id=?", (guild_id,))
                if until and until[0]:
                    _raid_notice(db, guild_id, RAID_NOTICE_ENDED)

    def expired_raids(self, now):
        with self._connection() as db:
            return {row[0] for row in db.execute(
                "SELECT guild_id FROM joinwatch_raids WHERE active_until BETWEEN 1 AND ?", (now,)
            )}

    def end_expired_raid(self, guild_id, now):
        with self._transaction() as db:
            ended = db.execute(
                "UPDATE joinwatch_raids SET active_until=0 WHERE guild_id=? AND active_until BETWEEN 1 AND ?",
                (guild_id, now),
            ).rowcount
            if ended:
                _raid_notice(db, guild_id, RAID_NOTICE_ENDED)
            return bool(ended)

    def pending_raid_notices(self):
        with self._connection() as db:
            return tuple(db.execute("SELECT id, guild_id, message FROM joinwatch_raid_notices ORDER BY id"))

    def acknowledge_raid_notice(self, notice_id):
        with self._transaction() as db:
            db.execute("DELETE FROM joinwatch_raid_notices WHERE id=?", (notice_id,))

    def raid_until(self, guild_id):
        with self._connection() as db:
            row = db.execute("SELECT active_until FROM joinwatch_raids WHERE guild_id=?", (guild_id,)).fetchone()
            return row[0] if row else None

    def observe_raid_join(self, guild_id, user_id, *, observed, earliest, backfill_from, extend_until, group_matches):
        with self._transaction() as db:
            row = db.execute("SELECT active_until FROM joinwatch_raids WHERE guild_id=?", (guild_id,)).fetchone()
            if row is None:
                return group_matches, False
            until = row[0]
            db.execute("DELETE FROM joinwatch_raid_members WHERE guild_id=? AND state!='queued' AND joined<?",
                       (guild_id, earliest))
            db.execute("""INSERT INTO joinwatch_raid_members (guild_id,user_id,joined,arrival_token) VALUES (?,?,?,hex(randomblob(16)))
                ON CONFLICT(guild_id,user_id) DO UPDATE SET joined=MAX(joined,excluded.joined),
                arrival_token=excluded.arrival_token, state=CASE WHEN state='handled' THEN 'observed' ELSE state END""",
                       (guild_id, user_id, observed))
            if extend_until is not None:
                db.execute("UPDATE joinwatch_raids SET active_until=MAX(active_until,?) WHERE guild_id=?",
                           (extend_until, guild_id))
                if backfill_from is not None and observed >= until:
                    if until:
                        _raid_notice(db, guild_id, RAID_NOTICE_ENDED)
                    _raid_notice(db, guild_id, RAID_NOTICE_DETECTED)
                    db.execute("""INSERT OR IGNORE INTO joinwatch_raid_members (guild_id, user_id, joined)
                        SELECT guild_id, user_id, CAST(strftime('%s', first_joined_at) AS INTEGER)
                        FROM joinwatch_observations WHERE guild_id=? AND imported=0 AND first_joined_at BETWEEN ? AND ?""",
                        (guild_id, _canonical_join_time(datetime.fromtimestamp(backfill_from, timezone.utc)),
                         _canonical_join_time(datetime.fromtimestamp(observed, timezone.utc))))
                    db.execute("""UPDATE joinwatch_raid_members SET state='queued'
                        WHERE guild_id=? AND state='observed' AND joined BETWEEN ? AND ?""", (guild_id, backfill_from, observed))
                until = max(until, extend_until)
            if observed < until:
                db.execute("UPDATE joinwatch_raid_members SET state='queued' WHERE guild_id=? AND user_id=? AND state='observed'",
                           (guild_id, user_id))

            if group_matches:
                reserved = {row[0] for row in db.execute(
                    "SELECT user_id FROM joinwatch_raid_members WHERE guild_id=? AND state IN ('queued','handled')", (guild_id,))}
                group_matches = tuple(uid for uid in group_matches if uid not in reserved)
            return group_matches, observed < until

    def queued_raid_arrival(self, guild_id, user_id):
        with self._connection() as db:
            row = db.execute("SELECT arrival_token FROM joinwatch_raid_members WHERE guild_id=? AND user_id=? AND state='queued'",
                              (guild_id, user_id)).fetchone()
            return row[0] if row else None

    def prune_raid_members(self, guild_id, earliest):
        with self._transaction() as db:
            db.execute("DELETE FROM joinwatch_raid_members WHERE guild_id=? AND state!='queued' AND joined<?", (guild_id, earliest))

    def raid_queue(self, guild_id):
        with self._connection() as db:
            return tuple(row[0] for row in db.execute("""SELECT user_id FROM joinwatch_raid_members
                WHERE guild_id=? AND state='queued' ORDER BY joined,user_id""", (guild_id,)))

    def finish_raid_member(self, guild_id, user_id, arrival_token):
        with self._transaction() as db:
            db.execute("UPDATE joinwatch_raid_members SET state='handled' WHERE guild_id=? AND user_id=? AND state='queued' AND arrival_token=?",
                       (guild_id, user_id, arrival_token))

    def observations_since(
        self, guild_id: int, since: datetime
    ) -> tuple[tuple[int, str], ...]:
        """Return joins at or after `since`, ordered by time. See Honeypot stored data."""
        stamp = _canonical_join_time(since)
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT user_id, first_joined_at FROM joinwatch_observations
                   WHERE guild_id = ? AND first_joined_at >= ?
                   ORDER BY first_joined_at, user_id""",
                (guild_id, stamp),
            ).fetchall()
        return tuple((int(row["user_id"]), row["first_joined_at"]) for row in rows)

    def count_observations(self, guild_id: int) -> int:
        """Count retained joins without loading the history payloads."""
        with self._connection() as connection:
            return connection.execute(
                "SELECT COUNT(*) FROM joinwatch_observations WHERE guild_id = ?",
                (guild_id,),
            ).fetchone()[0]

    def all_observations(self, guild_id: int) -> dict:
        """Assemble the history document from rows. See Honeypot stored data."""
        with self._connection() as connection:
            meta = connection.execute(
                "SELECT revision, import_revision FROM joinwatch_history_meta WHERE guild_id = ?",
                (guild_id,),
            ).fetchone()
            sources = self._history_sources(connection, guild_id)
            observations = {
                str(row["user_id"]): {
                    "first_joined_at": row["first_joined_at"],
                    "imported": bool(row["imported"]),
                }
                for row in connection.execute(
                    """SELECT user_id, first_joined_at, imported FROM joinwatch_observations
                       WHERE guild_id = ? ORDER BY user_id""",
                    (guild_id,),
                )
            }
        return {
            "version": 1,
            "revision": 0 if meta is None else int(meta["revision"]),
            "import_revision": 0 if meta is None else int(meta["import_revision"]),
            "sources": sources,
            "observations": observations,
        }

    def import_observations(self, guild_id: int, normalized: Mapping) -> dict:
        """Merge a normalized import. See Honeypot stored data."""
        incoming_sources = list(normalized["sources"])
        incoming_observations = dict(normalized["observations"])
        with self._transaction() as connection:
            meta = self._ensure_history_meta(connection, guild_id)
            changed = False
            sources = self._history_sources(connection, guild_id)
            for source in incoming_sources:
                fields = _history_source_fields(source, guild_id)
                comparable = {
                    "source": fields[0],
                    "generated_at": fields[1],
                    "range_start": fields[2],
                    "range_end": fields[3],
                    "complete": bool(fields[4]),
                }
                if comparable in sources:
                    continue
                if len(sources) >= JOINWATCH_HISTORY_SOURCE_LIMIT:
                    raise ValueError(
                        discord_text("honeypot_detection.case_storage.history_source_limit_reached_review_retained_history")
                    )
                connection.execute(
                    """INSERT INTO joinwatch_history_sources (
                           guild_id, position, source, generated_at, range_start, range_end, complete
                       ) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (guild_id, len(sources), *fields),
                )
                sources.append(comparable)
                changed = True
            count = connection.execute(
                "SELECT COUNT(*) FROM joinwatch_observations WHERE guild_id = ?",
                (guild_id,),
            ).fetchone()[0]
            for key, row in incoming_observations.items():
                user_id = int(key)
                incoming_at = _parse_join_time(row["first_joined_at"])
                current = connection.execute(
                    """SELECT first_joined_at, imported FROM joinwatch_observations
                       WHERE guild_id = ? AND user_id = ?""",
                    (guild_id, user_id),
                ).fetchone()
                imported = int(bool(row.get("imported")))
                if current is None:
                    if count >= JOINWATCH_HISTORY_ACCOUNT_LIMIT:
                        raise ValueError(
                            discord_text("honeypot_detection.case_storage.history_account_limit_reached_no_observations_were")
                        )
                    connection.execute(
                        """INSERT INTO joinwatch_observations (
                               guild_id, user_id, first_joined_at, imported
                           ) VALUES (?, ?, ?, ?)""",
                        (guild_id, user_id, _canonical_join_time(incoming_at), imported),
                    )
                    count += 1
                    changed = True
                    continue
                if incoming_at < _parse_join_time(current["first_joined_at"]):
                    connection.execute(
                        """UPDATE joinwatch_observations
                           SET first_joined_at = ?, imported = ?
                           WHERE guild_id = ? AND user_id = ?""",
                        (_canonical_join_time(incoming_at), imported, guild_id, user_id),
                    )
                    changed = True
                elif imported and not current["imported"]:
                    connection.execute(
                        """UPDATE joinwatch_observations SET imported = 1
                           WHERE guild_id = ? AND user_id = ?""",
                        (guild_id, user_id),
                    )
                    changed = True
            revision = int(meta["revision"])
            import_revision = int(meta["import_revision"])
            if changed:
                revision += 1
                import_revision += 1
                connection.execute(
                    """UPDATE joinwatch_history_meta
                       SET revision = ?, import_revision = ? WHERE guild_id = ?""",
                    (revision, import_revision, guild_id),
                )
        return {
            "imported": len(incoming_observations),
            "total": count,
            "revision": revision,
            **incoming_sources[0],
        }

    def prune_live_observations(self, guild_id: int, cutoff: datetime) -> int:
        """Delete non-imported joins older than `cutoff`. See Honeypot stored data."""
        stamp = _canonical_join_time(cutoff)
        with self._transaction() as connection:
            deleted = connection.execute(
                """DELETE FROM joinwatch_observations
                   WHERE guild_id = ? AND imported = 0 AND first_joined_at < ?""",
                (guild_id, stamp),
            )
            if deleted.rowcount:
                self._ensure_history_meta(connection, guild_id)
                connection.execute(
                    "UPDATE joinwatch_history_meta SET revision = revision + 1 WHERE guild_id = ?",
                    (guild_id,),
                )
        return int(deleted.rowcount)

    def delete_observation(self, guild_id: int, user_id: int) -> None:
        """Delete one account's first join. See Honeypot stored data."""
        member_id = int(user_id)
        with self._transaction() as connection:
            connection.execute("DELETE FROM joinwatch_raid_members WHERE guild_id=? AND user_id=?", (guild_id, member_id))
            deleted = connection.execute(
                "DELETE FROM joinwatch_observations WHERE guild_id = ? AND user_id = ?",
                (guild_id, member_id),
            )
            if deleted.rowcount == 0:
                return
            self._ensure_history_meta(connection, guild_id)
            connection.execute(
                """UPDATE joinwatch_history_meta
                   SET revision = revision + 1, import_revision = import_revision + 1
                   WHERE guild_id = ?""",
                (guild_id,),
            )

    def get_joinwatch_observation(self, guild_id: int, user_id: int) -> dict | None:
        """Read one retained join. See Honeypot stored data."""
        with self._connection() as connection:
            row = connection.execute(
                """SELECT first_joined_at, imported FROM joinwatch_observations
                   WHERE guild_id = ? AND user_id = ?""",
                (guild_id, int(user_id)),
            ).fetchone()
        if row is None:
            return None
        return {"first_joined_at": row["first_joined_at"], "imported": bool(row["imported"])}

    def get_joinwatch_waves(self, guild_id: int) -> dict[str, dict]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT wave_id, record FROM joinwatch_waves WHERE guild_id = ?",
                (guild_id,),
            ).fetchall()
        return {row["wave_id"]: json.loads(row["record"]) for row in rows}

    def save_joinwatch_wave(self, guild_id: int, record: Mapping) -> None:
        wave_id = record["id"]
        if not isinstance(wave_id, str) or not wave_id:
            raise ValueError("wave identity must be a non-empty string")
        serialized = json.dumps(_json_value(record), separators=(",", ":"))
        with self._wave_transaction(guild_id) as connection:
            connection.execute(
                """INSERT INTO joinwatch_waves (guild_id, wave_id, record)
                   VALUES (?, ?, ?)
                   ON CONFLICT(guild_id, wave_id) DO UPDATE SET record = excluded.record""",
                (guild_id, wave_id, serialized),
            )
            self._retract_wave_guests(connection, guild_id, record)

    @staticmethod
    def _retract_wave_guests(connection: sqlite3.Connection, guild_id: int, record: Mapping) -> None:
        """Correct each confirmed rollback once, on its original enrollment day."""
        for entry in record.get("entries", {}).values():
            if entry.get("status") != "released":
                continue
            identity = (guild_id, entry.get("incident_id"))
            row = connection.execute(
                """SELECT occurred_at FROM public_wave_enrollments
                   WHERE guild_id = ? AND enrollment_id = ? AND rolled_back = 0""",
                identity,
            ).fetchone()
            if row is None:
                continue
            connection.execute(
                "UPDATE public_wave_enrollments SET rolled_back = 1 "
                "WHERE guild_id = ? AND enrollment_id = ?",
                identity,
            )
            connection.execute(
                """UPDATE public_daily_stats SET wave_guests = wave_guests - 1
                   WHERE guild_id = ? AND date_utc = ?""",
                (guild_id, _from_timestamp(row["occurred_at"]).date().isoformat()),
            )

    def detach_joinwatch_wave_message(
        self, guild_id: int, wave_id: str, channel_id: int, message_id: int
    ) -> None:
        """Forget only the panel Discord rejected, even if a replacement was attached mid-edit."""
        with self._wave_transaction(guild_id) as connection:
            connection.execute(
                """UPDATE joinwatch_waves
                   SET record = json_remove(record, '$.channel_id', '$.message_id')
                   WHERE guild_id = ? AND wave_id = ?
                     AND json_extract(record, '$.channel_id') = ?
                     AND json_extract(record, '$.message_id') = ?""",
                (guild_id, wave_id, channel_id, message_id),
            )

    def delete_joinwatch_wave(self, guild_id: int, wave_id: str) -> None:
        with self._wave_transaction(guild_id) as connection:
            connection.execute(
                "DELETE FROM joinwatch_waves WHERE guild_id = ? AND wave_id = ?",
                (guild_id, wave_id),
            )

    def clear_joinwatch_auxiliary(self, guild_id: int) -> None:
        """Delete auxiliary history and waves, leaving punishments and stats alone."""
        with self._wave_transaction(guild_id) as connection:
            connection.execute("DELETE FROM joinwatch_raid_notices WHERE guild_id=?", (guild_id,))
            connection.execute("DELETE FROM joinwatch_raids WHERE guild_id=?", (guild_id,))
            connection.execute("DELETE FROM joinwatch_raid_members WHERE guild_id=?", (guild_id,))
            connection.execute("DELETE FROM joinwatch_observations WHERE guild_id = ?", (guild_id,))
            connection.execute("DELETE FROM joinwatch_history_sources WHERE guild_id = ?", (guild_id,))
            connection.execute("DELETE FROM joinwatch_history_meta WHERE guild_id = ?", (guild_id,))
            connection.execute("DELETE FROM joinwatch_waves WHERE guild_id = ?", (guild_id,))

    def get(self, guild_id: int, user_id: int, kind: str) -> dict | None:
        """Read one JoinWatch live row. See Honeypot stored data."""
        _require_live_kind(kind)
        with self._connection() as connection:
            row = connection.execute(
                """SELECT payload FROM joinwatch_live_state
                   WHERE guild_id = ? AND user_id = ? AND kind = ?""",
                (guild_id, int(user_id), kind),
            ).fetchone()
        return None if row is None else json.loads(row["payload"])

    def rows_for_member(self, guild_id: int, user_id: int) -> dict[str, dict]:
        """Read every live row for one member. See Honeypot stored data."""
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT kind, payload FROM joinwatch_live_state
                   WHERE guild_id = ? AND user_id = ?""",
                (guild_id, int(user_id)),
            ).fetchall()
        return {row["kind"]: json.loads(row["payload"]) for row in rows}

    def is_verified(self, guild_id: int, user_id: int) -> bool:
        """Report whether this member has a verified row. See Honeypot stored data."""
        with self._connection() as connection:
            row = connection.execute(
                """SELECT 1 FROM joinwatch_live_state
                   WHERE guild_id = ? AND user_id = ? AND kind = 'verified'""",
                (guild_id, int(user_id)),
            ).fetchone()
        return row is not None

    def upsert(
        self,
        guild_id: int,
        user_id: int,
        kind: str,
        payload: Mapping,
        *,
        expected_incident_id: str | None = None,
        compare: bool = False,
    ) -> bool:
        """Write one live row. A compare refuses a different incident. See Honeypot stored data."""
        _require_live_kind(kind)
        incident_id, role_id, due_at, encoded = _live_columns(kind, payload)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                if compare:
                    current = connection.execute(
                        """SELECT incident_id FROM joinwatch_live_state
                           WHERE guild_id = ? AND user_id = ? AND kind = ?""",
                        (guild_id, int(user_id), kind),
                    ).fetchone()
                    if current is None or current["incident_id"] != expected_incident_id:
                        connection.rollback()
                        return False
                connection.execute(
                    """INSERT INTO joinwatch_live_state (
                           guild_id, user_id, kind, incident_id, role_id, due_at, payload
                       ) VALUES (?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(guild_id, user_id, kind) DO UPDATE SET
                           incident_id = excluded.incident_id,
                           role_id = excluded.role_id,
                           due_at = excluded.due_at,
                           payload = excluded.payload""",
                    (guild_id, int(user_id), kind, incident_id, role_id, due_at, encoded),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return True

    def delete(
        self,
        guild_id: int,
        user_id: int,
        kind: str,
        expected_incident_id: str | None = None,
        compare: bool = False,
    ) -> bool:
        """Delete one live row. A compare refuses a different incident. See Honeypot stored data."""
        _require_live_kind(kind)
        with self._connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                if compare:
                    current = connection.execute(
                        """SELECT incident_id FROM joinwatch_live_state
                           WHERE guild_id = ? AND user_id = ? AND kind = ?""",
                        (guild_id, int(user_id), kind),
                    ).fetchone()
                    if current is None or current["incident_id"] != expected_incident_id:
                        connection.rollback()
                        return False
                connection.execute(
                    """DELETE FROM joinwatch_live_state
                       WHERE guild_id = ? AND user_id = ? AND kind = ?""",
                    (guild_id, int(user_id), kind),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return True

    def list_open(self, guild_id: int) -> dict[str, dict[str, dict]]:
        """List pending rows for the timer and restore. See Honeypot stored data."""
        maps = {kind: {} for kind in _OPEN_KINDS}
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT user_id, kind, payload FROM joinwatch_live_state
                   WHERE guild_id = ? AND kind IN ('pending_role', 'pending_assignment')
                   ORDER BY user_id""",
                (guild_id,),
            ).fetchall()
        for row in rows:
            maps[row["kind"]][str(row["user_id"])] = json.loads(row["payload"])
        return maps

    def counts(self, guild_id: int) -> dict[str, int]:
        """Count live rows by kind. See Honeypot stored data."""
        totals = dict.fromkeys(_LIVE_KINDS, 0)
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT kind, COUNT(*) AS total FROM joinwatch_live_state
                   WHERE guild_id = ? GROUP BY kind""",
                (guild_id,),
            ).fetchall()
        for row in rows:
            if row["kind"] in totals:
                totals[row["kind"]] = int(row["total"])
        return totals

    def config_maps(self, guild_id: int) -> dict[str, dict[str, dict]]:
        """Return the three Config-shaped live maps. See Honeypot stored data."""
        maps = {kind: {} for kind in _LIVE_KINDS}
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT user_id, kind, payload FROM joinwatch_live_state
                   WHERE guild_id = ? ORDER BY kind, user_id""",
                (guild_id,),
            ).fetchall()
        for row in rows:
            maps[row["kind"]][str(row["user_id"])] = json.loads(row["payload"])
        return maps

    def live_guild_ids(self, user_id: int) -> list[int]:
        """List guilds that still have live rows for one member. See Honeypot stored data."""
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT DISTINCT guild_id FROM joinwatch_live_state
                   WHERE user_id = ? ORDER BY guild_id""",
                (int(user_id),),
            ).fetchall()
        return [int(row["guild_id"]) for row in rows]

    def pending_guild_ids(self) -> list[int]:
        """List guilds that still have pending live rows. See Honeypot stored data."""
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT DISTINCT guild_id FROM joinwatch_live_state
                   WHERE kind IN ('pending_role', 'pending_assignment')
                   ORDER BY guild_id"""
            ).fetchall()
        return [int(row["guild_id"]) for row in rows]

    def delete_guild(self, guild_id: int) -> None:
        """Delete one guild's live rows. See Honeypot stored data."""
        with self._transaction() as connection:
            connection.execute(
                "DELETE FROM joinwatch_live_state WHERE guild_id = ?",
                (guild_id,),
            )

    def redact_joinwatch_live_user_context(self, user_id: int) -> None:
        """Clear optional snapshots from live JoinWatch rows."""
        with self._transaction() as connection:
            connection.execute(
                """UPDATE joinwatch_live_state
                   SET payload = json_set(payload, '$.history.profile', NULL,
                                          '$.history.activity', NULL)
                   WHERE user_id = ? AND json_type(payload, '$.history') = 'object'""",
                (int(user_id),),
            )

    def record_daily_stat(
        self,
        guild_id: int,
        occurred_at: datetime,
        metric: str,
    ) -> None:
        if metric not in DAILY_STATS_METRICS:
            raise ValueError(f"unknown daily statistic: {metric}")
        _to_timestamp(occurred_at)
        date_key = occurred_at.astimezone(timezone.utc).date().isoformat()
        with self._transaction() as connection:
            connection.execute(
                f"""INSERT INTO public_daily_stats (guild_id, date_utc, {metric})
                    VALUES (?, ?, 1)
                    ON CONFLICT(guild_id, date_utc) DO UPDATE SET
                        {metric} = {metric} + 1""",
                (guild_id, date_key),
            )

    def record_wave_enrollment(
        self,
        guild_id: int,
        occurred_at: datetime,
        enrollment_id: str,
    ) -> bool:
        """Count a successful historical-wave enrollment once, even after restart.

        The caller supplies the stable enrollment identity and original role-success
        time, only after a new, non-test wave restriction is active.
        """
        if not enrollment_id:
            raise ValueError("wave enrollment identity must not be empty")
        timestamp = _to_timestamp(occurred_at)
        date_key = occurred_at.astimezone(timezone.utc).date().isoformat()
        with self._transaction() as connection:
            inserted = connection.execute(
                """INSERT INTO public_wave_enrollments
                   (guild_id, enrollment_id, occurred_at) VALUES (?, ?, ?)
                   ON CONFLICT(guild_id, enrollment_id) DO NOTHING""",
                (guild_id, enrollment_id, timestamp),
            )
            if inserted.rowcount == 0:
                return False
            connection.execute(
                """INSERT INTO public_daily_stats (guild_id, date_utc, wave_guests)
                   VALUES (?, ?, 1)
                   ON CONFLICT(guild_id, date_utc) DO UPDATE SET
                       wave_guests = wave_guests + 1""",
                (guild_id, date_key),
            )
        return True

    def observe_daily_stats_day(self, guild_id: int, date_utc: date) -> None:
        with self._transaction() as connection:
            connection.execute(
                """INSERT INTO public_daily_stats (guild_id, date_utc)
                   VALUES (?, ?)
                   ON CONFLICT(guild_id, date_utc) DO NOTHING""",
                (guild_id, date_utc.isoformat()),
            )

    def get_daily_stats(self, guild_id: int, date_utc: date) -> DailyStatsSnapshot:
        with self._connection() as connection:
            row = connection.execute(
                """SELECT * FROM public_daily_stats
                   WHERE guild_id = ? AND date_utc = ?""",
                (guild_id, date_utc.isoformat()),
            ).fetchone()
        if row is None:
            return DailyStatsSnapshot(guild_id=guild_id, date_utc=date_utc)
        return DailyStatsSnapshot(
            guild_id=guild_id,
            date_utc=date.fromisoformat(row["date_utc"]),
            observed=True,
            detections=row["detections"],
            automated_bans=row["automated_bans"],
            manual_bans=row["manual_bans"],
            shadowbans=row["shadowbans"],
            joinwatch_bans=row["joinwatch_bans"],
            wave_guests=row["wave_guests"],
            published_at=(
                _from_timestamp(row["published_at"])
                if row["published_at"] is not None
                else None
            ),
            publication_channel_id=row["publication_channel_id"],
            publication_message_id=row["publication_message_id"],
        )

    def record_daily_stats_publication(
        self,
        guild_id: int,
        date_utc: date,
        published_at: datetime,
        *,
        channel_id: int,
        message_id: int,
    ) -> None:
        published_timestamp = _to_timestamp(published_at)
        with self._transaction() as connection:
            connection.execute(
                """INSERT INTO public_daily_stats
                       (guild_id, date_utc, published_at,
                        publication_channel_id, publication_message_id)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(guild_id, date_utc) DO UPDATE SET
                       published_at = excluded.published_at,
                       publication_channel_id = excluded.publication_channel_id,
                       publication_message_id = excluded.publication_message_id""",
                (
                    guild_id,
                    date_utc.isoformat(),
                    published_timestamp,
                    channel_id,
                    message_id,
                ),
            )

    @staticmethod
    def _timeline_logical_key(
        case_id: str,
        kind: str,
        message_sequence: int,
        chunk_index: int,
    ) -> str:
        if not kind:
            raise ValueError("timeline publication kind must not be empty")
        if message_sequence < 0 or chunk_index < 0:
            raise ValueError("timeline publication positions must be non-negative")
        key = f"case:{case_id}:{kind}"
        if message_sequence:
            key += f":{message_sequence}"
        if chunk_index:
            key += f":{chunk_index}"
        return key

    def ensure_projection_endpoint(self, case_id: str) -> ProjectionEndpointRecord:
        with self._transaction() as connection:
            if connection.execute(
                "SELECT 1 FROM detection_case_deletions WHERE case_id = ?",
                (case_id,),
            ).fetchone() is not None:
                raise KeyError(case_id)
            connection.execute(
                """INSERT OR IGNORE INTO detection_projection_endpoints(case_id)
                   VALUES (?)""",
                (case_id,),
            )
            row = connection.execute(
                "SELECT * FROM detection_projection_endpoints WHERE case_id = ?",
                (case_id,),
            ).fetchone()
        if row is None:
            raise KeyError(case_id)
        return self._projection_endpoint_from_row(row)


    def activate_projection_endpoint(
        self,
        case_id: str,
        *,
        parent_channel_id: int,
        summary_message_id: int,
        thread_id: int,
        projected_revision: int,
        verified_at: datetime,
    ) -> ProjectionEndpointRecord:
        self.ensure_projection_endpoint(case_id)
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE detection_projection_endpoints
                   SET parent_channel_id = ?, summary_message_id = ?, thread_id = ?,
                       state = 'active', projected_revision = ?, last_verified_at = ?,
                       last_error = NULL
                   WHERE case_id = ?
                     AND NOT EXISTS (
                         SELECT 1 FROM detection_case_deletions deletion
                         WHERE deletion.case_id = detection_projection_endpoints.case_id
                     )""",
                (
                    parent_channel_id,
                    summary_message_id,
                    thread_id,
                    projected_revision,
                    _to_timestamp(verified_at),
                    case_id,
                ),
            )
            if cursor.rowcount != 1:
                raise KeyError(case_id)
            row = connection.execute(
                "SELECT * FROM detection_projection_endpoints WHERE case_id = ?",
                (case_id,),
            ).fetchone()
        return self._projection_endpoint_from_row(row)

    def ensure_timeline_publication(
        self,
        case_id: str,
        *,
        kind: str,
        message_sequence: int = 0,
        chunk_index: int = 0,
    ) -> TimelinePublicationRecord:
        logical_key = self._timeline_logical_key(
            case_id, kind, message_sequence, chunk_index
        )
        with self._transaction() as connection:
            if connection.execute(
                "SELECT 1 FROM detection_case_deletions WHERE case_id = ?",
                (case_id,),
            ).fetchone() is not None:
                raise KeyError(logical_key)
            connection.execute(
                """INSERT OR IGNORE INTO detection_timeline_publications
                   (logical_key, case_id, kind, message_sequence, chunk_index)
                   VALUES (?, ?, ?, ?, ?)""",
                (logical_key, case_id, kind, message_sequence, chunk_index),
            )
            row = connection.execute(
                "SELECT * FROM detection_timeline_publications WHERE logical_key = ?",
                (logical_key,),
            ).fetchone()
        if row is None:
            raise KeyError(logical_key)
        return self._timeline_publication_from_row(row)

    def complete_timeline_publication(
        self,
        logical_key: str,
        claim_token: str,
        *,
        channel_id: int,
        message_id: int,
        revision: int,
        render_fingerprint: str | None = None,
    ) -> TimelinePublicationRecord:
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE detection_timeline_publications
                   SET state = 'published', revision = ?, channel_id = ?, message_id = ?,
                       render_fingerprint = ?,
                       last_error = NULL, claim_token = NULL, claimed_at = NULL
                   WHERE logical_key = ?
                     AND claim_token = ?
                     AND NOT EXISTS (
                         SELECT 1 FROM detection_case_deletions deletion
                         WHERE deletion.case_id = detection_timeline_publications.case_id
                     )""",
                (
                    revision,
                    channel_id,
                    message_id,
                    render_fingerprint,
                    logical_key,
                    claim_token,
                ),
            )
            if cursor.rowcount != 1:
                raise KeyError(logical_key)
            row = connection.execute(
                "SELECT * FROM detection_timeline_publications WHERE logical_key = ?",
                (logical_key,),
            ).fetchone()
        return self._timeline_publication_from_row(row)

    def record_timeline_render(
        self,
        logical_key: str,
        *,
        message_id: int,
        revision: int,
        render_fingerprint: str,
    ) -> bool:
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE detection_timeline_publications
                   SET revision = MAX(revision, ?), render_fingerprint = ?
                   WHERE logical_key = ? AND state = 'published' AND message_id = ?""",
                (revision, render_fingerprint, logical_key, message_id),
            )
            return cursor.rowcount == 1

    def invalidate_timeline_publications(
        self, channel_id: int, message_ids: Iterable[int]
    ) -> int:
        with self._transaction() as connection:
            cursor = connection.executemany(
                """UPDATE detection_timeline_publications
                   SET render_fingerprint = NULL
                   WHERE channel_id = ? AND message_id = ? AND state = 'published'""",
                ((channel_id, message_id) for message_id in message_ids),
            )
            return cursor.rowcount

    def invalidate_case_timeline_renders(self, case_id: str) -> int:
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE detection_timeline_publications
                   SET render_fingerprint = NULL
                   WHERE case_id = ? AND state = 'published'
                     AND render_fingerprint IS NOT NULL""",
                (case_id,),
            )
            return cursor.rowcount

    def claim_timeline_publication(
        self,
        logical_key: str,
        now: datetime,
        *,
        replace_message_id: int | None = None,
    ) -> TimelinePublicationRecord | None:
        token = str(uuid4())
        stale_before = _to_timestamp(now - timedelta(minutes=5))
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """SELECT publication.*,
                          EXISTS(
                              SELECT 1 FROM detection_case_deletions deletion
                              WHERE deletion.case_id = publication.case_id
                          ) AS deleting
                   FROM detection_timeline_publications publication
                   WHERE publication.logical_key = ?""",
                (logical_key,),
            ).fetchone()
            if row is None or row["deleting"]:
                raise KeyError(logical_key)
            if row["state"] == "published" and (
                replace_message_id is None
                or row["message_id"] != replace_message_id
            ):
                return None
            cursor = connection.execute(
                """UPDATE detection_timeline_publications
                   SET state = 'pending', claim_token = ?, claimed_at = ?
                   WHERE logical_key = ?
                     AND (claim_token IS NULL OR claimed_at <= ?)
                     AND (
                         state = 'pending' OR
                         (state = 'published' AND message_id = ?)
                     )""",
                (
                    token,
                    _to_timestamp(now),
                    logical_key,
                    stale_before,
                    replace_message_id,
                ),
            )
            if cursor.rowcount != 1:
                return None
            claimed = connection.execute(
                "SELECT * FROM detection_timeline_publications WHERE logical_key = ?",
                (logical_key,),
            ).fetchone()
        return self._timeline_publication_from_row(claimed)

    def release_timeline_publication_claim(
        self, logical_key: str, claim_token: str
    ) -> bool:
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE detection_timeline_publications
                   SET claim_token = NULL, claimed_at = NULL
                   WHERE logical_key = ? AND claim_token = ?""",
                (logical_key, claim_token),
            )
            return cursor.rowcount == 1

    def list_timeline_publications(
        self, case_id: str
    ) -> tuple[TimelinePublicationRecord, ...]:
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT * FROM detection_timeline_publications
                   WHERE case_id = ?
                   ORDER BY message_sequence, kind, chunk_index, logical_key""",
                (case_id,),
            ).fetchall()
        return tuple(self._timeline_publication_from_row(row) for row in rows)

    def verify_read_write(self) -> None:
        """Raise when the case database cannot complete a disposable write/read cycle."""
        self.initialize()
        probe_case_id = f"healthcheck:{uuid4()}"
        with self._connection() as connection:
            connection.execute("BEGIN")
            try:
                connection.execute(
                    """INSERT INTO main.detection_cases
                       (case_id, guild_id, user_id, status, created_at, expires_at,
                        needs_attention)
                       VALUES (?, 0, 0, 'resolved', 0, 0, 0)""",
                    (probe_case_id,),
                )
                row = connection.execute(
                    "SELECT case_id FROM main.detection_cases WHERE case_id = ?",
                    (probe_case_id,),
                ).fetchone()
                if row is None or row[0] != probe_case_id:
                    raise sqlite3.DatabaseError(
                        "detection case database healthcheck failed"
                    )
            finally:
                connection.rollback()

    def append_message(
        self,
        new_message: NewMessage,
        signals: tuple[DetectionSignal, ...],
        initial_operations: tuple[tuple[OperationType | str, str], ...] = (),
        *,
        admitted_at: datetime | None = None,
    ) -> AppendResult | None:
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            while True:
                existing = connection.execute(
                    "SELECT * FROM detection_messages WHERE guild_id = ? AND message_id = ?",
                    (new_message.guild_id, new_message.message_id),
                ).fetchone()
                if existing is not None:
                    case = self._case_from_row(
                        connection.execute(
                            "SELECT * FROM detection_cases WHERE case_id = ?",
                            (existing["case_id"],),
                        ).fetchone()
                    )
                    return AppendResult(case, self._message_from_row(existing), False, False)

                case_row = connection.execute(
                    """SELECT * FROM detection_cases
                       WHERE guild_id = ? AND user_id = ?
                         AND status IN ('pending', 'resolving')""",
                    (new_message.guild_id, new_message.user_id),
                ).fetchone()
                if case_row is not None and connection.execute(
                    "SELECT 1 FROM detection_case_deletions WHERE case_id = ?",
                    (case_row["case_id"],),
                ).fetchone() is not None:
                    return None
                if case_row is None or case_row["status"] != CaseStatus.RESOLVING.value:
                    break
                protected_effect = connection.execute(
                    """SELECT 1 FROM detection_operations
                       WHERE operation_id = ?
                          AND (
                            (
                              operation_type IN ('moderator_ban', 'moderator_kick')
                              AND effect_started_at IS NOT NULL
                            )
                            OR (
                              operation_type = 'moderator_ignore'
                              AND status = 'succeeded'
                            )
                          )""",
                    (case_row["resolving_token"],),
                ).fetchone()
                if protected_effect is not None:
                    break
                connection.execute(
                    """UPDATE detection_operations
                       SET status = 'abandoned', updated_at = ?, retry_at = NULL,
                           last_error = 'case received a new message before moderator effect',
                           claim_token = NULL, claimed_at = NULL
                       WHERE operation_id = ?
                         AND operation_type IN ('moderator_ban', 'moderator_kick')
                         AND effect_started_at IS NULL
                         AND status IN ('pending', 'running')""",
                    (
                        _to_timestamp(new_message.created_at),
                        case_row["resolving_token"],
                    ),
                )
                connection.execute(
                    """UPDATE detection_cases
                       SET status = 'pending', resolving_since = NULL, resolving_token = NULL
                       WHERE case_id = ? AND status = 'resolving'
                         AND resolving_token = ?""",
                    (case_row["case_id"], case_row["resolving_token"]),
                )
                case_row = connection.execute(
                    "SELECT * FROM detection_cases WHERE case_id = ?",
                    (case_row["case_id"],),
                ).fetchone()
                break
            case_created = case_row is None
            if case_created:
                case_id = str(uuid4())
                created_at = (
                    new_message.created_at if admitted_at is None else admitted_at
                ).astimezone(timezone.utc)
                connection.execute(
                    """INSERT INTO detection_cases
                       (case_id, guild_id, user_id, status, created_at, expires_at, needs_attention)
                       VALUES (?, ?, ?, ?, ?, ?, 0)""",
                    (
                        case_id,
                        new_message.guild_id,
                        new_message.user_id,
                        CaseStatus.PENDING.value,
                        _to_timestamp(created_at),
                        _to_timestamp(new_case_expiry(created_at)),
                    ),
                )
                case_row = connection.execute(
                    "SELECT * FROM detection_cases WHERE case_id = ?", (case_id,)
                ).fetchone()

            case_id = case_row["case_id"]
            connection.execute(
                """INSERT INTO detection_case_subjects
                   (case_id, display_name, avatar_url, account_created_at, guild_joined_at,
                    account_snapshot, activity_summary, context_captured_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(case_id) DO UPDATE SET
                     display_name = COALESCE(excluded.display_name, display_name),
                     avatar_url = COALESCE(excluded.avatar_url, avatar_url),
                     account_created_at = COALESCE(
                         excluded.account_created_at, account_created_at
                     ),
                     guild_joined_at = COALESCE(excluded.guild_joined_at, guild_joined_at),
                     account_snapshot = COALESCE(account_snapshot, excluded.account_snapshot),
                     activity_summary = COALESCE(activity_summary, excluded.activity_summary),
                     context_captured_at = COALESCE(context_captured_at, excluded.context_captured_at)""",
                (
                    case_id,
                    new_message.display_name,
                    new_message.avatar_url,
                    (
                        _to_timestamp(new_message.account_created_at)
                        if new_message.account_created_at is not None
                        else None
                    ),
                    (
                        _to_timestamp(new_message.guild_joined_at)
                        if new_message.guild_joined_at is not None
                        else None
                    ),
                    json.dumps(new_message.account_snapshot) if new_message.account_snapshot is not None else None,
                    json.dumps(new_message.activity_summary) if new_message.activity_summary is not None else None,
                    _to_timestamp(new_message.context_captured_at) if new_message.context_captured_at is not None else None,
                ),
            )
            sequence = connection.execute(
                "SELECT COALESCE(MAX(sequence), 0) + 1 FROM detection_messages WHERE case_id = ?",
                (case_id,),
            ).fetchone()[0]
            admitted_by = next(
                (signal.detector for signal in signals if signal.decisive), "unknown"
            )
            connection.execute(
                """INSERT INTO detection_messages
                   (case_id, sequence, guild_id, channel_id, message_id, content, created_at,
                    jump_url, admitted_by, capture_status, delete_status, error)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, NULL)""",
                (
                    case_id,
                    sequence,
                    new_message.guild_id,
                    new_message.channel_id,
                    new_message.message_id,
                    new_message.content,
                    _to_timestamp(new_message.created_at),
                    new_message.jump_url,
                    admitted_by,
                    DeleteStatus.PENDING.value,
                ),
            )
            for position, signal in enumerate(signals):
                connection.execute(
                    """INSERT INTO detection_signals
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        case_id,
                        sequence,
                        position,
                        signal.detector,
                        signal.reason,
                        signal.action.value,
                        signal.decisive,
                        json.dumps(_json_value(signal.metadata), separators=(",", ":")),
                    ),
                )
            for attachment in new_message.attachments:
                connection.execute(
                    """INSERT INTO detection_attachments
                       (case_id, message_sequence, position, filename, size, content_type,
                        width, height, source_url, evidence_path, capture_status, sha256,
                        perceptual_hash, match_metadata, learning_decision, learning_metadata,
                        error, publication_error, description, spoiler)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'pending', NULL, NULL, '{}',
                               NULL, '{}', NULL, NULL, ?, ?)""",
                    (
                        case_id,
                        sequence,
                        attachment.position,
                        attachment.filename,
                        attachment.size,
                        attachment.content_type,
                        attachment.width,
                        attachment.height,
                        attachment.url,
                        attachment.description,
                        attachment.spoiler,
                    ),
                )
            operation_time = _to_timestamp(new_message.created_at)
            for operation_type, idempotency_key in initial_operations:
                resolved_key = idempotency_key.format(
                    case_id=case_id, sequence=sequence
                )
                connection.execute(
                    """INSERT OR IGNORE INTO detection_operations
                       (operation_id, case_id, message_sequence, operation_type, status, attempts,
                        created_at, updated_at, retry_at, last_error, idempotency_key)
                       VALUES (?, ?, ?, ?, 'pending', 0, ?, ?, NULL, NULL, ?)""",
                    (
                        str(uuid4()),
                        case_id,
                        sequence,
                        (
                            operation_type.value
                            if isinstance(operation_type, OperationType)
                            else operation_type
                        ),
                        operation_time,
                        operation_time,
                        resolved_key,
                    ),
                )
            message_row = connection.execute(
                "SELECT * FROM detection_messages WHERE case_id = ? AND sequence = ?",
                (case_id, sequence),
            ).fetchone()
            return AppendResult(
                self._case_from_row(case_row),
                self._message_from_row(message_row),
                case_created,
                True,
            )

    def get_case(self, case_id: str) -> CaseSnapshot | None:
        with self._transaction() as connection:
            connection.execute("BEGIN")
            case_row = connection.execute(
                "SELECT * FROM detection_cases WHERE case_id = ?", (case_id,)
            ).fetchone()
            if case_row is None:
                return None
            return self._snapshot(connection, case_row)

    def reserve_attachment_capture(
        self,
        case_id: str,
        message_sequence: int,
        position: int,
        reserved_bytes: int,
        now: datetime,
        *,
        stale_before: datetime,
        max_attachment_bytes: int,
        max_case_bytes: int,
    ) -> EvidenceReservation:
        if min(reserved_bytes, max_attachment_bytes, max_case_bytes) < 0:
            raise ValueError("evidence byte limits must be non-negative")
        key = AttachmentKey(case_id, message_sequence, position)
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            attachment = connection.execute(
                """SELECT detection_attachments.capture_status
                   FROM detection_attachments
                   JOIN detection_cases USING (case_id)
                   WHERE detection_attachments.case_id = ?
                     AND detection_attachments.message_sequence = ?
                     AND detection_attachments.position = ?
                      AND (
                        detection_cases.status = 'pending'
                        OR (
                          detection_cases.status = 'resolving'
                          AND EXISTS (
                            SELECT 1 FROM detection_operations
                            WHERE detection_operations.operation_id = detection_cases.resolving_token
                              AND detection_operations.operation_type IN (
                                'moderator_ban', 'moderator_kick'
                              )
                              AND detection_operations.effect_started_at IS NOT NULL
                          )
                        )
                      )
                     AND NOT EXISTS (
                       SELECT 1 FROM detection_case_deletions
                       WHERE detection_case_deletions.case_id = detection_cases.case_id
                     )""",
                (case_id, message_sequence, position),
            ).fetchone()
            if attachment is None:
                return EvidenceReservation(key, "unavailable", None, 0, "case does not accept evidence")

            existing = connection.execute(
                """SELECT * FROM detection_evidence_reservations
                   WHERE case_id = ? AND message_sequence = ? AND position = ?""",
                (case_id, message_sequence, position),
            ).fetchone()
            if existing is not None and existing["state"] == "claimed":
                if existing["claimed_at"] > _to_timestamp(stale_before):
                    return EvidenceReservation(
                        key, "unavailable", None, 0, "evidence capture is already claimed"
                    )
                connection.execute(
                    """UPDATE detection_evidence_reservations
                       SET state = 'pending', claim_token = NULL, reserved_bytes = 0,
                           actual_bytes = NULL, claimed_at = NULL
                       WHERE case_id = ? AND message_sequence = ? AND position = ?""",
                    (case_id, message_sequence, position),
                )
                existing = None
            elif existing is not None and existing["state"] in ("captured", "too_large"):
                return EvidenceReservation(
                    key, existing["state"], None, int(existing["reserved_bytes"]), None
                )

            too_large_error = None
            if reserved_bytes > max_attachment_bytes:
                limit_mib = max_attachment_bytes // (1024 * 1024)
                too_large_error = discord_text("honeypot_detection.evidence.attachment_exceeds_evidence_limit", limit_mib=limit_mib)
            else:
                active_bytes = connection.execute(
                    """SELECT COALESCE(SUM(CASE
                           WHEN state = 'claimed' THEN reserved_bytes
                           WHEN state = 'captured' THEN actual_bytes
                           ELSE 0 END), 0)
                       FROM detection_evidence_reservations
                       WHERE case_id = ?""",
                    (case_id,),
                ).fetchone()[0]
                if active_bytes + reserved_bytes > max_case_bytes:
                    limit_mib = max_case_bytes // (1024 * 1024)
                    too_large_error = (
                        discord_text("honeypot_detection.evidence.attachment_exceeds_remaining_budget", limit_mib=limit_mib)
                    )

            if too_large_error is not None:
                connection.execute(
                    """INSERT INTO detection_evidence_reservations
                       (case_id, message_sequence, position, state, claim_token,
                        reserved_bytes, actual_bytes, claimed_at)
                       VALUES (?, ?, ?, 'too_large', NULL, ?, NULL, NULL)
                       ON CONFLICT(case_id, message_sequence, position) DO UPDATE SET
                         state = 'too_large', claim_token = NULL,
                         reserved_bytes = excluded.reserved_bytes,
                         actual_bytes = NULL, claimed_at = NULL""",
                    (case_id, message_sequence, position, reserved_bytes),
                )
                connection.execute(
                    """UPDATE detection_attachments
                       SET capture_status = 'too_large', evidence_path = NULL, error = ?
                       WHERE case_id = ? AND message_sequence = ? AND position = ?""",
                    (too_large_error, case_id, message_sequence, position),
                )
                connection.execute(
                    """UPDATE detection_messages SET capture_status = 'capture_incomplete'
                       WHERE case_id = ? AND sequence = ?""",
                    (case_id, message_sequence),
                )
                return EvidenceReservation(key, "too_large", None, reserved_bytes, too_large_error)

            token = str(uuid4())
            connection.execute(
                """INSERT INTO detection_evidence_reservations
                   (case_id, message_sequence, position, state, claim_token,
                    reserved_bytes, actual_bytes, claimed_at)
                   VALUES (?, ?, ?, 'claimed', ?, ?, NULL, ?)
                   ON CONFLICT(case_id, message_sequence, position) DO UPDATE SET
                     state = 'claimed', claim_token = excluded.claim_token,
                     reserved_bytes = excluded.reserved_bytes,
                     actual_bytes = NULL, claimed_at = excluded.claimed_at""",
                (
                    case_id,
                    message_sequence,
                    position,
                    token,
                    reserved_bytes,
                    _to_timestamp(now),
                ),
            )
            return EvidenceReservation(key, "claimed", token, reserved_bytes, None)

    def complete_attachment_capture(
        self,
        case_id: str,
        message_sequence: int,
        position: int,
        claim_token: str,
        actual_bytes: int,
        *,
        evidence_path: str,
        now: datetime,
        max_attachment_bytes: int,
        max_case_bytes: int,
    ) -> str | None:
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            reservation = connection.execute(
                """SELECT * FROM detection_evidence_reservations
                   WHERE case_id = ? AND message_sequence = ? AND position = ?
                     AND state = 'claimed' AND claim_token = ?""",
                (case_id, message_sequence, position, claim_token),
            ).fetchone()
            if reservation is None:
                return None
            admission = connection.execute(
                """SELECT detection_attachments.capture_status
                   FROM detection_attachments
                   JOIN detection_cases USING (case_id)
                   WHERE detection_attachments.case_id = ?
                     AND detection_attachments.message_sequence = ?
                     AND detection_attachments.position = ?
                      AND (
                        detection_cases.status = 'pending'
                        OR (
                          detection_cases.status = 'resolving'
                          AND EXISTS (
                            SELECT 1 FROM detection_operations
                            WHERE detection_operations.operation_id = detection_cases.resolving_token
                              AND detection_operations.operation_type IN (
                                'moderator_ban', 'moderator_kick'
                              )
                              AND detection_operations.effect_started_at IS NOT NULL
                          )
                        )
                      )
                     AND detection_attachments.capture_status != 'captured'
                     AND NOT EXISTS (
                       SELECT 1 FROM detection_case_deletions
                       WHERE detection_case_deletions.case_id = detection_cases.case_id
                     )""",
                (case_id, message_sequence, position),
            ).fetchone()
            if admission is None:
                connection.execute(
                    """UPDATE detection_evidence_reservations
                       SET state = 'pending', claim_token = NULL, reserved_bytes = 0,
                           actual_bytes = NULL, claimed_at = NULL
                       WHERE case_id = ? AND message_sequence = ? AND position = ?
                         AND state = 'claimed' AND claim_token = ?""",
                    (case_id, message_sequence, position, claim_token),
                )
                return None
            other_bytes = connection.execute(
                """SELECT COALESCE(SUM(CASE
                       WHEN state = 'claimed' THEN reserved_bytes
                       WHEN state = 'captured' THEN actual_bytes
                       ELSE 0 END), 0)
                   FROM detection_evidence_reservations
                   WHERE case_id = ? AND NOT (
                     message_sequence = ? AND position = ?
                   )""",
                (case_id, message_sequence, position),
            ).fetchone()[0]
            if (
                actual_bytes < 0
                or actual_bytes > reservation["reserved_bytes"]
                or actual_bytes > max_attachment_bytes
                or other_bytes + actual_bytes > max_case_bytes
            ):
                error = "captured attachment exceeds its reserved evidence bytes"
                connection.execute(
                    """UPDATE detection_evidence_reservations
                       SET state = 'too_large', claim_token = NULL, actual_bytes = ?,
                           claimed_at = NULL
                       WHERE case_id = ? AND message_sequence = ? AND position = ?
                         AND state = 'claimed' AND claim_token = ?""",
                    (actual_bytes, case_id, message_sequence, position, claim_token),
                )
                connection.execute(
                    """UPDATE detection_attachments
                       SET capture_status = 'too_large', evidence_path = NULL, error = ?
                       WHERE case_id = ? AND message_sequence = ? AND position = ?""",
                    (error, case_id, message_sequence, position),
                )
                connection.execute(
                    """UPDATE detection_messages SET capture_status = 'capture_incomplete'
                       WHERE case_id = ? AND sequence = ?""",
                    (case_id, message_sequence),
                )
                return "too_large"
            connection.execute(
                """UPDATE detection_evidence_reservations
                   SET state = 'captured', claim_token = NULL, actual_bytes = ?, claimed_at = NULL
                   WHERE case_id = ? AND message_sequence = ? AND position = ?
                     AND state = 'claimed' AND claim_token = ?""",
                (actual_bytes, case_id, message_sequence, position, claim_token),
            )
            connection.execute(
                """UPDATE detection_attachments
                   SET capture_status = 'captured', evidence_path = ?, error = NULL
                   WHERE case_id = ? AND message_sequence = ? AND position = ?""",
                (evidence_path, case_id, message_sequence, position),
            )
            connection.execute(
                """UPDATE detection_messages
                   SET capture_status = CASE
                     WHEN EXISTS (
                       SELECT 1 FROM detection_attachments
                       WHERE case_id = ? AND message_sequence = ?
                         AND capture_status != 'captured'
                     ) THEN 'capture_incomplete'
                     ELSE 'captured'
                   END
                   WHERE case_id = ? AND sequence = ?""",
                (case_id, message_sequence, case_id, message_sequence),
            )
            return "captured"

    def release_attachment_capture(
        self,
        case_id: str,
        message_sequence: int,
        position: int,
        claim_token: str,
        capture_status: str,
        *,
        error: str | None,
    ) -> bool:
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            released = connection.execute(
                """UPDATE detection_evidence_reservations
                   SET state = 'pending', claim_token = NULL, reserved_bytes = 0,
                       actual_bytes = NULL, claimed_at = NULL
                   WHERE case_id = ? AND message_sequence = ? AND position = ?
                     AND state = 'claimed' AND claim_token = ?""",
                (case_id, message_sequence, position, claim_token),
            )
            if released.rowcount != 1:
                return False
            connection.execute(
                """UPDATE detection_attachments
                   SET capture_status = ?, evidence_path = NULL, error = ?
                   WHERE case_id = ? AND message_sequence = ? AND position = ?""",
                (capture_status, error, case_id, message_sequence, position),
            )
            connection.execute(
                """UPDATE detection_messages SET capture_status = 'capture_incomplete'
                   WHERE case_id = ? AND sequence = ?""",
                (case_id, message_sequence),
            )
            return True

    def fail_pending_attachment_captures(
        self,
        case_id: str,
        message_sequence: int,
        error: str,
        *,
        stale_before: datetime | None = None,
    ) -> int:
        """Terminalize attachment capture when no reader could be started.

        A fresh claim is a live writer that may still commit bytes it already
        read. Pass stale_before to leave those rows pending. Claims at or
        before stale_before are abandoned, matching reserve_attachment_capture.
        """
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if stale_before is None:
                failed = connection.execute(
                    """UPDATE detection_attachments
                       SET capture_status = 'capture_failed', evidence_path = NULL, error = ?
                       WHERE case_id = ? AND message_sequence = ?
                         AND capture_status = 'pending'""",
                    (error, case_id, message_sequence),
                )
                connection.execute(
                    """UPDATE detection_evidence_reservations
                       SET state = 'pending', claim_token = NULL, reserved_bytes = 0,
                           actual_bytes = NULL, claimed_at = NULL
                       WHERE case_id = ? AND message_sequence = ?
                         AND state = 'claimed'""",
                    (case_id, message_sequence),
                )
            else:
                stale_timestamp = _to_timestamp(stale_before)
                failed = connection.execute(
                    """UPDATE detection_attachments
                       SET capture_status = 'capture_failed', evidence_path = NULL, error = ?
                       WHERE case_id = ? AND message_sequence = ?
                         AND capture_status = 'pending'
                         AND NOT EXISTS (
                           SELECT 1 FROM detection_evidence_reservations
                           WHERE detection_evidence_reservations.case_id
                                 = detection_attachments.case_id
                             AND detection_evidence_reservations.message_sequence
                                 = detection_attachments.message_sequence
                             AND detection_evidence_reservations.position
                                 = detection_attachments.position
                             AND detection_evidence_reservations.state = 'claimed'
                             AND detection_evidence_reservations.claimed_at > ?
                         )""",
                    (error, case_id, message_sequence, stale_timestamp),
                )
                connection.execute(
                    """UPDATE detection_evidence_reservations
                       SET state = 'pending', claim_token = NULL, reserved_bytes = 0,
                           actual_bytes = NULL, claimed_at = NULL
                       WHERE case_id = ? AND message_sequence = ?
                         AND state = 'claimed'
                         AND claimed_at <= ?""",
                    (case_id, message_sequence, stale_timestamp),
                )
            connection.execute(
                """UPDATE detection_messages SET capture_status = 'capture_incomplete'
                   WHERE case_id = ? AND sequence = ?""",
                (case_id, message_sequence),
            )
            return failed.rowcount


    def update_attachment_publication_error(
        self,
        case_id: str,
        message_sequence: int,
        position: int,
        error: str | None,
    ) -> bool:
        with self._transaction() as connection:
            result = connection.execute(
                """UPDATE detection_attachments SET publication_error = ?
                   WHERE case_id = ? AND message_sequence = ? AND position = ?
                     AND capture_status = 'captured' AND evidence_path IS NOT NULL""",
                (error, case_id, message_sequence, position),
            )
            return result.rowcount == 1

    def update_attachment_scan(
        self,
        case_id: str,
        message_sequence: int,
        position: int,
        sha256: str | None,
        perceptual_hash: str | None,
        *,
        match_metadata: Mapping[str, object],
        error: str | None,
    ) -> bool:
        with self._transaction() as connection:
            result = connection.execute(
                """UPDATE detection_attachments
                   SET sha256 = ?, perceptual_hash = ?, match_metadata = ?,
                       error = CASE
                         WHEN ? IS NULL THEN error
                         WHEN error IS NULL THEN ?
                         ELSE error || '; ' || ?
                       END
                   WHERE case_id = ? AND message_sequence = ? AND position = ?""",
                (
                    sha256,
                    perceptual_hash,
                    json.dumps(_json_value(match_metadata), separators=(",", ":")),
                    error,
                    error,
                    error,
                    case_id,
                    message_sequence,
                    position,
                ),
            )
            return result.rowcount == 1

    def apply_attachment_decisions(
        self,
        case_id: str,
        decisions: Mapping[AttachmentKey, str],
        moderator_id: int,
        now: datetime,
        resolution: str | None = None,
        *,
        reviewed_count: int | None = None,
    ) -> bool:
        """Persist stable-key image decisions and optionally resolve the case atomically."""

        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            case_row = connection.execute(
                "SELECT status, resolution FROM detection_cases WHERE case_id = ?",
                (case_id,),
            ).fetchone()
            if case_row is None:
                raise KeyError(case_id)
            current_decisions: dict[AttachmentKey, str | None] = {}
            for key in decisions:
                if key.case_id != case_id:
                    raise ValueError("attachment key belongs to another case")
                row = connection.execute(
                    """SELECT learning_decision FROM detection_attachments
                       WHERE case_id = ? AND message_sequence = ? AND position = ?""",
                    (case_id, key.message_sequence, key.position),
                ).fetchone()
                if row is None:
                    raise KeyError(key)
                current_decisions[key] = row["learning_decision"]
            if reviewed_count is not None and resolution is None and all(
                current_decisions[key] == decision for key, decision in decisions.items()
            ):
                return False
            # Decisions are immutable. If the count changed during validation,
            # a concurrent review may have added a conflicting classification.
            if reviewed_count is not None and reviewed_count != connection.execute(
                "SELECT COUNT(*) FROM detection_attachments WHERE case_id = ? AND learning_decision IS NOT NULL",
                (case_id,),
            ).fetchone()[0]:
                raise ValueError(discord_text("honeypot_case_review.summary.review_changed"))
            if case_row["status"] in (CaseStatus.RESOLVED.value, CaseStatus.EXPIRED.value):
                exact_noop = all(
                    current_decisions[key] == decision for key, decision in decisions.items()
                )
                resolution_matches = resolution is None or case_row["resolution"] == resolution
                if exact_noop and resolution_matches:
                    return False
                raise ValueError(discord_text("honeypot_detection.case_storage.detection_case_is_already_resolved"))

            metadata = json.dumps(
                {"moderator_id": moderator_id, "reviewed_at": now.astimezone(timezone.utc).isoformat()},
                separators=(",", ":"),
            )
            for key, decision in decisions.items():
                if current_decisions[key] not in (None, decision):
                    raise ValueError(discord_text("honeypot_detection.case_storage.attachment_already_has_a_different_decision"))
                connection.execute(
                    """UPDATE detection_attachments
                       SET learning_decision = ?, learning_metadata = ?
                       WHERE case_id = ? AND message_sequence = ? AND position = ?
                         AND learning_decision IS NULL""",
                    (decision, metadata, case_id, key.message_sequence, key.position),
                )

            if resolution is not None:
                connection.execute(
                    """UPDATE detection_cases
                       SET status = 'resolved', resolution = ?, moderator_id = ?, resolved_at = ?,
                           resolving_since = NULL, resolving_token = NULL
                       WHERE case_id = ? AND status IN ('pending', 'resolving')""",
                    (resolution, moderator_id, _to_timestamp(now), case_id),
                )
            return True


    def claim_publication(self, case_id: str, slot: str, now: datetime) -> str | None:
        token = str(uuid4())
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "SELECT 1 FROM detection_case_deletions WHERE case_id = ?",
                (case_id,),
            ).fetchone() is not None:
                return None
            connection.execute(
                """DELETE FROM detection_publication_claims
                   WHERE case_id = ? AND slot = ? AND claimed_at <= ?""",
                (case_id, slot, _to_timestamp(now - timedelta(minutes=5))),
            )
            if slot != "primary":
                raise ValueError("unknown publication slot")
            published = connection.execute(
                "SELECT review_message_id FROM detection_cases WHERE case_id = ?",
                (case_id,),
            ).fetchone()
            if published is None:
                raise KeyError(case_id)
            if published["review_message_id"] is not None:
                return None
            result = connection.execute(
                """INSERT OR IGNORE INTO detection_publication_claims
                   (case_id, slot, claim_token, claimed_at) VALUES (?, ?, ?, ?)""",
                (case_id, slot, token, _to_timestamp(now)),
            )
            return token if result.rowcount == 1 else None

    def complete_primary_publication(
        self, case_id: str, token: str, channel_id: int, message_id: int
    ) -> bool:
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            claim = connection.execute(
                """DELETE FROM detection_publication_claims
                   WHERE case_id = ? AND slot = 'primary' AND claim_token = ?""",
                (case_id, token),
            )
            if claim.rowcount != 1:
                return False
            result = connection.execute(
                """UPDATE detection_cases SET review_channel_id = ?, review_message_id = ?
                   WHERE case_id = ? AND review_message_id IS NULL
                     AND NOT EXISTS (
                         SELECT 1 FROM detection_case_deletions deletion
                         WHERE deletion.case_id = detection_cases.case_id
                     )""",
                (channel_id, message_id, case_id),
            )
            return result.rowcount == 1


    @staticmethod
    def _publication_membership(
        case_id: str, attachment_keys: tuple[AttachmentKey, ...]
    ) -> str:
        if any(key.case_id != case_id for key in attachment_keys):
            raise ValueError("publication attachment belongs to another case")
        if len(set(attachment_keys)) != len(attachment_keys):
            raise ValueError("publication attachment membership contains duplicates")
        return json.dumps(
            [[key.message_sequence, key.position] for key in attachment_keys],
            separators=(",", ":"),
        )

    def release_publication_claim(self, case_id: str, slot: str, token: str) -> bool:
        with self._transaction() as connection:
            result = connection.execute(
                """DELETE FROM detection_publication_claims
                   WHERE case_id = ? AND slot = ? AND claim_token = ?""",
                (case_id, slot, token),
            )
            return result.rowcount == 1

    def renew_publication_claim(
        self, case_id: str, slot: str, token: str, now: datetime
    ) -> bool:
        with self._transaction() as connection:
            result = connection.execute(
                """UPDATE detection_publication_claims SET claimed_at = ?
                   WHERE case_id = ? AND slot = ? AND claim_token = ?""",
                (_to_timestamp(now), case_id, slot, token),
            )
            return result.rowcount == 1


    def update_message_delete(
        self,
        case_id: str,
        message_sequence: int,
        status: DeleteStatus,
        error: str | None,
        needs_attention: bool,
    ) -> bool:
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            return self._update_message_delete_locked(
                connection, case_id, message_sequence, status, error, needs_attention=needs_attention
            )

    @staticmethod
    def _update_message_delete_locked(
        connection: sqlite3.Connection, case_id: str, message_sequence: int,
        status: DeleteStatus, error: str | None, *, needs_attention: bool,
    ) -> bool:
        result = connection.execute(
            """UPDATE detection_messages SET delete_status = ?, error = ?
               WHERE case_id = ? AND sequence = ? AND delete_status = 'pending'""",
            (status.value, error, case_id, message_sequence),
        )
        if result.rowcount == 1 and needs_attention:
            connection.execute(
                "UPDATE detection_cases SET needs_attention = 1 WHERE case_id = ?",
                (case_id,),
            )
        return result.rowcount == 1

    def record_source_delete_failure(
        self, source: MessageRecord, status: DeleteStatus, error: str | None,
        now: datetime, retry_at: datetime,
    ) -> OperationRecord | None:
        """Commit the first failed attempt and its scheduled retry together."""
        if status not in {DeleteStatus.FORBIDDEN, DeleteStatus.TRANSIENT_FAILURE}:
            raise ValueError("a source delete retry requires a failed attempt")
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if not self._update_message_delete_locked(
                connection, source.case_id, source.sequence, status, error, needs_attention=True
            ):
                return None
            operation_id = str(uuid4())
            timestamp = _to_timestamp(now)
            connection.execute(
                """INSERT INTO detection_operations
                   (operation_id, case_id, message_sequence, operation_type, status, attempts,
                    created_at, updated_at, retry_at, last_error, result, idempotency_key)
                   VALUES (?, ?, ?, 'source_delete', 'failed', 1, ?, ?, ?, ?, ?, ?)""",
                (
                    operation_id, source.case_id, source.sequence, timestamp, timestamp,
                    _to_timestamp(retry_at), (error or status.value)[:1000], status.value,
                    f"source-delete:{source.case_id}:{source.channel_id}:{source.message_id}",
                ),
            )
            return self._operation_from_row(connection.execute(
                "SELECT * FROM detection_operations WHERE operation_id = ?", (operation_id,)
            ).fetchone())

    def complete_message_delete_retry(
        self,
        case_id: str,
        message_sequence: int,
        status: DeleteStatus,
    ) -> bool:
        if status not in {DeleteStatus.DELETED, DeleteStatus.ALREADY_GONE}:
            raise ValueError("a message delete retry must finish successfully")
        with self._transaction() as connection:
            result = connection.execute(
                """UPDATE detection_messages SET delete_status = ?, error = NULL
                   WHERE case_id = ? AND sequence = ?
                     AND delete_status IN ('forbidden', 'transient_failure')""",
                (status.value, case_id, message_sequence),
            )
            return result.rowcount == 1

    def mark_case_needs_attention(self, case_id: str) -> bool:
        with self._transaction() as connection:
            result = connection.execute(
                """UPDATE detection_cases SET needs_attention = 1
                   WHERE case_id = ? AND needs_attention = 0""",
                (case_id,),
            )
            return result.rowcount == 1


    def clear_review_message(
        self, case_id: str, channel_id: int, message_id: int
    ) -> bool:
        with self._transaction() as connection:
            result = connection.execute(
                """UPDATE detection_cases
                   SET review_channel_id = NULL, review_message_id = NULL
                   WHERE case_id = ? AND review_channel_id = ? AND review_message_id = ?""",
                (case_id, channel_id, message_id),
            )
            return result.rowcount == 1


    def list_open_cases(self) -> tuple[CaseSnapshot, ...]:
        with self._transaction() as connection:
            connection.execute("BEGIN")
            return tuple(
                self._snapshot(connection, row)
                for row in connection.execute(
                    """SELECT * FROM detection_cases
                       WHERE status IN ('pending', 'resolving') ORDER BY created_at, case_id"""
                )
            )

    def operational_counts(
        self, guild_id: int, now: datetime, stale_before: datetime
    ) -> Mapping[str, int]:
        """Return durable detection-case health counters for one guild."""
        with self._connection() as connection:
            row = connection.execute(
                """SELECT
                       COUNT(*) FILTER (WHERE status IN ('pending', 'resolving')) AS active_cases,
                       COUNT(*) FILTER (
                           WHERE status = 'pending' AND expires_at <= ?
                       ) AS due_cases,
                       COUNT(*) FILTER (
                           WHERE status = 'resolving' AND resolving_since <= ?
                       ) AS stale_resolving_cases,
                       COUNT(*) FILTER (
                           WHERE needs_attention = 1
                             AND status IN ('pending', 'resolving')
                       ) AS failed_containment
                   FROM detection_cases WHERE guild_id = ?""",
                (_to_timestamp(now), _to_timestamp(stale_before), guild_id),
            ).fetchone()
            forbidden_deletes = connection.execute(
                """SELECT COUNT(*) FROM detection_messages
                   WHERE guild_id = ? AND delete_status = 'forbidden'""",
                (guild_id,),
            ).fetchone()[0]
            outstanding_operations = connection.execute(
                """SELECT COUNT(*) FROM detection_operations AS operation
                   JOIN detection_cases AS detection_case USING (case_id)
                   WHERE detection_case.guild_id = ?
                     AND operation.status IN ('pending', 'running', 'failed')""",
                (guild_id,),
            ).fetchone()[0]
            privacy_deletion_jobs = connection.execute(
                """SELECT COUNT(*) FROM detection_case_deletion_jobs
                   WHERE guild_id = ?""",
                (guild_id,),
            ).fetchone()[0]
            return MappingProxyType(
                {
                    "active_cases": int(row["active_cases"]),
                    "due_cases": int(row["due_cases"]),
                    "stale_resolving_cases": int(row["stale_resolving_cases"]),
                    "failed_containment": int(row["failed_containment"]),
                    "forbidden_deletes": int(forbidden_deletes),
                    "outstanding_operations": int(outstanding_operations),
                    "privacy_deletion_jobs": int(privacy_deletion_jobs),
                }
            )

    def redact_user_case_context(self, user_id: int) -> None:
        """Preserve case evidence and operations while erasing optional user context."""
        with self._transaction() as connection:
            connection.execute(
                """UPDATE detection_case_subjects
                   SET display_name = NULL, avatar_url = NULL,
                       account_created_at = NULL, guild_joined_at = NULL,
                       account_snapshot = NULL, activity_summary = NULL,
                       context_captured_at = NULL
                   WHERE case_id IN (SELECT case_id FROM detection_cases WHERE user_id = ?)""",
                (user_id,),
            )

    def plan_user_case_deletion(self, user_id: int) -> tuple[tuple[int, str], ...]:
        """Durably tombstone every case owned by a user."""
        return self._plan_case_deletion("user", "user_id", user_id)

    def plan_guild_case_deletion(self, guild_id: int) -> tuple[tuple[int, str], ...]:
        """Durably tombstone every case owned by a guild."""
        return self._plan_case_deletion("guild", "guild_id", guild_id)

    def compact_terminal_case(self, case_id: str) -> bool:
        """Drop detailed terminal state while preserving its deletion endpoint."""
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            case = connection.execute(
                """SELECT 1 FROM detection_cases
                   WHERE case_id = ? AND status IN ('resolved', 'expired')""",
                (case_id,),
            ).fetchone()
            if case is None:
                return False
            pending = connection.execute(
                """SELECT 1 FROM detection_operations
                   WHERE case_id = ? AND status NOT IN ('succeeded', 'abandoned')
                   LIMIT 1""",
                (case_id,),
            ).fetchone()
            if pending is not None:
                return False
            connection.execute(
                "DELETE FROM detection_case_subjects WHERE case_id = ?", (case_id,)
            )
            connection.execute(
                "DELETE FROM detection_messages WHERE case_id = ?", (case_id,)
            )
            connection.execute(
                "DELETE FROM detection_operations WHERE case_id = ?", (case_id,)
            )
            connection.execute(
                "DELETE FROM detection_evidence_publications WHERE case_id = ?",
                (case_id,),
            )
            connection.execute(
                "DELETE FROM detection_timeline_publications WHERE case_id = ?",
                (case_id,),
            )
            connection.execute(
                "DELETE FROM detection_publication_claims WHERE case_id = ?",
                (case_id,),
            )
            connection.execute(
                "DELETE FROM detection_orphan_publications WHERE case_id = ?",
                (case_id,),
            )
            connection.execute(
                """UPDATE detection_cases
                   SET created_at = 0, expires_at = 0, resolution = NULL,
                       moderator_id = NULL, resolved_at = NULL,
                       review_channel_id = NULL, review_message_id = NULL,
                       resolving_since = NULL, resolving_token = NULL,
                       needs_attention = 0
                   WHERE case_id = ?""",
                (case_id,),
            )
            return True

    def _plan_case_deletion(
        self, scope_kind: str, column: str, value: int
    ) -> tuple[tuple[int, str], ...]:
        if column not in {"user_id", "guild_id"}:
            raise ValueError("unsupported detection case deletion scope")
        requested_at = _to_timestamp(datetime.now(timezone.utc))
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cases = connection.execute(
                f"""SELECT case_id, guild_id, review_channel_id, review_message_id
                    FROM detection_cases WHERE {column} = ?
                    ORDER BY guild_id, case_id""",
                (value,),
            ).fetchall()
            for case in cases:
                endpoint = connection.execute(
                    """SELECT parent_channel_id, summary_message_id, thread_id
                       FROM detection_projection_endpoints WHERE case_id = ?""",
                    (case["case_id"],),
                ).fetchone()
                publications = [
                    [int(row["channel_id"]), int(row["message_id"])]
                    for row in connection.execute(
                        """SELECT channel_id, message_id
                           FROM detection_evidence_publications
                           WHERE case_id = ? ORDER BY batch_index""",
                        (case["case_id"],),
                    )
                ]
                publications.extend(
                    [int(row["channel_id"]), int(row["message_id"])]
                    for row in connection.execute(
                        """SELECT channel_id, message_id
                           FROM detection_orphan_publications
                           WHERE case_id = ? ORDER BY created_at, channel_id, message_id""",
                        (case["case_id"],),
                    )
                )
                connection.execute(
                    """INSERT OR IGNORE INTO detection_case_deletion_jobs
                       (case_id, guild_id, parent_channel_id, summary_message_id,
                        thread_id, legacy_publications, requested_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        case["case_id"],
                        case["guild_id"],
                        endpoint["parent_channel_id"] if endpoint else case["review_channel_id"],
                        endpoint["summary_message_id"] if endpoint else case["review_message_id"],
                        endpoint["thread_id"] if endpoint else None,
                        json.dumps(publications, separators=(",", ":")),
                        requested_at,
                    ),
                )
                connection.execute(
                    """INSERT OR IGNORE INTO detection_case_deletions
                       (case_id, guild_id, scope_kind, scope_id, requested_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    (
                        case["case_id"], case["guild_id"],
                        scope_kind, value, requested_at,
                    ),
                )
            return tuple(
                (int(row["guild_id"]), str(row["case_id"]))
                for row in cases
            )

    def list_planned_case_deletions(self) -> tuple[tuple[int, str], ...]:
        with self._connection() as connection:
            return tuple(
                (int(row[0]), str(row[1]))
                for row in connection.execute(
                    """SELECT guild_id, case_id FROM detection_case_deletion_jobs
                       ORDER BY requested_at, guild_id, case_id"""
                )
            )

    def get_case_deletion_job(self, case_id: str) -> CaseDeletionJob | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM detection_case_deletion_jobs WHERE case_id = ?",
                (case_id,),
            ).fetchone()
        if row is None:
            return None
        return self._case_deletion_job_from_row(row)

    def mark_case_deletion_remote(
        self, case_id: str, *, error: str | None = None
    ) -> bool:
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE detection_case_deletion_jobs
                   SET remote_deleted = CASE WHEN ? IS NULL THEN 1 ELSE remote_deleted END,
                       attempts = attempts + CASE WHEN ? IS NULL THEN 0 ELSE 1 END,
                       last_error = ?
                   WHERE case_id = ?""",
                (error, error, error, case_id),
            )
            return cursor.rowcount == 1

    def mark_case_deletion_local(self, case_id: str) -> bool:
        with self._transaction() as connection:
            cursor = connection.execute(
                """UPDATE detection_case_deletion_jobs
                   SET local_deleted = 1 WHERE case_id = ?""",
                (case_id,),
            )
            return cursor.rowcount == 1

    def case_deletion_has_inflight_publications(self, case_id: str) -> bool:
        stale_before = _to_timestamp(
            datetime.now(timezone.utc) - timedelta(minutes=5)
        )
        with self._transaction() as connection:
            connection.execute(
                """DELETE FROM detection_publication_claims
                   WHERE case_id = ? AND claimed_at <= ?""",
                (case_id, stale_before),
            )
            connection.execute(
                """UPDATE detection_timeline_publications
                   SET claim_token = NULL, claimed_at = NULL
                   WHERE case_id = ? AND claim_token IS NOT NULL AND claimed_at <= ?""",
                (case_id, stale_before),
            )
            return connection.execute(
                """SELECT 1
                   WHERE EXISTS (
                       SELECT 1 FROM detection_publication_claims
                       WHERE case_id = ?
                   ) OR EXISTS (
                       SELECT 1 FROM detection_timeline_publications
                       WHERE case_id = ? AND claim_token IS NOT NULL
                   )""",
                (case_id, case_id),
            ).fetchone() is not None

    def add_case_deletion_publication(
        self, case_id: str, channel_id: int, message_id: int
    ) -> bool:
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """SELECT legacy_publications FROM detection_case_deletion_jobs
                   WHERE case_id = ?""",
                (case_id,),
            ).fetchone()
            if row is None:
                return False
            targets = [
                [int(existing_channel), int(existing_message)]
                for existing_channel, existing_message in json.loads(
                    row["legacy_publications"]
                )
            ]
            target = [channel_id, message_id]
            if target not in targets:
                targets.append(target)
            cursor = connection.execute(
                """UPDATE detection_case_deletion_jobs
                   SET legacy_publications = ?, remote_deleted = 0
                   WHERE case_id = ?""",
                (json.dumps(targets, separators=(",", ":")), case_id),
            )
            return cursor.rowcount == 1

    def record_orphan_publication(
        self,
        case_id: str,
        channel_id: int,
        message_id: int,
        now: datetime | None = None,
    ) -> bool:
        created_at = _to_timestamp(now or datetime.now(timezone.utc))
        with self._transaction() as connection:
            cursor = connection.execute(
                """INSERT OR IGNORE INTO detection_orphan_publications
                   (case_id, channel_id, message_id, created_at)
                   SELECT case_id, ?, ?, ? FROM detection_cases WHERE case_id = ?""",
                (channel_id, message_id, created_at, case_id),
            )
            if cursor.rowcount == 1:
                return True
            return connection.execute(
                """SELECT 1 FROM detection_orphan_publications
                   WHERE case_id = ? AND channel_id = ? AND message_id = ?""",
                (case_id, channel_id, message_id),
            ).fetchone() is not None

    def list_orphan_publications(
        self,
    ) -> tuple[tuple[str, int, int, int], ...]:
        with self._connection() as connection:
            rows = connection.execute(
                """SELECT orphan.case_id, detection_case.guild_id,
                          orphan.channel_id, orphan.message_id
                   FROM detection_orphan_publications orphan
                   JOIN detection_cases detection_case USING (case_id)
                   ORDER BY orphan.created_at, orphan.case_id,
                            orphan.channel_id, orphan.message_id"""
            ).fetchall()
        return tuple(
            (
                str(row["case_id"]),
                int(row["guild_id"]),
                int(row["channel_id"]),
                int(row["message_id"]),
            )
            for row in rows
        )

    def complete_orphan_publication(
        self, case_id: str, channel_id: int, message_id: int
    ) -> bool:
        with self._transaction() as connection:
            cursor = connection.execute(
                """DELETE FROM detection_orphan_publications
                   WHERE case_id = ? AND channel_id = ? AND message_id = ?""",
                (case_id, channel_id, message_id),
            )
            return cursor.rowcount == 1

    def case_accepts_evidence(self, guild_id: int, case_id: str) -> bool:
        with self._connection() as connection:
            row = connection.execute(
                """SELECT 1 FROM detection_cases
                   WHERE guild_id = ? AND case_id = ?
                     AND (
                       status = 'pending'
                       OR (
                         status = 'resolving'
                         AND EXISTS (
                           SELECT 1 FROM detection_operations
                           WHERE detection_operations.operation_id = detection_cases.resolving_token
                             AND detection_operations.operation_type IN (
                               'moderator_ban', 'moderator_kick'
                             )
                             AND detection_operations.effect_started_at IS NOT NULL
                         )
                       )
                     )
                      AND NOT EXISTS (
                       SELECT 1 FROM detection_case_deletions
                       WHERE detection_case_deletions.case_id = detection_cases.case_id
                     )""",
                (guild_id, case_id),
            ).fetchone()
            return row is not None

    def finalize_case_deletion(self, guild_id: int, case_id: str) -> bool:
        """Delete personal rows while preserving the non-personal retry job."""
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = connection.execute(
                """SELECT 1 FROM detection_case_deletion_jobs
                   WHERE guild_id = ? AND case_id = ?""",
                (guild_id, case_id),
            ).fetchone()
            if job is None:
                return False
            connection.execute(
                "DELETE FROM detection_cases WHERE guild_id = ? AND case_id = ?",
                (guild_id, case_id),
            )
            result = connection.execute(
                """UPDATE detection_case_deletion_jobs SET rows_deleted = 1
                   WHERE guild_id = ? AND case_id = ?""",
                (guild_id, case_id),
            )
            return result.rowcount == 1

    def complete_case_deletion_job(self, case_id: str) -> bool:
        with self._transaction() as connection:
            cursor = connection.execute(
                """DELETE FROM detection_case_deletion_jobs
                   WHERE case_id = ? AND remote_deleted = 1
                     AND local_deleted = 1 AND rows_deleted = 1""",
                (case_id,),
            )
            return cursor.rowcount == 1

    def pause_case_for_unavailable_capture(self, case_id: str, now: datetime) -> bool:
        """Persist a wait before automatic expiry can race the first worker."""
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            pending = connection.execute(
                """SELECT 1 FROM detection_cases
                   WHERE case_id = ? AND status IN ('pending', 'resolving')
                     AND NOT EXISTS (
                       SELECT 1 FROM detection_case_deletions deletion
                       WHERE deletion.case_id = detection_cases.case_id
                     )
                     AND EXISTS (
                       SELECT 1 FROM detection_attachments attachment
                       WHERE attachment.case_id = detection_cases.case_id
                         AND attachment.capture_status = 'pending'
                     )""",
                (case_id,),
            ).fetchone()
            if pending is None:
                return False
            connection.execute(
                """UPDATE detection_operations
                   SET last_error = 'Waiting for Gateway message_content data', updated_at = ?
                   WHERE case_id = ? AND operation_type = 'message_process'
                     AND status IN ('pending', 'running', 'failed')
                     AND EXISTS (
                       SELECT 1 FROM detection_attachments attachment
                       WHERE attachment.case_id = detection_operations.case_id
                         AND attachment.message_sequence = detection_operations.message_sequence
                         AND attachment.capture_status = 'pending'
                     )""",
                (_to_timestamp(now), case_id),
            )
            return True

    def resume_capability_deferred_case(
        self, operation_id: str, token: str, now: datetime,
    ) -> bool:
        """Give recovered evidence a fresh review window once per durable wait."""
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            operation = connection.execute(
                """SELECT operation.case_id FROM detection_operations operation
                   JOIN detection_cases detection_case USING (case_id)
                   WHERE operation.operation_id = ? AND operation.claim_token = ?
                     AND operation.status = 'running'
                     AND detection_case.status IN ('pending', 'resolving')
                     AND operation.last_error IN (?, ?, ?)
                     AND NOT EXISTS (
                       SELECT 1 FROM detection_case_deletions deletion
                       WHERE deletion.case_id = operation.case_id
                     )""",
                (operation_id, token, *_CAPABILITY_WAIT_ERRORS),
            ).fetchone()
            if operation is None:
                return False
            connection.execute(
                "UPDATE detection_cases SET expires_at = MAX(expires_at, ?) WHERE case_id = ?",
                (_to_timestamp(new_case_expiry(now)), operation["case_id"]),
            )
            connection.execute(
                "UPDATE detection_operations SET last_error = NULL WHERE operation_id = ? AND claim_token = ?",
                (operation_id, token),
            )
            return True

    def list_due_cases(self, now: datetime) -> tuple[CaseRecord, ...]:
        with self._connection() as connection:
            return tuple(
                self._case_from_row(row)
                for row in connection.execute(
                    f"""SELECT * FROM detection_cases
                       WHERE status = 'pending' AND expires_at <= ?
                         AND {_NO_CAPABILITY_WAIT}
                         AND NOT EXISTS (
                           SELECT 1 FROM detection_case_deletions deletion
                           WHERE deletion.case_id = detection_cases.case_id
                         )
                       ORDER BY created_at, case_id""",
                    (_to_timestamp(now),),
                )
            )

    def list_reconcilable_cases(
        self, now: datetime, stale_before: datetime
    ) -> tuple[CaseRecord, ...]:
        with self._connection() as connection:
            return tuple(
                self._case_from_row(row)
                for row in connection.execute(
                    f"""SELECT * FROM detection_cases
                       WHERE ((status = 'pending' AND expires_at <= ?)
                          OR (
                            status = 'resolving'
                            AND expires_at <= ?
                            AND resolving_since <= ?
                          ))
                         AND {_NO_CAPABILITY_WAIT}
                         AND NOT EXISTS (
                           SELECT 1 FROM detection_case_deletions deletion
                           WHERE deletion.case_id = detection_cases.case_id
                         )
                       ORDER BY created_at, case_id""",
                    (
                        _to_timestamp(now),
                        _to_timestamp(now),
                        _to_timestamp(stale_before),
                    ),
                )
            )

    def claim_resolution(
        self,
        case_id: str,
        now: datetime,
        stale_before: datetime | None = None,
        *,
        require_terminal_captures: bool = False,
        automatic_expiry: bool = False,
    ) -> ResolutionLease | None:
        now_value = _to_timestamp(now)
        token = str(uuid4())
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if stale_before is None:
                result = connection.execute(
                    f"""UPDATE detection_cases
                       SET status = 'resolving', resolving_since = ?, resolving_token = ?
                        WHERE case_id = ? AND status = 'pending'
                          AND (? = 0 OR (expires_at <= ? AND {_NO_CAPABILITY_WAIT}
                                         AND {_NO_PENDING_CAPTURE}))
                          AND NOT EXISTS (
                            SELECT 1 FROM detection_case_deletions deletion
                            WHERE deletion.case_id = detection_cases.case_id
                          )
                          AND (? = 0 OR NOT EXISTS (
                            SELECT 1 FROM detection_attachments attachment
                            WHERE attachment.case_id = detection_cases.case_id
                              AND attachment.capture_status = 'pending'
                          ))""",
                    (now_value, token, case_id, int(automatic_expiry), now_value,
                     int(require_terminal_captures)),
                )
            else:
                result = connection.execute(
                    f"""UPDATE detection_cases
                       SET status = 'resolving', resolving_since = ?, resolving_token = ?
                       WHERE case_id = ?
                          AND (? = 0 OR (expires_at <= ? AND {_NO_CAPABILITY_WAIT}
                                         AND {_NO_PENDING_CAPTURE}))
                          AND NOT EXISTS (
                            SELECT 1 FROM detection_case_deletions deletion
                            WHERE deletion.case_id = detection_cases.case_id
                          )
                          AND (? = 0 OR NOT EXISTS (
                            SELECT 1 FROM detection_attachments attachment
                            WHERE attachment.case_id = detection_cases.case_id
                              AND attachment.capture_status = 'pending'
                          ))
                          AND (
                           status = 'pending' OR
                           (status = 'resolving' AND resolving_since <= ? AND NOT EXISTS (
                               SELECT 1 FROM detection_operations
                               WHERE operation_id = detection_cases.resolving_token
                                 AND operation_type IN ('moderator_ban', 'moderator_kick')
                           ))
                       )""",
                    (
                        now_value,
                        token,
                        case_id,
                        int(automatic_expiry),
                        now_value,
                        int(require_terminal_captures),
                        _to_timestamp(stale_before),
                    ),
                )
            return ResolutionLease(case_id, token, now) if result.rowcount == 1 else None

    def release_resolution(self, lease: ResolutionLease) -> bool:
        with self._transaction() as connection:
            result = connection.execute(
                """UPDATE detection_cases
                   SET status = 'pending', resolving_since = NULL, resolving_token = NULL
                   WHERE case_id = ? AND status = 'resolving' AND resolving_token = ?""",
                (lease.case_id, lease.token),
            )
            return result.rowcount == 1

    def finish_resolution(
        self,
        lease: ResolutionLease,
        status: CaseStatus,
        resolution: str,
        moderator_id: int | None,
        now: datetime,
        *,
        decisions: Mapping[AttachmentKey, str] | None = None,
        final_operations: tuple[tuple[str, str], ...] = (),
        automatic_expiry: bool = False,
    ) -> bool:
        if status not in (CaseStatus.RESOLVED, CaseStatus.EXPIRED):
            raise ValueError("status must be resolved or expired")
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            owned = connection.execute(
                f"""SELECT 1 FROM detection_cases
                   WHERE case_id = ? AND status = 'resolving' AND resolving_token = ?
                     AND (? = 0 OR (expires_at <= ? AND {_NO_CAPABILITY_WAIT}
                                    AND {_NO_PENDING_CAPTURE}))
                     AND NOT EXISTS (
                       SELECT 1 FROM detection_case_deletions deletion
                       WHERE deletion.case_id = detection_cases.case_id
                     )""",
                (lease.case_id, lease.token, int(automatic_expiry), _to_timestamp(now)),
            ).fetchone()
            if owned is None:
                if automatic_expiry:
                    connection.execute(
                        """UPDATE detection_cases SET status = 'pending',
                           resolving_since = NULL, resolving_token = NULL
                           WHERE case_id = ? AND status = 'resolving' AND resolving_token = ?""",
                        (lease.case_id, lease.token),
                    )
                return False
            metadata = json.dumps(
                {
                    "moderator_id": moderator_id,
                    "reviewed_at": now.astimezone(timezone.utc).isoformat(),
                },
                separators=(",", ":"),
            )

            for key, decision in (decisions or {}).items():
                if key.case_id != lease.case_id:
                    raise ValueError("attachment key belongs to another case")
                result = connection.execute(
                    """UPDATE detection_attachments
                       SET learning_decision = ?, learning_metadata = ?
                       WHERE case_id = ? AND message_sequence = ? AND position = ?
                         AND learning_decision IS NULL""",
                    (
                        decision,
                        metadata,
                        key.case_id,
                        key.message_sequence,
                        key.position,
                    ),
                )
                if result.rowcount != 1:
                    existing = connection.execute(
                        """SELECT learning_decision FROM detection_attachments
                           WHERE case_id = ? AND message_sequence = ? AND position = ?""",
                        (key.case_id, key.message_sequence, key.position),
                    ).fetchone()
                    if existing is None:
                        raise KeyError(key)
                    if existing["learning_decision"] != decision:
                        raise ValueError(discord_text("honeypot_detection.case_storage.attachment_already_has_a_different_decision"))
            now_value = _to_timestamp(now)
            for operation_type, idempotency_key in final_operations:
                connection.execute(
                    """INSERT OR IGNORE INTO detection_operations
                       (operation_id, case_id, message_sequence, operation_type, status,
                        attempts, created_at, updated_at, retry_at, last_error,
                        idempotency_key, claim_token, claimed_at)
                       VALUES (?, ?, NULL, ?, 'pending', 0, ?, ?, NULL, NULL, ?, NULL, NULL)""",
                    (
                        str(uuid4()), lease.case_id, operation_type,
                        now_value, now_value, idempotency_key,
                    ),
                )
            result = connection.execute(
                """UPDATE detection_cases
                   SET status = ?, resolution = ?, moderator_id = ?, resolved_at = ?,
                       resolving_since = NULL, resolving_token = NULL
                   WHERE case_id = ? AND status = 'resolving' AND resolving_token = ?""",
                (
                    status.value,
                    resolution,
                    moderator_id,
                    _to_timestamp(now),
                    lease.case_id,
                    lease.token,
                ),
            )
            return result.rowcount == 1

    def claim_moderator_action(
        self, case_id: str, action: str, actor_id: int, now: datetime,
        *, warning_choice: tuple[str, bool] | None = None,
    ) -> OperationRecord | None:
        if action not in {"ban", "kick"}:
            raise ValueError("unsupported moderator action")
        idempotency_key = f"moderator-action:{case_id}"
        now_value = _to_timestamp(now)
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            case = connection.execute(
                "SELECT status, resolving_token FROM detection_cases WHERE case_id = ?",
                (case_id,),
            ).fetchone()
            if case is None:
                raise KeyError(case_id)
            operation = connection.execute(
                "SELECT * FROM detection_operations WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            decision = None
            if warning_choice is not None:
                prompt_id, warn = warning_choice
                if (
                    action != "kick" or operation is None
                    or case["status"] != CaseStatus.PENDING.value
                    or operation["operation_id"] != prompt_id
                    or operation["actor_id"] != actor_id
                    or operation["status"] != OperationStatus.ABANDONED.value
                    or operation["result"] != OPERATION_RESULT_KICK_WARNING_PROMPT
                ):
                    return None
                decision = OPERATION_RESULT_KICK_WARNING_REQUESTED if warn else OPERATION_RESULT_KICK_MISSING
            if (
                operation is not None
                and case["status"] == CaseStatus.PENDING.value
                and operation["status"] == OperationStatus.ABANDONED.value
                and operation["effect_started_at"] is None
            ):
                connection.execute(
                    """DELETE FROM detection_operations
                       WHERE operation_id = ? AND status = 'abandoned'
                         AND effect_started_at IS NULL""",
                    (operation["operation_id"],),
                )
                operation = None
            if operation is None:
                if case["status"] != CaseStatus.PENDING.value:
                    return None
                operation_id = str(uuid4())
                connection.execute(
                    """INSERT INTO detection_operations
                       (operation_id, case_id, message_sequence, operation_type, status,
                        attempts, created_at, updated_at, retry_at, last_error, result,
                        actor_id, idempotency_key, claim_token, claimed_at)
                       VALUES (?, ?, NULL, ?, 'pending', 0, ?, ?, NULL, NULL, ?,
                               ?, ?, NULL, NULL)""",
                    (
                        operation_id,
                        case_id,
                        f"moderator_{action}",
                        now_value,
                        now_value,
                        decision,
                        actor_id,
                        idempotency_key,
                    ),
                )
                updated = connection.execute(
                    """UPDATE detection_cases
                       SET status = 'resolving', resolving_since = ?, resolving_token = ?
                       WHERE case_id = ? AND status = 'pending'
                         AND NOT EXISTS (
                           SELECT 1 FROM detection_case_deletions deletion
                           WHERE deletion.case_id = detection_cases.case_id
                         )""",
                    (now_value, operation_id, case_id),
                )
                if updated.rowcount != 1:
                    return None
                operation = connection.execute(
                    "SELECT * FROM detection_operations WHERE operation_id = ?",
                    (operation_id,),
                ).fetchone()
            elif not (
                case["status"] == CaseStatus.RESOLVING.value
                and case["resolving_token"] == operation["operation_id"]
            ):
                return None
            return self._operation_from_row(operation)

    def complete_moderator_action(
        self, operation_id: str, token: str, now: datetime, result: str
    ) -> bool:
        now_value = _to_timestamp(now)
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            operation = connection.execute(
                """SELECT * FROM detection_operations
                   WHERE operation_id = ? AND status = 'running' AND claim_token = ?
                     AND operation_type IN ('moderator_ban', 'moderator_kick')""",
                (operation_id, token),
            ).fetchone()
            if operation is None:
                return False
            case_id = operation["case_id"]
            case = connection.execute(
                """SELECT 1 FROM detection_cases
                   WHERE case_id = ? AND status = 'resolving' AND resolving_token = ?""",
                (case_id, operation_id),
            ).fetchone()
            if case is None:
                return False
            if result == OPERATION_RESULT_KICK_WARNING_PROMPT:
                # Leave the case available if the private prompt expires or delivery fails
                connection.execute(
                    """UPDATE detection_operations SET status = 'abandoned', result = ?,
                           updated_at = ?, claim_token = NULL, claimed_at = NULL,
                           effect_started_at = NULL, retry_at = NULL, last_error = NULL
                       WHERE operation_id = ?""",
                    (result, now_value, operation_id),
                )
                connection.execute(
                    """UPDATE detection_cases SET status = 'pending',
                           resolving_since = NULL, resolving_token = NULL WHERE case_id = ?""",
                    (case_id,),
                )
                return True
            completed = connection.execute(
                """UPDATE detection_operations
                   SET status = 'succeeded', updated_at = ?, retry_at = NULL,
                       last_error = NULL, result = ?, claim_token = NULL, claimed_at = NULL
                   WHERE operation_id = ? AND status = 'running' AND claim_token = ?""",
                (now_value, result, operation_id, token),
            )
            if completed.rowcount != 1:
                return False
            self._finalize_moderator_action_locked(connection, case_id, now_value)
            return True

    def record_moderator_ignore(
        self, case_id: str, actor_id: int, now: datetime
    ) -> OperationRecord | None:
        now_value = _to_timestamp(now)
        operation_id = str(uuid4())
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            claimed = connection.execute(
                """UPDATE detection_cases
                   SET status = 'resolving', resolving_since = ?, resolving_token = ?
                   WHERE case_id = ? AND status = 'pending'""",
                (now_value, operation_id, case_id),
            )
            if claimed.rowcount != 1:
                return None
            connection.execute(
                """INSERT INTO detection_operations
                   (operation_id, case_id, message_sequence, operation_type, status,
                    attempts, created_at, updated_at, retry_at, last_error, result,
                    actor_id, idempotency_key)
                   VALUES (?, ?, NULL, 'moderator_ignore', 'succeeded', 1,
                           ?, ?, NULL, NULL, 'ignore', ?, ?)""",
                (
                    operation_id,
                    case_id,
                    now_value,
                    now_value,
                    actor_id,
                    f"moderator-ignore:{case_id}",
                ),
            )
            self._finalize_moderator_action_locked(connection, case_id, now_value)
            row = connection.execute(
                "SELECT * FROM detection_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            return self._operation_from_row(row)

    def reconcile_moderator_actions(
        self, now: datetime, *, case_id: str | None = None
    ) -> tuple[str, ...]:
        now_value = _to_timestamp(now)
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if case_id is not None:
                return (
                    (case_id,)
                    if self._finalize_moderator_action_locked(
                        connection, case_id, now_value
                    )
                    else ()
                )
            case_ids = tuple(
                str(row[0])
                for row in connection.execute(
                    """SELECT detection_cases.case_id
                       FROM detection_cases
                       JOIN detection_operations
                         ON detection_operations.operation_id = detection_cases.resolving_token
                       WHERE detection_cases.status = 'resolving'
                         AND detection_operations.operation_type IN (
                           'moderator_ban', 'moderator_kick', 'moderator_ignore'
                         )
                         AND detection_operations.status = 'succeeded'
                       ORDER BY detection_cases.created_at, detection_cases.case_id"""
                )
            )
            return tuple(
                case_id
                for case_id in case_ids
                if self._finalize_moderator_action_locked(connection, case_id, now_value)
            )

    def _finalize_moderator_action_locked(
        self, connection: sqlite3.Connection, case_id: str, now_value: int
    ) -> bool:
        operation = connection.execute(
            """SELECT detection_operations.*
               FROM detection_cases
               JOIN detection_operations
                 ON detection_operations.operation_id = detection_cases.resolving_token
               WHERE detection_cases.case_id = ?
                 AND detection_cases.status = 'resolving'
                 AND detection_operations.operation_type IN (
                   'moderator_ban', 'moderator_kick', 'moderator_ignore'
                 )
                 AND detection_operations.status = 'succeeded'""",
            (case_id,),
        ).fetchone()
        if operation is None:
            return False
        if connection.execute(
            """SELECT 1 FROM detection_attachments
               WHERE case_id = ? AND capture_status = 'pending' LIMIT 1""",
            (case_id,),
        ).fetchone() is not None:
            return False
        if connection.execute(
            """SELECT 1 FROM detection_attachments
               WHERE case_id = ? AND capture_status = 'captured'
                 AND evidence_path IS NOT NULL AND learning_decision IS NULL
                 AND (
                   lower(COALESCE(content_type, '')) LIKE 'image/%'
                   OR lower(filename) LIKE '%.jpg'
                   OR lower(filename) LIKE '%.jpeg'
                   OR lower(filename) LIKE '%.png'
                   OR lower(filename) LIKE '%.webp'
                   OR lower(filename) LIKE '%.gif'
                 )
               LIMIT 1""",
            (case_id,),
        ).fetchone() is not None:
            return False
        pending_sources = connection.execute(
            """SELECT detection_messages.sequence, detection_signals.detector,
                      detection_signals.action, detection_signals.metadata
               FROM detection_messages
               JOIN detection_signals
                 ON detection_signals.case_id = detection_messages.case_id
                AND detection_signals.message_sequence = detection_messages.sequence
               WHERE detection_messages.case_id = ?
                 AND detection_messages.delete_status = 'pending'
               ORDER BY detection_messages.sequence, detection_signals.position""",
            (case_id,),
        ).fetchall()
        for row in pending_sources:
            metadata = json.loads(row["metadata"])
            if (
                row["action"] != ActionIntent.NONE.value
                or row["detector"] == "honeypot"
                or metadata.get("containment_required")
            ):
                return False
        if connection.execute(
            """SELECT 1 FROM detection_operations
               WHERE case_id = ? AND operation_type = 'cached_purge'
                 AND status NOT IN ('succeeded', 'abandoned') LIMIT 1""",
            (case_id,),
        ).fetchone() is not None:
            return False
        final_operations = [
            (OperationType.REVIEW_UPDATE, f"review-update:{case_id}"),
            (OperationType.EVIDENCE_CLEANUP, f"evidence-cleanup:{case_id}"),
        ]
        final_operations.extend(
            (
                OperationType.ROLE_RELEASE,
                f"role-release:{case_id}:{int(row[0])}",
            )
            for row in connection.execute(
                """SELECT role_id FROM detection_role_ownership
                   WHERE case_id = ? ORDER BY role_id""",
                (case_id,),
            )
        )
        for operation_type, idempotency_key in final_operations:
            connection.execute(
                """INSERT OR IGNORE INTO detection_operations
                   (operation_id, case_id, message_sequence, operation_type, status,
                    attempts, created_at, updated_at, retry_at, last_error,
                    idempotency_key, claim_token, claimed_at)
                   VALUES (?, ?, NULL, ?, 'pending', 0, ?, ?, NULL, NULL, ?, NULL, NULL)""",
                (
                    str(uuid4()), case_id, operation_type.value,
                    now_value, now_value, idempotency_key,
                ),
            )
        terminal = connection.execute(
                """UPDATE detection_cases
                   SET status = 'resolved', resolution = ?, moderator_id = ?, resolved_at = ?,
                       resolving_since = NULL, resolving_token = NULL
                   WHERE case_id = ? AND status = 'resolving' AND resolving_token = ?""",
                (
                    operation["result"]
                    if operation["result"].startswith("planned_") or operation["result"] in {
                        OPERATION_RESULT_KICK_AVOIDANCE_WARNING,
                        OPERATION_RESULT_KICK_OUTCOME_UNKNOWN,
                        OPERATION_RESULT_BAN_OUTCOME_UNKNOWN,
                    }
                    else operation["operation_type"].removeprefix("moderator_"),
                    operation["actor_id"],
                    now_value,
                    case_id,
                    operation["operation_id"],
                ),
            )
        return terminal.rowcount == 1

    def ensure_operation(
        self,
        case_id: str,
        kind: OperationType | str,
        idempotency_key: str,
        message_sequence: int | None = None,
        actor_id: int | None = None,
    ) -> OperationRecord:
        created_at = _to_timestamp(datetime.now(timezone.utc))
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """INSERT OR IGNORE INTO detection_operations
                   (operation_id, case_id, message_sequence, operation_type, status, attempts,
                    created_at, updated_at, retry_at, last_error, result, actor_id,
                    idempotency_key,
                    claim_token, claimed_at)
                   VALUES (?, ?, ?, ?, 'pending', 0, ?, ?, NULL, NULL, NULL, ?, ?, NULL, NULL)""",
                (
                    str(uuid4()), case_id, message_sequence,
                    kind.value if isinstance(kind, OperationType) else kind,
                    created_at, created_at, actor_id, idempotency_key,
                ),
            )
            row = connection.execute(
                "SELECT * FROM detection_operations WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            return self._operation_from_row(row)

    def claim_due_operations(
        self, now: datetime, limit: int = 50, stale_before: datetime | None = None
    ) -> tuple[OperationRecord, ...]:
        if limit <= 0:
            return ()
        now_value = _to_timestamp(now)
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            operation_ids = tuple(
                row["operation_id"]
                for row in connection.execute(
                    """SELECT operation_id FROM detection_operations AS candidate
                       WHERE (
                         (status = 'pending'
                          AND (retry_at IS NULL OR retry_at <= ?))
                         OR (status = 'failed'
                             AND retry_at IS NOT NULL
                             AND retry_at <= ?)
                         OR (status = 'running' AND claimed_at <= ?)
                       )
                         AND NOT EXISTS (
                           SELECT 1 FROM detection_case_deletions deletion
                           WHERE deletion.case_id = candidate.case_id
                         )
                         AND (
                           operation_type != 'evidence_cleanup'
                           OR NOT EXISTS (
                             SELECT 1 FROM detection_operations AS dependency
                             WHERE dependency.case_id = candidate.case_id
                               AND dependency.operation_type = 'review_update'
                               AND dependency.status != 'succeeded'
                           )
                         )
                         AND (
                           operation_type NOT IN (
                             'moderation_action', 'role_apply', 'review_publish'
                           )
                           OR (
                             operation_type = 'moderation_action'
                             AND (
                               effect_started_at IS NOT NULL
                               OR NOT EXISTS (
                                 SELECT 1 FROM detection_messages AS source
                                 WHERE source.case_id = candidate.case_id
                                   AND source.sequence = candidate.message_sequence
                                   AND source.delete_status = 'pending'
                               )
                             )
                           )
                           OR (
                             operation_type IN ('role_apply', 'review_publish')
                             AND NOT EXISTS (
                               SELECT 1 FROM detection_operations AS dependency
                               WHERE dependency.case_id = candidate.case_id
                                 AND dependency.message_sequence = candidate.message_sequence
                                 AND dependency.operation_type = 'message_process'
                                 AND dependency.status NOT IN ('succeeded', 'abandoned')
                             )
                           )
                         )
                       ORDER BY attempts,
                                CASE status
                                  WHEN 'pending' THEN 0
                                  WHEN 'running' THEN 1
                                  ELSE 2
                                END,
                                operation_id
                       LIMIT ?""",
                    (
                        now_value,
                        now_value,
                        _to_timestamp(stale_before) if stale_before is not None else -1,
                        limit,
                    ),
                )
            )
            if not operation_ids:
                return ()
            placeholders = ",".join("?" for _ in operation_ids)
            for operation_id in operation_ids:
                connection.execute(
                    """UPDATE detection_operations SET status = 'running',
                       attempts = attempts + 1, updated_at = ?, claimed_at = ?, claim_token = ?
                       WHERE operation_id = ?""",
                    (now_value, now_value, str(uuid4()), operation_id),
                )
            return tuple(
                self._operation_from_row(row)
                for row in connection.execute(
                    f"""SELECT * FROM detection_operations
                        WHERE operation_id IN ({placeholders}) ORDER BY operation_id""",
                    operation_ids,
                )
            )

    def record_operation_role_ownership(
        self,
        operation_id: str,
        token: str,
        case_id: str,
        guild_id: int,
        user_id: int,
        *,
        role_id: int,
        now: datetime,
    ) -> str | None:
        expected_key = f"role-apply:{case_id}:{role_id}"
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            operation = connection.execute(
                """SELECT detection_cases.status AS case_status
                   FROM detection_operations
                   JOIN detection_cases USING (case_id)
                   WHERE operation_id = ? AND detection_operations.case_id = ?
                     AND operation_type = 'role_apply' AND idempotency_key = ?
                     AND detection_operations.status = 'running' AND claim_token = ?
                     AND effect_started_at IS NOT NULL""",
                (operation_id, case_id, expected_key, token),
            ).fetchone()
            if operation is None:
                return None
            result = connection.execute(
                """INSERT OR IGNORE INTO detection_role_ownership
                   (case_id, guild_id, user_id, role_id, applied_at) VALUES (?, ?, ?, ?, ?)""",
                (case_id, guild_id, user_id, role_id, _to_timestamp(now)),
            )
            if result.rowcount != 1:
                return None
            if operation["case_status"] == CaseStatus.PENDING.value:
                return "owned"
            operation_time = _to_timestamp(now)
            connection.execute(
                """INSERT OR IGNORE INTO detection_operations
                   (operation_id, case_id, message_sequence, operation_type, status, attempts,
                    created_at, updated_at, retry_at, last_error, idempotency_key)
                   VALUES (?, ?, NULL, 'role_release', 'pending', 0, ?, ?, NULL, NULL, ?)""",
                (
                    str(uuid4()),
                    case_id,
                    operation_time,
                    operation_time,
                    f"role-release:{case_id}:{role_id}",
                ),
            )
            return "release_required"

    def transfer_terminal_role_ownership(
        self,
        operation_id: str,
        token: str,
        case_id: str,
        guild_id: int,
        user_id: int,
        *,
        role_id: int,
        now: datetime,
    ) -> bool:
        expected_key = f"role-apply:{case_id}:{role_id}"
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            operation = connection.execute(
                """SELECT 1 FROM detection_operations
                   JOIN detection_cases USING (case_id)
                   WHERE operation_id = ? AND case_id = ?
                     AND operation_type = 'role_apply' AND idempotency_key = ?
                     AND detection_operations.status = 'running'
                     AND claim_token = ? AND detection_cases.status = 'pending'""",
                (operation_id, case_id, expected_key, token),
            ).fetchone()
            if operation is None:
                return False
            result = connection.execute(
                """UPDATE detection_role_ownership
                   SET case_id = ?, applied_at = ?
                   WHERE guild_id = ? AND user_id = ? AND role_id = ?
                     AND case_id != ?
                      AND EXISTS (
                        SELECT 1 FROM detection_cases AS previous_case
                        WHERE previous_case.case_id = detection_role_ownership.case_id
                          AND previous_case.status IN ('resolved', 'expired')
                      )
                      AND NOT EXISTS (
                        SELECT 1 FROM detection_operations AS release
                        WHERE release.case_id = detection_role_ownership.case_id
                          AND release.operation_type = 'role_release'
                          AND release.idempotency_key = (
                            'role-release:' || detection_role_ownership.case_id || ':' || ?
                          )
                          AND release.effect_started_at IS NOT NULL
                          AND release.status != 'succeeded'
                      )""",
                (
                    case_id,
                    _to_timestamp(now),
                    guild_id,
                    user_id,
                    role_id,
                    case_id,
                    str(role_id),
                ),
            )
            return result.rowcount == 1

    def owned_role_ids(self, case_id: str) -> tuple[int, ...]:
        with self._connection() as connection:
            return tuple(
                int(row[0])
                for row in connection.execute(
                    "SELECT role_id FROM detection_role_ownership WHERE case_id = ? ORDER BY role_id",
                    (case_id,),
                )
            )

    def role_owner_case(self, guild_id: int, user_id: int, role_id: int) -> str | None:
        with self._connection() as connection:
            row = connection.execute(
                """SELECT case_id FROM detection_role_ownership
                   WHERE guild_id = ? AND user_id = ? AND role_id = ?""",
                (guild_id, user_id, role_id),
            ).fetchone()
            return None if row is None else str(row[0])

    def role_required_by_case(self, guild_id: int, user_id: int, role_id: int) -> bool:
        """Include active reviews that inherited an existing JoinWatch role."""
        with self._connection() as connection:
            if connection.execute(
                """SELECT 1 FROM detection_role_ownership
                   WHERE guild_id = ? AND user_id = ? AND role_id = ? LIMIT 1""",
                (guild_id, user_id, role_id),
            ).fetchone() is not None:
                return True
            return connection.execute(
                """SELECT 1 FROM detection_cases c JOIN detection_operations o
                     ON c.case_id = o.case_id
                   WHERE c.guild_id = ? AND c.user_id = ?
                     AND c.status IN ('pending', 'resolving')
                     AND o.operation_type = 'role_apply'
                     AND o.idempotency_key = 'role-apply:' || c.case_id || ':' || ?
                     AND (o.result IS NULL OR (o.result NOT LIKE 'planned:%'
                       AND o.result NOT IN (?, ?, ?))) LIMIT 1""",
                (guild_id, user_id, str(role_id), OPERATION_RESULT_CASE_TERMINAL,
                 OPERATION_RESULT_SUPERSEDED_BY_MODERATION, OPERATION_RESULT_MEMBER_UNAVAILABLE),
            ).fetchone() is not None

    def release_role_ownership(self, case_id: str, role_id: int) -> bool:
        with self._transaction() as connection:
            result = connection.execute(
                "DELETE FROM detection_role_ownership WHERE case_id = ? AND role_id = ?",
                (case_id, role_id),
            )
            return result.rowcount == 1

    def transfer_joinwatch_role_to_pending_case(
        self, guild_id: int, user_id: int, role_id: int, now: datetime
    ) -> str | None:
        """Keep actual bot ownership when JoinWatch settles before queued review work."""
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            owner = connection.execute(
                """SELECT case_id FROM detection_role_ownership
                   WHERE guild_id = ? AND user_id = ? AND role_id = ?""",
                (guild_id, user_id, role_id),
            ).fetchone()
            if owner is not None:
                return str(owner["case_id"])
            superseding_types = tuple(item.value for item in MODERATION_SUPERSEDING_TYPES)
            superseding_results = tuple(MODERATION_SUPERSEDING_RESULTS)
            type_parameters = ",".join("?" for _ in superseding_types)
            result_parameters = ",".join("?" for _ in superseding_results)
            queued = connection.execute(
                f"""SELECT c.case_id, c.status FROM detection_cases c
                    JOIN detection_operations o ON o.case_id = c.case_id
                    WHERE c.guild_id = ? AND c.user_id = ?
                      AND c.status IN ('pending', 'resolving')
                      AND o.operation_type = 'role_apply'
                      AND o.idempotency_key = 'role-apply:' || c.case_id || ':' || ?
                      AND o.status IN ('pending', 'running', 'failed')
                      AND NOT EXISTS (
                        SELECT 1 FROM detection_operations moderation
                        WHERE moderation.case_id = c.case_id
                          AND moderation.status = 'succeeded'
                          AND moderation.operation_type IN ({type_parameters})
                          AND moderation.result IN ({result_parameters}))
                    ORDER BY c.created_at, c.case_id LIMIT 1""",
                (guild_id, user_id, str(role_id), *superseding_types, *superseding_results),
            ).fetchone()
            if queued is None:
                return None
            case_id = str(queued["case_id"])
            connection.execute(
                """INSERT INTO detection_role_ownership
                   (case_id, guild_id, user_id, role_id, applied_at) VALUES (?, ?, ?, ?, ?)""",
                (case_id, guild_id, user_id, role_id, _to_timestamp(now)),
            )
            if queued["status"] == CaseStatus.RESOLVING.value:
                connection.execute(
                    """INSERT OR IGNORE INTO detection_operations
                       (operation_id, case_id, message_sequence, operation_type, status, attempts,
                        created_at, updated_at, retry_at, last_error, idempotency_key)
                       VALUES (?, ?, NULL, 'role_release', 'pending', 0, ?, ?, NULL, NULL, ?)""",
                    (str(uuid4()), case_id, _to_timestamp(now), _to_timestamp(now),
                     f"role-release:{case_id}:{role_id}"),
                )
            return case_id

    def claim_operation(self, operation_id: str, now: datetime) -> OperationRecord | None:
        now_value = _to_timestamp(now)
        token = str(uuid4())
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            result = connection.execute(
                """UPDATE detection_operations SET status = 'running',
                   attempts = attempts + 1, updated_at = ?, claimed_at = ?, claim_token = ?
                   WHERE operation_id = ? AND status IN ('pending', 'failed')
                     AND (retry_at IS NULL OR retry_at <= ?)
                     AND NOT EXISTS (
                       SELECT 1 FROM detection_case_deletions deletion
                       WHERE deletion.case_id = detection_operations.case_id
                     )
                     AND (
                       operation_type != 'evidence_cleanup'
                       OR NOT EXISTS (
                         SELECT 1 FROM detection_operations AS dependency
                         WHERE dependency.case_id = detection_operations.case_id
                           AND dependency.operation_type = 'review_update'
                           AND dependency.status != 'succeeded'
                       )
                     )""",
                (now_value, now_value, token, operation_id, now_value),
            )
            if result.rowcount != 1:
                return None
            row = connection.execute(
                "SELECT * FROM detection_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            return self._operation_from_row(row)

    def complete_operation(
        self,
        operation_id: str,
        token: str,
        now: datetime,
        result: str | None = None,
    ) -> bool:
        with self._transaction() as connection:
            result = connection.execute(
                """UPDATE detection_operations
                   SET status = 'succeeded', updated_at = ?, retry_at = NULL, last_error = NULL,
                       result = ?, claim_token = NULL, claimed_at = NULL
                   WHERE operation_id = ? AND status = 'running' AND claim_token = ?""",
                (_to_timestamp(now), result, operation_id, token),
            )
            return result.rowcount == 1

    def renew_operation_claim(self, operation_id: str, token: str, now: datetime) -> bool:
        with self._transaction() as connection:
            result = connection.execute(
                """UPDATE detection_operations SET updated_at = ?, claimed_at = ?
                   WHERE operation_id = ? AND status = 'running' AND claim_token = ?""",
                (_to_timestamp(now), _to_timestamp(now), operation_id, token),
            )
            return result.rowcount == 1

    def start_operation_effect(self, operation_id: str, token: str, now: datetime) -> bool:
        with self._transaction() as connection:
            result = connection.execute(
                """UPDATE detection_operations SET effect_started_at = COALESCE(effect_started_at, ?)
                   WHERE operation_id = ? AND status = 'running' AND claim_token = ?""",
                (_to_timestamp(now), operation_id, token),
            )
            return result.rowcount == 1

    def start_review_warning(self, operation_id: str, token: str, now: datetime) -> bool:
        """Once the target has left, retries may only issue the warning."""
        with self._transaction() as connection:
            result = connection.execute(
                """UPDATE detection_operations
                   SET effect_started_at = COALESCE(effect_started_at, ?), result = ?
                   WHERE operation_id = ? AND operation_type = 'moderator_kick'
                     AND status = 'running' AND claim_token = ?""",
                (_to_timestamp(now), OPERATION_RESULT_KICK_WARNING_REQUESTED, operation_id, token),
            )
            return result.rowcount == 1

    def start_role_apply_effect(
        self, operation_id: str, token: str, now: datetime
    ) -> bool:
        with self._transaction() as connection:
            result = connection.execute(
                """UPDATE detection_operations
                   SET effect_started_at = COALESCE(effect_started_at, ?)
                   WHERE operation_id = ? AND operation_type = 'role_apply'
                     AND status = 'running' AND claim_token = ?
                     AND EXISTS (
                       SELECT 1 FROM detection_cases
                       WHERE detection_cases.case_id = detection_operations.case_id
                         AND detection_cases.status = 'pending'
                     )""",
                (_to_timestamp(now), operation_id, token),
            )
            return result.rowcount == 1

    def start_role_release_effect(
        self,
        operation_id: str,
        token: str,
        case_id: str,
        role_id: int,
        now: datetime,
    ) -> bool:
        expected_key = f"role-release:{case_id}:{role_id}"
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            result = connection.execute(
                """UPDATE detection_operations
                   SET effect_started_at = COALESCE(effect_started_at, ?)
                   WHERE operation_id = ? AND case_id = ?
                     AND operation_type = 'role_release' AND idempotency_key = ?
                     AND status = 'running' AND claim_token = ?
                     AND EXISTS (
                       SELECT 1 FROM detection_role_ownership
                       WHERE detection_role_ownership.case_id = ?
                         AND detection_role_ownership.role_id = ?
                     )""",
                (
                    _to_timestamp(now),
                    operation_id,
                    case_id,
                    expected_key,
                    token,
                    case_id,
                    role_id,
                ),
            )
            return result.rowcount == 1

    def operation_effect_started(self, operation_id: str) -> bool:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT effect_started_at FROM detection_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            return row is not None and row[0] is not None

    def defer_operation_for_capability(
        self, operation_id: str, now: datetime, token: str, capability: str,
    ) -> bool:
        """Keep unavailable-data work pending without spending a retry attempt."""
        with self._transaction() as connection:
            result = connection.execute(
                """UPDATE detection_operations
                   SET status = 'pending', updated_at = ?, retry_at = ?,
                       last_error = ?, attempts = MAX(attempts - 1, 0),
                       claim_token = NULL, claimed_at = NULL
                   WHERE operation_id = ? AND status = 'running' AND claim_token = ?""",
                (
                    _to_timestamp(now),
                    _to_timestamp(now + timedelta(seconds=30)),
                    f"Waiting for Gateway {capability} data",
                    operation_id,
                    token,
                ),
            )
            return result.rowcount == 1

    def fail_operation(
        self, operation_id: str, token: str, error: str, now: datetime,
        retry_at: datetime | None, *, result: str | None = None,
        terminal_failure: bool = False, reopen_moderator_case: bool = False,
    ) -> bool:
        status = (
            OperationStatus.FAILED
            if not reopen_moderator_case and (retry_at is not None or terminal_failure)
            else OperationStatus.ABANDONED
        )
        with self._transaction() as connection:
            result = connection.execute(
                """UPDATE detection_operations
                   SET status = ?, updated_at = ?, retry_at = ?, last_error = ?,
                       result = CASE WHEN ? AND operation_type = 'moderator_kick'
                                      AND result IN (?, ?) THEN result ELSE ? END,
                       claim_token = NULL, claimed_at = NULL,
                       effect_started_at = CASE WHEN ? THEN NULL ELSE effect_started_at END
                   WHERE operation_id = ? AND status = 'running' AND claim_token = ?""",
                (
                    status.value,
                    _to_timestamp(now),
                    _to_timestamp(retry_at) if retry_at is not None else None,
                    error[:1000],
                    retry_at is not None,
                    OPERATION_RESULT_KICK_WARNING_REQUESTED,
                    OPERATION_RESULT_KICK_MISSING,
                    result,
                    reopen_moderator_case,
                    operation_id,
                    token,
                ),
            )
            if result.rowcount == 1 and reopen_moderator_case:
                connection.execute(
                    """UPDATE detection_cases
                       SET status = 'pending', resolving_since = NULL, resolving_token = NULL
                       WHERE status = 'resolving' AND resolving_token = ?""",
                    (operation_id,),
                )
            return result.rowcount == 1

    def record_operational_failure(
        self,
        *,
        guild_id: int,
        source: OperationType | str,
        summary: str,
        occurred_at: datetime,
        case_id: str | None = None,
        operation_id: str | None = None,
    ) -> OperationalFailureRecord:
        source_value = source.value if isinstance(source, OperationType) else source
        with self._transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """SELECT * FROM operational_failures
                   WHERE guild_id = ? AND source = ?
                     AND COALESCE(operation_id, '') = COALESCE(?, '')
                     AND COALESCE(case_id, '') = COALESCE(?, '')
                     AND resolved_at IS NULL""",
                (guild_id, source_value, operation_id, case_id),
            ).fetchone()
            timestamp = _to_timestamp(occurred_at)
            if row is None:
                failure_id = str(uuid4())
                connection.execute(
                    """INSERT INTO operational_failures
                       (failure_id, guild_id, source, summary, first_seen_at,
                        last_seen_at, occurrences, case_id, operation_id)
                       VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)""",
                    (
                        failure_id,
                        guild_id,
                        source_value,
                        summary[:1000],
                        timestamp,
                        timestamp,
                        case_id,
                        operation_id,
                    ),
                )
            else:
                failure_id = row["failure_id"]
                connection.execute(
                    """UPDATE operational_failures
                       SET summary = ?, last_seen_at = ?, occurrences = occurrences + 1,
                           acknowledged_at = NULL
                       WHERE failure_id = ?""",
                    (summary[:1000], timestamp, failure_id),
                )
            return self._operational_failure_from_row(
                connection.execute(
                    "SELECT * FROM operational_failures WHERE failure_id = ?",
                    (failure_id,),
                ).fetchone()
            )

    def resolve_operational_failure(
        self, operation_id: str, resolved_at: datetime
    ) -> bool:
        with self._transaction() as connection:
            result = connection.execute(
                """UPDATE operational_failures SET resolved_at = ?
                   WHERE operation_id = ? AND resolved_at IS NULL""",
                (_to_timestamp(resolved_at), operation_id),
            )
            return result.rowcount > 0

    def list_operational_failures(
        self, guild_id: int, *, include_resolved: bool = False, limit: int = 100
    ) -> tuple[OperationalFailureRecord, ...]:
        where = "guild_id = ? AND acknowledged_at IS NULL"
        if not include_resolved:
            where += " AND resolved_at IS NULL"
        with self._connection() as connection:
            return tuple(
                self._operational_failure_from_row(row)
                for row in connection.execute(
                    f"""SELECT * FROM operational_failures WHERE {where}
                        ORDER BY last_seen_at DESC LIMIT ?""",
                    (guild_id, limit),
                )
            )

    def clear_operational_failures(self, guild_id: int, acknowledged_at: datetime) -> int:
        with self._transaction() as connection:
            result = connection.execute(
                """UPDATE operational_failures SET acknowledged_at = ?
                   WHERE guild_id = ? AND acknowledged_at IS NULL""",
                (_to_timestamp(acknowledged_at), guild_id),
            )
            return result.rowcount

    def _snapshot(self, connection: sqlite3.Connection, case_row: sqlite3.Row) -> CaseSnapshot:
        messages = tuple(
            self._message_from_row(row)
            for row in connection.execute(
                "SELECT * FROM detection_messages WHERE case_id = ? ORDER BY sequence",
                (case_row["case_id"],),
            )
        )
        attachments = tuple(
            self._attachment_from_row(row)
            for row in connection.execute(
                """SELECT * FROM detection_attachments
                   WHERE case_id = ? ORDER BY message_sequence, position""",
                (case_row["case_id"],),
            )
        )
        signals = tuple(
            SignalRecord(
                row["case_id"],
                row["message_sequence"],
                DetectionSignal(
                    row["detector"], row["reason"], ActionIntent(row["action"]),
                    bool(row["decisive"]), json.loads(row["metadata"]),
                ),
            )
            for row in connection.execute(
                """SELECT * FROM detection_signals
                   WHERE case_id = ? ORDER BY message_sequence, position""",
                (case_row["case_id"],),
            )
        )
        operations = tuple(
            self._operation_from_row(row)
            for row in connection.execute(
                """SELECT * FROM detection_operations
                   WHERE case_id = ? ORDER BY created_at, operation_id""",
                (case_row["case_id"],),
            )
        )
        publications = tuple(
            EvidencePublicationRecord(
                row["case_id"],
                row["batch_index"],
                row["channel_id"],
                row["message_id"],
                tuple(
                    AttachmentKey(row["case_id"], sequence, position)
                    for sequence, position in json.loads(row["attachment_keys"])
                ),
            )
            for row in connection.execute(
                """SELECT * FROM detection_evidence_publications
                   WHERE case_id = ? ORDER BY batch_index""",
                (case_row["case_id"],),
            )
        )
        subject_row = connection.execute(
            "SELECT * FROM detection_case_subjects WHERE case_id = ?",
            (case_row["case_id"],),
        ).fetchone()
        subject = (
            CaseSubjectRecord(
                case_id=subject_row["case_id"],
                display_name=subject_row["display_name"],
                avatar_url=subject_row["avatar_url"],
                account_created_at=_from_timestamp(subject_row["account_created_at"]),
                guild_joined_at=_from_timestamp(subject_row["guild_joined_at"]),
            )
            if subject_row is not None
            else None
        )
        return CaseSnapshot(
            self._case_from_row(case_row),
            messages,
            attachments,
            signals,
            operations,
            publications,
            subject,
        )

    @staticmethod
    def _case_from_row(row: sqlite3.Row) -> CaseRecord:
        return CaseRecord(
            row["case_id"], row["guild_id"], row["user_id"], CaseStatus(row["status"]),
            _from_timestamp(row["created_at"]), _from_timestamp(row["expires_at"]),
            row["resolution"], row["moderator_id"], _from_timestamp(row["resolved_at"]),
            row["review_channel_id"], row["review_message_id"],
            _from_timestamp(row["resolving_since"]), bool(row["needs_attention"]),
        )

    @staticmethod
    def _message_from_row(row: sqlite3.Row) -> MessageRecord:
        return MessageRecord(
            row["case_id"], row["sequence"], row["guild_id"], row["channel_id"],
            row["message_id"], row["content"], _from_timestamp(row["created_at"]),
            row["jump_url"], row["admitted_by"], row["capture_status"],
            DeleteStatus(row["delete_status"]), row["error"],
        )

    @staticmethod
    def _case_deletion_job_from_row(row: sqlite3.Row) -> CaseDeletionJob:
        return CaseDeletionJob(
            case_id=row["case_id"],
            guild_id=row["guild_id"],
            parent_channel_id=row["parent_channel_id"],
            summary_message_id=row["summary_message_id"],
            thread_id=row["thread_id"],
            legacy_publications=tuple(
                (int(channel_id), int(message_id))
                for channel_id, message_id in json.loads(row["legacy_publications"])
            ),
            remote_deleted=bool(row["remote_deleted"]),
            local_deleted=bool(row["local_deleted"]),
            rows_deleted=bool(row["rows_deleted"]),
            attempts=row["attempts"],
            last_error=row["last_error"],
        )

    @staticmethod
    def _projection_endpoint_from_row(row: sqlite3.Row) -> ProjectionEndpointRecord:
        return ProjectionEndpointRecord(
            row["case_id"],
            row["generation"],
            row["parent_channel_id"],
            row["summary_message_id"],
            row["thread_id"],
            row["state"],
            row["projected_revision"],
            _from_timestamp(row["last_verified_at"]),
            row["last_error"],
        )

    @staticmethod
    def _timeline_publication_from_row(row: sqlite3.Row) -> TimelinePublicationRecord:
        return TimelinePublicationRecord(
            row["logical_key"],
            row["case_id"],
            row["kind"],
            row["message_sequence"],
            row["chunk_index"],
            row["state"],
            row["revision"],
            row["channel_id"],
            row["message_id"],
            row["last_error"],
            row["claim_token"],
            _from_timestamp(row["claimed_at"]),
            row["render_fingerprint"],
        )

    @staticmethod
    def _attachment_from_row(row: sqlite3.Row) -> AttachmentRecord:
        return AttachmentRecord(
            AttachmentKey(row["case_id"], row["message_sequence"], row["position"]),
            row["filename"], row["size"], row["content_type"], row["width"], row["height"],
            row["source_url"], row["evidence_path"], row["capture_status"], row["sha256"],
            row["perceptual_hash"], json.loads(row["match_metadata"]),
            row["learning_decision"], json.loads(row["learning_metadata"]), row["error"],
            row["publication_error"],
            row["description"], bool(row["spoiler"]),
        )

    @staticmethod
    def _operation_from_row(row: sqlite3.Row) -> OperationRecord:
        operation_type = row["operation_type"]
        try:
            operation_type = OperationType(operation_type)
        except ValueError:
            log.warning("Unknown persisted detection operation type: %s", operation_type)
        return OperationRecord(
            row["operation_id"], row["case_id"], row["message_sequence"],
            operation_type, OperationStatus(row["status"]), row["attempts"],
            _from_timestamp(row["created_at"]), _from_timestamp(row["updated_at"]),
            _from_timestamp(row["retry_at"]), row["last_error"], row["result"],
            row["actor_id"], row["idempotency_key"],
            row["claim_token"], _from_timestamp(row["claimed_at"]),
        )

    @staticmethod
    def _operational_failure_from_row(row: sqlite3.Row) -> OperationalFailureRecord:
        source = next(
            (
                operation_type
                for operation_type in OperationType
                if operation_type.value == row["source"]
            ),
            row["source"],
        )
        return OperationalFailureRecord(
            row["failure_id"], row["guild_id"], source, row["summary"],
            _from_timestamp(row["first_seen_at"]), _from_timestamp(row["last_seen_at"]),
            row["occurrences"], row["case_id"], row["operation_id"],
            _from_timestamp(row["resolved_at"]), _from_timestamp(row["acknowledged_at"]),
        )
