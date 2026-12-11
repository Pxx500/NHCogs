"""Live cohort detection, raid admissions and first-join history."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
from bisect import bisect_left, bisect_right
from collections import deque
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any

import discord
from redbot.core import commands

from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as discord_text

from . import captcha_commands
from .detection_cases import RAID_NOTICE_DETECTED, RAID_NOTICE_ENDED
from .joinwatch_verification import UNKNOWN_MEMBER

HISTORY_VERSION = 1
MAX_HISTORY_BYTES = 20 * 1024 * 1024
MAX_HISTORY_ACCOUNTS = 200_000
MAX_HISTORY_SOURCES = 100
MAX_SOURCE_LENGTH = 200
MAX_JOIN_WINDOW_MINUTES = 1440
MAX_CREATION_DISTANCE_HOURS = 8760
MINIMUM_GROUP_ACCOUNTS = 2
MAXIMUM_GROUP_ACCOUNTS = 100_000
PREVIEW_LIFETIME_MINUTES = 10
LIVE_HISTORY_RETENTION_DAYS = 90
RAID_LOOKBACK = timedelta(minutes=10)
RAID_ARRIVAL_RETENTION = timedelta(minutes=MAX_JOIN_WINDOW_MINUTES) + RAID_LOOKBACK
RAID_QUIET = timedelta(minutes=15)
DISCORD_EPOCH_MILLISECONDS = 1420070400000
MAX_SNOWFLAKE = (1 << 64) - 1


@dataclass(frozen=True, slots=True)
class GroupCriteria:
    minimum_accounts: int
    join_window_minutes: int
    creation_distance_hours: int

    def __post_init__(self):
        values = (self.minimum_accounts, self.join_window_minutes, self.creation_distance_hours)
        if any(type(value) is not int for value in values):
            raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.group_criteria_must_use_whole_numbers"))
        if not MINIMUM_GROUP_ACCOUNTS <= self.minimum_accounts <= MAXIMUM_GROUP_ACCOUNTS:
            raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.minimum_accounts_is_outside_supported_history_bounds"))
        if not 1 <= self.join_window_minutes <= MAX_JOIN_WINDOW_MINUTES:
            raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.join_window_must_be_between_1_and"))
        if not 1 <= self.creation_distance_hours <= MAX_CREATION_DISTANCE_HOURS:
            raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.creation_distance_must_be_between_1_and"))


@dataclass(frozen=True, slots=True)
class JoinObservation:
    user_id: int
    first_joined_at: datetime
    created_at: datetime


def match_cohort(
    observations: Iterable[JoinObservation],
    trigger: JoinObservation,
    criteria: GroupCriteria,
) -> tuple[int, ...]:
    """Include earlier peers within both inclusive windows around the trigger."""
    earliest = trigger.first_joined_at - timedelta(minutes=criteria.join_window_minutes)
    distance = timedelta(hours=criteria.creation_distance_hours)
    first_by_user = {}
    for row in observations:
        previous = first_by_user.get(row.user_id)
        if previous is None or row.first_joined_at < previous.first_joined_at:
            first_by_user[row.user_id] = row
    original = first_by_user.get(trigger.user_id)
    if original is not None and original.first_joined_at != trigger.first_joined_at:
        return ()
    first_by_user.setdefault(trigger.user_id, trigger)
    matching = sorted(
        (row for row in first_by_user.values()
         if earliest <= row.first_joined_at <= trigger.first_joined_at
         and abs(row.created_at - trigger.created_at) <= distance),
        key=lambda row: (row.first_joined_at, row.user_id),
    )
    if len(matching) < criteria.minimum_accounts:
        return ()
    return tuple(row.user_id for row in matching)


def utc_timestamp(value: Any) -> datetime:
    """Require timezone-aware timestamps rather than guessing an archive timezone."""
    if not isinstance(value, str):
        raise TypeError(discord_text("honeypot_joinwatch.history_and_groups.history_timestamps_must_be_timezone_aware_iso"))
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.invalid_history_timestamp")) from error
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.history_timestamps_need_an_explicit_timezone"))
    return result.astimezone(timezone.utc)


def snowflake_id(value: Any) -> int:
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
        raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.history_identifiers_must_be_decimal_strings"))
    result = int(value)
    if not 0 < result <= MAX_SNOWFLAKE:
        raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.history_identifier_is_outside_discord_s_supported"))
    return result


def created_at(user_id: int) -> datetime:
    milliseconds = (user_id >> 22) + DISCORD_EPOCH_MILLISECONDS
    return datetime.fromtimestamp(milliseconds / 1000, timezone.utc)


def empty_history() -> dict[str, Any]:
    return {"version": HISTORY_VERSION, "revision": 0, "import_revision": 0,
            "sources": [], "observations": {}}


def _decode_history(payload):
    if not isinstance(payload, bytes):
        return payload
    if len(payload) > MAX_HISTORY_BYTES:
        raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.history_file_exceeds_20_mib"))
    try:
        return json.loads(payload)
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.history_file_must_contain_utf_8_json")) from error


def normalize_history(payload: bytes | dict, *, guild_id: int) -> dict[str, Any]:
    """Validate a bounded normalized export. Import never infers current membership."""
    payload = _decode_history(payload)
    if not isinstance(payload, dict) or payload.get("version") != HISTORY_VERSION:
        raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.unsupported_history_schema_version"))
    if snowflake_id(payload.get("guild_id")) != guild_id:
        raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.history_belongs_to_another_server"))
    source = payload.get("source")
    if not isinstance(source, str) or not source.strip() or len(source) > MAX_SOURCE_LENGTH:
        raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.history_needs_a_source_label_of_at"))
    complete = payload.get("complete")
    if type(complete) is not bool:
        raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.history_completeness_must_be_true_or_false"))
    generated = utc_timestamp(payload.get("generated_at"))
    start = utc_timestamp(payload.get("range_start"))
    end = utc_timestamp(payload.get("range_end"))
    if not start <= end <= generated:
        raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.history_date_range_must_end_before_its"))
    rows = payload.get("observations")
    if not isinstance(rows, list) or not rows or len(rows) > MAX_HISTORY_ACCOUNTS:
        raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.history_needs_between_1_and_observations", max_history_accounts=MAX_HISTORY_ACCOUNTS))
    result = empty_history()
    result["sources"] = [{"source": source.strip(), "generated_at": generated.isoformat(),
                          "range_start": start.isoformat(), "range_end": end.isoformat(),
                          "complete": complete}]
    for row in rows:
        if not isinstance(row, dict):
            raise TypeError(discord_text("honeypot_joinwatch.history_and_groups.each_history_observation_must_be_an_object"))
        uid = snowflake_id(row.get("user_id"))
        joined = utc_timestamp(row.get("first_joined_at"))
        if not start <= joined <= end or joined < created_at(uid):
            raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.first_observed_join_is_outside_the_source"))
        key = str(uid)
        previous = result["observations"].get(key)
        if previous is None or joined < utc_timestamp(previous["first_joined_at"]):
            result["observations"][key] = {"first_joined_at": joined.isoformat(), "imported": True}
    return result


def merge_history(existing: dict, incoming: dict) -> dict[str, Any]:
    result = copy.deepcopy(existing)
    for source in incoming["sources"]:
        if source not in result["sources"]:
            result["sources"].append(source)
    if len(result["sources"]) > MAX_HISTORY_SOURCES:
        raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.history_source_limit_reached_review_retained_history"))
    for uid, row in incoming["observations"].items():
        previous = result["observations"].get(uid)
        if previous is None or utc_timestamp(row["first_joined_at"]) < utc_timestamp(previous["first_joined_at"]):
            result["observations"][uid] = copy.deepcopy(row)
        elif row.get("imported"):
            previous["imported"] = True
    if len(result["observations"]) > MAX_HISTORY_ACCOUNTS:
        raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.history_account_limit_reached_no_observations_were"))
    if result != existing:
        result["revision"] = int(existing["revision"]) + 1
    return result


def history_observations(history: dict) -> tuple[JoinObservation, ...]:
    return tuple(sorted(
        (JoinObservation(int(uid), utc_timestamp(row["first_joined_at"]), created_at(int(uid)))
         for uid, row in history["observations"].items()),
        key=lambda row: (row.first_joined_at, row.user_id),
    ))


class _CreationWindow:
    """Count active peers separately from the as-yet-unmatched output index."""

    def __init__(self, dates):
        self.dates = dates
        self.size = 1 << (len(dates) - 1).bit_length()
        self.counts = [0] * (self.size * 2)
        self.unmatched = [0] * (self.size * 2)
        self.users = [set() for _ in dates]

    def _update(self, position, total_delta, unmatched_delta):
        node = position + self.size
        while node:
            self.counts[node] += total_delta
            self.unmatched[node] += unmatched_delta
            node //= 2

    def add(self, row):
        position = bisect_left(self.dates, row.created_at)
        self.users[position].add(row.user_id)
        self._update(position, 1, 1)

    def remove(self, row):
        position = bisect_left(self.dates, row.created_at)
        was_unmatched = row.user_id in self.users[position]
        self.users[position].discard(row.user_id)
        self._update(position, -1, -int(was_unmatched))

    def match(self, created, distance, minimum):
        left = bisect_left(self.dates, created - distance)
        right = bisect_right(self.dates, created + distance)
        node_left, node_right = left + self.size, right + self.size
        count = 0
        while node_left < node_right:
            if node_left % 2:
                count += self.counts[node_left]
                node_left += 1
            if node_right % 2:
                node_right -= 1
                count += self.counts[node_right]
            node_left //= 2
            node_right //= 2
        if count < minimum:
            return set()
        matched = set()
        stack = [(1, 0, self.size)]
        while stack:
            node, start, end = stack.pop()
            if not self.unmatched[node] or end <= left or start >= right:
                continue
            if end - start == 1:
                matched.update(self.users[start])
                self._update(start, 0, -len(self.users[start]))
                self.users[start].clear()
            else:
                middle = (start + end) // 2
                stack.extend(((node * 2, start, middle), (node * 2 + 1, middle, end)))
        return matched


def historical_matches(history: dict, criteria: GroupCriteria) -> tuple[int, ...]:
    """Replay first joins in O(n log n), including already-matched threshold peers."""
    rows = history_observations(history)
    if not rows:
        return ()
    window = _CreationWindow(sorted({row.created_at for row in rows}))
    active = deque()
    matched = set()
    distance = timedelta(hours=criteria.creation_distance_hours)
    for trigger in rows:
        earliest = trigger.first_joined_at - timedelta(minutes=criteria.join_window_minutes)
        while active and active[0].first_joined_at < earliest:
            window.remove(active.popleft())
        window.add(trigger)
        active.append(trigger)
        matched.update(window.match(trigger.created_at, distance, criteria.minimum_accounts))
    return tuple(row.user_id for row in rows if row.user_id in matched)


_RAID_NOTICE_MESSAGES = {
    RAID_NOTICE_DETECTED: "honeypot_joinwatch.raids.raid_detected",
    RAID_NOTICE_ENDED: "honeypot_joinwatch.raids.raid_ended",
}


class JoinwatchGroups:
    """Persist history and criteria without granting punishment ownership."""

    def __init__(self, cog):
        self.cog = cog
        self._locks: dict[int, asyncio.Lock] = {}
        self._raid_workers: dict[int, asyncio.Lock] = {}

    def _lock(self, guild):
        return self._locks.setdefault(guild.id, asyncio.Lock())

    async def read_history(self, guild):
        return await asyncio.to_thread(self.cog._case_store.all_observations, guild.id)

    async def _read_criteria(self, guild) -> GroupCriteria:
        cfg = self.cog.config.guild(guild)
        return GroupCriteria(await cfg.joinwatch_groups_minimum_accounts(),
                             await cfg.joinwatch_groups_join_window_minutes(),
                             await cfg.joinwatch_groups_creation_distance_hours())

    async def criteria(self, guild) -> GroupCriteria:
        async with self._lock(guild):
            return await self._read_criteria(guild)

    async def import_history(self, guild, payload, *, now=None) -> dict:
        normalized = await asyncio.to_thread(normalize_history, payload, guild_id=guild.id)
        if utc_timestamp(normalized["sources"][0]["generated_at"]) > (now or datetime.now(timezone.utc)):
            raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.history_generation_date_is_in_the_future"))
        async with self._lock(guild):
            return await asyncio.to_thread(
                self.cog._case_store.import_observations, guild.id, normalized
            )

    async def rebuild_history(self, guild, members):
        async with self._lock(guild):
            return await asyncio.to_thread(self._backfill_members, guild.id, members)

    def _backfill_members(self, guild_id, members):
        store = self.cog._case_store
        existing = store.all_observations(guild_id)["observations"]
        rows = {}
        known = undated = 0
        for member in members:
            if member.bot:
                continue
            uid = str(member.id)
            if uid in existing:
                known += 1
            elif member.joined_at is None:
                undated += 1
            else:
                rows[uid] = {"first_joined_at": member.joined_at.isoformat(), "imported": True}
        if rows:
            stamps = [row["first_joined_at"] for row in rows.values()]
            source = {
                "source": discord_text("honeypot_joinwatch.history_and_groups.current_discord_memberships"),
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "range_start": min(stamps), "range_end": max(stamps), "complete": False,
            }
            store.import_observations(guild_id, {"sources": [source], "observations": rows})
        return len(rows), known, undated

    async def observe(self, member, *, now=None) -> tuple[tuple[int, ...], bool]:
        # Use the event time. Current joined_at cannot prove a first historical join.
        # The stored row, window, and cohort trigger share one second-precision UTC time.
        observed = now or datetime.now(timezone.utc)
        if observed.tzinfo is None or observed.utcoffset() is None:
            raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.join_time_needs_an_explicit_timezone"))
        observed = observed.astimezone(timezone.utc).replace(microsecond=0)
        guild = member.guild
        async with self._lock(guild):
            inserted = await asyncio.to_thread(
                self.cog._case_store.record_first_join, guild.id, member.id, observed
            )
            cfg = self.cog.config.guild(guild)
            group_enabled = await cfg.joinwatch_groups_enabled()
            store = self.cog._case_store
            until = await asyncio.to_thread(store.raid_until, guild.id)
            matches = ()
            backfill_from = None
            extend = False
            if inserted and (group_enabled or until is not None):
                criteria = await self._read_criteria(guild)
                raid_window = await cfg.joinwatch_raid_join_window_minutes() if until is not None else 0
                minutes = max(criteria.join_window_minutes if group_enabled else 0, raid_window)
                window = await asyncio.to_thread(store.observations_since, guild.id,
                                                 observed - timedelta(minutes=minutes))
                rows = [JoinObservation(uid, utc_timestamp(stamp), created_at(uid)) for uid, stamp in window]
                trigger = JoinObservation(member.id, observed, created_at(member.id))
                if group_enabled:
                    matches = match_cohort(rows, trigger, criteria)
                if until is not None:
                    active = observed.timestamp() < until
                    minimum = criteria.minimum_accounts if active else await cfg.joinwatch_raid_threshold()
                    raid_criteria = replace(criteria, join_window_minutes=raid_window, minimum_accounts=minimum)
                    raid_peers = match_cohort(rows, trigger, raid_criteria)
                    extend = bool(raid_peers)
                    if raid_peers and not active:
                        first = next(row.first_joined_at for row in rows if row.user_id == raid_peers[0])
                        backfill_from = int((first - RAID_LOOKBACK).timestamp())
            if until is None:
                return matches, False
            deadline = int((observed + RAID_QUIET).timestamp()) if extend else None
            candidates, active = await asyncio.to_thread(
                store.observe_raid_join, guild.id, member.id, observed=int(observed.timestamp()),
                earliest=int((observed - RAID_ARRIVAL_RETENTION).timestamp()), backfill_from=backfill_from,
                extend_until=deadline, group_matches=matches if group_enabled else (),
            )
        return candidates, active

    async def publish_raid_notices(self):
        store = self.cog._case_store
        notices = await asyncio.to_thread(store.pending_raid_notices)
        deferred = set()
        for notice_id, guild_id, notice in notices:
            guild = self.cog.bot.get_guild(guild_id)
            if guild is None or guild_id in deferred:
                continue
            try:
                if await self.cog.bot.cog_disabled_in_guild(self.cog, guild):
                    deferred.add(guild_id)
                    continue
                channel_id = await self.cog.config.guild(guild).captcha_log_channel()
                channel = self.cog._get_text_channel_or_thread(guild, channel_id) if channel_id else None
                if not channel or not self.cog._channel_is_private(guild, channel):
                    deferred.add(guild_id)
                    continue
                heading = discord_text(_RAID_NOTICE_MESSAGES[notice])
                await for_bot(self.cog.bot).send_message(Priority.REPLY, channel, heading, allowed_mentions=discord.AllowedMentions.none())
                await asyncio.to_thread(store.acknowledge_raid_notice, notice_id)
            except Exception:
                logging.getLogger(__name__).exception("Could not publish raid notice for guild %s", guild_id)
                deferred.add(guild_id)

    async def set_raid(self, guild, enabled):
        async with self._raid_workers.setdefault(guild.id, asyncio.Lock()), self._lock(guild):
            await asyncio.to_thread(self.cog._case_store.set_raid, guild.id, enabled,
                                    datetime.now(timezone.utc) - RAID_ARRIVAL_RETENTION)

    async def end_expired_raid(self, guild, now):
        async with self._lock(guild):
            await asyncio.to_thread(self.cog._case_store.end_expired_raid, guild.id, now)

    async def drain_raid(self, guild):
        store = self.cog._case_store
        queued = await asyncio.to_thread(store.raid_queue, guild.id)
        if not queued or self.cog._joinwatch_verification.timers_blocked(guild) or await self.cog.bot.cog_disabled_in_guild(self.cog, guild):
            return
        try:
            channel, role = await captcha_commands.verification_route(self.cog, guild)
        except commands.UserFeedbackCheckFailure as error:
            await self.cog._record_operational_failure(guild.id, "joinwatch_raid_configuration", str(error))
            return
        worker = self._raid_workers.setdefault(guild.id, asyncio.Lock())
        for uid in queued:
            async with worker:
                arrival = await asyncio.to_thread(store.queued_raid_arrival, guild.id, uid)
                if arrival is None:
                    continue
                try:
                    await self._admit_raid_member(guild, uid, channel, role, arrival)
                except discord.HTTPException as error:
                    await self.cog._record_operational_failure(guild.id, "joinwatch_raid_member",
                                                               discord_text("honeypot_joinwatch.history_and_groups.discord_request_failed_for", uid=uid, error=error))

    async def _admit_raid_member(self, guild, uid, channel, role, arrival):
        store = self.cog._case_store
        member = guild.get_member(uid)
        if member is None:
            try:
                member = await for_bot(self.cog.bot).run(Priority.BACKGROUND, guild.fetch_member, uid)
            except discord.NotFound as error:
                if error.code != UNKNOWN_MEMBER:
                    raise
                await asyncio.to_thread(store.finish_raid_member, guild.id, uid, arrival)
                return
        if not captcha_commands.can_read_panel_after_assignment(channel, member, role):
            await self.cog._record_operational_failure(guild.id, "joinwatch_raid_panel",
                                                       discord_text("honeypot_joinwatch.history_and_groups.member_cannot_access_the_verification_panel", uid=uid))
            await asyncio.to_thread(store.finish_raid_member, guild.id, uid, arrival)
            return
        owner = self.cog._joinwatch_verification
        result = await owner.enroll_member(member, source="raid", moderator_id=None)
        if result.status in ("active", "pending"):
            result = await owner.admit_existing_raid(member, role.id)
        if result.status in ("preparing", "unavailable", "error", "awaiting_role"):
            return
        if result.status in ("enrolled", "existing"):
            deadline = f"<t:{int(result.deadline.timestamp())}:R>"
            sent = await captcha_commands.send_invitation(self.cog, channel, member, deadline, ban_on_expiry=result.status == "enrolled")
            if not sent:
                await self.cog._record_operational_failure(guild.id, "joinwatch_raid_invitation",
                                                           discord_text("honeypot_joinwatch.history_and_groups.verification_is_active_for_but_i_couldn", uid=uid))
        await asyncio.to_thread(store.finish_raid_member, guild.id, uid, arrival)

    async def criteria_preview(self, guild, criteria, moderator_id, *, now=None) -> dict:
        preview = await self.cog._joinwatch_waves.preview(guild, criteria, moderator_id, now=now, persist=False)
        preview["previous"] = asdict(await self.criteria(guild))
        preview["proposed"] = asdict(criteria)
        return preview

    async def confirm_criteria(self, guild, preview, moderator_id, can_manage_messages, *, now=None) -> dict:
        async with self._lock(guild):
            await self.cog._joinwatch_waves.validate_preview(guild, preview, moderator_id, can_manage_messages, now=now)
            if asdict(await self._read_criteria(guild)) != preview["previous"]:
                raise ValueError(discord_text("honeypot_joinwatch.history_and_groups.group_settings_changed_prepare_a_fresh_preview"))
            criteria = GroupCriteria(**preview["proposed"])
            cfg = self.cog.config.guild(guild)
            await cfg.joinwatch_groups_minimum_accounts.set(criteria.minimum_accounts)
            await cfg.joinwatch_groups_join_window_minutes.set(criteria.join_window_minutes)
            await cfg.joinwatch_groups_creation_distance_hours.set(criteria.creation_distance_hours)
        return {"criteria": asdict(criteria), "historical_enrollments": 0}

    async def prune(self, guild, *, now=None) -> int:
        now = now or datetime.now(timezone.utc)
        cutoff = now - timedelta(days=LIVE_HISTORY_RETENTION_DAYS)
        async with self._lock(guild):
            await asyncio.to_thread(self.cog._case_store.prune_raid_members, guild.id, int((now - RAID_ARRIVAL_RETENTION).timestamp()))
            return await asyncio.to_thread(
                self.cog._case_store.prune_live_observations, guild.id, cutoff
            )

    async def delete_user(self, guild, user_id) -> None:
        async with self._lock(guild):
            await asyncio.to_thread(self.cog._case_store.delete_observation, guild.id, user_id)

    async def delete_guild(self, guild) -> None:
        async with self._lock(guild):
            await asyncio.to_thread(self.cog._case_store.clear_joinwatch_auxiliary, guild.id)
