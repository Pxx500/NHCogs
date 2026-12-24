from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import replace
from datetime import datetime

from .github_app import GitHubUser, TimelineEvent
from .models import ReviewProgress, ReviewStatus

_REVIEW_OUTCOMES = {
    "approved": ReviewStatus.APPROVED,
    "changes_requested": ReviewStatus.CHANGES_REQUESTED,
}


def advance_review_progress(
    progress: ReviewProgress,
    events: Iterable[TimelineEvent],
    *,
    is_reviewer: Callable[[GitHubUser], bool],
) -> ReviewProgress:
    """Apply chronologically ordered timeline events to the claimed reviewer's progress.

    The timeline is refetched from its last page, so events may repeat. A decided status
    skips everything up to the event that produced it. A waiting one replays all of them,
    because the reviewer may have reviewed the PR before claiming the ticket.
    """
    decided_at = progress.since if progress.status is not ReviewStatus.WAITING else None
    current = progress
    for event in events:
        if decided_at is not None and (
            event.occurred_at < decided_at or event.event_id == progress.event_id
        ):
            continue
        if event.kind == "review_dismissed":
            if event.review_id is not None and event.review_id == current.event_id:
                current = _waiting(progress, event)
        elif event.actor is None or not is_reviewer(event.actor):
            continue
        elif event.kind == "reviewed":
            current = _apply_review(progress, current, event)
        elif event.kind == "review_requested" and current.event_id is not None:
            current = ReviewProgress(
                ReviewStatus.REREVIEW_REQUESTED, event.occurred_at, event.event_id
            )
    return current


def _apply_review(
    initial: ReviewProgress, current: ReviewProgress, event: TimelineEvent
) -> ReviewProgress:
    outcome = _REVIEW_OUTCOMES.get(event.review_state or "")
    if outcome is not None:
        return ReviewProgress(outcome, event.occurred_at, event.event_id)
    if event.review_state == "dismissed":
        return _waiting(initial, event)
    if event.review_state == "commented" and current.status is ReviewStatus.WAITING:
        # Remembers that a later review request is a repeated one
        return replace(current, event_id=event.event_id)
    return current


def _waiting(initial: ReviewProgress, event: TimelineEvent) -> ReviewProgress:
    since: datetime = event.occurred_at
    if initial.status is ReviewStatus.WAITING and initial.since is not None:
        since = max(since, initial.since)
    return ReviewProgress(ReviewStatus.WAITING, since, event.event_id)
