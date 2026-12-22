from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from .github_app import (
    GitHubAppClient,
    GitHubAssigneeUnavailable,
    GitHubRequestError,
    GitHubUser,
    PullRequestSnapshot,
    TimelineEvent,
    select_leaf_child_teams,
)
from .models import (
    GitHubOutboxItem,
    GitHubOutboxOperation,
    PullRequestSyncState,
    ReviewTeam,
    Ticket,
    TicketState,
)
from .settings import GuildSettings
from .store import GitHubTicketsStore

TICKET_LABEL = "discord-ticket"
DEFAULT_SEARCH_POLL_SECONDS = 30.0
DEFAULT_ACTIVE_POLL_SECONDS = 60.0
DEFAULT_TEAM_SYNC_SECONDS = 24 * 60 * 60
_OUTBOX_MAX_ATTEMPTS = 8
_OUTBOX_BASE_BACKOFF_SECONDS = 5.0
_OUTBOX_MAX_BACKOFF_SECONDS = 300.0
_CLAIMING_REVIEW_STATES = frozenset({"approved", "changes_requested"})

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


def _order_assignees_by_timeline(
    assignees: Sequence[GitHubUser],
    timeline_events: Sequence[TimelineEvent],
) -> tuple[GitHubUser, ...]:
    """Order currently assigned GitHub users by their latest active assignment time."""
    if len(assignees) <= 1:
        return tuple(assignees)
    assigned_at_by_id: dict[int, datetime] = {}
    for event in sorted(timeline_events, key=lambda item: (item.occurred_at, item.event_id)):
        if event.kind == "assigned":
            assigned_at_by_id[event.actor.user_id] = event.occurred_at
        elif event.kind == "unassigned":
            assigned_at_by_id.pop(event.actor.user_id, None)
    indexed = list(enumerate(assignees))
    indexed.sort(
        key=lambda pair: (
            pair[1].user_id not in assigned_at_by_id,
            assigned_at_by_id.get(pair[1].user_id, datetime.max.replace(tzinfo=timezone.utc)),
            pair[0],
        )
    )
    return tuple(user for _, user in indexed)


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
        on_ticket_finished: Callable[[Ticket], Awaitable[None]] | None = None,
        clock: Callable[[], datetime] = _utc_now,
        search_poll_seconds: float = DEFAULT_SEARCH_POLL_SECONDS,
        active_poll_seconds: float = DEFAULT_ACTIVE_POLL_SECONDS,
        team_sync_seconds: float = DEFAULT_TEAM_SYNC_SECONDS,
    ) -> None:
        self._store = store
        self._client = client
        self._coordinator = coordinator
        self._support = support
        self._get_guild_ids = get_guild_ids
        self._get_settings = get_settings
        self._is_eligible_member = is_eligible_member
        self._on_ticket_finished = on_ticket_finished
        self._clock = clock
        self._search_poll_seconds = search_poll_seconds
        self._active_poll_seconds = active_poll_seconds
        self._team_sync_seconds = team_sync_seconds

        self._search_etag: str | None = None
        self._outbox_wake = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._stopping = False

    def start(self) -> None:
        if self._tasks:
            return
        self._stopping = False
        self._tasks = [
            asyncio.create_task(self._outbox_loop(), name="github-tickets-outbox"),
            asyncio.create_task(self._team_sync_loop(), name="github-tickets-team-sync"),
            asyncio.create_task(self._search_poll_loop(), name="github-tickets-search-poll"),
            asyncio.create_task(self._active_poll_loop(), name="github-tickets-active-poll"),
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
        leaf_teams = select_leaf_child_teams(all_teams, parent_slug)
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
                if error.rate_limited:
                    log.info("GitHub team sync deferred due to rate limit")
                    return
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
        if item.operation is GitHubOutboxOperation.ADD_LABEL:
            await self._client.add_label(owner, repo, item.pr_number, str(payload))
        elif item.operation is GitHubOutboxOperation.REMOVE_LABEL:
            await self._client.remove_label(owner, repo, item.pr_number, str(payload))
        elif item.operation is GitHubOutboxOperation.REQUEST_TEAMS:
            slugs = [str(slug) for slug in payload] if isinstance(payload, list) else []
            await self._client.request_team_reviewers(owner, repo, item.pr_number, slugs)
        elif item.operation is GitHubOutboxOperation.ADD_ASSIGNEE:
            await self._client.add_assignee(owner, repo, item.pr_number, str(payload))
        elif item.operation is GitHubOutboxOperation.REMOVE_ASSIGNEE:
            await self._client.remove_assignee(owner, repo, item.pr_number, str(payload))

    async def _process_outbox_item(self, item: GitHubOutboxItem) -> None:
        repo_parts = _split_repo(item.repository_full_name)
        if repo_parts is None:
            await self._store.complete_outbox(item.outbox_id)
            return
        owner, repo = repo_parts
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
        except GitHubRequestError as error:
            if error.retryable and item.attempts + 1 < _OUTBOX_MAX_ATTEMPTS:
                now = self._clock()
                backoff = min(
                    _OUTBOX_MAX_BACKOFF_SECONDS,
                    _OUTBOX_BASE_BACKOFF_SECONDS * (2 ** item.attempts),
                )
                retry_at = now + timedelta(seconds=backoff)
                if error.retry_at is not None and error.retry_at > retry_at:
                    retry_at = error.retry_at
                await self._store.reschedule_outbox(item.outbox_id, retry_at, now)
                return
            await self._support.report_operational_error(
                guild_id=item.guild_id,
                source="GitHubTickets",
                action=f"GitHub {item.operation.value}",
                error=error,
            )
            await self._store.complete_outbox(item.outbox_id)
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
            await self._store.complete_outbox(item.outbox_id)
        else:
            await self._store.complete_outbox(item.outbox_id)

    # ------------------------------------------------------------------
    # Discovery Polling (discord-ticket label -> create Discord ticket)
    # ------------------------------------------------------------------

    async def poll_labeled_pull_requests_once(self) -> None:
        configured_guilds: list[int] = []
        for guild_id in tuple(self._get_guild_ids()):
            guild_settings = await self._get_settings(guild_id)
            if guild_settings.ticket_channel_id is not None:
                configured_guilds.append(guild_id)
        if not configured_guilds:
            return

        result = await self._client.search_labeled_pull_requests(
            TICKET_LABEL, etag=self._search_etag
        )
        self._search_etag = result.etag
        if not result.modified or not result.value:
            return

        active_tickets = await self._store.list_active_tickets()
        active_keys = {
            (
                ticket.guild_id,
                ticket.repository_full_name.casefold(),
                ticket.pr_number,
            )
            for ticket in active_tickets
            if ticket.repository_full_name and ticket.pr_number > 0
        }

        for item in result.value:
            if item.draft:
                continue
            repo_parts = _split_repo(item.repository_full_name)
            if repo_parts is None:
                continue
            needed_guilds = [
                guild_id
                for guild_id in configured_guilds
                if (guild_id, item.repository_full_name.casefold(), item.pr_number)
                not in active_keys
            ]
            if not needed_guilds:
                continue
            owner, repo = repo_parts
            pr_result = await self._client.get_pull_request(owner, repo, item.pr_number)
            snapshot = pr_result.value
            if (
                snapshot is None
                or not snapshot.is_open
                or snapshot.draft
                or not snapshot.has_label(TICKET_LABEL)
            ):
                continue
            for guild_id in needed_guilds:
                await self._maybe_create_ticket_from_snapshot(guild_id, snapshot)

    async def _maybe_create_ticket_from_snapshot(
        self,
        guild_id: int,
        snapshot: PullRequestSnapshot,
    ) -> None:
        if (
            await self._store.get_active_ticket_by_pr(
                guild_id, snapshot.repository_id, snapshot.pr_number
            )
            is not None
        ):
            return
        if await self._store.has_pending_outbox(
            guild_id,
            snapshot.repository_id,
            snapshot.pr_number,
            (GitHubOutboxOperation.REMOVE_LABEL,),
        ):
            return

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
            return

        # Seed PR sync watermark and reflect any existing eligible assignee immediately.
        repo_parts = _split_repo(snapshot.repository_full_name)
        timeline_events: tuple[TimelineEvent, ...] = ()
        timeline_etag: str | None = None
        if repo_parts is not None:
            try:
                tl = await self._client.list_issue_timeline(
                    repo_parts[0], repo_parts[1], snapshot.pr_number
                )
                timeline_events = tl.value or ()
                timeline_etag = tl.etag
            except GitHubRequestError:
                pass
        now = self._clock()
        await self._store.save_pr_sync_state(
            PullRequestSyncState(
                repository_id=snapshot.repository_id,
                pr_number=snapshot.pr_number,
                pr_etag=snapshot.etag,
                timeline_etag=timeline_etag,
                last_timeline_at=max(
                    (event.occurred_at for event in timeline_events),
                    default=now,
                ),
                last_event_ids=tuple(event.event_id for event in timeline_events[-100:]),
                updated_at=now,
            )
        )
        ticket = await self._store.get_active_ticket_by_pr(
            guild_id, snapshot.repository_id, snapshot.pr_number
        )
        if ticket is not None and snapshot.assignees:
            await self._claim_first_eligible_assignee(
                ticket, snapshot.assignees, timeline_events
            )

    # ------------------------------------------------------------------
    # Active Ticket Reconciliation (REST + Timeline API)
    # ------------------------------------------------------------------

    async def poll_active_tickets_once(self) -> None:
        tickets = await self._store.list_active_tickets()
        for ticket in tickets:
            if self._stopping:
                return
            if ticket.repository_id <= 0 or ticket.pr_number <= 0 or not ticket.repository_full_name:
                continue
            try:
                await self.sync_active_ticket(ticket)
            except asyncio.CancelledError:
                raise
            except GitHubRequestError as error:
                if error.rate_limited:
                    log.info("GitHub active ticket sync deferred due to rate limit")
                    return
                if not error.retryable:
                    await self._support.report_operational_error(
                        guild_id=ticket.guild_id,
                        source="GitHubTickets",
                        action="sync pull request",
                        error=error,
                        channel_id=ticket.channel_id,
                        thread_id=ticket.thread_id,
                        message_id=ticket.message_id,
                    )
            except Exception as error:
                log.exception(
                    "GitHub Tickets active sync failed for ticket %s", ticket.ticket_id
                )
                await self._support.report_operational_error(
                    guild_id=ticket.guild_id,
                    source="GitHubTickets",
                    action="sync pull request",
                    error=error,
                    channel_id=ticket.channel_id,
                    thread_id=ticket.thread_id,
                    message_id=ticket.message_id,
                )

    async def sync_active_ticket(self, ticket: Ticket) -> None:
        repo_parts = _split_repo(ticket.repository_full_name)
        if repo_parts is None:
            return
        owner, repo = repo_parts
        sync_state = await self._store.get_pr_sync_state(
            ticket.repository_id, ticket.pr_number
        )
        pr_result = await self._client.get_pull_request(
            owner,
            repo,
            ticket.pr_number,
            etag=sync_state.pr_etag if sync_state is not None else None,
        )

        snapshot: PullRequestSnapshot | None = None
        if pr_result.modified:
            snapshot = pr_result.value
            ticket_or_closed = await self._apply_pr_snapshot_updates(ticket, snapshot)
            if ticket_or_closed is None:
                return
            ticket = ticket_or_closed

        pr_etag, timeline_etag, timeline_events = await self._sync_ticket_timeline(
            ticket,
            owner=owner,
            repo=repo,
            snapshot=snapshot,
            pr_etag=pr_result.etag,
            sync_state=sync_state,
        )
        if pr_etag is None and timeline_etag is None and timeline_events is None:
            return

        now = self._clock()
        last_timeline_at = sync_state.last_timeline_at if sync_state is not None else None
        updated_event_ids = (
            tuple(event.event_id for event in timeline_events[-100:])
            if timeline_events is not None
            else (sync_state.last_event_ids if sync_state is not None else ())
        )
        updated_timeline_at = (
            max((event.occurred_at for event in timeline_events), default=last_timeline_at)
            if timeline_events is not None
            else last_timeline_at
        )
        await self._store.save_pr_sync_state(
            PullRequestSyncState(
                repository_id=ticket.repository_id,
                pr_number=ticket.pr_number,
                pr_etag=pr_etag,
                timeline_etag=timeline_etag,
                last_timeline_at=updated_timeline_at,
                last_event_ids=updated_event_ids,
                updated_at=now,
            )
        )

    async def _apply_pr_snapshot_updates(
        self,
        ticket: Ticket,
        snapshot: PullRequestSnapshot | None,
    ) -> Ticket | None:
        if snapshot is None or not snapshot.is_open or snapshot.draft:
            await self._finish_ticket_from_github(ticket)
            return None
        if not snapshot.has_label(TICKET_LABEL):
            pending_add = await self._store.has_pending_outbox(
                ticket.guild_id,
                ticket.repository_id,
                ticket.pr_number,
                (GitHubOutboxOperation.ADD_LABEL,),
            )
            if not pending_add:
                await self._finish_ticket_from_github(ticket)
                return None

        pending_teams = await self._store.has_pending_outbox(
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
            matched = match_active_review_teams(snapshot.requested_teams, guild_teams)
            new_team_ids = tuple(team.team_id for team in matched)
            new_team_display = ", ".join(team.name for team in matched)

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
            )
            refreshed = await self._store.get_ticket(ticket.ticket_id)
            if refreshed is None or refreshed.state not in (
                TicketState.OPEN,
                TicketState.CLAIMED,
            ):
                return None
            return refreshed
        return ticket

    async def _sync_ticket_timeline(
        self,
        ticket: Ticket,
        *,
        owner: str,
        repo: str,
        snapshot: PullRequestSnapshot | None,
        pr_etag: str | None,
        sync_state: PullRequestSyncState | None,
    ) -> tuple[str | None, str | None, tuple[TimelineEvent, ...] | None]:
        pending_assignee = await self._store.has_pending_outbox(
            ticket.guild_id,
            ticket.repository_id,
            ticket.pr_number,
            (GitHubOutboxOperation.ADD_ASSIGNEE, GitHubOutboxOperation.REMOVE_ASSIGNEE),
        )
        timeline_etag = sync_state.timeline_etag if sync_state is not None else None
        if pending_assignee:
            return pr_etag, timeline_etag, None

        seen_event_ids = set(sync_state.last_event_ids) if sync_state is not None else set()
        tl_result = await self._client.list_issue_timeline(
            owner, repo, ticket.pr_number, etag=timeline_etag
        )
        timeline_etag = tl_result.etag
        timeline_events: tuple[TimelineEvent, ...] | None = None
        if tl_result.modified:
            timeline_events = tl_result.value or ()
            if snapshot is None and timeline_events:
                fresh_pr = await self._client.get_pull_request(
                    owner, repo, ticket.pr_number
                )
                snapshot = fresh_pr.value
                pr_etag = fresh_pr.etag
                if snapshot is None or not snapshot.is_open or snapshot.draft:
                    await self._finish_ticket_from_github(ticket)
                    return None, None, None

        if snapshot is not None or timeline_events is not None:
            await self._reconcile_assignments_and_reviews(
                ticket,
                snapshot=snapshot,
                timeline_events=timeline_events or (),
                seen_event_ids=seen_event_ids,
            )
        return pr_etag, timeline_etag, timeline_events

    async def _reconcile_assignments_and_reviews(
        self,
        ticket: Ticket,
        *,
        snapshot: PullRequestSnapshot | None,
        timeline_events: Sequence[TimelineEvent],
        seen_event_ids: set[str],
    ) -> None:
        current = await self._reconcile_claimed_assignee(ticket, snapshot)
        if current is None or current.state is not TicketState.OPEN:
            return
        if snapshot is not None and snapshot.assignees and await self._claim_first_eligible_assignee(
            current, snapshot.assignees, timeline_events
        ):
            return
        await self._claim_from_recent_reviews(
            current,
            snapshot=snapshot,
            timeline_events=timeline_events,
            seen_event_ids=seen_event_ids,
        )

    async def _reconcile_claimed_assignee(
        self,
        ticket: Ticket,
        snapshot: PullRequestSnapshot | None,
    ) -> Ticket | None:
        if ticket.state is not TicketState.CLAIMED or ticket.assignee_id is None:
            return ticket
        if snapshot is None:
            return None
        profile = await self._store.get_profile(ticket.guild_id, ticket.assignee_id)
        if profile is None or (profile.github_user_id is None and not profile.github_username):
            return None
        still_assigned = any(
            (
                profile.github_user_id is not None
                and assignee.user_id == profile.github_user_id
            )
            or (
                profile.github_username is not None
                and assignee.login.casefold() == profile.github_username.casefold()
            )
            for assignee in snapshot.assignees
        )
        if still_assigned:
            return None
        result = await self._coordinator.unassign_from_github(
            ticket.ticket_id,
            expected_assignee_id=ticket.assignee_id,
        )
        if not result.success:
            return None
        return await self._store.get_ticket(ticket.ticket_id)

    async def _claim_from_recent_reviews(
        self,
        ticket: Ticket,
        *,
        snapshot: PullRequestSnapshot | None,
        timeline_events: Sequence[TimelineEvent],
        seen_event_ids: set[str],
    ) -> None:
        for event in sorted(timeline_events, key=lambda item: (item.occurred_at, item.event_id)):
            if (
                event.kind != "reviewed"
                or event.event_id in seen_event_ids
                or event.review_state not in _CLAIMING_REVIEW_STATES
                or event.occurred_at < ticket.created_at
                or _is_pr_author(
                    event.actor,
                    github_author_id=ticket.github_author_id,
                    github_author_login=ticket.github_author_login,
                )
            ):
                continue
            member_id = await self._resolve_eligible_member(ticket.guild_id, event.actor)
            if member_id is None or member_id == ticket.author_id:
                continue
            already_assigned = snapshot is not None and any(
                assignee.user_id == event.actor.user_id
                or assignee.login.casefold() == event.actor.login.casefold()
                for assignee in snapshot.assignees
            )
            result = await self._coordinator.claim_from_github(
                ticket.ticket_id,
                user_id=member_id,
                queue_github_assign=not already_assigned,
            )
            if result.success:
                return

    async def _claim_first_eligible_assignee(
        self,
        ticket: Ticket,
        assignees: Sequence[GitHubUser],
        timeline_events: Sequence[TimelineEvent],
    ) -> bool:
        ordered = _order_assignees_by_timeline(assignees, timeline_events)
        for assignee in ordered:
            if _is_pr_author(
                assignee,
                github_author_id=ticket.github_author_id,
                github_author_login=ticket.github_author_login,
            ):
                continue
            member_id = await self._resolve_eligible_member(ticket.guild_id, assignee)
            if member_id is None or member_id == ticket.author_id:
                continue
            result = await self._coordinator.claim_from_github(
                ticket.ticket_id,
                user_id=member_id,
                queue_github_assign=False,
            )
            if result.success:
                return True
        return False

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
        result = await self._coordinator.finish_from_github(ticket.ticket_id)
        await self._store.delete_pr_sync_state(ticket.repository_id, ticket.pr_number)
        if result.finished_ticket is not None and self._on_ticket_finished is not None:
            await self._on_ticket_finished(result.finished_ticket)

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
            else:
                delay = max(0.0, (next_due - self._clock()).total_seconds())
                if delay > 0:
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
                    source="GitHubTickets", action="sync GitHub teams", error=error
                )
            await asyncio.sleep(min(3600.0, self._team_sync_seconds))

    async def _search_poll_loop(self) -> None:
        await asyncio.sleep(5)
        while not self._stopping:
            delay = self._search_poll_seconds
            try:
                await self.poll_labeled_pull_requests_once()
            except asyncio.CancelledError:
                raise
            except GitHubRequestError as error:
                if error.rate_limited and error.retry_at is not None:
                    delay = max(delay, (error.retry_at - self._clock()).total_seconds())
                elif not error.retryable:
                    await self._support.report_global_error(
                        source="GitHubTickets", action="poll labeled pull requests", error=error
                    )
            except Exception as error:
                log.exception("GitHub Tickets search poll failed")
                await self._support.report_global_error(
                    source="GitHubTickets", action="poll labeled pull requests", error=error
                )
            await asyncio.sleep(delay)

    async def _active_poll_loop(self) -> None:
        await asyncio.sleep(10)
        while not self._stopping:
            delay = self._active_poll_seconds
            try:
                await self.poll_active_tickets_once()
            except asyncio.CancelledError:
                raise
            except GitHubRequestError as error:
                if error.rate_limited and error.retry_at is not None:
                    delay = max(delay, (error.retry_at - self._clock()).total_seconds())
                elif not error.retryable:
                    await self._support.report_global_error(
                        source="GitHubTickets", action="poll active pull requests", error=error
                    )
            except Exception as error:
                log.exception("GitHub Tickets active ticket poll failed")
                await self._support.report_global_error(
                    source="GitHubTickets", action="poll active pull requests", error=error
                )
            await asyncio.sleep(delay)
