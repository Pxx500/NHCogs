from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import TypeVar

from NHCogs.storage import (
    CLOSE_FLUSH_RETRY_DELAYS,
    SQLiteConnectionManager,
    close_sqlite_async,
    finish_thread,
    is_transient_sqlite_lock,
    wait_uninterruptible,
)

log = logging.getLogger("red.NHMisc")
_T = TypeVar("_T")
MAX_BUFFERED_ACTIVITY_EVENTS = 256


@dataclass(frozen=True)
class TopChannel:
    channel_id: int
    message_count: int
    rank: int


@dataclass(frozen=True)
class EmojiInfo:
    emoji_id: int
    name: str
    animated: bool

    @property
    def mention(self) -> str:
        return f"<{'a' if self.animated else ''}:{self.name}:{self.emoji_id}>"


@dataclass(frozen=True)
class EmojiCount:
    emoji: EmojiInfo
    message_uses: int
    reaction_uses: int

    @property
    def emoji_id(self) -> int:
        return self.emoji.emoji_id

    @property
    def total(self) -> int:
        return self.message_uses + self.reaction_uses


@dataclass(frozen=True)
class EmojiUsageRate:
    usage: EmojiCount
    tracked_since: date
    tracked_days: int
    uses_per_day: float


@dataclass(frozen=True)
class DailySummary:
    date_utc: date
    total_messages: int
    active_users: int
    member_count_at_close: int
    users_10_plus: int
    users_50_plus: int
    users_100_plus: int
    channels_with_activity: int
    peak_hour_utc: int | None
    messages_per_active_user: float
    top_channels: list[TopChannel]
    emoji_of_day: EmojiInfo | None = None


@dataclass(frozen=True)
class TimelineDay:
    date_utc: date
    summary: DailySummary | None


@dataclass(frozen=True)
class UserStats:
    date_rows: list[tuple[date, int | None]]
    total_messages: int
    active_days: int
    average_per_active_day: float
    top_channels: list[TopChannel]


@dataclass(frozen=True)
class ChannelUserCount:
    user_id: int
    message_count: int


@dataclass(frozen=True)
class ChannelTimelineDay:
    date_utc: date
    message_count: int | None


@dataclass(frozen=True)
class ActivityLocation:
    channel_id: int
    thread_id: int | None
    message_count: int
    rank: int


@dataclass(frozen=True)
class DailyDominantLocation:
    date_utc: date
    total_messages: int | None
    channel_id: int | None
    thread_id: int | None
    location_messages: int | None


@dataclass(frozen=True)
class UserChannelDistribution:
    date_rows: list[DailyDominantLocation]
    total_messages: int
    active_days: int
    locations_used: int
    top_locations: list[ActivityLocation]


@dataclass(frozen=True)
class ActivityConsistencyReport:
    user_day_mismatches: int
    channel_day_mismatches: int
    canonical_rows: int
    canonical_messages: int


@dataclass(frozen=True)
class ActivityDatabaseStats:
    path: str
    file_size_bytes: int
    page_count: int
    page_size: int
    table_rows: tuple[tuple[str, int], ...]

    @property
    def sqlite_size_bytes(self) -> int:
        return self.page_count * self.page_size


CANONICAL_ACTIVITY_TABLE = "activity_user_channel_day"
CACHE_ACTIVITY_TABLES = (
    "activity_user_day",
    "activity_channel_day",
    "activity_hour_day",
)
HISTORY_ACTIVITY_TABLES = (
    "activity_daily_summary",
    "activity_daily_top_channels",
    "activity_daily_channel_summary",
)
EMOJI_ACTIVITY_TABLES = (
    "activity_emoji_day",
    "activity_emoji_total",
    "activity_emoji_metadata",
    "activity_daily_emoji",
    "activity_emoji_tracking",
)
NO_THREAD_ID = 0
EMOJI_HISTORY_DAYS = 30


@dataclass
class _PendingActivityBatch:
    emoji_tracking: dict[int, date] = field(default_factory=dict)
    open_day_started: dict[int, tuple[str, str]] = field(default_factory=dict)
    open_day_messages: dict[int, tuple[str, str, str]] = field(default_factory=dict)
    user_day: dict[tuple[int, str, int], int] = field(default_factory=dict)
    channel_day: dict[tuple[int, str, int, int], int] = field(default_factory=dict)
    hour_day: dict[tuple[int, str, int], int] = field(default_factory=dict)
    user_channel_day: dict[tuple[int, str, int, int, int], int] = field(default_factory=dict)
    emoji_metadata: dict[tuple[int, int], tuple[str, int]] = field(default_factory=dict)
    emoji_day: dict[tuple[int, str, int, int], list[int]] = field(default_factory=dict)
    emoji_total: dict[tuple[int, int, int], list[int]] = field(default_factory=dict)
    event_count: int = 0

    def is_empty(self) -> bool:
        return self.event_count == 0

    def add_message(
        self,
        guild_id: int,
        date_utc: date,
        hour_utc: int,
        user_id: int,
        channel_id: int,
        thread_id: int | None,
        now_utc: datetime,
        emojis: Sequence[EmojiInfo],
    ) -> None:
        date_key = date_utc.isoformat()
        stored_thread_id = thread_id or NO_THREAD_ID
        now_key = now_utc.isoformat()

        self.emoji_tracking.setdefault(guild_id, date_utc)
        existing_open = self.open_day_messages.get(guild_id)
        if existing_open is None:
            started_at = self.open_day_started.get(guild_id, (date_key, now_key))[1]
            self.open_day_messages[guild_id] = (date_key, started_at, now_key)
        else:
            self.open_day_messages[guild_id] = (date_key, existing_open[1], now_key)

        user_key = (guild_id, date_key, user_id)
        self.user_day[user_key] = self.user_day.get(user_key, 0) + 1

        channel_key = (guild_id, date_key, channel_id, stored_thread_id)
        self.channel_day[channel_key] = self.channel_day.get(channel_key, 0) + 1

        hour_key = (guild_id, date_key, hour_utc)
        self.hour_day[hour_key] = self.hour_day.get(hour_key, 0) + 1

        user_channel_key = (guild_id, date_key, user_id, channel_id, stored_thread_id)
        self.user_channel_day[user_channel_key] = (
            self.user_channel_day.get(user_channel_key, 0) + 1
        )

        emoji_location = thread_id or channel_id
        for emoji in {item.emoji_id: item for item in emojis}.values():
            self._add_emoji(guild_id, date_key, emoji_location, emoji, 1, 0)

        self.event_count += 1

    def add_emoji_reaction(
        self,
        guild_id: int,
        day: date,
        channel_id: int,
        emoji: EmojiInfo,
        delta: int,
    ) -> None:
        date_key = day.isoformat()
        self.emoji_tracking.setdefault(guild_id, day)
        if guild_id not in self.open_day_messages:
            self.open_day_started.setdefault(guild_id, (date_key, date_key))
        self._add_emoji(guild_id, date_key, channel_id, emoji, 0, delta)
        self.event_count += 1

    def _add_emoji(
        self,
        guild_id: int,
        date_key: str,
        channel_id: int,
        emoji: EmojiInfo,
        message_uses: int,
        reaction_delta: int,
    ) -> None:
        self.emoji_metadata[(guild_id, emoji.emoji_id)] = (emoji.name, int(emoji.animated))
        day_key = (guild_id, date_key, channel_id, emoji.emoji_id)
        day_counts = self.emoji_day.get(day_key)
        if day_counts is None:
            self.emoji_day[day_key] = [message_uses, reaction_delta]
        else:
            day_counts[0] += message_uses
            day_counts[1] += reaction_delta

        total_key = (guild_id, channel_id, emoji.emoji_id)
        total_counts = self.emoji_total.get(total_key)
        if total_counts is None:
            self.emoji_total[total_key] = [message_uses, reaction_delta]
        else:
            total_counts[0] += message_uses
            total_counts[1] += reaction_delta

    @staticmethod
    def _merge_int_counts(target: dict, source: dict) -> None:
        for key, count in source.items():
            target[key] = target.get(key, 0) + count

    @staticmethod
    def _merge_pair_counts(target: dict, source: dict) -> None:
        for key, counts in source.items():
            existing = target.get(key)
            if existing is None:
                target[key] = [counts[0], counts[1]]
            else:
                existing[0] += counts[0]
                existing[1] += counts[1]

    def merge_front(self, older: _PendingActivityBatch) -> None:
        self.emoji_tracking.update(older.emoji_tracking)
        for guild_id, started in older.open_day_started.items():
            self.open_day_started[guild_id] = started
            newer = self.open_day_messages.get(guild_id)
            if newer is not None and guild_id not in older.open_day_messages:
                self.open_day_messages[guild_id] = (newer[0], started[1], newer[2])
        for guild_id, (date_key, started_at, last_seen) in older.open_day_messages.items():
            if guild_id not in older.open_day_started:
                self.open_day_started.pop(guild_id, None)
            newer = self.open_day_messages.get(guild_id)
            self.open_day_messages[guild_id] = (
                (date_key, started_at, last_seen)
                if newer is None
                else (newer[0], started_at, newer[2])
            )
        self._merge_int_counts(self.user_day, older.user_day)
        self._merge_int_counts(self.channel_day, older.channel_day)
        self._merge_int_counts(self.hour_day, older.hour_day)
        self._merge_int_counts(self.user_channel_day, older.user_channel_day)
        for key, meta in older.emoji_metadata.items():
            self.emoji_metadata.setdefault(key, meta)
        self._merge_pair_counts(self.emoji_day, older.emoji_day)
        self._merge_pair_counts(self.emoji_total, older.emoji_total)
        self.event_count += older.event_count


