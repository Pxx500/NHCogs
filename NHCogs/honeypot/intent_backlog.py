"""Retain observed message IDs until content access returns."""

from __future__ import annotations

import asyncio
import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import discord

from NHCogs.discord_admission import Priority, for_bot
from NHCogs.storage import (
    SQLiteConnectionManager,
    finish_thread,
    get_path_coordination,
)

from ..gateway_capabilities import available

RETENTION_SECONDS = 14 * 24 * 60 * 60
RETRY_SECONDS = 30
DRAIN_BATCH_SIZE = 10
REPLAY_ADMITTED_AT: ContextVar[datetime | None] = ContextVar("nhcogs_replay_admitted_at", default=None)
log = logging.getLogger("red.Honeypot")


@dataclass(frozen=True)
class PendingMessage:
    guild_id: int
    channel_id: int
    message_id: int
    enqueued_at: int
    attempts: int
    retry_at: int


class IntentBacklog:
    def __init__(self, path: Path):
        self.path = path
        self._db = SQLiteConnectionManager(path)
        self._coord = get_path_coordination(path)
        self._lock = asyncio.Lock()
        self._has_pending = True
        self._idle_generation: int | None = None

    def open(self) -> None:
        self._db.open()

    def close(self) -> None:
        self._db.close()

    async def initialize(self) -> None:
        async with self._lock:
            has_pending, gen = await finish_thread(self._initialize_sync)
            self._has_pending = has_pending
            self._idle_generation = None if has_pending else gen

    def _initialize_sync(self) -> tuple[bool, int]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._coord.write_lock:
            with self._coord.state_lock:
                gen = self._coord.generation
            with self._db.transaction() as connection:
                connection.execute(
                    """CREATE TABLE IF NOT EXISTS pending_content_messages (
                        guild_id INTEGER NOT NULL, channel_id INTEGER NOT NULL,
                        message_id INTEGER NOT NULL, enqueued_at INTEGER NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0, retry_at INTEGER NOT NULL,
                        PRIMARY KEY (guild_id, channel_id, message_id)
                    )"""
                )
                row = connection.execute(
                    "SELECT EXISTS(SELECT 1 FROM pending_content_messages)"
                ).fetchone()
        return bool(row[0]), gen

    async def enqueue(self, guild_id: int, channel_id: int, message_id: int, *, now=None) -> None:
        timestamp = int(time.time() if now is None else now)
        async with self._lock:
            self._has_pending = True
            self._idle_generation = None
            try:
                await finish_thread(
                    self._enqueue_sync, guild_id, channel_id, message_id, timestamp
                )
            finally:
                self._has_pending = True
                self._idle_generation = None

    def _enqueue_sync(self, guild_id: int, channel_id: int, message_id: int, now: int) -> None:
        with self._coord.write_lock:
            try:
                with self._db.transaction() as connection:
                    connection.execute(
                        "INSERT OR IGNORE INTO pending_content_messages "
                        "(guild_id, channel_id, message_id, enqueued_at, retry_at) VALUES (?, ?, ?, ?, ?)",
                        (guild_id, channel_id, message_id, now, now),
                    )
            finally:
                with self._coord.state_lock:
                    self._coord.generation += 1

    async def due(self, *, now=None, limit=DRAIN_BATCH_SIZE) -> tuple[PendingMessage, ...]:
        timestamp = int(time.time() if now is None else now)
        async with self._lock:
            with self._coord.state_lock:
                current_gen = self._coord.generation
            if not self._has_pending and self._idle_generation == current_gen:
                return ()
            items, has_remaining, gen = await finish_thread(self._due_sync, timestamp, limit)
            self._has_pending = has_remaining
            self._idle_generation = None if has_remaining else gen
            return items

    def _due_sync(self, now: int, limit: int) -> tuple[tuple[PendingMessage, ...], bool, int]:
        with self._coord.write_lock:
            with self._coord.state_lock:
                gen = self._coord.generation
            with self._db.transaction() as connection:
                connection.execute(
                    "DELETE FROM pending_content_messages WHERE enqueued_at <= ?",
                    (now - RETENTION_SECONDS,),
                )
                rows = connection.execute(
                    "SELECT * FROM pending_content_messages WHERE retry_at <= ? "
                    "ORDER BY retry_at, enqueued_at, message_id LIMIT ?", (now, limit),
                ).fetchall()
                has_remaining = bool(rows) or bool(
                    connection.execute(
                        "SELECT EXISTS(SELECT 1 FROM pending_content_messages)"
                    ).fetchone()[0]
                )
        return tuple(PendingMessage(**dict(row)) for row in rows), has_remaining, gen

    async def acknowledge(self, message: PendingMessage) -> None:
        async with self._lock:
            await finish_thread(self._acknowledge_sync, message)

    def _acknowledge_sync(self, message: PendingMessage) -> None:
        with self._db.transaction() as connection:
            connection.execute(
                "DELETE FROM pending_content_messages WHERE guild_id = ? AND channel_id = ? AND message_id = ?",
                (message.guild_id, message.channel_id, message.message_id),
            )

    async def retry(self, message: PendingMessage, *, now=None) -> None:
        timestamp = int(time.time() if now is None else now)
        async with self._lock:
            await finish_thread(self._retry_sync, message, timestamp)

    def _retry_sync(self, message: PendingMessage, now: int) -> None:
        with self._db.transaction() as connection:
            connection.execute(
                "UPDATE pending_content_messages SET attempts = attempts + 1, retry_at = ? "
                "WHERE guild_id = ? AND channel_id = ? AND message_id = ?",
                (now + RETRY_SECONDS, message.guild_id, message.channel_id, message.message_id),
            )


