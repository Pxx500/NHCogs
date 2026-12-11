from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from NHCogs.discord_admission import Priority, for_bot
from NHCogs.gateway_capabilities import (
    GatewayCapabilityUnavailable,
    complete_guild_members,
    describe_incomplete_member_cache,
    member_count_within_drift,
    require,
)
from NHCogs.messages import message as discord_text

from .role_analytics_store import (
    MemberSnapshot,
    RoleAnalyticsStore,
    SyncStatus,
)

CHUNK_TIMEOUT_SECONDS = 30.0
MEMBER_PAGE_SIZE = 1000
REST_FETCH_TIMEOUT_SECONDS = 300.0
CHUNK_FAILURE_ALERT_COOLDOWN_SECONDS = 3600.0
MAX_ERROR_REASON_LENGTH = 300
_STAGE_LABELS = {
    "checking_preconditions": discord_text("nhmisc_role_analytics.role_analytics_service.stage_checking_preconditions"),
    "allocating_generation": discord_text("nhmisc_role_analytics.role_analytics_service.stage_allocating_generation"),
    "pruning_old_generations": discord_text("nhmisc_role_analytics.role_analytics_service.stage_pruning_old_generations"),
    "snapshotting_members": discord_text("nhmisc_role_analytics.role_analytics_service.stage_snapshotting_members"),
    "writing_database": discord_text("nhmisc_role_analytics.role_analytics_service.stage_writing_database"),
    "replaying_events": discord_text("nhmisc_role_analytics.role_analytics_service.stage_replaying_events"),
    "chunking_members": discord_text("nhmisc_role_analytics.role_analytics_service.stage_chunking_members"),
    "activating_generation": discord_text("nhmisc_role_analytics.role_analytics_service.stage_activating_generation"),
    "fetching_members_rest": discord_text('nhmisc_role_analytics.role_analytics_service.fetching_members_via_rest'),
}


def _summarize_rest_error(error: BaseException) -> str:
    if isinstance(error, asyncio.TimeoutError):
        return discord_text('nhmisc_role_analytics.role_analytics_service.rest_member_fetch_timed_out')
    collapsed = " ".join(str(error).split())
    text = collapsed or type(error).__name__
    if len(text) <= MAX_ERROR_REASON_LENGTH:
        return text
    return f"{text[: MAX_ERROR_REASON_LENGTH - 3].rstrip()}..."


def _format_cleared_chunk_note(cleared: bool) -> str:
    return discord_text('nhmisc_role_analytics.role_analytics_service.cleared_stale_discord_py_chunk_request') if cleared else ""


class SyncAlreadyRunningError(RuntimeError):
    """Raised when a guild already has an active full synchronization."""


class MemberIntentRequiredError(RuntimeError):
    """Raised when the privileged members intent is unavailable."""


class MemberCacheUnavailableError(RuntimeError):
    """Raised when a complete member snapshot cannot be obtained."""


class AnalyticsDisabledError(RuntimeError):
    """Raised when automatic work is requested for a disabled guild."""


class FullMemberRequestCooldownError(RuntimeError):
    def __init__(self, retry_after: float) -> None:
        super().__init__(discord_text('nhmisc_role_analytics.role_analytics_service.a_full_member_request_is_still_on'))
        self.retry_after = retry_after


@dataclass(frozen=True, slots=True)
class SyncResult:
    generation: int
    member_count: int
    membership_count: int
    source: str
    elapsed_seconds: float


@dataclass(frozen=True, slots=True)
class SyncProgress:
    stage: str
    started_at: float
    stage_started_at: float
    manual: bool
    generation: int | None = None
    member_count: int | None = None
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class _RestFallbackNotice:
    chunk_elapsed: float
    rest_elapsed: float
    member_count: int
    cleared_chunk_request: bool


