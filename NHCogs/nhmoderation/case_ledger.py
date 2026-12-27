"""Atomic changes to sanctions, their ordered events and pending Discord posts."""

from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from time import time

from ..storage import SQLiteConnectionManager
from .models import ROLE_SANCTIONS, StoredObservation
from .projection import BAN_ACTIONS

LIFTS = {
    "unwarned": "warning", "unban": "ban", "untimeout": "timeout",
    **{role.lift: action for action, role in ROLE_SANCTIONS.items()},
}
BAN_SCOPE = ("ban", "tempban", "hackban")


def migrate_actions(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE moderation_operations (
        guild_id INTEGER NOT NULL, request_id TEXT NOT NULL, target_id INTEGER,
        action TEXT NOT NULL, actor_id INTEGER, started_at REAL NOT NULL, reason TEXT,
        expires_at REAL, points INTEGER, role_id INTEGER, case_number INTEGER,
        expected_revision INTEGER, event_id INTEGER, state TEXT NOT NULL,
        PRIMARY KEY (guild_id, request_id))""")
    db.execute("""CREATE INDEX moderation_operations_subject
                  ON moderation_operations(guild_id, target_id, started_at)""")
    db.execute("""CREATE INDEX moderation_case_target_event
                  ON moderation_case_events(guild_id, target_id, event_type, occurred_at)""")
    db.execute("ALTER TABLE moderation_case_events ADD COLUMN previous_expiry REAL")
    db.execute("ALTER TABLE moderation_cases ADD COLUMN role_id INTEGER")
    db.execute("ALTER TABLE moderation_cases ADD COLUMN departed_at REAL")
    db.execute("ALTER TABLE moderation_publications ADD COLUMN nonce TEXT")
    db.execute("ALTER TABLE moderation_publications ADD COLUMN sending_revision INTEGER")
    db.execute("CREATE UNIQUE INDEX moderation_publication_nonce ON moderation_publications(nonce)")


def migrate_recovery(db: sqlite3.Connection) -> None:
    db.execute("ALTER TABLE moderation_cases ADD COLUMN joined_at REAL")
    db.execute("ALTER TABLE moderation_operations ADD COLUMN joined_at REAL")
    db.execute("ALTER TABLE moderation_observations ADD COLUMN anonymous_group INTEGER")
    db.execute("CREATE INDEX moderation_operations_pending ON moderation_operations(guild_id, target_id) WHERE state = 'pending'")


def migrate_transparency_posts(db: sqlite3.Connection) -> None:
    """Keep existing deliveries intact and allow a separate post for a reversal."""
    db.execute("ALTER TABLE moderation_publications RENAME TO previous_publications")
    db.execute("""CREATE TABLE moderation_publications (
        guild_id INTEGER NOT NULL,
        number INTEGER NOT NULL,
        kind TEXT NOT NULL DEFAULT 'original',
        channel_id INTEGER,
        message_id INTEGER,
        state TEXT NOT NULL,
        desired_revision INTEGER,
        delivered_revision INTEGER,
        nonce TEXT,
        sending_revision INTEGER,
        PRIMARY KEY (guild_id, number, kind),
        FOREIGN KEY (guild_id, number)
            REFERENCES moderation_case_numbers(guild_id, number) ON DELETE CASCADE
    )""")
    db.execute("""INSERT INTO moderation_publications
        (guild_id, number, channel_id, message_id, state, desired_revision,
         delivered_revision, nonce, sending_revision)
        SELECT guild_id, number, channel_id, message_id, state, desired_revision,
               delivered_revision, nonce, sending_revision FROM previous_publications""")
    db.execute("DROP TABLE previous_publications")
    db.execute("CREATE UNIQUE INDEX moderation_publication_nonce ON moderation_publications(nonce)")
    db.execute("CREATE INDEX moderation_publications_state ON moderation_publications(state)")
    db.execute("ALTER TABLE moderation_cases ADD COLUMN pre_rejoin_expiry REAL")
    # Recover the last scheduled deadline when a recorded rejoin already cleared it
    db.execute("""UPDATE moderation_cases AS c SET pre_rejoin_expiry = (
        SELECT CASE WHEN e.event_type = 'rejoined' THEN e.previous_expiry ELSE e.expires_at END
        FROM moderation_case_events e
        WHERE e.guild_id = c.guild_id AND e.number = c.case_number
          AND e.event_type IN ('smute', 'duration', 'rejoined')
          AND e.occurred_at <= c.joined_at
        ORDER BY e.event_id DESC LIMIT 1)
        WHERE c.action = 'smute' AND c.joined_at > c.started_at AND c.expires_at IS NULL""")


def migrate_event_posts(db: sqlite3.Connection) -> None:
    """Bind each existing receipt to its event without replaying historical actions."""
    db.execute("ALTER TABLE moderation_cases ADD COLUMN restore_pending INTEGER NOT NULL DEFAULT 0")
    db.execute("ALTER TABLE moderation_publications RENAME TO previous_publications")
    db.execute("""CREATE TABLE moderation_publications (
        event_id INTEGER PRIMARY KEY REFERENCES moderation_case_events(event_id) ON DELETE CASCADE,
        guild_id INTEGER NOT NULL,
        number INTEGER NOT NULL,
        kind TEXT NOT NULL,
        channel_id INTEGER,
        message_id INTEGER,
        state TEXT NOT NULL,
        desired_revision INTEGER,
        delivered_revision INTEGER,
        nonce TEXT UNIQUE,
        sending_revision INTEGER
    ) WITHOUT ROWID""")
    db.execute("""INSERT INTO moderation_publications
        (event_id, guild_id, number, kind, channel_id, message_id, state, desired_revision,
         delivered_revision, nonce, sending_revision)
        SELECT (SELECT e.event_id FROM moderation_case_events e
                WHERE e.guild_id = p.guild_id AND e.number = p.number
                  AND (p.kind = 'original' OR e.event_type = p.kind)
                ORDER BY e.event_id LIMIT 1),
               p.guild_id, p.number, p.kind, p.channel_id, p.message_id, p.state, p.desired_revision,
               p.delivered_revision, p.nonce, p.sending_revision
        FROM previous_publications p""")
    db.execute("DROP TABLE previous_publications")
    db.execute("CREATE INDEX moderation_publications_state ON moderation_publications(state)")
    db.execute("CREATE INDEX moderation_publications_case ON moderation_publications(guild_id, number)")


def migrate_group_cases(db: sqlite3.Connection) -> None:
    db.execute("ALTER TABLE moderation_cases ADD COLUMN group_key TEXT")
    db.execute("ALTER TABLE moderation_operations ADD COLUMN group_key TEXT")
    db.execute("""CREATE UNIQUE INDEX moderation_case_group
                  ON moderation_cases(guild_id, group_key) WHERE group_key IS NOT NULL""")
    db.execute("""CREATE TABLE moderation_case_members (
        member_id INTEGER PRIMARY KEY,
        guild_id INTEGER NOT NULL,
        case_number INTEGER NOT NULL,
        target_id INTEGER,
        started_at REAL NOT NULL,
        original_event_id INTEGER NOT NULL REFERENCES moderation_case_events(event_id) ON DELETE CASCADE,
        lifted_event_id INTEGER REFERENCES moderation_case_events(event_id) ON DELETE CASCADE,
        FOREIGN KEY (guild_id, case_number) REFERENCES moderation_cases(guild_id, case_number) ON DELETE CASCADE,
        UNIQUE (guild_id, case_number, target_id)
    )""")
    db.execute("""CREATE INDEX moderation_group_member
                  ON moderation_case_members(guild_id, target_id, case_number DESC)""")
    db.execute("CREATE INDEX moderation_member_event ON moderation_case_members(original_event_id)")
    db.execute("CREATE INDEX moderation_member_lift ON moderation_case_members(lifted_event_id)")


@dataclass(frozen=True)
class Decision:
    guild_id: int
    request_id: str
    target_id: int
    actor_id: int | None
    action: str
    started_at: float
    reason: str | None = None
    expires_at: float | None = None
    points: int | None = None
    role_id: int | None = None
    case_number: int | None = None
    expected_revision: int | None = None
    joined_at: float | None = None
    group_key: str | None = None


class CaseConflict(Exception):
    """The operation no longer matches the state observed by its caller."""


def _queue_post(db, guild_id, number, event_id, *, kind, channel_id):
    db.execute(
        """INSERT INTO moderation_publications
           (event_id, guild_id, number, kind, channel_id, state, desired_revision)
           VALUES (?, ?, ?, ?, ?, ?, 1)""",
        (event_id, guild_id, number, kind, channel_id, "creating" if channel_id else "paused"),
    )


def queue_revision(db, guild_id, number, event_id=None):
    db.execute(
        """UPDATE moderation_publications
           SET desired_revision = CASE WHEN kind = 'original' THEN
                 (SELECT revision FROM moderation_cases WHERE guild_id = ? AND case_number = ?)
                 ELSE desired_revision + 1 END,
               state = CASE
                 WHEN state IN ('creating','sending','uncertain','paused') THEN state
                 WHEN message_id IS NULL OR channel_id IS NULL THEN 'missing'
                 ELSE 'editing' END
           WHERE guild_id = ? AND number = ?
             AND ((? IS NULL AND kind = 'original') OR event_id = ?)""",
        (guild_id, number, guild_id, number, event_id, event_id),
    )


def _reserve(db, decision):
    db.execute(
        """DELETE FROM moderation_operations WHERE guild_id = :guild_id AND request_id = :request_id
           AND state = 'failed' AND action = :action AND target_id = :target_id AND actor_id IS :actor_id""",
        asdict(decision),
    )
    inserted = db.execute(
        """INSERT INTO moderation_operations
           (guild_id, request_id, target_id, actor_id, action, started_at, reason, expires_at,
            points, role_id, case_number, expected_revision, joined_at, group_key, state)
           VALUES (:guild_id, :request_id, :target_id, :actor_id, :action, :started_at, :reason,
                   :expires_at, :points, :role_id, :case_number, :expected_revision, :joined_at, :group_key, 'pending')
           ON CONFLICT DO NOTHING""", asdict(decision),
    )
    if not inserted.rowcount:
        raise CaseConflict("duplicate")


def _new_case(db, decision):
    guild = decision.guild_id
    counter = db.execute(
        "SELECT last_number FROM moderation_case_imports WHERE guild_id = ?", (guild,),
    ).fetchone()
    if counter is None:
        raise CaseConflict("inactive")
    latest = db.execute(
        "SELECT MAX(number) FROM moderation_case_numbers WHERE guild_id = ?", (guild,),
    ).fetchone()[0]
    number = max(counter[0], latest or 0) + 1
    if decision.action in LIFTS:
        db.execute(
            "INSERT INTO moderation_case_numbers VALUES (?, ?, NULL, 'unresolved')", (guild, number),
        )
        return number
    db.execute(
        """INSERT INTO moderation_cases
           (guild_id, case_number, action, target_id, moderator_id, started_at, expires_at,
            reason, points, status, role_id, joined_at, group_key)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (guild, number, decision.action, None if decision.group_key else decision.target_id,
         decision.actor_id, decision.started_at,
         decision.expires_at, decision.reason, decision.points,
         "completed" if decision.action == "kick" else "active", decision.role_id, decision.joined_at, decision.group_key),
    )
    if decision.action == "voicemute":
        # A previous release must never unmute a newer case on the next voice join.
        db.execute(
            """UPDATE moderation_cases SET restore_pending = 0 WHERE guild_id = ? AND target_id = ?
               AND action = 'voicemute' AND status = 'lifted' AND restore_pending = 1""",
            (guild, decision.target_id),
        )
    db.execute("INSERT INTO moderation_case_numbers VALUES (?, ?, ?, 'original')", (guild, number, number))
    return number


