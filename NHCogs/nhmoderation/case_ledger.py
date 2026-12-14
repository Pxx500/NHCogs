"""Atomic changes to sanctions, their ordered events and pending Discord posts."""

from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from time import time

from ..storage import SQLiteConnectionManager
from .models import StoredObservation
from .projection import BAN_ACTIONS

LIFTS = {"unwarned": "warning", "sunmute": "smute", "voiceunban": "voiceban", "unban": "ban",
         "untimeout": "timeout"}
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
            points, role_id, case_number, expected_revision, joined_at, state)
           VALUES (:guild_id, :request_id, :target_id, :actor_id, :action, :started_at, :reason,
                   :expires_at, :points, :role_id, :case_number, :expected_revision, :joined_at, 'pending')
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
            reason, points, status, role_id, joined_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (guild, number, decision.action, decision.target_id, decision.actor_id, decision.started_at,
         decision.expires_at, decision.reason, decision.points,
         "completed" if decision.action == "kick" else "active", decision.role_id, decision.joined_at),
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
            """UPDATE moderation_cases SET status = 'lifted', ended_at = ?, revision = revision + 1
               WHERE guild_id = ? AND case_number = ?""", (decision.started_at, *key),
        )
    elif decision.action == "duration" and scope in ("ban", "smute", "timeout"):
        db.execute(
            """UPDATE moderation_cases SET expires_at = ?, restore_pending = 0, revision = revision + 1,
                   joined_at = COALESCE(?, joined_at)
               WHERE guild_id = ? AND case_number = ?""", (decision.expires_at, decision.joined_at, *key),
        )
    else:
        raise CaseConflict("changed")
    return row["expires_at"]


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
            condition = "AND target_id = ?"
            params.append(target_id)
        with self.database.connection() as db:
            return [dict(row) for row in db.execute(
                f"""SELECT c.*, (SELECT last_known_username FROM moderation_case_events e
                                    WHERE e.guild_id = c.guild_id AND e.number = c.case_number
                                    ORDER BY e.event_id LIMIT 1) AS last_known_username
                    FROM moderation_cases c WHERE guild_id = ?
                    AND action IN ({','.join('?' for _ in actions)}) {condition}
                    AND deleted_at IS NULL AND status = 'active'
                    ORDER BY expires_at IS NULL, expires_at, case_number""", params,
            )]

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
                           AND other.action IN ('ban','tempban','hackban'))""",
                ((guild_id, r["number"], guild_id, r["target_id"]) for r in rows if r["target_id"] in ids),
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
                         AND c.case_number = ? AND c.target_id = moderation_operations.target_id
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

    def apply(self, decision: Decision, channel_id, bot_id, *, reserved=False) -> int:
        with self.database.transaction() as db:
            db.execute("BEGIN IMMEDIATE")
            if not reserved:
                _reserve(db, decision)
            number = decision.case_number
            previous = None
            if number is not None or decision.action == "duration":
                previous = _change_case(db, decision)
            else:
                number = _new_case(db, decision)
            event = db.execute(
                """INSERT INTO moderation_case_events
                   (guild_id, number, event_type, occurred_at, target_id, actor_id, reason,
                    expires_at, previous_expiry)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (decision.guild_id, number, decision.action, decision.started_at, decision.target_id,
                 decision.actor_id, decision.reason, decision.expires_at, previous),
            )
            kind = decision.action if decision.action in LIFTS or decision.action == "duration" else "original"
            _queue_post(db, decision.guild_id, number, event.lastrowid, kind=kind, channel_id=channel_id)
            result = db.execute(
                """UPDATE moderation_operations SET state = 'done', case_number = ?, event_id = ?
                   WHERE guild_id = ? AND request_id = ? AND state = 'pending' AND target_id = ?""",
                (number, event.lastrowid, decision.guild_id, decision.request_id, decision.target_id),
            )
            if not result.rowcount:
                raise CaseConflict("changed")
            if decision.action in BAN_ACTIONS or decision.action == "unban":
                self._record_ban(db, decision, number, bot_id)
            return number

    def _record_ban(self, db, decision, number, bot_id):
        actor = decision.actor_id
        automated = actor == bot_id
        occurred = datetime.fromtimestamp(decision.started_at, timezone.utc)
        expiry = datetime.fromtimestamp(decision.expires_at, timezone.utc) if decision.expires_at else None
        self._insert_observation(db, StoredObservation(
            guild_id=decision.guild_id, source_kind="nhmoderation",
            source_key=f"lift:{number}" if decision.action == "unban" else str(number),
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

    def member_presence(
        self, guild_id, target_id, joined, now, *, joined_at=None, role_ids=(), mute_role_id=None, channel_id=None,
    ):
        with self.database.transaction() as db:
            member = guild_id, target_id
            active = """FROM moderation_cases WHERE guild_id = ? AND target_id = ? AND status = 'active'
                        AND action IN ('smute', 'voiceban') AND deleted_at IS NULL"""
            if not db.execute(f"SELECT 1 {active} LIMIT 1", member).fetchone():
                return False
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
            return queued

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
                   AND action IN ('smute', 'ban', 'tempban', 'hackban', 'timeout')
                   ORDER BY expires_at""", (time() if now is None else now,),
            )]
