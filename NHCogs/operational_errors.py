from __future__ import annotations

import asyncio
import hashlib
import io
import sqlite3
import threading
import traceback
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import discord

from NHCogs.approved_guilds import is_approved
from NHCogs.command_reply import channel_is_private
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as discord_text
from NHCogs.storage import SQLiteConnectionManager, SQLiteStore, apply_migrations, finish_thread

MAX_SUMMARY_LENGTH = 1_000


def server_notice(guild: discord.Guild, content: str) -> str:
    """Identify the source even when two servers share a name and a destination."""
    return discord_text(
        "shared.operational_errors.server_notice",
        name=guild.name.replace("`", "'"), id=guild.id, content=content,
    )


def _create_operational_failures(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS operational_failures (
            failure_id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            fingerprint TEXT NOT NULL,
            source TEXT NOT NULL,
            action TEXT NOT NULL,
            summary TEXT NOT NULL,
            exception_type TEXT NOT NULL,
            first_seen_at TEXT NOT NULL,
            last_seen_at TEXT NOT NULL,
            occurrences INTEGER NOT NULL,
            recovered_at TEXT,
            channel_id INTEGER,
            thread_id INTEGER,
            message_id INTEGER
        )"""
    )
    connection.execute(
        """CREATE UNIQUE INDEX IF NOT EXISTS operational_failures_open
           ON operational_failures(guild_id, fingerprint)
           WHERE recovered_at IS NULL"""
    )


_OPERATIONAL_ERRORS_MIGRATIONS = (_create_operational_failures,)


@dataclass(frozen=True)
class OperationalFailure:
    guild_id: int
    fingerprint: str
    source: str
    action: str
    summary: str
    exception_type: str
    first_seen_at: datetime
    last_seen_at: datetime
    occurrences: int
    recovered_at: datetime | None
    channel_id: int | None
    thread_id: int | None
    message_id: int | None


def _timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def _datetime(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


class OperationalErrorReporter(SQLiteStore):
    """Persist NH operational failures and publish private Discord alerts."""

    def __init__(self, bot: Any, config: Any, database_path: Path, *, logger: Any):
        self._bot = bot
        self._config = config
        self._database_path = Path(database_path)
        self._db = SQLiteConnectionManager(self._database_path)
        self._logger = logger
        self._departures: dict[int, threading.Event] = defaultdict(threading.Event)

    async def initialize(self) -> None:
        await asyncio.to_thread(self._initialize_sync)

    def _initialize_sync(self) -> None:
        self._database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._db.connection() as connection:
            apply_migrations(
                connection,
                _OPERATIONAL_ERRORS_MIGRATIONS,
                label="NHCogs operational errors",
            )

    @staticmethod
    def _fingerprint(
        *, source: str, action: str, summary: str, exception_type: str
    ) -> str:
        payload = "\n".join((source, action, exception_type, summary))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @staticmethod
    def _from_row(row: sqlite3.Row) -> OperationalFailure:
        first_seen_at = _datetime(row["first_seen_at"])
        last_seen_at = _datetime(row["last_seen_at"])
        if first_seen_at is None or last_seen_at is None:
            raise RuntimeError("operational failure timestamps are missing")
        return OperationalFailure(
            guild_id=row["guild_id"],
            fingerprint=row["fingerprint"],
            source=row["source"],
            action=row["action"],
            summary=row["summary"],
            exception_type=row["exception_type"],
            first_seen_at=first_seen_at,
            last_seen_at=last_seen_at,
            occurrences=row["occurrences"],
            recovered_at=_datetime(row["recovered_at"]),
            channel_id=row["channel_id"],
            thread_id=row["thread_id"],
            message_id=row["message_id"],
        )

    def _record_sync(
        self,
        *,
        departed: threading.Event,
        guild_id: int,
        fingerprint: str,
        source: str,
        action: str,
        summary: str,
        exception_type: str,
        occurred_at: datetime,
        channel_id: int | None,
        thread_id: int | None,
        message_id: int | None,
    ) -> OperationalFailure | None:
        timestamp = _timestamp(occurred_at)
        with self._db.transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            # The delete clears writes that hold the lock first. Reject later
            # workers from that membership even if the server has since rejoined
            if departed.is_set():
                return None
            row = connection.execute(
                """SELECT failure_id FROM operational_failures
                   WHERE guild_id = ? AND fingerprint = ? AND recovered_at IS NULL""",
                (guild_id, fingerprint),
            ).fetchone()
            if row is None:
                cursor = connection.execute(
                    """INSERT INTO operational_failures
                       (guild_id, fingerprint, source, action, summary, exception_type,
                        first_seen_at, last_seen_at, occurrences, channel_id,
                        thread_id, message_id)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)""",
                    (
                        guild_id,
                        fingerprint,
                        source,
                        action,
                        summary,
                        exception_type,
                        timestamp,
                        timestamp,
                        channel_id,
                        thread_id,
                        message_id,
                    ),
                )
                failure_id = cursor.lastrowid
            else:
                failure_id = row["failure_id"]
                connection.execute(
                    """UPDATE operational_failures
                       SET summary = ?, last_seen_at = ?, occurrences = occurrences + 1,
                           channel_id = ?, thread_id = ?, message_id = ?
                       WHERE failure_id = ?""",
                    (
                        summary,
                        timestamp,
                        channel_id,
                        thread_id,
                        message_id,
                        failure_id,
                    ),
                )
            stored = connection.execute(
                "SELECT * FROM operational_failures WHERE failure_id = ?",
                (failure_id,),
            ).fetchone()
        if stored is None:
            raise RuntimeError("operational failure write could not be read back")
        return self._from_row(stored)

    async def report(
        self,
        *,
        guild_id: int,
        source: str,
        action: str,
        error: BaseException,
        channel_id: int | None = None,
        thread_id: int | None = None,
        message_id: int | None = None,
        publish: bool = True,
        bot_wide: bool = False,
    ) -> OperationalFailure | None:
        departed = self._departures[guild_id]
        if departed.is_set():
            return None
        exception_type = type(error).__name__
        summary = (str(error).strip() or exception_type)[:MAX_SUMMARY_LENGTH]
        fingerprint = self._fingerprint(
            source=source,
            action=action,
            summary=summary,
            exception_type=exception_type,
        )
        failure = await asyncio.to_thread(
            self._record_sync,
            departed=departed,
            guild_id=guild_id,
            fingerprint=fingerprint,
            source=source,
            action=action,
            summary=summary,
            exception_type=exception_type,
            occurred_at=datetime.now(timezone.utc),
            channel_id=channel_id,
            thread_id=thread_id,
            message_id=message_id,
        )
        if failure is None or departed.is_set():
            return None
        if not publish:
            return failure
        trace = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        try:
            await self._publish_alert(failure, trace, bot_wide=bot_wide)
        except Exception:
            self._logger.exception(
                "Failed to publish NH operational error alert for guild %s",
                guild_id,
            )
        return failure

    async def _publish_alert(self, failure: OperationalFailure, trace: str, *, bot_wide: bool) -> None:
        content = discord_text(
            "shared.operational_errors.report",
            source=failure.source,
            action=failure.action,
            exception_type=failure.exception_type,
            summary=failure.summary,
            count=failure.occurrences,
        )
        context = self._format_context(failure)
        if context is not None:
            content += "\n" + discord_text("shared.operational_errors.context", context=context)
        payload = trace or discord_text(
            "shared.operational_errors.trace",
            exception_type=failure.exception_type,
            summary=failure.summary,
        )
        await self.send_alert(
            failure.guild_id,
            content,
            bot_wide=bot_wide,
            file=discord.File(
                io.BytesIO(payload.encode("utf-8")),
                filename=f"nh-error-{failure.fingerprint[:12]}.txt",
            ),
        )

    def resolve_destination(self, destination, *, channel=None) -> discord.TextChannel | None:
        """Resolve only the configured private channel, including for pre-resolved notices."""
        if not destination or not is_approved(destination["guild_id"]):
            return None
        guild = self._bot.get_guild(destination["guild_id"])
        if guild is None or self._departures[guild.id].is_set():
            return None
        channel_id = destination["channel_id"]
        if channel is not None and (channel.id != channel_id or channel.guild.id != guild.id):
            return None
        current = guild.get_channel(channel_id)
        if current is None:
            getter = getattr(self._bot, "get_channel", None)
            if getter is not None:
                current = getter(channel_id)
        if current is None:
            current = channel
        text_channel_type = getattr(discord, "TextChannel", None)
        if (
            current is None
            or (text_channel_type is not None and not isinstance(current, text_channel_type))
            or current.guild.id != guild.id
            or current.id != channel_id
            or not channel_is_private(guild, current)
        ):
            return None
        return current

    def departure_check(self, guild_id: int) -> Callable[[], bool]:
        """Capture a check that stays true after this membership ends, even on rejoin."""
        return self._departures[guild_id].is_set

    async def send_alert(
        self,
        guild_id: int,
        content: str,
        *,
        file: discord.File | None = None,
        ping: bool = True,
        bot_wide: bool = False,
        channel=None,
    ) -> discord.Message | None:
        """Recheck the source membership and global destination at Discord admission."""
        departed = self._departures[guild_id]
        source = self._bot.get_guild(guild_id)
        if not is_approved(guild_id) or source is None:
            return None
        destination = await self._config.error_destination()
        if not destination:
            self._logger.error("Cannot publish NH operational error because its channel is not configured")
            return None
        target_departed = self._departures[destination["guild_id"]]

        async def publish():
            maintainer_id = await self._config.error_maintainer_id() if ping else None
            if await self._config.error_destination() != destination:
                return None
            if departed.is_set() or target_departed.is_set() or self._bot.get_guild(guild_id) is not source:
                return None
            current = self.resolve_destination(destination, channel=channel)
            if current is None:
                self._logger.error("Cannot publish NH operational error to an unavailable or public channel")
                return None
            body = content if bot_wide else server_notice(source, content)
            allowed_mentions = discord.AllowedMentions.none()
            if maintainer_id is not None:
                target = current.guild.get_member(maintainer_id) or discord.Object(id=maintainer_id)
                body = f"<@{maintainer_id}>\n{body}"
                allowed_mentions = discord.AllowedMentions(
                    everyone=False, users=[target], roles=False, replied_user=False
                )
            return await current.send(body, file=file, allowed_mentions=allowed_mentions)

        return await for_bot(self._bot).run_message(Priority.REPLY, destination["channel_id"], publish)

    @staticmethod
    def _format_context(failure: OperationalFailure) -> str | None:
        context_channel_id = failure.thread_id or failure.channel_id
        if context_channel_id is None:
            return None
        if failure.message_id is None:
            return f"<#{context_channel_id}>"
        return (
            f"https://discord.com/channels/{failure.guild_id}/"
            f"{context_channel_id}/{failure.message_id}"
        )

    async def mark_recovered(self, *, guild_id: int, fingerprint: str) -> bool:
        return await asyncio.to_thread(
            self._mark_recovered_sync,
            departed=self._departures[guild_id],
            guild_id=guild_id,
            fingerprint=fingerprint,
            recovered_at=datetime.now(timezone.utc),
        )

    async def mark_action_recovered(
        self,
        *,
        guild_id: int,
        source: str,
        action: str,
    ) -> int:
        return await asyncio.to_thread(
            self._mark_action_recovered_sync,
            departed=self._departures[guild_id],
            guild_id=guild_id,
            source=source,
            action=action,
            recovered_at=datetime.now(timezone.utc),
        )

    async def active_count(self, guild_id: int) -> int:
        return await asyncio.to_thread(self._active_count_sync, guild_id)

    async def delete_guild(
        self, guild_id: int, *, source: str | None = None
    ) -> None:
        if source is None:
            self._departures[guild_id].set()
        await finish_thread(self._delete_guild_sync, guild_id, source)

    def allow_guild(self, guild_id: int) -> None:
        """New reports get a fresh event while older workers keep the set one."""
        if self._departures[guild_id].is_set():
            del self._departures[guild_id]

    def _delete_guild_sync(
        self, guild_id: int, source: str | None = None
    ) -> None:
        with self._db.transaction() as connection:
            if source is None:
                connection.execute(
                    "DELETE FROM operational_failures WHERE guild_id = ?", (guild_id,)
                )
            else:
                connection.execute(
                    """DELETE FROM operational_failures
                       WHERE guild_id = ? AND source = ?""",
                    (guild_id, source),
                )

    def _active_count_sync(self, guild_id: int) -> int:
        with self._db.connection() as connection:
            row = connection.execute(
                """SELECT COUNT(*) AS count FROM operational_failures
                   WHERE guild_id = ? AND recovered_at IS NULL""",
                (guild_id,),
            ).fetchone()
        return int(row["count"]) if row is not None else 0

    def _mark_recovered_sync(
        self,
        *,
        departed: threading.Event,
        guild_id: int,
        fingerprint: str,
        recovered_at: datetime,
    ) -> bool:
        with self._db.transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if departed.is_set():
                return False
            cursor = connection.execute(
                """UPDATE operational_failures SET recovered_at = ?
                   WHERE guild_id = ? AND fingerprint = ? AND recovered_at IS NULL""",
                (_timestamp(recovered_at), guild_id, fingerprint),
            )
            return cursor.rowcount > 0

    def _mark_action_recovered_sync(
        self,
        *,
        departed: threading.Event,
        guild_id: int,
        source: str,
        action: str,
        recovered_at: datetime,
    ) -> int:
        with self._db.transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if departed.is_set():
                return 0
            cursor = connection.execute(
                """UPDATE operational_failures SET recovered_at = ?
                   WHERE guild_id = ? AND source = ? AND action = ?
                     AND recovered_at IS NULL""",
                (_timestamp(recovered_at), guild_id, source, action),
            )
            return cursor.rowcount
