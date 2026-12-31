from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import TypeVar

from NHCogs.gateway_capabilities import GatewayCapabilityUnavailable
from NHCogs.messages import message as catalog_text
from NHCogs.storage import finish_worker

from . import presentation
from .github_app import (
    GitHubAppClient,
    GitHubRequestError,
    GitHubUser,
    PullRequest,
    PullRequestSnapshot,
)
from .github_sync import match_active_review_teams
from .models import (
    AssignedReviewer,
    DuplicateTicketError,
    ExclusionReason,
    NewTicket,
    NextAction,
    PingReservation,
    PresenceTier,
    PullRequestSyncState,
    RequestedReviewer,
    ReviewProgress,
    ReviewTeam,
    RoutingMode,
    Ticket,
    TicketState,
)
from .projection import ProjectionNotFound, TicketProjection
from .routing import CandidateFacts, select_reviewer
from .settings import GuildSettings
from .store import GitHubTicketsStore

PERMISSION_DENIED = presentation.CANNOT_USE_ACTION
INACTIVE_TICKET = presentation.TICKET_NOT_ACTIVE
MISSING_TICKET_CHANNEL = presentation.TICKET_CHANNEL_NOT_CONFIGURED
MISSING_AUTOMATIC_TEAMS = presentation.AUTOMATIC_REQUIRES_TEAM
MISSING_DIRECT_REVIEWER = presentation.DIRECT_REQUIRES_REVIEWER
SELF_REVIEW_DENIED = presentation.SELF_REVIEW_DENIED
CREATE_FAILED = presentation.COULD_NOT_CREATE_TICKET
ACTION_FAILED = presentation.COULD_NOT_COMPLETE_ACTION
PROJECTION_RETRY_SECONDS = 5
PING_RETRY_FLOOR_SECONDS = 5
log = logging.getLogger(__name__)
_CleanupResult = TypeVar("_CleanupResult", bool, Ticket | None)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True, slots=True)
class TicketActor:
    user_id: int
    is_participant: bool
    can_manage_messages: bool

    @property
    def can_participate(self) -> bool:
        return self.is_participant or self.can_manage_messages


@dataclass(frozen=True, slots=True)
class TicketRequest:
    guild_id: int
    pr_url: str
    routing_mode: RoutingMode
    direct_target_id: int | None
    team_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class TicketResult:
    success: bool
    response: str | None = None
    finished_ticket: Ticket | None = None
    unassign_choices: tuple[AssignedReviewer, ...] = ()


SettingsGetter = Callable[[int], Awaitable[GuildSettings]]
CandidatesGetter = Callable[[Ticket], Awaitable[Sequence[CandidateFacts]]]
GitHubClientGetter = Callable[[], GitHubAppClient | None]


