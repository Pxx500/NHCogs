"""Private Reports records in the shared moderation database."""

from __future__ import annotations

import math
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from uuid import uuid4

from ..storage import SQLiteConnectionManager, finish_thread

# Discord message IDs are positive. Zero records a terminal mirror failure.
MIRROR_UNDELIVERABLE = 0
THREAD_TEXT_LIMIT = 4000
LIMITS = ((60, 1), (3600, 2), (86400, 4))


@dataclass(frozen=True)
class ReportEligibility:
    state: str
    number: int | None = None
    retry_at: float | None = None


def migrate_reports(connection: sqlite3.Connection) -> None:
    schema = """
        CREATE TABLE report_numbers (
            guild_id INTEGER PRIMARY KEY,
            next_number INTEGER NOT NULL
        );
        CREATE TABLE reports (
            guild_id INTEGER NOT NULL,
            number INTEGER NOT NULL,
            reporter_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            summary_id INTEGER,
            summary_marker TEXT NOT NULL,
            summary_started_at REAL,
            thread_id INTEGER,
            state TEXT NOT NULL CHECK(state IN ('pending', 'open', 'closed')),
            created_at REAL NOT NULL,
            accepted_at REAL,
            closed_at REAL,
            close_projected INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (guild_id, number),
            UNIQUE (guild_id, summary_id)
        );
        CREATE UNIQUE INDEX reports_one_open
            ON reports(guild_id, reporter_id) WHERE state IN ('pending', 'open');
        CREATE INDEX reports_intake_history ON reports(guild_id, reporter_id, accepted_at DESC);
        CREATE INDEX reports_reporter_open ON reports(reporter_id, guild_id) WHERE state IN ('open', 'pending');
        CREATE TABLE report_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            report_number INTEGER NOT NULL,
            kind TEXT NOT NULL,
            actor_id INTEGER,
            sender TEXT,
            content TEXT NOT NULL,
            created_at REAL NOT NULL,
            sent_at REAL,
            dm_message_id INTEGER UNIQUE,
            delivery TEXT NOT NULL,
            mirror_id INTEGER,
            mirror_started_at REAL,
            FOREIGN KEY (guild_id, report_number)
                REFERENCES reports(guild_id, number) ON DELETE CASCADE
        );
        CREATE INDEX report_messages_conversation ON report_messages(guild_id, report_number, id);
        CREATE TABLE report_message_files (
            message_id INTEGER NOT NULL REFERENCES report_messages(id) ON DELETE CASCADE,
            position INTEGER NOT NULL,
            filename TEXT NOT NULL,
            content BLOB NOT NULL,
            PRIMARY KEY (message_id, position)
        );
        CREATE TABLE report_block_events (
            id INTEGER PRIMARY KEY,
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            moderator_id INTEGER,
            action TEXT NOT NULL CHECK(action IN ('block', 'unblock')),
            created_at REAL NOT NULL,
            reason TEXT
        );
        CREATE INDEX report_block_history ON report_block_events(guild_id, user_id, id DESC);
    """
    for statement in schema.split(";"):
        if statement.strip():
            connection.execute(statement)


