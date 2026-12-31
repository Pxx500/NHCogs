from __future__ import annotations

import asyncio
import json
import logging
import weakref
from collections.abc import Awaitable, Callable, Collection, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import Enum, auto
from functools import partial
from http import HTTPStatus
from typing import Any

from NHCogs.approved_guilds import is_approved

from .github_app import (
    ConditionalResult,
    GitHubAppClient,
    GitHubAssigneeUnavailable,
    GitHubRequestError,
    GitHubUser,
    ParentTeamNotFoundError,
    PullRequestSnapshot,
    TimelineEvent,
    select_leaf_child_teams,
)
from .models import (
    TICKET_LABEL,
    AssignedReviewer,
    CandidateHistory,
    GitHubOutboxItem,
    GitHubOutboxOperation,
    NextAction,
    Profile,
    PullRequestSyncState,
    RequestedReviewer,
    ReviewProgress,
    ReviewStatus,
    ReviewTeam,
    RoutingMode,
    SkippedPing,
    SkippedPingReason,
    Ticket,
    TicketState,
)
from .presentation import (
    bounded_activity_notification,
    direct_review_notification,
    pr_assigned_notification,
    pr_conflicts_resolved_notification,
    pr_push_activity_notification,
    pr_rereview_activity_notification,
    pr_review_activity_notification,
    pr_review_request_notification,
)
from .projection import ProjectionNotFound
from .pushes import Push, classify_push
from .review_progress import advance_review_progress
from .settings import GuildSettings
from .store import GitHubTicketsStore

DEFAULT_SEARCH_POLL_SECONDS = 30.0
DEFAULT_ACTIVE_POLL_SECONDS = 30.0
# Webhook events carry updates while the relay is connected, so polling only
# recovers deliveries that GitHub or the relay dropped
DEFAULT_RELAYED_POLL_SECONDS = 300.0
# One GitHub action often sends several events
_EVENT_DEBOUNCE_SECONDS = 1.0
# Covers stale GitHub responses, transient failures and races with the outbox
_EVENT_RECHECK_SECONDS = 30.0
DEFAULT_TEAM_SYNC_SECONDS = 24 * 60 * 60
# GitHub can briefly return an outdated timeline or conflict check after a push
_PUSH_SETTLE_TIME = timedelta(seconds=20)
_OUTBOX_ALERT_ATTEMPT = 8
_OUTBOX_BASE_BACKOFF_SECONDS = 5.0
_OUTBOX_MAX_BACKOFF_SECONDS = 300.0
_OUTBOX_RATE_LIMIT_FLOOR_SECONDS = 60.0
_MAX_NOTIFIED_REVIEW_IDS = 200
_CLAIMING_REVIEW_STATES = frozenset({"approved", "changes_requested", "commented"})
_REVIEW_ACTIVITY_PRIORITY = {
    "commented": 1,
    "approved": 2,
    "changes_requested": 2,
}

log = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _split_repo(full_name: str) -> tuple[str, str] | None:
    if "/" not in full_name:
        return None
    owner, repo = full_name.split("/", 1)
    if not owner or not repo:
        return None
    return owner, repo


def _is_pr_author(
    user: GitHubUser,
    *,
    github_author_id: int | None,
    github_author_login: str | None,
) -> bool:
    if github_author_id is not None and user.user_id == github_author_id:
        return True
    return bool(
        github_author_login
        and user.login.casefold() == github_author_login.casefold()
    )


def _ordered_timeline_events(
    timeline_events: Sequence[TimelineEvent],
) -> list[TimelineEvent]:
    """Return events sorted by timestamp while preserving relative timeline order on ties."""
    return [
        event
        for _, event in sorted(
            enumerate(timeline_events),
            key=lambda item: (item[1].occurred_at, item[0]),
        )
    ]


def _timeline_indicates_snapshot_assignee_drift(
    snapshot: PullRequestSnapshot,
    timeline_events: Sequence[TimelineEvent],
    *,
    from_first_page: bool = True,
    refreshed: bool = False,
) -> bool:
    """Return True when the fetched timeline shows newer or divergent assignee activity."""
    snapshot_assignees = {assignee.user_id for assignee in snapshot.assignees}
    # A later page only establishes the state of users mentioned on it. After
    # refreshing, only an explicit contradiction warrants deferring the poll.
    timeline_assignees = (
        set() if from_first_page and not refreshed else snapshot_assignees.copy()
    )
    for event in _ordered_timeline_events(timeline_events):
        if event.kind not in ("assigned", "unassigned") or event.actor is None:
            continue
        if not refreshed and event.occurred_at >= snapshot.updated_at:
            return True
        if event.kind == "assigned":
            timeline_assignees.add(event.actor.user_id)
        else:
            timeline_assignees.discard(event.actor.user_id)
    return timeline_assignees != snapshot_assignees


def _superseded_review_indices(
    ordered_events: Sequence[TimelineEvent],
) -> set[int]:
    """A later removal invalidates an earlier review even if the reviewer returns."""
    superseded: set[int] = set()
    removed_ids: set[int] = set()
    removed_logins: set[str] = set()
    for pos in range(len(ordered_events) - 1, -1, -1):
        event = ordered_events[pos]
        if event.actor is None:
            continue
        uid = event.actor.user_id
        login = event.actor.login.casefold()
        if event.kind == "unassigned":
            removed_ids.add(uid)
            removed_logins.add(login)
        elif event.kind == "reviewed" and (uid in removed_ids or login in removed_logins):
            superseded.add(pos)
    return superseded


@dataclass(frozen=True, slots=True)
class _ClaimCandidate:
    user: GitHubUser
    queue_assign: bool = False
    historical: bool = False
    requested: bool = False
    ping: bool = False


def _requests_at_timeline_start(
    ticket: Ticket, state: PullRequestSyncState | None
) -> tuple[int, ...]:
    # The notification cursor and displayed requests may already include
    # changes from later in the page we are about to replay.
    if state is not None and state.replay_requested_ids is not None:
        return state.replay_requested_ids
    requested = {uid for uid, _ in state.requested_reviewers} if state else set()
    requested.update(r.github_user_id for r in ticket.review_requests)
    requested.difference_update(r.github_user_id for r in ticket.assigned if r.github_user_id is not None)
    return tuple(sorted(requested))


def _chronological_claim_candidates(
    ticket: Ticket,
    *,
    snapshot: PullRequestSnapshot | None,
    timeline_events: Sequence[TimelineEvent],
    seen_event_ids: set[str],
    include_pre_creation_reviews: bool = False,
    prior_requests: tuple[int, ...] = (),
    observed_assignees: frozenset[int] = frozenset(),
) -> tuple[_ClaimCandidate | AssignedReviewer, ...]:
    """Interleave claims and removals, testing requests at the instant of review.

    An AssignedReviewer is the exact assignment to remove. Unknown assignment
    times precede the page. Historical reviews remain the last resort.
    """
    events = _ordered_timeline_events(timeline_events)
    superseded = _superseded_review_indices(events)
    assignees = snapshot.assignees if snapshot is not None else ()
    requested = set(prior_requests)
    entries: list[tuple[int, _ClaimCandidate | AssignedReviewer]] = []
    assignment_positions: dict[int, int] = {}
    removals: dict[int, int] = {}
    pings: dict[int, bool] = {}
    for pos, event in enumerate(events):
        user = event.actor
        if user is None:
            continue
        if event.kind == "assigned":
            assignment_positions[user.user_id] = pos
        if event.event_id in seen_event_ids:
            continue
        if event.kind in ("assigned", "unassigned", "reviewed"):
            pings[user.user_id] = event.assigned_by_other
        if event.kind == "unassigned":
            requested.discard(user.user_id)
            for reviewer in ticket.assigned:
                if (
                    _is_profile_user(reviewer, user)
                    and event.occurred_at >= reviewer.assigned_at.replace(microsecond=0)
                ):
                    removals.setdefault(reviewer.user_id, pos)
        elif event.kind == "review_requested" and not event.requested_by_bot:
            requested.add(user.user_id)
        elif event.kind == "review_request_removed":
            requested.discard(user.user_id)
        elif event.kind == "reviewed":
            # Only the first submitted review can use this request.
            was_requested = user.user_id in requested
            requested.discard(user.user_id)
            historical = event.occurred_at < ticket.created_at
            if (
                pos in superseded or user.is_bot
                or event.review_state not in _CLAIMING_REVIEW_STATES
                or (historical and not include_pre_creation_reviews)
                or _is_pr_author(user, github_author_id=ticket.github_author_id,
                                 github_author_login=ticket.github_author_login)
            ):
                continue
            already_assigned = any(a.user_id == user.user_id for a in assignees)
            entries.append((
                len(events) + pos if historical else pos,
                _ClaimCandidate(user, not already_assigned, historical, was_requested and not historical),
            ))

    entries.extend(_snapshot_assignments(
        ticket, snapshot, observed_assignees, assignment_positions, removals, pings=pings
    ))
    return tuple(entry for _, entry in sorted(entries, key=lambda item: item[0]))


def _snapshot_assignments(
    ticket: Ticket,
    snapshot: PullRequestSnapshot | None,
    observed_assignees: frozenset[int],
    assignment_positions: dict[int, int],
    removals: dict[int, int],
    *,
    pings: dict[int, bool],
) -> Iterable[tuple[int, _ClaimCandidate | AssignedReviewer]]:
    assignees = snapshot.assignees if snapshot is not None else ()
    if snapshot is not None:
        for reviewer in ticket.assigned:
            pos = removals.get(reviewer.user_id)
            if pos is not None or (
                reviewer.github_user_id in observed_assignees
                and not any(_is_profile_user(reviewer, user) for user in assignees)
            ):
                yield pos if pos is not None else -2, reviewer
    for user in assignees:
        if user.is_bot or _is_pr_author(
            user, github_author_id=ticket.github_author_id, github_author_login=ticket.github_author_login
        ):
            continue
        yield assignment_positions.get(user.user_id, -1), _ClaimCandidate(
            user, ping=pings.get(user.user_id, False)
        )


def _is_profile_user(profile: Profile | AssignedReviewer, user: GitHubUser) -> bool:
    if profile.github_user_id is not None:
        return user.user_id == profile.github_user_id
    return bool(
        profile.github_username
        and user.login.casefold() == profile.github_username.casefold()
    )


def match_active_review_teams(
    requested_teams: Sequence[Any],
    guild_teams: Sequence[ReviewTeam],
) -> tuple[ReviewTeam, ...]:
    """Intersect a PR's requested teams with synced, non-excluded guild teams."""
    by_id = {team.team_id: team for team in guild_teams if not team.excluded}
    by_slug = {team.slug.casefold(): team for team in guild_teams if not team.excluded}
    matched: list[ReviewTeam] = []
    seen: set[int] = set()
    for requested in requested_teams:
        team = by_id.get(requested.team_id) or by_slug.get(requested.slug.casefold())
        if team is not None and team.team_id not in seen:
            seen.add(team.team_id)
            matched.append(team)
    matched.sort(key=lambda team: (team.name.casefold(), team.team_id))
    return tuple(matched)