class RoleAnalyticsService:
    def __init__(
        self,
        bot: Any,
        store: RoleAnalyticsStore,
        *,
        logger: logging.Logger | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        chunk_failure_notifier: Callable[[Any, str], Awaitable[Any]] | None = None,
    ) -> None:
        self._bot = bot
        self._store = store
        self._log = logger or logging.getLogger(__name__)
        self._monotonic = monotonic
        self._chunk_failure_notifier = chunk_failure_notifier
        self._sync_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._event_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._sync_generations: dict[int, int] = {}
        self._event_queues: dict[int, list[tuple[str, object]]] = defaultdict(list)
        self._last_full_request: dict[int, float] = {}
        self._last_chunk_failure_alert: dict[int, tuple[float, bool]] = {}
        self._verified_chunked_guilds: dict[int, tuple[int, int, int]] = {}
        self._cache_epochs: dict[int, int] = defaultdict(int)
        self._global_cache_epoch = 0
        self._sync_progress: dict[int, SyncProgress] = {}
        self._tasks: set[asyncio.Task] = set()
        self._guild_tasks: dict[int, set[asyncio.Task]] = defaultdict(set)

    def is_syncing(self, guild_id: int) -> bool:
        return self._sync_locks[int(guild_id)].locked()

    def sync_progress(self, guild_id: int) -> SyncProgress | None:
        return self._sync_progress.get(int(guild_id))

    def format_sync_progress(self, guild_id: int) -> str | None:
        progress = self._sync_progress.get(int(guild_id))
        if progress is None:
            return None
        now = self._monotonic()
        stage_elapsed = max(0.0, now - progress.stage_started_at)
        total_elapsed = max(0.0, now - progress.started_at)
        stage_label = _STAGE_LABELS.get(
            progress.stage, progress.stage.replace("_", " ")
        )
        parts: list[str] = []
        if progress.member_count is not None:
            parts.append(discord_text('nhmisc_role_analytics.role_analytics_service.members', member_count=progress.member_count))
        if progress.detail:
            parts.append(progress.detail)
        parts.append(discord_text('nhmisc_role_analytics.role_analytics_service.stage_s', stage_elapsed=stage_elapsed))
        parts.append(discord_text('nhmisc_role_analytics.role_analytics_service.total_s', total_elapsed=total_elapsed))
        return f"{stage_label} ({', '.join(parts)})"

    def _set_sync_stage(
        self,
        guild_id: int,
        stage: str,
        *,
        started_at: float,
        manual: bool,
        generation: int | None = None,
        member_count: int | None = None,
        detail: str | None = None,
        stage_started_at: float | None = None,
    ) -> float:
        now = self._monotonic() if stage_started_at is None else stage_started_at
        self._sync_progress[guild_id] = SyncProgress(
            stage=stage,
            started_at=started_at,
            stage_started_at=now,
            manual=manual,
            generation=generation,
            member_count=member_count,
            detail=detail,
        )
        return now

    def _cache_token(self, guild: Any) -> tuple[int, int, int]:
        guild_id = int(guild.id)
        return (id(guild), self._global_cache_epoch, self._cache_epochs[guild_id])

    def member_cache_issue(self, guild: Any) -> str | None:
        if getattr(guild, "unavailable", False):
            return discord_text('nhmisc_role_analytics.role_analytics_service.discord_reports_this_server_as_unavailable')
        if bool(guild.chunked):
            return None
        guild_id = int(guild.id)
        if self._verified_chunked_guilds.get(guild_id) != self._cache_token(guild):
            return describe_incomplete_member_cache(guild)
        if hasattr(guild, "member_count"):
            reported_count = getattr(guild, "member_count", None)
            if reported_count is None or not member_count_within_drift(
                len(getattr(guild, "members", ())), reported_count
            ):
                return describe_incomplete_member_cache(guild)
        return None

    def has_verified_member_cache(self, guild: Any) -> bool:
        return self.member_cache_issue(guild) is None

    def invalidate_verified_member_cache(self, guild_id: int) -> None:
        guild_id = int(guild_id)
        self._cache_epochs[guild_id] += 1
        self._verified_chunked_guilds.pop(guild_id, None)

    def invalidate_all_verified_member_caches(self) -> None:
        self._global_cache_epoch += 1
        self._verified_chunked_guilds.clear()

    async def sync_guild(
        self, guild: Any, *, manual: bool, force_fresh: bool = False
    ) -> SyncResult:
        guild_id = int(guild.id)
        lock = self._sync_locks[guild_id]
        if lock.locked():
            raise SyncAlreadyRunningError(discord_text('nhmisc_role_analytics.role_analytics_service.a_role_synchronization_is_already_running'))

        async with lock:
            started = self._monotonic()
            self._set_sync_stage(
                guild_id, "checking_preconditions", started_at=started, manual=manual
            )
            state_holder: dict[str, Any] = {"generation": None, "activated": False}
            try:
                needs_member_request = await self._check_sync_preconditions(
                    guild, manual=manual, force_fresh=force_fresh, started=started
                )
                try:
                    return await self._execute_sync_stages(
                        guild,
                        started=started,
                        manual=manual,
                        needs_member_request=needs_member_request,
                        state_holder=state_holder,
                    )
                except Exception as error:
                    await self._record_sync_failure(
                        guild_id, state_holder["generation"], error, started=started
                    )
                    raise
            finally:
                self._sync_progress.pop(guild_id, None)
                if not state_holder["activated"]:
                    self._sync_generations.pop(guild_id, None)
                    self._event_queues.pop(guild_id, None)

    async def _execute_sync_stages(
        self,
        guild: Any,
        *,
        started: float,
        manual: bool,
        needs_member_request: bool,
        state_holder: dict[str, Any],
    ) -> SyncResult:
        guild_id = int(guild.id)
        self._log.info(
            "Role analytics sync started for guild %s (manual=%s, needs_chunk=%s, cached=%d, reported=%s, chunked=%s)",
            guild_id,
            manual,
            needs_member_request,
            len(getattr(guild, "members", ())),
            getattr(guild, "member_count", None),
            bool(guild.chunked),
        )
        self._set_sync_stage(
            guild_id, "allocating_generation", started_at=started, manual=manual
        )
        generation = await self._store.next_generation(guild_id)
        state_holder["generation"] = generation
        async with self._event_locks[guild_id]:
            self._sync_generations[guild_id] = generation
            self._event_queues[guild_id].clear()

        cache_token = self._cache_token(guild)
        raw_members, source, rest_notice = await self._collect_sync_members(
            guild,
            needs_member_request=needs_member_request,
            started=started,
            manual=manual,
            generation=generation,
        )
        try:
            members, membership_count = await self._persist_and_activate_generation(
                guild,
                raw_members=raw_members,
                generation=generation,
                started=started,
                manual=manual,
                cache_token=cache_token,
                state_holder=state_holder,
            )
        except Exception as error:
            if rest_notice is not None and not isinstance(
                error, MemberIntentRequiredError
            ):
                cleared_note = _format_cleared_chunk_note(
                    rest_notice.cleared_chunk_request
                )
                reason = _summarize_rest_error(error)
                await self._notify_chunk_failure(
                    guild,
                    discord_text(
                        'nhmisc_role_analytics.role_analytics_service.gateway_member_chunking_timed_out_after_s',
                        chunk_elapsed=rest_notice.chunk_elapsed,
                        cleared_note=cleared_note,
                        reason=reason,
                    ),
                    severe=True,
                )
            raise

        prune_started = self._set_sync_stage(
            guild_id,
            "pruning_old_generations",
            started_at=started,
            manual=manual,
            generation=generation,
            member_count=len(members),
        )
        await self._store.delete_inactive_generations(guild_id)
        if source == "gateway-chunk":
            self._last_chunk_failure_alert.pop(guild_id, None)
        if self._can_verify_member_cache(guild, raw_members, source):
            self._verified_chunked_guilds[guild_id] = cache_token
        self._cancel_guild_retries(guild_id, exclude=asyncio.current_task())
        if rest_notice is not None:
            cleared_note = _format_cleared_chunk_note(
                rest_notice.cleared_chunk_request
            )
            await self._notify_chunk_failure(
                guild,
                discord_text(
                    'nhmisc_role_analytics.role_analytics_service.gateway_member_chunking_timed_out_after_s_2',
                    chunk_elapsed=rest_notice.chunk_elapsed,
                    cleared_note=cleared_note,
                    member_count=rest_notice.member_count,
                    rest_elapsed=rest_notice.rest_elapsed,
                ),
                severe=False,
            )
        elapsed = self._monotonic() - started
        self._log.info(
            "Role analytics sync complete for guild %s generation %d: %d members, %d memberships from %s in %.2fs (prune %.2fs)",
            guild_id,
            generation,
            len(members),
            membership_count,
            source,
            elapsed,
            self._monotonic() - prune_started,
        )
        return SyncResult(
            generation=generation,
            member_count=len(members),
            membership_count=membership_count,
            source=source,
            elapsed_seconds=elapsed,
        )

    async def _persist_and_activate_generation(
        self,
        guild: Any,
        *,
        raw_members: tuple[Any, ...],
        generation: int,
        started: float,
        manual: bool,
        cache_token: tuple[int, int, int],
        state_holder: dict[str, Any],
    ) -> tuple[tuple[MemberSnapshot, ...], int]:
        guild_id = int(guild.id)
        snapshot_started = self._set_sync_stage(
            guild_id,
            "snapshotting_members",
            started_at=started,
            manual=manual,
            generation=generation,
            member_count=len(raw_members),
        )
        members = await self._snapshot_guild_members(
            raw_members, int(guild.default_role.id)
        )
        membership_count = sum(len(member.role_ids) for member in members)
        self._log.info(
            "Role analytics snapshot built for guild %s generation %d in %.2fs (%d members, %d memberships)",
            guild_id,
            generation,
            self._monotonic() - snapshot_started,
            len(members),
            membership_count,
        )
        write_started = self._set_sync_stage(
            guild_id,
            "writing_database",
            started_at=started,
            manual=manual,
            generation=generation,
            member_count=len(members),
            detail=discord_text('nhmisc_role_analytics.role_analytics_service.memberships', membership_count=membership_count),
        )
        await self._store.write_generation(guild_id, generation, members)
        self._log.info(
            "Role analytics database write completed for guild %s generation %d in %.2fs",
            guild_id,
            generation,
            self._monotonic() - write_started,
        )
        self._require_sync_active(guild, expected_token=cache_token)
        replay_started = self._set_sync_stage(
            guild_id,
            "replaying_events",
            started_at=started,
            manual=manual,
            generation=generation,
            member_count=len(members),
        )
        replayed = await self._replay_and_activate(
            guild_id,
            generation,
            len(members),
            started=started,
            manual=manual,
        )
        state_holder["activated"] = True
        self._log.info(
            "Role analytics generation %d activated for guild %s in %.2fs (replayed %d events)",
            generation,
            guild_id,
            self._monotonic() - replay_started,
            replayed,
        )
        return members, membership_count

    @staticmethod
    def _can_verify_member_cache(
        guild: Any,
        raw_members: tuple[Any, ...],
        source: str,
    ) -> bool:
        if source != "rest-fetch":
            return True
        reported = getattr(guild, "member_count", None)
        if reported is None:
            return False
        cached_members = getattr(guild, "members", ())
        if not member_count_within_drift(len(cached_members), int(reported)):
            return False
        cached_ids = {int(member.id) for member in cached_members}
        return all(int(member.id) in cached_ids for member in raw_members)

    async def _check_sync_preconditions(
        self,
        guild: Any,
        *,
        manual: bool,
        force_fresh: bool,
        started: float,
    ) -> bool:
        guild_id = int(guild.id)
        state = await self._store.get_state(guild_id)
        if not manual and not state.enabled:
            raise AnalyticsDisabledError(discord_text('nhmisc_role_analytics.role_analytics_service.role_analytics_are_disabled'))
        try:
            require(self._bot, "members")
        except GatewayCapabilityUnavailable as error:
            self.invalidate_verified_member_cache(guild_id)
            await self._store.set_status(
                guild_id,
                SyncStatus.RETRYING,
                "missing_members_intent",
            )
            intents_members = bool(
                getattr(getattr(self._bot, "intents", None), "members", False)
            )
            reason = (
                discord_text('nhmisc_role_analytics.role_analytics_service.discord_has_not_granted_the_server_members')
                if intents_members
                else discord_text('nhmisc_role_analytics.role_analytics_service.the_server_members_intent_is_disabled_in')
            )
            raise MemberIntentRequiredError(reason) from error
        if getattr(guild, "unavailable", False):
            self.invalidate_verified_member_cache(guild_id)
            await self._store.set_status(
                guild_id,
                SyncStatus.RETRYING,
                "member_cache_incomplete",
            )
            raise MemberCacheUnavailableError(
                discord_text('nhmisc_role_analytics.role_analytics_service.discord_reports_this_server_as_unavailable')
            )

        needs_member_request = force_fresh or not bool(guild.chunked)
        if needs_member_request:
            last_request = self._last_full_request.get(guild_id)
            if last_request is not None:
                retry_after = 30.0 - (started - last_request)
                if retry_after > 0:
                    await self._store.set_status(
                        guild_id,
                        SyncStatus.RETRYING,
                        "member_request_cooldown",
                    )
                    raise FullMemberRequestCooldownError(retry_after)
        return needs_member_request

    @staticmethod
    def _chunk_requests_map(guild: Any) -> dict[Any, Any] | None:
        requests = getattr(getattr(guild, "_state", None), "_chunk_requests", None)
        return requests if isinstance(requests, dict) else None

    @classmethod
    def _clear_stale_chunk_request(
        cls,
        guild: Any,
        *,
        allow_empty_waiters: bool = False,
    ) -> bool:
        requests = cls._chunk_requests_map(guild)
        if requests is None:
            return False
        guild_id = int(guild.id)
        request = requests.get(guild_id)
        if request is None:
            return False
        waiters = getattr(request, "waiters", None)
        if not isinstance(waiters, (list, tuple, set)):
            return False
        if not waiters and not allow_empty_waiters:
            return False
        if any(
            not callable(getattr(waiter, "done", None)) or not waiter.done()
            for waiter in waiters
        ):
            return False
        requests.pop(guild_id, None)
        return True

    async def _notify_chunk_failure(
        self,
        guild: Any,
        detail: str,
        *,
        severe: bool = True,
    ) -> None:
        if self._chunk_failure_notifier is None:
            return
        guild_id = int(guild.id)
        now = self._monotonic()
        last_alert = self._last_chunk_failure_alert.get(guild_id)
        if (
            last_alert is not None
            and now - last_alert[0] < CHUNK_FAILURE_ALERT_COOLDOWN_SECONDS
            and not (severe and not last_alert[1])
        ):
            return
        try:
            await self._chunk_failure_notifier(guild, detail)
        except Exception:
            self._log.warning(
                "Could not publish role analytics chunk failure notice for guild %s",
                guild_id,
                exc_info=True,
            )
            return
        self._last_chunk_failure_alert[guild_id] = (now, severe)

    async def _fetch_members_via_rest(
        self,
        guild: Any,
        *,
        started: float,
        manual: bool,
        generation: int,
        chunk_elapsed: float,
        cleared_chunk_request: bool,
    ) -> tuple[tuple[Any, ...], str, _RestFallbackNotice]:
        guild_id = int(guild.id)
        cleared_note = _format_cleared_chunk_note(cleared_chunk_request)
        fetch_members = getattr(guild, "fetch_members", None)
        if not callable(fetch_members):
            await self._notify_chunk_failure(
                guild,
                discord_text(
                    'nhmisc_role_analytics.role_analytics_service.gateway_member_chunking_timed_out_after_s_3',
                    chunk_elapsed=chunk_elapsed,
                    cleared_note=cleared_note,
                ),
                severe=True,
            )
            raise MemberCacheUnavailableError(discord_text('nhmisc_role_analytics.role_analytics_service.fetching_the_member_list_timed_out'))

        self._log.warning(
            "Role analytics Gateway chunk timed out for guild %s after %.1fs "
            "(cleared_stale_request=%s), falling back to REST fetch_members",
            guild_id,
            chunk_elapsed,
            cleared_chunk_request,
        )
        rest_started = self._set_sync_stage(
            guild_id,
            "fetching_members_rest",
            started_at=started,
            manual=manual,
            generation=generation,
        )

        async def read_page(after):
            members = []
            async for member in fetch_members(limit=MEMBER_PAGE_SIZE, after=after):
                members.append(member)
                if len(members) == MEMBER_PAGE_SIZE:
                    break
            return members

        async def collect_rest() -> list[Any]:
            fetched: list[Any] = []
            after = None
            while True:
                page = await for_bot(self._bot).run_scoped(
                    Priority.BACKGROUND, ("members", guild_id), read_page, after
                )
                fetched.extend(page)
                if len(page) < MEMBER_PAGE_SIZE:
                    break
                # discord.py yields each REST page in reverse order
                after = max(page, key=lambda member: member.id)
                self._set_sync_stage(
                    guild_id,
                    "fetching_members_rest",
                    started_at=started,
                    manual=manual,
                    generation=generation,
                    member_count=len(fetched),
                    stage_started_at=rest_started,
                )
            return fetched

        try:
            rest_members = await asyncio.wait_for(
                collect_rest(),
                timeout=REST_FETCH_TIMEOUT_SECONDS,
            )
            raw_members = self._resolve_complete_members(
                guild,
                rest_members,
                source_label=discord_text('nhmisc_role_analytics.role_analytics_service.rest_member_fetch'),
            )
        except MemberIntentRequiredError:
            raise
        except Exception as error:
            reason = _summarize_rest_error(error)
            await self._notify_chunk_failure(
                guild,
                discord_text(
                    'nhmisc_role_analytics.role_analytics_service.gateway_member_chunking_timed_out_after_s_4',
                    chunk_elapsed=chunk_elapsed,
                    cleared_note=cleared_note,
                    reason=reason,
                ),
                severe=True,
            )
            raise MemberCacheUnavailableError(
                discord_text(
                    'nhmisc_role_analytics.role_analytics_service.gateway_chunk_timed_out_and_rest_fallback',
                    reason=reason,
                )
            ) from error

        rest_elapsed = self._monotonic() - rest_started
        self._log.info(
            "Role analytics REST member fetch finished for guild %s in %.2fs (%d members, reported=%s)",
            guild_id,
            rest_elapsed,
            len(raw_members),
            getattr(guild, "member_count", None),
        )
        return (
            raw_members,
            "rest-fetch",
            _RestFallbackNotice(
                chunk_elapsed=chunk_elapsed,
                rest_elapsed=rest_elapsed,
                member_count=len(raw_members),
                cleared_chunk_request=cleared_chunk_request,
            ),
        )

    async def _collect_sync_members(
        self,
        guild: Any,
        *,
        needs_member_request: bool,
        started: float,
        manual: bool,
        generation: int,
    ) -> tuple[tuple[Any, ...], str, _RestFallbackNotice | None]:
        guild_id = int(guild.id)
        source = "existing-cache"
        chunked_members: Any = None
        if needs_member_request:
            source = "gateway-chunk"
            if self._clear_stale_chunk_request(guild, allow_empty_waiters=False):
                self._log.warning(
                    "Cleared orphaned discord.py chunk request for guild %s before chunking",
                    guild_id,
                )
            requests = self._chunk_requests_map(guild)
            pre_existing_request = (
                requests.get(guild_id) if requests is not None else None
            )
            chunk_started = self._set_sync_stage(
                guild_id,
                "chunking_members",
                started_at=started,
                manual=manual,
                generation=generation,
            )
            self._last_full_request[guild_id] = chunk_started
            try:
                try:
                    chunked_members = await asyncio.wait_for(
                        guild.chunk(cache=True),
                        timeout=CHUNK_TIMEOUT_SECONDS,
                    )
                except asyncio.TimeoutError:
                    chunk_elapsed = self._monotonic() - chunk_started
                    cleared = self._clear_stale_chunk_request(
                        guild, allow_empty_waiters=True
                    )
                    return await self._fetch_members_via_rest(
                        guild,
                        started=started,
                        manual=manual,
                        generation=generation,
                        chunk_elapsed=chunk_elapsed,
                        cleared_chunk_request=cleared,
                    )
                except Exception:
                    if pre_existing_request is None:
                        self._clear_stale_chunk_request(
                            guild, allow_empty_waiters=True
                        )
                    raise
            finally:
                self._last_full_request[guild_id] = self._monotonic()
            returned_count = (
                len(chunked_members)
                if isinstance(chunked_members, (list, tuple))
                else None
            )
            self._log.info(
                "Role analytics chunk finished for guild %s in %.2fs (returned=%s, count=%s, cached=%d, reported=%s)",
                guild_id,
                self._monotonic() - chunk_started,
                type(chunked_members).__name__,
                returned_count,
                len(getattr(guild, "members", ())),
                getattr(guild, "member_count", None),
            )

        raw_members = self._resolve_complete_members(guild, chunked_members)
        reported_count = getattr(guild, "member_count", None)
        if (
            isinstance(chunked_members, (list, tuple))
            and reported_count is not None
            and len(raw_members) != reported_count
        ):
            self._log.info(
                "Role analytics chunk for guild %s returned %d members while Discord reported %d",
                guild_id,
                len(raw_members),
                reported_count,
            )
        return raw_members, source, None

    async def _record_sync_failure(
        self,
        guild_id: int,
        generation: int | None,
        error: Exception,
        *,
        started: float,
    ) -> None:
        progress = self._sync_progress.get(guild_id)
        stage = progress.stage if progress is not None else "unknown"
        elapsed = self._monotonic() - started
        if not isinstance(
            error, (AnalyticsDisabledError, FullMemberRequestCooldownError)
        ):
            self._log.warning(
                "Role analytics sync stopped for guild %s during %s after %.2fs: %s",
                guild_id,
                stage,
                elapsed,
                error,
            )
        async with self._event_locks[guild_id]:
            self._sync_generations.pop(guild_id, None)
            self._event_queues[guild_id].clear()
        if generation is not None:
            await self._store.discard_generation(guild_id, generation)
        if isinstance(
            error, (AnalyticsDisabledError, FullMemberRequestCooldownError)
        ):
            return
        self.invalidate_verified_member_cache(guild_id)
        if isinstance(error, MemberIntentRequiredError):
            status, error_code = SyncStatus.RETRYING, "members_unavailable"
        elif isinstance(error, MemberCacheUnavailableError):
            status, error_code = SyncStatus.RETRYING, "member_cache_incomplete"
        else:
            status, error_code = SyncStatus.FAILED, "sync_failed"
        await self._store.set_status(guild_id, status, error_code)

    async def _snapshot_guild_members(
        self, raw_members: tuple[Any, ...], default_role_id: int
    ) -> tuple[MemberSnapshot, ...]:
        snapshots: list[MemberSnapshot] = []
        for index, member in enumerate(raw_members, start=1):
            snapshots.append(self._snapshot_member(member, default_role_id))
            if index % 1000 == 0:
                await asyncio.sleep(0)
        return tuple(snapshots)

    def _require_sync_active(
        self,
        guild: Any,
        *,
        expected_token: tuple[int, int, int] | None = None,
    ) -> None:
        try:
            require(self._bot, "members")
        except GatewayCapabilityUnavailable as error:
            raise MemberIntentRequiredError(discord_text('nhmisc_role_analytics.role_analytics_service.the_members_intent_is_unavailable')) from error
        if getattr(guild, "unavailable", False):
            raise MemberCacheUnavailableError(
                discord_text('nhmisc_role_analytics.role_analytics_service.discord_reports_this_server_as_unavailable')
            )
        if expected_token is not None and self._cache_token(guild) != expected_token:
            raise MemberCacheUnavailableError(
                discord_text('nhmisc_role_analytics.role_analytics_service.discord_member_cache_was_invalidated_during_synchronization')
            )

    def _resolve_complete_members(
        self,
        guild: Any,
        chunked_members: Any = None,
        *,
        source_label: str = discord_text('nhmisc_role_analytics.role_analytics_service.discord_chunk'),
    ) -> tuple[Any, ...]:
        self._require_sync_active(guild)
        members = complete_guild_members(guild, chunked_members)
        if members is None:
            raise MemberCacheUnavailableError(
                describe_incomplete_member_cache(
                    guild,
                    chunked_members,
                    source_label=source_label,
                )
            )
        return members

    async def member_joined(
        self,
        guild_id: int,
        member: Any,
        default_role_id: int,
    ) -> None:
        await self._submit_event(
            guild_id,
            "replace",
            self._snapshot_member(member, default_role_id),
        )

    async def member_roles_changed(
        self,
        guild_id: int,
        member: Any,
        default_role_id: int,
    ) -> None:
        await self.member_joined(guild_id, member, default_role_id)

    async def member_removed(self, guild_id: int, user_id: int) -> None:
        await self._submit_event(guild_id, "remove_member", int(user_id))

    async def role_deleted(self, guild_id: int, role_id: int) -> None:
        await self._submit_event(guild_id, "remove_role", int(role_id))

    async def reconcile_enabled_guilds(
        self,
        guilds: list[Any] | tuple[Any, ...],
    ) -> tuple[SyncResult, ...]:
        enabled_guilds: list[Any] = []
        for guild in tuple(guilds):
            if await self._store.mark_needs_reconciliation_if_enabled(
                int(guild.id)
            ):
                enabled_guilds.append(guild)
        return await self._reconcile_marked_guilds(tuple(enabled_guilds))

    async def _reconcile_marked_guilds(
        self,
        guilds: tuple[Any, ...],
    ) -> tuple[SyncResult, ...]:
        results: list[SyncResult] = []
        for guild in guilds:
            try:
                results.append(await self.sync_guild(guild, manual=False))
            except AnalyticsDisabledError:
                continue
            except SyncAlreadyRunningError:
                continue
            except FullMemberRequestCooldownError as error:
                self._log.warning(
                    "Role analytics reconciliation for guild %s is waiting %.1fs",
                    guild.id,
                    error.retry_after,
                )
                self.schedule_guild_retry(guild, error.retry_after)
            except MemberIntentRequiredError:
                self._log.error(
                    "Role analytics reconciliation requires members intent for guild %s",
                    guild.id,
                )
                self.schedule_guild_retry(guild, 30.0)
            except MemberCacheUnavailableError as error:
                self._log.warning(
                    "Role analytics reconciliation deferred for guild %s: %s",
                    guild.id,
                    error,
                )
                self.schedule_guild_retry(guild, 30.0)
            except Exception:
                self._log.exception(
                    "Role analytics reconciliation failed for guild %s",
                    guild.id,
                )
                await self._store.set_status(
                    int(guild.id),
                    SyncStatus.RETRYING,
                    "sync_retry_scheduled",
                )
                self.schedule_guild_retry(guild, 30.0)
        return tuple(results)

    async def run_daily_reconciliation(
        self,
        guilds: list[Any] | tuple[Any, ...],
    ) -> tuple[SyncResult, ...]:
        return await self.reconcile_enabled_guilds(guilds)

    def schedule_guild_retry(self, guild: Any, delay: float) -> asyncio.Task:
        guild_id = int(guild.id)
        existing = next(
            (
                task
                for task in self._guild_tasks.get(guild_id, ())
                if not task.done()
            ),
            None,
        )
        if existing is not None:
            return existing

        async def run() -> SyncResult | None:
            next_delay = max(0.0, delay)
            attempt = 0
            while True:
                await asyncio.sleep(next_delay)
                try:
                    return await self.sync_guild(guild, manual=False)
                except AnalyticsDisabledError:
                    return None
                except SyncAlreadyRunningError:
                    next_delay = 5.0
                    continue
                except MemberIntentRequiredError:
                    next_delay = 30.0
                    continue
                except MemberCacheUnavailableError as error:
                    attempt += 1
                    exponent = min(attempt - 1, 7)
                    next_delay = min(30.0 * (2**exponent), 3600.0)
                    self._log.warning(
                        "Scheduled role analytics retry deferred for guild %s (%s); retrying in %.1fs",
                        guild.id,
                        error,
                        next_delay,
                    )
                    continue
                except FullMemberRequestCooldownError as error:
                    next_delay = error.retry_after
                    continue
                except Exception:
                    attempt += 1
                    exponent = min(attempt - 1, 7)
                    next_delay = min(30.0 * (2**exponent), 3600.0)
                    self._log.exception(
                        "Scheduled role analytics retry failed for guild %s; retrying in %.1fs",
                        guild.id,
                        next_delay,
                    )
                await self._store.set_status(
                    guild_id,
                    SyncStatus.RETRYING,
                    "sync_retry_scheduled",
                )

        task = self._track_task(asyncio.create_task(run()))
        self._guild_tasks[guild_id].add(task)

        def discard_guild_task(done: asyncio.Task) -> None:
            tasks = self._guild_tasks.get(guild_id)
            if tasks is None:
                return
            tasks.discard(done)
            if not tasks:
                self._guild_tasks.pop(guild_id, None)

        task.add_done_callback(discard_guild_task)
        return task

    def _cancel_guild_retries(
        self, guild_id: int, *, exclude: asyncio.Task | None = None
    ) -> None:
        for task in tuple(self._guild_tasks.get(guild_id, ())):
            if task is exclude or task.done():
                continue
            task.cancel()

    async def disable_guild(self, guild_id: int) -> None:
        guild_id = int(guild_id)
        for task in tuple(self._guild_tasks.pop(guild_id, ())):
            task.cancel()
        async with self._sync_locks[guild_id]:
            self.invalidate_verified_member_cache(guild_id)
            self._last_chunk_failure_alert.pop(guild_id, None)
            async with self._event_locks[guild_id]:
                self._sync_generations.pop(guild_id, None)
                self._event_queues.pop(guild_id, None)
            await self._store.clear_guild(guild_id)

    def cancel(self) -> None:
        for task in tuple(self._tasks):
            task.cancel()
        self._tasks.clear()
        self._guild_tasks.clear()

    async def shutdown(self) -> None:
        tasks = tuple(self._tasks)
        self.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _track_task(self, task: asyncio.Task) -> asyncio.Task:
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _submit_event(
        self,
        guild_id: int,
        event_type: str,
        payload: object,
    ) -> None:
        async with self._event_locks[guild_id]:
            if guild_id in self._sync_generations:
                self._event_queues[guild_id].append((event_type, payload))
                return
            state = await self._store.get_state(guild_id)
            if not state.enabled or state.active_generation is None:
                return
            await self._apply_event(
                guild_id,
                int(state.active_generation),
                event_type,
                payload,
            )

    @staticmethod
    def _snapshot_member(member: Any, default_role_id: int) -> MemberSnapshot:
        return MemberSnapshot(
            user_id=int(member.id),
            is_bot=bool(member.bot),
            role_ids=tuple(
                sorted(
                    int(role.id)
                    for role in member.roles
                    if int(role.id) != default_role_id
                )
            ),
        )

    async def _replay_and_activate(
        self,
        guild_id: int,
        generation: int,
        source_member_count: int,
        *,
        started: float,
        manual: bool,
    ) -> int:
        replayed = 0
        while True:
            async with self._event_locks[guild_id]:
                events = tuple(self._event_queues[guild_id])
                self._event_queues[guild_id].clear()
                if not events:
                    try:
                        require(self._bot, "members")
                    except GatewayCapabilityUnavailable as error:
                        raise MemberIntentRequiredError(discord_text('nhmisc_role_analytics.role_analytics_service.the_members_intent_is_unavailable')) from error
                    self._set_sync_stage(
                        guild_id,
                        "activating_generation",
                        started_at=started,
                        manual=manual,
                        generation=generation,
                        member_count=source_member_count,
                    )
                    await self._store.activate_generation(
                        guild_id,
                        generation,
                        source_member_count,
                    )
                    self._sync_generations.pop(guild_id, None)
                    return replayed
            for event_type, payload in events:
                await self._apply_event(
                    guild_id,
                    generation,
                    event_type,
                    payload,
                )
                replayed += 1

    async def _apply_event(
        self,
        guild_id: int,
        generation: int,
        event_type: str,
        payload: object,
    ) -> None:
        if event_type == "replace":
            await self._store.replace_member(
                guild_id,
                payload,
                generation,
            )
        elif event_type == "remove_member":
            await self._store.remove_member(guild_id, int(payload), generation)
        elif event_type == "remove_role":
            await self._store.remove_role(guild_id, int(payload), generation)
