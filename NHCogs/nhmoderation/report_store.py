"""Private Reports records in the shared moderation database."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from uuid import uuid4

from ..storage import SQLiteConnectionManager, finish_thread

# Discord message IDs are positive. Zero records a terminal mirror failure.
MIRROR_UNDELIVERABLE = 0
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
    def __init__(self, path):
        # ModerationStore initializes WAL for this shared file
        self.database = SQLiteConnectionManager(path, enable_wal=False)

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
    def _add(con, key, kind, actor_id, *, content, now, delivery, sender=None):
        return con.execute(
            """INSERT INTO report_messages(
                guild_id, report_number, kind, actor_id, sender, content, created_at, delivery
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (*key, kind, actor_id, sender, content, now, delivery),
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

    def add_reporter_messages(self, report, parts, now, *, intake=False):
        with self.write() as con:
            guild_id, number = report["guild_id"], report["number"]
            row = con.execute(
                "SELECT state FROM reports WHERE guild_id=? AND number=?", (guild_id, number)
            ).fetchone()
            if not row or row["state"] != ("pending" if intake else "open"):
                return ()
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
            files = list(
                con.execute(
                    "SELECT filename, content FROM report_message_files WHERE message_id=? ORDER BY position",
                    (entry,),
                )
            )
            return row, files

    def record_mirror(self, entry, message_id):
        with self.write() as con:
            con.execute("UPDATE report_messages SET mirror_id=? WHERE id=?", (message_id, entry))

    def undeliverable(self, entries):
        placeholders = ", ".join("?" for _ in entries)
        with self.database.connection() as con:
            row = con.execute(
                f"SELECT 1 FROM report_messages WHERE mirror_id=? AND id IN ({placeholders}) LIMIT 1",
                (MIRROR_UNDELIVERABLE, *entries),
            ).fetchone()
            return row is not None

    def destination_lost(self, key, now):
        with self.write() as con:
            con.execute(
                """UPDATE reports SET state='closed', closed_at=?
                    WHERE guild_id=? AND number=? AND state='open'""",
                (now, *key),
            )
            con.execute(
                """UPDATE report_messages SET mirror_id=?
                    WHERE guild_id=? AND report_number=? AND mirror_id IS NULL""",
                (MIRROR_UNDELIVERABLE, *key),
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
            return [
                row[0]
                for row in con.execute(
                    """SELECT id FROM report_messages WHERE guild_id=? AND report_number=?
                        AND mirror_id IS NULL ORDER BY id""",
                    (guild_id, number),
                )
            ]

    def pending_report_mirrors(self):
        with self.database.connection() as con:
            return list(
                con.execute(
                    """SELECT r.* FROM reports r WHERE r.state<>'pending' AND EXISTS (
                    SELECT 1 FROM report_messages m WHERE m.guild_id=r.guild_id AND m.report_number=r.number
                        AND m.mirror_id IS NULL AND m.delivery<>'sending'
                ) ORDER BY r.created_at, r.number"""
                )
            )

    def dm_report(self, message_id, user_id):
        with self.database.connection() as con:
            return con.execute(
                """SELECT r.* FROM reports r JOIN report_messages m
                        ON r.guild_id=m.guild_id AND r.number=m.report_number
                    WHERE m.dm_message_id=? AND m.kind='moderator'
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