def _change_case(db, decision):
    row = db.execute(
        """SELECT * FROM moderation_cases WHERE guild_id = ? AND case_number = ?
           AND target_id = ? AND deleted_at IS NULL AND status = 'active'""",
        (decision.guild_id, decision.case_number, decision.target_id),
    ).fetchone()
    if not row or row["revision"] != decision.expected_revision:
        raise CaseConflict("changed")
    scope = "ban" if row["action"] in BAN_SCOPE else row["action"]
    key = decision.guild_id, decision.case_number
    if decision.action in LIFTS and LIFTS[decision.action] == scope:
        db.execute(
            """UPDATE moderation_cases SET status = 'lifted', ended_at = ?, revision = revision + 1,
                      restore_pending = (action = 'voicemute')
               WHERE guild_id = ? AND case_number = ?""", (decision.started_at, *key),
        )
    elif decision.action == "duration" and scope in ("ban", "smute", "voicemute", "timeout"):
        db.execute(
            """UPDATE moderation_cases SET expires_at = ?, restore_pending = 0, revision = revision + 1,
                   joined_at = COALESCE(?, joined_at)
               WHERE guild_id = ? AND case_number = ?""", (decision.expires_at, decision.joined_at, *key),
        )
    else:
        raise CaseConflict("changed")
    return row["expires_at"]


