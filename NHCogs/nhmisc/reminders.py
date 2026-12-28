"""Persist reply targets and wake one delivery worker for the next reminder."""

from __future__ import annotations

import asyncio
import logging
import math
import time
from datetime import timedelta
from http import HTTPStatus
from pathlib import Path
from typing import NamedTuple

import aiohttp
import discord
from redbot.core import commands

from NHCogs.approved_guilds import is_approved
from NHCogs.command_reply import send_reply
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message
from NHCogs.storage import SQLiteConnectionManager, SQLiteStore, finish_thread, finish_worker

log = logging.getLogger("red.NHMisc")
MAX_PENDING = 20
MAX_DAYS = 365
RETRY_SECONDS = 60
MAX_ERROR_RETRIES = 3
# Six attempts in the first hour, then hourly through the first day.
OUTAGE_RETRY_MINUTES = (1, 2, 4, 8, 15, 30) + (60,) * 23


class Reminder(NamedTuple):
    command_id: int
    guild_id: int
    channel_id: int
    message_id: int
    user_id: int
    due: int
    retries: int = 0


def _can_reply(channel, member) -> bool:
    if member is None:
        return False
    permissions = channel.permissions_for(member)
    if not permissions.view_channel or not permissions.read_message_history:
        return False
    if isinstance(channel, discord.Thread):
        return permissions.send_messages_in_threads and not channel.locked
    return permissions.send_messages


async def schedule(ctx, queue: ReminderQueue, duration: str) -> None:
    ref = ctx.message.reference
    if (ctx.message.type != discord.MessageType.reply or not ref or not ref.message_id
            or ref.channel_id != ctx.channel.id or not duration):
        text = message("nhmisc.reminder_usage", prefix=ctx.clean_prefix)
    elif not _can_reply(ctx.channel, ctx.guild.me):
        text = message("nhmisc.reminder_permissions")
    else:
        try:
            delay = commands.parse_timedelta(
                duration, minimum=timedelta(seconds=1), maximum=timedelta(days=MAX_DAYS)
            )
        except (commands.BadArgument, ValueError, OverflowError):
            delay = None
        if not delay:
            text = message("nhmisc.reminder_invalid", days=MAX_DAYS)
        else:
            due = math.ceil((ctx.message.created_at + delay).timestamp())
            reminder = Reminder(ctx.message.id, ctx.guild.id, ctx.channel.id, ref.message_id, ctx.author.id, due)
            if await queue.add(reminder):
                text = message("nhmisc.reminder_scheduled", due=due)
            else:
                text = message("nhmisc.reminder_limit", limit=MAX_PENDING)
    await send_reply(ctx, text, allowed_mentions=discord.AllowedMentions.none())


