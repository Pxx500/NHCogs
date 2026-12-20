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
from .models import (
    NewTicket,
    NextAction,
    PingReservation,
    PresenceTier,
    RoutingMode,
    Ticket,
    TicketState,
)
from .projection import ProjectionNotFound, TicketProjection
from .pull_requests import PullRequest, PullRequests, PullState
from .routing import CandidateFacts, select_reviewer
from .settings import GuildSettings
from .store import GitHubTicketsStore

PERMISSION_DENIED = presentation.CANNOT_USE_ACTION
INACTIVE_TICKET = presentation.TICKET_NOT_ACTIVE
CLAIM_RACE_LOST = presentation.TICKET_ALREADY_CLAIMED
MISSING_TICKET_CHANNEL = presentation.TICKET_CHANNEL_NOT_CONFIGURED
MISSING_AUTOMATIC_CATEGORIES = presentation.AUTOMATIC_REQUIRES_CATEGORY
MISSING_DIRECT_REVIEWER = presentation.DIRECT_REQUIRES_REVIEWER
SELF_REVIEW_DENIED = presentation.SELF_REVIEW_DENIED
CREATE_FAILED = presentation.COULD_NOT_CREATE_TICKET
ACTION_FAILED = presentation.COULD_NOT_COMPLETE_ACTION
PROJECTION_RETRY_SECONDS = 5
PING_RETRY_FLOOR_SECONDS = 5
log = logging.getLogger(__name__)
_CleanupResult = TypeVar("_CleanupResult", bool, Ticket, None)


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
    pr_title: str
    pr_url: str
    category_display: str
    routing_mode: RoutingMode
    direct_target_id: int | None
    category_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class TicketResult:
    success: bool
    response: str | None = None
    finished_ticket: Ticket | None = None