# Allow for the title, moderator, points and repeated field labels in a 6,000-character post
GROUP_TEXT_BUDGET = 6000 - 512
MENTION_SPACE = len("<@9223372036854775807> ")


def _members_per_post(reason):
    return max(1, (GROUP_TEXT_BUDGET - len(reason or "")) // MENTION_SPACE)


def _event(db, decision, number, channel_id, *, kind, target_id, previous=None):
    event = db.execute(
        """INSERT INTO moderation_case_events
           (guild_id, number, event_type, occurred_at, target_id, actor_id, reason,
            expires_at, previous_expiry)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (decision.guild_id, number, decision.action, decision.started_at, target_id,
         decision.actor_id, decision.reason, decision.expires_at, previous),
    )
    _queue_post(db, decision.guild_id, number, event.lastrowid, kind=kind, channel_id=channel_id)
    return event.lastrowid


def _complete(db, decision, number, event_id):
    result = db.execute(
        """UPDATE moderation_operations SET state = 'done', case_number = ?, event_id = ?
           WHERE guild_id = ? AND request_id = ? AND state = 'pending' AND target_id = ?""",
        (number, event_id, decision.guild_id, decision.request_id, decision.target_id),
    )
    if not result.rowcount:
        raise CaseConflict("changed")


def _add_members(db, decisions, number, event_id):
    for decision in decisions:
        db.execute(
            """INSERT INTO moderation_case_members
               (guild_id, case_number, target_id, started_at, original_event_id) VALUES (?, ?, ?, ?, ?)""",
            (decision.guild_id, number, decision.target_id, decision.started_at, event_id),
        )
        _complete(db, decision, number, event_id)


def _group_ban(db, decision, channel_id):
    """Attach each confirmed result immediately, even when Discord confirms it after a restart."""
    guild = decision.guild_id
    case = db.execute(
        "SELECT case_number, deleted_at FROM moderation_cases WHERE guild_id = ? AND group_key = ?",
        (guild, decision.group_key),
    ).fetchone()
    if not case:
        number = _new_case(db, decision)
        event_id = _event(db, decision, number, channel_id, kind="original", target_id=None)
    else:
        if case["deleted_at"] is not None:
            raise CaseConflict("deleted")
        number = case["case_number"]
        db.execute(
            """UPDATE moderation_cases SET revision = revision + 1, status = 'active', ended_at = NULL
               WHERE guild_id = ? AND case_number = ?""", (guild, number),
        )
        # Never change an issued post. A late confirmation gets a linked entry.
        pending = db.execute(
            """SELECT event_id FROM moderation_publications p
               WHERE guild_id = ? AND number = ? AND channel_id IS ?
                 AND kind IN ('original','ban') AND state IN ('creating','paused') AND message_id IS NULL
                 AND (SELECT COUNT(*) FROM moderation_case_members WHERE original_event_id = p.event_id) < ?
               ORDER BY event_id DESC LIMIT 1""", (guild, number, channel_id, _members_per_post(decision.reason)),
        ).fetchone()
        if pending:
            event_id = pending["event_id"]
            db.execute("UPDATE moderation_publications SET desired_revision = desired_revision + 1 WHERE event_id = ?",
                       (event_id,))
        else:
            event_id = _event(db, decision, number, channel_id, kind="ban", target_id=None)
    _add_members(db, [decision], number, event_id)
    return number


def _lift_members(db, decisions, channel_id):
    first = decisions[0]
    key = first.guild_id, first.case_number
    case = db.execute(
        """SELECT action, revision FROM moderation_cases WHERE guild_id = ? AND case_number = ?
           AND group_key IS NOT NULL AND status = 'active' AND deleted_at IS NULL""", key,
    ).fetchone()
    if not case or LIFTS[first.action] != case["action"]:
        raise CaseConflict("inactive")
    # Independent unbans may finish out of order. The member row guards each reversal.
    if first.action == "unwarned" and first.expected_revision != case["revision"]:
        raise CaseConflict("changed")
    size = _members_per_post(first.reason)
    for start in range(0, len(decisions), size):
        page = decisions[start:start + size]
        target = first.target_id if len(decisions) == 1 else None
        event_id = _event(db, first, first.case_number, channel_id, kind=first.action, target_id=target)
        for decision in page:
            changed = db.execute(
                """UPDATE moderation_case_members SET lifted_event_id = ?
                   WHERE guild_id = ? AND case_number = ? AND target_id = ? AND lifted_event_id IS NULL""",
                (event_id, *key, decision.target_id),
            )
            if not changed.rowcount:
                raise CaseConflict("already lifted")
            _complete(db, decision, first.case_number, event_id)
    active = db.execute(
        """SELECT 1 FROM moderation_case_members WHERE guild_id = ? AND case_number = ?
           AND lifted_event_id IS NULL AND target_id IS NOT NULL LIMIT 1""", key,
    ).fetchone()
    db.execute(
        """UPDATE moderation_cases SET revision = revision + 1, status = ?, ended_at = ?
           WHERE guild_id = ? AND case_number = ?""",
        ("active" if active else "lifted", None if active else first.started_at, *key),
    )


class CaseLedger:
    def __init__(self, database: SQLiteConnectionManager, insert_observation):
        self.database = database
        self._insert_observation = insert_observation

    def guilds(self):
        with self.database.connection() as db:
            return {r[0] for r in db.execute("SELECT guild_id FROM moderation_case_imports")}

    def active(self, guild_id, action, target_id=None):
        actions = BAN_SCOPE if action in BAN_SCOPE else (action,)
        params = [guild_id, *actions]
        condition = ""
        if target_id is not None:
            condition = "AND c.target_id = ?"
            params.append(target_id)
        with self.database.connection() as db:
            rows = [dict(row) for row in db.execute(
                f"""SELECT c.*, (SELECT last_known_username FROM moderation_case_events e
                                    WHERE e.guild_id = c.guild_id AND e.number = c.case_number
                                    ORDER BY e.event_id LIMIT 1) AS last_known_username
                    FROM moderation_cases c WHERE guild_id = ? AND group_key IS NULL
                    AND action IN ({','.join('?' for _ in actions)}) {condition}
                    AND deleted_at IS NULL AND status = 'active'
                    ORDER BY expires_at IS NULL, expires_at, case_number""", params,
            )]

            if action in ("warning", *BAN_SCOPE):
                member_filter = "AND m.target_id = ?" if target_id is not None else ""
                for row in db.execute(
                    f"""SELECT c.*, m.target_id AS subject, m.started_at AS issued
                        FROM moderation_case_members m JOIN moderation_cases c USING (guild_id, case_number)
                        WHERE m.guild_id = ? AND c.action IN ({','.join('?' for _ in actions)}) {member_filter}
                          AND m.lifted_event_id IS NULL AND m.target_id IS NOT NULL AND c.deleted_at IS NULL
                        ORDER BY c.case_number""", params,
                ):
                    rows.append(dict(row, target_id=row["subject"], started_at=row["issued"], last_known_username=None))
                rows.sort(key=lambda row: (row["expires_at"] is None, row["expires_at"], row["case_number"]))
            return rows

    def active_role_ids(self, guild_id, target_id):
        with self.database.connection() as db:
            return dict(db.execute(
                """SELECT action, role_id FROM moderation_cases
                   WHERE guild_id = ? AND target_id = ? AND status = 'active'
                     AND deleted_at IS NULL AND role_id IS NOT NULL""", (guild_id, target_id),
            ))

    def pending_operations(self, guild_id, target_id=None):
        with self.database.connection() as db:
            return [Decision(**{key: row[key] for key in Decision.__dataclass_fields__})
                    for row in db.execute(
                        """SELECT * FROM moderation_operations WHERE guild_id = ?
                           AND state = 'pending' AND target_id IS NOT NULL
                           AND (? IS NULL OR target_id = ?) ORDER BY started_at""", (guild_id, target_id, target_id),
                    )]

    def confirm_bans(self, guild_id, ids):
        """Activate only a unique outstanding permanent ban confirmed by a complete guild snapshot."""
        with self.database.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                """SELECT c.target_id, MAX(c.case_number) AS number
                   FROM moderation_cases c
                   WHERE c.guild_id = ? AND c.action IN ('ban','hackban') AND c.status = 'unknown'
                     AND c.deleted_at IS NULL AND c.expires_at IS NULL
                     AND NOT EXISTS (SELECT 1 FROM moderation_case_events e
                         WHERE e.guild_id = c.guild_id AND e.target_id = c.target_id
                           AND e.event_type = 'unban' AND e.occurred_at >= c.started_at)
                   GROUP BY c.target_id HAVING COUNT(*) = 1""", (guild_id,),
            ).fetchall()
            db.executemany(
                """UPDATE moderation_cases SET status = 'active', revision = revision + 1
                   WHERE guild_id = ? AND case_number = ?
                     AND NOT EXISTS (SELECT 1 FROM moderation_cases other
                         WHERE other.guild_id = ? AND other.target_id = ? AND other.status = 'active'
                           AND other.action IN ('ban','tempban','hackban'))
                     AND NOT EXISTS (SELECT 1 FROM moderation_case_members m JOIN moderation_cases c
                           USING (guild_id, case_number) WHERE m.guild_id = ? AND m.target_id = ?
                           AND c.action = 'ban' AND m.lifted_event_id IS NULL AND c.deleted_at IS NULL)""",
                ((guild_id, r["number"], guild_id, r["target_id"], guild_id, r["target_id"])
                 for r in rows if r["target_id"] in ids),
            )

            db.execute(
                """UPDATE moderation_publications AS p SET desired_revision = (
                       SELECT c.revision FROM moderation_cases c
                       WHERE c.guild_id = p.guild_id AND c.case_number = p.number)
                   WHERE p.guild_id = ? AND p.kind = 'original'
                     AND p.state IN ('creating','editing','sending','uncertain')
                     AND EXISTS (SELECT 1 FROM moderation_cases c WHERE c.guild_id = p.guild_id
                                 AND c.case_number = p.number AND c.status = 'active'
                                 AND c.revision > p.desired_revision AND c.action IN ('ban','hackban'))""",
                (guild_id,),
            )

    def operation(self, guild_id, request_id):
        with self.database.connection() as db:
            return db.execute(
                "SELECT * FROM moderation_operations WHERE guild_id = ? AND request_id = ?",
                (guild_id, request_id),
            ).fetchone()

    def begin(self, decision):
        with self.database.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            _reserve(db, decision)

    def link_existing_ban(self, decision, case):
        """Keep a confirmed automatic request idempotent even after the ban is lifted."""
        with self.database.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            _reserve(db, decision)
            linked = db.execute(
                """UPDATE moderation_operations SET state = 'done', case_number = ?
                   WHERE guild_id = ? AND request_id = ? AND EXISTS (
                       SELECT 1 FROM moderation_cases c WHERE c.guild_id = moderation_operations.guild_id
                         AND c.case_number = ? AND (c.target_id = moderation_operations.target_id OR EXISTS (
                             SELECT 1 FROM moderation_case_members m
                             WHERE m.guild_id = c.guild_id AND m.case_number = c.case_number
                               AND m.target_id = moderation_operations.target_id AND m.lifted_event_id IS NULL))
                         AND c.revision = ? AND c.status = 'active' AND c.deleted_at IS NULL
                         AND c.action IN ('ban','hackban','tempban') AND c.expires_at IS NULL)""",
                (case["case_number"], decision.guild_id, decision.request_id, case["case_number"], case["revision"]),
            )
            if not linked.rowcount:
                raise CaseConflict("changed")
            return case["case_number"]

    def rejected(self, decision):
        with self.database.transaction() as db:
            db.execute(
                """UPDATE moderation_operations SET state = 'failed'
                   WHERE guild_id = ? AND request_id = ? AND state = 'pending'""",
                (decision.guild_id, decision.request_id),
            )

    def apply_warnings(self, decisions, channel_id):
        """Reserve all recipients, their events and publication receipts in one transaction."""
        with self.database.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            first = decisions[0]
            if first.action == "unwarned":
                for decision in decisions:
                    _reserve(db, decision)
                _lift_members(db, decisions, channel_id)
                return first.case_number, len(decisions)

            fresh = []
            for decision in decisions:
                existing = db.execute(
                    "SELECT state, target_id FROM moderation_operations WHERE guild_id = ? AND request_id = ?",
                    (decision.guild_id, decision.request_id),
                ).fetchone()
                if existing and existing["state"] == "done" and existing["target_id"] == decision.target_id:
                    continue
                _reserve(db, decision)
                fresh.append(decision)
            if not fresh:
                return None, 0
            if db.execute(
                "SELECT 1 FROM moderation_cases WHERE guild_id = ? AND group_key = ?",
                (first.guild_id, first.group_key),
            ).fetchone():
                raise CaseConflict("changed")
            number = _new_case(db, fresh[0])
            size = _members_per_post(first.reason)
            for start in range(0, len(fresh), size):
                page = fresh[start:start + size]
                kind = "original" if not start else "warning"
                event_id = _event(db, page[0], number, channel_id, kind=kind, target_id=None)
                _add_members(db, page, number, event_id)
            return number, len(fresh)

    def apply(self, decision: Decision, channel_id, bot_id, *, reserved=False) -> int:
        with self.database.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            if not reserved:
                _reserve(db, decision)
            number = decision.case_number
            if decision.group_key and decision.action == "ban":
                number = _group_ban(db, decision, channel_id)
            elif decision.action == "unban" and number is not None and db.execute(
                "SELECT 1 FROM moderation_cases WHERE guild_id = ? AND case_number = ? AND group_key IS NOT NULL",
                (decision.guild_id, number),
            ).fetchone():
                _lift_members(db, [decision], channel_id)
            else:
                previous = None
                if number is not None or decision.action == "duration":
                    previous = _change_case(db, decision)
                else:
                    number = _new_case(db, decision)
                kind = decision.action if decision.action in LIFTS or decision.action == "duration" else "original"
                event_id = _event(db, decision, number, channel_id, kind=kind,
                                  target_id=decision.target_id, previous=previous)
                _complete(db, decision, number, event_id)
            if decision.action in BAN_ACTIONS or decision.action == "unban":
                self._record_ban(db, decision, number, bot_id)
            return number

    def _record_ban(self, db, decision, number, bot_id):
        actor = decision.actor_id
        automated = actor == bot_id
        occurred = datetime.fromtimestamp(decision.started_at, timezone.utc)
        expiry = datetime.fromtimestamp(decision.expires_at, timezone.utc) if decision.expires_at else None
        source_key = f"lift:{number}" if decision.action == "unban" else str(number)
        member = db.execute(
            """SELECT member_id FROM moderation_case_members
               WHERE guild_id = ? AND case_number = ? AND target_id = ?""",
            (decision.guild_id, number, decision.target_id),
        ).fetchone()
        if member:
            source_key += f":member:{member['member_id']}"
        self._insert_observation(db, StoredObservation(
            guild_id=decision.guild_id, source_kind="nhmoderation", source_key=source_key,
            action_hint=decision.action, target_user_id=decision.target_id,
            executor_user_id=actor, credited_moderator_hint=None if automated else actor,
            attribution_hint="automation" if automated else "human_direct" if actor else None,
            occurred_at=occurred, observed_at=datetime.now(timezone.utc), expiry_at=expiry, reason=decision.reason,
        ))

    def attribute(self, operation, actor_id, reason, occurred_at):
        """Fill only unknown authors and preserve reasons corrected since the event."""
        with self.database.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute(
                """UPDATE moderation_case_events SET actor_id = ?, reason = COALESCE(reason, ?), occurred_at = ?
                   WHERE event_id = ? AND actor_id IS NULL AND target_id IS NOT NULL""",
                (actor_id, reason, occurred_at, operation["event_id"]),
            )
            if not changed.rowcount:
                return
            key = operation["guild_id"], operation["case_number"]
            db.execute(
                """UPDATE moderation_operations SET actor_id = ?, reason = COALESCE(reason, ?)
                   WHERE guild_id = ? AND request_id = ?""",
                (actor_id, reason, operation["guild_id"], operation["request_id"]),
            )
            if operation["action"] in LIFTS or operation["action"] == "duration":
                if not db.execute(
                    "SELECT 1 FROM moderation_cases WHERE guild_id = ? AND case_number = ? AND deleted_at IS NOT NULL",
                    key,
                ).fetchone():
                    queue_revision(db, *key, operation["event_id"])
                return
            db.execute(
                """UPDATE moderation_cases SET moderator_id = ?, reason = COALESCE(reason, ?),
                   started_at = ?, revision = revision + 1
                   WHERE guild_id = ? AND case_number = ? AND deleted_at IS NULL AND moderator_id IS NULL""",
                (actor_id, reason, occurred_at, *key),
            )
            if db.execute(
                "SELECT 1 FROM moderation_cases WHERE guild_id = ? AND case_number = ? AND deleted_at IS NULL", key
            ).fetchone():
                queue_revision(db, *key)
            if operation["action"] in BAN_SCOPE:
                db.execute("UPDATE moderation_sync_state SET projection_checkpoint = 0 WHERE guild_id = ?", (key[0],))
                db.execute(
                    """UPDATE moderation_observations SET executor_user_id = ?, credited_moderator_hint = ?,
                       attribution_hint = 'human_direct', reason = COALESCE(reason, ?)
                       WHERE guild_id = ? AND source_kind = 'nhmoderation' AND source_key = ?""",
                    (actor_id, actor_id, reason, key[0], str(key[1])),
                )

    def pending_voice_releases(self, guild_id, target_id=None):
        """A lifted voice mute may still need to restore speech when the member reconnects."""
        query = """SELECT target_id, case_number FROM moderation_cases WHERE guild_id = ?
                   AND action = 'voicemute' AND status = 'lifted' AND restore_pending = 1
                   AND target_id IS NOT NULL"""
        params = [guild_id]
        if target_id is not None:
            query += " AND target_id = ?"
            params.append(target_id)
        with self.database.connection() as db:
            return dict(db.execute(query, params))

    def finish_voice_release(self, guild_id, target_id, number):
        with self.database.transaction() as db:
            db.execute(
                """UPDATE moderation_cases SET restore_pending = 0 WHERE guild_id = ?
                   AND target_id = ? AND case_number = ? AND action = 'voicemute' AND status = 'lifted'""",
                (guild_id, target_id, number),
            )

    def member_presence(
        self, guild_id, target_id, joined, now, *, joined_at=None, role_ids=(), mute_role_id=None, channel_id=None,
    ):
        with self.database.transaction() as db:
            member = guild_id, target_id
            active = """FROM moderation_cases WHERE guild_id = ? AND target_id = ? AND status = 'active'
                        AND action IN ('smute', 'voiceban', 'voicemute') AND deleted_at IS NULL"""
            voice_mute = None
            sticky = False
            for row in db.execute(f"SELECT action, role_id, expires_at {active}", member):
                if row["action"] != "voicemute":
                    sticky = True
                elif joined and (row["expires_at"] is None or row["expires_at"] > now):
                    voice_mute = row["role_id"]
            if not sticky:
                return False, voice_mute
            active += " AND action != 'voicemute'"
            # Recheck under the write lock in case the sanction changed during the initial lookup
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                f"SELECT case_number, action, role_id, departed_at, started_at, joined_at, restore_pending {active}",
                member,
            ).fetchall()
            queued = False
            for row in rows:
                key = guild_id, row["case_number"]
                if not joined:
                    db.execute(
                        "UPDATE moderation_cases SET departed_at = ?, restore_pending = 0 WHERE guild_id = ? AND case_number = ?",
                        (now, *key),
                    )
                    continue
                if joined_at and row["joined_at"] and joined_at < row["joined_at"]:
                    continue
                if row["departed_at"] is not None or (
                    joined_at is not None and joined_at > (row["joined_at"] or row["started_at"])
                ):
                    db.execute(
                        """UPDATE moderation_cases SET departed_at = NULL, restore_pending = 1,
                               pre_rejoin_expiry = COALESCE(expires_at, pre_rejoin_expiry),
                               expires_at = NULL, joined_at = ?, revision = revision + 1
                           WHERE guild_id = ? AND case_number = ?""", (joined_at, *key),
                    )
                elif not row["restore_pending"]:
                    continue
                role_id = row["role_id"]
                if role_id is None and row["action"] == "smute":
                    # Red can import an active server mute without a recorded role.
                    role_id = mute_role_id
                if role_id is None or role_id not in role_ids:
                    continue
                kind = "rejoined" if row["action"] == "smute" else "voice_restored"
                event = db.execute(
                    """INSERT INTO moderation_case_events (guild_id, number, event_type, occurred_at, target_id)
                       VALUES (?, ?, ?, ?, ?)""", (*key, kind, joined_at or now, target_id),
                )
                _queue_post(db, *key, event.lastrowid, kind=kind, channel_id=channel_id)
                queued = True
                db.execute(
                    "UPDATE moderation_cases SET restore_pending = 0, role_id = ? WHERE guild_id = ? AND case_number = ?",
                    (role_id, *key),
                )
            return queued, voice_mute

    def recover_posts(self):
        with self.database.transaction() as db:
            db.execute("UPDATE moderation_publications SET state = 'uncertain' WHERE state = 'sending'")

    def claim_post(self, post, nonce):
        with self.database.transaction() as db:
            return bool(db.execute(
                """UPDATE moderation_publications SET state = 'sending', nonce = :nonce,
                       sending_revision = desired_revision
                   WHERE event_id = :event_id AND guild_id = :guild_id AND channel_id = :channel_id
                     AND desired_revision = :desired_revision AND state = 'creating'""",
                dict(post, nonce=nonce),
            ).rowcount)

    def post_result(self, guild_id, channel_id, nonce, message_id=None, *, failure=None):
        with self.database.transaction() as db:
            if failure:
                db.execute(
                    """UPDATE moderation_publications SET state = ?
                       WHERE guild_id = ? AND channel_id = ? AND nonce = ? AND state = 'sending'""",
                    (failure, guild_id, channel_id, nonce),
                )
                return False
            # A late receipt can follow deletion, another revision, or the loss of the HTTP response
            return bool(db.execute(
                """UPDATE moderation_publications SET message_id = ?, delivered_revision = sending_revision,
                       state = CASE
                           WHEN EXISTS (SELECT 1 FROM moderation_cases c
                               WHERE c.guild_id = moderation_publications.guild_id
                                 AND c.case_number = moderation_publications.number AND c.deleted_at IS NOT NULL)
                               THEN 'removing'
                           WHEN desired_revision != sending_revision THEN 'editing'
                           ELSE 'updated' END
                   WHERE guild_id = ? AND channel_id = ? AND nonce = ? AND message_id IS NULL""",
                (message_id, guild_id, channel_id, nonce),
            ).rowcount)

    def due(self, now=None):
        with self.database.connection() as db:
            return [dict(row) for row in db.execute(
                """SELECT * FROM moderation_cases WHERE status = 'active' AND deleted_at IS NULL
                   AND expires_at <= ? AND departed_at IS NULL
                   AND action IN ('smute', 'voicemute', 'ban', 'tempban', 'hackban', 'timeout')
                   ORDER BY expires_at""", (time() if now is None else now,),
            )]