class ReminderQueue(SQLiteStore):
    def __init__(self, path: Path):
        self._db = SQLiteConnectionManager(path)
        self._wake = asyncio.Event()

    async def initialize(self):
        await finish_thread(self._initialize)

    def _initialize(self):
        with self._db.transaction() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS reminders (
                    command_id INTEGER PRIMARY KEY, guild_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL, due INTEGER NOT NULL, retries INTEGER NOT NULL
                )
            """)
            db.execute("CREATE INDEX IF NOT EXISTS by_deadline ON reminders(due)")
            db.execute("CREATE INDEX IF NOT EXISTS by_user ON reminders(user_id)")

    async def add(self, reminder: Reminder) -> bool:
        added = await finish_thread(self._insert, reminder)
        self._wake.set()
        return added

    def _insert(self, reminder: Reminder) -> bool:
        with self._db.transaction() as db:
            return db.execute("""
                INSERT INTO reminders
                SELECT ?, ?, ?, ?, ?, ?, ?
                WHERE (SELECT COUNT(*) FROM reminders WHERE user_id = ?) < ?
                ON CONFLICT(command_id) DO NOTHING
            """, (*reminder, reminder.user_id, MAX_PENDING)).rowcount == 1

    def _next(self) -> Reminder | None:
        with self._db.connection() as db:
            row = db.execute("SELECT * FROM reminders ORDER BY due, command_id LIMIT 1").fetchone()
            return Reminder(*row) if row else None

    def _execute(self, sql, *params):
        with self._db.transaction() as db:
            return db.execute(sql, params).fetchone()

    async def forget_user(self, user_id: int):
        await finish_thread(self._execute, "DELETE FROM reminders WHERE user_id = ?", user_id)
        self._wake.set()

    async def forget_guild(self, guild_id: int):
        await finish_thread(self._execute, "DELETE FROM reminders WHERE guild_id = ?", guild_id)
        self._wake.set()

    async def run(self, cog):
        while True:
            await cog.bot.wait_until_ready()
            self._wake.clear()
            try:
                item = await finish_thread(self._next)
                if item is None:
                    await self._wake.wait()
                elif (delay := item.due - time.time()) > 0:
                    try:
                        await asyncio.wait_for(self._wake.wait(), timeout=delay)
                    except asyncio.TimeoutError:
                        pass
                else:
                    # Let an admitted send and its database update settle together on reload.
                    await finish_worker(asyncio.create_task(self._process(cog, item)))
            except Exception:
                log.exception("Failed to process pending reminders")
                await asyncio.sleep(RETRY_SECONDS)

    async def _process(self, cog, item: Reminder):
        delay = None
        try:
            await self._deliver(cog, item)
        except (discord.Forbidden, discord.NotFound):
            pass
        except discord.HTTPException as error:
            # Discord rejects a deleted reply target as an invalid message reference.
            if error.status >= HTTPStatus.INTERNAL_SERVER_ERROR or error.status == HTTPStatus.TOO_MANY_REQUESTS:
                delay = self._outage_delay(item)
        except (OSError, aiohttp.ClientError, asyncio.TimeoutError, discord.RateLimited):
            delay = self._outage_delay(item)
        except Exception:
            log.exception("Reminder delivery failed for command %s", item.command_id)
            if item.retries < MAX_ERROR_RETRIES:
                delay = RETRY_SECONDS
        if delay is None:
            await finish_thread(self._execute, "DELETE FROM reminders WHERE command_id = ?", item.command_id)
            return
        await finish_thread(
            self._execute, "UPDATE reminders SET due = ?, retries = retries + 1 WHERE command_id = ?",
            int(time.time()) + delay, item.command_id,
        )

    @staticmethod
    def _outage_delay(item: Reminder) -> int | None:
        if item.retries >= len(OUTAGE_RETRY_MINUTES):
            log.warning("Giving up on reminder %s after repeated delivery failures", item.command_id)
            return None
        return OUTAGE_RETRY_MINUTES[item.retries] * 60

    async def _deliver(self, cog, item: Reminder):
        bot = cog.bot
        guild = bot.get_guild(item.guild_id)
        if not guild or not is_approved(item.guild_id) or await bot.cog_disabled_in_guild(cog, guild):
            return
        if guild.unavailable:
            raise ConnectionError("Server temporarily unavailable")
        gate = for_bot(bot)
        cached_channel = guild.get_channel_or_thread(item.channel_id)
        channel = cached_channel
        if cached_channel is None:
            # Archived threads are absent from the gateway cache after a restart.
            channel = await gate.run(Priority.BACKGROUND, guild.fetch_channel, item.channel_id)
        cached_member = guild.get_member(item.user_id)
        member = cached_member
        if cached_member is None:
            member = await gate.run(Priority.BACKGROUND, guild.fetch_member, item.user_id)
        if isinstance(channel, discord.Thread) and channel.is_private() and not channel.permissions_for(member).manage_threads:
            await gate.run(Priority.BACKGROUND, channel.fetch_member, item.user_id)

        async def publish():
            if not await finish_thread(self._execute, "SELECT 1 FROM reminders WHERE command_id = ?", item.command_id):
                return
            live = guild.get_channel_or_thread(item.channel_id) if cached_channel else channel
            target = guild.get_member(item.user_id) if cached_member else member
            if (bot.get_guild(item.guild_id) is not guild or not live
                    or not _can_reply(live, guild.me) or not _can_reply(live, target)):
                return
            await live.send(
                message("nhmisc.reminder_due", user=target.mention),
                reference=live.get_partial_message(item.message_id).to_reference(fail_if_not_exists=True),
                allowed_mentions=discord.AllowedMentions(
                    users=[target], roles=False, everyone=False, replied_user=False
                ),
                nonce=str(item.command_id),
            )

        await gate.run_message(Priority.BACKGROUND, channel.id, publish)