SettingsGetter = Callable[[int], Awaitable[GuildSettings]]
CandidatesGetter = Callable[[Ticket], Awaitable[Sequence[CandidateFacts]]]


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
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._support = support
        self._store = store
        self._projection = projection
        self.pulls = PullRequests()
        self._get_settings = get_settings
        self._get_candidates = get_candidates
        self._wake_deadlines = wake_deadlines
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
            guild_id=ticket.guild_id, source="GitHubTickets", action=action, error=error,
            channel_id=ticket.channel_id, thread_id=ticket.thread_id, message_id=ticket.message_id,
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
        actor_error = None
        if not actor.can_participate:
            actor_error = PERMISSION_DENIED
        elif direct_target_id == actor.user_id:
            actor_error = SELF_REVIEW_DENIED
        if actor_error is not None:
            return TicketResult(False, actor_error)
        if (await self._get_settings(request.guild_id)).ticket_channel_id is None:
            return TicketResult(False, MISSING_TICKET_CHANNEL)
        validation_error = self._validate_request(request)
        if validation_error is not None:
            return TicketResult(False, validation_error)
        pull = PullRequest.parse(request.pr_url)
        if pull is None:
            return TicketResult(False, catalog_text("githubtickets.pr.invalid"))
        state = await self.pulls.check(pull)
        if state is not PullState.OPEN:
            return TicketResult(False, {
                PullState.DRAFT: catalog_text("githubtickets.pr.draft"),
                PullState.CLOSED: catalog_text("githubtickets.pr.closed"),
                PullState.NOT_FOUND: catalog_text("githubtickets.pr.missing"),
                PullState.UNAVAILABLE: catalog_text("githubtickets.pr.unavailable"),
                PullState.RATE_LIMITED: catalog_text("githubtickets.pr.limited"),
            }[state])
        async with self._lifecycle_lock:
            return await self._create_ticket_locked(
                replace(request, pr_url=pull.link, direct_target_id=direct_target_id), actor
            )

    async def _create_ticket_locked(
        self,
        request: TicketRequest,
        actor: TicketActor,
    ) -> TicketResult:
        settings = await self._get_settings(request.guild_id)
        if settings.ticket_channel_id is None:
            return TicketResult(False, MISSING_TICKET_CHANNEL)

        now = self._clock()
        try:
            ticket = await self._store.create_ticket(
                NewTicket(
                    guild_id=request.guild_id,
                    channel_id=settings.ticket_channel_id,
                    author_id=actor.user_id,
                    pr_title=request.pr_title,
                    pr_url=request.pr_url,
                    category_display=request.category_display,
                    routing_mode=request.routing_mode,
                    direct_target_id=request.direct_target_id,
                    category_ids=request.category_ids,
                    created_at=now,
                )
            )
        except Exception as error:
            await self._support.report_operational_error(
                guild_id=request.guild_id, source="GitHubTickets", action="reserve ticket", error=error,
            )
            return TicketResult(False, CREATE_FAILED)
        try:
            message_id = await self._projection.send_ticket(
                ticket,
                reviewer_github=await self._reviewer_github(ticket),
            )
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
                request.routing_mode,
                settings,
                now,
            )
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
        except Exception as error:
            await self._report_failure(ticket, "publish ticket", error)
            await self._cleanup_failed_creation(ticket, locals().get("message_id"), locals().get("thread_id"))
            if await self._store.get_ticket(ticket.ticket_id) is not None:
                await self._defer_cleanup_retry(ticket.ticket_id)
            return TicketResult(False, CREATE_FAILED)

        if next_action_at is not None:
            self._wake_deadlines()
        return TicketResult(True)

    async def claim(self, ticket_id: int, actor: TicketActor) -> TicketResult:
        async with self._ticket_lock(ticket_id):
            ticket = await self._store.get_ticket(ticket_id)
            if ticket is None or ticket.state not in (TicketState.OPEN, TicketState.CLAIMED):
                return TicketResult(False, INACTIVE_TICKET)
            if ticket.state is TicketState.CLAIMED:
                return TicketResult(False, CLAIM_RACE_LOST)
            if not (
                actor.can_participate
                or actor.user_id == ticket.direct_target_id
            ):
                return TicketResult(False, PERMISSION_DENIED)
            return await self._claim_open(ticket, actor)

    async def _claim_open(self, ticket: Ticket, actor: TicketActor) -> TicketResult:
        settings = await self._get_settings(ticket.guild_id)
        now = self._clock()
        protection_until = now + timedelta(seconds=settings.protection_seconds)
        if not await self._store.claim(
            ticket.ticket_id,
            actor.user_id,
            protection_until,
            now,
        ):
            current = await self._store.get_ticket(ticket.ticket_id)
            if current is not None and current.state is TicketState.CLAIMED:
                return TicketResult(False, CLAIM_RACE_LOST)
            return TicketResult(False, INACTIVE_TICKET)

        claimed = await self._store.get_ticket(ticket.ticket_id)
        if claimed is None:
            return TicketResult(False, INACTIVE_TICKET)
        return await self._edit_after_transition(claimed)

    async def decline(self, ticket_id: int, actor: TicketActor) -> TicketResult:
        async with self._ticket_lock(ticket_id):
            ticket = await self._store.get_ticket(ticket_id)
            if ticket is None or ticket.state is not TicketState.OPEN:
                return TicketResult(False, INACTIVE_TICKET)
            if not (
                actor.can_participate
                or actor.user_id == ticket.direct_target_id
            ):
                return TicketResult(False, PERMISSION_DENIED)
            return await self._decline_open(ticket, actor)

    async def _decline_open(self, ticket: Ticket, actor: TicketActor) -> TicketResult:
        settings = await self._get_settings(ticket.guild_id)
        now = self._clock()
        protection_until = now + timedelta(seconds=settings.protection_seconds)
        is_current_target = actor.user_id in (
            ticket.current_target_id,
            ticket.pending_target_id,
        )
        next_action, next_action_at = (
            self._release_schedule(ticket.routing_mode, protection_until)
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
        if not is_current_target:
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

    async def unassign(self, ticket_id: int, actor: TicketActor) -> TicketResult:
        async with self._ticket_lock(ticket_id):
            ticket = await self._store.get_ticket(ticket_id)
            if ticket is None or ticket.state is not TicketState.CLAIMED:
                return TicketResult(False, INACTIVE_TICKET)
            if not (
                actor.can_manage_messages
                or actor.user_id == ticket.assignee_id
            ):
                return TicketResult(False, PERMISSION_DENIED)

            settings = await self._get_settings(ticket.guild_id)
            now = self._clock()
            protection_until = now + timedelta(seconds=settings.protection_seconds)
            next_action, next_action_at = self._release_schedule(
                ticket.routing_mode,
                protection_until,
            )
            former_assignee = await self._store.unassign(
                ticket_id,
                protection_until=protection_until,
                next_action=next_action,
                next_action_at=next_action_at,
                updated_at=now,
            )
            if former_assignee is None:
                return TicketResult(False, INACTIVE_TICKET)
            current = await self._store.get_ticket(ticket_id)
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
                or actor.user_id in (ticket.author_id, ticket.assignee_id)
            ):
                return TicketResult(False, PERMISSION_DENIED)
            return await self._finish_locked(ticket)

    async def prune_ticket(self, ticket_id: int, pull: PullRequest) -> TicketResult:
        async with self._ticket_lock(ticket_id):
            ticket = await self._store.get_ticket(ticket_id)
            if ticket is None or ticket.state not in (TicketState.OPEN, TicketState.CLAIMED):
                return TicketResult(False, INACTIVE_TICKET)
            current = PullRequest.parse(ticket.pr_url)
            if current is None or current.link.casefold() != pull.link.casefold():
                return TicketResult(False, INACTIVE_TICKET)
            return await self._finish_locked(ticket)

    async def _finish_locked(self, ticket: Ticket) -> TicketResult:
        ticket_id = ticket.ticket_id
        if not await self._begin_finishing(ticket_id, self._clock()):
            return TicketResult(False, INACTIVE_TICKET)
        finishing = await self._store.get_ticket(ticket_id)
        if finishing is None:
            return TicketResult(True, finished_ticket=ticket)
        try:
            await self._delete_remaining_projection(finishing)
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
                ticket is None or ticket.state not in (TicketState.OPEN, TicketState.CLAIMED)
                or ticket.message_id is None or ticket.thread_id is None
                or ticket.message_id != snapshot.message_id or ticket.thread_id != snapshot.thread_id
                or ticket.pending_target_id is not None
            ):
                return "skipped"
            try:
                if not await self._projection.from_previous_bot(ticket):
                    return "skipped"
                replacement = replace(ticket, public_token=secrets.token_urlsafe(16))
                # Settle the current publication before cancellation releases the ticket lock
                cleanup_id = await finish_worker(asyncio.create_task(self._replace_post(ticket, replacement)))
            except Exception as error:
                await self._report_failure(ticket, "rebuild ticket", error)
                return "failed"
        result = await self.recover_projection_cleanup(cleanup_id)
        return "rebuilt" if result.success else "pending"

    async def _replace_post(self, ticket: Ticket, replacement: Ticket) -> int:
        message_id = await self._projection.send_ticket(
            replacement, reviewer_github=await self._reviewer_github(ticket),
        )
        thread_id = None
        try:
            thread_id = await self._projection.create_thread(replacement, message_id)
            cleanup_id = await self._store.replace_projection(
                ticket, replacement.public_token, message_id, thread_id, self._clock(),
            )
        except Exception:
            await self._discard_publication(ticket, message_id, thread_id)
            raise
        self._wake_deadlines()
        return cleanup_id

    async def handle_message_deleted(self, message_id: int) -> None:
        ticket = await self._store.get_ticket_by_message_id(message_id)
        if ticket is None:
            return
        async with self._ticket_lock(ticket.ticket_id):
            current = await self._store.get_ticket(ticket.ticket_id)
            if current is None or current.message_id != message_id:
                return
            if current.state in (
                TicketState.CREATING,
                TicketState.OPEN,
                TicketState.CLAIMED,
                TicketState.FINISHING,
            ):
                if not await self._begin_finishing(
                    current.ticket_id,
                    self._clock(),
                    message_absent=True,
                ):
                    return
                current = await self._store.get_ticket(current.ticket_id)
                if current is None:
                    return
            try:
                await self._delete_remaining_projection(current, message_absent=True)
            except Exception:
                await self._defer_cleanup_retry(current.ticket_id)
                raise
            self._locks.pop(current.ticket_id, None)

    async def handle_thread_deleted(self, thread_id: int) -> None:
        ticket = await self._store.get_ticket_by_thread_id(thread_id)
        if ticket is None:
            return
        async with self._ticket_lock(ticket.ticket_id):
            current = await self._store.get_ticket(ticket.ticket_id)
            if current is None or current.thread_id != thread_id:
                return
            if current.state in (
                TicketState.CREATING,
                TicketState.OPEN,
                TicketState.CLAIMED,
                TicketState.FINISHING,
            ):
                if not await self._begin_finishing(
                    current.ticket_id,
                    self._clock(),
                    thread_absent=True,
                ):
                    return
                current = await self._store.get_ticket(current.ticket_id)
                if current is None:
                    return
            try:
                await self._delete_remaining_projection(current, thread_absent=True)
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
                    ticket,
                    thread_absent=thread_absent,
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
            return await self._commit_ticket_cleanup(
                ticket_id,
                self._store.begin_authored_ticket_cleanup(
                    ticket_id, author_id=author_id, updated_at=updated_at,
                ),
            )

    async def redact_user(
        self,
        user_id: int,
        *,
        updated_at: datetime,
    ) -> tuple[Ticket, ...]:
        async with self._lifecycle_lock:
            return await self._redact_user_locked(
                user_id,
                updated_at=updated_at,
            )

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
                active_ids
                .union(ticket.ticket_id for ticket in authored)
                .union(await self._store.user_reference_ticket_ids(user_id))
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
                        current.ticket_id, author_id=user_id, updated_at=updated_at,
                    ),
                )
                if cleanup is not None:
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
                    message_id = await self._projection.send_ticket(
                        ticket,
                        reviewer_github=await self._reviewer_github(ticket),
                    )
                if not await self._store.record_ticket_message(
                    ticket.ticket_id,
                    message_id,
                    now,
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
                    current.ticket_id,
                    thread_id,
                    now,
                ):
                    raise RuntimeError("creating ticket lost its thread reservation")

            settings = await self._get_settings(current.guild_id)
            protection_until, next_action, next_action_at = self._creation_schedule(
                current.routing_mode,
                settings,
                now,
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
        ):
            return TicketResult(False, INACTIVE_TICKET)
        finishing = await self._store.get_ticket(ticket.ticket_id)
        if finishing is None:
            return TicketResult(True)
        await self._delete_remaining_projection(finishing)
        return TicketResult(True)

    async def process_due(self, ticket_id: int) -> TicketResult:
        async with self._ticket_lock(ticket_id):
            ticket = await self._store.get_ticket(ticket_id)
            if ticket is not None and ticket.state in (
                TicketState.CREATING,
                TicketState.FINISHING,
            ):
                return await self._recover_projection_cleanup_locked(ticket_id)
            projection_sync = await self._store.get_projection_sync_ticket(ticket_id)
            if projection_sync is not None:
                result = await self._edit_after_transition(projection_sync)
                if result.success:
                    self._wake_deadlines()
                return result
            return await self._process_due_routing(ticket_id)

    async def _process_due_routing(self, ticket_id: int) -> TicketResult:
        ticket = await self._store.get_ticket(ticket_id)
        now = self._clock()
        if ticket is None or ticket.state is not TicketState.OPEN:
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
                ticket.ticket_id,
                ticket.protection_until,
                now,
            )
            self._wake_deadlines()
            return TicketResult(True)
        return await self._process_due_ping_or_defer(ticket, settings, now)

    async def _process_due_ping_or_defer(
        self, ticket: Ticket, settings: GuildSettings, now: datetime,
    ) -> TicketResult:
        try:
            return await self._process_due_ping(ticket, settings, now)
        except GatewayCapabilityUnavailable:
            await self._store.defer_due_ping(
                ticket.ticket_id, now + timedelta(seconds=30), now,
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
        reservation = None
        if ticket.ping_count < settings.max_pings:
            reservation = self._pending_reservation(ticket)
            if reservation is None:
                reservation = await self._reserve_new_ping(ticket, settings, now)
                if reservation is not None:
                    self._locally_reserved_pings.add(ticket.ticket_id)
        if reservation is None:
            await self._store.exhaust_due_routing(
                ticket.ticket_id,
                next_action,
                now,
            )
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
                ):
                    return TicketResult(False, INACTIVE_TICKET)
                return await self._recover_projection_cleanup_locked(
                    ticket.ticket_id,
                    thread_absent=True,
                )
            if recovered_sent_at is not None:
                pending_settlement = (reservation, recovered_sent_at)
                self._sent_ping_settlements[ticket.ticket_id] = pending_settlement
        # An unsent ping's deadline can be rebased; its recovery marker stays stable.
        if pending_settlement is None or replace(
            pending_settlement[0], response_deadline=reservation.response_deadline,
        ) != reservation:
            effect_result = await self._send_ping_effect(
                ticket,
                reservation,
                settings,
                now,
            )
            if effect_result is not None:
                return effect_result
            pending_settlement = (reservation, self._clock())
            self._sent_ping_settlements[ticket.ticket_id] = pending_settlement

        acknowledged = await self._store.acknowledge_ping(
            ticket.ticket_id,
            pending_settlement[1],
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
        self, ticket: Ticket, target_user_id: int, settings: GuildSettings,
    ) -> int | None:
        for candidate in await self._get_candidates(ticket):
            if candidate.user_id == target_user_id and select_reviewer((candidate,)) is not None:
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
            ticket.ticket_id, reservation.target_user_id, now,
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
            await self._delete_remaining_projection(ticket, thread_absent=True)
            return TicketResult(True)
        if reservation.automatic:
            response_seconds = await self._automatic_target_response_seconds(
                ticket, reservation.target_user_id, settings,
            )
            if response_seconds is None:
                return await self._reroute_unavailable_ping(ticket, reservation, settings, now)
        else:
            response_seconds = settings.direct_response_seconds
        if not await self._store.rebase_pending_ping(
            ticket.ticket_id, reservation.target_user_id,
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
            await self._delete_remaining_projection(ticket, thread_absent=True)
            return TicketResult(True)
        except Exception as error:
            await self._report_failure(ticket, "ping reviewer", error)
            log.exception("GitHub Tickets reviewer ping failed for ticket %s", ticket.ticket_id)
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
        if ticket.ping_count >= settings.max_pings:
            return None
        if ticket.next_action is NextAction.DIRECT_PING:
            if ticket.direct_target_id is None:
                return None
            target_user_id = ticket.direct_target_id
            automatic = False
            response_seconds = settings.direct_response_seconds
        else:
            candidate = select_reviewer(await self._get_candidates(ticket))
            if candidate is None:
                return None
            target_user_id = candidate.user_id
            automatic = True
            response_seconds = self._automatic_response_seconds(
                settings,
                candidate.presence_tier,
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
                ticket.ticket_id,
                NextAction.TARGET_TIMEOUT,
                now,
            )
            return TicketResult(True)
        protection_until = now + timedelta(seconds=settings.protection_seconds)
        next_action, next_action_at = self._release_schedule(
            ticket.routing_mode,
            protection_until,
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
            await self._projection.edit_ticket(
                ticket,
                reviewer_github=await self._reviewer_github(ticket),
            )
        except ProjectionNotFound:
            await self._delete_remaining_projection(ticket, message_absent=True)
        except Exception as error:
            await self._report_failure(ticket, "synchronize ticket message", error)
            retry_at = self._clock() + timedelta(seconds=PROJECTION_RETRY_SECONDS)
            if await self._store.defer_projection_sync(
                ticket.ticket_id,
                ticket.transition_version,
                retry_at,
            ):
                self._wake_deadlines()
            return TicketResult(False, ACTION_FAILED)
        await self._store.acknowledge_projection_sync(
            ticket.ticket_id,
            ticket.transition_version,
        )
        return TicketResult(True)

    async def _reviewer_github(self, ticket: Ticket) -> str | None:
        reviewer_id = ticket.assignee_id
        if reviewer_id is None:
            return None
        profile = await self._store.get_profile(ticket.guild_id, reviewer_id)
        return profile.github_username if profile is not None else None

    @staticmethod
    def _release_schedule(
        routing_mode: RoutingMode,
        protection_until: datetime,
    ) -> tuple[NextAction | None, datetime | None]:
        if routing_mode in (RoutingMode.AUTOMATIC, RoutingMode.DIRECT_AUTOMATIC):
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
        # Finish the database change and memory cleanup before releasing the ticket lock.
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
    ) -> bool:
        return await self._commit_ticket_cleanup(
            ticket_id,
            self._store.begin_finishing(
                ticket_id, updated_at,
                message_absent=message_absent, thread_absent=thread_absent,
            ),
        )

    async def _delete_remaining_projection(
        self,
        ticket: Ticket,
        *,
        message_absent: bool = False,
        thread_absent: bool = False,
    ) -> None:
        if ticket.state is not TicketState.FINISHING and not await self._begin_finishing(
            ticket.ticket_id, self._clock(),
            message_absent=message_absent, thread_absent=thread_absent,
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
    def _validate_request(request: TicketRequest) -> str | None:
        if not request.pr_title.strip():
            return catalog_text("githubtickets.ui.enter_pr_title")
        if request.routing_mode in (
            RoutingMode.AUTOMATIC,
            RoutingMode.DIRECT_AUTOMATIC,
        ) and not request.category_ids:
            return MISSING_AUTOMATIC_CATEGORIES
        if request.routing_mode in (
            RoutingMode.DIRECT_WAIT,
            RoutingMode.DIRECT_AUTOMATIC,
        ) and request.direct_target_id is None:
            return MISSING_DIRECT_REVIEWER
        return None

    @staticmethod
    def _creation_schedule(
        routing_mode: RoutingMode,
        settings: GuildSettings,
        now: datetime,
    ) -> tuple[datetime, NextAction | None, datetime | None]:
        protection_until = now + timedelta(seconds=settings.protection_seconds)
        if routing_mode is RoutingMode.AUTOMATIC:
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
        self, ticket: Ticket, message_id: object, thread_id: object,
    ) -> bool:
        if isinstance(thread_id, int):
            try:
                await self._projection.delete_thread(thread_id)
            except ProjectionNotFound:
                pass
            except Exception as error:
                await self._report_failure(ticket, "clean up failed ticket publication", error)
                return False
        if isinstance(message_id, int):
            try:
                await self._projection.delete_message(ticket.channel_id, message_id)
            except ProjectionNotFound:
                pass
            except Exception as error:
                await self._report_failure(ticket, "clean up failed ticket publication", error)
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
