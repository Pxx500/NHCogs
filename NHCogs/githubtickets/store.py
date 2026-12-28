from __future__ import annotations

import asyncio
import difflib
import json
import secrets
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from NHCogs.storage import (
    ConnectionFactory,
    SQLiteConnectionManager,
    SQLiteStore,
    apply_migrations,
    close_sqlite_async,
    finish_thread,
    get_path_coordination,
)

from .github_app import GitHubTeam, GitHubUser, normalize_github_search_query
from .models import (
    TICKET_LABEL,
    AssignedReviewer,
    CandidateHistory,
    DuplicateTicketError,
    ExclusionReason,
    GitHubAccountAlreadyLinked,
    GitHubAccountAlreadyVerified,
    GitHubOutboxItem,
    GitHubOutboxOperation,
    NewTicket,
    NextAction,
    PingReservation,
    PresenceTier,
    Profile,
    PullRequestSyncState,
    RequestedReviewer,
    ReviewProgress,
    ReviewStatus,
    ReviewTeam,
    RoutingMode,
    TeamMember,
    Ticket,
    TicketExclusion,
    TicketPing,
    TicketState,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence


SCHEMA_VERSION = 10
_FUZZY_SEARCH_THRESHOLD = 0.6


def _serialize_datetime(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("timestamps must include a timezone")
    return value.astimezone(timezone.utc).isoformat()


def _serialize_optional_datetime(value: datetime | None) -> str | None:
    return _serialize_datetime(value) if value is not None else None


def _deserialize_datetime(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _deserialize_optional_datetime(value: object) -> datetime | None:
    return _deserialize_datetime(str(value)) if value is not None else None


def _decode_team(row: sqlite3.Row) -> ReviewTeam:
    return ReviewTeam(
        team_id=int(row["team_id"]),
        guild_id=int(row["guild_id"]),
        slug=str(row["slug"]),
        name=str(row["name"]),
        excluded=bool(row["excluded"]),
        updated_at=_deserialize_datetime(str(row["updated_at"])),
    )


def _decode_profile(row: sqlite3.Row) -> Profile:
    return Profile(
        guild_id=int(row["guild_id"]),
        user_id=int(row["user_id"]),
        github_user_id=(
            int(row["github_user_id"])
            if row["github_user_id"] is not None
            else None
        ),
        github_username=(
            str(row["github_username"])
            if row["github_username"] is not None
            else None
        ),
        automatic_pings=bool(row["automatic_pings"]),
        updated_at=_deserialize_datetime(str(row["updated_at"])),
        notify_pr_reviews=bool(row["notify_pr_reviews"]),
        notify_pr_review_comments=bool(row["notify_pr_review_comments"]),
        notify_author_pushes=bool(row["notify_author_pushes"]),
        github_verified=bool(row["github_verified"]),
    )


# A Discord account can change GitHub links while the ticket is active.
_REVIEWER_PROFILE = """
    profiles p ON p.guild_id = ? AND p.user_id = r.user_id AND (
        p.github_user_id = r.github_id OR (
            (p.github_user_id IS NULL OR r.github_id IS NULL)
            AND p.github_username = r.github_login COLLATE NOCASE
        )
    )
"""


def _decode_ticket(connection: sqlite3.Connection, row: sqlite3.Row) -> Ticket:
    team_ids = tuple(
        int(team_row["team_id"])
        for team_row in connection.execute(
            """
            SELECT tt.team_id
            FROM ticket_teams AS tt
            LEFT JOIN github_teams AS gt
                ON gt.guild_id = tt.guild_id AND gt.team_id = tt.team_id
            WHERE tt.ticket_id = ?
            ORDER BY COALESCE(gt.name, ''), tt.team_id
            """,
            (row["ticket_id"],),
        )
    )
    return Ticket(
        ticket_id=int(row["ticket_id"]),
        guild_id=int(row["guild_id"]),
        channel_id=int(row["channel_id"]),
        message_id=int(row["message_id"]) if row["message_id"] is not None else None,
        thread_id=int(row["thread_id"]) if row["thread_id"] is not None else None,
        author_id=int(row["author_id"]) if row["author_id"] is not None else None,
        pr_title=str(row["pr_title"]),
        pr_url=str(row["pr_url"]),
        team_display=str(row["team_display"]),
        routing_mode=RoutingMode(str(row["routing_mode"])),
        state=TicketState(str(row["state"])),
        direct_target_id=(
            int(row["direct_target_id"]) if row["direct_target_id"] is not None else None
        ),
        current_target_id=(
            int(row["current_target_id"])
            if row["current_target_id"] is not None
            else None
        ),
        ping_count=int(row["ping_count"]),
        protection_until=_deserialize_optional_datetime(row["protection_until"]),
        next_action=(
            NextAction(str(row["next_action"])) if row["next_action"] is not None else None
        ),
        next_action_at=_deserialize_optional_datetime(row["next_action_at"]),
        pending_target_id=(
            int(row["pending_target_id"])
            if row["pending_target_id"] is not None
            else None
        ),
        pending_presence_tier=None,
        pending_ping_automatic=(
            bool(row["pending_ping_automatic"])
            if row["pending_ping_automatic"] is not None
            else None
        ),
        pending_ping_reserved_at=_deserialize_optional_datetime(
            row["pending_ping_reserved_at"]
        ),
        pending_response_deadline=_deserialize_optional_datetime(
            row["pending_response_deadline"]
        ),
        created_at=_deserialize_datetime(str(row["created_at"])),
        updated_at=_deserialize_datetime(str(row["updated_at"])),
        transition_version=int(row["transition_version"]),
        team_ids=team_ids,
        repository_id=int(row["repository_id"]),
        pr_number=int(row["pr_number"]),
        repository_full_name=str(row["repository_full_name"]),
        github_pr_id=int(row["github_pr_id"]),
        github_author_id=(
            int(row["github_author_id"]) if row["github_author_id"] is not None else None
        ),
        github_author_login=(
            str(row["github_author_login"])
            if row["github_author_login"] is not None
            else None
        ),
        public_token=str(row["public_token"]),
        github_direct_target_id=(
            int(row["github_direct_target_id"])
            if row["github_direct_target_id"] is not None
            else None
        ),
        automatic_ping_count=_automatic_ping_count(connection, int(row["ticket_id"])),
        assigned=tuple(
            AssignedReviewer(
                user_id=r["user_id"],
                assigned_at=_deserialize_datetime(r["assigned_at"]),
                progress=ReviewProgress(
                    status=ReviewStatus(r["review_status"]),
                    since=_deserialize_optional_datetime(r["review_status_at"]),
                    event_id=r["review_event_id"],
                    commits_pushed_at=_deserialize_optional_datetime(r["commits_pushed_at"]),
                    history_read=bool(r["review_history_read"]),
                    rereview_ping_pending=bool(r["rereview_ping_pending"]),
                    silent_head_sha=r["silent_head_sha"],
                ),
                github_username=r["github_username"],
                github_user_id=r["github_user_id"],
            )
            for r in connection.execute(
                f"""
                SELECT r.*, p.github_username, p.github_user_id FROM ticket_reviewers r
                LEFT JOIN {_REVIEWER_PROFILE}
                WHERE r.ticket_id = ? ORDER BY r.assigned_at, r.user_id
                """,
                (row["guild_id"], row["ticket_id"]),
            )
        ),
        review_requests=tuple(
            RequestedReviewer(
                r["user_id"], _deserialize_datetime(r["requested_at"]), r["github_username"], r["github_id"]
            )
            for r in connection.execute(
                f"""
                SELECT r.*, p.github_username FROM ticket_review_requests r
                JOIN {_REVIEWER_PROFILE}
                WHERE r.ticket_id = ? AND p.github_username IS NOT NULL
                ORDER BY r.requested_at, r.user_id
                """,
                (row["guild_id"], row["ticket_id"]),
            )
        ),
        open_since=_deserialize_optional_datetime(row["review_status_at"]),
        conflict_merge_at=_deserialize_optional_datetime(row["conflict_merge_at"]),
        has_conflicts=bool(row["has_conflicts"]),
    )


def _automatic_ping_count(connection: sqlite3.Connection, ticket_id: int) -> int:
    row = connection.execute(
        "SELECT COUNT(*) FROM ticket_pings WHERE ticket_id = ? AND automatic = 1",
        (ticket_id,),
    ).fetchone()
    return int(row[0])


def _decode_outbox_item(row: sqlite3.Row) -> GitHubOutboxItem:
    return GitHubOutboxItem(
        outbox_id=int(row["outbox_id"]),
        guild_id=int(row["guild_id"]),
        repository_id=int(row["repository_id"]),
        pr_number=int(row["pr_number"]),
        repository_full_name=str(row["repository_full_name"]),
        operation=GitHubOutboxOperation(str(row["operation"])),
        payload=str(row["payload"]),
        attempts=int(row["attempts"]),
        next_attempt_at=_deserialize_datetime(str(row["next_attempt_at"])),
        created_at=_deserialize_datetime(str(row["created_at"])),
        updated_at=_deserialize_datetime(str(row["updated_at"])),
        status=str(row["status"]),
    )


def _create_schema_v1(connection: sqlite3.Connection) -> None:
    schema = """
        CREATE TABLE categories (
            category_id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (guild_id, name)
        );

        CREATE TABLE profiles (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            github_username TEXT,
            automatic_pings INTEGER NOT NULL CHECK (automatic_pings IN (0, 1)),
            updated_at TEXT NOT NULL,
            PRIMARY KEY (guild_id, user_id)
        );

        CREATE TABLE profile_categories (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            category_id INTEGER NOT NULL,
            PRIMARY KEY (guild_id, user_id, category_id),
            FOREIGN KEY (guild_id, user_id)
                REFERENCES profiles (guild_id, user_id) ON DELETE CASCADE,
            FOREIGN KEY (category_id)
                REFERENCES categories (category_id) ON DELETE CASCADE
        );

        CREATE TABLE tickets (
            ticket_id INTEGER PRIMARY KEY AUTOINCREMENT,
            public_token TEXT NOT NULL UNIQUE,
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            message_id INTEGER UNIQUE,
            thread_id INTEGER UNIQUE,
            author_id INTEGER NOT NULL,
            pr_title TEXT NOT NULL,
            pr_url TEXT NOT NULL,
            category_display TEXT NOT NULL,
            routing_mode TEXT NOT NULL,
            state TEXT NOT NULL,
            direct_target_id INTEGER,
            current_target_id INTEGER,
            assignee_id INTEGER,
            ping_count INTEGER NOT NULL DEFAULT 0,
            protection_until TEXT,
            next_action TEXT,
            next_action_at TEXT,
            pending_target_id INTEGER,
            pending_presence_tier TEXT,
            pending_ping_automatic INTEGER,
            pending_ping_reserved_at TEXT,
            pending_response_deadline TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            projection_sync_at TEXT,
            transition_version INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE ticket_categories (
            ticket_id INTEGER NOT NULL,
            category_id INTEGER NOT NULL,
            PRIMARY KEY (ticket_id, category_id)
        );

        CREATE TABLE ticket_exclusions (
            ticket_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (ticket_id, user_id)
        );

        CREATE TABLE ticket_pings (
            ticket_id INTEGER NOT NULL,
            sequence_number INTEGER NOT NULL,
            target_user_id INTEGER NOT NULL,
            presence_tier TEXT,
            automatic INTEGER NOT NULL,
            sent_at TEXT NOT NULL,
            response_deadline TEXT NOT NULL,
            PRIMARY KEY (ticket_id, sequence_number)
        );
    """
    for statement in schema.split(";"):
        if statement.strip():
            connection.execute(statement)


def _minimize_persisted_data_v2(connection: sqlite3.Connection) -> None:
    connection.execute(
        "UPDATE tickets SET pending_presence_tier = NULL WHERE pending_presence_tier IS NOT NULL"
    )
    connection.execute(
        "UPDATE ticket_pings SET presence_tier = NULL WHERE presence_tier IS NOT NULL"
    )


_TICKETS_SCHEMA = """
        CREATE TABLE tickets (
            ticket_id INTEGER PRIMARY KEY AUTOINCREMENT,
            public_token TEXT NOT NULL UNIQUE,
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            message_id INTEGER UNIQUE,
            thread_id INTEGER UNIQUE,
            author_id INTEGER,
            pr_title TEXT NOT NULL,
            pr_url TEXT NOT NULL,
            team_display TEXT NOT NULL,
            repository_id INTEGER NOT NULL DEFAULT 0,
            pr_number INTEGER NOT NULL DEFAULT 0,
            repository_full_name TEXT NOT NULL DEFAULT '',
            github_pr_id INTEGER NOT NULL DEFAULT 0,
            github_author_id INTEGER,
            github_author_login TEXT,
            pending_github_sync TEXT,
            routing_mode TEXT NOT NULL CHECK (
                routing_mode IN (
                    'none', 'automatic', 'direct_wait', 'direct_automatic'
                )
            ),
            state TEXT NOT NULL CHECK (
                state IN ('creating', 'open', 'claimed', 'finishing')
            ),
            direct_target_id INTEGER,
            current_target_id INTEGER,
            {reviewer_columns}
            ping_count INTEGER NOT NULL DEFAULT 0 CHECK (ping_count >= 0),
            protection_until TEXT,
            next_action TEXT CHECK (
                next_action IS NULL OR next_action IN (
                    'direct_ping', 'automatic_ping', 'target_timeout'
                )
            ),
            next_action_at TEXT,
            pending_target_id INTEGER,
            pending_presence_tier TEXT CHECK (
                pending_presence_tier IS NULL OR pending_presence_tier IN (
                    'online', 'idle', 'do_not_disturb', 'offline'
                )
            ),
            pending_ping_automatic INTEGER CHECK (
                pending_ping_automatic IS NULL OR pending_ping_automatic IN (0, 1)
            ),
            pending_ping_reserved_at TEXT,
            pending_response_deadline TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            projection_sync_at TEXT,
            transition_version INTEGER NOT NULL DEFAULT 0
                CHECK (transition_version >= 0),
            CHECK (
                (next_action IS NULL AND next_action_at IS NULL)
                OR (next_action IS NOT NULL AND next_action_at IS NOT NULL)
            ),
            CHECK (
                (pending_target_id IS NULL
                    AND pending_ping_automatic IS NULL
                    AND pending_ping_reserved_at IS NULL
                    AND pending_response_deadline IS NULL)
                OR (pending_target_id IS NOT NULL
                    AND pending_ping_automatic IS NOT NULL
                    AND pending_ping_reserved_at IS NOT NULL
                    AND pending_response_deadline IS NOT NULL)
            )
        );
"""

_TICKET_INDEXES = """
        CREATE UNIQUE INDEX idx_tickets_active_pr
            ON tickets (guild_id, repository_id, pr_number)
            WHERE state IN ('creating', 'open', 'claimed')
              AND repository_id > 0 AND pr_number > 0;
        CREATE INDEX idx_ticket_deadlines ON tickets (next_action_at, ticket_id)
            WHERE next_action_at IS NOT NULL;
        CREATE INDEX idx_ticket_message ON tickets (message_id)
            WHERE message_id IS NOT NULL;
        CREATE INDEX idx_ticket_thread ON tickets (thread_id)
            WHERE thread_id IS NOT NULL;
"""


def _upgrade_to_github_teams_polling_v3(connection: sqlite3.Connection) -> None:
    # Clean cutover: drop pre-GitHub-App categories and tickets while preserving profiles.
    for table in (
        "ticket_categories",
        "ticket_exclusions",
        "ticket_pings",
        "tickets",
        "profile_categories",
        "categories",
    ):
        connection.execute(f"DROP TABLE IF EXISTS {table}")

    profile_columns = {
        str(row["name"])
        for row in connection.execute("PRAGMA table_info(profiles)").fetchall()
    }
    if "github_user_id" not in profile_columns:
        connection.execute("ALTER TABLE profiles ADD COLUMN github_user_id INTEGER")

    tickets_schema = _TICKETS_SCHEMA.format(reviewer_columns="assignee_id INTEGER,")
    ticket_indexes = _TICKET_INDEXES
    schema = f"""
        CREATE INDEX IF NOT EXISTS idx_profiles_guild
            ON profiles (guild_id, user_id);
        CREATE UNIQUE INDEX IF NOT EXISTS idx_profiles_github_user_id
            ON profiles (guild_id, github_user_id)
            WHERE github_user_id IS NOT NULL;

        CREATE TABLE github_teams (
            guild_id INTEGER NOT NULL,
            team_id INTEGER NOT NULL,
            slug TEXT NOT NULL,
            name TEXT NOT NULL,
            excluded INTEGER NOT NULL DEFAULT 0 CHECK (excluded IN (0, 1)),
            updated_at TEXT NOT NULL,
            PRIMARY KEY (guild_id, team_id)
        );

        CREATE TABLE github_team_members (
            guild_id INTEGER NOT NULL,
            team_id INTEGER NOT NULL,
            github_user_id INTEGER NOT NULL,
            github_login TEXT NOT NULL,
            PRIMARY KEY (guild_id, team_id, github_user_id),
            FOREIGN KEY (guild_id, team_id)
                REFERENCES github_teams (guild_id, team_id) ON DELETE CASCADE
        );

        CREATE TABLE github_excluded_teams (
            guild_id INTEGER NOT NULL,
            team_id INTEGER NOT NULL,
            PRIMARY KEY (guild_id, team_id)
        );

        CREATE TABLE github_team_sync_state (
            guild_id INTEGER PRIMARY KEY,
            last_synced_at TEXT NOT NULL
        );

{tickets_schema}

        CREATE TABLE ticket_teams (
            ticket_id INTEGER NOT NULL,
            guild_id INTEGER NOT NULL,
            team_id INTEGER NOT NULL,
            PRIMARY KEY (ticket_id, team_id),
            FOREIGN KEY (ticket_id)
                REFERENCES tickets (ticket_id) ON DELETE CASCADE
        );

        CREATE TABLE ticket_exclusions (
            ticket_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            reason TEXT NOT NULL CHECK (
                reason IN ('declined', 'unassigned', 'timed_out')
            ),
            created_at TEXT NOT NULL,
            PRIMARY KEY (ticket_id, user_id),
            FOREIGN KEY (ticket_id)
                REFERENCES tickets (ticket_id) ON DELETE CASCADE
        );

        CREATE TABLE ticket_pings (
            ticket_id INTEGER NOT NULL,
            sequence_number INTEGER NOT NULL CHECK (sequence_number > 0),
            target_user_id INTEGER NOT NULL,
            presence_tier TEXT CHECK (
                presence_tier IS NULL OR presence_tier IN (
                    'online', 'idle', 'do_not_disturb', 'offline'
                )
            ),
            automatic INTEGER NOT NULL CHECK (automatic IN (0, 1)),
            sent_at TEXT NOT NULL,
            response_deadline TEXT NOT NULL,
            PRIMARY KEY (ticket_id, sequence_number),
            FOREIGN KEY (ticket_id)
                REFERENCES tickets (ticket_id) ON DELETE CASCADE
        );

        CREATE TABLE github_pr_sync (
            guild_id INTEGER NOT NULL,
            repository_id INTEGER NOT NULL,
            pr_number INTEGER NOT NULL,
            pr_etag TEXT,
            timeline_etag TEXT,
            timeline_page INTEGER NOT NULL DEFAULT 1,
            last_timeline_at TEXT,
            last_event_ids TEXT NOT NULL DEFAULT '[]',
            observed_assignee_ids TEXT NOT NULL DEFAULT '[]',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (guild_id, repository_id, pr_number)
        );

        CREATE TABLE github_outbox (
            outbox_id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            repository_id INTEGER NOT NULL,
            pr_number INTEGER NOT NULL,
            repository_full_name TEXT NOT NULL,
            operation TEXT NOT NULL CHECK (
                operation IN (
                    'add_label', 'remove_label', 'request_teams',
                    'add_assignee', 'remove_assignee'
                )
            ),
            payload TEXT NOT NULL,
            actor_user_id INTEGER,
            status TEXT NOT NULL DEFAULT 'pending' CHECK (
                status IN ('pending', 'failed')
            ),
            attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            next_attempt_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE github_org_invite_requests (
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            github_user_id INTEGER NOT NULL,
            github_login TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending' CHECK (
                status IN ('pending', 'sent')
            ),
            requested_at TEXT NOT NULL,
            PRIMARY KEY (guild_id, user_id, github_user_id)
        );

        CREATE INDEX idx_github_teams_guild
            ON github_teams (guild_id, name);
        CREATE INDEX idx_github_team_members_user
            ON github_team_members (guild_id, github_user_id);
        CREATE INDEX idx_github_team_members_login
            ON github_team_members (guild_id, github_login COLLATE NOCASE);
{ticket_indexes}
        CREATE INDEX idx_ticket_assignee ON tickets (guild_id, assignee_id)
            WHERE assignee_id IS NOT NULL;
        CREATE INDEX idx_ticket_pings_target
            ON ticket_pings (target_user_id, sent_at);
        CREATE INDEX idx_github_outbox_due
            ON github_outbox (status, next_attempt_at, outbox_id);
        CREATE INDEX idx_github_outbox_pr
            ON github_outbox (guild_id, repository_id, pr_number, operation);
    """
    for statement in schema.split(";"):
        if statement.strip():
            connection.execute(statement)


def _minimize_finishing_tickets(
    connection: sqlite3.Connection,
    ticket_id: int | None = None,
) -> None:
    condition = "state = 'finishing'"
    parameters: tuple[object, ...] = ()
    if ticket_id is not None:
        condition += " AND ticket_id = ?"
        parameters = (ticket_id,)
    for table in (
        "ticket_teams", "ticket_exclusions", "ticket_pings",
        "ticket_reviewers", "ticket_review_requests",
    ):
        connection.execute(
            f"DELETE FROM {table} WHERE ticket_id IN (SELECT ticket_id FROM tickets WHERE {condition})",
            parameters,
        )
    connection.execute(
        f"""UPDATE tickets SET author_id = NULL, pr_title = '', pr_url = '',
            team_display = '', repository_id = 0, pr_number = 0,
            repository_full_name = '', github_pr_id = 0,
            github_author_id = NULL, github_author_login = NULL,
            pending_github_sync = NULL,
            routing_mode = 'none', direct_target_id = NULL,
            github_direct_target_id = NULL,
            current_target_id = NULL, ping_count = 0,
            protection_until = NULL, next_action = NULL, next_action_at = NULL,
            pending_target_id = NULL, pending_presence_tier = NULL,
            pending_ping_automatic = NULL, pending_ping_reserved_at = NULL,
            pending_response_deadline = NULL, review_status_at = NULL,
            conflict_merge_at = NULL, has_conflicts = 0, created_at = '1970-01-01T00:00:00+00:00'
            WHERE {condition}""",
        parameters,
    )


def _add_pr_activity_pings_v4(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        ALTER TABLE profiles
            ADD COLUMN notify_pr_reviews INTEGER NOT NULL DEFAULT 1
            CHECK (notify_pr_reviews IN (0, 1));
        ALTER TABLE profiles
            ADD COLUMN notify_pr_review_comments INTEGER NOT NULL DEFAULT 1
            CHECK (notify_pr_review_comments IN (0, 1));
        ALTER TABLE profiles
            ADD COLUMN notify_author_pushes INTEGER NOT NULL DEFAULT 1
            CHECK (notify_author_pushes IN (0, 1));

        ALTER TABLE github_pr_sync
            ADD COLUMN last_head_sha TEXT;
        ALTER TABLE github_pr_sync
            ADD COLUMN notified_review_ids TEXT NOT NULL DEFAULT '[]';
        """
    )


def _add_github_verified_v5(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        ALTER TABLE profiles
            ADD COLUMN github_verified INTEGER NOT NULL DEFAULT 0
            CHECK (github_verified IN (0, 1))
        """
    )


def _add_initial_reviews_checked_v6(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        ALTER TABLE github_pr_sync
            ADD COLUMN initial_reviews_checked INTEGER NOT NULL DEFAULT 1
            CHECK (initial_reviews_checked IN (0, 1))
        """
    )
    connection.execute(
        """
        UPDATE github_pr_sync
        SET initial_reviews_checked = 0
        WHERE last_timeline_at IS NULL
        """
    )


def _add_github_requested_reviewers_v7(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        ALTER TABLE tickets
            ADD COLUMN github_direct_target_id INTEGER;
        ALTER TABLE github_pr_sync
            ADD COLUMN requested_reviewers TEXT NOT NULL DEFAULT '[]';
        """
    )


def _add_review_progress_v8(connection: sqlite3.Connection) -> None:
    for column in (
        """review_status TEXT NOT NULL DEFAULT 'waiting' CHECK (review_status IN (
            'waiting', 'changes_requested', 'rereview_requested', 'approved'
        ))""",
        "review_status_at TEXT",
        "review_event_id TEXT",
        "commits_pushed_at TEXT",
        """review_history_read INTEGER NOT NULL DEFAULT 0
            CHECK (review_history_read IN (0, 1))""",
        """rereview_ping_pending INTEGER NOT NULL DEFAULT 0
            CHECK (rereview_ping_pending IN (0, 1))""",
    ):
        connection.execute(f"ALTER TABLE tickets ADD COLUMN {column}")
    connection.execute(
        """
        UPDATE tickets
        SET review_status_at = CASE
                WHEN state = 'claimed' THEN updated_at
                ELSE (
                    SELECT MAX(created_at) FROM ticket_exclusions
                    WHERE ticket_exclusions.ticket_id = tickets.ticket_id
                        AND reason = 'unassigned'
                )
            END,
            projection_sync_at = COALESCE(projection_sync_at, updated_at),
            transition_version = transition_version + 1
        WHERE state IN ('open', 'claimed')
        """
    )


def _add_ticket_conflicts_v9(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        ALTER TABLE tickets ADD COLUMN has_conflicts INTEGER NOT NULL DEFAULT 0
            CHECK (has_conflicts IN (0, 1))
        """
    )
    connection.execute("ALTER TABLE tickets ADD COLUMN conflict_merge_at TEXT")
    # Unchanged PRs would otherwise never report the conflicts they already have
    connection.execute("UPDATE github_pr_sync SET pr_etag = NULL")


def _rebuild_tickets_v10(connection: sqlite3.Connection) -> None:
    # DROP TABLE cascades with foreign keys enabled. Keep the child tables (and
    # their indexes) intact, staging their rows within the migration transaction.
    children = ("ticket_teams", "ticket_exclusions", "ticket_pings")
    for table in children:
        connection.execute(f"CREATE TEMP TABLE {table}_v9 AS SELECT * FROM {table}")
        connection.execute(f"DELETE FROM {table}")
    sequence = connection.execute("SELECT seq FROM sqlite_sequence WHERE name = 'tickets'").fetchone()
    connection.execute("CREATE TEMP TABLE tickets_v9 AS SELECT * FROM tickets")
    connection.execute("DROP TABLE tickets")
    connection.execute(_TICKETS_SCHEMA.format(reviewer_columns="""
        github_direct_target_id INTEGER,
        review_status_at TEXT,
        has_conflicts INTEGER NOT NULL DEFAULT 0 CHECK (has_conflicts IN (0, 1)),
        conflict_merge_at TEXT,
    """))
    columns = """
        ticket_id, public_token, guild_id, channel_id, message_id, thread_id, author_id,
        pr_title, pr_url, team_display, repository_id, pr_number, repository_full_name,
        github_pr_id, github_author_id, github_author_login, pending_github_sync,
        routing_mode, state, direct_target_id, current_target_id, ping_count,
        protection_until, next_action, next_action_at, pending_target_id,
        pending_presence_tier, pending_ping_automatic, pending_ping_reserved_at,
        pending_response_deadline, created_at, updated_at, projection_sync_at,
        transition_version, github_direct_target_id, review_status_at,
        has_conflicts, conflict_merge_at
    """
    connection.execute(f"INSERT INTO tickets ({columns}) SELECT {columns} FROM tickets_v9")
    if sequence is not None:
        connection.execute("UPDATE sqlite_sequence SET seq = ? WHERE name = 'tickets'", (sequence[0],))
    for statement in _TICKET_INDEXES.split(";"):
        if statement.strip():
            connection.execute(statement)
    for table in children:
        connection.execute(f"INSERT INTO {table} SELECT * FROM {table}_v9")
        connection.execute(f"DROP TABLE {table}_v9")


def _add_multiple_reviewers_v10(connection: sqlite3.Connection) -> None:
    _rebuild_tickets_v10(connection)
    connection.execute(
        """
        CREATE TABLE ticket_reviewers (
            ticket_id INTEGER NOT NULL REFERENCES tickets(ticket_id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL,
            assigned_at TEXT NOT NULL,
            review_status TEXT NOT NULL DEFAULT 'waiting' CHECK (review_status IN (
                'waiting', 'changes_requested', 'rereview_requested', 'approved'
            )),
            review_status_at TEXT,
            review_event_id TEXT,
            commits_pushed_at TEXT,
            review_history_read INTEGER NOT NULL DEFAULT 0 CHECK (review_history_read IN (0, 1)),
            rereview_ping_pending INTEGER NOT NULL DEFAULT 0 CHECK (rereview_ping_pending IN (0, 1)),
            silent_head_sha TEXT,
            github_id INTEGER,
            github_login TEXT,
            PRIMARY KEY (ticket_id, user_id)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE ticket_review_requests (
            ticket_id INTEGER NOT NULL REFERENCES tickets(ticket_id) ON DELETE CASCADE,
            user_id INTEGER NOT NULL,
            requested_at TEXT NOT NULL,
            github_id INTEGER NOT NULL,
            github_login TEXT NOT NULL,
            PRIMARY KEY (ticket_id, user_id)
        )
        """
    )
    for table in ("ticket_reviewers", "ticket_review_requests"):
        connection.execute(f"CREATE INDEX idx_{table}_user ON {table} (user_id)")
    connection.execute(
        """
        INSERT INTO ticket_reviewers (
            ticket_id, user_id, assigned_at, review_status, review_status_at, review_event_id,
            commits_pushed_at, review_history_read, rereview_ping_pending, github_id, github_login
        )
        SELECT t.ticket_id, t.assignee_id, t.updated_at, t.review_status, t.review_status_at,
               t.review_event_id, t.commits_pushed_at, t.review_history_read, t.rereview_ping_pending,
               p.github_user_id, p.github_username
        FROM tickets_v9 t
        LEFT JOIN profiles p ON p.guild_id = t.guild_id AND p.user_id = t.assignee_id
        WHERE t.assignee_id IS NOT NULL
        """
    )
    connection.execute("DROP TABLE tickets_v9")
    connection.execute(
        """
        UPDATE tickets SET projection_sync_at = COALESCE(projection_sync_at, updated_at),
            transition_version = transition_version + 1
        WHERE state IN ('open', 'claimed')
        """
    )
    # Re-resolve requests with live Discord permissions, retaining the notification cursor
    connection.execute("ALTER TABLE github_pr_sync ADD COLUMN replay_requested_ids TEXT")
    connection.execute("UPDATE github_pr_sync SET pr_etag = NULL")
    connection.execute("ALTER TABLE github_outbox RENAME TO github_outbox_v9")
    connection.execute(
        """
        CREATE TABLE github_outbox (
            outbox_id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            repository_id INTEGER NOT NULL,
            pr_number INTEGER NOT NULL,
            repository_full_name TEXT NOT NULL,
            operation TEXT NOT NULL CHECK (operation IN (
                'add_label', 'remove_label', 'request_teams', 'add_assignee',
                'remove_assignee', 'request_reviewer', 'remove_review_request'
            )),
            payload TEXT NOT NULL,
            actor_user_id INTEGER,
            status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'failed')),
            attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            next_attempt_at TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    columns = """
        outbox_id, guild_id, repository_id, pr_number, repository_full_name, operation,
        payload, actor_user_id, status, attempts, next_attempt_at, created_at, updated_at
    """
    connection.execute(f"INSERT INTO github_outbox ({columns}) SELECT {columns} FROM github_outbox_v9")
    connection.execute(
        """
        UPDATE sqlite_sequence SET seq = (
            SELECT seq FROM sqlite_sequence WHERE name = 'github_outbox_v9'
        ) WHERE name = 'github_outbox' AND EXISTS (
            SELECT 1 FROM sqlite_sequence WHERE name = 'github_outbox_v9'
        )
        """
    )
    connection.execute("DROP TABLE github_outbox_v9")
    connection.execute(
        "CREATE INDEX idx_github_outbox_due ON github_outbox (status, next_attempt_at, outbox_id)"
    )
    connection.execute(
        "CREATE INDEX idx_github_outbox_pr ON github_outbox (guild_id, repository_id, pr_number, operation)"
    )


MIGRATIONS = (
    _create_schema_v1,
    _minimize_persisted_data_v2,
    _upgrade_to_github_teams_polling_v3,
    _add_pr_activity_pings_v4,
    _add_github_verified_v5,
    _add_initial_reviews_checked_v6,
    _add_github_requested_reviewers_v7,
    _add_review_progress_v8,
    _add_ticket_conflicts_v9,
    _add_multiple_reviewers_v10,
)


def _rank_github_username_match(query: str, username: str) -> tuple[int, float, int, str] | None:
    q = query.casefold()
    u = username.casefold()
    if u == q:
        return (0, 0.0, len(u), u)
    if u.startswith(q):
        return (1, 0.0, len(u), u)
    pos = u.find(q)
    if pos >= 0:
        return (2, float(pos), len(u), u)
    ratio = difflib.SequenceMatcher(None, q, u).ratio()
    if ratio >= _FUZZY_SEARCH_THRESHOLD:
        return (3, -ratio, len(u), u)
    return None


class GitHubTicketsStore(SQLiteStore):
    def __init__(
        self,
        path: str | Path,
        *,
        connection_factory: ConnectionFactory = sqlite3.connect,
    ) -> None:
        # Bind runtime scans before starting workers. Administrative data deletion
        # and explicit guild lookups still cover all stored servers.
        self.runtime_guild_id: int | None = None
        self._path = Path(path)
        self._db = SQLiteConnectionManager(self._path, connection_factory=connection_factory)
        self._lock = asyncio.Lock()
        self._coord = get_path_coordination(self._path)
        self._cache_lock = threading.Lock()
        self._caches_loaded = False
        self._cache_generation: int | None = None
        self._teams_cache: dict[int, tuple[ReviewTeam, ...]] = {}
        self._team_guild_gen: dict[int, int] = {}
        self._profiles_cache: dict[tuple[int, int], Profile] = {}
        self._profile_entry_gen: dict[tuple[int, int], int] = {}

    async def aclose(self) -> None:
        """Finish writes already waiting on the store before closing SQLite."""
        async with self._lock:
            await close_sqlite_async(self.close)

    async def initialize(self) -> None:
        async with self._lock:
            await finish_thread(self._initialize_sync)

    # ------------------------------------------------------------------
    # GitHub Teams & Membership
    # ------------------------------------------------------------------

    async def sync_teams(
        self,
        guild_id: int,
        teams_with_members: Sequence[tuple[GitHubTeam, Sequence[GitHubUser]]],
        synced_at: datetime,
    ) -> tuple[ReviewTeam, ...]:
        async with self._lock:
            return await finish_thread(
                self._sync_teams_sync,
                guild_id,
                tuple((team, tuple(members)) for team, members in teams_with_members),
                synced_at,
            )

    async def upsert_team(
        self,
        guild_id: int,
        team: GitHubTeam,
        updated_at: datetime,
    ) -> ReviewTeam:
        async with self._lock:
            return await finish_thread(self._upsert_team_sync, guild_id, team, updated_at)

    async def delete_team(self, guild_id: int, team_id: int) -> bool:
        async with self._lock:
            return await finish_thread(self._delete_team_sync, guild_id, team_id)

    async def add_team_member(
        self,
        guild_id: int,
        team_id: int,
        member: GitHubUser,
    ) -> None:
        async with self._lock:
            await finish_thread(self._add_team_member_sync, guild_id, team_id, member)

    async def remove_team_member(
        self,
        guild_id: int,
        team_id: int,
        github_user_id: int,
    ) -> bool:
        async with self._lock:
            return await finish_thread(
                self._remove_team_member_sync, guild_id, team_id, github_user_id
            )

    async def list_teams(
        self,
        guild_id: int,
        *,
        include_excluded: bool = False,
    ) -> tuple[ReviewTeam, ...]:
        teams = await self._list_all_teams(guild_id)
        if include_excluded:
            return teams
        return tuple(team for team in teams if not team.excluded)

    async def get_team(self, guild_id: int, team_id: int) -> ReviewTeam | None:
        teams = await self._list_all_teams(guild_id)
        for team in teams:
            if team.team_id == team_id:
                return team
        return None

    async def set_team_excluded(
        self,
        guild_id: int,
        team_id: int,
        excluded: bool,
    ) -> ReviewTeam | None:
        async with self._lock:
            return await finish_thread(
                self._set_team_excluded_sync, guild_id, team_id, excluded
            )

    async def get_teams_last_synced_at(self, guild_id: int) -> datetime | None:
        async with self._lock:
            return await asyncio.to_thread(self._get_teams_last_synced_at_sync, guild_id)

    async def list_team_members(self, guild_id: int, team_id: int) -> tuple[TeamMember, ...]:
        async with self._lock:
            return await asyncio.to_thread(self._list_team_members_sync, guild_id, team_id)

    async def list_teams_for_profile(
        self,
        guild_id: int,
        profile: Profile,
        *,
        include_excluded: bool = False,
    ) -> tuple[ReviewTeam, ...]:
        if profile.github_user_id is None and not profile.github_username:
            return ()
        async with self._lock:
            return await asyncio.to_thread(
                self._list_teams_for_profile_sync,
                guild_id,
                profile.github_user_id,
                profile.github_username,
                include_excluded,
            )

    async def list_profiles_for_team(
        self,
        guild_id: int,
        team_id: int,
    ) -> tuple[Profile, ...]:
        async with self._lock:
            return await asyncio.to_thread(
                self._list_profiles_for_team_sync, guild_id, team_id
            )

    async def list_matching_profiles(
        self,
        guild_id: int,
        team_ids: Iterable[int],
    ) -> tuple[Profile, ...]:
        normalized_team_ids = tuple(dict.fromkeys(team_ids))
        if not normalized_team_ids:
            return ()
        async with self._lock:
            return await asyncio.to_thread(
                self._list_matching_profiles_sync,
                guild_id,
                normalized_team_ids,
            )

    # ------------------------------------------------------------------
    # Developer Profiles
    # ------------------------------------------------------------------

    async def save_profile(
        self,
        *,
        guild_id: int,
        user_id: int,
        github_user_id: int | None,
        github_username: str | None,
        automatic_pings: bool,
        updated_at: datetime,
        notify_pr_reviews: bool = True,
        notify_pr_review_comments: bool = True,
        notify_author_pushes: bool = True,
        github_verified: bool = False,
    ) -> Profile | None:
        username = github_username.strip() if github_username else ""
        normalized_username = username or None
        normalized_github_id = github_user_id if normalized_username is not None else None
        normalized_verified = (
            bool(github_verified) if normalized_username is not None else False
        )
        profile = Profile(
            guild_id=guild_id,
            user_id=user_id,
            github_user_id=normalized_github_id,
            github_username=normalized_username,
            automatic_pings=automatic_pings,
            updated_at=updated_at,
            notify_pr_reviews=notify_pr_reviews,
            notify_pr_review_comments=notify_pr_review_comments,
            notify_author_pushes=notify_author_pushes,
            github_verified=normalized_verified,
        )
        async with self._lock:
            return await finish_thread(self._save_profile_sync, profile)

    async def update_profile_ping_preferences(
        self,
        *,
        guild_id: int,
        user_id: int,
        automatic_pings: bool,
        notify_pr_reviews: bool,
        notify_pr_review_comments: bool,
        notify_author_pushes: bool,
        updated_at: datetime,
    ) -> Profile | None:
        async with self._lock:
            return await finish_thread(
                self._update_profile_ping_preferences_sync,
                guild_id,
                user_id,
                (
                    automatic_pings,
                    notify_pr_reviews,
                    notify_pr_review_comments,
                    notify_author_pushes,
                ),
                updated_at,
            )

    async def link_verified_github_account(
        self,
        *,
        guild_id: int,
        user_id: int,
        github_user_id: int,
        github_username: str,
        updated_at: datetime,
    ) -> Profile:
        normalized_username = github_username.strip()
        if not normalized_username:
            raise ValueError("github_username must not be empty")
        async with self._lock:
            return await finish_thread(
                self._link_github_account_sync,
                guild_id,
                user_id,
                GitHubUser(github_user_id, normalized_username),
                updated_at,
                True,
            )

    async def link_unverified_github_account(
        self,
        *,
        guild_id: int,
        user_id: int,
        github_user: GitHubUser,
        updated_at: datetime,
    ) -> Profile:
        """Link a GitHub account the member has not proven to own.

        Raises ``GitHubAccountAlreadyLinked`` when any other profile holds the account
        and ``GitHubAccountAlreadyVerified`` when the member has a verified link.
        """
        async with self._lock:
            return await finish_thread(
                self._link_github_account_sync,
                guild_id,
                user_id,
                github_user,
                updated_at,
                False,
            )

    async def get_profile(self, guild_id: int, user_id: int) -> Profile | None:
        key = (guild_id, user_id)
        with self._coord.state_lock:
            current_gen = self._coord.generation
        with self._cache_lock:
            if self._caches_loaded and (
                self._cache_generation == current_gen
                or self._profile_entry_gen.get(key) == current_gen
            ):
                return self._profiles_cache.get(key)
            loaded = self._caches_loaded
        if loaded:
            hit, profile = self._read_profile_from_snapshot(guild_id, user_id)
            if hit:
                return profile
            async with self._lock:
                await finish_thread(self._refresh_stale_caches_sync)
            with self._cache_lock:
                return self._profiles_cache.get(key)
        async with self._lock:
            return await asyncio.to_thread(self._get_profile_sync, guild_id, user_id)

    async def list_profiles(self, guild_id: int) -> tuple[Profile, ...]:
        async with self._lock:
            return await asyncio.to_thread(self._list_profiles_sync, guild_id)

    async def find_profile_by_github_user(
        self,
        guild_id: int,
        *,
        github_user_id: int | None = None,
        github_login: str | None = None,
    ) -> Profile | None:
        async with self._lock:
            return await asyncio.to_thread(
                self._find_profile_by_github_user_sync,
                guild_id,
                github_user_id,
                github_login,
            )

    async def search_profiles_by_github_username(
        self,
        guild_id: int,
        query: str,
        *,
        limit: int = 10,
    ) -> tuple[Profile, ...]:
        normalized = normalize_github_search_query(query)
        if not normalized or limit <= 0:
            return ()
        async with self._lock:
            return await asyncio.to_thread(
                self._search_profiles_by_github_username_sync,
                guild_id,
                normalized,
                limit,
            )

    async def delete_profile(self, guild_id: int, user_id: int) -> bool:
        async with self._lock:
            return await finish_thread(self._delete_profile_sync, guild_id, user_id)

    # ------------------------------------------------------------------
    # Tickets & Routing
    # ------------------------------------------------------------------

    async def candidate_history(
        self,
        ticket_id: int,
        candidate_user_ids: Iterable[int],
    ) -> tuple[CandidateHistory, ...]:
        user_ids = tuple(dict.fromkeys(candidate_user_ids))
        if not user_ids:
            return ()
        async with self._lock:
            return await asyncio.to_thread(
                self._candidate_history_sync,
                ticket_id,
                user_ids,
            )

    async def record_review_request_ping(
        self, ticket_id: int, user_id: int, github_user: GitHubUser, sent_at: datetime
    ) -> None:
        """Remember a ping sent outside routing, which has no response deadline."""
        async with self._lock:
            await asyncio.to_thread(
                self._record_review_request_ping_sync, ticket_id, user_id, github_user, sent_at
            )

    async def create_ticket(self, new_ticket: NewTicket) -> Ticket:
        async with self._lock:
            return await asyncio.to_thread(self._create_ticket_sync, new_ticket)

    async def activate_ticket(
        self,
        ticket_id: int,
        *,
        message_id: int,
        thread_id: int,
        protection_until: datetime | None,
        next_action: NextAction | None,
        next_action_at: datetime | None,
        updated_at: datetime,
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._activate_ticket_sync,
                ticket_id,
                (message_id, thread_id),
                (protection_until, next_action, next_action_at),
                updated_at,
            )

    async def replace_projection(
        self,
        ticket: Ticket,
        token: str,
        message_id: int,
        thread_id: int,
        now: datetime,
    ) -> int:
        async with self._lock:
            return await finish_thread(
                self._replace_projection_sync, ticket, token, message_id, thread_id, now
            )

    async def record_ticket_message(
        self,
        ticket_id: int,
        message_id: int,
        updated_at: datetime,
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._record_ticket_message_sync, ticket_id, message_id, updated_at
            )

    async def record_ticket_thread(
        self,
        ticket_id: int,
        thread_id: int,
        updated_at: datetime,
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._record_ticket_thread_sync, ticket_id, thread_id, updated_at
            )

    async def get_ticket(self, ticket_id: int) -> Ticket | None:
        async with self._lock:
            return await asyncio.to_thread(self._get_ticket_sync, ticket_id)

    async def get_ticket_by_public_token(self, public_token: str) -> Ticket | None:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_ticket_by_public_token_sync, public_token
            )

    async def get_active_ticket_by_pr(
        self,
        guild_id: int,
        repository_id: int,
        pr_number: int,
    ) -> Ticket | None:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_active_ticket_by_pr_sync, guild_id, repository_id, pr_number
            )

    async def update_ticket_from_github(
        self,
        ticket_id: int,
        *,
        pr_title: str,
        team_ids: Sequence[int],
        team_display: str,
        updated_at: datetime,
        schedule_automatic_at: datetime | None = None,
    ) -> Ticket | None:
        async with self._lock:
            return await asyncio.to_thread(
                self._update_ticket_from_github_sync,
                ticket_id,
                pr_title=pr_title,
                team_ids=tuple(dict.fromkeys(team_ids)),
                team_display=team_display,
                updated_at=updated_at,
                schedule_automatic_at=schedule_automatic_at,
            )

    async def update_review_progress(
        self,
        ticket_id: int,
        *,
        assignee_id: int,
        progress: ReviewProgress,
        updated_at: datetime,
        refresh_message: bool,
    ) -> Ticket | None:
        async with self._lock:
            return await asyncio.to_thread(
                self._update_review_progress_sync,
                ticket_id,
                assignee_id,
                progress,
                updated_at,
                refresh_message,
            )

    async def update_conflicts(
        self, ticket_id: int, *, has_conflicts: bool, updated_at: datetime
    ) -> Ticket | None:
        async with self._lock:
            return await asyncio.to_thread(
                self._update_conflicts_sync, ticket_id, has_conflicts, updated_at
            )

    async def excluded_ticket_ids(self, guild_id: int, user_id: int) -> frozenset[int]:
        async with self._lock:
            return await asyncio.to_thread(
                self._excluded_ticket_ids_sync, guild_id, user_id
            )

    async def schedule_github_direct_ping(
        self,
        ticket_id: int,
        *,
        target_user_id: int,
        next_action_at: datetime,
        updated_at: datetime,
        replace_existing_github_target: bool = False,
    ) -> Ticket | None:
        async with self._lock:
            return await asyncio.to_thread(
                self._schedule_github_direct_ping_sync,
                ticket_id,
                target_user_id=target_user_id,
                next_action_at=next_action_at,
                updated_at=updated_at,
                replace_existing_github_target=replace_existing_github_target,
            )

    async def cancel_github_direct_ping(
        self,
        ticket_id: int,
        *,
        fallback_action: NextAction | None,
        fallback_at: datetime | None,
        updated_at: datetime,
    ) -> Ticket | None:
        async with self._lock:
            return await asyncio.to_thread(
                self._cancel_github_direct_ping_sync,
                ticket_id,
                fallback_action=fallback_action,
                fallback_at=fallback_at,
                updated_at=updated_at,
            )

    async def arm_initial_automatic_schedule(
        self,
        ticket_id: int,
        *,
        next_action_at: datetime,
        updated_at: datetime,
    ) -> Ticket | None:
        async with self._lock:
            return await asyncio.to_thread(
                self._arm_initial_automatic_schedule_sync,
                ticket_id,
                next_action_at=next_action_at,
                updated_at=updated_at,
            )

    async def release_failed_direct_ping(
        self,
        ticket_id: int,
        *,
        next_action: NextAction | None,
        next_action_at: datetime | None,
        updated_at: datetime,
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._release_failed_direct_ping_sync,
                ticket_id,
                next_action=next_action,
                next_action_at=next_action_at,
                updated_at=updated_at,
            )

    async def get_ticket_for_deadline(
        self, ticket_id: int
    ) -> tuple[Ticket, datetime | None] | None:
        async with self._lock:
            return await asyncio.to_thread(self._get_ticket_for_deadline_sync, ticket_id)

    async def acknowledge_projection_sync(
        self,
        ticket_id: int,
        transition_version: int,
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._acknowledge_projection_sync_sync, ticket_id, transition_version
            )

    async def defer_projection_sync(
        self,
        ticket_id: int,
        transition_version: int,
        retry_at: datetime,
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._defer_projection_sync_sync, ticket_id, transition_version, retry_at
            )

    async def get_ticket_by_message_id(self, message_id: int) -> Ticket | None:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_ticket_by_projection_id_sync, "message_id", message_id
            )

    async def get_ticket_by_thread_id(self, thread_id: int) -> Ticket | None:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_ticket_by_projection_id_sync, "thread_id", thread_id
            )

    async def list_active_tickets(self) -> tuple[Ticket, ...]:
        async with self._lock:
            return await asyncio.to_thread(self._list_active_tickets_sync)

    async def list_projection_cleanup_tickets(self) -> tuple[Ticket, ...]:
        async with self._lock:
            return await asyncio.to_thread(self._list_projection_cleanup_tickets_sync)

    async def claim(
        self,
        ticket_id: int,
        assignee_id: int,
        protection_until: datetime,
        updated_at: datetime,
        *,
        queue_github_assign: bool = False,
        request_review: bool = False,
        respect_exclusions: bool = False,
        github_user: GitHubUser | None = None,
        ping: bool = False,
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._claim_sync,
                ticket_id,
                assignee_id,
                protection_until,
                updated_at,
                queue_github_assign=queue_github_assign,
                request_review=request_review,
                respect_exclusions=respect_exclusions,
                github_user=github_user,
                ping=ping,
            )

    async def decline(
        self,
        ticket_id: int,
        user_id: int,
        updated_at: datetime,
        *,
        protection_until: datetime | None = None,
        next_action: NextAction | None = None,
        next_action_at: datetime | None = None,
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._decline_sync,
                ticket_id,
                user_id,
                updated_at,
                (protection_until, next_action, next_action_at),
            )

    async def unassign(
        self,
        ticket_id: int,
        user_id: int,
        *,
        protection_until: datetime,
        next_action: NextAction | None,
        next_action_at: datetime | None,
        updated_at: datetime,
        queue_github_unassign: bool = False,
        excluded_at: datetime | None = None,
    ) -> int | None:
        async with self._lock:
            return await asyncio.to_thread(
                self._unassign_sync,
                ticket_id,
                user_id,
                (protection_until, next_action, next_action_at, updated_at),
                queue_github_unassign,
                excluded_at,
            )

    async def lift_unassignment(
        self, ticket_id: int, user_id: int, requested_at: datetime
    ) -> bool:
        """Let a review request override an Unassign that happened before it."""
        async with self._lock:
            return await asyncio.to_thread(
                self._lift_unassignment_sync, ticket_id, user_id, requested_at
            )

    async def list_exclusions(self, ticket_id: int) -> tuple[TicketExclusion, ...]:
        async with self._lock:
            return await asyncio.to_thread(self._list_exclusions_sync, ticket_id)

    async def reserve_ping(
        self,
        ticket_id: int,
        *,
        target_user_id: int,
        presence_tier: PresenceTier | None,
        automatic: bool,
        reserved_at: datetime,
        response_deadline: datetime,
        maximum_pings: int,
    ) -> PingReservation | None:
        async with self._lock:
            return await asyncio.to_thread(
                self._reserve_ping_sync,
                ticket_id,
                (
                    target_user_id,
                    presence_tier,
                    automatic,
                    reserved_at,
                    response_deadline,
                ),
                maximum_pings,
            )

    async def rebase_pending_ping(
        self,
        ticket_id: int,
        expected_target_id: int,
        response_deadline: datetime,
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._rebase_pending_ping_sync,
                ticket_id,
                expected_target_id,
                response_deadline,
            )

    async def acknowledge_ping(
        self,
        ticket_id: int,
        sent_at: datetime,
    ) -> TicketPing | None:
        async with self._lock:
            return await asyncio.to_thread(
                self._acknowledge_ping_sync, ticket_id, sent_at
            )

    async def settle_target_timeout(
        self,
        ticket_id: int,
        *,
        target_user_id: int,
        protection_until: datetime,
        next_action: NextAction | None,
        next_action_at: datetime | None,
        updated_at: datetime,
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._settle_target_timeout_sync,
                ticket_id,
                target_user_id,
                (protection_until, next_action, next_action_at, updated_at),
            )

    async def defer_due_ping(
        self,
        ticket_id: int,
        next_action_at: datetime,
        updated_at: datetime,
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._defer_due_ping_sync, ticket_id, next_action_at, updated_at
            )

    async def cancel_pending_automatic_ping(
        self,
        ticket_id: int,
        expected_target_id: int,
        updated_at: datetime,
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._cancel_pending_automatic_ping_sync,
                ticket_id,
                expected_target_id,
                updated_at,
            )

    async def exhaust_due_routing(
        self,
        ticket_id: int,
        expected_action: NextAction,
        updated_at: datetime,
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._exhaust_due_routing_sync, ticket_id, expected_action, updated_at
            )

    async def list_pings(self, ticket_id: int) -> tuple[TicketPing, ...]:
        async with self._lock:
            return await asyncio.to_thread(self._list_pings_sync, ticket_id)

    async def nearest_deadline(self) -> datetime | None:
        async with self._lock:
            return await asyncio.to_thread(self._nearest_deadline_sync)

    async def due_ticket_ids(self, now: datetime) -> tuple[int, ...]:
        async with self._lock:
            return await asyncio.to_thread(self._due_ticket_ids_sync, now)

    async def delete_tickets_for_channel(
        self,
        guild_id: int,
        channel_id: int,
        now: datetime,
    ) -> tuple[Ticket, ...]:
        async with self._lock:
            return await finish_thread(
                self._delete_tickets_for_channel_sync, guild_id, channel_id, now
            )

    async def delete_guild_state(self, guild_id: int) -> bool:
        async with self._lock:
            return await finish_thread(self._delete_guild_state_sync, guild_id)

    async def list_authored_tickets(self, user_id: int) -> tuple[Ticket, ...]:
        async with self._lock:
            return await asyncio.to_thread(self._list_authored_tickets_sync, user_id)

    async def begin_authored_ticket_cleanup(
        self,
        ticket_id: int,
        *,
        author_id: int,
        updated_at: datetime,
        queue_remove_label: bool = True,
    ) -> Ticket | None:
        async with self._lock:
            return await asyncio.to_thread(
                self._begin_authored_ticket_cleanup_sync,
                ticket_id,
                author_id,
                updated_at,
                queue_remove_label,
            )

    async def user_reference_guild_ids(self, user_id: int) -> tuple[int, ...]:
        async with self._lock:
            return await asyncio.to_thread(self._user_reference_guild_ids_sync, user_id)

    async def user_reference_ticket_ids(self, user_id: int) -> tuple[int, ...]:
        async with self._lock:
            return await asyncio.to_thread(self._user_reference_ticket_ids_sync, user_id)

    async def redact_user(
        self,
        user_id: int,
        *,
        protection_until_by_guild: Mapping[int, datetime],
        updated_at: datetime,
    ) -> tuple[Ticket, ...]:
        deadlines = dict(protection_until_by_guild)
        async with self._lock:
            return await finish_thread(
                self._redact_user_sync, user_id, deadlines, updated_at
            )

    async def begin_finishing(
        self,
        ticket_id: int,
        updated_at: datetime,
        *,
        message_absent: bool = False,
        thread_absent: bool = False,
        queue_remove_label: bool = False,
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._begin_finishing_sync,
                ticket_id,
                updated_at,
                message_absent,
                thread_absent,
                queue_remove_label,
            )

    async def delete_ticket(self, ticket_id: int) -> bool:
        async with self._lock:
            return await asyncio.to_thread(self._delete_ticket_sync, ticket_id)

    # ------------------------------------------------------------------
    # PR Sync Watermarks & Outbound GitHub Outbox
    # ------------------------------------------------------------------

    async def get_pr_sync_state(
        self,
        guild_id: int,
        repository_id: int,
        pr_number: int,
    ) -> PullRequestSyncState | None:
        async with self._lock:
            return await asyncio.to_thread(
                self._get_pr_sync_state_sync, guild_id, repository_id, pr_number
            )

    async def save_pr_sync_state(self, state: PullRequestSyncState, *, ticket_id: int) -> None:
        async with self._lock:
            await finish_thread(self._save_pr_sync_state_sync, state, ticket_id)

    async def delete_pr_sync_state(
        self,
        guild_id: int,
        repository_id: int,
        pr_number: int,
    ) -> None:
        async with self._lock:
            await asyncio.to_thread(
                self._delete_pr_sync_state_sync, guild_id, repository_id, pr_number
            )

    async def enqueue_outbox(
        self,
        *,
        guild_id: int,
        repository_id: int,
        pr_number: int,
        repository_full_name: str,
        operation: GitHubOutboxOperation,
        payload: object,
        now: datetime,
        actor_user_id: int | None = None,
    ) -> GitHubOutboxItem:
        serialized = json.dumps(payload, separators=(",", ":"), sort_keys=True)
        async with self._lock:
            return await finish_thread(
                self._enqueue_outbox_sync,
                (guild_id, repository_id, pr_number, repository_full_name),
                (operation, serialized, now, actor_user_id),
            )

    async def is_outbox_pending(self, outbox_id: int) -> bool:
        async with self._lock:
            return await asyncio.to_thread(self._is_outbox_pending_sync, outbox_id)

    async def list_due_outbox(
        self,
        now: datetime,
        *,
        limit: int = 50,
    ) -> tuple[GitHubOutboxItem, ...]:
        async with self._lock:
            return await asyncio.to_thread(self._list_due_outbox_sync, now, limit)

    async def nearest_outbox_time(self) -> datetime | None:
        async with self._lock:
            return await asyncio.to_thread(self._nearest_outbox_time_sync)

    async def has_pending_outbox(
        self,
        guild_id: int,
        repository_id: int,
        pr_number: int,
        operations: Iterable[GitHubOutboxOperation],
        *,
        include_failed: bool = False,
    ) -> bool:
        ops = tuple(op.value for op in operations)
        if not ops:
            return False
        async with self._lock:
            return await asyncio.to_thread(
                self._has_pending_outbox_sync,
                guild_id,
                repository_id,
                pr_number,
                ops,
                include_failed,
            )

    async def complete_outbox(self, outbox_id: int) -> bool:
        async with self._lock:
            return await asyncio.to_thread(self._complete_outbox_sync, outbox_id)

    async def reschedule_outbox(
        self,
        outbox_id: int,
        next_attempt_at: datetime,
        updated_at: datetime,
        *,
        increment_attempts: bool = True,
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._reschedule_outbox_sync,
                outbox_id,
                next_attempt_at,
                updated_at,
                increment_attempts,
            )

    async def mark_outbox_failed(
        self,
        outbox_id: int,
        updated_at: datetime,
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._mark_outbox_failed_sync, outbox_id, updated_at
            )

    async def requeue_failed_outbox(self, now: datetime) -> int:
        async with self._lock:
            return await asyncio.to_thread(self._requeue_failed_outbox_sync, now)

    async def has_org_invite_request(
        self,
        guild_id: int,
        user_id: int,
        github_user_id: int,
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._has_org_invite_request_sync, guild_id, user_id, github_user_id
            )

    async def record_org_invite_request(
        self,
        guild_id: int,
        user_id: int,
        github_user_id: int,
        github_login: str,
        requested_at: datetime,
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._record_org_invite_request_sync,
                guild_id,
                user_id,
                github_user_id,
                github_login,
                requested_at,
            )

    async def delete_org_invite_request(
        self,
        guild_id: int,
        user_id: int,
        github_user_id: int,
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._delete_org_invite_request_sync, guild_id, user_id, github_user_id
            )

    async def mark_org_invite_request_sent(
        self,
        guild_id: int,
        user_id: int,
        github_user_id: int,
    ) -> bool:
        async with self._lock:
            return await asyncio.to_thread(
                self._mark_org_invite_request_sent_sync,
                guild_id,
                user_id,
                github_user_id,
            )

    async def clear_pending_org_invite_requests(self) -> int:
        async with self._lock:
            return await asyncio.to_thread(self._clear_pending_org_invite_requests_sync)

    # ------------------------------------------------------------------
    # Cache & Path Coordination
    # ------------------------------------------------------------------

    async def _list_all_teams(self, guild_id: int) -> tuple[ReviewTeam, ...]:
        with self._coord.state_lock:
            current_gen = self._coord.generation
        with self._cache_lock:
            if self._caches_loaded and (
                self._cache_generation == current_gen
                or self._team_guild_gen.get(guild_id) == current_gen
            ):
                return self._teams_cache.get(guild_id, ())
            loaded = self._caches_loaded
        if loaded:
            hit, teams = self._read_guild_teams_from_snapshot(guild_id)
            if hit:
                return teams
            async with self._lock:
                await finish_thread(self._refresh_stale_caches_sync)
            with self._cache_lock:
                return self._teams_cache.get(guild_id, ())
        async with self._lock:
            return await asyncio.to_thread(self._list_teams_sync, guild_id)

    def _load_guild_teams_with_conn(
        self, connection: sqlite3.Connection, guild_id: int
    ) -> tuple[ReviewTeam, ...]:
        rows = connection.execute(
            "SELECT * FROM github_teams WHERE guild_id = ? ORDER BY name COLLATE NOCASE, team_id",
            (guild_id,),
        ).fetchall()
        return tuple(_decode_team(row) for row in rows)

    def _load_guild_profiles_with_conn(
        self, connection: sqlite3.Connection, guild_id: int
    ) -> tuple[Profile, ...]:
        rows = connection.execute(
            "SELECT * FROM profiles WHERE guild_id = ?",
            (guild_id,),
        ).fetchall()
        return tuple(_decode_profile(row) for row in rows)

    @staticmethod
    def _pack_team(team: ReviewTeam) -> tuple[int, int, str, str, bool, str]:
        return (
            team.team_id,
            team.guild_id,
            team.slug,
            team.name,
            team.excluded,
            _serialize_datetime(team.updated_at),
        )

    @staticmethod
    def _unpack_team(item: tuple[int, int, str, str, bool, str]) -> ReviewTeam:
        return ReviewTeam(
            team_id=item[0],
            guild_id=item[1],
            slug=item[2],
            name=item[3],
            excluded=item[4],
            updated_at=_deserialize_datetime(item[5]),
        )

    @staticmethod
    def _pack_profile(
        profile: Profile,
    ) -> tuple[int, int, int | None, str | None, bool, str, bool, bool, bool, bool]:
        return (
            profile.guild_id,
            profile.user_id,
            profile.github_user_id,
            profile.github_username,
            profile.automatic_pings,
            _serialize_datetime(profile.updated_at),
            profile.notify_pr_reviews,
            profile.notify_pr_review_comments,
            profile.notify_author_pushes,
            profile.github_verified,
        )

    @staticmethod
    def _unpack_profile(
        item: tuple[int, int, int | None, str | None, bool, str, bool, bool, bool, bool],
    ) -> Profile:
        return Profile(
            guild_id=item[0],
            user_id=item[1],
            github_user_id=item[2],
            github_username=item[3],
            automatic_pings=item[4],
            updated_at=_deserialize_datetime(item[5]),
            notify_pr_reviews=item[6],
            notify_pr_review_comments=item[7],
            notify_author_pushes=item[8],
            github_verified=item[9],
        )

    def _publish_mutation(
        self,
        update_local: Callable[[], object],
        update_snapshot: Callable[[dict[int, tuple[object, ...]], dict[tuple[int, int], object]], object],
    ) -> None:
        with self._coord.state_lock:
            prev_gen = self._coord.generation
            self._coord.generation = prev_gen + 1
            new_gen = self._coord.generation
            raw_teams = self._coord.snapshot.get("teams")
            raw_profiles = self._coord.snapshot.get("profiles")
            if raw_teams is not None and raw_profiles is not None:
                update_snapshot(raw_teams, raw_profiles)
        with self._cache_lock:
            if self._caches_loaded:
                update_local()
                if self._cache_generation == prev_gen:
                    self._cache_generation = new_gen

    def _read_guild_teams_from_snapshot(
        self, guild_id: int
    ) -> tuple[bool, tuple[ReviewTeam, ...]]:
        with self._coord.state_lock:
            current_gen = self._coord.generation
            raw_teams = self._coord.snapshot.get("teams")
            if raw_teams is None:
                return False, ()
            packed = raw_teams.get(guild_id, ())
        teams = tuple(self._unpack_team(item) for item in packed)
        with self._cache_lock:
            if self._caches_loaded and (
                self._team_guild_gen.get(guild_id, -1) < current_gen
                and (
                    self._cache_generation is None
                    or self._cache_generation < current_gen
                )
            ):
                self._apply_guild_teams(guild_id, teams)
                if teams:
                    self._team_guild_gen[guild_id] = current_gen
                else:
                    self._team_guild_gen.pop(guild_id, None)
        return True, teams

    def _read_profile_from_snapshot(
        self, guild_id: int, user_id: int
    ) -> tuple[bool, Profile | None]:
        key = (guild_id, user_id)
        with self._coord.state_lock:
            current_gen = self._coord.generation
            raw_profiles = self._coord.snapshot.get("profiles")
            if raw_profiles is None:
                return False, None
            packed = raw_profiles.get(key)
        profile = None if packed is None else self._unpack_profile(packed)
        with self._cache_lock:
            if self._caches_loaded and (
                self._profile_entry_gen.get(key, -1) < current_gen
                and (
                    self._cache_generation is None
                    or self._cache_generation < current_gen
                )
            ):
                if profile is None:
                    self._profiles_cache.pop(key, None)
                    self._profile_entry_gen.pop(key, None)
                else:
                    self._profiles_cache[key] = profile
                    self._profile_entry_gen[key] = current_gen
        return True, profile

    def _apply_guild_teams(
        self, guild_id: int, teams: tuple[ReviewTeam, ...]
    ) -> None:
        if teams:
            self._teams_cache[guild_id] = teams
        else:
            self._teams_cache.pop(guild_id, None)

    def _apply_guild_teams_snapshot(
        self,
        raw_teams: dict[int, tuple[object, ...]],
        guild_id: int,
        teams: tuple[ReviewTeam, ...],
    ) -> None:
        if teams:
            raw_teams[guild_id] = tuple(self._pack_team(item) for item in teams)
        else:
            raw_teams.pop(guild_id, None)

    def _apply_guild_profiles(
        self, guild_id: int, profiles: tuple[Profile, ...]
    ) -> None:
        for key in [k for k in self._profiles_cache if k[0] == guild_id]:
            self._profiles_cache.pop(key, None)
        for profile in profiles:
            self._profiles_cache[(profile.guild_id, profile.user_id)] = profile

    def _apply_guild_profiles_snapshot(
        self,
        raw_profiles: dict[tuple[int, int], object],
        guild_id: int,
        profiles: tuple[Profile, ...],
    ) -> None:
        for key in [k for k in raw_profiles if k[0] == guild_id]:
            raw_profiles.pop(key, None)
        for profile in profiles:
            raw_profiles[(profile.guild_id, profile.user_id)] = self._pack_profile(profile)

    def _reload_caches_with_conn(self, connection: sqlite3.Connection) -> None:
        teams_by_guild: dict[int, list[ReviewTeam]] = {}
        for row in connection.execute(
            "SELECT * FROM github_teams ORDER BY guild_id, name COLLATE NOCASE, team_id"
        ).fetchall():
            team = _decode_team(row)
            teams_by_guild.setdefault(team.guild_id, []).append(team)
        profiles_by_key: dict[tuple[int, int], Profile] = {}
        for row in connection.execute("SELECT * FROM profiles").fetchall():
            profile = _decode_profile(row)
            profiles_by_key[(profile.guild_id, profile.user_id)] = profile

        frozen_teams = {gid: tuple(items) for gid, items in teams_by_guild.items()}
        packed_teams = {
            gid: tuple(self._pack_team(item) for item in items)
            for gid, items in frozen_teams.items()
        }
        packed_profiles = {
            key: self._pack_profile(item)
            for key, item in profiles_by_key.items()
        }
        with self._coord.state_lock:
            generation = self._coord.generation
            self._coord.snapshot["teams"] = packed_teams
            self._coord.snapshot["profiles"] = packed_profiles
        with self._cache_lock:
            self._teams_cache = frozen_teams
            self._team_guild_gen.clear()
            self._profiles_cache = profiles_by_key
            self._profile_entry_gen.clear()
            self._cache_generation = generation
            self._caches_loaded = True

    def _refresh_stale_caches_sync(self) -> None:
        with self._coord.write_lock, self._db.connection() as connection:
            self._reload_caches_with_conn(connection)

    def _initialize_sync(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._coord.write_lock, self._db.connection() as connection:
            apply_migrations(connection, MIGRATIONS, label="GitHub Tickets")
            self._reload_caches_with_conn(connection)

    # ------------------------------------------------------------------
    # Synchronous SQLite Implementations
    # ------------------------------------------------------------------

    def _sync_teams_sync(
        self,
        guild_id: int,
        teams_with_members: tuple[tuple[GitHubTeam, tuple[GitHubUser, ...]], ...],
        synced_at: datetime,
    ) -> tuple[ReviewTeam, ...]:
        timestamp = _serialize_datetime(synced_at)
        with self._coord.write_lock, self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing_team_ids = {
                    int(row["team_id"])
                    for row in connection.execute(
                        "SELECT team_id FROM github_teams WHERE guild_id = ?",
                        (guild_id,),
                    ).fetchall()
                }
                excluded_ids = {
                    int(row["team_id"])
                    for row in connection.execute(
                        "SELECT team_id FROM github_excluded_teams WHERE guild_id = ?",
                        (guild_id,),
                    ).fetchall()
                }
                incoming_ids = {team.team_id for team, _ in teams_with_members}
                for stale_id in existing_team_ids.difference(incoming_ids):
                    connection.execute(
                        "DELETE FROM github_teams WHERE guild_id = ? AND team_id = ?",
                        (guild_id, stale_id),
                    )
                    connection.execute(
                        "DELETE FROM ticket_teams WHERE guild_id = ? AND team_id = ?",
                        (guild_id, stale_id),
                    )

                members_by_login: dict[str, set[tuple[int, str]]] = {}
                members_by_id: dict[int, str] = {}
                for team, members in teams_with_members:
                    excluded = team.team_id in excluded_ids
                    connection.execute(
                        """
                        INSERT INTO github_teams (
                            guild_id, team_id, slug, name, excluded, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT (guild_id, team_id) DO UPDATE SET
                            slug = excluded.slug,
                            name = excluded.name,
                            excluded = excluded.excluded,
                            updated_at = excluded.updated_at
                        """,
                        (
                            guild_id,
                            team.team_id,
                            team.slug,
                            team.name,
                            int(excluded),
                            timestamp,
                        ),
                    )
                    connection.execute(
                        "DELETE FROM github_team_members WHERE guild_id = ? AND team_id = ?",
                        (guild_id, team.team_id),
                    )
                    deduped_members = {member.user_id: member for member in members}
                    connection.executemany(
                        """
                        INSERT INTO github_team_members (
                            guild_id, team_id, github_user_id, github_login
                        ) VALUES (?, ?, ?, ?)
                        """,
                        (
                            (guild_id, team.team_id, member.user_id, member.login)
                            for member in deduped_members.values()
                        ),
                    )
                    for member in deduped_members.values():
                        members_by_id[member.user_id] = member.login
                        members_by_login.setdefault(member.login.casefold(), set()).add(
                            (member.user_id, member.login)
                        )

                # Backfill numeric GitHub IDs for pre-existing profiles and refresh renamed logins.
                profile_rows = connection.execute(
                    "SELECT * FROM profiles WHERE guild_id = ?",
                    (guild_id,),
                ).fetchall()
                claimed_github_ids = {
                    int(row["github_user_id"])
                    for row in profile_rows
                    if row["github_user_id"] is not None
                }
                for row in profile_rows:
                    row_user_id = int(row["user_id"])
                    gh_id = (
                        int(row["github_user_id"])
                        if row["github_user_id"] is not None
                        else None
                    )
                    gh_login = (
                        str(row["github_username"])
                        if row["github_username"] is not None
                        else None
                    )
                    if gh_id is not None:
                        latest_login = members_by_id.get(gh_id)
                        if latest_login is not None and latest_login != gh_login:
                            connection.execute(
                                """
                                UPDATE profiles
                                SET github_username = ?, updated_at = ?
                                WHERE guild_id = ? AND user_id = ?
                                """,
                                (latest_login, timestamp, guild_id, row_user_id),
                            )
                    elif gh_login is not None:
                        matches = members_by_login.get(gh_login.casefold())
                        if matches and len(matches) == 1:
                            matched_id, matched_login = next(iter(matches))
                            if matched_id not in claimed_github_ids:
                                claimed_github_ids.add(matched_id)
                                connection.execute(
                                    """
                                    UPDATE profiles
                                    SET github_user_id = ?, github_username = ?, updated_at = ?
                                    WHERE guild_id = ? AND user_id = ?
                                    """,
                                    (matched_id, matched_login, timestamp, guild_id, row_user_id),
                                )

                connection.execute(
                    """
                    INSERT INTO github_team_sync_state (guild_id, last_synced_at)
                    VALUES (?, ?)
                    ON CONFLICT (guild_id) DO UPDATE SET
                        last_synced_at = excluded.last_synced_at
                    """,
                    (guild_id, timestamp),
                )
                teams = self._load_guild_teams_with_conn(connection, guild_id)
                profiles = self._load_guild_profiles_with_conn(connection, guild_id)
                connection.commit()
            except Exception:
                connection.rollback()
                raise

            def _apply() -> None:
                self._apply_guild_teams(guild_id, teams)
                self._apply_guild_profiles(guild_id, profiles)

            def _apply_snapshot(raw_teams, raw_profs) -> None:
                self._apply_guild_teams_snapshot(raw_teams, guild_id, teams)
                self._apply_guild_profiles_snapshot(raw_profs, guild_id, profiles)

            self._publish_mutation(_apply, _apply_snapshot)
            return teams

    def _upsert_team_sync(
        self,
        guild_id: int,
        team: GitHubTeam,
        updated_at: datetime,
    ) -> ReviewTeam:
        timestamp = _serialize_datetime(updated_at)
        with self._coord.write_lock, self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    """
                    INSERT INTO github_teams (
                        guild_id, team_id, slug, name, excluded, updated_at
                    ) VALUES (?, ?, ?, ?, 0, ?)
                    ON CONFLICT (guild_id, team_id) DO UPDATE SET
                        slug = excluded.slug,
                        name = excluded.name,
                        updated_at = excluded.updated_at
                    """,
                    (guild_id, team.team_id, team.slug, team.name, timestamp),
                )
                row = connection.execute(
                    "SELECT * FROM github_teams WHERE guild_id = ? AND team_id = ?",
                    (guild_id, team.team_id),
                ).fetchone()
                if row is None:
                    raise RuntimeError("upserted team could not be loaded")
                saved = _decode_team(row)
                teams = self._load_guild_teams_with_conn(connection, guild_id)
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            self._publish_mutation(
                lambda: self._apply_guild_teams(guild_id, teams),
                lambda raw_teams, _raw_profs: self._apply_guild_teams_snapshot(
                    raw_teams, guild_id, teams
                ),
            )
            return saved

    def _delete_team_sync(self, guild_id: int, team_id: int) -> bool:
        with self._coord.write_lock, self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                cursor = connection.execute(
                    "DELETE FROM github_teams WHERE guild_id = ? AND team_id = ?",
                    (guild_id, team_id),
                )
                connection.execute(
                    "DELETE FROM ticket_teams WHERE guild_id = ? AND team_id = ?",
                    (guild_id, team_id),
                )
                teams = self._load_guild_teams_with_conn(connection, guild_id)
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            if cursor.rowcount > 0:
                self._publish_mutation(
                    lambda: self._apply_guild_teams(guild_id, teams),
                    lambda raw_teams, _raw_profs: self._apply_guild_teams_snapshot(
                        raw_teams, guild_id, teams
                    ),
                )
            return cursor.rowcount > 0

    def _add_team_member_sync(
        self,
        guild_id: int,
        team_id: int,
        member: GitHubUser,
    ) -> None:
        with self._db.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO github_team_members (
                    guild_id, team_id, github_user_id, github_login
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT (guild_id, team_id, github_user_id) DO UPDATE SET
                    github_login = excluded.github_login
                """,
                (guild_id, team_id, member.user_id, member.login),
            )

    def _remove_team_member_sync(
        self,
        guild_id: int,
        team_id: int,
        github_user_id: int,
    ) -> bool:
        with self._db.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                DELETE FROM github_team_members
                WHERE guild_id = ? AND team_id = ? AND github_user_id = ?
                """,
                (guild_id, team_id, github_user_id),
            )
            return cursor.rowcount > 0

    def _list_teams_sync(self, guild_id: int) -> tuple[ReviewTeam, ...]:
        with self._db.connection() as connection:
            return self._load_guild_teams_with_conn(connection, guild_id)

    def _set_team_excluded_sync(
        self,
        guild_id: int,
        team_id: int,
        excluded: bool,
    ) -> ReviewTeam | None:
        with self._coord.write_lock, self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                cursor = connection.execute(
                    """
                    UPDATE github_teams
                    SET excluded = ?
                    WHERE guild_id = ? AND team_id = ?
                    """,
                    (int(excluded), guild_id, team_id),
                )
                if cursor.rowcount == 0:
                    connection.rollback()
                    return None
                if excluded:
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO github_excluded_teams (guild_id, team_id)
                        VALUES (?, ?)
                        """,
                        (guild_id, team_id),
                    )
                else:
                    connection.execute(
                        """
                        DELETE FROM github_excluded_teams
                        WHERE guild_id = ? AND team_id = ?
                        """,
                        (guild_id, team_id),
                    )
                row = connection.execute(
                    "SELECT * FROM github_teams WHERE guild_id = ? AND team_id = ?",
                    (guild_id, team_id),
                ).fetchone()
                assert row is not None
                updated = _decode_team(row)
                teams = self._load_guild_teams_with_conn(connection, guild_id)
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            self._publish_mutation(
                lambda: self._apply_guild_teams(guild_id, teams),
                lambda raw_teams, _raw_profs: self._apply_guild_teams_snapshot(
                    raw_teams, guild_id, teams
                ),
            )
            return updated

    def _get_teams_last_synced_at_sync(self, guild_id: int) -> datetime | None:
        with self._db.connection() as connection:
            row = connection.execute(
                "SELECT last_synced_at FROM github_team_sync_state WHERE guild_id = ?",
                (guild_id,),
            ).fetchone()
        return _deserialize_datetime(str(row["last_synced_at"])) if row is not None else None

    def _list_team_members_sync(
        self,
        guild_id: int,
        team_id: int,
    ) -> tuple[TeamMember, ...]:
        with self._db.connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM github_team_members
                WHERE guild_id = ? AND team_id = ?
                ORDER BY github_login COLLATE NOCASE, github_user_id
                """,
                (guild_id, team_id),
            ).fetchall()
        return tuple(
            TeamMember(
                guild_id=int(row["guild_id"]),
                team_id=int(row["team_id"]),
                github_user_id=int(row["github_user_id"]),
                github_login=str(row["github_login"]),
            )
            for row in rows
        )

    def _list_teams_for_profile_sync(
        self,
        guild_id: int,
        github_user_id: int | None,
        github_username: str | None,
        include_excluded: bool,
    ) -> tuple[ReviewTeam, ...]:
        excluded_filter = "" if include_excluded else "AND gt.excluded = 0"
        with self._db.connection() as connection:
            if github_user_id is not None:
                rows = connection.execute(
                    f"""
                    SELECT DISTINCT gt.*
                    FROM github_teams AS gt
                    JOIN github_team_members AS gm
                        ON gm.guild_id = gt.guild_id AND gm.team_id = gt.team_id
                    WHERE gt.guild_id = ?
                        AND gm.github_user_id = ?
                        {excluded_filter}
                    ORDER BY gt.name COLLATE NOCASE, gt.team_id
                    """,
                    (guild_id, github_user_id),
                ).fetchall()
            elif github_username:
                rows = connection.execute(
                    f"""
                    SELECT DISTINCT gt.*
                    FROM github_teams AS gt
                    JOIN github_team_members AS gm
                        ON gm.guild_id = gt.guild_id AND gm.team_id = gt.team_id
                    WHERE gt.guild_id = ?
                        AND gm.github_login = ? COLLATE NOCASE
                        {excluded_filter}
                    ORDER BY gt.name COLLATE NOCASE, gt.team_id
                    """,
                    (guild_id, github_username),
                ).fetchall()
            else:
                rows = []
            return tuple(_decode_team(row) for row in rows)

    def _list_profiles_for_team_sync(
        self,
        guild_id: int,
        team_id: int,
    ) -> tuple[Profile, ...]:
        with self._db.connection() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT p.*
                FROM profiles AS p
                JOIN github_team_members AS gm
                    ON gm.guild_id = p.guild_id
                    AND gm.team_id = ?
                    AND (
                        (p.github_user_id IS NOT NULL AND p.github_user_id = gm.github_user_id)
                        OR (
                            p.github_user_id IS NULL
                            AND p.github_username IS NOT NULL
                            AND p.github_username = gm.github_login COLLATE NOCASE
                        )
                    )
                WHERE p.guild_id = ?
                ORDER BY p.user_id
                """,
                (team_id, guild_id),
            ).fetchall()
            return tuple(_decode_profile(row) for row in rows)

    def _list_matching_profiles_sync(
        self,
        guild_id: int,
        team_ids: tuple[int, ...],
    ) -> tuple[Profile, ...]:
        placeholders = ", ".join("?" for _ in team_ids)
        with self._db.connection() as connection:
            rows = connection.execute(
                f"""
                SELECT DISTINCT p.*
                FROM profiles AS p
                JOIN github_team_members AS gm
                    ON gm.guild_id = p.guild_id
                    AND gm.team_id IN ({placeholders})
                    AND (
                        (p.github_user_id IS NOT NULL AND p.github_user_id = gm.github_user_id)
                        OR (
                            p.github_user_id IS NULL
                            AND p.github_username IS NOT NULL
                            AND p.github_username = gm.github_login COLLATE NOCASE
                        )
                    )
                JOIN github_teams AS gt
                    ON gt.guild_id = gm.guild_id
                    AND gt.team_id = gm.team_id
                    AND gt.excluded = 0
                WHERE p.guild_id = ?
                    AND p.automatic_pings = 1
                ORDER BY p.user_id
                """,
                (*team_ids, guild_id),
            ).fetchall()
            return tuple(_decode_profile(row) for row in rows)

    def _upsert_profile_in_txn(
        self,
        connection: sqlite3.Connection,
        profile: Profile,
    ) -> tuple[Profile, tuple[tuple[int, Profile | None], ...]]:
        guild_id = profile.guild_id
        user_id = profile.user_id
        github_user_id = profile.github_user_id
        github_username = profile.github_username
        automatic_pings = profile.automatic_pings
        timestamp = _serialize_datetime(profile.updated_at)
        reclaimed_list: list[tuple[int, Profile | None]] = []

        if github_user_id is not None:
            conflicts = connection.execute(
                """
                SELECT
                    user_id, github_verified, automatic_pings, notify_pr_reviews,
                    notify_pr_review_comments, notify_author_pushes
                FROM profiles
                WHERE guild_id = ?
                    AND user_id <> ?
                    AND (
                        github_user_id = ?
                        OR (
                            github_user_id IS NULL
                            AND github_username IS NOT NULL
                            AND ? IS NOT NULL
                            AND github_username = ? COLLATE NOCASE
                        )
                    )
                """,
                (guild_id, user_id, github_user_id, github_username, github_username),
            ).fetchall()
            if conflicts:
                if not profile.github_verified or any(
                    bool(conflict["github_verified"]) for conflict in conflicts
                ):
                    raise GitHubAccountAlreadyLinked(str(github_user_id))
                for conflict in conflicts:
                    reclaimed_user_id = int(conflict["user_id"])
                    connection.execute(
                        """
                        DELETE FROM github_org_invite_requests
                        WHERE guild_id = ? AND user_id = ? AND github_user_id = ?
                        """,
                        (guild_id, reclaimed_user_id, github_user_id),
                    )
                    if all(
                        bool(conflict[preference])
                        for preference in (
                            "automatic_pings",
                            "notify_pr_reviews",
                            "notify_pr_review_comments",
                            "notify_author_pushes",
                        )
                    ):
                        connection.execute(
                            "DELETE FROM profiles WHERE guild_id = ? AND user_id = ?",
                            (guild_id, reclaimed_user_id),
                        )
                        reclaimed_list.append((reclaimed_user_id, None))
                    else:
                        connection.execute(
                            """
                            UPDATE profiles
                            SET github_user_id = NULL,
                                github_username = NULL,
                                github_verified = 0,
                                updated_at = ?
                            WHERE guild_id = ? AND user_id = ?
                            """,
                            (timestamp, guild_id, reclaimed_user_id),
                        )
                        reclaimed_row = connection.execute(
                            "SELECT * FROM profiles WHERE guild_id = ? AND user_id = ?",
                            (guild_id, reclaimed_user_id),
                        ).fetchone()
                        reclaimed_list.append(
                            (
                                reclaimed_user_id,
                                _decode_profile(reclaimed_row)
                                if reclaimed_row is not None
                                else None,
                            )
                        )

        if github_user_id is not None or github_username:
            # The PR cursor may have advanced while this account was unlinked.
            connection.execute(
                """
                UPDATE ticket_reviewers SET review_history_read = 0
                WHERE user_id = ? AND ticket_id IN (SELECT ticket_id FROM tickets WHERE guild_id = ?)
                    AND NOT EXISTS (
                        SELECT 1 FROM profiles WHERE guild_id = ? AND user_id = ?
                            AND github_user_id IS ? AND github_username IS ? COLLATE NOCASE
                    )
                """,
                (user_id, guild_id, guild_id, user_id, github_user_id, github_username),
            )

        connection.execute(
            """
            INSERT INTO profiles (
                guild_id, user_id, github_user_id, github_username,
                automatic_pings, updated_at,
                notify_pr_reviews, notify_pr_review_comments,
                notify_author_pushes, github_verified
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (guild_id, user_id) DO UPDATE SET
                github_user_id = excluded.github_user_id,
                github_username = excluded.github_username,
                automatic_pings = excluded.automatic_pings,
                updated_at = excluded.updated_at,
                notify_pr_reviews = excluded.notify_pr_reviews,
                notify_pr_review_comments = excluded.notify_pr_review_comments,
                notify_author_pushes = excluded.notify_author_pushes,
                github_verified = excluded.github_verified
            """,
            (
                guild_id,
                user_id,
                github_user_id,
                github_username,
                int(automatic_pings),
                timestamp,
                int(profile.notify_pr_reviews),
                int(profile.notify_pr_review_comments),
                int(profile.notify_author_pushes),
                int(profile.github_verified),
            ),
        )
        row = connection.execute(
            "SELECT * FROM profiles WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        ).fetchone()
        if row is None:
            raise RuntimeError("saved profile could not be loaded")
        if github_user_id is not None or github_username:
            # Claims made before linking belong to the first linked account.
            connection.execute(
                """
                UPDATE ticket_reviewers SET github_id = ?, github_login = ?
                WHERE user_id = ? AND github_id IS NULL
                    AND (github_login IS NULL OR github_login = ? COLLATE NOCASE)
                    AND ticket_id IN (SELECT ticket_id FROM tickets WHERE guild_id = ?)
                """,
                (github_user_id, github_username, user_id, github_username, guild_id),
            )
        return _decode_profile(row), tuple(reclaimed_list)

    def _publish_profile_mutation(
        self,
        saved: Profile,
        reclaimed: tuple[tuple[int, Profile | None], ...],
    ) -> None:
        guild_id = saved.guild_id
        user_id = saved.user_id
        packed_saved = self._pack_profile(saved)
        packed_reclaimed = tuple(
            (
                reclaimed_uid,
                self._pack_profile(reclaimed_prof) if reclaimed_prof is not None else None,
            )
            for reclaimed_uid, reclaimed_prof in reclaimed
        )

        def update_local() -> None:
            for reclaimed_uid, reclaimed_prof in reclaimed:
                reclaimed_key = (guild_id, reclaimed_uid)
                if reclaimed_prof is None:
                    self._profiles_cache.pop(reclaimed_key, None)
                else:
                    self._profiles_cache[reclaimed_key] = reclaimed_prof
            self._profiles_cache[(guild_id, user_id)] = saved

        def update_snapshot(
            _raw_teams: dict[int, tuple[object, ...]],
            raw_profs: dict[tuple[int, int], object],
        ) -> None:
            for reclaimed_uid, packed_prof in packed_reclaimed:
                reclaimed_key = (guild_id, reclaimed_uid)
                if packed_prof is None:
                    raw_profs.pop(reclaimed_key, None)
                else:
                    raw_profs[reclaimed_key] = packed_prof
            raw_profs[(guild_id, user_id)] = packed_saved

        self._publish_mutation(update_local, update_snapshot)

    def _save_profile_sync(self, profile: Profile) -> Profile | None:
        guild_id = profile.guild_id
        user_id = profile.user_id
        github_user_id = profile.github_user_id
        github_username = profile.github_username
        automatic_pings = profile.automatic_pings
        with self._coord.write_lock, self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                if github_username is None and github_user_id is None and not automatic_pings:
                    connection.execute(
                        "DELETE FROM profiles WHERE guild_id = ? AND user_id = ?",
                        (guild_id, user_id),
                    )
                    connection.commit()
                    self._publish_mutation(
                        lambda: self._profiles_cache.pop((guild_id, user_id), None),
                        lambda _raw_teams, raw_profs: raw_profs.pop(
                            (guild_id, user_id), None
                        ),
                    )
                    return None

                saved, reclaimed = self._upsert_profile_in_txn(connection, profile)
                connection.commit()
            except Exception:
                connection.rollback()
                raise

            self._publish_profile_mutation(saved, reclaimed)
            return saved

    def _update_profile_ping_preferences_sync(
        self,
        guild_id: int,
        user_id: int,
        preferences: tuple[bool, bool, bool, bool],
        updated_at: datetime,
    ) -> Profile | None:
        (
            automatic_pings,
            notify_pr_reviews,
            notify_pr_review_comments,
            notify_author_pushes,
        ) = preferences
        timestamp = _serialize_datetime(updated_at)
        with self._coord.write_lock, self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing = connection.execute(
                    "SELECT * FROM profiles WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
                has_github_link = existing is not None and (
                    existing["github_username"] is not None
                    or existing["github_user_id"] is not None
                )
                if has_github_link:
                    connection.execute(
                        """
                        UPDATE profiles
                        SET automatic_pings = ?,
                            notify_pr_reviews = ?,
                            notify_pr_review_comments = ?,
                            notify_author_pushes = ?,
                            updated_at = ?
                        WHERE guild_id = ? AND user_id = ?
                        """,
                        (
                            int(automatic_pings),
                            int(notify_pr_reviews),
                            int(notify_pr_review_comments),
                            int(notify_author_pushes),
                            timestamp,
                            guild_id,
                            user_id,
                        ),
                    )
                elif all(preferences):
                    # Every ping is on by default, so an unlinked row would hold nothing
                    connection.execute(
                        "DELETE FROM profiles WHERE guild_id = ? AND user_id = ?",
                        (guild_id, user_id),
                    )
                    connection.commit()
                    self._publish_mutation(
                        lambda: self._profiles_cache.pop((guild_id, user_id), None),
                        lambda _raw_teams, raw_profs: raw_profs.pop(
                            (guild_id, user_id), None
                        ),
                    )
                    return None
                else:
                    connection.execute(
                        """
                        INSERT INTO profiles (
                            guild_id, user_id, github_user_id, github_username,
                            automatic_pings, updated_at,
                            notify_pr_reviews, notify_pr_review_comments,
                            notify_author_pushes, github_verified
                        ) VALUES (?, ?, NULL, NULL, ?, ?, ?, ?, ?, 0)
                        ON CONFLICT (guild_id, user_id) DO UPDATE SET
                            automatic_pings = excluded.automatic_pings,
                            updated_at = excluded.updated_at,
                            notify_pr_reviews = excluded.notify_pr_reviews,
                            notify_pr_review_comments = excluded.notify_pr_review_comments,
                            notify_author_pushes = excluded.notify_author_pushes
                        """,
                        (
                            guild_id,
                            user_id,
                            int(automatic_pings),
                            timestamp,
                            int(notify_pr_reviews),
                            int(notify_pr_review_comments),
                            int(notify_author_pushes),
                        ),
                    )
                row = connection.execute(
                    "SELECT * FROM profiles WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
                if row is None:
                    raise RuntimeError("updated profile could not be loaded")
                saved = _decode_profile(row)
                connection.commit()
            except Exception:
                connection.rollback()
                raise

            self._publish_profile_mutation(saved, ())
            return saved

    def _link_github_account_sync(
        self,
        guild_id: int,
        user_id: int,
        github_user: GitHubUser,
        updated_at: datetime,
        verified: bool,
    ) -> Profile:
        with self._coord.write_lock, self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing = connection.execute(
                    "SELECT * FROM profiles WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                ).fetchone()
                if (
                    not verified
                    and existing is not None
                    and bool(existing["github_verified"])
                ):
                    raise GitHubAccountAlreadyVerified(str(user_id))
                profile = Profile(
                    guild_id=guild_id,
                    user_id=user_id,
                    github_user_id=github_user.user_id,
                    github_username=github_user.login,
                    automatic_pings=(
                        bool(existing["automatic_pings"])
                        if existing is not None
                        else True
                    ),
                    updated_at=updated_at,
                    notify_pr_reviews=(
                        bool(existing["notify_pr_reviews"])
                        if existing is not None
                        else True
                    ),
                    notify_pr_review_comments=(
                        bool(existing["notify_pr_review_comments"])
                        if existing is not None
                        else True
                    ),
                    notify_author_pushes=(
                        bool(existing["notify_author_pushes"])
                        if existing is not None
                        else True
                    ),
                    github_verified=verified,
                )
                saved, reclaimed = self._upsert_profile_in_txn(connection, profile)
                connection.commit()
            except Exception:
                connection.rollback()
                raise

            self._publish_profile_mutation(saved, reclaimed)
            return saved

    def _get_profile_sync(self, guild_id: int, user_id: int) -> Profile | None:
        with self._db.connection() as connection:
            row = connection.execute(
                "SELECT * FROM profiles WHERE guild_id = ? AND user_id = ?",
                (guild_id, user_id),
            ).fetchone()
            return _decode_profile(row) if row is not None else None

    def _list_profiles_sync(self, guild_id: int) -> tuple[Profile, ...]:
        with self._db.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM profiles WHERE guild_id = ? ORDER BY user_id",
                (guild_id,),
            ).fetchall()
            return tuple(_decode_profile(row) for row in rows)

    def _search_profiles_by_github_username_sync(
        self,
        guild_id: int,
        normalized_query: str,
        limit: int,
    ) -> tuple[Profile, ...]:
        profiles = self._list_profiles_sync(guild_id)
        ranked: list[tuple[tuple[int, float, int, str], int, Profile]] = []
        for profile in profiles:
            if not profile.github_username:
                continue
            rank = _rank_github_username_match(normalized_query, profile.github_username)
            if rank is not None:
                ranked.append((rank, profile.user_id, profile))
        ranked.sort(key=lambda item: (item[0], item[1]))
        return tuple(profile for _, _, profile in ranked[:limit])

    def _find_profile_by_github_user_sync(
        self,
        guild_id: int,
        github_user_id: int | None,
        github_login: str | None,
    ) -> Profile | None:
        with self._db.connection() as connection:
            if github_user_id is not None:
                row = connection.execute(
                    "SELECT * FROM profiles WHERE guild_id = ? AND github_user_id = ?",
                    (guild_id, github_user_id),
                ).fetchone()
                if row is not None:
                    return _decode_profile(row)
            if github_login:
                rows = connection.execute(
                    """
                    SELECT * FROM profiles
                    WHERE guild_id = ? AND github_user_id IS NULL
                        AND github_username = ? COLLATE NOCASE
                    ORDER BY user_id
                    """,
                    (guild_id, github_login.strip()),
                ).fetchall()
                if len(rows) == 1:
                    return _decode_profile(rows[0])
            return None

    def _delete_profile_sync(self, guild_id: int, user_id: int) -> bool:
        with self._coord.write_lock, self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                cursor = connection.execute(
                    "DELETE FROM profiles WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                )
                connection.execute(
                    "DELETE FROM github_org_invite_requests WHERE guild_id = ? AND user_id = ?",
                    (guild_id, user_id),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            self._publish_mutation(
                lambda: self._profiles_cache.pop((guild_id, user_id), None),
                lambda _raw_teams, raw_profs: raw_profs.pop((guild_id, user_id), None),
            )
            return cursor.rowcount > 0

    def _candidate_history_sync(
        self,
        ticket_id: int,
        user_ids: tuple[int, ...],
    ) -> tuple[CandidateHistory, ...]:
        with self._db.connection() as connection:
            connection.execute("BEGIN")
            connection.execute(
                """
                CREATE TEMP TABLE candidate_history_input (
                    user_id INTEGER PRIMARY KEY,
                    ordinal INTEGER NOT NULL
                )
                """
            )
            connection.executemany(
                "INSERT INTO candidate_history_input (user_id, ordinal) VALUES (?, ?)",
                ((user_id, index) for index, user_id in enumerate(user_ids)),
            )
            rows = connection.execute(
                """
                WITH target_ticket AS (
                    SELECT guild_id FROM tickets WHERE ticket_id = ?
                ),
                active_assignments AS (
                    SELECT reviewer.user_id AS user_id, COUNT(*) AS active_assignment_count
                    FROM tickets AS ticket
                    JOIN ticket_reviewers AS reviewer USING (ticket_id)
                    JOIN target_ticket ON target_ticket.guild_id = ticket.guild_id
                    JOIN candidate_history_input AS candidate
                        ON candidate.user_id = reviewer.user_id
                    WHERE ticket.state = 'claimed'
                    GROUP BY reviewer.user_id
                ),
                recent_pings AS (
                    SELECT ping.target_user_id AS user_id, MAX(ping.sent_at) AS last_ping_at
                    FROM ticket_pings AS ping
                    JOIN tickets AS ticket ON ticket.ticket_id = ping.ticket_id
                    JOIN target_ticket ON target_ticket.guild_id = ticket.guild_id
                    JOIN candidate_history_input AS candidate
                        ON candidate.user_id = ping.target_user_id
                    GROUP BY ping.target_user_id
                ),
                ticket_pinged AS (
                    SELECT DISTINCT target_user_id AS user_id
                    FROM ticket_pings
                    WHERE ticket_id = ?
                ),
                exclusions AS (
                    SELECT user_id,
                        MAX(CASE WHEN reason = 'declined' THEN 1 ELSE 0 END) AS declined,
                        MAX(CASE WHEN reason = 'unassigned' THEN 1 ELSE 0 END) AS unassigned,
                        MAX(CASE WHEN reason = 'timed_out' THEN 1 ELSE 0 END) AS timed_out
                    FROM ticket_exclusions
                    WHERE ticket_id = ?
                    GROUP BY user_id
                )
                SELECT candidate.user_id,
                    COALESCE(active_assignments.active_assignment_count, 0)
                        AS active_assignment_count,
                    recent_pings.last_ping_at,
                    CASE WHEN ticket_pinged.user_id IS NOT NULL THEN 1 ELSE 0 END
                        AS was_pinged,
                    COALESCE(exclusions.declined, 0) AS declined,
                    COALESCE(exclusions.unassigned, 0) AS unassigned,
                    COALESCE(exclusions.timed_out, 0) AS timed_out
                FROM candidate_history_input AS candidate
                LEFT JOIN active_assignments
                    ON active_assignments.user_id = candidate.user_id
                LEFT JOIN recent_pings
                    ON recent_pings.user_id = candidate.user_id
                LEFT JOIN ticket_pinged
                    ON ticket_pinged.user_id = candidate.user_id
                LEFT JOIN exclusions
                    ON exclusions.user_id = candidate.user_id
                ORDER BY candidate.ordinal
                """,
                (ticket_id, ticket_id, ticket_id),
            ).fetchall()
            connection.rollback()
        return tuple(
            CandidateHistory(
                user_id=int(row["user_id"]),
                active_assignment_count=int(row["active_assignment_count"]),
                last_ping_at=_deserialize_optional_datetime(row["last_ping_at"]),
                was_pinged=bool(row["was_pinged"]),
                declined=bool(row["declined"]),
                unassigned=bool(row["unassigned"]),
                timed_out=bool(row["timed_out"]),
            )
            for row in rows
        )

    def _create_ticket_sync(self, new_ticket: NewTicket) -> Ticket:
        title = new_ticket.pr_title.strip()
        url = new_ticket.pr_url.strip()
        if not title or not url:
            raise ValueError("ticket title and URL cannot be empty")
        team_ids = tuple(dict.fromkeys(new_ticket.team_ids))
        pending_sync_json = (
            json.dumps(
                {
                    "add_label": bool(new_ticket.queue_add_label),
                    "request_teams": list(new_ticket.teams_to_request),
                },
                separators=(",", ":"),
                sort_keys=True,
            )
            if new_ticket.queue_add_label or new_ticket.teams_to_request
            else None
        )
        with self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                timestamp = _serialize_datetime(new_ticket.created_at)
                try:
                    cursor = connection.execute(
                        """
                        INSERT INTO tickets (
                            public_token, guild_id, channel_id, author_id, pr_title, pr_url,
                            team_display, repository_id, pr_number, repository_full_name,
                            github_pr_id, github_author_id, github_author_login,
                            pending_github_sync,
                            routing_mode, state, direct_target_id, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'creating', ?, ?, ?)
                        """,
                        (
                            secrets.token_urlsafe(16),
                            new_ticket.guild_id,
                            new_ticket.channel_id,
                            new_ticket.author_id,
                            title,
                            url,
                            new_ticket.team_display,
                            new_ticket.repository_id,
                            new_ticket.pr_number,
                            new_ticket.repository_full_name,
                            new_ticket.github_pr_id,
                            new_ticket.github_author_id,
                            new_ticket.github_author_login,
                            pending_sync_json,
                            new_ticket.routing_mode.value,
                            new_ticket.direct_target_id,
                            timestamp,
                            timestamp,
                        ),
                    )
                except sqlite3.IntegrityError as error:
                    raise DuplicateTicketError(url) from error
                if cursor.lastrowid is None:
                    raise RuntimeError("ticket insert did not return an ID")
                ticket_id = int(cursor.lastrowid)
                connection.executemany(
                    """
                    INSERT INTO ticket_teams (ticket_id, guild_id, team_id)
                    VALUES (?, ?, ?)
                    """,
                    ((ticket_id, new_ticket.guild_id, team_id) for team_id in team_ids),
                )
                row = connection.execute(
                    "SELECT * FROM tickets WHERE ticket_id = ?",
                    (ticket_id,),
                ).fetchone()
                if row is None:
                    raise RuntimeError("created ticket could not be loaded")
                ticket = _decode_ticket(connection, row)
                connection.commit()
                return ticket
            except Exception:
                connection.rollback()
                raise

    def _activate_ticket_sync(
        self,
        ticket_id: int,
        projection_ids: tuple[int, int],
        schedule: tuple[datetime | None, NextAction | None, datetime | None],
        updated_at: datetime,
    ) -> bool:
        message_id, thread_id = projection_ids
        protection_until, next_action, next_action_at = schedule
        with self._db.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT guild_id, repository_id, pr_number, repository_full_name,
                       pending_github_sync
                FROM tickets
                WHERE ticket_id = ? AND state = 'creating'
                """,
                (ticket_id,),
            ).fetchone()
            if row is None:
                return False
            cursor = connection.execute(
                """
                UPDATE tickets
                SET message_id = ?, thread_id = ?, state = 'open',
                    protection_until = ?, next_action = ?, next_action_at = ?,
                    projection_sync_at = NULL, pending_github_sync = NULL,
                    updated_at = ?, transition_version = transition_version + 1
                WHERE ticket_id = ? AND state = 'creating'
                """,
                (
                    message_id,
                    thread_id,
                    _serialize_optional_datetime(protection_until),
                    next_action.value if next_action is not None else None,
                    _serialize_optional_datetime(next_action_at),
                    _serialize_datetime(updated_at),
                    ticket_id,
                ),
            )
            if cursor.rowcount == 0:
                return False
            self._enqueue_activation_outbox_with_conn(connection, row, updated_at)
            return True

    @classmethod
    def _enqueue_activation_outbox_with_conn(
        cls,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        now: datetime,
    ) -> None:
        raw_pending = row["pending_github_sync"]
        repository_id = int(row["repository_id"])
        pr_number = int(row["pr_number"])
        repo_full_name = str(row["repository_full_name"])
        if not raw_pending or repository_id <= 0 or pr_number <= 0 or not repo_full_name:
            return
        try:
            spec = json.loads(str(raw_pending))
        except ValueError:
            return
        if not isinstance(spec, dict):
            return
        target = (int(row["guild_id"]), repository_id, pr_number, repo_full_name)
        if spec.get("add_label"):
            cls._enqueue_outbox_with_conn(
                connection,
                target,
                (
                    GitHubOutboxOperation.ADD_LABEL,
                    json.dumps(TICKET_LABEL, separators=(",", ":"), sort_keys=True),
                    now,
                ),
            )
        raw_teams = spec.get("request_teams")
        if isinstance(raw_teams, list) and raw_teams:
            slugs = [str(slug) for slug in raw_teams if str(slug).strip()]
            if slugs:
                cls._enqueue_outbox_with_conn(
                    connection,
                    target,
                    (
                        GitHubOutboxOperation.REQUEST_TEAMS,
                        json.dumps(slugs, separators=(",", ":"), sort_keys=True),
                        now,
                    ),
                )

    def _replace_projection_sync(
        self,
        ticket: Ticket,
        token: str,
        message_id: int,
        thread_id: int,
        now: datetime,
    ) -> int:
        timestamp = _serialize_datetime(now)
        with self._db.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            changed = connection.execute(
                """UPDATE tickets SET message_id = ?, thread_id = ?, public_token = ?,
                       projection_sync_at = NULL,
                       updated_at = CASE WHEN state = 'claimed' THEN updated_at ELSE ? END,
                       transition_version = transition_version + 1
                   WHERE ticket_id = ? AND transition_version = ?
                       AND state IN ('open', 'claimed')
                       AND message_id = ? AND thread_id = ?
                       AND pending_target_id IS NULL""",
                (
                    message_id,
                    thread_id,
                    token,
                    timestamp,
                    ticket.ticket_id,
                    ticket.transition_version,
                    ticket.message_id,
                    ticket.thread_id,
                ),
            )
            if changed.rowcount != 1:
                raise RuntimeError("Ticket changed during rebuild")
            cleanup = connection.execute(
                """INSERT INTO tickets (
                       public_token, guild_id, channel_id, message_id, thread_id, author_id,
                       pr_title, pr_url, team_display, routing_mode, state,
                       created_at, updated_at, projection_sync_at
                   ) VALUES (?, ?, ?, ?, ?, NULL, '', '', '', 'none', 'finishing', ?, ?, ?)""",
                (
                    ticket.public_token,
                    ticket.guild_id,
                    ticket.channel_id,
                    ticket.message_id,
                    ticket.thread_id,
                    timestamp,
                    timestamp,
                    timestamp,
                ),
            )
            assert cleanup.lastrowid is not None
            return cleanup.lastrowid

    def _record_ticket_message_sync(
        self,
        ticket_id: int,
        message_id: int,
        updated_at: datetime,
    ) -> bool:
        changed = self._update_ticket_state(
            """
            UPDATE tickets
            SET message_id = ?, updated_at = ?,
                transition_version = transition_version + 1
            WHERE ticket_id = ? AND state = 'creating'
            """,
            (message_id, _serialize_datetime(updated_at), ticket_id),
        )
        return changed > 0

    def _record_ticket_thread_sync(
        self,
        ticket_id: int,
        thread_id: int,
        updated_at: datetime,
    ) -> bool:
        changed = self._update_ticket_state(
            """
            UPDATE tickets
            SET thread_id = ?, updated_at = ?,
                transition_version = transition_version + 1
            WHERE ticket_id = ? AND state = 'creating'
            """,
            (thread_id, _serialize_datetime(updated_at), ticket_id),
        )
        return changed > 0

    def _get_ticket_sync(self, ticket_id: int) -> Ticket | None:
        with self._db.connection() as connection:
            row = connection.execute(
                "SELECT * FROM tickets WHERE ticket_id = ?",
                (ticket_id,),
            ).fetchone()
            return _decode_ticket(connection, row) if row is not None else None

    def _get_ticket_by_public_token_sync(self, public_token: str) -> Ticket | None:
        with self._db.connection() as connection:
            row = connection.execute(
                "SELECT * FROM tickets WHERE public_token = ? AND guild_id = ?",
                (public_token, self.runtime_guild_id),
            ).fetchone()
            return _decode_ticket(connection, row) if row is not None else None

    def _get_active_ticket_by_pr_sync(
        self,
        guild_id: int,
        repository_id: int,
        pr_number: int,
    ) -> Ticket | None:
        with self._db.connection() as connection:
            row = connection.execute(
                """
                SELECT * FROM tickets
                WHERE guild_id = ? AND repository_id = ? AND pr_number = ?
                    AND state IN ('creating', 'open', 'claimed')
                LIMIT 1
                """,
                (guild_id, repository_id, pr_number),
            ).fetchone()
            return _decode_ticket(connection, row) if row is not None else None

    def _schedule_github_direct_ping_sync(
        self,
        ticket_id: int,
        *,
        target_user_id: int,
        next_action_at: datetime,
        updated_at: datetime,
        replace_existing_github_target: bool = False,
    ) -> Ticket | None:
        timestamp = _serialize_datetime(updated_at)
        action_timestamp = _serialize_datetime(next_action_at)
        with self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT * FROM tickets WHERE ticket_id = ? AND state = 'open'",
                    (ticket_id,),
                ).fetchone()
                if (
                    row is None
                    or row["routing_mode"]
                    not in (RoutingMode.AUTOMATIC.value, RoutingMode.DIRECT_AUTOMATIC.value)
                    or row["current_target_id"] is not None
                    or row["pending_target_id"] is not None
                    or self._target_was_used(connection, ticket_id, target_user_id)
                ):
                    connection.rollback()
                    return None
                if row["next_action"] == NextAction.DIRECT_PING.value:
                    existing_github_target = row["github_direct_target_id"]
                    if existing_github_target is None:
                        connection.rollback()
                        return None
                    if int(existing_github_target) == target_user_id:
                        connection.rollback()
                        return _decode_ticket(connection, row)
                    if not replace_existing_github_target:
                        connection.rollback()
                        return None
                connection.execute(
                    """
                    UPDATE tickets
                    SET github_direct_target_id = ?,
                        next_action = ?, next_action_at = ?,
                        updated_at = ?, transition_version = transition_version + 1
                    WHERE ticket_id = ? AND state = 'open'
                    """,
                    (
                        target_user_id,
                        NextAction.DIRECT_PING.value,
                        action_timestamp,
                        timestamp,
                        ticket_id,
                    ),
                )
                refreshed = connection.execute(
                    "SELECT * FROM tickets WHERE ticket_id = ?",
                    (ticket_id,),
                ).fetchone()
                decoded = _decode_ticket(connection, refreshed) if refreshed is not None else None
                connection.commit()
                return decoded
            except Exception:
                connection.rollback()
                raise

    def _cancel_github_direct_ping_sync(
        self,
        ticket_id: int,
        *,
        fallback_action: NextAction | None,
        fallback_at: datetime | None,
        updated_at: datetime,
    ) -> Ticket | None:
        timestamp = _serialize_datetime(updated_at)
        with self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    """
                    SELECT * FROM tickets
                    WHERE ticket_id = ? AND state = 'open'
                        AND next_action = 'direct_ping'
                        AND github_direct_target_id IS NOT NULL
                        AND current_target_id IS NULL
                        AND pending_target_id IS NULL
                    """,
                    (ticket_id,),
                ).fetchone()
                if row is None:
                    connection.rollback()
                    return None
                connection.execute(
                    """
                    UPDATE tickets
                    SET github_direct_target_id = NULL,
                        next_action = ?, next_action_at = ?,
                        updated_at = ?, transition_version = transition_version + 1
                    WHERE ticket_id = ? AND state = 'open'
                    """,
                    (
                        fallback_action.value if fallback_action is not None else None,
                        _serialize_optional_datetime(fallback_at),
                        timestamp,
                        ticket_id,
                    ),
                )
                refreshed = connection.execute(
                    "SELECT * FROM tickets WHERE ticket_id = ?",
                    (ticket_id,),
                ).fetchone()
                decoded = _decode_ticket(connection, refreshed) if refreshed is not None else None
                connection.commit()
                return decoded
            except Exception:
                connection.rollback()
                raise

    def _arm_initial_automatic_schedule_sync(
        self,
        ticket_id: int,
        *,
        next_action_at: datetime,
        updated_at: datetime,
    ) -> Ticket | None:
        timestamp = _serialize_datetime(updated_at)
        action_timestamp = _serialize_datetime(next_action_at)
        with self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    """
                    SELECT * FROM tickets
                    WHERE ticket_id = ? AND state = 'open'
                        AND next_action IS NULL
                        AND current_target_id IS NULL
                        AND pending_target_id IS NULL
                        AND routing_mode IN ('automatic', 'direct_automatic')
                    """,
                    (ticket_id,),
                ).fetchone()
                if row is None:
                    connection.rollback()
                    return None
                connection.execute(
                    """
                    UPDATE tickets
                    SET next_action = 'automatic_ping', next_action_at = ?,
                        updated_at = ?, transition_version = transition_version + 1
                    WHERE ticket_id = ? AND state = 'open'
                    """,
                    (action_timestamp, timestamp, ticket_id),
                )
                refreshed = connection.execute(
                    "SELECT * FROM tickets WHERE ticket_id = ?",
                    (ticket_id,),
                ).fetchone()
                decoded = _decode_ticket(connection, refreshed) if refreshed is not None else None
                connection.commit()
                return decoded
            except Exception:
                connection.rollback()
                raise

    def _release_failed_direct_ping_sync(
        self,
        ticket_id: int,
        *,
        next_action: NextAction | None,
        next_action_at: datetime | None,
        updated_at: datetime,
    ) -> bool:
        changed = self._update_ticket_state(
            """
            UPDATE tickets
            SET github_direct_target_id = NULL,
                next_action = ?, next_action_at = ?,
                pending_target_id = NULL, pending_presence_tier = NULL,
                pending_ping_automatic = NULL,
                pending_ping_reserved_at = NULL,
                pending_response_deadline = NULL,
                updated_at = ?, transition_version = transition_version + 1
            WHERE ticket_id = ? AND state = 'open' AND next_action = 'direct_ping'
            """,
            (
                next_action.value if next_action is not None else None,
                _serialize_optional_datetime(next_action_at),
                _serialize_datetime(updated_at),
                ticket_id,
            ),
        )
        return changed > 0

    def _update_ticket_from_github_sync(
        self,
        ticket_id: int,
        *,
        pr_title: str,
        team_ids: tuple[int, ...],
        team_display: str,
        updated_at: datetime,
        schedule_automatic_at: datetime | None,
    ) -> Ticket | None:
        timestamp = _serialize_datetime(updated_at)
        with self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT * FROM tickets WHERE ticket_id = ? AND state IN ('open', 'claimed')",
                    (ticket_id,),
                ).fetchone()
                if row is None:
                    connection.rollback()
                    return None
                guild_id = int(row["guild_id"])
                schedule_now = (
                    schedule_automatic_at is not None
                    and row["state"] == TicketState.OPEN.value
                    and row["routing_mode"]
                    in (RoutingMode.AUTOMATIC.value, RoutingMode.DIRECT_AUTOMATIC.value)
                    and row["next_action"] is None
                    and bool(team_ids)
                )
                if schedule_now:
                    assert schedule_automatic_at is not None
                    connection.execute(
                        """
                        UPDATE tickets
                        SET pr_title = ?, team_display = ?,
                            next_action = 'automatic_ping', next_action_at = ?,
                            projection_sync_at = ?, updated_at = ?,
                            transition_version = transition_version + 1
                        WHERE ticket_id = ?
                        """,
                        (
                            pr_title,
                            team_display,
                            _serialize_datetime(schedule_automatic_at),
                            timestamp,
                            timestamp,
                            ticket_id,
                        ),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE tickets
                        SET pr_title = ?, team_display = ?,
                            projection_sync_at = ?,
                            updated_at = CASE WHEN state = 'claimed' THEN updated_at ELSE ? END,
                            transition_version = transition_version + 1
                        WHERE ticket_id = ?
                        """,
                        (pr_title, team_display, timestamp, timestamp, ticket_id),
                    )
                connection.execute(
                    "DELETE FROM ticket_teams WHERE ticket_id = ?",
                    (ticket_id,),
                )
                connection.executemany(
                    "INSERT INTO ticket_teams (ticket_id, guild_id, team_id) VALUES (?, ?, ?)",
                    ((ticket_id, guild_id, team_id) for team_id in team_ids),
                )
                updated_row = connection.execute(
                    "SELECT * FROM tickets WHERE ticket_id = ?",
                    (ticket_id,),
                ).fetchone()
                assert updated_row is not None
                updated = _decode_ticket(connection, updated_row)
                connection.commit()
                return updated
            except Exception:
                connection.rollback()
                raise

    @staticmethod
    def _refresh_reviewers(
        connection: sqlite3.Connection, ticket_id: int, now: datetime
    ) -> None:
        connection.execute(
            """
            UPDATE tickets SET projection_sync_at = ?, transition_version = transition_version + 1
            WHERE ticket_id = ?
            """,
            (_serialize_datetime(now), ticket_id),
        )

    async def set_conflict_merge(self, ticket_id: int, merged_at: datetime | None) -> None:
        def save() -> None:
            with self._db.connection() as connection, connection:
                connection.execute(
                    "UPDATE tickets SET conflict_merge_at = ? WHERE ticket_id = ? AND state = 'claimed'",
                    (_serialize_optional_datetime(merged_at), ticket_id),
                )

        async with self._lock:
            await finish_thread(save)

    @staticmethod
    def _reviewer_profile(
        connection: sqlite3.Connection, guild_id: int, user_id: int, expected: GitHubUser | None
    ) -> sqlite3.Row | None:
        row = connection.execute(
            "SELECT github_user_id, github_username FROM profiles WHERE guild_id = ? AND user_id = ?",
            (guild_id, user_id),
        ).fetchone()
        if row is None or expected is None:
            return row
        if row["github_user_id"] is not None:
            return row if row["github_user_id"] == expected.user_id else None
        return row if (row["github_username"] or "").casefold() == expected.login.casefold() else None

    async def sync_review_requests(
        self, ticket_id: int, requests: Sequence[RequestedReviewer], now: datetime
    ) -> Ticket | None:
        async with self._lock:
            return await finish_thread(self._sync_review_requests_sync, ticket_id, requests, now)

    def _sync_review_requests_sync(
        self, ticket_id: int, requests: Sequence[RequestedReviewer], now: datetime
    ) -> Ticket | None:
        with self._db.connection() as connection, connection:
            # Compare persisted rows, including requests hidden by a cleared
            # profile. Steady-state polls need no write transaction.
            existing = {
                row["user_id"]: RequestedReviewer(
                    row["user_id"], _deserialize_datetime(row["requested_at"]),
                    row["github_login"], row["github_id"],
                )
                for row in connection.execute(
                    """
                    SELECT user_id, requested_at, github_id, github_login
                    FROM ticket_review_requests WHERE ticket_id = ?
                    """,
                    (ticket_id,),
                )
            }
            incoming = {r.user_id: r for r in requests}
            if existing == incoming:
                return None
            connection.execute("BEGIN IMMEDIATE")
            ticket = connection.execute(
                "SELECT * FROM tickets WHERE ticket_id = ? AND state IN ('open', 'claimed')",
                (ticket_id,),
            ).fetchone()
            if ticket is None:
                return None
            # A Discord action may have completed while GitHub was responding
            blocked = {
                row[0] for row in connection.execute(
                    """
                    SELECT user_id FROM ticket_reviewers WHERE ticket_id = ?
                    UNION SELECT user_id FROM ticket_exclusions
                    WHERE ticket_id = ? AND reason IN ('declined', 'unassigned')
                    """,
                    (ticket_id, ticket_id),
                )
            }
            desired = {
                uid: r for uid, r in incoming.items()
                if uid not in blocked and self._reviewer_profile(
                    connection, ticket["guild_id"], uid, GitHubUser(r.github_user_id, r.github_username)
                ) is not None
            }
            if desired == existing:
                return None
            connection.execute("DELETE FROM ticket_review_requests WHERE ticket_id = ?", (ticket_id,))
            connection.executemany(
                """
                INSERT INTO ticket_review_requests (ticket_id, user_id, requested_at, github_id, github_login)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    (ticket_id, uid, _serialize_datetime(r.requested_at), r.github_user_id, r.github_username)
                    for uid, r in desired.items()
                ),
            )
            self._refresh_reviewers(connection, ticket_id, now)
            row = connection.execute(
                "SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)
            ).fetchone()
            return _decode_ticket(connection, row)

    def _update_review_progress_sync(
        self,
        ticket_id: int,
        assignee_id: int,
        progress: ReviewProgress,
        updated_at: datetime,
        refresh_message: bool,
    ) -> Ticket | None:
        with self._db.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE ticket_reviewers
                SET review_status = ?, review_status_at = ?, review_event_id = ?,
                    commits_pushed_at = ?, review_history_read = ?, rereview_ping_pending = ?,
                    silent_head_sha = ?
                WHERE ticket_id = ? AND user_id = ?
                """,
                (
                    progress.status.value,
                    _serialize_optional_datetime(progress.since),
                    progress.event_id,
                    _serialize_optional_datetime(progress.commits_pushed_at),
                    int(progress.history_read),
                    int(progress.rereview_ping_pending),
                    progress.silent_head_sha,
                    ticket_id,
                    assignee_id,
                ),
            )
            if cursor.rowcount == 0:
                return None
            if refresh_message:
                self._refresh_reviewers(connection, ticket_id, updated_at)
            row = connection.execute(
                "SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)
            ).fetchone()
            return _decode_ticket(connection, row)

    def _update_conflicts_sync(
        self, ticket_id: int, has_conflicts: bool, updated_at: datetime
    ) -> Ticket | None:
        with self._db.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            # updated_at stays put because assignment sync compares it with GitHub events
            cursor = connection.execute(
                """
                UPDATE tickets
                SET has_conflicts = ?, projection_sync_at = ?,
                    transition_version = transition_version + 1
                WHERE ticket_id = ? AND state IN ('open', 'claimed')
                """,
                (int(has_conflicts), _serialize_datetime(updated_at), ticket_id),
            )
            if cursor.rowcount == 0:
                return None
            row = connection.execute(
                "SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)
            ).fetchone()
            return _decode_ticket(connection, row)

    def _excluded_ticket_ids_sync(self, guild_id: int, user_id: int) -> frozenset[int]:
        with self._db.connection() as connection:
            rows = connection.execute(
                """
                SELECT exclusion.ticket_id
                FROM ticket_exclusions AS exclusion
                JOIN tickets AS ticket ON ticket.ticket_id = exclusion.ticket_id
                WHERE ticket.guild_id = ? AND exclusion.user_id = ?
                    AND exclusion.reason IN ('declined', 'unassigned')
                """,
                (guild_id, user_id),
            ).fetchall()
        return frozenset(int(row["ticket_id"]) for row in rows)

    def _get_ticket_for_deadline_sync(
        self, ticket_id: int
    ) -> tuple[Ticket, datetime | None] | None:
        with self._db.connection() as connection:
            row = connection.execute(
                "SELECT * FROM tickets WHERE ticket_id = ?",
                (ticket_id,),
            ).fetchone()
            if row is None:
                return None
            return _decode_ticket(connection, row), _deserialize_optional_datetime(
                row["projection_sync_at"]
            )

    def _acknowledge_projection_sync_sync(
        self,
        ticket_id: int,
        transition_version: int,
    ) -> bool:
        changed = self._update_ticket_state(
            """
            UPDATE tickets
            SET projection_sync_at = NULL
            WHERE ticket_id = ? AND transition_version = ?
            """,
            (ticket_id, transition_version),
        )
        return changed > 0

    def _defer_projection_sync_sync(
        self,
        ticket_id: int,
        transition_version: int,
        retry_at: datetime,
    ) -> bool:
        changed = self._update_ticket_state(
            """
            UPDATE tickets
            SET projection_sync_at = ?
            WHERE ticket_id = ? AND transition_version = ?
            """,
            (_serialize_datetime(retry_at), ticket_id, transition_version),
        )
        return changed > 0

    def _get_ticket_by_projection_id_sync(
        self,
        column: str,
        projection_id: int,
    ) -> Ticket | None:
        if column not in {"message_id", "thread_id"}:
            raise ValueError("unsupported ticket projection column")
        with self._db.connection() as connection:
            row = connection.execute(
                f"SELECT * FROM tickets WHERE {column} = ?",  # noqa: S608
                (projection_id,),
            ).fetchone()
            return _decode_ticket(connection, row) if row is not None else None

    def _list_active_tickets_sync(self) -> tuple[Ticket, ...]:
        with self._db.connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM tickets
                WHERE state IN ('open', 'claimed')
                  AND guild_id = :guild
                ORDER BY ticket_id
                """,
                {"guild": self.runtime_guild_id},
            ).fetchall()
            return tuple(_decode_ticket(connection, row) for row in rows)

    def _list_projection_cleanup_tickets_sync(self) -> tuple[Ticket, ...]:
        with self._db.connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM tickets
                WHERE state IN ('creating', 'finishing')
                  AND guild_id = :guild
                ORDER BY ticket_id
                """,
                {"guild": self.runtime_guild_id},
            ).fetchall()
            return tuple(_decode_ticket(connection, row) for row in rows)

    @staticmethod
    def _take_request(
        connection: sqlite3.Connection, ticket: sqlite3.Row, user_id: int
    ) -> bool:
        """Consume the row, counting only a request for the current link."""
        key = (ticket["ticket_id"], user_id)
        linked = connection.execute(
            f"""
            SELECT 1 FROM ticket_review_requests r JOIN {_REVIEWER_PROFILE}
            WHERE r.ticket_id = ? AND r.user_id = ?
            """,
            (ticket["guild_id"], *key),
        ).fetchone()
        connection.execute("DELETE FROM ticket_review_requests WHERE ticket_id = ? AND user_id = ?", key)
        return linked is not None

    def _claim_sync(
        self,
        ticket_id: int,
        assignee_id: int,
        protection_until: datetime,
        updated_at: datetime,
        *,
        queue_github_assign: bool = False,
        request_review: bool = False,
        respect_exclusions: bool = False,
        github_user: GitHubUser | None = None,
        ping: bool = False,
    ) -> bool:
        with self._db.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT * FROM tickets
                WHERE ticket_id = ? AND state IN ('open', 'claimed')
                """,
                (ticket_id,),
            ).fetchone()
            if row is None:
                return False
            profile = self._reviewer_profile(connection, row["guild_id"], assignee_id, github_user)
            if github_user is not None and profile is None:
                return False
            if respect_exclusions:
                excluded = connection.execute(
                    """
                    SELECT 1 FROM ticket_exclusions
                    WHERE ticket_id = ? AND user_id = ?
                    """,
                    (ticket_id, assignee_id),
                ).fetchone()
                if excluded is not None:
                    return False
            now = _serialize_datetime(updated_at)
            added = connection.execute(
                """
                INSERT INTO ticket_reviewers (
                    ticket_id, user_id, assigned_at, review_status_at, rereview_ping_pending,
                    github_id, github_login
                ) VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (ticket_id, user_id) DO NOTHING
                """,
                (ticket_id, assignee_id, now, now, int(ping),
                 github_user.user_id if github_user else profile["github_user_id"] if profile else None,
                 profile["github_username"] if profile else None),
            )
            if not added.rowcount:
                return True
            requested = self._take_request(connection, row, assignee_id)
            if row["state"] == "open":
                connection.execute(
                    """
                    UPDATE tickets
                    SET state = 'claimed', current_target_id = NULL, github_direct_target_id = NULL,
                        protection_until = ?, next_action = NULL, next_action_at = NULL,
                        pending_target_id = NULL, pending_presence_tier = NULL,
                        pending_ping_automatic = NULL, pending_ping_reserved_at = NULL,
                        pending_response_deadline = NULL, updated_at = ?
                    WHERE ticket_id = ?
                    """,
                    (_serialize_datetime(protection_until), now, ticket_id),
                )
            self._refresh_reviewers(connection, ticket_id, updated_at)
            if queue_github_assign:
                self._enqueue_assignee_outbox_with_conn(
                    connection,
                    row,
                    assignee_id,
                    GitHubOutboxOperation.ADD_ASSIGNEE,
                    updated_at,
                )
            if request_review and not requested:
                self._enqueue_assignee_outbox_with_conn(
                    connection, row, assignee_id, GitHubOutboxOperation.REQUEST_REVIEWER, updated_at
                )
            return True

    def _decline_sync(
        self,
        ticket_id: int,
        user_id: int,
        updated_at: datetime,
        schedule: tuple[datetime | None, NextAction | None, datetime | None],
    ) -> bool:
        protection_until, next_action, next_action_at = schedule
        with self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    """
                    SELECT *
                    FROM tickets WHERE ticket_id = ?
                    """,
                    (ticket_id,),
                ).fetchone()
                if row is None or row["state"] != TicketState.OPEN.value:
                    connection.rollback()
                    return False
                inserted = connection.execute(
                    """
                    INSERT INTO ticket_exclusions (
                        ticket_id, user_id, reason, created_at
                    ) VALUES (?, ?, 'declined', ?)
                    ON CONFLICT (ticket_id, user_id) DO UPDATE
                    SET reason = excluded.reason, created_at = excluded.created_at
                    WHERE ticket_exclusions.reason = 'timed_out'
                    """,
                    (ticket_id, user_id, _serialize_datetime(updated_at)),
                ).rowcount
                if inserted == 0:
                    connection.rollback()
                    return False
                removed = self._take_request(connection, row, user_id)
                if removed:
                    self._enqueue_assignee_outbox_with_conn(
                        connection, row, user_id, GitHubOutboxOperation.REMOVE_REVIEW_REQUEST, updated_at
                    )
                    connection.execute(
                        "UPDATE tickets SET projection_sync_at = ? WHERE ticket_id = ?",
                        (_serialize_datetime(updated_at), ticket_id),
                    )
                is_scheduled_direct = (
                    row["next_action"] == NextAction.DIRECT_PING.value
                    and user_id in (row["direct_target_id"], row["github_direct_target_id"])
                )
                if (
                    row["current_target_id"] == user_id
                    or row["pending_target_id"] == user_id
                    or is_scheduled_direct
                ):
                    connection.execute(
                        """
                        UPDATE tickets
                        SET current_target_id = NULL, github_direct_target_id = NULL,
                            protection_until = ?,
                            next_action = ?, next_action_at = ?, updated_at = ?,
                            projection_sync_at = ?,
                            pending_target_id = NULL,
                            pending_presence_tier = NULL,
                            pending_ping_automatic = NULL,
                            pending_ping_reserved_at = NULL,
                            pending_response_deadline = NULL,
                            transition_version = transition_version + 1
                        WHERE ticket_id = ?
                        """,
                        (
                            _serialize_optional_datetime(protection_until),
                            next_action.value if next_action is not None else None,
                            _serialize_optional_datetime(next_action_at),
                            _serialize_datetime(updated_at),
                            _serialize_datetime(updated_at),
                            ticket_id,
                        ),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE tickets
                        SET protection_until = COALESCE(?, protection_until),
                            updated_at = ?,
                            transition_version = transition_version + 1
                        WHERE ticket_id = ?
                        """,
                        (
                            _serialize_optional_datetime(protection_until),
                            _serialize_datetime(updated_at),
                            ticket_id,
                        ),
                    )
                connection.commit()
                return True
            except Exception:
                connection.rollback()
                raise

    def _unassign_sync(
        self,
        ticket_id: int,
        user_id: int,
        schedule: tuple[datetime, NextAction | None, datetime | None, datetime],
        queue_github_unassign: bool = False,
        excluded_at: datetime | None = None,
    ) -> int | None:
        protection_until, next_action, next_action_at, updated_at = schedule
        with self._db.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM tickets WHERE ticket_id = ? AND state IN ('open', 'claimed')",
                (ticket_id,),
            ).fetchone()
            if row is None:
                return None
            if queue_github_unassign:
                ticket = _decode_ticket(connection, row)
                member = ticket.reviewer(user_id) or ticket.request(user_id)
                if member is None:
                    return None
                queue_github_unassign = bool(member.github_username)
            assigned = connection.execute(
                "DELETE FROM ticket_reviewers WHERE ticket_id = ? AND user_id = ?",
                (ticket_id, user_id),
            ).rowcount
            if not assigned and not connection.execute(
                "DELETE FROM ticket_review_requests WHERE ticket_id = ? AND user_id = ?",
                (ticket_id, user_id),
            ).rowcount:
                return None
            now = _serialize_datetime(updated_at)
            connection.execute(
                """
                INSERT INTO ticket_exclusions (ticket_id, user_id, reason, created_at)
                VALUES (?, ?, 'unassigned', ?)
                ON CONFLICT (ticket_id, user_id) DO UPDATE
                SET reason = excluded.reason, created_at = excluded.created_at
                WHERE ticket_exclusions.reason IN ('timed_out', 'unassigned')
                """,
                (ticket_id, user_id, _serialize_datetime(excluded_at or updated_at)),
            )
            if assigned:
                # Both writes belong to this assignment, even after a profile change.
                connection.execute(
                    """
                    DELETE FROM github_outbox
                    WHERE guild_id = ? AND repository_id = ? AND pr_number = ?
                        AND actor_user_id = ? AND operation IN ('add_assignee', 'request_reviewer')
                    """,
                    (row["guild_id"], row["repository_id"], row["pr_number"], user_id),
                )
                connection.execute(
                    """
                    UPDATE tickets
                    SET state = 'open', review_status_at = ?, conflict_merge_at = NULL,
                        protection_until = ?, next_action = ?, next_action_at = ?, updated_at = ?
                    WHERE ticket_id = ? AND NOT EXISTS (
                        SELECT 1 FROM ticket_reviewers WHERE ticket_id = tickets.ticket_id
                    )
                    """,
                    (
                        now, _serialize_datetime(protection_until),
                        next_action.value if next_action is not None else None,
                        _serialize_optional_datetime(next_action_at), now, ticket_id,
                    ),
                )
            self._refresh_reviewers(connection, ticket_id, updated_at)
            if queue_github_unassign:
                for operation in (
                    GitHubOutboxOperation.REMOVE_ASSIGNEE,
                    GitHubOutboxOperation.REMOVE_REVIEW_REQUEST,
                ):
                    self._enqueue_assignee_outbox_with_conn(
                        connection, row, user_id, operation, updated_at
                    )
            return user_id

    @classmethod
    def _enqueue_assignee_outbox_with_conn(
        cls,
        connection: sqlite3.Connection,
        ticket_row: sqlite3.Row,
        user_id: int,
        operation: GitHubOutboxOperation,
        now: datetime,
    ) -> None:
        repository_id = int(ticket_row["repository_id"])
        pr_number = int(ticket_row["pr_number"])
        repo_full_name = str(ticket_row["repository_full_name"])
        if repository_id <= 0 or pr_number <= 0 or not repo_full_name:
            return
        guild_id = int(ticket_row["guild_id"])
        profile = connection.execute(
            """
            SELECT github_username
            FROM profiles
            WHERE guild_id = ? AND user_id = ? AND github_username IS NOT NULL
            """,
            (guild_id, user_id),
        ).fetchone()
        if profile is None or not str(profile["github_username"]).strip():
            return
        payload = json.dumps(
            str(profile["github_username"]).strip(),
            separators=(",", ":"),
            sort_keys=True,
        )
        cls._enqueue_outbox_with_conn(
            connection,
            (guild_id, repository_id, pr_number, repo_full_name),
            (operation, payload, now, user_id),
        )

    def _lift_unassignment_sync(
        self, ticket_id: int, user_id: int, requested_at: datetime
    ) -> bool:
        with self._db.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT created_at FROM ticket_exclusions
                WHERE ticket_id = ? AND user_id = ? AND reason = 'unassigned'
                """,
                (ticket_id, user_id),
            ).fetchone()
            # GitHub reports whole seconds
            if row is None or _deserialize_datetime(row[0]).replace(microsecond=0) > requested_at:
                return False
            connection.execute(
                "DELETE FROM ticket_exclusions WHERE ticket_id = ? AND user_id = ?",
                (ticket_id, user_id),
            )
            return True

    def _list_exclusions_sync(self, ticket_id: int) -> tuple[TicketExclusion, ...]:
        with self._db.connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM ticket_exclusions
                WHERE ticket_id = ? ORDER BY created_at, user_id
                """,
                (ticket_id,),
            ).fetchall()
        return tuple(
            TicketExclusion(
                ticket_id=int(row["ticket_id"]),
                user_id=int(row["user_id"]),
                reason=ExclusionReason(str(row["reason"])),
                created_at=_deserialize_datetime(str(row["created_at"])),
            )
            for row in rows
        )

    def _reserve_ping_sync(
        self,
        ticket_id: int,
        target: tuple[int, PresenceTier | None, bool, datetime, datetime],
        maximum_pings: int,
    ) -> PingReservation | None:
        target_user_id, _presence_tier, automatic, reserved_at, response_deadline = target
        with self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT * FROM tickets WHERE ticket_id = ?",
                    (ticket_id,),
                ).fetchone()
                if row is not None and row["pending_target_id"] is not None:
                    connection.rollback()
                    return PingReservation(
                        ticket_id=ticket_id,
                        target_user_id=int(row["pending_target_id"]),
                        presence_tier=None,
                        automatic=bool(row["pending_ping_automatic"]),
                        reserved_at=_deserialize_datetime(
                            str(row["pending_ping_reserved_at"])
                        ),
                        response_deadline=_deserialize_datetime(
                            str(row["pending_response_deadline"])
                        ),
                    )
                if (
                    row is None
                    or row["state"] != TicketState.OPEN.value
                    or (
                        automatic
                        and _automatic_ping_count(connection, ticket_id) >= maximum_pings
                    )
                    or self._target_was_used(connection, ticket_id, target_user_id)
                ):
                    connection.rollback()
                    return None
                connection.execute(
                    """
                    UPDATE tickets
                    SET pending_target_id = ?, pending_presence_tier = ?,
                        pending_ping_automatic = ?, pending_ping_reserved_at = ?,
                        pending_response_deadline = ?,
                        updated_at = ?, transition_version = transition_version + 1
                    WHERE ticket_id = ? AND state = 'open'
                    """,
                    (
                        target_user_id,
                        None,
                        int(automatic),
                        _serialize_datetime(reserved_at),
                        _serialize_datetime(response_deadline),
                        _serialize_datetime(reserved_at),
                        ticket_id,
                    ),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return PingReservation(
            ticket_id=ticket_id,
            target_user_id=target_user_id,
            presence_tier=None,
            automatic=automatic,
            reserved_at=reserved_at.astimezone(timezone.utc),
            response_deadline=response_deadline.astimezone(timezone.utc),
        )

    def _rebase_pending_ping_sync(
        self,
        ticket_id: int,
        expected_target_id: int,
        response_deadline: datetime,
    ) -> bool:
        changed = self._update_ticket_state(
            """
            UPDATE tickets
            SET pending_response_deadline = ?, transition_version = transition_version + 1
            WHERE ticket_id = ? AND state = 'open' AND pending_target_id = ?
                AND next_action IN ('direct_ping', 'automatic_ping')
            """,
            (_serialize_datetime(response_deadline), ticket_id, expected_target_id),
        )
        return changed > 0

    def _acknowledge_ping_sync(
        self,
        ticket_id: int,
        sent_at: datetime,
    ) -> TicketPing | None:
        with self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT * FROM tickets WHERE ticket_id = ? AND state = 'open'",
                    (ticket_id,),
                ).fetchone()
                if row is None or row["pending_target_id"] is None:
                    connection.rollback()
                    return None
                sequence_number = int(row["ping_count"]) + 1
                target_user_id = int(row["pending_target_id"])
                automatic = bool(row["pending_ping_automatic"])
                response_deadline = _deserialize_datetime(
                    str(row["pending_response_deadline"])
                )
                connection.execute(
                    """
                    INSERT INTO ticket_pings (
                        ticket_id, sequence_number, target_user_id, presence_tier,
                        automatic, sent_at, response_deadline
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ticket_id,
                        sequence_number,
                        target_user_id,
                        None,
                        int(automatic),
                        _serialize_datetime(sent_at),
                        _serialize_datetime(response_deadline),
                    ),
                )
                connection.execute(
                    """
                    UPDATE tickets
                    SET ping_count = ?, current_target_id = ?,
                        github_direct_target_id = NULL,
                        next_action = 'target_timeout', next_action_at = ?,
                        pending_target_id = NULL, pending_presence_tier = NULL,
                        pending_ping_automatic = NULL,
                        pending_ping_reserved_at = NULL,
                        pending_response_deadline = NULL,
                        updated_at = ?, projection_sync_at = ?,
                        transition_version = transition_version + 1
                    WHERE ticket_id = ? AND state = 'open'
                    """,
                    (
                        sequence_number,
                        target_user_id,
                        _serialize_datetime(response_deadline),
                        _serialize_datetime(sent_at),
                        _serialize_datetime(sent_at),
                        ticket_id,
                    ),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return TicketPing(
            ticket_id=ticket_id,
            sequence_number=sequence_number,
            target_user_id=target_user_id,
            presence_tier=None,
            automatic=automatic,
            sent_at=sent_at.astimezone(timezone.utc),
            response_deadline=response_deadline,
        )

    def _record_review_request_ping_sync(
        self, ticket_id: int, user_id: int, github_user: GitHubUser, sent_at: datetime
    ) -> None:
        timestamp = _serialize_datetime(sent_at)
        with self._db.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT guild_id FROM tickets WHERE ticket_id = ? AND state IN ('open', 'claimed')",
                (ticket_id,),
            ).fetchone()
            if row is None or self._reviewer_profile(connection, row["guild_id"], user_id, github_user) is None:
                return
            connection.execute(
                """
                UPDATE tickets SET ping_count = ping_count + 1
                WHERE ticket_id = ? AND state IN ('open', 'claimed')
                """,
                (ticket_id,),
            )
            connection.execute(
                """
                INSERT INTO ticket_pings (
                    ticket_id, sequence_number, target_user_id, presence_tier,
                    automatic, sent_at, response_deadline
                )
                SELECT ticket_id, ping_count, ?, NULL, 0, ?, ? FROM tickets
                WHERE ticket_id = ? AND state IN ('open', 'claimed')
                """,
                (user_id, timestamp, timestamp, ticket_id),
            )

    def _settle_target_timeout_sync(
        self,
        ticket_id: int,
        target_user_id: int,
        settlement: tuple[datetime, NextAction | None, datetime | None, datetime],
    ) -> bool:
        protection_until, next_action, next_action_at, updated_at = settlement
        with self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    """
                    SELECT 1 FROM tickets
                    WHERE ticket_id = ? AND state = 'open'
                        AND current_target_id = ? AND next_action = 'target_timeout'
                    """,
                    (ticket_id, target_user_id),
                ).fetchone()
                if row is None:
                    connection.rollback()
                    return False
                connection.execute(
                    """
                    INSERT OR IGNORE INTO ticket_exclusions (
                        ticket_id, user_id, reason, created_at
                    ) VALUES (?, ?, 'timed_out', ?)
                    """,
                    (ticket_id, target_user_id, _serialize_datetime(updated_at)),
                )
                connection.execute(
                    """
                    UPDATE tickets
                    SET current_target_id = NULL, protection_until = ?,
                        next_action = ?, next_action_at = ?, updated_at = ?,
                        projection_sync_at = ?,
                        transition_version = transition_version + 1
                    WHERE ticket_id = ? AND state = 'open'
                        AND current_target_id = ?
                    """,
                    (
                        _serialize_datetime(protection_until),
                        next_action.value if next_action is not None else None,
                        _serialize_optional_datetime(next_action_at),
                        _serialize_datetime(updated_at),
                        _serialize_datetime(updated_at),
                        ticket_id,
                        target_user_id,
                    ),
                )
                connection.commit()
                return True
            except Exception:
                connection.rollback()
                raise

    def _defer_due_ping_sync(
        self,
        ticket_id: int,
        next_action_at: datetime,
        updated_at: datetime,
    ) -> bool:
        changed = self._update_ticket_state(
            """
            UPDATE tickets
            SET next_action_at = ?, updated_at = ?,
                transition_version = transition_version + 1
            WHERE ticket_id = ? AND state = 'open'
                AND next_action IN ('direct_ping', 'automatic_ping')
            """,
            (
                _serialize_datetime(next_action_at),
                _serialize_datetime(updated_at),
                ticket_id,
            ),
        )
        return changed > 0

    def _cancel_pending_automatic_ping_sync(
        self,
        ticket_id: int,
        expected_target_id: int,
        updated_at: datetime,
    ) -> bool:
        changed = self._update_ticket_state(
            """
            UPDATE tickets
            SET pending_target_id = NULL, pending_presence_tier = NULL,
                pending_ping_automatic = NULL, pending_ping_reserved_at = NULL,
                pending_response_deadline = NULL,
                updated_at = ?, transition_version = transition_version + 1
            WHERE ticket_id = ? AND state = 'open'
                AND pending_target_id = ? AND pending_ping_automatic = 1
            """,
            (_serialize_datetime(updated_at), ticket_id, expected_target_id),
        )
        return changed > 0

    def _exhaust_due_routing_sync(
        self,
        ticket_id: int,
        expected_action: NextAction,
        updated_at: datetime,
    ) -> bool:
        changed = self._update_ticket_state(
            """
            UPDATE tickets
            SET next_action = NULL, next_action_at = NULL,
                github_direct_target_id = NULL,
                pending_target_id = NULL, pending_presence_tier = NULL,
                pending_ping_automatic = NULL,
                pending_ping_reserved_at = NULL,
                pending_response_deadline = NULL,
                updated_at = ?, transition_version = transition_version + 1
            WHERE ticket_id = ? AND state = 'open' AND next_action = ?
            """,
            (
                _serialize_datetime(updated_at),
                ticket_id,
                expected_action.value,
            ),
        )
        return changed > 0

    @staticmethod
    def _target_was_used(
        connection: sqlite3.Connection,
        ticket_id: int,
        target_user_id: int,
    ) -> bool:
        return (
            connection.execute(
                """
                SELECT 1 FROM ticket_pings
                WHERE ticket_id = ? AND target_user_id = ?
                UNION ALL
                SELECT 1 FROM ticket_exclusions
                WHERE ticket_id = ? AND user_id = ?
                LIMIT 1
                """,
                (ticket_id, target_user_id, ticket_id, target_user_id),
            ).fetchone()
            is not None
        )

    def _list_pings_sync(self, ticket_id: int) -> tuple[TicketPing, ...]:
        with self._db.connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM ticket_pings
                WHERE ticket_id = ? ORDER BY sequence_number
                """,
                (ticket_id,),
            ).fetchall()
        return tuple(
            TicketPing(
                ticket_id=int(row["ticket_id"]),
                sequence_number=int(row["sequence_number"]),
                target_user_id=int(row["target_user_id"]),
                presence_tier=None,
                automatic=bool(row["automatic"]),
                sent_at=_deserialize_datetime(str(row["sent_at"])),
                response_deadline=_deserialize_datetime(str(row["response_deadline"])),
            )
            for row in rows
        )

    def _nearest_deadline_sync(self) -> datetime | None:
        with self._db.connection() as connection:
            row = connection.execute(
                """
                SELECT MIN(deadline) AS deadline
                FROM (
                    SELECT next_action_at AS deadline
                    FROM tickets
                    WHERE state = 'open' AND next_action_at IS NOT NULL
                        AND projection_sync_at IS NULL AND guild_id = :guild
                    UNION ALL
                    SELECT projection_sync_at AS deadline
                    FROM tickets
                    WHERE projection_sync_at IS NOT NULL AND guild_id = :guild
                )
                """,
                {"guild": self.runtime_guild_id},
            ).fetchone()
        return _deserialize_optional_datetime(row["deadline"])

    def _due_ticket_ids_sync(self, now: datetime) -> tuple[int, ...]:
        with self._db.connection() as connection:
            rows = connection.execute(
                """
                SELECT ticket_id FROM tickets
                WHERE guild_id = :guild AND (
                    (state = 'open' AND projection_sync_at IS NULL AND next_action_at <= :now)
                    OR projection_sync_at <= :now
                )
                ORDER BY CASE
                    WHEN projection_sync_at IS NOT NULL THEN projection_sync_at
                    ELSE next_action_at
                END, ticket_id
                """,
                {"guild": self.runtime_guild_id, "now": _serialize_datetime(now)},
            ).fetchall()
        return tuple(int(row["ticket_id"]) for row in rows)

    def _delete_tickets_for_channel_sync(
        self,
        guild_id: int,
        channel_id: int,
        now: datetime,
    ) -> tuple[Ticket, ...]:
        with self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                rows = connection.execute(
                    """
                    SELECT * FROM tickets
                    WHERE guild_id = ? AND channel_id = ?
                    ORDER BY ticket_id
                    """,
                    (guild_id, channel_id),
                ).fetchall()
                tickets = tuple(_decode_ticket(connection, row) for row in rows)
                for row in rows:
                    self._queue_finish_cleanup_with_conn(
                        connection, row, now, queue_remove_label=True
                    )
                connection.execute(
                    "DELETE FROM tickets WHERE guild_id = ? AND channel_id = ?",
                    (guild_id, channel_id),
                )
                connection.commit()
                return tickets
            except Exception:
                connection.rollback()
                raise

    def _delete_guild_state_sync(self, guild_id: int) -> bool:
        with self._coord.write_lock, self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                changed = 0
                for table in (
                    "tickets",
                    "profiles",
                    "github_teams",
                    "github_excluded_teams",
                    "github_team_sync_state",
                    "github_pr_sync",
                    "github_outbox",
                    "github_org_invite_requests",
                ):
                    changed += connection.execute(
                        f"DELETE FROM {table} WHERE guild_id = ?",
                        (guild_id,),
                    ).rowcount
                connection.commit()
            except Exception:
                connection.rollback()
                raise

            def _apply() -> None:
                self._teams_cache.pop(guild_id, None)
                for key in [k for k in self._profiles_cache if k[0] == guild_id]:
                    self._profiles_cache.pop(key, None)

            def _apply_snapshot(raw_teams, raw_profs) -> None:
                raw_teams.pop(guild_id, None)
                for key in [k for k in raw_profs if k[0] == guild_id]:
                    raw_profs.pop(key, None)

            self._publish_mutation(_apply, _apply_snapshot)
            return changed > 0

    def _list_authored_tickets_sync(self, user_id: int) -> tuple[Ticket, ...]:
        with self._db.connection() as connection:
            rows = connection.execute(
                "SELECT * FROM tickets WHERE author_id = ? ORDER BY ticket_id",
                (user_id,),
            ).fetchall()
            return tuple(_decode_ticket(connection, row) for row in rows)

    def _user_reference_guild_ids_sync(self, user_id: int) -> tuple[int, ...]:
        with self._db.connection() as connection:
            rows = connection.execute(
                """
                SELECT guild_id FROM profiles WHERE user_id = ?
                UNION
                SELECT guild_id FROM tickets
                WHERE author_id = ? OR direct_target_id = ?
                    OR current_target_id = ? OR pending_target_id = ?
                    OR github_direct_target_id = ?
                    OR ticket_id IN (SELECT ticket_id FROM ticket_reviewers WHERE user_id = ?)
                    OR ticket_id IN (SELECT ticket_id FROM ticket_review_requests WHERE user_id = ?)
                UNION
                SELECT ticket.guild_id
                FROM ticket_exclusions AS exclusion
                JOIN tickets AS ticket ON ticket.ticket_id = exclusion.ticket_id
                WHERE exclusion.user_id = ?
                UNION
                SELECT ticket.guild_id
                FROM ticket_pings AS ping
                JOIN tickets AS ticket ON ticket.ticket_id = ping.ticket_id
                WHERE ping.target_user_id = ?
                ORDER BY guild_id
                """,
                (user_id,) * 10,
            ).fetchall()
        return tuple(int(row["guild_id"]) for row in rows)

    def _user_reference_ticket_ids_sync(self, user_id: int) -> tuple[int, ...]:
        with self._db.connection() as connection:
            rows = connection.execute(
                """
                SELECT ticket_id FROM tickets
                WHERE (author_id IS NULL OR author_id <> ?) AND (
                    direct_target_id = ? OR current_target_id = ?
                    OR pending_target_id = ? OR github_direct_target_id = ?
                    OR ticket_id IN (SELECT ticket_id FROM ticket_reviewers WHERE user_id = ?)
                    OR ticket_id IN (SELECT ticket_id FROM ticket_review_requests WHERE user_id = ?)
                )
                ORDER BY ticket_id
                """,
                (user_id,) * 7,
            ).fetchall()
        return tuple(int(row["ticket_id"]) for row in rows)

    def _redact_user_sync(
        self,
        user_id: int,
        protection_until_by_guild: dict[int, datetime],
        updated_at: datetime,
    ) -> tuple[Ticket, ...]:
        with self._coord.write_lock:
            return self._redact_user_locked(
                user_id, protection_until_by_guild, updated_at
            )

    def _redact_user_locked(
        self,
        user_id: int,
        protection_until_by_guild: dict[int, datetime],
        updated_at: datetime,
    ) -> tuple[Ticket, ...]:
        with self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                affected_rows = connection.execute(
                    """
                    SELECT ticket_id, guild_id,
                        CASE WHEN state = 'open' AND (
                            current_target_id = :uid OR pending_target_id = :uid
                            OR direct_target_id = :uid OR github_direct_target_id = :uid
                        ) THEN 1 WHEN state = 'claimed' AND NOT EXISTS (
                            SELECT 1 FROM ticket_reviewers
                            WHERE ticket_id = tickets.ticket_id AND user_id <> :uid
                        ) THEN 1 ELSE 0 END AS reopen
                    FROM tickets
                    WHERE (author_id IS NULL OR author_id <> :uid)
                        AND state IN ('open', 'claimed')
                        AND (
                            current_target_id = :uid OR pending_target_id = :uid
                            OR direct_target_id = :uid OR github_direct_target_id = :uid
                            OR ticket_id IN (SELECT ticket_id FROM ticket_reviewers WHERE user_id = :uid)
                            OR ticket_id IN (SELECT ticket_id FROM ticket_review_requests WHERE user_id = :uid)
                        )
                    ORDER BY ticket_id
                    """,
                    {"uid": user_id},
                ).fetchall()
                affected_guild_ids = {
                    int(row["guild_id"])
                    for row in affected_rows
                    if bool(row["reopen"])
                }
                missing_deadlines = affected_guild_ids.difference(
                    protection_until_by_guild
                )
                if missing_deadlines:
                    raise ValueError(
                        "a protection deadline is required for every affected guild"
                    )
                serialized_deadlines = {
                    guild_id: _serialize_datetime(protection_until_by_guild[guild_id])
                    for guild_id in affected_guild_ids
                }
                updated_timestamp = _serialize_datetime(updated_at)
                connection.execute(
                    """
                    CREATE TEMP TABLE redacted_user_affected_tickets (
                        ticket_id INTEGER PRIMARY KEY,
                        reopen INTEGER NOT NULL CHECK (reopen IN (0, 1))
                    )
                    """
                )
                connection.executemany(
                    "INSERT INTO redacted_user_affected_tickets (ticket_id, reopen) VALUES (?, ?)",
                    ((int(row["ticket_id"]), int(row["reopen"])) for row in affected_rows),
                )

                connection.execute(
                    "DELETE FROM github_outbox WHERE actor_user_id = ?",
                    (user_id,),
                )
                user_profiles = connection.execute(
                    """
                    SELECT guild_id, github_username
                    FROM profiles
                    WHERE user_id = ? AND github_username IS NOT NULL
                    """,
                    (user_id,),
                ).fetchall()
                for profile_row in user_profiles:
                    login_payload = json.dumps(
                        str(profile_row["github_username"]),
                        separators=(",", ":"),
                        sort_keys=True,
                    )
                    connection.execute(
                        """
                        DELETE FROM github_outbox
                        WHERE guild_id = ?
                          AND operation IN ('add_assignee', 'remove_assignee',
                                            'request_reviewer', 'remove_review_request')
                          AND payload = ? COLLATE NOCASE
                        """,
                        (int(profile_row["guild_id"]), login_payload),
                    )
                for ticket in connection.execute("SELECT * FROM tickets WHERE author_id = ?", (user_id,)):
                    self._queue_finish_cleanup_with_conn(
                        connection, ticket, updated_at, queue_remove_label=False
                    )
                connection.execute("DELETE FROM tickets WHERE author_id = ?", (user_id,))
                connection.execute("DELETE FROM ticket_reviewers WHERE user_id = ?", (user_id,))
                connection.execute("DELETE FROM ticket_review_requests WHERE user_id = ?", (user_id,))
                connection.execute("DELETE FROM profiles WHERE user_id = ?", (user_id,))
                connection.execute(
                    "DELETE FROM github_org_invite_requests WHERE user_id = ?",
                    (user_id,),
                )
                connection.execute("DELETE FROM ticket_exclusions WHERE user_id = ?", (user_id,))
                connection.execute("DELETE FROM ticket_pings WHERE target_user_id = ?", (user_id,))

                for guild_id in sorted(affected_guild_ids):
                    deadline = serialized_deadlines[guild_id]
                    connection.execute(
                        """
                        UPDATE tickets
                        SET state = 'open',
                            direct_target_id = NULL,
                            github_direct_target_id = NULL,
                            current_target_id = NULL,
                            pending_target_id = NULL,
                            pending_presence_tier = NULL,
                            pending_ping_automatic = NULL,
                            pending_ping_reserved_at = NULL,
                            pending_response_deadline = NULL,
                            protection_until = ?,
                            projection_sync_at = ?,
                            next_action = CASE
                                WHEN routing_mode IN ('automatic', 'direct_automatic')
                                    THEN 'automatic_ping'
                                ELSE NULL
                            END,
                            next_action_at = CASE
                                WHEN routing_mode IN ('automatic', 'direct_automatic')
                                    THEN ?
                                ELSE NULL
                            END,
                            updated_at = ?,
                            review_status_at = CASE
                                WHEN state = 'claimed' THEN ?
                                ELSE review_status_at
                            END,
                            conflict_merge_at = NULL,
                            transition_version = transition_version + 1
                        WHERE guild_id = ?
                            AND ticket_id IN (
                                SELECT ticket_id
                                FROM redacted_user_affected_tickets
                                WHERE reopen = 1
                            )
                        """,
                        (
                            deadline,
                            updated_timestamp,
                            deadline,
                            updated_timestamp,
                            updated_timestamp,
                            guild_id,
                        ),
                    )

                connection.execute(
                    """
                    UPDATE tickets
                    SET direct_target_id = CASE
                            WHEN direct_target_id = ? THEN NULL
                            ELSE direct_target_id
                        END,
                        github_direct_target_id = CASE
                            WHEN github_direct_target_id = ? THEN NULL
                            ELSE github_direct_target_id
                        END,
                        projection_sync_at = ?,
                        transition_version = transition_version + 1
                    WHERE ticket_id IN (
                        SELECT ticket_id FROM redacted_user_affected_tickets WHERE reopen = 0
                    )
                    """,
                    (user_id, user_id, updated_timestamp),
                )

                connection.execute(
                    """
                    UPDATE tickets
                    SET current_target_id = CASE
                            WHEN current_target_id = ? THEN NULL
                            ELSE current_target_id
                        END,
                        pending_target_id = CASE
                            WHEN pending_target_id = ? THEN NULL
                            ELSE pending_target_id
                        END,
                        pending_presence_tier = NULL,
                        pending_ping_automatic = CASE
                            WHEN pending_target_id = ? THEN NULL
                            ELSE pending_ping_automatic
                        END,
                        pending_ping_reserved_at = CASE
                            WHEN pending_target_id = ? THEN NULL
                            ELSE pending_ping_reserved_at
                        END,
                        pending_response_deadline = CASE
                            WHEN pending_target_id = ? THEN NULL
                            ELSE pending_response_deadline
                        END,
                        updated_at = ?,
                        transition_version = transition_version + 1
                    WHERE state NOT IN ('open', 'claimed')
                        AND (
                            current_target_id = ?
                            OR pending_target_id = ?
                        )
                    """,
                    (user_id,) * 5 + (updated_timestamp, user_id, user_id),
                )
                connection.execute(
                    """
                    UPDATE tickets
                    SET direct_target_id = NULL, updated_at = ?,
                        transition_version = transition_version + 1
                    WHERE state NOT IN ('open', 'claimed') AND direct_target_id = ?
                    """,
                    (updated_timestamp, user_id),
                )

                rows = connection.execute(
                    """
                    SELECT ticket.*
                    FROM tickets AS ticket
                    JOIN redacted_user_affected_tickets AS affected
                        ON affected.ticket_id = ticket.ticket_id
                    ORDER BY ticket.ticket_id
                    """
                ).fetchall()
                affected = tuple(_decode_ticket(connection, row) for row in rows)
                connection.execute("DROP TABLE temp.redacted_user_affected_tickets")
                connection.commit()
            except Exception:
                connection.rollback()
                raise

            def _apply() -> None:
                for key in [k for k in self._profiles_cache if k[1] == user_id]:
                    self._profiles_cache.pop(key, None)
                    self._profile_entry_gen.pop(key, None)

            def _apply_snapshot(_raw_teams, raw_profs) -> None:
                for key in [k for k in raw_profs if k[1] == user_id]:
                    raw_profs.pop(key, None)

            self._publish_mutation(_apply, _apply_snapshot)
            return affected

    def _begin_authored_ticket_cleanup_sync(
        self,
        ticket_id: int,
        author_id: int,
        updated_at: datetime,
        queue_remove_label: bool,
    ) -> Ticket | None:
        with self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    """
                    SELECT guild_id, state, repository_id, pr_number, repository_full_name
                    FROM tickets
                    WHERE ticket_id = ?
                      AND (author_id = ? OR (state = 'finishing' AND author_id IS NULL))
                    """,
                    (ticket_id, author_id),
                ).fetchone()
                if row is None:
                    connection.rollback()
                    return None
                self._queue_finish_cleanup_with_conn(
                    connection, row, updated_at, queue_remove_label=queue_remove_label
                )
                connection.execute(
                    """
                    UPDATE tickets
                    SET state = 'finishing', projection_sync_at = ?, updated_at = ?,
                        transition_version = transition_version + 1
                    WHERE ticket_id = ?
                    """,
                    (_serialize_datetime(updated_at), _serialize_datetime(updated_at), ticket_id),
                )
                _minimize_finishing_tickets(connection, ticket_id)
                updated = connection.execute(
                    "SELECT * FROM tickets WHERE ticket_id = ?",
                    (ticket_id,),
                ).fetchone()
                cleanup = _decode_ticket(connection, updated)
                connection.commit()
                return cleanup
            except Exception:
                connection.rollback()
                raise

    def _begin_finishing_sync(
        self,
        ticket_id: int,
        updated_at: datetime,
        message_absent: bool,
        thread_absent: bool,
        queue_remove_label: bool,
    ) -> bool:
        with self._db.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT guild_id, state, repository_id, pr_number, repository_full_name
                FROM tickets
                WHERE ticket_id = ? AND state IN ('creating', 'open', 'claimed', 'finishing')
                """,
                (ticket_id,),
            ).fetchone()
            if row is None:
                return False
            self._queue_finish_cleanup_with_conn(
                connection, row, updated_at, queue_remove_label=queue_remove_label
            )
            cursor = connection.execute(
                """UPDATE tickets SET state = 'finishing',
                   message_id = CASE WHEN ? THEN NULL ELSE message_id END,
                   thread_id = CASE WHEN ? THEN NULL ELSE thread_id END,
                   projection_sync_at = ?, updated_at = ?,
                   transition_version = transition_version + 1
                   WHERE ticket_id = ? AND state IN ('creating', 'open', 'claimed', 'finishing')""",
                (
                    int(message_absent),
                    int(thread_absent),
                    _serialize_datetime(updated_at),
                    _serialize_datetime(updated_at),
                    ticket_id,
                ),
            )
            if cursor.rowcount == 0:
                return False
            _minimize_finishing_tickets(connection, ticket_id)
            return True

    @classmethod
    def _queue_finish_cleanup_with_conn(
        cls,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        now: datetime,
        *,
        queue_remove_label: bool,
    ) -> None:
        guild_id = int(row["guild_id"])
        repository_id = int(row["repository_id"])
        pr_number = int(row["pr_number"])
        repo_full_name = str(row["repository_full_name"])
        if repository_id <= 0 or pr_number <= 0:
            return
        connection.execute(
            """
            DELETE FROM github_outbox
            WHERE guild_id = ? AND repository_id = ? AND pr_number = ?
              AND operation IN (
                  'add_label', 'request_teams', 'add_assignee', 'remove_assignee',
                  'request_reviewer', 'remove_review_request'
              )
            """,
            (guild_id, repository_id, pr_number),
        )
        if (
            queue_remove_label
            and str(row["state"]) in (TicketState.OPEN.value, TicketState.CLAIMED.value)
            and repo_full_name
        ):
            cls._enqueue_outbox_with_conn(
                connection,
                (guild_id, repository_id, pr_number, repo_full_name),
                (
                    GitHubOutboxOperation.REMOVE_LABEL,
                    json.dumps(TICKET_LABEL, separators=(",", ":"), sort_keys=True),
                    now,
                ),
            )
        connection.execute(
            """
            DELETE FROM github_pr_sync
            WHERE guild_id = ? AND repository_id = ? AND pr_number = ?
            """,
            (guild_id, repository_id, pr_number),
        )

    def _delete_ticket_sync(self, ticket_id: int) -> bool:
        with self._db.connection() as connection:
            cursor = connection.execute(
                "DELETE FROM tickets WHERE ticket_id = ?",
                (ticket_id,),
            )
            connection.commit()
            return cursor.rowcount > 0

    def _get_pr_sync_state_sync(
        self,
        guild_id: int,
        repository_id: int,
        pr_number: int,
    ) -> PullRequestSyncState | None:
        with self._db.connection() as connection:
            row = connection.execute(
                """
                SELECT * FROM github_pr_sync
                WHERE guild_id = ? AND repository_id = ? AND pr_number = ?
                """,
                (guild_id, repository_id, pr_number),
            ).fetchone()
        if row is None:
            return None
        try:
            raw_ids = json.loads(str(row["last_event_ids"]))
            event_ids = tuple(str(item) for item in raw_ids) if isinstance(raw_ids, list) else ()
        except ValueError:
            event_ids = ()
        try:
            raw_assignees = json.loads(str(row["observed_assignee_ids"]))
            observed_assignees = (
                tuple(int(item) for item in raw_assignees)
                if isinstance(raw_assignees, list)
                else ()
            )
        except (ValueError, TypeError):
            observed_assignees = ()
        try:
            raw_notified = json.loads(str(row["notified_review_ids"]))
            notified_review_ids = (
                tuple(str(item) for item in raw_notified)
                if isinstance(raw_notified, list)
                else ()
            )
        except ValueError:
            notified_review_ids = ()
        requested_reviewers_list: list[tuple[int, str]] = []
        try:
            raw_requested = json.loads(str(row["requested_reviewers"]))
            if isinstance(raw_requested, list):
                for item in raw_requested:
                    if isinstance(item, list):
                        uid, login = item
                        requested_reviewers_list.append((int(uid), str(login)))
        except (ValueError, TypeError):
            requested_reviewers_list = []
        requested_reviewers = tuple(requested_reviewers_list)
        return PullRequestSyncState(
            guild_id=int(row["guild_id"]),
            repository_id=int(row["repository_id"]),
            pr_number=int(row["pr_number"]),
            pr_etag=str(row["pr_etag"]) if row["pr_etag"] is not None else None,
            timeline_etag=(
                str(row["timeline_etag"]) if row["timeline_etag"] is not None else None
            ),
            last_timeline_at=_deserialize_optional_datetime(row["last_timeline_at"]),
            last_event_ids=event_ids,
            updated_at=_deserialize_datetime(str(row["updated_at"])),
            timeline_page=max(1, int(row["timeline_page"])),
            observed_assignee_ids=observed_assignees,
            last_head_sha=(
                str(row["last_head_sha"]) if row["last_head_sha"] is not None else None
            ),
            notified_review_ids=notified_review_ids,
            initial_reviews_checked=bool(int(row["initial_reviews_checked"])),
            requested_reviewers=requested_reviewers,
            replay_requested_ids=(
                tuple(json.loads(row["replay_requested_ids"]))
                if row["replay_requested_ids"] is not None else None
            ),
        )

    def _save_pr_sync_state_sync(self, state: PullRequestSyncState, ticket_id: int) -> None:
        with self._db.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO github_pr_sync (
                    guild_id, repository_id, pr_number, pr_etag, timeline_etag,
                    timeline_page, last_timeline_at, last_event_ids,
                    observed_assignee_ids, last_head_sha, notified_review_ids,
                    initial_reviews_checked, requested_reviewers, replay_requested_ids, updated_at
                )
                SELECT guild_id, repository_id, pr_number, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                FROM tickets
                WHERE ticket_id = ? AND state IN ('open', 'claimed')
                    AND guild_id = ? AND repository_id = ? AND pr_number = ?
                ON CONFLICT (guild_id, repository_id, pr_number) DO UPDATE SET
                    pr_etag = excluded.pr_etag,
                    timeline_etag = excluded.timeline_etag,
                    timeline_page = excluded.timeline_page,
                    last_timeline_at = excluded.last_timeline_at,
                    last_event_ids = excluded.last_event_ids,
                    observed_assignee_ids = excluded.observed_assignee_ids,
                    last_head_sha = excluded.last_head_sha,
                    notified_review_ids = excluded.notified_review_ids,
                    initial_reviews_checked = excluded.initial_reviews_checked,
                    requested_reviewers = excluded.requested_reviewers,
                    replay_requested_ids = excluded.replay_requested_ids,
                    updated_at = excluded.updated_at
                """,
                (
                    state.pr_etag,
                    state.timeline_etag,
                    max(1, state.timeline_page),
                    _serialize_optional_datetime(state.last_timeline_at),
                    json.dumps(list(state.last_event_ids[-100:]), separators=(",", ":")),
                    json.dumps(
                        sorted(set(state.observed_assignee_ids)), separators=(",", ":")
                    ),
                    state.last_head_sha,
                    json.dumps(
                        list(state.notified_review_ids), separators=(",", ":")
                    ),
                    int(state.initial_reviews_checked),
                    json.dumps(
                        [[int(uid), str(login)] for uid, login in state.requested_reviewers],
                        separators=(",", ":"),
                    ),
                    json.dumps(state.replay_requested_ids) if state.replay_requested_ids is not None else None,
                    _serialize_datetime(state.updated_at),
                    ticket_id,
                    state.guild_id,
                    state.repository_id,
                    state.pr_number,
                ),
            )

    def _delete_pr_sync_state_sync(
        self,
        guild_id: int,
        repository_id: int,
        pr_number: int,
    ) -> None:
        with self._db.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                DELETE FROM github_pr_sync
                WHERE guild_id = ? AND repository_id = ? AND pr_number = ?
                """,
                (guild_id, repository_id, pr_number),
            )

    @staticmethod
    def _enqueue_outbox_with_conn(
        connection: sqlite3.Connection,
        target: tuple[int, int, int, str],
        action: tuple[GitHubOutboxOperation, str, datetime]
        | tuple[GitHubOutboxOperation, str, datetime, int | None],
    ) -> GitHubOutboxItem:
        guild_id, repository_id, pr_number, repository_full_name = target
        operation, payload, now, *extra = action
        actor_user_id = extra[0] if extra else None
        timestamp = _serialize_datetime(now)
        opposite: dict[GitHubOutboxOperation, GitHubOutboxOperation] = {
            GitHubOutboxOperation.ADD_LABEL: GitHubOutboxOperation.REMOVE_LABEL,
            GitHubOutboxOperation.REMOVE_LABEL: GitHubOutboxOperation.ADD_LABEL,
            GitHubOutboxOperation.ADD_ASSIGNEE: GitHubOutboxOperation.REMOVE_ASSIGNEE,
            GitHubOutboxOperation.REMOVE_ASSIGNEE: GitHubOutboxOperation.ADD_ASSIGNEE,
            GitHubOutboxOperation.REQUEST_REVIEWER: GitHubOutboxOperation.REMOVE_REVIEW_REQUEST,
            GitHubOutboxOperation.REMOVE_REVIEW_REQUEST: GitHubOutboxOperation.REQUEST_REVIEWER,
        }
        opposing = opposite.get(operation)
        if opposing is not None:
            connection.execute(
                """
                DELETE FROM github_outbox
                WHERE guild_id = ? AND repository_id = ? AND pr_number = ?
                    AND operation = ? AND payload = ?
                """,
                (guild_id, repository_id, pr_number, opposing.value, payload),
            )
        existing = connection.execute(
            """
            SELECT * FROM github_outbox
            WHERE guild_id = ? AND repository_id = ? AND pr_number = ?
                AND operation = ? AND payload = ?
            LIMIT 1
            """,
            (guild_id, repository_id, pr_number, operation.value, payload),
        ).fetchone()
        if existing is not None:
            if str(existing["status"]) == "failed":
                connection.execute(
                    """
                    UPDATE github_outbox
                    SET status = 'pending', attempts = 0,
                        actor_user_id = COALESCE(?, actor_user_id),
                        next_attempt_at = ?, updated_at = ?
                    WHERE outbox_id = ?
                    """,
                    (actor_user_id, timestamp, timestamp, int(existing["outbox_id"])),
                )
                refreshed = connection.execute(
                    "SELECT * FROM github_outbox WHERE outbox_id = ?",
                    (int(existing["outbox_id"]),),
                ).fetchone()
                assert refreshed is not None
                return _decode_outbox_item(refreshed)
            return _decode_outbox_item(existing)
        cursor = connection.execute(
            """
            INSERT INTO github_outbox (
                guild_id, repository_id, pr_number, repository_full_name,
                operation, payload, actor_user_id, status, attempts,
                next_attempt_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)
            """,
            (
                guild_id,
                repository_id,
                pr_number,
                repository_full_name,
                operation.value,
                payload,
                actor_user_id,
                timestamp,
                timestamp,
                timestamp,
            ),
        )
        assert cursor.lastrowid is not None
        row = connection.execute(
            "SELECT * FROM github_outbox WHERE outbox_id = ?",
            (int(cursor.lastrowid),),
        ).fetchone()
        assert row is not None
        return _decode_outbox_item(row)

    def _enqueue_outbox_sync(
        self,
        target: tuple[int, int, int, str],
        action: tuple[GitHubOutboxOperation, str, datetime, int | None],
    ) -> GitHubOutboxItem:
        with self._db.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            return self._enqueue_outbox_with_conn(connection, target, action)

    def _is_outbox_pending_sync(self, outbox_id: int) -> bool:
        with self._db.connection() as connection:
            row = connection.execute(
                "SELECT 1 FROM github_outbox WHERE outbox_id = ? AND status = 'pending'",
                (outbox_id,),
            ).fetchone()
        return row is not None

    def _list_due_outbox_sync(
        self,
        now: datetime,
        limit: int,
    ) -> tuple[GitHubOutboxItem, ...]:
        with self._db.connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM github_outbox
                WHERE status = 'pending' AND next_attempt_at <= :now
                  AND guild_id = :guild
                ORDER BY next_attempt_at, outbox_id
                LIMIT :limit
                """,
                {"now": _serialize_datetime(now), "limit": limit, "guild": self.runtime_guild_id},
            ).fetchall()
        return tuple(_decode_outbox_item(row) for row in rows)

    def _nearest_outbox_time_sync(self) -> datetime | None:
        with self._db.connection() as connection:
            row = connection.execute(
                """
                SELECT MIN(next_attempt_at) AS next_attempt_at
                FROM github_outbox
                WHERE status = 'pending' AND guild_id = :guild
                """,
                {"guild": self.runtime_guild_id},
            ).fetchone()
        return _deserialize_optional_datetime(row["next_attempt_at"])

    def _has_pending_outbox_sync(
        self,
        guild_id: int,
        repository_id: int,
        pr_number: int,
        operations: tuple[str, ...],
        include_failed: bool,
    ) -> bool:
        placeholders = ", ".join("?" for _ in operations)
        status_clause = "" if include_failed else "AND status = 'pending'"
        with self._db.connection() as connection:
            row = connection.execute(
                f"""
                SELECT 1 FROM github_outbox
                WHERE guild_id = ? AND repository_id = ? AND pr_number = ?
                    {status_clause}
                    AND operation IN ({placeholders})
                LIMIT 1
                """,
                (guild_id, repository_id, pr_number, *operations),
            ).fetchone()
        return row is not None

    def _complete_outbox_sync(self, outbox_id: int) -> bool:
        with self._db.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                "DELETE FROM github_outbox WHERE outbox_id = ?",
                (outbox_id,),
            )
            return cursor.rowcount > 0

    def _reschedule_outbox_sync(
        self,
        outbox_id: int,
        next_attempt_at: datetime,
        updated_at: datetime,
        increment_attempts: bool,
    ) -> bool:
        with self._db.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            if increment_attempts:
                cursor = connection.execute(
                    """
                    UPDATE github_outbox
                    SET attempts = attempts + 1, next_attempt_at = ?, updated_at = ?
                    WHERE outbox_id = ?
                    """,
                    (
                        _serialize_datetime(next_attempt_at),
                        _serialize_datetime(updated_at),
                        outbox_id,
                    ),
                )
            else:
                cursor = connection.execute(
                    """
                    UPDATE github_outbox
                    SET next_attempt_at = ?, updated_at = ?
                    WHERE outbox_id = ?
                    """,
                    (
                        _serialize_datetime(next_attempt_at),
                        _serialize_datetime(updated_at),
                        outbox_id,
                    ),
                )
            return cursor.rowcount > 0

    def _mark_outbox_failed_sync(
        self,
        outbox_id: int,
        updated_at: datetime,
    ) -> bool:
        with self._db.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE github_outbox
                SET status = 'failed', updated_at = ?
                WHERE outbox_id = ?
                """,
                (_serialize_datetime(updated_at), outbox_id),
            )
            return cursor.rowcount > 0

    def _requeue_failed_outbox_sync(self, now: datetime) -> int:
        timestamp = _serialize_datetime(now)
        with self._db.connection() as connection, connection:
            has_table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'github_outbox'"
            ).fetchone()
            if has_table is None:
                return 0
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE github_outbox
                SET status = 'pending', attempts = 0,
                    next_attempt_at = ?, updated_at = ?
                WHERE status = 'failed'
                """,
                (timestamp, timestamp),
            )
            return cursor.rowcount

    def _has_org_invite_request_sync(
        self,
        guild_id: int,
        user_id: int,
        github_user_id: int,
    ) -> bool:
        with self._db.connection() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM github_org_invite_requests
                WHERE guild_id = ? AND user_id = ? AND github_user_id = ?
                LIMIT 1
                """,
                (guild_id, user_id, github_user_id),
            ).fetchone()
        return row is not None

    def _record_org_invite_request_sync(
        self,
        guild_id: int,
        user_id: int,
        github_user_id: int,
        github_login: str,
        requested_at: datetime,
    ) -> bool:
        with self._db.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO github_org_invite_requests (
                    guild_id, user_id, github_user_id, github_login, status, requested_at
                ) VALUES (?, ?, ?, ?, 'pending', ?)
                """,
                (
                    guild_id,
                    user_id,
                    github_user_id,
                    github_login,
                    _serialize_datetime(requested_at),
                ),
            )
            return cursor.rowcount > 0

    def _mark_org_invite_request_sent_sync(
        self,
        guild_id: int,
        user_id: int,
        github_user_id: int,
    ) -> bool:
        with self._db.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE github_org_invite_requests
                SET status = 'sent'
                WHERE guild_id = ? AND user_id = ? AND github_user_id = ?
                """,
                (guild_id, user_id, github_user_id),
            )
            return cursor.rowcount > 0

    def _clear_pending_org_invite_requests_sync(self) -> int:
        with self._db.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """DELETE FROM github_org_invite_requests WHERE status = 'pending'
                   AND guild_id = :guild""",
                {"guild": self.runtime_guild_id},
            )
            return cursor.rowcount

    def _delete_org_invite_request_sync(
        self,
        guild_id: int,
        user_id: int,
        github_user_id: int,
    ) -> bool:
        with self._db.connection() as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                DELETE FROM github_org_invite_requests
                WHERE guild_id = ? AND user_id = ? AND github_user_id = ?
                """,
                (guild_id, user_id, github_user_id),
            )
            return cursor.rowcount > 0

    def _update_ticket_state(
        self,
        statement: str,
        parameters: tuple[object, ...],
    ) -> int:
        with self._db.connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                cursor = connection.execute(statement, parameters)
                connection.commit()
                return cursor.rowcount
            except Exception:
                connection.rollback()
                raise