class ReportStore:
    def __init__(self, database: SQLiteConnectionManager):
        self.database = database

    async def io(self, operation, *args, **kwargs):
        return await finish_thread(partial(operation, **kwargs), *args)

    @contextmanager
    def write(self):
        with self.database.transaction() as con:
            con.execute("BEGIN IMMEDIATE")
            yield con

    @staticmethod
    def _eligibility(con, guild_id, reporter_id, now):
        match = (guild_id, reporter_id)
        row = con.execute(
            "SELECT number, state FROM reports WHERE guild_id=? AND reporter_id=? AND state IN ('pending', 'open')",
            match,
        ).fetchone()
        if row:
            return ReportEligibility(row["state"], number=row["number"])
        row = con.execute(
            "SELECT action FROM report_block_events WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 1",
            match,
        ).fetchone()
        if row and row["action"] == "block":
            return ReportEligibility("blocked")
        times = tuple(
            row[0]
            for row in con.execute(
                """SELECT accepted_at FROM reports WHERE guild_id=? AND reporter_id=? AND accepted_at>?
                    ORDER BY accepted_at DESC LIMIT 4""",
                (*match, now - 86400),
            )
        )
        retry_at = max(
            (times[count - 1] + window for window, count in LIMITS if len(times) >= count),
            default=0,
        )
        if retry_at > now:
            return ReportEligibility("limited", retry_at=retry_at)
        return ReportEligibility("ready")

    def eligibility(self, guild_id, reporter_id, now):
        with self.database.connection() as con:
            return self._eligibility(con, guild_id, reporter_id, now)

    def active_guilds(self, reporter_id):
        with self.database.connection() as con:
            return {
                row[0]
                for row in con.execute(
                    "SELECT guild_id FROM reports WHERE reporter_id=? AND state IN ('open', 'pending')",
                    (reporter_id,),
                )
            }

    def reserve(self, guild_id, reporter_id, channel_id, now):
        with self.write() as con:
            result = self._eligibility(con, guild_id, reporter_id, now)
            if result.state != "ready":
                return result
            row = con.execute(
                "SELECT next_number FROM report_numbers WHERE guild_id=?", (guild_id,)
            ).fetchone()
            number = row[0] if row else 1
            con.execute(
                """INSERT INTO report_numbers(guild_id, next_number) VALUES (?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET next_number=excluded.next_number""",
                (guild_id, number + 1),
            )
            con.execute(
                """INSERT INTO reports(guild_id, number, reporter_id, channel_id, created_at, summary_marker, state)
                    VALUES (?, ?, ?, ?, ?, ?, 'pending')""",
                (guild_id, number, reporter_id, channel_id, now, uuid4().hex[:20]),
            )
            return ReportEligibility("reserved", number)

    def report(self, guild_id, number):
        with self.database.connection() as con:
            return con.execute(
                "SELECT * FROM reports WHERE guild_id=? AND number=?", (guild_id, number)
            ).fetchone()

    def start_summary(self, guild_id, number, now):
        with self.write() as con:
            con.execute(
                "UPDATE reports SET summary_started_at=? WHERE guild_id=? AND number=? AND state='pending'",
                (now, guild_id, number),
            )

    def update_destination(self, guild_id, number, summary_id, thread_id=None):
        with self.write() as con:
            con.execute(
                "UPDATE reports SET summary_id=?, thread_id=? WHERE guild_id=? AND number=? AND state='pending'",
                (summary_id, thread_id, guild_id, number),
            )

    @staticmethod
    def _active_reservation(con, guild_id, number):
        return (
            con.execute(
                """SELECT 1 FROM reports r WHERE guild_id=? AND number=? AND state='pending'
                AND COALESCE((
                    SELECT action FROM report_block_events WHERE guild_id=r.guild_id AND user_id=r.reporter_id
                    ORDER BY id DESC LIMIT 1
                ), 'unblock')='unblock'""",
                (guild_id, number),
            ).fetchone()
            is not None
        )

    def reservation_active(self, guild_id, number):
        with self.database.connection() as con:
            return self._active_reservation(con, guild_id, number)

    def accept(self, guild_id, number, now):
        with self.write() as con:
            if not self._active_reservation(con, guild_id, number):
                return False
            con.execute(
                "UPDATE reports SET state='open', accepted_at=? WHERE guild_id=? AND number=?",
                (now, guild_id, number),
            )
            return True

    def abandon(self, guild_id, number):
        with self.write() as con:
            removed = con.execute(
                "DELETE FROM reports WHERE guild_id=? AND number=? AND state='pending'",
                (guild_id, number),
            )
            if removed.rowcount:
                con.execute(
                    "UPDATE report_numbers SET next_number=? WHERE guild_id=? AND next_number=?",
                    (number, guild_id, number + 1),
                )

    def interrupted(self):
        with self.write() as con:
            con.execute("UPDATE report_messages SET delivery='uncertain' WHERE delivery='sending'")
            return list(
                con.execute("SELECT * FROM reports WHERE state='pending' ORDER BY number DESC")
            )

    def close(self, key, actor_id, now, *, outgoing, note):
        with self.write() as con:
            result = con.execute(
                """UPDATE reports SET state='closed', closed_at=?
                    WHERE guild_id=? AND number=? AND state='open'""",
                (now, *key),
            )
            if not result.rowcount:
                return None
            if note:
                self._add(con, key, "note", actor_id, content=note, now=now, delivery="internal")
            return self._add(
                con, key, "close", actor_id, content=outgoing, now=now, delivery="sending"
            )

    def close_projected(self, guild_id, number):
        with self.write() as con:
            con.execute(
                "UPDATE reports SET close_projected=1 WHERE guild_id=? AND number=?",
                (guild_id, number),
            )

    def closures(self):
        with self.database.connection() as con:
            return list(
                con.execute(
                    "SELECT * FROM reports WHERE state='closed' AND close_projected=0 ORDER BY closed_at"
                )
            )

    @staticmethod
    def _add(con, key, kind, actor_id, *, content, now, delivery, sender=None, mirror_id=None):
        return con.execute(
            """INSERT INTO report_messages(
                guild_id, report_number, kind, actor_id, sender, content, created_at, delivery, mirror_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (*key, kind, actor_id, sender, content, now, delivery, mirror_id),
        ).lastrowid

    def add_moderator_reply(self, key, actor_id, sender, content, *, now):
        with self.write() as con:
            row = con.execute(
                "SELECT state FROM reports WHERE guild_id=? AND number=?", key
            ).fetchone()
            if not row or row["state"] != "open":
                return None
            return self._add(
                con,
                key,
                "moderator",
                actor_id,
                content=content,
                now=now,
                delivery="sending",
                sender=sender,
            )

    def add_reporter_messages(
        self,
        report,
        parts,
        now,
        *,
        intake=False,
        subject="",
        accounts=(),
    ):
        with self.write() as con:
            guild_id, number = report["guild_id"], report["number"]
            row = con.execute(
                "SELECT state FROM reports WHERE guild_id=? AND number=?", (guild_id, number)
            ).fetchone()
            if not row or row["state"] != ("pending" if intake else "open"):
                return ()
            key = guild_id, number
            # Keep consecutive submissions distinct even when the clock repeats a timestamp
            previous = con.execute(
                "SELECT created_at FROM report_messages WHERE guild_id=? AND report_number=? ORDER BY id DESC LIMIT 1",
                key,
            ).fetchone()
            if previous and now <= previous[0]:
                now = math.nextafter(previous[0], math.inf)
            if subject:
                self._add(
                    con,
                    key,
                    "subject",
                    report["reporter_id"],
                    content=subject,
                    now=now,
                    delivery="internal",
                )
            for uid in accounts:
                self._add(
                    con,
                    key,
                    "account",
                    report["reporter_id"],
                    content=str(uid),
                    now=now,
                    delivery="internal",
                    mirror_id=report["summary_id"],
                )
            ids = []
            for part in parts:
                entry = self._add(
                    con,
                    (guild_id, number),
                    "submission" if intake else "reporter",
                    report["reporter_id"],
                    content=part.content,
                    now=now,
                    delivery="internal",
                )
                con.executemany(
                    "INSERT INTO report_message_files(message_id, position, filename, content) VALUES (?, ?, ?, ?)",
                    (
                        (entry, index, filename, data)
                        for index, (filename, data) in enumerate(part.files)
                    ),
                )
                ids.append(entry)
            return tuple(ids)

    def summary(self, report):
        """Read the content of the starter post and case receipts, without loading uploads."""
        key = report["guild_id"], report["number"]
        with self.database.connection() as con:
            rows = con.execute(
                """SELECT id, kind, content, actor_id, delivery, mirror_id FROM report_messages
                   WHERE guild_id=? AND report_number=? AND
                   kind IN ('account','review','close')
                   ORDER BY id""",
                key,
            ).fetchall()
            operations = con.execute(
                """SELECT m.id AS entry, o.actor_id, o.target_id, o.action, o.case_number, o.state
                   FROM report_messages m JOIN moderation_operations o ON o.guild_id=m.guild_id
                   AND o.request_id=? || m.id
                   WHERE m.guild_id=? AND m.report_number=? AND m.kind='review'
                   AND o.state IN ('done','pending') ORDER BY m.id""",
                (self.request_id(report, ""), *key),
            ).fetchall()
        return rows, operations

    @staticmethod
    def request_id(report, entry):
        return f"report:{report['summary_id']}:{entry}"

    def record_actions(self, report, actor_id, targets, now, *, link=False):
        """Queue a summary edit before enforcement so a lost response can be reconciled."""
        key = report["guild_id"], report["number"]
        with self.write() as con:
            if not con.execute(
                "SELECT 1 FROM reports WHERE guild_id=? AND number=? AND summary_id=? AND state='open'",
                (*key, report["summary_id"]),
            ).fetchone():
                return {}
            return {
                uid: self.request_id(
                    report,
                    self._add(
                        con,
                        key,
                        "account" if link else "review",
                        actor_id,
                        content=str(uid),
                        now=now,
                        delivery="internal",
                    ),
                )
                for uid in targets
            }

    def summary_delivered(self, report, pending):
        with self.write() as con:
            con.execute(
                """UPDATE report_messages SET mirror_id=?,
                   delivery=CASE WHEN kind='review' THEN 'internal' ELSE delivery END
                   WHERE guild_id=? AND report_number=? AND kind IN ('account','review','close')
                   AND delivery<>'sending'""",
                (report["summary_id"], report["guild_id"], report["number"]),
            )
            con.executemany(
                "UPDATE report_messages SET delivery='pending_case', mirror_id=NULL WHERE id=?",
                ((entry,) for entry in pending),
            )

    def finish_dm(self, entry, outcome, now, dm_id=None):
        with self.write() as con:
            con.execute(
                "UPDATE report_messages SET delivery=?, sent_at=?, dm_message_id=? WHERE id=? AND delivery='sending'",
                (outcome, now if dm_id is not None else None, dm_id, entry),
            )

    def mirror(self, entry):
        with self.database.connection() as con:
            row = con.execute(
                "SELECT * FROM report_messages WHERE id=? AND mirror_id IS NULL", (entry,)
            ).fetchone()
            if row is None:
                return None
            entries = [entry]
            content = row["content"]
            subject = None
            if row["kind"] == "submission":
                # Publish the subject with the first batch of text and files
                subject = con.execute(
                    """SELECT id, content FROM report_messages WHERE guild_id=? AND report_number=?
                       AND kind='subject' AND mirror_id IS NULL""",
                    (row["guild_id"], row["report_number"]),
                ).fetchone()
                if subject:
                    entries.append(subject["id"])
            if row["kind"] in {"submission", "reporter"}:
                for part in con.execute(
                    """SELECT id, content FROM report_messages WHERE guild_id=? AND report_number=?
                       AND kind=? AND created_at=? AND id>? AND mirror_id IS NULL ORDER BY id""",
                    (row["guild_id"], row["report_number"], row["kind"], row["created_at"], entry),
                ):
                    combined = "\n".join(filter(None, (content, part["content"])))
                    if len(combined) > THREAD_TEXT_LIMIT:
                        break
                    content = combined
                    entries.append(part["id"])
            marks = ",".join("?" for _ in entries)
            files = list(
                con.execute(
                    f"""SELECT filename, content FROM report_message_files WHERE message_id IN ({marks})
                    ORDER BY message_id, position""",
                    entries,
                )
            )
            previous = con.execute(
                """SELECT mirror_id, kind, actor_id, sender FROM report_messages
                   WHERE guild_id=? AND report_number=? AND id<? AND kind IN ('reporter','submission','moderator','note')
                   ORDER BY id DESC LIMIT 1""",
                (row["guild_id"], row["report_number"], entry),
            ).fetchone()
            same = previous and all(
                previous[key] == row[key] for key in ("kind", "actor_id", "sender")
            )
            return dict(
                row,
                entries=entries,
                subject=subject["content"] if subject else None,
                content=content,
                previous=previous["mirror_id"] if same else None,
            ), files

    def record_mirror(self, entries, message_id):
        with self.write() as con:
            con.executemany(
                "UPDATE report_messages SET mirror_id=? WHERE id=?",
                ((message_id, entry) for entry in entries),
            )

    def undeliverable(self, entries):
        placeholders = ", ".join("?" for _ in entries)
        with self.database.connection() as con:
            row = con.execute(
                f"SELECT 1 FROM report_messages WHERE mirror_id=? AND id IN ({placeholders}) LIMIT 1",
                (MIRROR_UNDELIVERABLE, *entries),
            ).fetchone()
            return row is not None

    def destination_lost(self, key, now, *, summary_only=False):
        with self.write() as con:
            con.execute(
                """UPDATE reports SET state='closed', closed_at=?
                    WHERE guild_id=? AND number=? AND state='open'""",
                (now, *key),
            )
            con.execute(
                """UPDATE report_messages SET mirror_id=?
                    WHERE guild_id=? AND report_number=? AND mirror_id IS NULL
                    AND (NOT ? OR kind IN ('account','review','close'))""",
                (MIRROR_UNDELIVERABLE, *key, summary_only),
            )

    def start_mirror(self, entry, now):
        with self.write() as con:
            con.execute(
                "UPDATE report_messages SET mirror_started_at=COALESCE(mirror_started_at, ?) WHERE id=?",
                (now, entry),
            )

    def reset_mirror(self, entry):
        with self.write() as con:
            con.execute("UPDATE report_messages SET mirror_started_at=NULL WHERE id=?", (entry,))

    def from_summary(self, guild_id, summary_id):
        with self.database.connection() as con:
            return con.execute(
                "SELECT * FROM reports WHERE guild_id=? AND summary_id=?", (guild_id, summary_id)
            ).fetchone()

    def report_mirrors(self, guild_id, number):
        with self.database.connection() as con:
            summary = None
            thread = []
            for entry, kind in con.execute(
                """SELECT id, kind FROM report_messages WHERE guild_id=? AND report_number=?
                    AND mirror_id IS NULL ORDER BY id""",
                (guild_id, number),
            ):
                if kind in {"account", "review", "close"}:
                    # One edit includes every pending change to the starter message
                    summary = entry
                else:
                    thread.append(entry)
            return [summary, *thread] if summary else thread

    def pending_report_mirrors(self):
        with self.database.connection() as con:
            return list(
                con.execute(
                    """SELECT r.* FROM reports r WHERE r.state<>'pending' AND EXISTS (
                    SELECT 1 FROM report_messages m WHERE m.guild_id=r.guild_id AND m.report_number=r.number
                        AND m.mirror_id IS NULL AND m.delivery<>'sending'
                        AND (m.delivery<>'pending_case' OR NOT EXISTS (
                            SELECT 1 FROM moderation_operations o WHERE o.guild_id=r.guild_id
                            AND o.request_id='report:' || r.summary_id || ':' || m.id AND o.state='pending'
                        ))
                ) ORDER BY r.created_at, r.number"""
                )
            )

    def record_receipt(self, guild_id, number, reporter_id, message_id, now):
        # This DM is already delivered and has no separate copy in the staff thread
        with self.write() as con:
            con.execute(
                """INSERT INTO report_messages(
                       guild_id, report_number, kind, content, created_at, sent_at,
                       dm_message_id, delivery, mirror_id
                   )
                   SELECT guild_id, number, 'receipt', '', ?, ?, ?, 'confirmed', ?
                   FROM reports WHERE guild_id=? AND number=? AND reporter_id=?""",
                (now, now, message_id, message_id, guild_id, number, reporter_id),
            )

    def dm_report(self, message_id, user_id):
        with self.database.connection() as con:
            return con.execute(
                """SELECT r.* FROM reports r JOIN report_messages m
                        ON r.guild_id=m.guild_id AND r.number=m.report_number
                    WHERE m.dm_message_id=? AND m.kind IN ('moderator', 'receipt')
                        AND m.delivery='confirmed' AND r.reporter_id=?""",
                (message_id, user_id),
            ).fetchone()

    def set_block(self, guild_id, reporter_id, actor_id, now, *, block, reason=None):
        with self.write() as con:
            previous = con.execute(
                "SELECT action FROM report_block_events WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 1",
                (guild_id, reporter_id),
            ).fetchone()
            if bool(previous and previous["action"] == "block") == block:
                return False
            con.execute(
                """INSERT INTO report_block_events(guild_id, user_id, moderator_id, action, created_at, reason)
                    VALUES (?, ?, ?, ?, ?, ?)""",
                (guild_id, reporter_id, actor_id, "block" if block else "unblock", now, reason),
            )
            return True

    def blocked(self, guild_id):
        with self.database.connection() as con:
            return list(
                con.execute(
                    """SELECT user_id, reason FROM report_block_events WHERE action='block' AND id IN (
                    SELECT MAX(id) FROM report_block_events WHERE guild_id=? GROUP BY user_id
                ) ORDER BY user_id""",
                    (guild_id,),
                )
            )

    def delete_user(self, user_id, *, requester, team_label):
        with self.write() as con:
            if requester in {"owner", "discord_deleted_user"}:
                con.execute("DELETE FROM reports WHERE reporter_id=?", (user_id,))
                con.execute("DELETE FROM report_block_events WHERE user_id=?", (user_id,))
            elif requester not in {"user", "user_strict"}:
                raise ValueError(f"Unknown data requester {requester!r}")
            con.execute(
                "DELETE FROM report_messages WHERE kind IN ('account','review') AND content=?",
                (str(user_id),),
            )
            con.execute(
                "DELETE FROM report_message_files WHERE message_id IN (SELECT id FROM report_messages WHERE actor_id=?)",
                (user_id,),
            )
            con.execute(
                """UPDATE report_messages SET actor_id=NULL, content='',
                    sender=CASE WHEN kind='moderator' THEN ? ELSE sender END
                    WHERE actor_id=?""",
                (team_label, user_id),
            )
            con.execute(
                "UPDATE report_block_events SET moderator_id=NULL, reason=NULL WHERE moderator_id=?",
                (user_id,),
            )

    def delete_guild(self, guild_id):
        with self.write() as con:
            con.execute("DELETE FROM reports WHERE guild_id=?", (guild_id,))
            con.execute("DELETE FROM report_numbers WHERE guild_id=?", (guild_id,))
            con.execute("DELETE FROM report_block_events WHERE guild_id=?", (guild_id,))