@dataclass
class _InflightActivityFlush:
    batch: _PendingActivityBatch
    started: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    succeeded: bool = False
    error: BaseException | None = None
    future: asyncio.Future[None] | None = None


class ActivityStore:
    CLOSE_FLUSH_RETRY_DELAYS = CLOSE_FLUSH_RETRY_DELAYS

    def __init__(self, path: Path) -> None:
        self._path = path
        self._db = SQLiteConnectionManager(path)
        self._lock = asyncio.Lock()
        self._pending = _PendingActivityBatch()
        self._flush_interval: float | None = None
        self._flush_handle: asyncio.TimerHandle | None = None
        self._flush_task: asyncio.Task[None] | None = None
        self._inflight_flush: _InflightActivityFlush | None = None

    def open(self, *, flush_interval: float | None = None) -> None:
        self._db.open()
        self._flush_interval = flush_interval

    async def flush(self) -> None:
        async with self._lock:
            await self._flush_locked()

    async def _await_flush_task(self) -> asyncio.CancelledError | None:
        flush_task = self._flush_task
        self._flush_task = None
        if flush_task is None:
            return None
        cancellation: asyncio.CancelledError | None = None
        while not flush_task.done():
            try:
                await asyncio.wait({flush_task})
            except asyncio.CancelledError as error:
                cancellation = error
        if not flush_task.cancelled():
            flush_task.exception()
        return cancellation

    async def close(self) -> None:
        self._cancel_flush_timer()
        self._flush_interval = None
        cancellation: asyncio.CancelledError | None = None
        try:
            task_cancel = await self._await_flush_task()
            if task_cancel is not None:
                cancellation = task_cancel
            retry_index = 0
            while True:
                try:
                    async with self._lock:
                        await self._flush_locked()
                    break
                except asyncio.CancelledError as error:
                    cancellation = error
                except sqlite3.OperationalError as error:
                    if (
                        not is_transient_sqlite_lock(error)
                        or retry_index >= len(self.CLOSE_FLUSH_RETRY_DELAYS)
                    ):
                        raise
                    delay = self.CLOSE_FLUSH_RETRY_DELAYS[retry_index]
                    retry_index += 1
                    sleep_cancel = await wait_uninterruptible(delay)
                    if sleep_cancel is not None:
                        cancellation = sleep_cancel
        finally:
            try:
                await close_sqlite_async(self._db.close)
            except asyncio.CancelledError as error:
                cancellation = error
        if cancellation is not None:
            raise cancellation

    def _cancel_flush_timer(self) -> None:
        if self._flush_handle is not None:
            self._flush_handle.cancel()
            self._flush_handle = None

    def _arm_flush_timer(self) -> None:
        if self._flush_interval is None or self._flush_handle is not None:
            return
        loop = asyncio.get_running_loop()
        self._flush_handle = loop.call_later(
            self._flush_interval,
            self._trigger_scheduled_flush,
        )

    def _trigger_scheduled_flush(self) -> None:
        self._flush_handle = None
        if self._pending.is_empty() and self._inflight_flush is None:
            return
        if self._flush_task is not None and not self._flush_task.done():
            return
        self._flush_task = asyncio.create_task(self._background_flush())

    async def _background_flush(self) -> None:
        try:
            async with self._lock:
                await self._flush_locked()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Failed to flush buffered activity counters")
            if not self._pending.is_empty() or self._inflight_flush is not None:
                self._arm_flush_timer()

    def _run_inflight_batch(self, inflight: _InflightActivityFlush) -> None:
        inflight.started.set()
        try:
            self._apply_batch_sync(inflight.batch)
            inflight.succeeded = True
        except BaseException as error:
            inflight.error = error
            raise
        finally:
            inflight.done.set()

    def _on_inflight_done(self, inflight: _InflightActivityFlush) -> None:
        future = inflight.future
        if future is None or future.cancelled():
            return
        error = future.exception()
        if self._inflight_flush is not inflight:
            return
        if error is None:
            self._inflight_flush = None
            return
        self._arm_flush_timer()

    async def _settle_inflight_locked(self, *, suppress_error: bool = False) -> None:
        inflight = self._inflight_flush
        if inflight is None or inflight.future is None:
            return
        future = inflight.future
        if future.cancelled():
            if inflight.started.is_set() and not inflight.done.is_set():
                await asyncio.get_running_loop().run_in_executor(
                    None, inflight.done.wait
                )
            if self._inflight_flush is inflight:
                self._inflight_flush = None
                if not inflight.succeeded:
                    self._pending.merge_front(inflight.batch)
                    self._arm_flush_timer()
                    if not suppress_error and inflight.error is not None:
                        raise inflight.error
            return
        try:
            await asyncio.shield(future)
        except asyncio.CancelledError:
            raise
        except Exception:
            if self._inflight_flush is inflight:
                self._inflight_flush = None
                if not inflight.succeeded:
                    self._pending.merge_front(inflight.batch)
                    self._arm_flush_timer()
            if not suppress_error:
                raise
            return
        if self._inflight_flush is inflight:
            self._inflight_flush = None

    async def _flush_locked(self) -> None:
        self._cancel_flush_timer()
        await self._settle_inflight_locked(suppress_error=True)
        if self._pending.is_empty():
            return
        batch = self._pending
        inflight = _InflightActivityFlush(batch=batch)
        try:
            future = asyncio.get_running_loop().run_in_executor(
                None, self._run_inflight_batch, inflight
            )
        except BaseException:
            self._arm_flush_timer()
            raise
        self._pending = _PendingActivityBatch()
        inflight.future = future
        self._inflight_flush = inflight

        def _done(_fut: asyncio.Future[None], item: _InflightActivityFlush = inflight) -> None:
            self._on_inflight_done(item)

        future.add_done_callback(_done)
        await self._settle_inflight_locked()

    async def _run_sync(self, func: Callable[..., _T], *args: object) -> _T:
        async with self._lock:
            await self._flush_locked()
            return await finish_thread(func, *args)

    async def initialize(self) -> None:
        await self._run_sync(self._initialize_sync)

    async def delete_user_everywhere(self, user_id: int) -> None:
        await self._run_sync(self._delete_user_everywhere_sync, user_id)

    async def record_message(
        self,
        guild_id: int,
        date_utc: date,
        hour_utc: int,
        user_id: int,
        channel_id: int,
        thread_id: int | None,
        now_utc: datetime,
        *,
        emojis: Sequence[EmojiInfo] = (),
    ) -> None:
        async with self._lock:
            self._pending.add_message(
                guild_id,
                date_utc,
                hour_utc,
                user_id,
                channel_id,
                thread_id,
                now_utc,
                emojis,
            )
            if (
                self._flush_interval is None
                or self._pending.event_count >= MAX_BUFFERED_ACTIVITY_EVENTS
            ):
                await self._flush_locked()
            else:
                self._arm_flush_timer()

    async def record_emoji_reaction(
        self, guild_id: int, date_utc: date, channel_id: int, emoji: EmojiInfo, delta: int
    ) -> None:
        if delta not in {-1, 1}:
            raise ValueError("Reaction change must be -1 or 1")
        async with self._lock:
            self._pending.add_emoji_reaction(guild_id, date_utc, channel_id, emoji, delta)
            if (
                self._flush_interval is None
                or self._pending.event_count >= MAX_BUFFERED_ACTIVITY_EVENTS
            ):
                await self._flush_locked()
            else:
                self._arm_flush_timer()

    async def begin_emoji_tracking(self, guild_id: int, started_on: date) -> None:
        await self._run_sync(self._begin_emoji_tracking_sync, guild_id, started_on)

    async def get_emoji_report(
        self, guild_id: int, end_date_utc: date, catalog: Sequence[tuple[EmojiInfo, date]],
    ) -> list[EmojiUsageRate]:
        return await self._run_sync(self._get_emoji_report_sync, guild_id, end_date_utc, catalog)

    async def get_emoji_counts(
        self, guild_id: int, end_date_utc: date, days: int | None,
        channel_id: int | None = None,
    ) -> list[EmojiCount]:
        if days is not None and not 1 <= days <= EMOJI_HISTORY_DAYS:
            raise ValueError("Emoji range must be from 1 through 30 days")
        return await self._run_sync(
            self._get_emoji_counts_sync, guild_id, end_date_utc, days, channel_id
        )

    async def prune_emoji_history(self, guild_id: int, today: date) -> None:
        await self._run_sync(self._prune_emoji_history_sync, guild_id, today)

    async def delete_emoji_guild(self, guild_id: int) -> None:
        await self._run_sync(self._delete_emoji_guild_sync, guild_id)

    async def close_stale_days(
        self, guild_id: int, current_date_utc: date, member_count: int
    ) -> list[DailySummary]:
        return await self._run_sync(
            self._close_stale_days_sync, guild_id, current_date_utc, member_count
        )

    async def build_current_summary(
        self, guild_id: int, date_utc: date, member_count: int
    ) -> DailySummary | None:
        return await self._run_sync(
            self._build_summary_from_open_tables_sync, guild_id, date_utc, member_count
        )

    async def get_latest_summary(self, guild_id: int) -> DailySummary | None:
        return await self._run_sync(self._get_latest_summary_sync, guild_id)

    async def get_timeline(
        self, guild_id: int, end_date_utc: date, days: int
    ) -> list[TimelineDay]:
        return await self._run_sync(self._get_timeline_sync, guild_id, end_date_utc, days)

    async def get_timeline_top_channels(
        self, guild_id: int, end_date_utc: date, days: int, limit: int = 5
    ) -> list[TopChannel]:
        return await self._run_sync(
            self._get_timeline_top_channels_sync, guild_id, end_date_utc, days, limit
        )

    async def get_user_stats(
        self, guild_id: int, user_id: int, end_date_utc: date, days: int
    ) -> UserStats:
        return await self._run_sync(
            self._get_user_stats_sync, guild_id, user_id, end_date_utc, days
        )

    async def get_member_activity_summary(
        self,
        guild_id: int,
        user_id: int,
        *,
        start_date_utc: date,
        end_date_utc: date,
    ) -> dict:
        """Summarize retained observations, not a member's lifetime activity."""
        return await self._run_sync(
            self._get_member_activity_summary_sync,
            guild_id,
            user_id,
            start_date_utc,
            end_date_utc,
        )

    async def get_user_channel_stats(
        self,
        guild_id: int,
        user_id: int,
        channel_id: int,
        thread_id: int | None,
        include_threads: bool,
        end_date_utc: date,
        days: int,
    ) -> UserStats:
        return await self._run_sync(
            self._get_user_channel_stats_sync,
            guild_id,
            user_id,
            channel_id,
            thread_id,
            include_threads,
            end_date_utc,
            days,
        )

    async def get_user_channel_distribution(
        self,
        guild_id: int,
        user_id: int,
        end_date_utc: date,
        days: int,
        limit: int = 10,
    ) -> UserChannelDistribution:
        return await self._run_sync(
            self._get_user_channel_distribution_sync,
            guild_id,
            user_id,
            end_date_utc,
            days,
            limit,
        )

    async def get_channel_user_counts(
        self,
        guild_id: int,
        channel_id: int,
        thread_id: int | None,
        end_date_utc: date,
        days: int,
    ) -> list[ChannelUserCount]:
        return await self._run_sync(
            self._get_channel_user_counts_sync,
            guild_id,
            channel_id,
            thread_id,
            end_date_utc,
            days,
        )

    async def get_guild_user_counts(
        self,
        guild_id: int,
        end_date_utc: date,
        days: int,
        limit: int,
    ) -> list[ChannelUserCount]:
        return await self._run_sync(
            self._get_guild_user_counts_sync,
            guild_id,
            end_date_utc,
            days,
            limit,
        )

    async def get_channel_timeline(
        self,
        guild_id: int,
        channel_id: int,
        thread_id: int | None,
        end_date_utc: date,
        days: int,
    ) -> list[ChannelTimelineDay]:
        return await self._run_sync(
            self._get_channel_timeline_sync,
            guild_id,
            channel_id,
            thread_id,
            end_date_utc,
            days,
        )

    async def verify_open_day_consistency(
        self, guild_id: int, date_utc: date
    ) -> ActivityConsistencyReport:
        return await self._run_sync(
            self._verify_open_day_consistency_sync,
            guild_id,
            date_utc,
        )

    async def get_database_stats(self) -> ActivityDatabaseStats:
        return await self._run_sync(self._get_database_stats_sync)

    async def count_detail_rows_older_than(self, guild_id: int, cutoff_date_utc: date) -> int:
        return await self._run_sync(
            self._count_rows_older_than_sync,
            "activity_user_channel_day",
            guild_id,
            cutoff_date_utc,
        )

    async def prune_detail_rows_older_than(self, guild_id: int, cutoff_date_utc: date) -> int:
        return await self._run_sync(
            self._prune_rows_older_than_sync,
            "activity_user_channel_day",
            guild_id,
            cutoff_date_utc,
        )

    async def count_history_rows_older_than(
        self, guild_id: int, cutoff_date_utc: date
    ) -> tuple[int, int, int]:
        return await self._run_sync(
            self._count_history_rows_older_than_sync, guild_id, cutoff_date_utc
        )

    async def prune_history_rows_older_than(
        self, guild_id: int, cutoff_date_utc: date
    ) -> tuple[int, int, int]:
        return await self._run_sync(
            self._prune_history_rows_older_than_sync, guild_id, cutoff_date_utc
        )

    async def delete_history_for_date(self, guild_id: int, date_utc: date) -> tuple[int, int, int]:
        return await self._run_sync(
            self._delete_history_for_date_sync, guild_id, date_utc
        )

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with self._db.transaction() as conn:
            yield conn

    def _delete_user_everywhere_sync(self, user_id: int) -> None:
        with self._connection() as conn:
            conn.execute(
                "DELETE FROM activity_user_channel_day WHERE user_id = ?",
                (user_id,),
            )
            conn.execute(
                "DELETE FROM activity_user_day WHERE user_id = ?",
                (user_id,),
            )

    def _initialize_sync(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._connection() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS activity_open_day (
                    guild_id INTEGER PRIMARY KEY,
                    date_utc TEXT NOT NULL,
                    started_at_utc TEXT NOT NULL,
                    last_seen_at_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS activity_user_day (
                    guild_id INTEGER NOT NULL,
                    date_utc TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    message_count INTEGER NOT NULL,
                    PRIMARY KEY (guild_id, date_utc, user_id)
                );

                CREATE TABLE IF NOT EXISTS activity_channel_day (
                    guild_id INTEGER NOT NULL,
                    date_utc TEXT NOT NULL,
                    channel_id INTEGER NOT NULL,
                    thread_id INTEGER NOT NULL,
                    message_count INTEGER NOT NULL,
                    PRIMARY KEY (guild_id, date_utc, channel_id, thread_id)
                );

                CREATE TABLE IF NOT EXISTS activity_hour_day (
                    guild_id INTEGER NOT NULL,
                    date_utc TEXT NOT NULL,
                    hour_utc INTEGER NOT NULL,
                    message_count INTEGER NOT NULL,
                    PRIMARY KEY (guild_id, date_utc, hour_utc)
                );

                CREATE TABLE IF NOT EXISTS activity_daily_summary (
                    guild_id INTEGER NOT NULL,
                    date_utc TEXT NOT NULL,
                    total_messages INTEGER NOT NULL,
                    active_users INTEGER NOT NULL,
                    member_count_at_close INTEGER NOT NULL,
                    users_10_plus INTEGER NOT NULL,
                    users_50_plus INTEGER NOT NULL,
                    users_100_plus INTEGER NOT NULL,
                    channels_with_activity INTEGER NOT NULL,
                    peak_hour_utc INTEGER,
                    messages_per_active_user REAL NOT NULL,
                    created_at_utc TEXT NOT NULL,
                    PRIMARY KEY (guild_id, date_utc)
                );

                CREATE TABLE IF NOT EXISTS activity_daily_top_channels (
                    guild_id INTEGER NOT NULL,
                    date_utc TEXT NOT NULL,
                    channel_id INTEGER NOT NULL,
                    message_count INTEGER NOT NULL,
                    rank INTEGER NOT NULL,
                    PRIMARY KEY (guild_id, date_utc, rank)
                );

                CREATE TABLE IF NOT EXISTS activity_daily_channel_summary (
                    guild_id INTEGER NOT NULL,
                    date_utc TEXT NOT NULL,
                    channel_id INTEGER NOT NULL,
                    thread_id INTEGER NOT NULL,
                    message_count INTEGER NOT NULL,
                    PRIMARY KEY (guild_id, date_utc, channel_id, thread_id)
                );

                CREATE TABLE IF NOT EXISTS activity_user_channel_day (
                    guild_id INTEGER NOT NULL,
                    date_utc TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    channel_id INTEGER NOT NULL,
                    thread_id INTEGER NOT NULL,
                    message_count INTEGER NOT NULL,
                    PRIMARY KEY (guild_id, date_utc, user_id, channel_id, thread_id)
                );

                CREATE INDEX IF NOT EXISTS idx_activity_user_channel_day_lookup
                    ON activity_user_channel_day (guild_id, user_id, date_utc);
                CREATE INDEX IF NOT EXISTS idx_activity_user_channel_day_channel_lookup
                    ON activity_user_channel_day (guild_id, channel_id, date_utc);
                CREATE INDEX IF NOT EXISTS idx_activity_daily_summary_date
                    ON activity_daily_summary (guild_id, date_utc);
                CREATE INDEX IF NOT EXISTS idx_activity_daily_top_channels_date
                    ON activity_daily_top_channels (guild_id, date_utc);
                CREATE INDEX IF NOT EXISTS idx_activity_daily_channel_summary_lookup
                    ON activity_daily_channel_summary (guild_id, channel_id, date_utc);

                  CREATE TABLE IF NOT EXISTS activity_emoji_metadata (
                      guild_id INTEGER NOT NULL,
                      emoji_id INTEGER NOT NULL,
                      name TEXT NOT NULL,
                      animated INTEGER NOT NULL,
                      PRIMARY KEY (guild_id, emoji_id)
                  );
                  CREATE TABLE IF NOT EXISTS activity_emoji_day (
                      guild_id INTEGER NOT NULL,
                      date_utc TEXT NOT NULL,
                      channel_id INTEGER NOT NULL,
                      emoji_id INTEGER NOT NULL,
                      message_uses INTEGER NOT NULL,
                      reaction_delta INTEGER NOT NULL,
                      PRIMARY KEY (guild_id, date_utc, channel_id, emoji_id)
                  );
                  CREATE TABLE IF NOT EXISTS activity_emoji_total (
                      guild_id INTEGER NOT NULL,
                      channel_id INTEGER NOT NULL,
                      emoji_id INTEGER NOT NULL,
                      message_uses INTEGER NOT NULL,
                      reaction_delta INTEGER NOT NULL,
                      PRIMARY KEY (guild_id, channel_id, emoji_id)
                  );
                  CREATE TABLE IF NOT EXISTS activity_daily_emoji (
                      guild_id INTEGER NOT NULL,
                      date_utc TEXT NOT NULL,
                      emoji_id INTEGER NOT NULL,
                      name TEXT NOT NULL,
                      animated INTEGER NOT NULL,
                      PRIMARY KEY (guild_id, date_utc),
                      FOREIGN KEY (guild_id, date_utc)
                          REFERENCES activity_daily_summary (guild_id, date_utc)
                          ON DELETE CASCADE
                  );
                  CREATE TABLE IF NOT EXISTS activity_emoji_tracking (
                      guild_id INTEGER PRIMARY KEY,
                      started_on TEXT NOT NULL
                  );
                """
            )

    def _apply_batch_sync(self, batch: _PendingActivityBatch) -> None:
        with self._connection() as conn:
            if batch.emoji_tracking:
                conn.executemany(
                    "INSERT INTO activity_emoji_tracking VALUES (?, ?) "
                    "ON CONFLICT(guild_id) DO NOTHING",
                    [
                        (guild_id, started_on.isoformat())
                        for guild_id, started_on in batch.emoji_tracking.items()
                    ],
                )
            if batch.open_day_started:
                conn.executemany(
                    """
                    INSERT INTO activity_open_day VALUES (?, ?, ?, ?)
                    ON CONFLICT(guild_id) DO NOTHING
                    """,
                    [
                        (guild_id, date_key, started_at, started_at)
                        for guild_id, (date_key, started_at) in batch.open_day_started.items()
                    ],
                )
            if batch.open_day_messages:
                conn.executemany(
                    """
                    INSERT INTO activity_open_day
                        (guild_id, date_utc, started_at_utc, last_seen_at_utc)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(guild_id) DO UPDATE SET
                        date_utc = excluded.date_utc,
                        last_seen_at_utc = excluded.last_seen_at_utc
                    """,
                    [
                        (guild_id, date_key, started_at, last_seen)
                        for guild_id, (date_key, started_at, last_seen)
                        in batch.open_day_messages.items()
                    ],
                )
            if batch.user_day:
                conn.executemany(
                    """
                    INSERT INTO activity_user_day (guild_id, date_utc, user_id, message_count)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(guild_id, date_utc, user_id) DO UPDATE SET
                        message_count = message_count + excluded.message_count
                    """,
                    [(*key, count) for key, count in batch.user_day.items()],
                )
            if batch.channel_day:
                conn.executemany(
                    """
                    INSERT INTO activity_channel_day
                        (guild_id, date_utc, channel_id, thread_id, message_count)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(guild_id, date_utc, channel_id, thread_id) DO UPDATE SET
                        message_count = message_count + excluded.message_count
                    """,
                    [(*key, count) for key, count in batch.channel_day.items()],
                )
            if batch.hour_day:
                conn.executemany(
                    """
                    INSERT INTO activity_hour_day (guild_id, date_utc, hour_utc, message_count)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(guild_id, date_utc, hour_utc) DO UPDATE SET
                        message_count = message_count + excluded.message_count
                    """,
                    [(*key, count) for key, count in batch.hour_day.items()],
                )
            if batch.user_channel_day:
                conn.executemany(
                    """
                    INSERT INTO activity_user_channel_day
                        (guild_id, date_utc, user_id, channel_id, thread_id, message_count)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(guild_id, date_utc, user_id, channel_id, thread_id) DO UPDATE SET
                        message_count = message_count + excluded.message_count
                    """,
                    [(*key, count) for key, count in batch.user_channel_day.items()],
                )
            if batch.emoji_metadata:
                conn.executemany(
                    """
                    INSERT INTO activity_emoji_metadata VALUES (?, ?, ?, ?)
                    ON CONFLICT(guild_id, emoji_id) DO UPDATE SET
                        name = excluded.name, animated = excluded.animated
                    """,
                    [
                        (guild_id, emoji_id, name, animated)
                        for (guild_id, emoji_id), (name, animated) in batch.emoji_metadata.items()
                    ],
                )
            if batch.emoji_day:
                conn.executemany(
                    """
                    INSERT INTO activity_emoji_day VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(guild_id, date_utc, channel_id, emoji_id) DO UPDATE SET
                        message_uses = message_uses + excluded.message_uses,
                        reaction_delta = reaction_delta + excluded.reaction_delta
                    """,
                    [
                        (*key, counts[0], counts[1])
                        for key, counts in batch.emoji_day.items()
                    ],
                )
            if batch.emoji_total:
                conn.executemany(
                    """
                    INSERT INTO activity_emoji_total VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(guild_id, channel_id, emoji_id) DO UPDATE SET
                        message_uses = message_uses + excluded.message_uses,
                        reaction_delta = reaction_delta + excluded.reaction_delta
                    """,
                    [
                        (*key, counts[0], counts[1])
                        for key, counts in batch.emoji_total.items()
                    ],
                )

    def _begin_emoji_tracking_with_conn(
        self, conn: sqlite3.Connection, guild_id: int, started_on: date,
    ) -> None:
        conn.execute(
            "INSERT INTO activity_emoji_tracking VALUES (?, ?) ON CONFLICT(guild_id) DO NOTHING",
            (guild_id, started_on.isoformat()),
        )

    def _begin_emoji_tracking_sync(self, guild_id: int, started_on: date) -> None:
        with self._connection() as conn:
            self._begin_emoji_tracking_with_conn(conn, guild_id, started_on)

    def _get_emoji_report_sync(
        self, guild_id: int, end_date: date, catalog: Sequence[tuple[EmojiInfo, date]],
    ) -> list[EmojiUsageRate]:
        with self._connection() as conn:
            self._begin_emoji_tracking_with_conn(conn, guild_id, end_date)
            started_on = date.fromisoformat(conn.execute(
                "SELECT started_on FROM activity_emoji_tracking WHERE guild_id = ?", (guild_id,),
            ).fetchone()[0])
            counts = {
                row.emoji_id: row
                for row in self._emoji_counts_with_conn(conn, guild_id, end_date, None)
            }
        rows = []
        for emoji, created_on in catalog:
            usage = counts.get(emoji.emoji_id, EmojiCount(emoji, 0, 0))
            # The live catalog supplies current names, including unused emoji.
            usage = EmojiCount(emoji, usage.message_uses, usage.reaction_uses)
            tracked_since = max(started_on, created_on)
            tracked_days = max(1, (end_date - tracked_since).days + 1)
            rows.append(EmojiUsageRate(usage, tracked_since, tracked_days, usage.total / tracked_days))
        return sorted(rows, key=lambda row: (
            row.uses_per_day, row.usage.total,
            row.usage.emoji.name.casefold(), row.usage.emoji_id,
        ))

    def _get_emoji_counts_sync(
        self, guild_id: int, end_date: date, days: int | None, channel_id: int | None,
    ) -> list[EmojiCount]:
        with self._connection() as conn:
            return self._emoji_counts_with_conn(conn, guild_id, end_date, days, channel_id)

    def _emoji_counts_with_conn(
        self, conn: sqlite3.Connection, guild_id: int, end_date: date,
        days: int | None, channel_id: int | None = None,
    ) -> list[EmojiCount]:
        table = "activity_emoji_total" if days is None else "activity_emoji_day"
        filters = ["c.guild_id = ?"]
        parameters: list[int | str] = [guild_id]
        if days is not None:
            filters.append("c.date_utc BETWEEN ? AND ?")
            parameters.extend([
                (end_date - timedelta(days=days - 1)).isoformat(), end_date.isoformat(),
            ])
        if channel_id is not None:
            filters.append("c.channel_id = ?")
            parameters.append(channel_id)
        rows = conn.execute(
            f"""
            SELECT c.emoji_id, m.name, m.animated, SUM(c.message_uses) AS messages,
                   MAX(0, SUM(c.reaction_delta)) AS reactions
            FROM {table} c JOIN activity_emoji_metadata m
                ON m.guild_id = c.guild_id AND m.emoji_id = c.emoji_id
            WHERE {' AND '.join(filters)}
            GROUP BY c.emoji_id
            HAVING messages + reactions > 0
            ORDER BY messages + reactions DESC, c.emoji_id ASC
            """,
            parameters,
        ).fetchall()
        return [
            EmojiCount(EmojiInfo(int(row[0]), str(row[1]), bool(row[2])), int(row[3]), int(row[4]))
            for row in rows
        ]

    def _prune_emoji_history_sync(self, guild_id: int, today: date) -> None:
        with self._connection() as conn:
            conn.execute(
                "DELETE FROM activity_emoji_day WHERE guild_id = ? AND date_utc < ?",
                (guild_id, (today - timedelta(days=EMOJI_HISTORY_DAYS - 1)).isoformat()),
            )

    def _delete_emoji_guild_sync(self, guild_id: int) -> None:
        with self._connection() as conn:
            for table in EMOJI_ACTIVITY_TABLES:
                conn.execute(f"DELETE FROM {table} WHERE guild_id = ?", (guild_id,))

    def _close_stale_days_sync(
        self, guild_id: int, current_date_utc: date, member_count: int
    ) -> list[DailySummary]:
        current_key = current_date_utc.isoformat()
        closed: list[DailySummary] = []
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT date_utc
                FROM activity_open_day
                WHERE guild_id = ? AND date_utc < ?
                ORDER BY date_utc ASC
                """,
                (guild_id, current_key),
            ).fetchall()
            for row in rows:
                day = date.fromisoformat(str(row[0]))
                summary = self._build_summary_from_open_tables_with_conn(
                    conn, guild_id, day, member_count
                )
                if summary is not None:
                    self._save_daily_summary_with_conn(conn, guild_id, summary)
                    closed.append(summary)
                self._delete_strict_daily_rows_with_conn(conn, guild_id, day)

            if rows:
                now_key = datetime.utcnow().isoformat()
                conn.execute(
                    """
                    UPDATE activity_open_day
                    SET date_utc = ?, started_at_utc = ?, last_seen_at_utc = ?
                    WHERE guild_id = ?
                    """,
                    (current_key, now_key, now_key, guild_id),
                )
        return closed

    def _build_summary_from_open_tables_sync(
        self, guild_id: int, date_utc: date, member_count: int
    ) -> DailySummary | None:
        with self._connection() as conn:
            return self._build_summary_from_open_tables_with_conn(
                conn, guild_id, date_utc, member_count
            )

    def _build_summary_from_open_tables_with_conn(
        self, conn: sqlite3.Connection, guild_id: int, date_utc: date, member_count: int
    ) -> DailySummary | None:
        date_key = date_utc.isoformat()
        row = conn.execute(
            """
            SELECT
                COALESCE(SUM(message_count), 0),
                COUNT(*),
                SUM(CASE WHEN message_count >= 10 THEN 1 ELSE 0 END),
                SUM(CASE WHEN message_count >= 50 THEN 1 ELSE 0 END),
                SUM(CASE WHEN message_count >= 100 THEN 1 ELSE 0 END)
            FROM activity_user_day
            WHERE guild_id = ? AND date_utc = ?
            """,
            (guild_id, date_key),
        ).fetchone()
        total_messages = int(row[0] or 0)
        active_users = int(row[1] or 0)
        emoji_counts = self._emoji_counts_with_conn(conn, guild_id, date_utc, 1)
        emoji_of_day = emoji_counts[0].emoji if emoji_counts else None
        if total_messages == 0 and active_users == 0 and emoji_of_day is None:
            return None

        channel_count_row = conn.execute(
            """
            SELECT COUNT(DISTINCT channel_id)
            FROM activity_channel_day
            WHERE guild_id = ? AND date_utc = ?
            """,
            (guild_id, date_key),
        ).fetchone()
        peak_hour_row = conn.execute(
            """
            SELECT hour_utc
            FROM activity_hour_day
            WHERE guild_id = ? AND date_utc = ?
            ORDER BY message_count DESC, hour_utc ASC
            LIMIT 1
            """,
            (guild_id, date_key),
        ).fetchone()
        top_rows = conn.execute(
            """
            SELECT channel_id, SUM(message_count) AS total
            FROM activity_channel_day
            WHERE guild_id = ? AND date_utc = ?
            GROUP BY channel_id
            ORDER BY total DESC, channel_id ASC
            LIMIT 5
            """,
            (guild_id, date_key),
        ).fetchall()
        top_channels = [
            TopChannel(channel_id=int(channel_id), message_count=int(count), rank=index + 1)
            for index, (channel_id, count) in enumerate(top_rows)
        ]
        return DailySummary(
            date_utc=date_utc,
            total_messages=total_messages,
            active_users=active_users,
            member_count_at_close=max(0, int(member_count or 0)),
            users_10_plus=int(row[2] or 0),
            users_50_plus=int(row[3] or 0),
            users_100_plus=int(row[4] or 0),
            channels_with_activity=int(channel_count_row[0] or 0),
            peak_hour_utc=int(peak_hour_row[0]) if peak_hour_row else None,
            messages_per_active_user=(
                float(total_messages) / float(active_users) if active_users else 0.0
            ),
            top_channels=top_channels,
            emoji_of_day=emoji_of_day,
        )

    def _save_daily_summary_with_conn(
        self, conn: sqlite3.Connection, guild_id: int, summary: DailySummary
    ) -> None:
        date_key = summary.date_utc.isoformat()
        conn.execute(
            """
            INSERT INTO activity_daily_summary (
                guild_id, date_utc, total_messages, active_users, member_count_at_close,
                users_10_plus, users_50_plus, users_100_plus, channels_with_activity,
                peak_hour_utc, messages_per_active_user, created_at_utc
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, date_utc) DO UPDATE SET
                total_messages = excluded.total_messages,
                active_users = excluded.active_users,
                member_count_at_close = excluded.member_count_at_close,
                users_10_plus = excluded.users_10_plus,
                users_50_plus = excluded.users_50_plus,
                users_100_plus = excluded.users_100_plus,
                channels_with_activity = excluded.channels_with_activity,
                peak_hour_utc = excluded.peak_hour_utc,
                messages_per_active_user = excluded.messages_per_active_user,
                created_at_utc = excluded.created_at_utc
            """,
            (
                guild_id,
                date_key,
                summary.total_messages,
                summary.active_users,
                summary.member_count_at_close,
                summary.users_10_plus,
                summary.users_50_plus,
                summary.users_100_plus,
                summary.channels_with_activity,
                summary.peak_hour_utc,
                summary.messages_per_active_user,
                datetime.utcnow().isoformat(),
            ),
        )
        conn.execute(
            "DELETE FROM activity_daily_top_channels WHERE guild_id = ? AND date_utc = ?",
            (guild_id, date_key),
        )
        conn.execute(
            "DELETE FROM activity_daily_emoji WHERE guild_id = ? AND date_utc = ?",
            (guild_id, date_key),
        )
        if summary.emoji_of_day is not None:
            emoji = summary.emoji_of_day
            conn.execute(
                "INSERT INTO activity_daily_emoji VALUES (?, ?, ?, ?, ?)",
                (guild_id, date_key, emoji.emoji_id, emoji.name, int(emoji.animated)),
            )
        conn.executemany(
            """
            INSERT INTO activity_daily_top_channels
                (guild_id, date_utc, channel_id, message_count, rank)
            VALUES (?, ?, ?, ?, ?)
            """,
            [
                (guild_id, date_key, top.channel_id, top.message_count, top.rank)
                for top in summary.top_channels
            ],
        )
        conn.execute(
            "DELETE FROM activity_daily_channel_summary WHERE guild_id = ? AND date_utc = ?",
            (guild_id, date_key),
        )
        conn.execute(
            """
            INSERT INTO activity_daily_channel_summary
                (guild_id, date_utc, channel_id, thread_id, message_count)
            SELECT guild_id, date_utc, channel_id, thread_id, message_count
            FROM activity_channel_day
            WHERE guild_id = ? AND date_utc = ?
            """,
            (guild_id, date_key),
        )

    def _delete_strict_daily_rows_with_conn(
        self, conn: sqlite3.Connection, guild_id: int, date_utc: date
    ) -> None:
        date_key = date_utc.isoformat()
        for table in CACHE_ACTIVITY_TABLES:
            conn.execute(
                f"DELETE FROM {table} WHERE guild_id = ? AND date_utc = ?",
                (guild_id, date_key),
            )

    def _get_latest_summary_sync(self, guild_id: int) -> DailySummary | None:
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT date_utc
                FROM activity_daily_summary
                WHERE guild_id = ?
                ORDER BY date_utc DESC
                LIMIT 1
                """,
                (guild_id,),
            ).fetchone()
            if row is None:
                return None
            return self._load_daily_summary_with_conn(conn, guild_id, date.fromisoformat(row[0]))

    def _get_timeline_sync(
        self, guild_id: int, end_date_utc: date, days: int
    ) -> list[TimelineDay]:
        with self._connection() as conn:
            timeline: list[TimelineDay] = []
            for offset in range(days):
                day = end_date_utc.fromordinal(end_date_utc.toordinal() - offset)
                timeline.append(
                    TimelineDay(day, self._load_daily_summary_with_conn(conn, guild_id, day))
                )
            return timeline

    def _load_daily_summary_with_conn(
        self, conn: sqlite3.Connection, guild_id: int, date_utc: date
    ) -> DailySummary | None:
        date_key = date_utc.isoformat()
        row = conn.execute(
            """
            SELECT total_messages, active_users, member_count_at_close, users_10_plus,
                   users_50_plus, users_100_plus, channels_with_activity,
                   peak_hour_utc, messages_per_active_user
            FROM activity_daily_summary
            WHERE guild_id = ? AND date_utc = ?
            """,
            (guild_id, date_key),
        ).fetchone()
        if row is None:
            return None
        emoji_row = conn.execute(
            "SELECT emoji_id, name, animated FROM activity_daily_emoji "
            "WHERE guild_id = ? AND date_utc = ?",
            (guild_id, date_key),
        ).fetchone()
        top_rows = conn.execute(
            """
            SELECT channel_id, message_count, rank
            FROM activity_daily_top_channels
            WHERE guild_id = ? AND date_utc = ?
            ORDER BY rank ASC
            """,
            (guild_id, date_key),
        ).fetchall()
        return DailySummary(
            date_utc=date_utc,
            total_messages=int(row[0]),
            active_users=int(row[1]),
            member_count_at_close=int(row[2]),
            users_10_plus=int(row[3]),
            users_50_plus=int(row[4]),
            users_100_plus=int(row[5]),
            channels_with_activity=int(row[6]),
            peak_hour_utc=int(row[7]) if row[7] is not None else None,
            messages_per_active_user=float(row[8]),
            top_channels=[
                TopChannel(int(channel_id), int(count), int(rank))
                for channel_id, count, rank in top_rows
            ],
            emoji_of_day=(
                EmojiInfo(int(emoji_row[0]), str(emoji_row[1]), bool(emoji_row[2]))
                if emoji_row is not None else None
            ),
        )

    def _get_timeline_top_channels_sync(
        self, guild_id: int, end_date_utc: date, days: int, limit: int
    ) -> list[TopChannel]:
        start = date.fromordinal(end_date_utc.toordinal() - days + 1).isoformat()
        end = end_date_utc.isoformat()
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT channel_id, SUM(message_count) AS total
                FROM activity_daily_channel_summary
                WHERE guild_id = ? AND date_utc BETWEEN ? AND ?
                GROUP BY channel_id
                ORDER BY total DESC, channel_id ASC
                LIMIT ?
                """,
                (guild_id, start, end, limit),
            ).fetchall()
            if not rows:
                rows = conn.execute(
                    """
                    SELECT channel_id, SUM(message_count) AS total
                    FROM activity_daily_top_channels
                    WHERE guild_id = ? AND date_utc BETWEEN ? AND ?
                    GROUP BY channel_id
                    ORDER BY total DESC, channel_id ASC
                    LIMIT ?
                    """,
                    (guild_id, start, end, limit),
                ).fetchall()
        return [
            TopChannel(int(channel_id), int(count), index + 1)
            for index, (channel_id, count) in enumerate(rows)
        ]

    def _get_member_activity_summary_sync(
        self, guild_id: int, user_id: int, start_date_utc: date, end_date_utc: date
    ) -> dict:
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT SUM(message_count), COUNT(DISTINCT date_utc), COUNT(DISTINCT channel_id)
                FROM activity_user_channel_day
                WHERE guild_id = ? AND user_id = ? AND date_utc BETWEEN ? AND ?
                """,
                (guild_id, user_id, start_date_utc.isoformat(), end_date_utc.isoformat()),
            ).fetchone()
        return {
            "messages": row[0],
            "active_days": row[1] if row[0] is not None else None,
            "distinct_channels": row[2] if row[0] is not None else None,
            "availability": "observed" if row[0] is not None else "no_data",
            # Sparse counters do not establish uninterrupted collection, even
            # when a retained guild summary exists for every day in the window.
            "coverage": "unknown",
        }

    def _get_user_stats_sync(
        self, guild_id: int, user_id: int, end_date_utc: date, days: int
    ) -> UserStats:
        start_date = date.fromordinal(end_date_utc.toordinal() - days + 1)
        start = start_date.isoformat()
        end = end_date_utc.isoformat()
        with self._connection() as conn:
            count_rows = conn.execute(
                """
                SELECT date_utc, SUM(message_count)
                FROM activity_user_channel_day
                WHERE guild_id = ? AND user_id = ? AND date_utc BETWEEN ? AND ?
                GROUP BY date_utc
                """,
                (guild_id, user_id, start, end),
            ).fetchall()
            counts = {date.fromisoformat(row[0]): int(row[1]) for row in count_rows}
            available_days = self._load_available_detail_days(conn, guild_id, start_date, end_date_utc)
            date_rows: list[tuple[date, int | None]] = []
            for offset in range(days):
                day = date.fromordinal(end_date_utc.toordinal() - offset)
                if day in counts:
                    value: int | None = counts[day]
                elif day in available_days:
                    value = 0
                else:
                    value = None
                date_rows.append((day, value))

            top_rows = conn.execute(
                """
                SELECT channel_id, SUM(message_count) AS total
                FROM activity_user_channel_day
                WHERE guild_id = ? AND user_id = ? AND date_utc BETWEEN ? AND ?
                GROUP BY channel_id
                ORDER BY total DESC, channel_id ASC
                LIMIT 3
                """,
                (guild_id, user_id, start, end),
            ).fetchall()

        numeric_counts = [value for _, value in date_rows if value is not None]
        total_messages = sum(numeric_counts)
        active_days = sum(1 for value in numeric_counts if value > 0)
        return UserStats(
            date_rows=date_rows,
            total_messages=total_messages,
            active_days=active_days,
            average_per_active_day=(
                float(total_messages) / float(active_days) if active_days else 0.0
            ),
            top_channels=[
                TopChannel(int(channel_id), int(count), index + 1)
                for index, (channel_id, count) in enumerate(top_rows)
            ],
        )

    def _get_user_channel_stats_sync(
        self,
        guild_id: int,
        user_id: int,
        channel_id: int,
        thread_id: int | None,
        include_threads: bool,
        end_date_utc: date,
        days: int,
    ) -> UserStats:
        start_date = date.fromordinal(end_date_utc.toordinal() - days + 1)
        start = start_date.isoformat()
        end = end_date_utc.isoformat()
        channel_filter, channel_params = self._user_channel_filter(
            channel_id, thread_id, include_threads
        )
        with self._connection() as conn:
            count_rows = conn.execute(
                f"""
                SELECT date_utc, SUM(message_count)
                FROM activity_user_channel_day
                WHERE guild_id = ? AND user_id = ? {channel_filter}
                    AND date_utc BETWEEN ? AND ?
                GROUP BY date_utc
                """,
                (guild_id, user_id, *channel_params, start, end),
            ).fetchall()
            counts = {date.fromisoformat(row[0]): int(row[1]) for row in count_rows}
            available_days = self._load_available_detail_days(conn, guild_id, start_date, end_date_utc)
            date_rows: list[tuple[date, int | None]] = []
            for offset in range(days):
                day = date.fromordinal(end_date_utc.toordinal() - offset)
                if day in counts:
                    value: int | None = counts[day]
                elif day in available_days:
                    value = 0
                else:
                    value = None
                date_rows.append((day, value))

        numeric_counts = [value for _, value in date_rows if value is not None]
        total_messages = sum(numeric_counts)
        active_days = sum(1 for value in numeric_counts if value > 0)
        return UserStats(
            date_rows=date_rows,
            total_messages=total_messages,
            active_days=active_days,
            average_per_active_day=(
                float(total_messages) / float(active_days) if active_days else 0.0
            ),
            top_channels=[],
        )

    def _get_user_channel_distribution_sync(
        self,
        guild_id: int,
        user_id: int,
        end_date_utc: date,
        days: int,
        limit: int,
    ) -> UserChannelDistribution:
        start_date = date.fromordinal(end_date_utc.toordinal() - days + 1)
        start = start_date.isoformat()
        end = end_date_utc.isoformat()
        with self._connection() as conn:
            location_rows = conn.execute(
                """
                SELECT channel_id, thread_id, SUM(message_count) AS total
                FROM activity_user_channel_day
                WHERE guild_id = ? AND user_id = ? AND date_utc BETWEEN ? AND ?
                GROUP BY channel_id, thread_id
                ORDER BY total DESC, channel_id ASC, thread_id ASC
                """,
                (guild_id, user_id, start, end),
            ).fetchall()
            daily_rows = conn.execute(
                """
                WITH daily_locations AS (
                    SELECT
                        date_utc,
                        channel_id,
                        thread_id,
                        SUM(message_count) AS location_total
                    FROM activity_user_channel_day
                    WHERE guild_id = ? AND user_id = ? AND date_utc BETWEEN ? AND ?
                    GROUP BY date_utc, channel_id, thread_id
                ),
                daily_totals AS (
                    SELECT date_utc, SUM(location_total) AS day_total
                    FROM daily_locations
                    GROUP BY date_utc
                ),
                ranked AS (
                    SELECT
                        daily_locations.date_utc,
                        daily_totals.day_total,
                        daily_locations.channel_id,
                        daily_locations.thread_id,
                        daily_locations.location_total,
                        ROW_NUMBER() OVER (
                            PARTITION BY daily_locations.date_utc
                            ORDER BY daily_locations.location_total DESC,
                                daily_locations.channel_id ASC,
                                daily_locations.thread_id ASC
                        ) AS rank
                    FROM daily_locations
                    JOIN daily_totals USING (date_utc)
                )
                SELECT date_utc, day_total, channel_id, thread_id, location_total
                FROM ranked
                WHERE rank = 1
                """,
                (guild_id, user_id, start, end),
            ).fetchall()
            available_days = self._load_available_detail_days(conn, guild_id, start_date, end_date_utc)

        daily = {
            date.fromisoformat(row[0]): (
                int(row[1]),
                int(row[2]),
                self._external_thread_id(int(row[3])),
                int(row[4]),
            )
            for row in daily_rows
        }
        date_rows: list[DailyDominantLocation] = []
        for offset in range(days):
            day = date.fromordinal(end_date_utc.toordinal() - offset)
            if day in daily:
                total, top_channel_id, top_thread_id, location_total = daily[day]
                date_rows.append(
                    DailyDominantLocation(
                        date_utc=day,
                        total_messages=total,
                        channel_id=top_channel_id,
                        thread_id=top_thread_id,
                        location_messages=location_total,
                    )
                )
            elif day in available_days:
                date_rows.append(
                    DailyDominantLocation(
                        date_utc=day,
                        total_messages=0,
                        channel_id=None,
                        thread_id=None,
                        location_messages=None,
                    )
                )
            else:
                date_rows.append(
                    DailyDominantLocation(
                        date_utc=day,
                        total_messages=None,
                        channel_id=None,
                        thread_id=None,
                        location_messages=None,
                    )
                )

        top_locations = [
            ActivityLocation(
                channel_id=int(channel_id),
                thread_id=self._external_thread_id(int(thread_id)),
                message_count=int(count),
                rank=index + 1,
            )
            for index, (channel_id, thread_id, count) in enumerate(location_rows[:limit])
        ]
        numeric_counts = [row.total_messages for row in date_rows if row.total_messages is not None]
        total_messages = sum(numeric_counts)
        active_days = sum(1 for value in numeric_counts if value > 0)
        return UserChannelDistribution(
            date_rows=date_rows,
            total_messages=total_messages,
            active_days=active_days,
            locations_used=len(location_rows),
            top_locations=top_locations,
        )

    def _user_channel_filter(
        self, channel_id: int, thread_id: int | None, include_threads: bool
    ) -> tuple[str, tuple[int, ...]]:
        if thread_id is not None:
            return "AND channel_id = ? AND thread_id = ?", (channel_id, thread_id)
        if include_threads:
            return "AND channel_id = ?", (channel_id,)
        return "AND channel_id = ? AND thread_id = ?", (channel_id, NO_THREAD_ID)

    def _external_thread_id(self, thread_id: int) -> int | None:
        return None if thread_id == NO_THREAD_ID else thread_id

    def _load_available_detail_days(
        self,
        conn: sqlite3.Connection,
        guild_id: int,
        start_date: date,
        end_date: date,
    ) -> set[date]:
        start = start_date.isoformat()
        end = end_date.isoformat()
        rows = conn.execute(
            """
            SELECT date_utc
            FROM activity_daily_summary
            WHERE guild_id = ? AND date_utc BETWEEN ? AND ?
            UNION
            SELECT date_utc
            FROM activity_open_day
            WHERE guild_id = ? AND date_utc BETWEEN ? AND ?
            UNION
            SELECT DISTINCT date_utc
            FROM activity_user_channel_day
            WHERE guild_id = ? AND date_utc BETWEEN ? AND ?
            """,
            (guild_id, start, end, guild_id, start, end, guild_id, start, end),
        ).fetchall()
        return {date.fromisoformat(row[0]) for row in rows}

    def _get_channel_user_counts_sync(
        self,
        guild_id: int,
        channel_id: int,
        thread_id: int | None,
        end_date_utc: date,
        days: int,
    ) -> list[ChannelUserCount]:
        start = date.fromordinal(end_date_utc.toordinal() - days + 1).isoformat()
        end = end_date_utc.isoformat()
        params: tuple[object, ...]
        thread_filter = ""
        if thread_id is not None:
            thread_filter = "AND thread_id = ?"
            params = (guild_id, channel_id, thread_id, start, end)
        else:
            params = (guild_id, channel_id, start, end)
        with self._connection() as conn:
            rows = conn.execute(
                f"""
                SELECT user_id, SUM(message_count) AS total
                FROM activity_user_channel_day
                WHERE guild_id = ? AND channel_id = ? {thread_filter} AND date_utc BETWEEN ? AND ?
                GROUP BY user_id
                ORDER BY total DESC, user_id ASC
                """,
                params,
            ).fetchall()
        return [ChannelUserCount(int(user_id), int(count)) for user_id, count in rows]

    def _get_guild_user_counts_sync(
        self,
        guild_id: int,
        end_date_utc: date,
        days: int,
        limit: int,
    ) -> list[ChannelUserCount]:
        start = date.fromordinal(end_date_utc.toordinal() - days + 1).isoformat()
        end = end_date_utc.isoformat()
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT user_id, SUM(message_count) AS total
                FROM activity_user_channel_day
                WHERE guild_id = ? AND date_utc BETWEEN ? AND ?
                GROUP BY user_id
                ORDER BY total DESC, user_id ASC
                LIMIT ?
                """,
                (guild_id, start, end, limit),
            ).fetchall()
        return [ChannelUserCount(int(user_id), int(count)) for user_id, count in rows]

    def _get_channel_timeline_sync(
        self,
        guild_id: int,
        channel_id: int,
        thread_id: int | None,
        end_date_utc: date,
        days: int,
    ) -> list[ChannelTimelineDay]:
        start_date = date.fromordinal(end_date_utc.toordinal() - days + 1)
        start = start_date.isoformat()
        end = end_date_utc.isoformat()
        params: tuple[object, ...]
        thread_filter = ""
        if thread_id is not None:
            thread_filter = "AND thread_id = ?"
            params = (guild_id, channel_id, thread_id, start, end)
        else:
            params = (guild_id, channel_id, start, end)

        with self._connection() as conn:
            summary_rows = conn.execute(
                f"""
                SELECT date_utc, SUM(message_count)
                FROM activity_daily_channel_summary
                WHERE guild_id = ? AND channel_id = ? {thread_filter} AND date_utc BETWEEN ? AND ?
                GROUP BY date_utc
                """,
                params,
            ).fetchall()
            detail_rows = conn.execute(
                f"""
                SELECT date_utc, SUM(message_count)
                FROM activity_user_channel_day
                WHERE guild_id = ? AND channel_id = ? {thread_filter} AND date_utc BETWEEN ? AND ?
                GROUP BY date_utc
                """,
                params,
            ).fetchall()
            available_days = self._load_available_detail_days(
                conn, guild_id, start_date, end_date_utc
            )

        counts = {date.fromisoformat(row[0]): int(row[1]) for row in detail_rows}
        counts.update({date.fromisoformat(row[0]): int(row[1]) for row in summary_rows})
        date_rows: list[ChannelTimelineDay] = []
        for offset in range(days):
            day = date.fromordinal(end_date_utc.toordinal() - offset)
            if day in counts:
                value: int | None = counts[day]
            elif day in available_days:
                value = 0
            else:
                value = None
            date_rows.append(ChannelTimelineDay(day, value))
        return date_rows

    def _verify_open_day_consistency_sync(
        self, guild_id: int, date_utc: date
    ) -> ActivityConsistencyReport:
        date_key = date_utc.isoformat()
        with self._connection() as conn:
            user_mismatches = conn.execute(
                """
                WITH canonical AS (
                    SELECT user_id, SUM(message_count) AS total
                    FROM activity_user_channel_day
                    WHERE guild_id = ? AND date_utc = ?
                    GROUP BY user_id
                ),
                cache AS (
                    SELECT user_id, message_count AS total
                    FROM activity_user_day
                    WHERE guild_id = ? AND date_utc = ?
                ),
                all_users AS (
                    SELECT user_id FROM canonical
                    UNION
                    SELECT user_id FROM cache
                )
                SELECT COUNT(*)
                FROM all_users
                LEFT JOIN canonical USING (user_id)
                LEFT JOIN cache USING (user_id)
                WHERE COALESCE(canonical.total, 0) != COALESCE(cache.total, 0)
                """,
                (guild_id, date_key, guild_id, date_key),
            ).fetchone()[0]
            channel_mismatches = conn.execute(
                """
                WITH canonical AS (
                    SELECT channel_id, thread_id, SUM(message_count) AS total
                    FROM activity_user_channel_day
                    WHERE guild_id = ? AND date_utc = ?
                    GROUP BY channel_id, thread_id
                ),
                cache AS (
                    SELECT channel_id, thread_id, message_count AS total
                    FROM activity_channel_day
                    WHERE guild_id = ? AND date_utc = ?
                ),
                all_channels AS (
                    SELECT channel_id, thread_id FROM canonical
                    UNION
                    SELECT channel_id, thread_id FROM cache
                )
                SELECT COUNT(*)
                FROM all_channels
                LEFT JOIN canonical USING (channel_id, thread_id)
                LEFT JOIN cache USING (channel_id, thread_id)
                WHERE COALESCE(canonical.total, 0) != COALESCE(cache.total, 0)
                """,
                (guild_id, date_key, guild_id, date_key),
            ).fetchone()[0]
            canonical = conn.execute(
                """
                SELECT COUNT(*), COALESCE(SUM(message_count), 0)
                FROM activity_user_channel_day
                WHERE guild_id = ? AND date_utc = ?
                """,
                (guild_id, date_key),
            ).fetchone()
        return ActivityConsistencyReport(
            user_day_mismatches=int(user_mismatches or 0),
            channel_day_mismatches=int(channel_mismatches or 0),
            canonical_rows=int(canonical[0] or 0),
            canonical_messages=int(canonical[1] or 0),
        )

    def _get_database_stats_sync(self) -> ActivityDatabaseStats:
        tables = (
            "activity_open_day",
            *CACHE_ACTIVITY_TABLES,
            CANONICAL_ACTIVITY_TABLE,
            *HISTORY_ACTIVITY_TABLES,
            *EMOJI_ACTIVITY_TABLES,
        )
        file_size = self._path.stat().st_size if self._path.exists() else 0
        with self._connection() as conn:
            page_count = int(conn.execute("PRAGMA page_count").fetchone()[0] or 0)
            page_size = int(conn.execute("PRAGMA page_size").fetchone()[0] or 0)
            rows: list[tuple[str, int]] = []
            for table in tables:
                count = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                rows.append((table, int(count or 0)))
        return ActivityDatabaseStats(
            path=str(self._path),
            file_size_bytes=int(file_size),
            page_count=page_count,
            page_size=page_size,
            table_rows=tuple(rows),
        )

    def _count_rows_older_than_sync(
        self, table: str, guild_id: int, cutoff_date_utc: date
    ) -> int:
        with self._connection() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE guild_id = ? AND date_utc < ?",
                (guild_id, cutoff_date_utc.isoformat()),
            ).fetchone()
        return int(row[0] or 0)

    def _prune_rows_older_than_sync(
        self, table: str, guild_id: int, cutoff_date_utc: date
    ) -> int:
        with self._connection() as conn:
            cursor = conn.execute(
                f"DELETE FROM {table} WHERE guild_id = ? AND date_utc < ?",
                (guild_id, cutoff_date_utc.isoformat()),
            )
            return int(cursor.rowcount or 0)

    def _count_history_rows_older_than_sync(
        self, guild_id: int, cutoff_date_utc: date
    ) -> tuple[int, int, int]:
        with self._connection() as conn:
            summary_count = conn.execute(
                """
                SELECT COUNT(*)
                FROM activity_daily_summary
                WHERE guild_id = ? AND date_utc < ?
                """,
                (guild_id, cutoff_date_utc.isoformat()),
            ).fetchone()[0]
            top_count = conn.execute(
                """
                SELECT COUNT(*)
                FROM activity_daily_top_channels
                WHERE guild_id = ? AND date_utc < ?
                """,
                (guild_id, cutoff_date_utc.isoformat()),
            ).fetchone()[0]
            channel_count = conn.execute(
                """
                SELECT COUNT(*)
                FROM activity_daily_channel_summary
                WHERE guild_id = ? AND date_utc < ?
                """,
                (guild_id, cutoff_date_utc.isoformat()),
            ).fetchone()[0]
        return int(summary_count or 0), int(top_count or 0), int(channel_count or 0)

    def _prune_history_rows_older_than_sync(
        self, guild_id: int, cutoff_date_utc: date
    ) -> tuple[int, int, int]:
        with self._connection() as conn:
            summary_cursor = conn.execute(
                """
                DELETE FROM activity_daily_summary
                WHERE guild_id = ? AND date_utc < ?
                """,
                (guild_id, cutoff_date_utc.isoformat()),
            )
            top_cursor = conn.execute(
                """
                DELETE FROM activity_daily_top_channels
                WHERE guild_id = ? AND date_utc < ?
                """,
                (guild_id, cutoff_date_utc.isoformat()),
            )
            channel_cursor = conn.execute(
                """
                DELETE FROM activity_daily_channel_summary
                WHERE guild_id = ? AND date_utc < ?
                """,
                (guild_id, cutoff_date_utc.isoformat()),
            )
        return (
            int(summary_cursor.rowcount or 0),
            int(top_cursor.rowcount or 0),
            int(channel_cursor.rowcount or 0),
        )

    def _delete_history_for_date_sync(self, guild_id: int, date_utc: date) -> tuple[int, int, int]:
        with self._connection() as conn:
            summary_cursor = conn.execute(
                "DELETE FROM activity_daily_summary WHERE guild_id = ? AND date_utc = ?",
                (guild_id, date_utc.isoformat()),
            )
            top_cursor = conn.execute(
                "DELETE FROM activity_daily_top_channels WHERE guild_id = ? AND date_utc = ?",
                (guild_id, date_utc.isoformat()),
            )
            channel_cursor = conn.execute(
                "DELETE FROM activity_daily_channel_summary WHERE guild_id = ? AND date_utc = ?",
                (guild_id, date_utc.isoformat()),
            )
        return (
            int(summary_cursor.rowcount or 0),
            int(top_cursor.rowcount or 0),
            int(channel_cursor.rowcount or 0),
        )