class TicketCoordinator:
    def __init__(
        self,
        store: GitHubTicketsStore,
        projection: TicketProjection,
        *,
        support,
        get_settings: SettingsGetter,
        get_candidates: CandidatesGetter,
        wake_deadlines: Callable[[], None],
        get_github_client: GitHubClientGetter = lambda: None,
        wake_outbox: Callable[[], None] = lambda: None,
        is_eligible_member: Callable[[int, int], bool] | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._support = support
        self._store = store
        self._projection = projection
        self._get_settings = get_settings
        self._get_candidates = get_candidates
        self._wake_deadlines = wake_deadlines
        self._get_github_client = get_github_client
        self._wake_outbox = wake_outbox
        self._is_eligible_member = is_eligible_member
        self._clock = clock
        self._locks: dict[int, asyncio.Lock] = {}
        self._lifecycle_lock = asyncio.Lock()
        self._sent_ping_settlements: dict[
            int,
            tuple[PingReservation, datetime],
        ] = {}
        self._locally_reserved_pings: set[int] = set()

    async def _report_failure(self, ticket: Ticket, action: str, error: Exception) -> None:
        await self._support.report_operational_error(
            guild_id=ticket.guild_id,
            source="GitHubTickets",
            action=action,
            error=error,
            channel_id=ticket.channel_id,
            thread_id=ticket.thread_id,
            message_id=ticket.message_id,
        )

    async def create_ticket(
        self,
        request: TicketRequest,
        actor: TicketActor,
    ) -> TicketResult:
        direct_target_id = (
            request.direct_target_id
            if request.routing_mode
            in (RoutingMode.DIRECT_WAIT, RoutingMode.DIRECT_AUTOMATIC)
            else None
        )
        validation_error = await self._validate_create_prerequisites(
            request, actor, direct_target_id
        )
        if validation_error is not None:
            return TicketResult(False, validation_error)

        client = self._get_github_client()
        assert client is not None
        snapshot, fetch_error = await self._fetch_open_pull_request(client, request.pr_url)
        if fetch_error is not None or snapshot is None:
            return TicketResult(False, fetch_error)

        team_resolution = await self._resolve_ticket_teams(request, snapshot)
        if isinstance(team_resolution, str):
            return TicketResult(False, team_resolution)
        effective_teams, teams_to_request = team_resolution

        if direct_target_id is not None:
            author_profile = await self._store.find_profile_by_github_user(
                request.guild_id,
                github_user_id=snapshot.author.user_id,
                github_login=snapshot.author.login,
            )
            if author_profile is not None and author_profile.user_id == direct_target_id:
                return TicketResult(False, SELF_REVIEW_DENIED)

        async with self._lifecycle_lock:
            existing_ticket = await self._store.get_active_ticket_by_pr(
                request.guild_id, snapshot.repository_id, snapshot.pr_number
            )
            if existing_ticket is not None:
                return TicketResult(False, catalog_text("githubtickets.pr.already_exists"))
            return await self._create_ticket_locked(
                guild_id=request.guild_id,
                author_id=actor.user_id,
                snapshot=snapshot,
                teams=effective_teams,
                routing_mode=request.routing_mode,
                direct_target_id=direct_target_id,
                queue_add_label=True,
                teams_to_request=teams_to_request,
            )

    async def _validate_create_prerequisites(
        self,
        request: TicketRequest,
        actor: TicketActor,
        direct_target_id: int | None,
    ) -> str | None:
        if not actor.can_participate:
            return PERMISSION_DENIED
        if direct_target_id == actor.user_id:
            return SELF_REVIEW_DENIED
        if (
            request.routing_mode
            in (RoutingMode.DIRECT_WAIT, RoutingMode.DIRECT_AUTOMATIC)
            and direct_target_id is None
        ):
            return MISSING_DIRECT_REVIEWER
        if (await self._get_settings(request.guild_id)).ticket_channel_id is None:
            return MISSING_TICKET_CHANNEL
        if self._get_github_client() is None:
            return presentation.GITHUB_NOT_CONFIGURED
        return None

    @staticmethod
    async def _fetch_open_pull_request(
        client: GitHubAppClient,
        pr_url: str,
    ) -> tuple[PullRequestSnapshot | None, str | None]:
        pull = PullRequest.parse(pr_url, organization=client.organization)
        if pull is None:
            return None, catalog_text(
                "githubtickets.pr.invalid", organization=client.organization
            )
        try:
            pr_result = await client.get_pull_request(pull.owner, pull.repo, pull.number)
        except GitHubRequestError as error:
            if error.rate_limited:
                return None, catalog_text("githubtickets.pr.limited")
            return None, catalog_text("githubtickets.pr.unavailable")
        snapshot = pr_result.value
        error_key = None
        if snapshot is None or not snapshot.is_public:
            error_key = "githubtickets.pr.missing"
        elif not snapshot.is_open:
            error_key = "githubtickets.pr.closed"
        elif snapshot.draft:
            error_key = "githubtickets.pr.draft"
        if error_key is not None:
            return None, catalog_text(error_key)
        return snapshot, None

    async def _resolve_ticket_teams(
        self,
        request: TicketRequest,
        snapshot: PullRequestSnapshot,
    ) -> tuple[tuple[ReviewTeam, ...], tuple[str, ...]] | str:
        guild_teams = await self._store.list_teams(request.guild_id)
        teams_by_id = {team.team_id: team for team in guild_teams}
        if any(team_id not in teams_by_id for team_id in request.team_ids):
            return presentation.TEAM_NO_LONGER_EXISTS

        selected_teams = [
            teams_by_id[team_id] for team_id in dict.fromkeys(request.team_ids)
        ]
        existing_pr_teams = match_active_review_teams(snapshot.requested_teams, guild_teams)
        combined_by_id: dict[int, ReviewTeam] = {
            team.team_id: team for team in existing_pr_teams
        }
        for team in selected_teams:
            combined_by_id[team.team_id] = team
        effective_teams = tuple(
            sorted(
                combined_by_id.values(),
                key=lambda team: (team.name.casefold(), team.team_id),
            )
        )
        if (
            request.routing_mode in (RoutingMode.AUTOMATIC, RoutingMode.DIRECT_AUTOMATIC)
            and not effective_teams
        ):
            return MISSING_AUTOMATIC_TEAMS

        already_requested_ids = {team.team_id for team in snapshot.requested_teams}
        already_requested_slugs = {
            team.slug.casefold() for team in snapshot.requested_teams
        }
        teams_to_request = tuple(
            team.slug
            for team in selected_teams
            if team.team_id not in already_requested_ids
            and team.slug.casefold() not in already_requested_slugs
        )
        return effective_teams, teams_to_request

    async def create_ticket_from_github(
        self,
        guild_id: int,
        snapshot: PullRequestSnapshot,
        *,
        author_id: int | None,
        teams: Sequence[ReviewTeam],
    ) -> TicketResult:
        async with self._lifecycle_lock:
            existing_ticket = await self._store.get_active_ticket_by_pr(
                guild_id, snapshot.repository_id, snapshot.pr_number
            )
            if existing_ticket is not None:
                return TicketResult(False, catalog_text("githubtickets.pr.already_exists"))
            return await self._create_ticket_locked(
                guild_id=guild_id,
                author_id=author_id,
                snapshot=snapshot,
                teams=tuple(teams),
                routing_mode=RoutingMode.AUTOMATIC,
                direct_target_id=None,
                queue_add_label=False,
                teams_to_request=(),
                defer_initial_schedule=True,
            )

    async def _create_ticket_locked(
        self,
        *,
        guild_id: int,
        author_id: int | None,
        snapshot: PullRequestSnapshot,
        teams: tuple[ReviewTeam, ...],
        routing_mode: RoutingMode,
        direct_target_id: int | None,
        queue_add_label: bool,
        teams_to_request: tuple[str, ...],
        defer_initial_schedule: bool = False,
    ) -> TicketResult:
        settings = await self._get_settings(guild_id)
        if settings.ticket_channel_id is None:
            return TicketResult(False, MISSING_TICKET_CHANNEL)

        now = self._clock()
        team_ids = tuple(team.team_id for team in teams)
        team_display = ", ".join(team.name for team in teams)
        try:
            ticket = await self._store.create_ticket(
                NewTicket(
                    guild_id=guild_id,
                    channel_id=settings.ticket_channel_id,
                    author_id=author_id,
                    pr_title=snapshot.title.strip() or f"PR #{snapshot.pr_number}",
                    pr_url=snapshot.url,
                    team_display=team_display,
                    routing_mode=routing_mode,
                    direct_target_id=direct_target_id,
                    team_ids=team_ids,
                    created_at=now,
                    repository_id=snapshot.repository_id,
                    pr_number=snapshot.pr_number,
                    repository_full_name=snapshot.repository_full_name,
                    github_pr_id=snapshot.github_pr_id,
                    github_author_id=snapshot.author.user_id,
                    github_author_login=snapshot.author.login,
                    queue_add_label=queue_add_label,
                    teams_to_request=teams_to_request,
                )
            )
        except DuplicateTicketError:
            return TicketResult(False, catalog_text("githubtickets.pr.already_exists"))
        except Exception as error:
            await self._support.report_operational_error(
                guild_id=guild_id,
                source="GitHubTickets",
                action="reserve ticket",
                error=error,
            )
            return TicketResult(False, CREATE_FAILED)

        try:
            message_id = await self._projection.send_ticket(ticket)
            if not await self._store.record_ticket_message(
                ticket.ticket_id,
                message_id,
                now,
            ):
                raise RuntimeError("ticket message reservation lost its creating state")
            thread_id = await self._projection.create_thread(ticket, message_id)
            if not await self._store.record_ticket_thread(
                ticket.ticket_id,
                thread_id,
                now,
            ):
                raise RuntimeError("ticket thread reservation lost its creating state")
            protection_until, next_action, next_action_at = self._creation_schedule(
                routing_mode,
                settings,
                now,
                has_teams=bool(team_ids),
            )
            if defer_initial_schedule:
                next_action = None
                next_action_at = None
            activated = await self._store.activate_ticket(
                ticket.ticket_id,
                message_id=message_id,
                thread_id=thread_id,
                protection_until=protection_until,
                next_action=next_action,
                next_action_at=next_action_at,
                updated_at=now,
            )
            if not activated:
                raise RuntimeError("ticket activation lost its creating state")
        except asyncio.CancelledError:
            await finish_worker(
                asyncio.create_task(self._defer_cleanup_retry(ticket.ticket_id))
            )
            raise
        except Exception as error:
            await self._report_failure(ticket, "publish ticket", error)
            await self._cleanup_failed_creation(
                ticket, locals().get("message_id"), locals().get("thread_id")
            )
            if await self._store.get_ticket(ticket.ticket_id) is not None:
                await self._defer_cleanup_retry(ticket.ticket_id)
            return TicketResult(False, CREATE_FAILED)

        await self._store.save_pr_sync_state(
            PullRequestSyncState(
                guild_id=guild_id,
                repository_id=snapshot.repository_id,
                pr_number=snapshot.pr_number,
                pr_etag=snapshot.etag,
                timeline_etag=None,
                last_timeline_at=None,
                last_event_ids=(),
                updated_at=now,
                timeline_page=1,
                observed_assignee_ids=tuple(
                    sorted({assignee.user_id for assignee in snapshot.assignees})
                ),
                initial_reviews_checked=False,
                requested_reviewers=tuple(
                    (user.user_id, user.login)
                    for user in snapshot.requested_reviewers
                    if not user.is_bot
                ),
            ),
            ticket_id=ticket.ticket_id,
        )
        if (queue_add_label or teams_to_request) and snapshot.repository_id > 0 and snapshot.pr_number > 0:
            self._wake_outbox()
        if next_action_at is not None:
            self._wake_deadlines()
        return TicketResult(True)

    async def claim(self, ticket_id: int, actor: TicketActor) -> TicketResult:
        async with self._ticket_lock(ticket_id):
            ticket = await self._store.get_ticket(ticket_id)
            if ticket is None or ticket.state not in (TicketState.OPEN, TicketState.CLAIMED):
                return TicketResult(False, INACTIVE_TICKET)
            if ticket.reviewer(actor.user_id):
                return TicketResult(True)
            if not (actor.can_participate or actor.user_id == ticket.direct_target_id):
                return TicketResult(False, PERMISSION_DENIED)
            return await self._claim(
                ticket, actor.user_id, queue_github_assign=True, request_review=True
            )

    async def claim_from_github(
        self,
        ticket_id: int,
        *,
        user_id: int,
        github_user: GitHubUser,
        queue_github_assign: bool = False,
        respect_exclusions: bool = False,
        requested: bool = False,
        expected_request: RequestedReviewer | None = None,
        reviewed_at: datetime | None = None,
        ping: bool = False,
    ) -> TicketResult:
        async with self._ticket_lock(ticket_id):
            ticket = await self._store.get_ticket(ticket_id)
            if ticket is None or ticket.state not in (TicketState.OPEN, TicketState.CLAIMED):
                return TicketResult(False, INACTIVE_TICKET)
            if ticket.reviewer(user_id):
                return TicketResult(True)
            # Discord Unassign can remove a request during the profile lookup.
            if expected_request is not None and ticket.request(user_id) != expected_request:
                return TicketResult(False, INACTIVE_TICKET)
            if queue_github_assign and ticket.assigned and not requested:
                return TicketResult(False, INACTIVE_TICKET)
            # Retrying a failed notification can replay a review after Discord Unassign.
            if reviewed_at is not None and any(
                item.user_id == user_id
                and item.reason is ExclusionReason.UNASSIGNED
                and item.created_at > reviewed_at
                for item in await self._store.list_exclusions(ticket_id)
            ):
                return TicketResult(False, INACTIVE_TICKET)
            return await self._claim(
                ticket,
                user_id,
                queue_github_assign=queue_github_assign,
                github_user=github_user,
                # A timed-out routing ping still allows an outstanding individual review
                respect_exclusions=respect_exclusions or (requested and ticket.request(user_id) is None),
                ping=ping,
            )

    async def _claim(
        self,
        ticket: Ticket,
        user_id: int,
        *,
        queue_github_assign: bool,
        github_user: GitHubUser | None = None,
        request_review: bool = False,
        respect_exclusions: bool = False,
        ping: bool = False,
    ) -> TicketResult:
        settings = await self._get_settings(ticket.guild_id)
        now = self._clock()
        protection_until = now + timedelta(seconds=settings.protection_seconds)
        if not await self._store.claim(
            ticket.ticket_id,
            user_id,
            protection_until,
            now,
            queue_github_assign=queue_github_assign,
            respect_exclusions=respect_exclusions,
            github_user=github_user,
            request_review=request_review,
            ping=ping,
        ):
            return TicketResult(False, INACTIVE_TICKET)

        claimed = await self._store.get_ticket(ticket.ticket_id)
        if claimed is None:
            return TicketResult(False, INACTIVE_TICKET)
        if queue_github_assign and claimed.repository_id > 0 and claimed.pr_number > 0:
            self._wake_outbox()
        return await self._edit_after_transition(claimed)

    async def decline(self, ticket_id: int, actor: TicketActor) -> TicketResult:
        async with self._ticket_lock(ticket_id):
            ticket = await self._store.get_ticket(ticket_id)
            if ticket is None or ticket.state is not TicketState.OPEN:
                return TicketResult(False, INACTIVE_TICKET)
            if not (actor.can_participate or actor.user_id == ticket.direct_target_id):
                return TicketResult(False, PERMISSION_DENIED)
            return await self._decline_open(ticket, actor)

    async def _decline_open(self, ticket: Ticket, actor: TicketActor) -> TicketResult:
        settings = await self._get_settings(ticket.guild_id)
        now = self._clock()
        protection_until = now + timedelta(seconds=settings.protection_seconds)
        is_current_target = actor.user_id in (
            ticket.current_target_id,
            ticket.pending_target_id,
            ticket.direct_target_id if ticket.next_action is NextAction.DIRECT_PING else None,
            (
                ticket.github_direct_target_id
                if ticket.next_action is NextAction.DIRECT_PING
                else None
            ),
        )
        next_action, next_action_at = (
            self._release_schedule(
                ticket.routing_mode,
                protection_until,
                has_teams=bool(ticket.team_ids),
            )
            if is_current_target
            else (None, None)
        )
        changed = await self._store.decline(
            ticket.ticket_id,
            actor.user_id,
            now,
            protection_until=protection_until,
            next_action=next_action,
            next_action_at=next_action_at,
        )
        if not changed:
            return await self._repeated_decline_result(ticket.ticket_id, actor.user_id)
        self._wake_outbox()
        if not is_current_target and not ticket.request(actor.user_id):
            return TicketResult(True)
        current = await self._store.get_ticket(ticket.ticket_id)
        if current is None:
            return TicketResult(False, INACTIVE_TICKET)
        result = await self._edit_after_transition(current)
        if result.success and next_action_at is not None:
            self._wake_deadlines()
        return result

    async def _repeated_decline_result(
        self,
        ticket_id: int,
        user_id: int,
    ) -> TicketResult:
        current = await self._store.get_ticket(ticket_id)
        if current is None or current.state is not TicketState.OPEN:
            return TicketResult(False, INACTIVE_TICKET)
        exclusions = await self._store.list_exclusions(ticket_id)
        if any(item.user_id == user_id for item in exclusions):
            return TicketResult(True)
        return TicketResult(False, ACTION_FAILED)

    async def unassign(
        self, ticket_id: int, actor: TicketActor, *, selected_id: int | None = None
    ) -> TicketResult:
        async with self._ticket_lock(ticket_id):
            ticket = await self._store.get_ticket(ticket_id)
            if ticket is None or ticket.state not in (TicketState.OPEN, TicketState.CLAIMED):
                return TicketResult(False, INACTIVE_TICKET)
            listed = ticket.reviewer(actor.user_id) or ticket.request(actor.user_id)
            if (selected_id is not None and listed) or (
                not actor.can_manage_messages and (selected_id is not None or not listed)
            ):
                return TicketResult(False, PERMISSION_DENIED)
            if selected_id is not None:
                if not ticket.reviewer(selected_id):
                    return TicketResult(False, INACTIVE_TICKET)
                user_id = selected_id
            elif listed:
                user_id = actor.user_id
            elif len(ticket.assigned) > 1:
                return TicketResult(False, presentation.SELECT_REVIEWER, unassign_choices=ticket.assigned)
            elif ticket.assigned:
                user_id = ticket.assigned[0].user_id
            else:
                return TicketResult(False, INACTIVE_TICKET)
            return await self._unassign(ticket, user_id, queue_github_unassign=True)

    async def unassign_from_github(
        self,
        ticket_id: int,
        *,
        expected: AssignedReviewer,
        removed_at: datetime | None = None,
    ) -> TicketResult:
        async with self._ticket_lock(ticket_id):
            ticket = await self._store.get_ticket(ticket_id)
            if ticket is None or ticket.reviewer(expected.user_id) != expected:
                return TicketResult(False, INACTIVE_TICKET)
            return await self._unassign(
                ticket, expected.user_id, queue_github_unassign=False, removed_at=removed_at
            )

    async def _unassign(
        self,
        ticket: Ticket,
        user_id: int,
        *,
        queue_github_unassign: bool,
        removed_at: datetime | None = None,
    ) -> TicketResult:
        settings = await self._get_settings(ticket.guild_id)
        now = self._clock()
        protection_until = now + timedelta(seconds=settings.protection_seconds)
        next_action, next_action_at = self._release_schedule(
            ticket.routing_mode,
            protection_until,
            has_teams=bool(ticket.team_ids),
        )
        former_assignee = await self._store.unassign(
            ticket.ticket_id, user_id,
            protection_until=protection_until,
            next_action=next_action,
            next_action_at=next_action_at,
            updated_at=now,
            queue_github_unassign=queue_github_unassign,
            excluded_at=removed_at,
        )
        if former_assignee is None:
            return TicketResult(False, INACTIVE_TICKET)
        if queue_github_unassign and ticket.repository_id > 0 and ticket.pr_number > 0:
            self._wake_outbox()
        current = await self._store.get_ticket(ticket.ticket_id)
        if current is None:
            return TicketResult(False, INACTIVE_TICKET)
        result = await self._edit_after_transition(current)
        if result.success and next_action_at is not None:
            self._wake_deadlines()
        return result

    async def mark_finished(self, ticket_id: int, actor: TicketActor) -> TicketResult:
        async with self._ticket_lock(ticket_id):
            ticket = await self._store.get_ticket(ticket_id)
            if ticket is None or ticket.state not in (TicketState.OPEN, TicketState.CLAIMED):
                return TicketResult(False, INACTIVE_TICKET)
            if not (
                actor.can_manage_messages
                or actor.user_id == ticket.author_id
                or ticket.reviewer(actor.user_id) is not None
            ):
                return TicketResult(False, PERMISSION_DENIED)
            return await self._finish_locked(ticket, queue_remove_label=True)

    async def finish_from_github(self, ticket_id: int) -> TicketResult:
        async with self._ticket_lock(ticket_id):
            ticket = await self._store.get_ticket(ticket_id)
            if ticket is None or ticket.state not in (TicketState.OPEN, TicketState.CLAIMED):
                return TicketResult(False, INACTIVE_TICKET)
            return await self._finish_locked(ticket, queue_remove_label=False)

    async def sync_from_github(
        self,
        ticket_id: int,
        *,
        pr_title: str,
        team_ids: Sequence[int],
        team_display: str,
        defer_initial_schedule: bool = False,
    ) -> TicketResult:
        async with self._ticket_lock(ticket_id):
            ticket = await self._store.get_ticket(ticket_id)
            if ticket is None or ticket.state not in (TicketState.OPEN, TicketState.CLAIMED):
                return TicketResult(False, INACTIVE_TICKET)
            now = self._clock()
            settings = await self._get_settings(ticket.guild_id)
            schedule_at: datetime | None = None
            if (
                not defer_initial_schedule
                and ticket.state is TicketState.OPEN
                and ticket.next_action is None
                and ticket.routing_mode in (RoutingMode.AUTOMATIC, RoutingMode.DIRECT_AUTOMATIC)
                and team_ids
            ):
                protection_until = ticket.protection_until or (
                    now + timedelta(seconds=settings.protection_seconds)
                )
                if not ticket.team_ids:
                    volunteer_until = now + timedelta(seconds=settings.volunteer_seconds)
                    schedule_at = max(now, protection_until, volunteer_until)
                else:
                    schedule_at = max(now, protection_until)
            updated = await self._store.update_ticket_from_github(
                ticket_id,
                pr_title=pr_title,
                team_ids=team_ids,
                team_display=team_display,
                updated_at=now,
                schedule_automatic_at=schedule_at,
            )
            if updated is None:
                return TicketResult(False, INACTIVE_TICKET)
            result = await self._edit_after_transition(updated)
            if result.success and updated.next_action_at is not None:
                self._wake_deadlines()
            return result

    async def sync_review_requests(
        self, ticket_id: int, requests: Sequence[RequestedReviewer]
    ) -> None:
        async with self._ticket_lock(ticket_id):
            updated = await self._store.sync_review_requests(ticket_id, requests, self._clock())
            if updated is not None:
                await self._edit_after_transition(updated)

    async def sync_review_progress(
        self,
        ticket_id: int,
        *,
        expected: AssignedReviewer,
        progress: ReviewProgress,
    ) -> TicketResult:
        async with self._ticket_lock(ticket_id):
            ticket = await self._store.get_ticket(ticket_id)
            if ticket is None or ticket.reviewer(expected.user_id) != expected:
                return TicketResult(False, INACTIVE_TICKET)
            refresh_message = not progress.looks_like(expected.progress)
            updated = await self._store.update_review_progress(
                ticket_id,
                assignee_id=expected.user_id,
                progress=progress,
                updated_at=self._clock(),
                refresh_message=refresh_message,
            )
            if updated is None:
                return TicketResult(False, INACTIVE_TICKET)
            if not refresh_message:
                return TicketResult(True)
            return await self._edit_after_transition(updated)

    async def sync_conflicts(
        self, ticket_id: int, *, has_conflicts: bool
    ) -> TicketResult:
        async with self._ticket_lock(ticket_id):
            updated = await self._store.update_conflicts(
                ticket_id, has_conflicts=has_conflicts, updated_at=self._clock()
            )
            if updated is None:
                return TicketResult(False, INACTIVE_TICKET)
            return await self._edit_after_transition(updated)

    async def reconcile_github_direct_reviewer(
        self,
        ticket_id: int,
        *,
        candidates: dict[int, GitHubUser],
    ) -> TicketResult:
        async with self._ticket_lock(ticket_id):
            ticket = await self._store.get_ticket(ticket_id)
            if (
                ticket is None
                or ticket.state is not TicketState.OPEN
                or ticket.routing_mode
                not in (RoutingMode.AUTOMATIC, RoutingMode.DIRECT_AUTOMATIC)
                or ticket.current_target_id is not None
                or ticket.pending_target_id is not None
                or (
                    ticket.next_action is NextAction.DIRECT_PING
                    and ticket.github_direct_target_id is None
                )
            ):
                return TicketResult(False, INACTIVE_TICKET)
            settings = await self._get_settings(ticket.guild_id)
            now = self._clock()
            next_action_at = (
                max(now, ticket.protection_until)
                if ticket.protection_until is not None
                else now
            )
            for user_id, account in candidates.items():
                profile = await self._store.find_profile_by_github_user(
                    ticket.guild_id, github_user_id=account.user_id, github_login=account.login
                )
                if profile is None or profile.user_id != user_id or user_id == ticket.author_id:
                    continue
                if (
                    ticket.next_action is NextAction.DIRECT_PING
                    and ticket.github_direct_target_id == user_id
                ):
                    return TicketResult(True)
                updated = await self._store.schedule_github_direct_ping(
                    ticket_id,
                    target_user_id=user_id,
                    next_action_at=next_action_at,
                    updated_at=now,
                    replace_existing_github_target=True,
                )
                if updated is not None:
                    self._wake_deadlines()
                    return TicketResult(True)
            if (
                ticket.next_action is NextAction.DIRECT_PING
                and ticket.github_direct_target_id is not None
            ):
                fallback_action: NextAction | None = None
                fallback_at: datetime | None = None
                if (
                    ticket.team_ids
                    and ticket.automatic_ping_count < settings.max_pings
                ):
                    fallback_action = NextAction.AUTOMATIC_PING
                    if ticket.ping_count == 0:
                        volunteer_until = ticket.created_at + timedelta(
                            seconds=settings.volunteer_seconds
                        )
                        fallback_at = max(next_action_at, volunteer_until)
                    else:
                        fallback_at = next_action_at
                cancelled = await self._store.cancel_github_direct_ping(
                    ticket_id,
                    fallback_action=fallback_action,
                    fallback_at=fallback_at,
                    updated_at=now,
                )
                if cancelled is not None and fallback_at is not None:
                    self._wake_deadlines()
            return TicketResult(False, ACTION_FAILED)

    async def arm_initial_automatic_schedule(self, ticket_id: int) -> TicketResult:
        async with self._ticket_lock(ticket_id):
            ticket = await self._store.get_ticket(ticket_id)
            if (
                ticket is None
                or ticket.state is not TicketState.OPEN
                or ticket.next_action is not None
                or ticket.current_target_id is not None
                or ticket.pending_target_id is not None
                or not ticket.team_ids
                or ticket.routing_mode
                not in (RoutingMode.AUTOMATIC, RoutingMode.DIRECT_AUTOMATIC)
            ):
                return TicketResult(False, INACTIVE_TICKET)
            settings = await self._get_settings(ticket.guild_id)
            now = self._clock()
            protection_until = ticket.protection_until or (
                now + timedelta(seconds=settings.protection_seconds)
            )
            volunteer_until = ticket.created_at + timedelta(
                seconds=settings.volunteer_seconds
            )
            next_action_at = max(now, protection_until, volunteer_until)
            updated = await self._store.arm_initial_automatic_schedule(
                ticket_id,
                next_action_at=next_action_at,
                updated_at=now,
            )
            if updated is None:
                return TicketResult(False, INACTIVE_TICKET)
            self._wake_deadlines()
            return TicketResult(True)

    async def _finish_locked(
        self,
        ticket: Ticket,
        *,
        queue_remove_label: bool,
    ) -> TicketResult:
        ticket_id = ticket.ticket_id
        now = self._clock()
        if not await self._begin_finishing(
            ticket_id,
            now,
            queue_remove_label=queue_remove_label,
        ):
            return TicketResult(False, INACTIVE_TICKET)
        finishing = await self._store.get_ticket(ticket_id)
        if finishing is None:
            return TicketResult(True, finished_ticket=ticket)
        try:
            await self._delete_remaining_projection(
                finishing, queue_remove_label=queue_remove_label
            )
        except Exception as error:
            await self._report_failure(finishing, "finish ticket cleanup", error)
            await self._defer_cleanup_retry(ticket_id)
            return TicketResult(False, ACTION_FAILED)
        self._locks.pop(ticket_id, None)
        return TicketResult(True, finished_ticket=ticket)

    async def rebuild(self, snapshot: Ticket) -> str:
        async with self._ticket_lock(snapshot.ticket_id):
            ticket = await self._store.get_ticket(snapshot.ticket_id)
            if (
                ticket is None
                or ticket.state not in (TicketState.OPEN, TicketState.CLAIMED)
                or ticket.message_id is None
                or ticket.thread_id is None
                or ticket.message_id != snapshot.message_id
                or ticket.thread_id != snapshot.thread_id
                or ticket.pending_target_id is not None
            ):
                return "skipped"
            try:
                if not await self._projection.from_previous_bot(ticket):
                    return "skipped"
                replacement = replace(ticket, public_token=secrets.token_urlsafe(16))
                cleanup_id = await finish_worker(
                    asyncio.create_task(self._replace_post(ticket, replacement))
                )
            except Exception as error:
                await self._report_failure(ticket, "rebuild ticket", error)
                return "failed"
        result = await self.recover_projection_cleanup(cleanup_id)
        return "rebuilt" if result.success else "pending"

    async def _replace_post(self, ticket: Ticket, replacement: Ticket) -> int:
        message_id = await self._projection.send_ticket(replacement)
        thread_id = None
        try:
            thread_id = await self._projection.create_thread(replacement, message_id)
            cleanup_id = await self._store.replace_projection(
                ticket, replacement.public_token, message_id, thread_id, self._clock()
            )
        except Exception:
            await self._discard_publication(ticket, message_id, thread_id)
            raise
        self._wake_deadlines()
        return cleanup_id

    async def handle_channel_deleted(self, guild_id: int, channel_id: int) -> None:
        async def cleanup() -> None:
            deleted = await self._store.delete_tickets_for_channel(
                guild_id, channel_id, self._clock()
            )
            for ticket in deleted:
                self._forget_ticket_ping_state(ticket.ticket_id)
                self._locks.pop(ticket.ticket_id, None)
            if deleted:
                self._wake_outbox()
                self._wake_deadlines()

        async with self._lifecycle_lock:
            await finish_worker(asyncio.create_task(cleanup()))

    async def handle_message_deleted(self, guild_id: int, message_id: int) -> None:
        ticket = await self._store.get_ticket_by_message_id(message_id)
        if ticket is None or ticket.guild_id != guild_id:
            return
        async with self._ticket_lock(ticket.ticket_id):
            current = await self._store.get_ticket(ticket.ticket_id)
            if current is None or current.message_id != message_id:
                return
            await self._finish_deleted_projection(current, message_absent=True)

    async def handle_thread_deleted(self, guild_id: int, thread_id: int) -> None:
        ticket = await self._store.get_ticket_by_thread_id(thread_id)
        if ticket is None or ticket.guild_id != guild_id:
            return
        async with self._ticket_lock(ticket.ticket_id):
            current = await self._store.get_ticket(ticket.ticket_id)
            if current is None or current.thread_id != thread_id:
                return
            await self._finish_deleted_projection(current, thread_absent=True)

    async def _finish_deleted_projection(
        self,
        current: Ticket,
        *,
        message_absent: bool = False,
        thread_absent: bool = False,
    ) -> None:
        now = self._clock()
        if current.state in (
            TicketState.CREATING,
            TicketState.OPEN,
            TicketState.CLAIMED,
            TicketState.FINISHING,
        ):
            if not await self._begin_finishing(
                current.ticket_id,
                now,
                message_absent=message_absent,
                thread_absent=thread_absent,
                queue_remove_label=True,
            ):
                return
            # Save the deletion now. Startup will clean up the remaining Discord
            # object when this server is selected again.
            if current.guild_id != self._store.runtime_guild_id:
                self._locks.pop(current.ticket_id, None)
                return
            refreshed = await self._store.get_ticket(current.ticket_id)
            if refreshed is None:
                return
            current = refreshed
        try:
            await self._delete_remaining_projection(
                current,
                message_absent=message_absent,
                thread_absent=thread_absent,
                queue_remove_label=True,
            )
        except Exception:
            await self._defer_cleanup_retry(current.ticket_id)
            raise
        self._locks.pop(current.ticket_id, None)

    async def recover_projection_cleanup(self, ticket_id: int) -> TicketResult:
        async with self._ticket_lock(ticket_id):
            return await self._recover_projection_cleanup_locked(ticket_id)

    async def _recover_projection_cleanup_locked(
        self,
        ticket_id: int,
        *,
        thread_absent: bool = False,
    ) -> TicketResult:
        ticket = await self._store.get_ticket(ticket_id)
        if ticket is None:
            self._forget_ticket_ping_state(ticket_id)
            return TicketResult(True)
        if ticket.state not in (TicketState.CREATING, TicketState.FINISHING):
            return TicketResult(False, INACTIVE_TICKET)
        if ticket.state is TicketState.CREATING:
            result = await self._recover_creation(ticket)
        else:
            try:
                await self._delete_remaining_projection(
                    ticket, thread_absent=thread_absent
                )
            except Exception as error:
                await self._report_failure(ticket, "recover ticket cleanup", error)
                result = TicketResult(False, ACTION_FAILED)
            else:
                self._locks.pop(ticket_id, None)
                return TicketResult(True)
        if not result.success:
            await self._defer_cleanup_retry(ticket.ticket_id)
        return result

    async def sync_projection(self, ticket_id: int) -> TicketResult:
        async with self._ticket_lock(ticket_id):
            ticket = await self._store.get_ticket(ticket_id)
            if ticket is None or ticket.state not in (TicketState.OPEN, TicketState.CLAIMED):
                return TicketResult(False, INACTIVE_TICKET)
            return await self._edit_after_transition(ticket)

    async def begin_authored_ticket_cleanup(
        self,
        ticket_id: int,
        *,
        author_id: int,
        updated_at: datetime,
    ) -> Ticket | None:
        async with self._ticket_lock(ticket_id):
            ticket = await self._store.get_ticket(ticket_id)
            if ticket is None or ticket.author_id != author_id:
                return None
            cleanup = await self._commit_ticket_cleanup(
                ticket_id,
                self._store.begin_authored_ticket_cleanup(
                    ticket_id,
                    author_id=author_id,
                    updated_at=updated_at,
                    queue_remove_label=True,
                ),
            )
            if cleanup is not None:
                self._wake_outbox()
            return cleanup

    async def redact_user(
        self,
        user_id: int,
        *,
        updated_at: datetime,
    ) -> tuple[Ticket, ...]:
        async with self._lifecycle_lock:
            return await self._redact_user_locked(user_id, updated_at=updated_at)

    async def _redact_user_locked(
        self,
        user_id: int,
        *,
        updated_at: datetime,
    ) -> tuple[Ticket, ...]:
        authored = await self._store.list_authored_tickets(user_id)
        active_ids = {
            ticket.ticket_id for ticket in await self._store.list_active_tickets()
        }
        ticket_ids = tuple(
            sorted(
                active_ids.union(ticket.ticket_id for ticket in authored).union(
                    await self._store.user_reference_ticket_ids(user_id)
                )
            )
        )
        async with AsyncExitStack() as stack:
            for ticket_id in ticket_ids:
                await stack.enter_async_context(self._ticket_lock(ticket_id))
            for ticket_id in ticket_ids:
                await self._store.get_ticket(ticket_id)
            for ticket in authored:
                current = await self._store.get_ticket(ticket.ticket_id)
                if current is None or current.author_id != user_id:
                    continue
                cleanup = await self._commit_ticket_cleanup(
                    current.ticket_id,
                    self._store.begin_authored_ticket_cleanup(
                        current.ticket_id,
                        author_id=user_id,
                        updated_at=updated_at,
                        queue_remove_label=True,
                    ),
                )
                # Red erasure covers all local records. Only the selected guild can
                # dispatch Discord cleanup now. Others resume when selected again.
                if cleanup is not None and cleanup.guild_id == self._store.runtime_guild_id:
                    self._wake_outbox()
                    await self._recover_projection_cleanup_locked(cleanup.ticket_id)
            protection_until_by_guild = {}
            for guild_id in await self._store.user_reference_guild_ids(user_id):
                settings = await self._get_settings(guild_id)
                protection_until_by_guild[guild_id] = updated_at + timedelta(
                    seconds=settings.protection_seconds
                )
            return await self._store.redact_user(
                user_id,
                protection_until_by_guild=protection_until_by_guild,
                updated_at=updated_at,
            )

    async def _recover_creation(self, ticket: Ticket) -> TicketResult:
        now = self._clock()
        try:
            message_id = ticket.message_id
            if message_id is None:
                message_id = await self._projection.find_ticket_message(ticket)
                if message_id is None:
                    message_id = await self._projection.send_ticket(ticket)
                if not await self._store.record_ticket_message(
                    ticket.ticket_id, message_id, now
                ):
                    raise RuntimeError("creating ticket lost its message reservation")

            current = await self._store.get_ticket(ticket.ticket_id)
            if current is None or current.state is not TicketState.CREATING:
                return TicketResult(False, INACTIVE_TICKET)
            thread_id = current.thread_id
            if thread_id is None:
                try:
                    thread_id = await self._projection.find_ticket_thread(current)
                except ProjectionNotFound:
                    return await self._finish_missing_creation_message(current, now)
                if thread_id is None:
                    thread_id = await self._projection.create_thread(current, message_id)
                if not await self._store.record_ticket_thread(
                    current.ticket_id, thread_id, now
                ):
                    raise RuntimeError("creating ticket lost its thread reservation")

            settings = await self._get_settings(current.guild_id)
            protection_until, next_action, next_action_at = self._creation_schedule(
                current.routing_mode,
                settings,
                now,
                has_teams=bool(current.team_ids),
            )
            activated = await self._store.activate_ticket(
                current.ticket_id,
                message_id=message_id,
                thread_id=thread_id,
                protection_until=protection_until,
                next_action=next_action,
                next_action_at=next_action_at,
                updated_at=now,
            )
        except Exception as error:
            await self._report_failure(ticket, "recover ticket creation", error)
            return TicketResult(False, ACTION_FAILED)
        if not activated:
            return TicketResult(False, ACTION_FAILED)
        self._wake_outbox()
        if next_action_at is not None:
            self._wake_deadlines()
        return TicketResult(True)

    async def _finish_missing_creation_message(
        self,
        ticket: Ticket,
        now: datetime,
    ) -> TicketResult:
        if not await self._begin_finishing(
            ticket.ticket_id,
            now,
            message_absent=True,
            queue_remove_label=False,
        ):
            return TicketResult(False, INACTIVE_TICKET)
        finishing = await self._store.get_ticket(ticket.ticket_id)
        if finishing is None:
            return TicketResult(True)
        await self._delete_remaining_projection(
            finishing, message_absent=True, queue_remove_label=False
        )
        return TicketResult(True)

    async def process_due(self, ticket_id: int) -> TicketResult:
        async with self._ticket_lock(ticket_id):
            scheduled = await self._store.get_ticket_for_deadline(ticket_id)
            if scheduled is None:
                return TicketResult(False, INACTIVE_TICKET)
            ticket, projection_sync_at = scheduled
            if ticket.state in (TicketState.CREATING, TicketState.FINISHING):
                return await self._recover_projection_cleanup_locked(ticket_id)
            if projection_sync_at is not None:
                if projection_sync_at > self._clock():
                    return TicketResult(True)
                result = await self._edit_after_transition(ticket)
                if result.success:
                    self._wake_deadlines()
                return result
            return await self._process_due_routing(ticket)

    async def _process_due_routing(self, ticket: Ticket) -> TicketResult:
        now = self._clock()
        if ticket.state is not TicketState.OPEN:
            return TicketResult(False, INACTIVE_TICKET)
        if ticket.next_action is None or ticket.next_action_at is None:
            return TicketResult(True)
        if ticket.next_action_at > now:
            return TicketResult(True)

        settings = await self._get_settings(ticket.guild_id)
        if ticket.next_action is NextAction.TARGET_TIMEOUT:
            return await self._process_target_timeout(ticket, settings, now)
        if ticket.protection_until is not None and ticket.protection_until > now:
            await self._store.defer_due_ping(
                ticket.ticket_id, ticket.protection_until, now
            )
            self._wake_deadlines()
            return TicketResult(True)
        return await self._process_due_ping_or_defer(ticket, settings, now)

    async def _process_due_ping_or_defer(
        self,
        ticket: Ticket,
        settings: GuildSettings,
        now: datetime,
    ) -> TicketResult:
        try:
            return await self._process_due_ping(ticket, settings, now)
        except GatewayCapabilityUnavailable:
            await self._store.defer_due_ping(
                ticket.ticket_id, now + timedelta(seconds=30), now
            )
            self._wake_deadlines()
            return TicketResult(False, "Automatic routing is waiting for Gateway data")

    async def _process_due_ping(
        self,
        ticket: Ticket,
        settings: GuildSettings,
        now: datetime,
    ) -> TicketResult:
        next_action = ticket.next_action
        assert next_action is not None
        automatic_limit_reached = ticket.automatic_ping_count >= settings.max_pings
        reservation = self._pending_reservation(ticket)
        if reservation is None:
            reservation = await self._reserve_new_ping(ticket, settings, now)
            if reservation is not None:
                self._locally_reserved_pings.add(ticket.ticket_id)
        elif reservation.automatic and automatic_limit_reached:
            reservation = None
        if reservation is None:
            if (
                next_action is NextAction.DIRECT_PING
                and not automatic_limit_reached
                and ticket.team_ids
                and ticket.routing_mode
                in (RoutingMode.AUTOMATIC, RoutingMode.DIRECT_AUTOMATIC)
            ):
                protection_until = max(
                    now,
                    ticket.protection_until or now,
                )
                released = await self._store.release_failed_direct_ping(
                    ticket.ticket_id,
                    next_action=NextAction.AUTOMATIC_PING,
                    next_action_at=protection_until,
                    updated_at=now,
                )
                if released:
                    self._wake_deadlines()
                return TicketResult(True)
            await self._store.exhaust_due_routing(ticket.ticket_id, next_action, now)
            return TicketResult(True)
        return await self._settle_due_ping(ticket, reservation, settings, now)

    async def _settle_due_ping(
        self,
        ticket: Ticket,
        reservation: PingReservation,
        settings: GuildSettings,
        now: datetime,
    ) -> TicketResult:
        pending_settlement = self._sent_ping_settlements.get(ticket.ticket_id)
        if (
            pending_settlement is None
            and ticket.ticket_id not in self._locally_reserved_pings
            and ticket.thread_id is not None
        ):
            try:
                recovered_sent_at = await self._projection.find_ping(
                    ticket.thread_id,
                    reservation.target_user_id,
                    reservation.automatic,
                    reservation.reserved_at,
                )
            except ProjectionNotFound:
                if not await self._begin_finishing(
                    ticket.ticket_id,
                    now,
                    thread_absent=True,
                    queue_remove_label=True,
                ):
                    return TicketResult(False, INACTIVE_TICKET)
                return await self._recover_projection_cleanup_locked(
                    ticket.ticket_id, thread_absent=True
                )
            if recovered_sent_at is not None:
                pending_settlement = (reservation, recovered_sent_at)
                self._sent_ping_settlements[ticket.ticket_id] = pending_settlement

        if (
            pending_settlement is None
            or replace(
                pending_settlement[0], response_deadline=reservation.response_deadline
            )
            != reservation
        ):
            effect_result = await self._send_ping_effect(
                ticket, reservation, settings, now
            )
            if effect_result is not None:
                return effect_result
            pending_settlement = (reservation, self._clock())
            self._sent_ping_settlements[ticket.ticket_id] = pending_settlement

        acknowledged = await self._store.acknowledge_ping(
            ticket.ticket_id, pending_settlement[1]
        )
        self._sent_ping_settlements.pop(ticket.ticket_id, None)
        self._locally_reserved_pings.discard(ticket.ticket_id)
        if acknowledged is None:
            return TicketResult(False, INACTIVE_TICKET)
        current = await self._store.get_ticket(ticket.ticket_id)
        if current is None:
            return TicketResult(False, INACTIVE_TICKET)
        result = await self._edit_after_transition(current)
        if result.success:
            self._wake_deadlines()
        return result

    async def _automatic_target_response_seconds(
        self,
        ticket: Ticket,
        target_user_id: int,
        settings: GuildSettings,
    ) -> int | None:
        for candidate in await self._get_candidates(ticket):
            if (
                candidate.user_id == target_user_id
                and select_reviewer((candidate,)) is not None
            ):
                return self._automatic_response_seconds(settings, candidate.presence_tier)
        return None

    async def _reroute_unavailable_ping(
        self,
        ticket: Ticket,
        reservation: PingReservation,
        settings: GuildSettings,
        now: datetime,
    ) -> TicketResult:
        cancelled = await self._store.cancel_pending_automatic_ping(
            ticket.ticket_id, reservation.target_user_id, now
        )
        if not cancelled:
            return TicketResult(False, INACTIVE_TICKET)
        self._locally_reserved_pings.discard(ticket.ticket_id)
        current = await self._store.get_ticket(ticket.ticket_id)
        if current is None:
            return TicketResult(False, INACTIVE_TICKET)
        return await self._process_due_ping(current, settings, now)

    async def _send_ping_effect(
        self,
        ticket: Ticket,
        reservation: PingReservation,
        settings: GuildSettings,
        now: datetime,
    ) -> TicketResult | None:
        if ticket.thread_id is None:
            await self._delete_remaining_projection(
                ticket, thread_absent=True, queue_remove_label=True
            )
            return TicketResult(True)
        if reservation.automatic:
            response_seconds = await self._automatic_target_response_seconds(
                ticket, reservation.target_user_id, settings
            )
            if response_seconds is None:
                return await self._reroute_unavailable_ping(
                    ticket, reservation, settings, now
                )
        else:
            response_seconds = settings.direct_response_seconds
        if not await self._store.rebase_pending_ping(
            ticket.ticket_id,
            reservation.target_user_id,
            self._clock() + timedelta(seconds=response_seconds),
        ):
            return TicketResult(False, INACTIVE_TICKET)
        try:
            await self._projection.ping_reviewer(
                ticket.thread_id,
                reservation.target_user_id,
                reservation.automatic,
            )
        except ProjectionNotFound:
            await self._delete_remaining_projection(
                ticket, thread_absent=True, queue_remove_label=True
            )
            return TicketResult(True)
        except (asyncio.CancelledError, Exception) as error:
            # Discord may have accepted the send before the response was lost
            self._locally_reserved_pings.discard(ticket.ticket_id)
            if isinstance(error, asyncio.CancelledError):
                raise
            await self._report_failure(ticket, "ping reviewer", error)
            log.exception(
                "GitHub Tickets reviewer ping failed for ticket %s", ticket.ticket_id
            )
            retry_at = now + timedelta(
                seconds=max(settings.protection_seconds, PING_RETRY_FLOOR_SECONDS)
            )
            await self._store.defer_due_ping(ticket.ticket_id, retry_at, now)
            self._wake_deadlines()
            return TicketResult(False, ACTION_FAILED)
        return None

    async def _reserve_new_ping(
        self,
        ticket: Ticket,
        settings: GuildSettings,
        now: datetime,
    ) -> PingReservation | None:
        if ticket.next_action is NextAction.DIRECT_PING:
            if ticket.github_direct_target_id is not None:
                target_user_id = ticket.github_direct_target_id
                if (
                    self._is_eligible_member is not None
                    and not self._is_eligible_member(ticket.guild_id, target_user_id)
                ):
                    return None
            elif ticket.direct_target_id is not None:
                target_user_id = ticket.direct_target_id
            else:
                return None
            automatic = False
            response_seconds = settings.direct_response_seconds
        else:
            if ticket.automatic_ping_count >= settings.max_pings:
                return None
            candidate = select_reviewer(await self._get_candidates(ticket))
            if candidate is None:
                return None
            target_user_id = candidate.user_id
            automatic = True
            response_seconds = self._automatic_response_seconds(
                settings, candidate.presence_tier
            )
        return await self._store.reserve_ping(
            ticket.ticket_id,
            target_user_id=target_user_id,
            presence_tier=None,
            automatic=automatic,
            reserved_at=now,
            response_deadline=now + timedelta(seconds=response_seconds),
            maximum_pings=settings.max_pings,
        )

    @staticmethod
    def _pending_reservation(ticket: Ticket) -> PingReservation | None:
        if (
            ticket.pending_target_id is None
            or ticket.pending_ping_automatic is None
            or ticket.pending_ping_reserved_at is None
            or ticket.pending_response_deadline is None
        ):
            return None
        return PingReservation(
            ticket_id=ticket.ticket_id,
            target_user_id=ticket.pending_target_id,
            presence_tier=None,
            automatic=ticket.pending_ping_automatic,
            reserved_at=ticket.pending_ping_reserved_at,
            response_deadline=ticket.pending_response_deadline,
        )

    async def _process_target_timeout(
        self,
        ticket: Ticket,
        settings: GuildSettings,
        now: datetime,
    ) -> TicketResult:
        if ticket.current_target_id is None:
            await self._store.exhaust_due_routing(
                ticket.ticket_id, NextAction.TARGET_TIMEOUT, now
            )
            return TicketResult(True)
        protection_until = now + timedelta(seconds=settings.protection_seconds)
        next_action, next_action_at = self._release_schedule(
            ticket.routing_mode,
            protection_until,
            has_teams=bool(ticket.team_ids),
        )
        settled = await self._store.settle_target_timeout(
            ticket.ticket_id,
            target_user_id=ticket.current_target_id,
            protection_until=protection_until,
            next_action=next_action,
            next_action_at=next_action_at,
            updated_at=now,
        )
        if not settled:
            return TicketResult(False, INACTIVE_TICKET)
        current = await self._store.get_ticket(ticket.ticket_id)
        if current is None:
            return TicketResult(False, INACTIVE_TICKET)
        result = await self._edit_after_transition(current)
        if result.success and next_action_at is not None:
            self._wake_deadlines()
        return result

    @staticmethod
    def _automatic_response_seconds(
        settings: GuildSettings,
        presence_tier: PresenceTier,
    ) -> int:
        if presence_tier is PresenceTier.ONLINE:
            return settings.online_response_seconds
        if presence_tier is PresenceTier.IDLE:
            return settings.idle_response_seconds
        if presence_tier is PresenceTier.DO_NOT_DISTURB:
            return settings.dnd_response_seconds
        return settings.offline_response_seconds

    async def _edit_after_transition(self, ticket: Ticket) -> TicketResult:
        try:
            await self._projection.edit_ticket(ticket)
        except ProjectionNotFound:
            await self._delete_remaining_projection(
                ticket, message_absent=True, queue_remove_label=True
            )
        except Exception as error:
            await self._report_failure(ticket, "synchronize ticket message", error)
            retry_at = self._clock() + timedelta(seconds=PROJECTION_RETRY_SECONDS)
            if await self._store.defer_projection_sync(
                ticket.ticket_id, ticket.transition_version, retry_at
            ):
                self._wake_deadlines()
            return TicketResult(False, ACTION_FAILED)
        await self._store.acknowledge_projection_sync(
            ticket.ticket_id, ticket.transition_version
        )
        return TicketResult(True)

    @staticmethod
    def _release_schedule(
        routing_mode: RoutingMode,
        protection_until: datetime,
        *,
        has_teams: bool = True,
    ) -> tuple[NextAction | None, datetime | None]:
        if (
            has_teams
            and routing_mode in (RoutingMode.AUTOMATIC, RoutingMode.DIRECT_AUTOMATIC)
        ):
            return NextAction.AUTOMATIC_PING, protection_until
        return None, None

    def _ticket_lock(self, ticket_id: int) -> asyncio.Lock:
        return self._locks.setdefault(ticket_id, asyncio.Lock())

    def _forget_ticket_ping_state(self, ticket_id: int) -> None:
        self._sent_ping_settlements.pop(ticket_id, None)
        self._locally_reserved_pings.discard(ticket_id)

    async def _commit_ticket_cleanup(
        self,
        ticket_id: int,
        operation: Awaitable[_CleanupResult],
    ) -> _CleanupResult:
        worker = asyncio.ensure_future(operation)
        cancellation = None
        while True:
            try:
                result = await asyncio.shield(worker)
                break
            except asyncio.CancelledError as error:
                if worker.cancelled():
                    raise
                cancellation = error
            except Exception:
                if cancellation is not None:
                    raise cancellation from None
                raise
        if result:
            self._forget_ticket_ping_state(ticket_id)
            self._wake_deadlines()
        if cancellation is not None:
            raise cancellation
        return result

    async def _begin_finishing(
        self,
        ticket_id: int,
        updated_at: datetime,
        *,
        message_absent: bool = False,
        thread_absent: bool = False,
        queue_remove_label: bool,
    ) -> bool:
        committed = await self._commit_ticket_cleanup(
            ticket_id,
            self._store.begin_finishing(
                ticket_id,
                updated_at,
                message_absent=message_absent,
                thread_absent=thread_absent,
                queue_remove_label=queue_remove_label,
            ),
        )
        if committed and queue_remove_label:
            self._wake_outbox()
        return committed

    async def _delete_remaining_projection(
        self,
        ticket: Ticket,
        *,
        message_absent: bool = False,
        thread_absent: bool = False,
        queue_remove_label: bool = False,
    ) -> None:
        if ticket.state is not TicketState.FINISHING and not await self._begin_finishing(
            ticket.ticket_id,
            self._clock(),
            message_absent=message_absent,
            thread_absent=thread_absent,
            queue_remove_label=queue_remove_label,
        ):
            return
        self._forget_ticket_ping_state(ticket.ticket_id)
        if ticket.thread_id is not None and not thread_absent:
            try:
                await self._projection.delete_thread(ticket.thread_id)
            except ProjectionNotFound:
                pass
        if ticket.message_id is not None and not message_absent:
            try:
                await self._projection.delete_message(ticket.channel_id, ticket.message_id)
            except ProjectionNotFound:
                pass
        await self._store.delete_ticket(ticket.ticket_id)

    @staticmethod
    def _creation_schedule(
        routing_mode: RoutingMode,
        settings: GuildSettings,
        now: datetime,
        *,
        has_teams: bool = True,
    ) -> tuple[datetime, NextAction | None, datetime | None]:
        protection_until = now + timedelta(seconds=settings.protection_seconds)
        if routing_mode is RoutingMode.AUTOMATIC:
            if not has_teams:
                return protection_until, None, None
            volunteer_until = now + timedelta(seconds=settings.volunteer_seconds)
            deadline = max(protection_until, volunteer_until)
            return protection_until, NextAction.AUTOMATIC_PING, deadline
        if routing_mode in (RoutingMode.DIRECT_WAIT, RoutingMode.DIRECT_AUTOMATIC):
            return protection_until, NextAction.DIRECT_PING, protection_until
        return protection_until, None, None

    async def _cleanup_failed_creation(
        self,
        ticket: Ticket,
        message_id: object,
        thread_id: object,
    ) -> None:
        if await self._discard_publication(ticket, message_id, thread_id):
            await self._store.delete_ticket(ticket.ticket_id)

    async def _discard_publication(
        self, ticket: Ticket, message_id: object, thread_id: object
    ) -> bool:
        if isinstance(thread_id, int):
            try:
                await self._projection.delete_thread(thread_id)
            except ProjectionNotFound:
                pass
            except Exception as error:
                await self._report_failure(
                    ticket, "clean up failed ticket publication", error
                )
                return False
        if isinstance(message_id, int):
            try:
                await self._projection.delete_message(ticket.channel_id, message_id)
            except ProjectionNotFound:
                pass
            except Exception as error:
                await self._report_failure(
                    ticket, "clean up failed ticket publication", error
                )
                return False
        return True

    async def _defer_cleanup_retry(self, ticket_id: int) -> None:
        current = await self._store.get_ticket(ticket_id)
        if current is None:
            return
        await self._store.defer_projection_sync(
            current.ticket_id,
            current.transition_version,
            self._clock() + timedelta(seconds=PROJECTION_RETRY_SECONDS),
        )
        self._wake_deadlines()
