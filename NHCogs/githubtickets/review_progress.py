from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import replace

from .github_app import GitHubUser, TimelineEvent
from .models import ReviewProgress, ReviewStatus

_REVIEW_OUTCOMES = {
    "approved": ReviewStatus.APPROVED,
    "changes_requested": ReviewStatus.CHANGES_REQUESTED,
    "dismissed": ReviewStatus.WAITING,
}


def advance_review_progress(
    progress: ReviewProgress,
    events: Iterable[TimelineEvent],
    *,
    is_reviewer: Callable[[GitHubUser], bool],
) -> ReviewProgress:
    """Apply chronologically ordered timeline events to the claimed reviewer's progress.

    The timeline is refetched from its last page, so events may repeat. Everything up to the
    event that decided the current progress is skipped. When that event is missing, it is on
    an earlier page and all the given events are newer.
    """
    pending = list(events)
    for index, event in enumerate(pending):
        if event.event_id == progress.event_id:
            pending = pending[index + 1 :]
            break
    current = progress
    for event in pending:
        if event.kind == "review_dismissed":
            if event.review_id is not None and event.review_id == current.event_id:
                current = _decide(progress, ReviewStatus.WAITING, event)
        elif event.actor is None or not is_reviewer(event.actor):
            continue
        elif event.kind == "reviewed":
            outcome = _REVIEW_OUTCOMES.get(event.review_state or "")
            if outcome is not None:
                current = _decide(progress, outcome, event)
            elif event.review_state == "commented" and current.event_id is None:
                # Remembers that a later review request is a repeated one
                current = replace(current, event_id=event.event_id)
        elif event.kind == "review_requested" and not event.requested_by_bot and current.event_id is not None:
            current = _decide(progress, ReviewStatus.REREVIEW_REQUESTED, event)
    return current


def _decide(
    initial: ReviewProgress, status: ReviewStatus, event: TimelineEvent
) -> ReviewProgress:
    since = event.occurred_at
    if status is ReviewStatus.WAITING and initial.since is not None:
        # The reviewer cannot keep anyone waiting before claiming the ticket
        since = max(since, initial.since)
    return ReviewProgress(
        status, since, event.event_id, history_read=initial.history_read,
        silent_head_sha=initial.silent_head_sha,
    )
