from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass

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
    for ticket in sorted(tickets, key=lambda item: (item.status_since, item.ticket_id)):
        is_author = _is_author(ticket, user_id, profile)
        if ticket.state is TicketState.CLAIMED:
            status = ticket.review_progress.status
            is_reviewer = ticket.assignee_id == user_id
            if not is_author and not is_reviewer:
                continue
            your_turn = (
                is_author
                if status is ReviewStatus.CHANGES_REQUESTED
                else is_reviewer and status is not ReviewStatus.APPROVED
            )
            (for_you if your_turn else for_others).append(ticket)
        elif is_author:
            for_others.append(ticket)
        elif ticket.current_target_id == user_id:
            for_you.append(ticket)
        elif (
            ticket.ticket_id not in excluded_ticket_ids
            and not set(team_ids).isdisjoint(ticket.team_ids)
        ):
            in_teams.append(ticket)
    return MyTickets(tuple(for_you), tuple(for_others), tuple(in_teams))


def _is_author(ticket: Ticket, user_id: int, profile: Profile | None) -> bool:
    if ticket.author_id == user_id:
        return True
    return (
        profile is not None
        and profile.github_user_id is not None
        and ticket.github_author_id == profile.github_user_id
    )
