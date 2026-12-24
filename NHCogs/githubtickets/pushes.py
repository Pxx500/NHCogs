from __future__ import annotations

from collections.abc import Iterable, Mapping
from enum import Enum, auto

from .github_app import TimelineEvent

_MERGE_PARENTS = 2


class Push(Enum):
    COMMITS = auto()
    BASE_MERGE = auto()
    # A base merge whose message lists the files that had conflicts
    CONFLICT_MERGE = auto()
    # The timeline does not connect the new head with the previous one
    UNLISTED = auto()


def classify_push(
    events: Iterable[TimelineEvent], *, head: str, previous_head: str
) -> Push:
    """Tell a push of new work from one that only merged the base branch.

    The PR timeline omits commits already on the base branch, so an unlisted parent of a
    merge comes from there. Merging any other branch lists that branch's own commits.
    """
    commits = {event.event_id: event for event in events if event.kind == "committed"}
    if head not in commits:
        return Push.UNLISTED
    known = _listed_ancestors(commits, previous_head)
    lists_conflicts = False
    connected = False
    visited: set[str] = set()
    pending = [head]
    while pending:
        sha = pending.pop()
        connected = connected or sha == previous_head
        commit = commits.get(sha)
        if sha in visited or sha in known or commit is None:
            continue
        visited.add(sha)
        if len(commit.parent_shas) < _MERGE_PARENTS:
            return Push.COMMITS
        lists_conflicts = lists_conflicts or commit.lists_conflicts
        pending.extend(commit.parent_shas)
    if not connected:
        return Push.UNLISTED
    return Push.CONFLICT_MERGE if lists_conflicts else Push.BASE_MERGE


def _listed_ancestors(commits: Mapping[str, TimelineEvent], head: str) -> set[str]:
    """Return the head and the commits that were already in the PR with it."""
    ancestors: set[str] = set()
    pending = [head]
    while pending:
        sha = pending.pop()
        if sha in ancestors:
            continue
        ancestors.add(sha)
        if sha in commits:
            pending.extend(commits[sha].parent_shas)
    return ancestors