async def queue_if_unavailable(cog, message) -> bool:
    if message.guild is None or message.author.bot or message.webhook_id is not None:
        return False
    if available(cog.bot, "message_content"):
        return False
    if await cog.bot.cog_disabled_in_guild(cog, message.guild):
        return True
    group = cog.config.guild(message.guild)
    if (
        await group.get_raw("enabled", default=False)
        or await group.get_raw("gif_detector_enabled", default=False)
    ):
        await cog._intent_backlog.enqueue(message.guild.id, message.channel.id, message.id)
    # Return even when both detectors are disabled, so redacted content isn't
    # accidentally observed as an empty-message fingerprint.
    return True


async def drain_once(cog) -> int:
    pending_messages = await cog._intent_backlog.due()
    if not pending_messages or not available(cog.bot, "message_content"):
        return 0
    is_ready = getattr(cog.bot, "is_ready", None)
    if callable(is_ready) and not is_ready():
        return 0
    processed = 0
    for pending in pending_messages:
        if not available(cog.bot, "message_content"):
            break
        try:
            guild = cog.bot.get_guild(pending.guild_id)
            if guild is None:
                await cog._intent_backlog.retry(pending)
                continue
            channel = await cog._fetch_message_channel(guild, pending.channel_id, priority=Priority.BACKGROUND)
            if channel is None:
                await cog._intent_backlog.retry(pending)
                continue
            message = await for_bot(cog.bot).run(Priority.BACKGROUND, channel.fetch_message, pending.message_id)
            if not available(cog.bot, "message_content"):
                await cog._intent_backlog.retry(pending)
                break
            token = REPLAY_ADMITTED_AT.set(datetime.now(timezone.utc))
            try:
                await cog.on_message(message)
            finally:
                REPLAY_ADMITTED_AT.reset(token)
            if not available(cog.bot, "message_content"):
                await cog._intent_backlog.retry(pending)
                break
        except discord.NotFound:
            await cog._intent_backlog.acknowledge(pending)
        except Exception:
            await cog._intent_backlog.retry(pending)
            log.warning("Deferred message processing failed for message %s", pending.message_id,
                        exc_info=True)
        else:
            await cog._intent_backlog.acknowledge(pending)
            processed += 1
    return processed


async def worker(cog) -> None:
    wait_until_ready = getattr(cog.bot, "wait_until_red_ready", None)
    if callable(wait_until_ready):
        await wait_until_ready()
    while True:
        try:
            await drain_once(cog)
        except Exception:
            log.warning("Could not drain the deferred message queue", exc_info=True)
        await asyncio.sleep(RETRY_SECONDS)