def _resolve_synced_teams(
    ticket: Ticket,
    snapshot: PullRequestSnapshot,
    guild_teams: Sequence[ReviewTeam],
    timeline_events: Sequence[TimelineEvent],
    seen_event_ids: set[str],
    *,
    requested_since: datetime,
) -> tuple[tuple[int, ...], str]:
    """Merge current PR requested teams without losing teams dropped by a member review."""
    active_by_id = {team.team_id: team for team in guild_teams if not team.excluded}
    requested_now = match_active_review_teams(snapshot.requested_teams, guild_teams)
    requested_ids = {team.team_id for team in requested_now}

    latest_team_event: dict[int, str] = {}
    latest_slug_event: dict[str, str] = {}
    # GitHub records changes to the second, while Discord ticket times include fractions.
    requested_since = requested_since.replace(microsecond=0)
    for event in _ordered_timeline_events(timeline_events):
        if (
            event.kind not in ("review_requested", "review_request_removed")
            or event.team is None
            or event.event_id in seen_event_ids
            or event.occurred_at < requested_since
        ):
            continue
        latest_team_event[event.team.team_id] = event.kind
        latest_slug_event[event.team.slug.casefold()] = event.kind

    combined: dict[int, ReviewTeam] = {team.team_id: team for team in requested_now}
    for team_id in ticket.team_ids:
        existing = active_by_id.get(team_id)
        if existing is None or team_id in requested_ids:
            continue
        explicitly_removed = (
            latest_team_event.get(team_id) == "review_request_removed"
            or latest_slug_event.get(existing.slug.casefold())
            == "review_request_removed"
        )
        if not explicitly_removed:
            combined[team_id] = existing

    ordered = sorted(
        combined.values(),
        key=lambda team: (team.name.casefold(), team.team_id),
    )
    return tuple(team.team_id for team in ordered), ", ".join(team.name for team in ordered)


def _processed_timeline_ids(
    events: Sequence[TimelineEvent] | None,
    previous: tuple[str, ...],
    *,
    replay: bool,
    pending_assignee: bool,
) -> tuple[str, ...]:
    """Keep assignment decisions independent of notification retries."""
    if events is None or (replay and pending_assignee):
        return previous
    if not replay:
        return tuple(event.event_id for event in events[-100:])
    # All fetched pages will be read again. Keep new force pushes available for delivery.
    seen = set(previous)
    return tuple(
        event.event_id for event in events
        if event.kind != "head_ref_force_pushed" or event.event_id in seen
    )


def _review_ids_for_cursor(
    notified: Sequence[str],
    events: Sequence[TimelineEvent] | None,
    *,
    replay: bool,
) -> tuple[str, ...]:
    """Retain every delivery on pages awaiting replay, then only the recent tail."""
    if events is None:
        return tuple(notified)
    delivered = set(notified)
    # Notifications are grouped by actor, but pagination follows timeline order.
    current = tuple(event.event_id for event in events if event.event_id in delivered)
    if replay:
        return current
    return current[-_MAX_NOTIFIED_REVIEW_IDS:]


def _is_self_review(
    event: TimelineEvent,
    ticket: Ticket,
    author_profile: Profile | None,
) -> bool:
    if event.actor is None:
        return False
    if _is_pr_author(
        event.actor,
        github_author_id=ticket.github_author_id,
        github_author_login=ticket.github_author_login,
    ):
        return True
    return (
        author_profile is not None
        and author_profile.github_user_id is not None
        and event.actor.user_id == author_profile.github_user_id
    )


def _request_times(events: Sequence[TimelineEvent]) -> dict[int, datetime]:
    return {
        event.actor.user_id: event.occurred_at
        for event in _ordered_timeline_events(events)
        if event.kind == "review_requested" and event.actor and not event.requested_by_bot
    }


def _awaits_review(events: Sequence[TimelineEvent], reviewer: AssignedReviewer) -> bool:
    """Whether the latest assignment or request still has no review after it."""
    awaits = True
    for event in events:
        if event.actor is None or not _is_profile_user(reviewer, event.actor):
            continue
        if event.kind == "reviewed":
            awaits = False
        elif event.kind == "assigned" or (
            event.kind == "review_requested" and not event.requested_by_bot
        ):
            awaits = True
    return awaits


def _effective_requests(
    snapshot: PullRequestSnapshot | None, sync_state: PullRequestSyncState | None
) -> tuple[GitHubUser, ...]:
    if snapshot is not None:
        return snapshot.requested_reviewers
    if sync_state is None:
        return ()
    return tuple(GitHubUser(uid, login) for uid, login in sync_state.requested_reviewers)


def _requested_users(snapshot: PullRequestSnapshot) -> tuple[tuple[int, str], ...]:
    return tuple(
        (user.user_id, user.login) for user in snapshot.requested_reviewers if not user.is_bot
    )


def _review_ping_target(
    ticket: Ticket, author: Profile | None, review_state: str
) -> int | SkippedPing | None:
    if author is None:
        login = ticket.github_author_login
        # A bot author can never link an account
        if not login or login.endswith("[bot]"):
            return None
        return SkippedPing(login, SkippedPingReason.UNKNOWN_USER)
    enabled = (
        author.notify_pr_reviews
        if review_state in ("approved", "changes_requested")
        else author.notify_pr_review_comments
    )
    return _ping_target(author, enabled=enabled)


def _push_ping_target(reviewer: Profile | None) -> int | SkippedPing | None:
    if reviewer is None:
        return None
    return _ping_target(reviewer, enabled=reviewer.notify_author_pushes)


def _ping_target(profile: Profile, *, enabled: bool) -> int | SkippedPing | None:
    if enabled:
        return profile.user_id
    if not profile.github_username:
        return None
    return SkippedPing(profile.github_username, SkippedPingReason.PINGS_DISABLED)


def _group_review_candidates(
    ticket: Ticket,
    *,
    timeline_events: Sequence[TimelineEvent],
    prev_notified_ids: set[str],
    author_profile: Profile | None,
) -> dict[int, tuple[TimelineEvent, list[str]]]:
    grouped: dict[int, tuple[TimelineEvent, list[str]]] = {}
    for event in timeline_events:
        if (
            event.kind != "reviewed"
            or event.actor is None
            or event.actor.is_bot
            or event.review_state not in _REVIEW_ACTIVITY_PRIORITY
            or event.occurred_at < ticket.created_at
            or event.event_id in prev_notified_ids
            or _is_self_review(event, ticket, author_profile)
        ):
            continue
        reviewer_id = event.actor.user_id
        existing = grouped.get(reviewer_id)
        if existing is None:
            grouped[reviewer_id] = (event, [event.event_id])
            continue
        chosen, event_ids = existing
        event_ids.append(event.event_id)
        chosen_key = (
            _REVIEW_ACTIVITY_PRIORITY[chosen.review_state or "commented"],
            chosen.occurred_at,
            chosen.event_id,
        )
        candidate_key = (
            _REVIEW_ACTIVITY_PRIORITY[event.review_state],
            event.occurred_at,
            event.event_id,
        )
        if candidate_key >= chosen_key:
            grouped[reviewer_id] = (event, event_ids)
    return grouped


def _sync_state_changed(
    previous: PullRequestSyncState | None,
    candidate: PullRequestSyncState,
) -> bool:
    if previous is None:
        return True
    return (
        previous.pr_etag != candidate.pr_etag
        or previous.timeline_etag != candidate.timeline_etag
        or previous.timeline_page != candidate.timeline_page
        or previous.last_timeline_at != candidate.last_timeline_at
        or previous.last_event_ids != candidate.last_event_ids
        or previous.observed_assignee_ids != candidate.observed_assignee_ids
        or previous.last_head_sha != candidate.last_head_sha
        or previous.notified_review_ids != candidate.notified_review_ids
        or previous.initial_reviews_checked != candidate.initial_reviews_checked
        or previous.requested_reviewers != candidate.requested_reviewers
        or previous.replay_requested_ids != candidate.replay_requested_ids
    )


def _push_url(ticket: Ticket, head: str | None) -> str:
    return f"{ticket.pr_url.rstrip('/')}/commits/{head}" if head else ticket.pr_url


def _settled_etag(
    snapshot: PullRequestSnapshot | None, etag: str | None
) -> str | None:
    """Drop the ETag while GitHub is still checking for conflicts, so the result is read."""
    return None if snapshot is not None and snapshot.mergeable is None else etag


class _SyncOutcome(Enum):
    COMPLETE = auto()
    RETRY = auto()
    RATE_LIMITED = auto()


