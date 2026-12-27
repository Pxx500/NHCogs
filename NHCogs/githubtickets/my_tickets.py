from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime

from .models import Profile, ReviewStatus, Ticket, TicketState


@dataclass(frozen=True, slots=True)
class MyTickets:
    waiting_for_you: tuple[Ticket, ...]
    waiting_for_others: tuple[Ticket, ...]
    open_in_your_teams: tuple[Ticket, ...]


def group_my_tickets(
    tickets: Iterable[Ticket],
    *,
    user_id: int,
    profile: Profile | None,
    team_ids: Collection[int],
    excluded_ticket_ids: Collection[int],
) -> MyTickets:
    """Group a server's active tickets by who has to act next, longest wait first."""
    for_you: list[Ticket] = []
    for_others: list[Ticket] = []
    in_teams: list[Ticket] = []

    def order(ticket: Ticket) -> tuple[datetime, int]:
        if not is_author(ticket, user_id, profile):
            reviewer = ticket.reviewer(user_id)
            if reviewer:
                return reviewer.progress.since or reviewer.assigned_at, ticket.ticket_id
            request = ticket.request(user_id)
            if request:
                return request.requested_at, ticket.ticket_id
        return ticket.status_since, ticket.ticket_id

    for ticket in sorted(tickets, key=order):
        author = is_author(ticket, user_id, profile)
        reviewer = ticket.reviewer(user_id)
        if author:
            overall = ticket.overall_reviewer
            your_turn = overall and overall.progress.status is ReviewStatus.CHANGES_REQUESTED
            (for_you if your_turn else for_others).append(ticket)
        elif reviewer:
            waiting = reviewer.progress.status in (ReviewStatus.WAITING, ReviewStatus.REREVIEW_REQUESTED)
            (for_you if waiting else for_others).append(ticket)
        elif ticket.request(user_id):
            for_you.append(ticket)
        elif ticket.state is TicketState.CLAIMED:
            continue
        elif ticket.current_target_id == user_id:
            for_you.append(ticket)
        elif (
            ticket.ticket_id not in excluded_ticket_ids
            and not set(team_ids).isdisjoint(ticket.team_ids)
        ):
            in_teams.append(ticket)
    return MyTickets(tuple(for_you), tuple(for_others), tuple(in_teams))


def is_author(ticket: Ticket, user_id: int, profile: Profile | None) -> bool:
    if ticket.author_id == user_id:
        return True
    return (
        profile is not None
        and profile.github_user_id is not None
        and ticket.github_author_id == profile.github_user_id
    )