class GitHubSyncService:
    """Own GitHub team reconciliation, PR polling, timeline replay, and outbox delivery."""

    def __init__(
        self,
        store: GitHubTicketsStore,
        client: GitHubAppClient,
        coordinator: Any,
        *,
        support: Any,
        get_guild_ids: Callable[[], Iterable[int]],
        get_settings: Callable[[int], Awaitable[GuildSettings]],
        is_eligible_member: Callable[[int, int], bool],
        send_activity_ping: Callable[[int, int | tuple[int, ...] | None, str], Awaitable[None]] | None = None,
        clock: Callable[[], datetime] = _utc_now,
        search_poll_seconds: float = DEFAULT_SEARCH_POLL_SECONDS,
        active_poll_seconds: float = DEFAULT_ACTIVE_POLL_SECONDS,
        team_sync_seconds: float = DEFAULT_TEAM_SYNC_SECONDS,
        relayed_poll_seconds: float = DEFAULT_RELAYED_POLL_SECONDS,
        event_check_delays: Sequence[float] = (
            _EVENT_DEBOUNCE_SECONDS,
            _EVENT_RECHECK_SECONDS,
        ),
    ) -> None:
        self._store = store
        self._client = client
        self._coordinator = coordinator
        self._support = support
        self._get_guild_ids = get_guild_ids
        self._get_settings = get_settings
        self._is_eligible_member = is_eligible_member
        self._send_activity_ping = send_activity_ping
        self._clock = clock
        self._search_poll_seconds = search_poll_seconds
        self._active_poll_seconds = active_poll_seconds
        self._team_sync_seconds = team_sync_seconds
        self._relayed_poll_seconds = relayed_poll_seconds
        self._event_check_delays = tuple(event_check_delays)

        self._unlisted_heads: dict[tuple[int, int, int], tuple[str | None, datetime]] = {}
        self._relay_connected = False
        self._relay_changed_at = 0.0
        self._search_wake = asyncio.Event()
        self._active_wake = asyncio.Event()
        self._event_wake = asyncio.Event()
        self._event_checks: dict[tuple[str, int], list[float]] = {}
        self._search_etag: str | None = None
        self._outbox_generation = 0
        # GitHub can serve a snapshot from before the bot's own change, so remember
        # when GitHub applied it
        self._label_added_at: dict[tuple[int, int, int], datetime] = {}
        self._label_removed_at: dict[tuple[int, int, int], datetime] = {}
        self._assignee_removed_at: dict[tuple[int, int, int, str], datetime] = {}
        self._pr_sync_locks: weakref.WeakValueDictionary[
            tuple[int, int, int], asyncio.Lock
        ] = weakref.WeakValueDictionary()
        self._outbox_wake = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._stopping = False

    def _pr_sync_lock(
        self, guild_id: int, repository_id: int, pr_number: int
    ) -> asyncio.Lock:
        key = (guild_id, repository_id, pr_number)
        lock = self._pr_sync_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._pr_sync_locks[key] = lock
        return lock

    def start(self) -> None:
        if self._tasks:
            return
        self._stopping = False
        self._tasks = [
            asyncio.create_task(self._outbox_loop(), name="github-tickets-outbox"),
            asyncio.create_task(self._team_sync_loop(), name="github-tickets-team-sync"),
            asyncio.create_task(self._search_poll_loop(), name="github-tickets-search-poll"),
            asyncio.create_task(self._active_poll_loop(), name="github-tickets-active-poll"),
            asyncio.create_task(self._event_loop(), name="github-tickets-events"),
        ]

    async def close(self) -> None:
        self._stopping = True
        self._outbox_wake.set()
        tasks = list(self._tasks)
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def wake_outbox(self) -> None:
        self._outbox_wake.set()

    def set_relay_connected(self, connected: bool) -> None:
        """Poll now to catch up, then at the interval that fits the relay state."""
        if connected == self._relay_connected:
            return
        self._relay_connected = connected
        self._relay_changed_at = asyncio.get_running_loop().time()
        self._search_wake.set()
        self._active_wake.set()

    def notify_pull_request(self, repository_full_name: str, pr_number: int) -> None:
        """Schedule checks of a pull request that GitHub reported as changed."""
        repo_parts = _split_repo(repository_full_name)
        if (
            repo_parts is None
            or repo_parts[0].casefold() != self._client.organization.casefold()
        ):
            return
        key = (repository_full_name.casefold(), pr_number)
        now = asyncio.get_running_loop().time()
        checks = [now + delay for delay in self._event_check_delays]
        pending = self._event_checks.get(key)
        if pending:
            # A steady stream of events must not postpone a check that is already due
            checks[0] = min(checks[0], pending[0])
        self._event_checks[key] = checks
        self._event_wake.set()

    def _predates_label_removal(self, guild_id: int, snapshot: PullRequestSnapshot) -> bool:
        """Return whether GitHub served a snapshot from before the bot removed the label.

        Relabeling advances ``updated_at``, so a labeled snapshot that is not older than
        the removal is a new request for a ticket. Both times come from GitHub.
        """
        removed_at = self._label_removed_at.get(
            (guild_id, snapshot.repository_id, snapshot.pr_number)
        )
        return removed_at is not None and snapshot.updated_at < removed_at

    def _predates_label_addition(self, guild_id: int, snapshot: PullRequestSnapshot) -> bool:
        """Return whether GitHub served a snapshot from before the bot added the label."""
        added_at = self._label_added_at.get(
            (guild_id, snapshot.repository_id, snapshot.pr_number)
        )
        return added_at is not None and snapshot.updated_at < added_at

    def _without_removed_assignees(
        self, guild_id: int, snapshot: PullRequestSnapshot
    ) -> PullRequestSnapshot:
        """Drop assignees that the bot removed after GitHub produced the snapshot."""
        pr_key = (guild_id, snapshot.repository_id, snapshot.pr_number)
        assignees = tuple(
            user
            for user in snapshot.assignees
            if (removed_at := self._assignee_removed_at.get((*pr_key, user.login.casefold())))
            is None
            or snapshot.updated_at >= removed_at
        )
        return replace(snapshot, assignees=assignees)

    # ------------------------------------------------------------------
    # Team Reconciliation
    # ------------------------------------------------------------------

    async def sync_guild_teams(
        self,
        guild_id: int,
        *,
        parent_slug: str | None = None,
    ) -> tuple[ReviewTeam, ...]:
        if parent_slug is None:
            guild_settings = await self._get_settings(guild_id)
            parent_slug = guild_settings.parent_team_slug
        all_teams = await self._client.list_org_teams()
        leaf_teams = select_leaf_child_teams(
            all_teams, parent_slug, raise_if_missing=True
        )
        teams_with_members = []
        for team in leaf_teams:
            members = await self._client.list_team_members(team.slug)
            teams_with_members.append((team, members))
        return await self._store.sync_teams(guild_id, teams_with_members, self._clock())

    async def sync_due_teams(self) -> None:
        now = self._clock()
        stale_before = now - timedelta(seconds=self._team_sync_seconds)
        for guild_id in tuple(self._get_guild_ids()):
            guild_settings = await self._get_settings(guild_id)
            if guild_settings.ticket_channel_id is None:
                continue
            last_synced = await self._store.get_teams_last_synced_at(guild_id)
            if last_synced is not None and last_synced > stale_before:
                continue
            try:
                await self.sync_guild_teams(
                    guild_id, parent_slug=guild_settings.parent_team_slug
                )
            except asyncio.CancelledError:
                raise
            except GitHubRequestError as error:
                if error.rate_limited or error.retryable:
                    log.info("GitHub team sync deferred due to transient error: %s", error)
                    if error.rate_limited:
                        return
                    continue
                await self._support.report_operational_error(
                    guild_id=guild_id,
                    source="GitHubTickets",
                    action="sync GitHub teams",
                    error=error,
                )
            except ParentTeamNotFoundError as error:
                log.warning("Parent GitHub team missing for guild %s: %s", guild_id, error)
                await self._support.report_operational_error(
                    guild_id=guild_id,
                    source="GitHubTickets",
                    action="sync GitHub teams",
                    error=error,
                )
            except Exception as error:
                log.exception("GitHub Tickets team sync failed for guild %s", guild_id)
                await self._support.report_operational_error(
                    guild_id=guild_id,
                    source="GitHubTickets",
                    action="sync GitHub teams",
                    error=error,
                )

    # ------------------------------------------------------------------
    # Outbox Delivery
    # ------------------------------------------------------------------

    async def drain_outbox_once(self) -> None:
        now = self._clock()
        due_items = await self._store.list_due_outbox(now)
        for item in due_items:
            if self._stopping:
                return
            await self._process_outbox_item(item)

    async def _execute_outbox_operation(
        self, owner: str, repo: str, item: GitHubOutboxItem
    ) -> None:
        payload = json.loads(item.payload)
        pr_key = (item.guild_id, item.repository_id, item.pr_number)
        if item.operation is GitHubOutboxOperation.ADD_LABEL:
            self._label_added_at[pr_key] = await self._client.add_label(
                owner, repo, item.pr_number, str(payload)
            )
        elif item.operation is GitHubOutboxOperation.REMOVE_LABEL:
            self._label_removed_at[pr_key] = await self._client.remove_label(
                owner, repo, item.pr_number, str(payload)
            )
        elif item.operation is GitHubOutboxOperation.REQUEST_TEAMS:
            slugs = [str(slug) for slug in payload] if isinstance(payload, list) else []
            await self._client.request_team_reviewers(owner, repo, item.pr_number, slugs)
        elif item.operation in (
            GitHubOutboxOperation.REQUEST_REVIEWER, GitHubOutboxOperation.REMOVE_REVIEW_REQUEST
        ):
            login = str(payload)
            requested = item.operation is GitHubOutboxOperation.REQUEST_REVIEWER
            if requested:
                pr = await self._client.get_pull_request(owner, repo, item.pr_number)
                if pr.value is None or any(
                    user.login.casefold() == login.casefold() for user in pr.value.requested_reviewers
                ):
                    return
                if await self._client.has_reviewed(owner, repo, item.pr_number, login):
                    return
                if not await self._store.is_outbox_pending(item.outbox_id):
                    return
            await self._client.set_review_request(
                owner, repo, item.pr_number, login, requested=requested
            )
        elif item.operation is GitHubOutboxOperation.ADD_ASSIGNEE:
            await self._client.add_assignee(owner, repo, item.pr_number, str(payload))
            self._assignee_removed_at.pop((*pr_key, str(payload).casefold()), None)
        elif item.operation is GitHubOutboxOperation.REMOVE_ASSIGNEE:
            self._assignee_removed_at[
                (*pr_key, str(payload).casefold())
            ] = await self._client.remove_assignee(owner, repo, item.pr_number, str(payload))

    async def _process_outbox_item(self, item: GitHubOutboxItem) -> None:
        if not await self._store.is_outbox_pending(item.outbox_id):
            return
        repo_parts = _split_repo(item.repository_full_name)
        # The GitHub App has write access, so other servers must never reach it
        if repo_parts is None or not is_approved(item.guild_id):
            await self._store.complete_outbox(item.outbox_id)
            self._outbox_generation += 1
            return
        owner, repo = repo_parts
        now = self._clock()
        try:
            await self._execute_outbox_operation(owner, repo, item)
        except asyncio.CancelledError:
            raise
        except GitHubAssigneeUnavailable as error:
            log.warning(
                "Could not assign GitHub user %s on %s#%s",
                error.login,
                item.repository_full_name,
                item.pr_number,
            )
            await self._store.complete_outbox(item.outbox_id)
            self._outbox_generation += 1
        except GitHubRequestError as error:
            await self._handle_outbox_request_error(item, error, now)
        except Exception as error:
            log.exception(
                "Unexpected failure processing GitHub outbox item %s", item.outbox_id
            )
            await self._support.report_operational_error(
                guild_id=item.guild_id,
                source="GitHubTickets",
                action=f"GitHub {item.operation.value}",
                error=error,
            )
            await self._store.mark_outbox_failed(item.outbox_id, now)
        else:
            await self._store.complete_outbox(item.outbox_id)
            self._outbox_generation += 1

    async def _handle_outbox_request_error(
        self,
        item: GitHubOutboxItem,
        error: GitHubRequestError,
        now: datetime,
    ) -> None:
        if error.status == HTTPStatus.UNPROCESSABLE_ENTITY and item.operation in (
            GitHubOutboxOperation.REQUEST_REVIEWER, GitHubOutboxOperation.REMOVE_REVIEW_REQUEST
        ):
            log.warning(
                "GitHub rejected %s for %s#%s", item.operation.value, item.repository_full_name,
                item.pr_number,
            )
            await self._store.complete_outbox(item.outbox_id)
            self._outbox_generation += 1
            return
        if error.rate_limited:
            retry_at = now + timedelta(seconds=_OUTBOX_RATE_LIMIT_FLOOR_SECONDS)
            if error.retry_at is not None and error.retry_at > retry_at:
                retry_at = error.retry_at
            await self._store.reschedule_outbox(
                item.outbox_id, retry_at, now, increment_attempts=False
            )
            return
        if error.retryable:
            next_attempts = item.attempts + 1
            backoff = min(
                _OUTBOX_MAX_BACKOFF_SECONDS,
                _OUTBOX_BASE_BACKOFF_SECONDS * (2 ** min(item.attempts, 10)),
            )
            retry_at = now + timedelta(seconds=backoff)
            if error.retry_at is not None and error.retry_at > retry_at:
                retry_at = error.retry_at
            await self._store.reschedule_outbox(
                item.outbox_id, retry_at, now, increment_attempts=True
            )
            if next_attempts == _OUTBOX_ALERT_ATTEMPT:
                await self._support.report_operational_error(
                    guild_id=item.guild_id,
                    source="GitHubTickets",
                    action=f"GitHub {item.operation.value}",
                    error=error,
                )
            return
        await self._support.report_operational_error(
            guild_id=item.guild_id,
            source="GitHubTickets",
            action=f"GitHub {item.operation.value}",
            error=error,
        )
        await self._store.mark_outbox_failed(item.outbox_id, now)

    # ------------------------------------------------------------------
    # Discovery Polling (Discord Ticket label -> create Discord ticket)
    # ------------------------------------------------------------------

    async def poll_labeled_pull_requests_once(self) -> bool:
        """Create missing tickets and return whether every labeled PR was handled."""
        configured_guilds = await self._configured_guild_ids()
        if not configured_guilds:
            return True
        result = await self._client.search_labeled_pull_requests(
            TICKET_LABEL, etag=self._search_etag
        )
        if not result.modified or not result.value:
            self._search_etag = result.etag
            return True
        active_keys = await self._active_pr_keys()
        had_incomplete = False
        for item in result.value:
            if self._stopping:
                return False
            if item.draft:
                continue
            item_incomplete = await self._discover_pull_request(
                item.repository_full_name, item.pr_number, configured_guilds, active_keys
            )
            if item_incomplete is None:
                self._search_etag = None
                return False
            had_incomplete = had_incomplete or item_incomplete
        self._search_etag = None if had_incomplete else result.etag
        return not had_incomplete

    async def _configured_guild_ids(self) -> list[int]:
        configured: list[int] = []
        for guild_id in tuple(self._get_guild_ids()):
            guild_settings = await self._get_settings(guild_id)
            if guild_settings.ticket_channel_id is not None:
                configured.append(guild_id)
        return configured

    async def _active_pr_keys(self) -> set[tuple[int, str, int]]:
        active_tickets = await self._store.list_active_tickets()
        return {
            (
                ticket.guild_id,
                ticket.repository_full_name.casefold(),
                ticket.pr_number,
            )
            for ticket in active_tickets
            if ticket.repository_full_name and ticket.pr_number > 0
        }

    async def _discover_pull_request(
        self,
        repository_full_name: str,
        pr_number: int,
        configured_guilds: Sequence[int],
        active_keys: set[tuple[int, str, int]],
    ) -> bool | None:
        """Create missing tickets for a labeled pull request.

        Returns whether the work is incomplete, or ``None`` when GitHub rate limits it.
        """
        repo_parts = _split_repo(repository_full_name)
        needed_guilds = [
            guild_id
            for guild_id in configured_guilds
            if (guild_id, repository_full_name.casefold(), pr_number) not in active_keys
        ]
        if repo_parts is None or not needed_guilds:
            return False
        owner, repo = repo_parts
        outbox_gen = self._outbox_generation
        try:
            pr_result = await self._client.get_pull_request(owner, repo, pr_number)
        except asyncio.CancelledError:
            raise
        except GitHubRequestError as error:
            if error.rate_limited:
                return None
            log.warning(
                "GitHub discovery failed reading %s#%s: %s",
                repository_full_name,
                pr_number,
                error,
            )
            return True
        snapshot = pr_result.value
        if (
            snapshot is None
            or not snapshot.is_public
            or not snapshot.is_open
            or snapshot.draft
            or not snapshot.has_label(TICKET_LABEL)
        ):
            return False
        if self._outbox_generation != outbox_gen:
            return True
        had_incomplete = False
        for guild_id in needed_guilds:
            try:
                completed = await self._maybe_create_ticket_from_snapshot(
                    guild_id, snapshot
                )
                if not completed:
                    had_incomplete = True
            except asyncio.CancelledError:
                raise
            except Exception as error:
                had_incomplete = True
                log.exception(
                    "GitHub discovery failed creating ticket for %s#%s in guild %s",
                    snapshot.repository_full_name,
                    snapshot.pr_number,
                    guild_id,
                )
                await self._support.report_operational_error(
                    guild_id=guild_id,
                    source="GitHubTickets",
                    action="create ticket from GitHub",
                    error=error,
                )
        return had_incomplete

    async def _maybe_create_ticket_from_snapshot(
        self,
        guild_id: int,
        snapshot: PullRequestSnapshot,
    ) -> bool:
        async with self._pr_sync_lock(guild_id, snapshot.repository_id, snapshot.pr_number):
            if (
                await self._store.get_active_ticket_by_pr(
                    guild_id, snapshot.repository_id, snapshot.pr_number
                )
                is not None
            ):
                return True
            if self._predates_label_removal(
                guild_id, snapshot
            ) or await self._store.has_pending_outbox(
                guild_id,
                snapshot.repository_id,
                snapshot.pr_number,
                (GitHubOutboxOperation.REMOVE_LABEL,),
                include_failed=True,
            ):
                return False

            guild_teams = await self._store.list_teams(guild_id)
            matched_teams = match_active_review_teams(snapshot.requested_teams, guild_teams)
            author_profile = await self._store.find_profile_by_github_user(
                guild_id,
                github_user_id=snapshot.author.user_id,
                github_login=snapshot.author.login,
            )
            author_id = author_profile.user_id if author_profile is not None else None
            result = await self._coordinator.create_ticket_from_github(
                guild_id,
                snapshot,
                author_id=author_id,
                teams=matched_teams,
            )
            if not result.success:
                return False
            await self._baseline_discovered_ticket(guild_id, snapshot)
            return True

    async def _baseline_discovered_ticket(
        self,
        guild_id: int,
        snapshot: PullRequestSnapshot,
    ) -> None:
        ticket = await self._store.get_active_ticket_by_pr(
            guild_id, snapshot.repository_id, snapshot.pr_number
        )
        if ticket is None:
            return
        repo_parts = _split_repo(snapshot.repository_full_name)
        timeline = None
        if repo_parts is not None:
            try:
                tl = await self._client.list_issue_timeline(
                    repo_parts[0], repo_parts[1], snapshot.pr_number
                )
                if not tl.not_found:
                    timeline = tl
            except GitHubRequestError:
                pass

        initial_snapshot = snapshot
        if timeline is not None and repo_parts is not None:
            # Keep the initial cursor intact so active polling can retry the whole timeline
            try:
                pr = await self._pr_after_timeline(
                    repo_parts,
                    snapshot.pr_number,
                    ConditionalResult(True, snapshot, snapshot.etag),
                    timeline,
                    from_first_page=True,
                    seen_event_ids=set(),
                )
            except GitHubRequestError:
                return
            if pr is None or pr.value is None:
                return
            snapshot = pr.value
        timeline_events = timeline.value or () if timeline is not None else ()

        ticket = await self._store.get_ticket(ticket.ticket_id)
        if ticket is None or ticket.state not in (TicketState.OPEN, TicketState.CLAIMED):
            return
        if (
            not snapshot.is_public
            or not snapshot.is_open
            or snapshot.draft
            or not snapshot.has_label(TICKET_LABEL)
        ):
            await self._finish_ticket_from_github(ticket)
            return

        if snapshot is not initial_snapshot:
            # Apply the refreshed fields before saving their ETag or arming any pings
            ticket = await self._apply_pr_snapshot_updates(
                ticket,
                snapshot,
                timeline_events=timeline_events,
                seen_event_ids=set(),
                had_pending_add_label=False,
                had_pending_request_teams=False,
                discovery_snapshot=initial_snapshot,
            )
            if ticket is None:
                return

        existing_sync = await self._store.get_pr_sync_state(
            guild_id, snapshot.repository_id, snapshot.pr_number
        )
        pending_assignee = await self._store.has_pending_outbox(
            guild_id,
            snapshot.repository_id,
            snapshot.pr_number,
            (GitHubOutboxOperation.ADD_ASSIGNEE, GitHubOutboxOperation.REMOVE_ASSIGNEE),
        )
        initial_reviews_checked = await self._claim_discovered_ticket(
            ticket,
            snapshot=snapshot,
            timeline_events=timeline_events,
            timeline_available=timeline is not None,
            timeline_truncated=timeline is not None and timeline.truncated,
            already_checked=(
                existing_sync is not None and existing_sync.initial_reviews_checked
            ),
            pending_assignee=pending_assignee,
        )
        ticket = await self._finish_discovered_routing(
            ticket,
            snapshot,
            initial_reviews_checked=initial_reviews_checked,
            pending_assignee=pending_assignee,
        )
        pre_creation_review_ids = tuple(
            event.event_id
            for event in timeline_events
            if event.kind == "reviewed" and event.occurred_at < ticket.created_at
        )
        notified_review_ids, retry_reviews = await self._notify_pr_reviews(
            ticket,
            timeline_events=timeline_events,
            prev_notified_ids=pre_creation_review_ids,
        )
        await self._sync_conflicts(ticket, snapshot)
        await self._sync_review_requests(ticket, snapshot.requested_reviewers, timeline_events)
        reported_reviewers, retry_requests = await self._report_review_requests(
            ticket, snapshot, None
        )
        # A failed review can be on any page. Keep delivered IDs when replaying the timeline.
        cursor = None if retry_reviews else timeline
        now = self._clock()
        await self._store.save_pr_sync_state(
            PullRequestSyncState(
                guild_id=guild_id,
                repository_id=snapshot.repository_id,
                pr_number=snapshot.pr_number,
                pr_etag=None if retry_requests else _settled_etag(snapshot, snapshot.etag),
                timeline_etag=cursor.etag if cursor is not None else None,
                last_timeline_at=(
                    max((event.occurred_at for event in timeline_events), default=now)
                    if cursor is not None
                    else None
                ),
                last_event_ids=_processed_timeline_ids(
                    timeline_events, (), replay=retry_reviews, pending_assignee=pending_assignee,
                ),
                updated_at=now,
                timeline_page=cursor.last_page if cursor is not None else 1,
                observed_assignee_ids=tuple(
                    sorted({assignee.user_id for assignee in snapshot.assignees})
                ),
                last_head_sha=snapshot.head_sha,
                notified_review_ids=_review_ids_for_cursor(
                    notified_review_ids, timeline_events, replay=retry_reviews,
                ),
                initial_reviews_checked=initial_reviews_checked,
                requested_reviewers=reported_reviewers,
                replay_requested_ids=() if retry_reviews and pending_assignee else None,
            ),
            ticket_id=ticket.ticket_id,
        )

    async def _finish_discovered_routing(
        self,
        ticket: Ticket,
        snapshot: PullRequestSnapshot,
        *,
        initial_reviews_checked: bool,
        pending_assignee: bool,
    ) -> Ticket:
        refreshed = await self._store.get_ticket(ticket.ticket_id) or ticket
        if (
            initial_reviews_checked
            and not pending_assignee
            and refreshed.state is TicketState.OPEN
        ):
            if snapshot.requested_reviewers or refreshed.github_direct_target_id is not None:
                await self._reconcile_requested_reviewers(
                    refreshed, snapshot.requested_reviewers
                )
                refreshed = await self._store.get_ticket(refreshed.ticket_id) or refreshed
            if (
                refreshed.state is TicketState.OPEN
                and refreshed.next_action is None
                and refreshed.team_ids
            ):
                await self._coordinator.arm_initial_automatic_schedule(refreshed.ticket_id)
                refreshed = await self._store.get_ticket(refreshed.ticket_id) or refreshed
        return refreshed

    async def _claim_discovered_ticket(
        self,
        ticket: Ticket,
        *,
        snapshot: PullRequestSnapshot,
        timeline_events: tuple[TimelineEvent, ...],
        timeline_available: bool,
        timeline_truncated: bool,
        already_checked: bool,
        pending_assignee: bool,
    ) -> bool:
        if pending_assignee or already_checked:
            return True
        claimed = await self._claim_candidates(
            ticket,
            snapshot=snapshot,
            timeline_events=timeline_events,
            seen_event_ids=set(),
            include_pre_creation_reviews=timeline_available and not timeline_truncated,
        )
        return timeline_available or claimed

    # ------------------------------------------------------------------
    # Active Ticket Reconciliation (REST + Timeline API)
    # ------------------------------------------------------------------

    async def poll_active_tickets_once(self) -> bool:
        """Sync every active ticket and return whether none of them needs a retry."""
        complete = True
        tickets = await self._store.list_active_tickets()
        for ticket in tickets:
            if self._stopping:
                return False
            if ticket.repository_id <= 0 or ticket.pr_number <= 0 or not ticket.repository_full_name:
                continue
            outcome = await self._sync_ticket_reporting_errors(ticket)
            if outcome is not _SyncOutcome.COMPLETE:
                complete = False
            if outcome is _SyncOutcome.RATE_LIMITED:
                break
        return complete

    async def _sync_ticket_reporting_errors(self, ticket: Ticket) -> _SyncOutcome:
        try:
            if not await self.sync_active_ticket(ticket):
                return _SyncOutcome.RETRY
        except asyncio.CancelledError:
            raise
        except GitHubRequestError as error:
            if error.rate_limited:
                log.info("GitHub active ticket sync deferred due to rate limit")
                return _SyncOutcome.RATE_LIMITED
            if error.retryable:
                return _SyncOutcome.RETRY
            await self._report_ticket_sync_error(ticket, error)
        except Exception as error:
            log.exception("GitHub Tickets active sync failed for ticket %s", ticket.ticket_id)
            await self._report_ticket_sync_error(ticket, error)
            return _SyncOutcome.RETRY
        return _SyncOutcome.COMPLETE

    async def _report_ticket_sync_error(self, ticket: Ticket, error: Exception) -> None:
        await self._support.report_operational_error(
            guild_id=ticket.guild_id,
            source="GitHubTickets",
            action="sync pull request",
            error=error,
            channel_id=ticket.channel_id,
            thread_id=ticket.thread_id,
            message_id=ticket.message_id,
        )

    async def check_pull_request(self, repository_full_name: str, pr_number: int) -> None:
        """Sync active tickets of one pull request and create the missing ones."""
        configured_guilds = await self._configured_guild_ids()
        active_keys: set[tuple[int, str, int]] = set()
        for ticket in await self._store.list_active_tickets():
            if (
                ticket.pr_number != pr_number
                or ticket.repository_id <= 0
                or ticket.repository_full_name.casefold() != repository_full_name.casefold()
            ):
                continue
            active_keys.add((ticket.guild_id, repository_full_name.casefold(), pr_number))
            if (
                await self._sync_ticket_reporting_errors(ticket)
                is _SyncOutcome.RATE_LIMITED
            ):
                return
        await self._discover_pull_request(
            repository_full_name, pr_number, configured_guilds, active_keys
        )

    async def sync_active_ticket(self, ticket: Ticket) -> bool:
        """Sync one ticket and return whether it needs no retry."""
        repo_parts = _split_repo(ticket.repository_full_name)
        if repo_parts is None:
            return True
        async with self._pr_sync_lock(
            ticket.guild_id, ticket.repository_id, ticket.pr_number
        ):
            fresh_ticket = await self._store.get_ticket(ticket.ticket_id)
            if fresh_ticket is None or fresh_ticket.state not in (
                TicketState.OPEN,
                TicketState.CLAIMED,
            ):
                return True
            return await self._sync_active_ticket_locked(fresh_ticket, repo_parts)

    async def _pr_after_timeline(
        self,
        repo_parts: tuple[str, str],
        pr_number: int,
        pr: ConditionalResult[PullRequestSnapshot],
        timeline: ConditionalResult[tuple[TimelineEvent, ...]],
        *,
        from_first_page: bool,
        seen_event_ids: set[str],
    ) -> ConditionalResult[PullRequestSnapshot] | None:
        """Return a consistent PR result, or defer the poll without consuming reviews."""
        if not timeline.modified or not timeline.value:
            return pr
        if pr.modified:
            if pr.value is None or timeline.truncated:
                return pr
            # A request can change while the ticket is being posted, independently
            # of the assignees. Refresh before marking request and review events as seen
            requests_changed = any(
                event.kind in ("review_requested", "review_request_removed", "reviewed")
                and event.event_id not in seen_event_ids
                for event in timeline.value
            )
            if not requests_changed and not _timeline_indicates_snapshot_assignee_drift(
                pr.value, timeline.value, from_first_page=from_first_page,
            ):
                return pr

        fresh = await self._client.get_pull_request(
            *repo_parts, pr_number, etag=pr.etag if pr.modified else None
        )
        if fresh.modified:
            pr = fresh
        if pr.value is None:
            return None
        # A previous poll may already have acted on an old removal. Only new
        # assignment events on a timeline reaching the present can block progress.
        if not timeline.truncated and _timeline_indicates_snapshot_assignee_drift(
            pr.value,
            [event for event in timeline.value if event.event_id not in seen_event_ids],
            refreshed=True,
        ):
            return None
        return pr

    async def _sync_active_ticket_locked(
        self,
        ticket: Ticket,
        repo_parts: tuple[str, str],
    ) -> bool:
        owner, repo = repo_parts
        prior_assignees = {r.user_id: r.assigned_at for r in ticket.assigned}
        sync_state = await self._store.get_pr_sync_state(
            ticket.guild_id, ticket.repository_id, ticket.pr_number
        )
        outbox_gen_before = self._outbox_generation
        pending_add_label = await self._store.has_pending_outbox(
            ticket.guild_id,
            ticket.repository_id,
            ticket.pr_number,
            (GitHubOutboxOperation.ADD_LABEL,),
            include_failed=True,
        )
        pending_request_teams = await self._store.has_pending_outbox(
            ticket.guild_id,
            ticket.repository_id,
            ticket.pr_number,
            (GitHubOutboxOperation.REQUEST_TEAMS,),
        )
        pending_assignee_before = await self._store.has_pending_outbox(
            ticket.guild_id,
            ticket.repository_id,
            ticket.pr_number,
            (GitHubOutboxOperation.ADD_ASSIGNEE, GitHubOutboxOperation.REMOVE_ASSIGNEE),
        )

        initial_pr = await self._client.get_pull_request(
            owner,
            repo,
            ticket.pr_number,
            # A new Discord ticket has only the GitHub IDs, not the logins needed to claim
            etag=(
                sync_state.pr_etag
                if sync_state and (sync_state.initial_reviews_checked or not sync_state.observed_assignee_ids)
                else None
            ),
        )
        if self._outbox_generation != outbox_gen_before:
            return False

        timeline_etag, timeline_page = (
            (sync_state.timeline_etag, sync_state.timeline_page)
            if sync_state is not None
            else (None, 1)
        )
        tl_result = await self._client.list_issue_timeline(
            owner,
            repo,
            ticket.pr_number,
            etag=timeline_etag,
            start_page=timeline_page,
        )
        if self._outbox_generation != outbox_gen_before:
            return False

        seen_event_ids = set(sync_state.last_event_ids) if sync_state is not None else set()
        pr_result = await self._pr_after_timeline(
            repo_parts,
            ticket.pr_number,
            initial_pr,
            tl_result,
            from_first_page=timeline_page == 1,
            seen_event_ids=seen_event_ids,
        )
        if pr_result is None or self._outbox_generation != outbox_gen_before:
            return False

        if tl_result.not_found:
            timeline_events: tuple[TimelineEvent, ...] | None = None
        else:
            timeline_events = tl_result.value or () if tl_result.modified else None
            timeline_etag = tl_result.etag
            timeline_page = tl_result.last_page

        snapshot: PullRequestSnapshot | None = pr_result.value if pr_result.modified else None
        pr_etag = pr_result.etag
        if snapshot is not None:
            snapshot = self._without_removed_assignees(ticket.guild_id, snapshot)
        if pr_result.modified:
            updated_ticket = await self._apply_pr_snapshot_updates(
                ticket,
                snapshot,
                timeline_events=timeline_events or (),
                seen_event_ids=seen_event_ids,
                had_pending_add_label=pending_add_label,
                had_pending_request_teams=pending_request_teams,
            )
            if updated_ticket is None:
                return True
            ticket = updated_ticket

        observed_assignees = (
            frozenset(sync_state.observed_assignee_ids)
            if sync_state is not None
            else frozenset()
        )
        next_notified_review_ids, retry_reviews = await self._notify_pr_reviews(
            ticket,
            timeline_events=timeline_events,
            prev_notified_ids=(
                sync_state.notified_review_ids if sync_state is not None else ()
            ),
        )
        pending_assignee_now = pending_assignee_before or await self._store.has_pending_outbox(
            ticket.guild_id,
            ticket.repository_id,
            ticket.pr_number,
            (GitHubOutboxOperation.ADD_ASSIGNEE, GitHubOutboxOperation.REMOVE_ASSIGNEE),
        )
        # Delivery may have yielded long enough for an entire Discord action
        # and its outbox writes. Preserve successful notifications for replay.
        if self._outbox_generation != outbox_gen_before:
            previous = sync_state or PullRequestSyncState(
                guild_id=ticket.guild_id, repository_id=ticket.repository_id, pr_number=ticket.pr_number,
                pr_etag=None, timeline_etag=None, last_timeline_at=None, last_event_ids=(),
                updated_at=self._clock(),
            )
            await self._save_sync_state(
                ticket, sync_state, replace(previous, notified_review_ids=next_notified_review_ids, pr_etag=None)
            )
            return False
        include_pre_creation_reviews, next_initial_reviews_checked = (
            self._resolve_initial_review_check(
                ticket=ticket,
                sync_state=sync_state,
                pending_assignee_now=pending_assignee_now,
                timeline_events=timeline_events,
                timeline_truncated=tl_result.truncated,
            )
        )
        prior_requests = _requests_at_timeline_start(ticket, sync_state)
        if not pending_assignee_now and (snapshot is not None or timeline_events is not None):
            await self._claim_candidates(
                ticket,
                snapshot=snapshot,
                timeline_events=timeline_events or (),
                seen_event_ids=seen_event_ids,
                observed_assignees=observed_assignees,
                prior_requests=prior_requests,
                include_pre_creation_reviews=include_pre_creation_reviews,
            )
            ticket = await self._store.get_ticket(ticket.ticket_id) or ticket

        returned_ids = await self._lift_unassignments(ticket, snapshot, timeline_events or ())
        if not pending_assignee_now and next_initial_reviews_checked:
            ticket = await self._reconcile_active_requested_routing(
                ticket,
                snapshot=snapshot,
                sync_state=sync_state,
            )

        users = _effective_requests(snapshot, sync_state)
        if not pending_assignee_now and (
            users or ticket.review_requests or (sync_state and sync_state.requested_reviewers)
        ):
            await self._sync_review_requests(ticket, users, timeline_events or (), sync_state=sync_state)
        reported_reviewers, retry_requests = await self._report_review_requests(
            ticket, snapshot, sync_state,
            returned_ids=returned_ids, pending_assignee=pending_assignee_now,
        )
        next_head_sha, retry_push, retry_progress = await self._sync_reviewer_activity(
            ticket, prior_assignees, snapshot, sync_state, timeline_events, seen_event_ids=seen_event_ids
        )
        next_state = self._build_next_sync_state(
            ticket,
            sync_state=sync_state,
            snapshot=snapshot,
            pr_etag=(
                # The saved ETag can already match this PR, which would hide the retry
                None
                if retry_requests or pending_assignee_now
                else sync_state.pr_etag
                if retry_push and sync_state is not None
                else _settled_etag(snapshot, pr_etag)
            ),
            timeline_etag=timeline_etag,
            timeline_page=timeline_page,
            timeline_events=timeline_events,
            suppress_timeline_advance=pending_assignee_now or retry_reviews or retry_push,
            prior_requests=prior_requests,
            pending_assignee=pending_assignee_now,
            last_head_sha=next_head_sha,
            notified_review_ids=next_notified_review_ids,
            initial_reviews_checked=next_initial_reviews_checked,
            requested_reviewers=reported_reviewers,
        )
        await self._save_sync_state(ticket, sync_state, next_state)
        return not (
            retry_reviews
            or retry_requests
            or retry_push
            or retry_progress
            # Only the first unfinished conflict check asks for an early retry
            or (
                snapshot is not None
                and snapshot.mergeable is None
                and sync_state is not None
                and sync_state.pr_etag is not None
            )
        )

    async def _save_sync_state(
        self, ticket: Ticket, previous: PullRequestSyncState | None, current: PullRequestSyncState
    ) -> None:
        if _sync_state_changed(previous, current):
            await self._store.save_pr_sync_state(current, ticket_id=ticket.ticket_id)

    async def _reconcile_active_requested_routing(
        self,
        ticket: Ticket,
        *,
        snapshot: PullRequestSnapshot | None,
        sync_state: PullRequestSyncState | None,
    ) -> Ticket:
        effective_requested_reviewers = _effective_requests(snapshot, sync_state)
        if (
            effective_requested_reviewers
            or ticket.github_direct_target_id is not None
        ):
            await self._reconcile_requested_reviewers(
                ticket, effective_requested_reviewers
            )
            ticket = await self._store.get_ticket(ticket.ticket_id) or ticket
        if (
            ticket.state is TicketState.OPEN
            and ticket.next_action is None
            and ticket.team_ids
            and (sync_state is None or not sync_state.initial_reviews_checked)
        ):
            await self._coordinator.arm_initial_automatic_schedule(ticket.ticket_id)
            ticket = await self._store.get_ticket(ticket.ticket_id) or ticket
        return ticket

    @staticmethod
    def _resolve_initial_review_check(
        *,
        ticket: Ticket,
        sync_state: PullRequestSyncState | None,
        pending_assignee_now: bool,
        timeline_events: tuple[TimelineEvent, ...] | None,
        timeline_truncated: bool,
    ) -> tuple[bool, bool]:
        if sync_state is not None and sync_state.initial_reviews_checked:
            return False, True
        if ticket.state is TicketState.CLAIMED or pending_assignee_now:
            return False, True
        if timeline_events is not None:
            return (not timeline_truncated), True
        return False, False

    def _build_next_sync_state(
        self,
        ticket: Ticket,
        *,
        sync_state: PullRequestSyncState | None,
        snapshot: PullRequestSnapshot | None,
        pr_etag: str | None,
        timeline_etag: str | None,
        timeline_page: int,
        timeline_events: tuple[TimelineEvent, ...] | None,
        suppress_timeline_advance: bool,
        prior_requests: tuple[int, ...],
        pending_assignee: bool,
        last_head_sha: str | None,
        notified_review_ids: tuple[str, ...],
        initial_reviews_checked: bool,
        requested_reviewers: tuple[tuple[int, str], ...],
    ) -> PullRequestSyncState:
        now = self._clock()
        prev_etag = sync_state.timeline_etag if sync_state is not None else None
        prev_page = sync_state.timeline_page if sync_state is not None else 1
        prev_at = sync_state.last_timeline_at if sync_state is not None else None
        prev_ids = sync_state.last_event_ids if sync_state is not None else ()
        saved_ids = _processed_timeline_ids(
            timeline_events, prev_ids, replay=suppress_timeline_advance, pending_assignee=pending_assignee,
        )
        if suppress_timeline_advance:
            saved_etag, saved_page, saved_at = prev_etag, prev_page, prev_at
        else:
            saved_etag, saved_page = timeline_etag, timeline_page
            saved_at = (
                max((event.occurred_at for event in timeline_events), default=prev_at or now)
                if timeline_events is not None
                else prev_at
            )
        # A skipped snapshot must not erase the evidence of a GitHub removal
        observed = (
            tuple(sorted({assignee.user_id for assignee in snapshot.assignees}))
            if snapshot is not None and not pending_assignee
            else (sync_state.observed_assignee_ids if sync_state is not None else ())
        )
        return PullRequestSyncState(
            guild_id=ticket.guild_id,
            repository_id=ticket.repository_id,
            pr_number=ticket.pr_number,
            pr_etag=pr_etag,
            timeline_etag=saved_etag,
            last_timeline_at=saved_at,
            last_event_ids=saved_ids,
            updated_at=now,
            timeline_page=saved_page,
            observed_assignee_ids=observed,
            last_head_sha=last_head_sha,
            notified_review_ids=_review_ids_for_cursor(
                notified_review_ids, timeline_events, replay=suppress_timeline_advance,
            ),
            initial_reviews_checked=initial_reviews_checked,
            requested_reviewers=requested_reviewers,
            replay_requested_ids=prior_requests if pending_assignee else None,
        )

    async def _resolve_pr_author_profile(self, ticket: Ticket) -> Profile | None:
        if ticket.github_author_id is not None or ticket.github_author_login:
            return await self._store.find_profile_by_github_user(
                ticket.guild_id,
                github_user_id=ticket.github_author_id,
                github_login=ticket.github_author_login,
            )
        if ticket.author_id is not None:
            return await self._store.get_profile(ticket.guild_id, ticket.author_id)
        return None

    async def _deliver_activity_ping(
        self,
        ticket: Ticket,
        *,
        target: int | tuple[int, ...] | SkippedPing,
        content: str,
        action: str,
    ) -> bool:
        if self._send_activity_ping is None or ticket.thread_id is None:
            return True
        target_user_id = None if isinstance(target, SkippedPing) or not target else target
        try:
            await self._send_activity_ping(ticket.thread_id, target_user_id, content)
        except asyncio.CancelledError:
            raise
        except ProjectionNotFound:
            return True
        except Exception as error:
            log.exception(
                "GitHub Tickets activity ping failed for ticket %s (%s)",
                ticket.ticket_id,
                action,
            )
            await self._support.report_operational_error(
                guild_id=ticket.guild_id,
                source="GitHubTickets",
                action=action,
                error=error,
                channel_id=ticket.channel_id,
                thread_id=ticket.thread_id,
                message_id=ticket.message_id,
            )
            return False
        return True

    async def _lift_unassignments(
        self,
        ticket: Ticket,
        snapshot: PullRequestSnapshot | None,
        events: Sequence[TimelineEvent],
    ) -> set[int]:
        """Bring back people whose review was requested after they left the ticket.

        Returns their GitHub IDs.
        """
        returned: set[int] = set()
        times = _request_times(events)
        for user in snapshot.requested_reviewers if snapshot is not None else ():
            requested_at = times.get(user.user_id)
            if requested_at is None:
                continue
            member_id = await self._resolve_eligible_member(ticket.guild_id, user)
            if (
                member_id is not None
                and ticket.reviewer(member_id) is None
                and await self._store.lift_unassignment(ticket.ticket_id, member_id, requested_at)
            ):
                returned.add(user.user_id)
        return returned

    async def _sync_review_requests(
        self, ticket: Ticket, users: Sequence[GitHubUser], events: Sequence[TimelineEvent],
        *, sync_state: PullRequestSyncState | None = None,
    ) -> None:
        requests: list[RequestedReviewer] = []
        times = {r.github_user_id: r.requested_at for r in ticket.review_requests}
        times.update(_request_times(events))
        # Upgrades retain the notification cursor, which can point past an old
        # request. Share one read without replaying the other timeline events.
        known = (
            {uid for uid, _ in sync_state.requested_reviewers}
            if sync_state is not None and sync_state.pr_etag is None else set()
        )
        for user in users:
            if user.is_bot or _is_pr_author(
                user, github_author_id=ticket.github_author_id,
                github_author_login=ticket.github_author_login,
            ):
                continue
            uid = await self._resolve_eligible_member(ticket.guild_id, user)
            if uid is None or uid == ticket.author_id or ticket.reviewer(uid):
                continue
            if user.user_id not in times and user.user_id in known:
                history = await self._reread_timeline(ticket)
                times.update(_request_times(history or ()))
                known.clear()
            requested_at = times.get(user.user_id) or self._clock()
            requests.append(RequestedReviewer(uid, requested_at, user.login, user.user_id))
        await self._coordinator.sync_review_requests(ticket.ticket_id, requests)

    async def _report_review_requests(
        self,
        ticket: Ticket,
        snapshot: PullRequestSnapshot | None,
        sync_state: PullRequestSyncState | None,
        *,
        returned_ids: Collection[int] = (),
        pending_assignee: bool = False,
    ) -> tuple[tuple[tuple[int, str], ...], bool]:
        """Post new review requests that ticket routing does not ping for.

        Returns the reviewers to remember and whether some messages must be retried.
        """
        known = sync_state.requested_reviewers if sync_state is not None else ()
        if snapshot is None:
            return known, False
        requested = _requested_users(snapshot)
        # /newticket saves the reviewers without reporting them. No head is saved until then
        first_sync = sync_state is None or (
            not sync_state.initial_reviews_checked and sync_state.last_head_sha is None
        )
        known_ids = set() if first_sync else {user_id for user_id, _login in known}.difference(returned_ids)
        # Their assignment is applied after the queued GitHub write and sends the ping
        joining_ids = {user.user_id for user in snapshot.assignees} if pending_assignee else set()
        failed_ids: set[int] = set()
        for user_id, login in requested:
            if user_id in known_ids:
                continue
            if user_id in joining_ids:
                failed_ids.add(user_id)
                continue
            # Someone may have claimed or left the ticket on Discord during the GitHub requests
            current = await self._store.get_ticket(ticket.ticket_id)
            if current is None or current.state not in (TicketState.OPEN, TicketState.CLAIMED):
                break
            user = GitHubUser(user_id, login)
            message = await self._review_request_message(
                current,
                user,
                synced_ticket=ticket,
                first_sync=first_sync,
            )
            if message is None:
                continue
            target, content = message
            if not await self._deliver_activity_ping(
                ticket, target=target, content=content, action="report review request"
            ):
                failed_ids.add(user_id)
            elif isinstance(target, int):
                await self._store.record_review_request_ping(
                    ticket.ticket_id, target, user, self._clock()
                )
        return tuple(user for user in requested if user[0] not in failed_ids), bool(failed_ids)

    async def _review_request_message(
        self, ticket: Ticket, user: GitHubUser, *, synced_ticket: Ticket, first_sync: bool
    ) -> tuple[int | SkippedPing, str] | None:
        """Return the target and text for a new request, or None if no message is needed.

        Routing can act on the request between `synced_ticket` and the current `ticket`.
        """
        if _is_pr_author(
            user,
            github_author_id=ticket.github_author_id,
            github_author_login=ticket.github_author_login,
        ):
            return None
        profile = await self._store.find_profile_by_github_user(
            ticket.guild_id, github_user_id=user.user_id, github_login=user.login
        )
        if profile is None:
            reason = SkippedPingReason.UNKNOWN_USER
        elif self._is_handled_by_routing(ticket, profile.user_id):
            return None
        elif not self._is_eligible_member(ticket.guild_id, profile.user_id):
            reason = SkippedPingReason.NO_ACCESS
        elif profile.user_id == ticket.author_id:
            reason = SkippedPingReason.OPENED_TICKET
        else:
            return await self._eligible_reviewer_message(
                ticket,
                profile,
                user.login,
                ping_covers_request=(
                    first_sync or self._is_handled_by_routing(synced_ticket, profile.user_id)
                ),
            )
        skipped = SkippedPing(user.login, reason)
        return skipped, pr_review_request_notification(skipped)

    async def _eligible_reviewer_message(
        self, ticket: Ticket, reviewer: Profile, login: str, *, ping_covers_request: bool
    ) -> tuple[int | SkippedPing, str] | None:
        (history,) = await self._store.candidate_history(ticket.ticket_id, (reviewer.user_id,))
        if history.was_pinged and not (history.declined or history.unassigned):
            # Routing pings each person once per ticket, so a repeated request is pinged here
            target = None if ping_covers_request else _push_ping_target(reviewer)
            if target is None:
                return None
            return target, pr_rereview_activity_notification(target, url=ticket.pr_url)
        reason = self._routing_skip_reason(ticket, history)
        if reason is not None:
            skipped = SkippedPing(login, reason)
            return skipped, pr_review_request_notification(skipped)
        if ticket.state is TicketState.CLAIMED:
            # Routing stops once someone claims the ticket
            return reviewer.user_id, direct_review_notification(f"<@{reviewer.user_id}>")
        return None

    @staticmethod
    def _routing_skip_reason(
        ticket: Ticket, history: CandidateHistory
    ) -> SkippedPingReason | None:
        if ticket.routing_mode not in (RoutingMode.AUTOMATIC, RoutingMode.DIRECT_AUTOMATIC):
            return SkippedPingReason.TICKET_PINGS_DISABLED
        if history.declined:
            return SkippedPingReason.DECLINED
        if history.unassigned:
            return SkippedPingReason.UNASSIGNED
        return None

    @staticmethod
    def _is_handled_by_routing(ticket: Ticket, user_id: int) -> bool:
        """Whether this reviewer holds the ticket or has a ping on the way."""
        if ticket.reviewer(user_id) or user_id == ticket.pending_target_id:
            return True
        if ticket.state is not TicketState.OPEN or ticket.next_action is not NextAction.DIRECT_PING:
            return False
        if ticket.github_direct_target_id is not None:
            return user_id == ticket.github_direct_target_id
        return user_id == ticket.direct_target_id

    async def _notify_pr_reviews(
        self,
        ticket: Ticket,
        *,
        timeline_events: Sequence[TimelineEvent] | None,
        prev_notified_ids: Sequence[str],
    ) -> tuple[tuple[str, ...], bool]:
        if not timeline_events:
            return tuple(prev_notified_ids), False
        author_profile = await self._resolve_pr_author_profile(ticket)
        grouped = _group_review_candidates(
            ticket,
            timeline_events=timeline_events,
            prev_notified_ids=set(prev_notified_ids),
            author_profile=author_profile,
        )
        if not grouped:
            return tuple(prev_notified_ids), False

        handled_ids: list[str] = []
        had_failure = False
        ordered = sorted(
            grouped.values(),
            key=lambda item: (item[0].occurred_at, item[0].event_id),
        )
        for event, event_ids in ordered:
            review_state = event.review_state or "commented"
            target = _review_ping_target(ticket, author_profile, review_state)
            if target is None or event.actor is None:
                handled_ids.extend(event_ids)
                continue
            content = pr_review_activity_notification(
                target,
                reviewer_login=event.actor.login,
                review_state=review_state,
                url=event.html_url or ticket.pr_url,
            )
            delivered = await self._deliver_activity_ping(
                ticket,
                target=target,
                content=content,
                action="send PR review ping",
            )
            if delivered:
                handled_ids.extend(event_ids)
            else:
                had_failure = True
        return (*prev_notified_ids, *handled_ids), had_failure

    async def _sync_reviewer_activity(
        self,
        ticket: Ticket,
        prior_assignees: dict[int, datetime],
        snapshot: PullRequestSnapshot | None,
        sync_state: PullRequestSyncState | None,
        timeline_events: Sequence[TimelineEvent] | None,
        *,
        seen_event_ids: set[str],
    ) -> tuple[str | None, bool, bool]:
        known = {uid for uid, _ in sync_state.requested_reviewers} if sync_state else set()
        requested = {user.user_id for user in _effective_requests(snapshot, sync_state)}
        progress, retry_history = await self._advance_review_progress(
            ticket, timeline_events, new_requests=requested - known
        )
        head = (snapshot.head_sha if snapshot else None) or (
            sync_state.last_head_sha if sync_state else None
        )
        recipients = []
        for reviewer in ticket.assigned:
            uid = reviewer.user_id
            pending = progress[uid].rereview_ping_pending
            if pending:
                current = await self._store.get_ticket(ticket.ticket_id)
                if current is None or current.reviewer(uid) != reviewer:
                    continue
                progress[uid] = await self._deliver_reviewer_ping(
                    ticket, reviewer, progress[uid],
                    requested=reviewer.github_user_id in requested,
                )
            if pending or prior_assignees.get(uid) != reviewer.assigned_at:
                progress[uid] = replace(progress[uid], silent_head_sha=head)
            elif head is None or reviewer.progress.silent_head_sha != head:
                recipients.append(reviewer)
                if reviewer.progress.silent_head_sha:
                    progress[uid] = replace(progress[uid], silent_head_sha=None)
        next_head_sha, retry_push = await self._sync_push(
            ticket,
            progress,
            recipients=recipients,
            snapshot=snapshot,
            sync_state=sync_state,
            timeline_events=timeline_events,
            seen_event_ids=seen_event_ids,
        )

        return next_head_sha, retry_push, retry_history or any(
            p.rereview_ping_pending for p in progress.values()
        )

    async def _advance_review_progress(
        self,
        ticket: Ticket,
        timeline_events: Sequence[TimelineEvent] | None,
        *,
        new_requests: set[int],
    ) -> tuple[dict[int, ReviewProgress], bool]:
        request_times = _request_times(timeline_events or ())
        assignment_times = {
            event.actor.user_id: event.occurred_at
            for event in _ordered_timeline_events(timeline_events or ())
            if event.kind == "assigned" and event.actor
        }
        updated = {r.user_id: r.progress for r in ticket.assigned}
        recent = _ordered_timeline_events(timeline_events or ())
        history: list[TimelineEvent] | None = None
        retry = False
        for reviewer in ticket.assigned:
            if reviewer.github_user_id is None and not reviewer.github_username:
                continue
            previous = reviewer.progress
            github_id = reviewer.github_user_id
            # The bot can record an assignment later than GitHub did
            if (
                github_id is not None
                and github_id in new_requests
                and github_id in request_times
                and request_times[github_id]
                >= assignment_times.get(github_id, reviewer.assigned_at.replace(microsecond=0))
            ):
                previous = replace(previous, rereview_ping_pending=True)
            if not previous.history_read and history is None and not retry:
                # One full read serves everyone who joined since the previous poll
                events = await self._reread_timeline(ticket)
                if events is None:
                    retry = True
                else:
                    history = _ordered_timeline_events(events)
            if not previous.history_read and history is None:
                updated[reviewer.user_id] = previous
                continue
            progress = advance_review_progress(
                previous,
                recent if previous.history_read else history or (),
                is_reviewer=partial(_is_profile_user, reviewer),
            )
            newly_requested = (
                progress.status is ReviewStatus.REREVIEW_REQUESTED
                and (previous.history_read or (
                    progress.since is not None and progress.since > reviewer.assigned_at
                ))
                and progress.event_id != previous.event_id
            )
            updated[reviewer.user_id] = replace(
                progress, history_read=True,
                rereview_ping_pending=(
                    progress.rereview_ping_pending
                    or newly_requested
                    or (
                        previous.rereview_ping_pending
                        and not previous.history_read
                        and _awaits_review(history or (), reviewer)
                    )
                ),
            )
        return updated, retry

    async def _reread_timeline(
        self, ticket: Ticket
    ) -> Sequence[TimelineEvent] | None:
        """Read the timeline without moving the cursor the rest of the sync uses."""
        repo_parts = _split_repo(ticket.repository_full_name)
        if repo_parts is None:
            return None
        try:
            result = await self._client.list_issue_timeline(*repo_parts, ticket.pr_number)
        except GitHubRequestError:
            # Failing the sync here would repeat the activity pings it already sent
            log.info("GitHub timeline is unavailable for ticket %s", ticket.ticket_id)
            return None
        return None if result.not_found else result.value or ()

    async def _deliver_reviewer_ping(
        self, ticket: Ticket, reviewer: AssignedReviewer, progress: ReviewProgress, *, requested: bool
    ) -> ReviewProgress:
        """Tell an assigned reviewer about their assignment, first request or repeated request."""
        settled = replace(progress, rereview_ping_pending=False)
        profile = await self._store.get_profile(ticket.guild_id, reviewer.user_id)
        target: int | SkippedPing | None
        if progress.status is ReviewStatus.REREVIEW_REQUESTED:
            target = _push_ping_target(profile)
            if target is None:
                return settled
            content = pr_rereview_activity_notification(target, url=ticket.pr_url)
        elif profile is None or not reviewer.github_username:
            return settled
        else:
            target = reviewer.user_id
            if ticket.routing_mode not in (RoutingMode.AUTOMATIC, RoutingMode.DIRECT_AUTOMATIC):
                target = SkippedPing(reviewer.github_username, SkippedPingReason.TICKET_PINGS_DISABLED)
            if not requested:
                content = pr_assigned_notification(target)
            elif isinstance(target, SkippedPing):
                content = pr_review_request_notification(target)
            else:
                content = direct_review_notification(f"<@{target}>")
        delivered = await self._deliver_activity_ping(
            ticket,
            target=target,
            content=content,
            action="send reviewer ping",
        )
        if not delivered:
            return progress
        if (
            isinstance(target, int)
            and progress.status is not ReviewStatus.REREVIEW_REQUESTED
            and reviewer.github_user_id is not None
        ):
            await self._store.record_review_request_ping(
                ticket.ticket_id, target,
                GitHubUser(reviewer.github_user_id, reviewer.github_username or ""), self._clock(),
            )
        return settled

    async def _save_review_progress(
        self, ticket: Ticket, progress: dict[int, ReviewProgress], *, commits_pushed: bool
    ) -> None:
        for reviewer in ticket.assigned:
            current = progress[reviewer.user_id]
            # Commits found together with a new review may predate it
            if (
                commits_pushed
                and current.event_id == reviewer.progress.event_id
                and current.status in (ReviewStatus.CHANGES_REQUESTED, ReviewStatus.APPROVED)
            ):
                current = replace(current, commits_pushed_at=self._clock())
            if current != reviewer.progress:
                await self._coordinator.sync_review_progress(
                    ticket.ticket_id, expected=reviewer, progress=current
                )

    async def _sync_push(
        self,
        ticket: Ticket,
        progress: dict[int, ReviewProgress],
        *,
        recipients: Sequence[AssignedReviewer],
        snapshot: PullRequestSnapshot | None,
        sync_state: PullRequestSyncState | None,
        timeline_events: Sequence[TimelineEvent] | None,
        seen_event_ids: set[str],
    ) -> tuple[str | None, bool]:
        """Report new commits and conflicts, and return the settled head and whether to retry."""
        previous_head = sync_state.last_head_sha if sync_state is not None else None
        next_head = (snapshot.head_sha if snapshot is not None else None) or previous_head
        force_pushes = [
            event
            for event in timeline_events or ()
            if event.kind == "head_ref_force_pushed"
            and event.occurred_at >= ticket.created_at
            and event.event_id not in seen_event_ids
        ]
        push = None
        if ticket.state is TicketState.CLAIMED and snapshot is not None:
            push = await self._classify_push(
                ticket, snapshot, sync_state, timeline_events, force_pushed=bool(force_pushes)
            )
        settled = True
        if push is Push.UNLISTED:
            settled = not recipients or self._listing_overdue(ticket, next_head)
            push = Push.COMMITS
        if settled and push is Push.COMMITS and recipients:
            settled = await self._ping_reviewer_about_push(
                ticket, recipients,
                lambda target: pr_push_activity_notification(
                    target, url=_push_url(ticket, next_head), force_pushed=bool(force_pushes)
                ),
                force_pushes=force_pushes,
            )
        await self._save_review_progress(
            ticket, progress, commits_pushed=settled and push is Push.COMMITS
        )
        if not settled:
            return previous_head, True
        self._unlisted_heads.pop(self._ticket_pr_key(ticket), None)
        merged_at = ticket.conflict_merge_at
        if not recipients or push is Push.COMMITS:
            merged_at = None
        elif push is Push.CONFLICT_MERGE or (push is Push.BASE_MERGE and ticket.has_conflicts):
            merged_at = self._clock()
        merged_at, retry = await self._deliver_conflict_ping(
            ticket, recipients, merged_at, snapshot, next_head
        )
        if merged_at != ticket.conflict_merge_at:
            await self._store.set_conflict_merge(ticket.ticket_id, merged_at)
        await self._sync_conflicts(ticket, snapshot)
        return next_head, retry

    async def _classify_push(
        self,
        ticket: Ticket,
        snapshot: PullRequestSnapshot,
        sync_state: PullRequestSyncState | None,
        timeline_events: Sequence[TimelineEvent] | None,
        *,
        force_pushed: bool,
    ) -> Push | None:
        if (
            sync_state is None
            or not sync_state.last_head_sha
            or not snapshot.head_sha
            or snapshot.head_sha == sync_state.last_head_sha
        ):
            return None
        if force_pushed:
            return Push.COMMITS
        if timeline_events is None or sync_state.timeline_page > 1:
            # Merged commits are listed by date, so they can be on an earlier page
            timeline_events = await self._reread_timeline(ticket)
        return classify_push(
            timeline_events or (),
            head=snapshot.head_sha,
            previous_head=sync_state.last_head_sha,
        )

    def _listing_overdue(self, ticket: Ticket, head: str | None) -> bool:
        """Give the timeline time to catch up with the PR before assuming new commits."""
        now = self._clock()
        pr_key = self._ticket_pr_key(ticket)
        known_head, since = self._unlisted_heads.get(pr_key, (None, now))
        if known_head == head:
            return now - since >= _PUSH_SETTLE_TIME
        self._unlisted_heads[pr_key] = (head, now)
        return False

    @staticmethod
    def _ticket_pr_key(ticket: Ticket) -> tuple[int, int, int]:
        return ticket.guild_id, ticket.repository_id, ticket.pr_number

    async def _sync_conflicts(
        self, ticket: Ticket, snapshot: PullRequestSnapshot | None
    ) -> None:
        if snapshot is None or snapshot.mergeable is None:
            return
        has_conflicts = not snapshot.mergeable
        if has_conflicts != ticket.has_conflicts:
            await self._coordinator.sync_conflicts(
                ticket.ticket_id, has_conflicts=has_conflicts
            )

    async def _deliver_conflict_ping(
        self,
        ticket: Ticket,
        recipients: Sequence[AssignedReviewer],
        merged_at: datetime | None,
        snapshot: PullRequestSnapshot | None,
        head: str | None,
    ) -> tuple[datetime | None, bool]:
        if merged_at is None or snapshot is None or snapshot.mergeable is None:
            return merged_at, False
        if not snapshot.mergeable:
            unresolved = self._clock() - merged_at >= _PUSH_SETTLE_TIME
            return (None, False) if unresolved else (merged_at, True)
        delivered = await self._ping_reviewer_about_push(
            ticket,
            [r for r in recipients if r.assigned_at <= merged_at],
            lambda target: pr_conflicts_resolved_notification(
                target, url=_push_url(ticket, head)
            ),
        )
        return (None, False) if delivered else (merged_at, True)

    async def _ping_reviewer_about_push(
        self,
        ticket: Ticket,
        recipients: Sequence[AssignedReviewer],
        notification: Callable[[tuple[int, ...] | tuple[SkippedPing, ...]], str],
        *,
        force_pushes: Sequence[TimelineEvent] = (),
    ) -> bool:
        pusher = (
            max(force_pushes, key=lambda e: (e.occurred_at, e.event_id)).actor
            if force_pushes else None
        )
        current = await self._store.get_ticket(ticket.ticket_id)
        if current is None or (pusher and pusher.is_bot):
            return True
        targets: list[int] = []
        skipped: list[SkippedPing] = []
        for reviewer in recipients:
            active = current.reviewer(reviewer.user_id)
            if active is None or active.assigned_at != reviewer.assigned_at:
                continue
            profile = await self._store.get_profile(ticket.guild_id, reviewer.user_id)
            if profile is None or (pusher and _is_profile_user(active, pusher)):
                continue
            target = _push_ping_target(replace(profile, github_username=active.github_username))
            if isinstance(target, int):
                targets.append(target)
            elif target:
                skipped.append(target)
        if not targets and not skipped:
            return True
        visible, content = bounded_activity_notification(
            tuple(targets) if targets else tuple(skipped), notification
        )
        return await self._deliver_activity_ping(
            ticket,
            target=visible[0] if len(visible) == 1 else visible,
            content=content,
            action="send PR push ping",
        )

    async def _apply_pr_snapshot_updates(
        self,
        ticket: Ticket,
        snapshot: PullRequestSnapshot | None,
        *,
        timeline_events: Sequence[TimelineEvent],
        seen_event_ids: set[str],
        had_pending_add_label: bool,
        had_pending_request_teams: bool,
        discovery_snapshot: PullRequestSnapshot | None = None,
    ) -> Ticket | None:
        if snapshot is None:
            log.warning(
                "GitHub returned 404 for %s#%s; keeping active ticket %s intact",
                ticket.repository_full_name,
                ticket.pr_number,
                ticket.ticket_id,
            )
            return None
        if not snapshot.is_open or snapshot.draft:
            await self._finish_ticket_from_github(ticket)
            return None
        if not snapshot.has_label(TICKET_LABEL):
            pending_add = (
                had_pending_add_label
                or self._predates_label_addition(ticket.guild_id, snapshot)
                or await self._store.has_pending_outbox(
                    ticket.guild_id,
                    ticket.repository_id,
                    ticket.pr_number,
                    (GitHubOutboxOperation.ADD_LABEL,),
                    include_failed=True,
                )
            )
            if not pending_add:
                await self._finish_ticket_from_github(ticket)
                return None

        pending_teams = had_pending_request_teams or await self._store.has_pending_outbox(
            ticket.guild_id,
            ticket.repository_id,
            ticket.pr_number,
            (GitHubOutboxOperation.REQUEST_TEAMS,),
        )
        if pending_teams:
            new_team_ids = ticket.team_ids
            new_team_display = ticket.team_display
        else:
            guild_teams = await self._store.list_teams(ticket.guild_id)
            new_team_ids, new_team_display = _resolve_synced_teams(
                ticket, snapshot, guild_teams, timeline_events, seen_event_ids,
                # The request can be removed while the initial Discord post is in flight.
                requested_since=(
                    min(ticket.created_at, discovery_snapshot.updated_at)
                    if discovery_snapshot is not None else ticket.created_at
                ),
            )

        new_title = snapshot.title.strip() or ticket.pr_title
        if (
            new_title != ticket.pr_title
            or new_team_ids != ticket.team_ids
            or new_team_display != ticket.team_display
        ):
            await self._coordinator.sync_from_github(
                ticket.ticket_id,
                pr_title=new_title,
                team_ids=new_team_ids,
                team_display=new_team_display,
                defer_initial_schedule=discovery_snapshot is not None,
            )
            refreshed = await self._store.get_ticket(ticket.ticket_id)
            if refreshed is None or refreshed.state not in (
                TicketState.OPEN,
                TicketState.CLAIMED,
            ):
                return None
            return refreshed
        return ticket

    async def _claim_candidates(
        self,
        ticket: Ticket,
        *,
        snapshot: PullRequestSnapshot | None,
        timeline_events: Sequence[TimelineEvent],
        seen_event_ids: set[str],
        include_pre_creation_reviews: bool = False,
        prior_requests: tuple[int, ...] = (),
        observed_assignees: frozenset[int] = frozenset(),
    ) -> bool:
        candidates = _chronological_claim_candidates(
            ticket,
            snapshot=snapshot,
            timeline_events=timeline_events,
            seen_event_ids=seen_event_ids,
            include_pre_creation_reviews=include_pre_creation_reviews,
            observed_assignees=observed_assignees,
            prior_requests=prior_requests,
        )
        claimed = {r.user_id for r in ticket.assigned}
        removal_times = {
            event.actor.user_id: event.occurred_at
            for event in _ordered_timeline_events(timeline_events)
            if event.kind == "unassigned" and event.actor and event.event_id not in seen_event_ids
        }
        for change in candidates:
            if isinstance(change, AssignedReviewer):
                removed = await self._coordinator.unassign_from_github(
                    ticket.ticket_id, expected=change,
                    # A review request can follow the removal before the bot sees either
                    removed_at=removal_times.get(change.github_user_id or 0),
                )
                if removed.success:
                    claimed.discard(change.user_id)
                continue
            if change.queue_assign and claimed and not change.requested:
                continue
            member_id = await self._resolve_eligible_member(ticket.guild_id, change.user)
            if member_id is None or member_id == ticket.author_id or member_id in claimed:
                continue
            result = await self._coordinator.claim_from_github(
                ticket.ticket_id,
                user_id=member_id,
                github_user=change.user,
                queue_github_assign=change.queue_assign,
                respect_exclusions=change.historical,
                requested=change.requested,
                expected_request=ticket.request(member_id),
                ping=change.ping,
            )
            if result.success:
                claimed.add(member_id)
        return bool(claimed)

    async def _reconcile_requested_reviewers(
        self,
        ticket: Ticket,
        requested_reviewers: Sequence[GitHubUser],
    ) -> bool:
        if (
            ticket.state is not TicketState.OPEN
            or ticket.routing_mode
            not in (RoutingMode.AUTOMATIC, RoutingMode.DIRECT_AUTOMATIC)
            or ticket.current_target_id is not None
            or ticket.pending_target_id is not None
            or (
                ticket.next_action is NextAction.DIRECT_PING
                and ticket.github_direct_target_id is None
            )
        ):
            return False
        candidates: dict[int, GitHubUser] = {}
        for user in requested_reviewers:
            if user.is_bot or _is_pr_author(
                user,
                github_author_id=ticket.github_author_id,
                github_author_login=ticket.github_author_login,
            ):
                continue
            member_id = await self._resolve_eligible_member(ticket.guild_id, user)
            if member_id is None or member_id == ticket.author_id:
                continue
            candidates[member_id] = user
        result = await self._coordinator.reconcile_github_direct_reviewer(
            ticket.ticket_id,
            candidates=candidates,
        )
        return result.success

    async def _resolve_eligible_member(
        self,
        guild_id: int,
        user: GitHubUser,
    ) -> int | None:
        profile = await self._store.find_profile_by_github_user(
            guild_id,
            github_user_id=user.user_id,
            github_login=user.login,
        )
        if profile is None:
            return None
        if not self._is_eligible_member(guild_id, profile.user_id):
            return None
        return profile.user_id

    async def _finish_ticket_from_github(self, ticket: Ticket) -> None:
        await self._coordinator.finish_from_github(ticket.ticket_id)

    # ------------------------------------------------------------------
    # Background Loops
    # ------------------------------------------------------------------

    async def _outbox_loop(self) -> None:
        while not self._stopping:
            self._outbox_wake.clear()
            try:
                await self.drain_outbox_once()
                next_due = await self._store.nearest_outbox_time()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.exception("GitHub Tickets outbox loop failed")
                await self._support.report_global_error(
                    source="GitHubTickets", action="GitHub outbox worker", error=error
                )
                await asyncio.sleep(5)
                continue
            if next_due is None:
                await self._outbox_wake.wait()
                continue
            delay = max(0.0, (next_due - self._clock()).total_seconds())
            try:
                await asyncio.wait_for(self._outbox_wake.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    async def _team_sync_loop(self) -> None:
        while not self._stopping:
            try:
                await self.sync_due_teams()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.exception("GitHub Tickets team sync loop failed")
                await self._support.report_global_error(
                    source="GitHubTickets", action="GitHub team sync loop", error=error
                )
            await asyncio.sleep(min(3600.0, max(60.0, self._team_sync_seconds / 24)))

    async def _search_poll_loop(self) -> None:
        while not self._stopping:
            complete = False
            try:
                complete = await self.poll_labeled_pull_requests_once()
            except asyncio.CancelledError:
                raise
            except GitHubRequestError as error:
                if error.rate_limited and error.retry_at is not None:
                    delay = max(
                        self._search_poll_seconds,
                        (error.retry_at - self._clock()).total_seconds(),
                    )
                    await asyncio.sleep(delay)
                    continue
                if not error.retryable:
                    await self._support.report_global_error(
                        source="GitHubTickets", action="GitHub discovery poll", error=error
                    )
            except Exception as error:
                log.exception("GitHub Tickets discovery poll loop failed")
                await self._support.report_global_error(
                    source="GitHubTickets", action="GitHub discovery poll", error=error
                )
            await self._wait_for_poll(
                self._search_wake, self._search_poll_seconds, complete=complete
            )

    async def _active_poll_loop(self) -> None:
        while not self._stopping:
            complete = False
            try:
                complete = await self.poll_active_tickets_once()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.exception("GitHub Tickets active poll loop failed")
                await self._support.report_global_error(
                    source="GitHubTickets", action="GitHub active poll", error=error
                )
            await self._wait_for_poll(
                self._active_wake, self._active_poll_seconds, complete=complete
            )

    async def _wait_for_poll(
        self, wake: asyncio.Event, poll_seconds: float, *, complete: bool
    ) -> None:
        # GitHub search can lag, so poll once more soon after connecting
        settled = asyncio.get_running_loop().time() - self._relay_changed_at >= poll_seconds
        relayed = self._relay_connected and settled and complete
        delay = self._relayed_poll_seconds if relayed else poll_seconds
        try:
            await asyncio.wait_for(wake.wait(), delay)
        except asyncio.TimeoutError:
            pass
        wake.clear()

    async def _event_loop(self) -> None:
        loop = asyncio.get_running_loop()
        while not self._stopping:
            self._event_wake.clear()
            now = loop.time()
            for key in tuple(self._event_checks):
                checks = self._event_checks[key]
                if checks[0] > now:
                    continue
                checks.pop(0)
                if not checks:
                    del self._event_checks[key]
                try:
                    await self.check_pull_request(*key)
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    log.exception("GitHub Tickets event check failed for %s#%s", *key)
                    await self._support.report_global_error(
                        source="GitHubTickets", action="GitHub event check", error=error
                    )
            next_check = min((checks[0] for checks in self._event_checks.values()), default=None)
            try:
                await asyncio.wait_for(
                    self._event_wake.wait(),
                    None if next_check is None else max(0.0, next_check - loop.time()),
                )
            except asyncio.TimeoutError:
                pass
