from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum

TICKET_LABEL = "Discord Ticket"


class RoutingMode(str, Enum):
    NONE = "none"
    AUTOMATIC = "automatic"
    DIRECT_WAIT = "direct_wait"
    DIRECT_AUTOMATIC = "direct_automatic"


class TicketState(str, Enum):
    CREATING = "creating"
    OPEN = "open"
    CLAIMED = "claimed"
    FINISHING = "finishing"


class NextAction(str, Enum):
    DIRECT_PING = "direct_ping"
    AUTOMATIC_PING = "automatic_ping"
    TARGET_TIMEOUT = "target_timeout"


class PresenceTier(str, Enum):
    ONLINE = "online"
    IDLE = "idle"
    DO_NOT_DISTURB = "do_not_disturb"
    OFFLINE = "offline"


class ExclusionReason(str, Enum):
    DECLINED = "declined"
    UNASSIGNED = "unassigned"
    TIMED_OUT = "timed_out"


class ReviewStatus(str, Enum):
    WAITING = "waiting"
    CHANGES_REQUESTED = "changes_requested"
    REREVIEW_REQUESTED = "rereview_requested"
    APPROVED = "approved"


class SkippedPingReason(str, Enum):
    UNKNOWN_USER = "unknown_user"
    PINGS_DISABLED = "pings_disabled"
    NO_ACCESS = "no_access"
    TICKET_CLAIMED = "ticket_claimed"
    TICKET_PINGS_DISABLED = "ticket_pings_disabled"
    ALREADY_PINGED = "already_pinged"
    DECLINED = "declined"
    UNASSIGNED = "unassigned"
    OPENED_TICKET = "opened_ticket"


class GitHubOutboxOperation(str, Enum):
    ADD_LABEL = "add_label"
    REMOVE_LABEL = "remove_label"
    REQUEST_TEAMS = "request_teams"
    ADD_ASSIGNEE = "add_assignee"
    REMOVE_ASSIGNEE = "remove_assignee"


class GitHubAccountAlreadyLinked(ValueError):
    pass


class GitHubAccountAlreadyVerified(ValueError):
    pass


class DuplicateTicketError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ReviewTeam:
    team_id: int
    guild_id: int
    slug: str
    name: str
    excluded: bool
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class TeamMember:
    guild_id: int
    team_id: int
    github_user_id: int
    github_login: str


@dataclass(frozen=True, slots=True)
class Profile:
    guild_id: int
    user_id: int
    github_user_id: int | None
    github_username: str | None
    automatic_pings: bool
    updated_at: datetime
    notify_pr_reviews: bool = True
    notify_pr_review_comments: bool = True
    notify_author_pushes: bool = True
    github_verified: bool = False


@dataclass(frozen=True, slots=True)
class SkippedPing:
    """A GitHub user named in a message instead of being pinged, and why."""

    github_login: str
    reason: SkippedPingReason


@dataclass(frozen=True, slots=True)
class CandidateHistory:
    user_id: int
    active_assignment_count: int
    last_ping_at: datetime | None
    was_pinged: bool
    declined: bool
    unassigned: bool
    timed_out: bool


@dataclass(frozen=True, slots=True)
class NewTicket:
    guild_id: int
    channel_id: int
    author_id: int | None
    pr_title: str
    pr_url: str
    team_display: str
    routing_mode: RoutingMode
    direct_target_id: int | None
    team_ids: tuple[int, ...]
    created_at: datetime
    repository_id: int = 0
    pr_number: int = 0
    repository_full_name: str = ""
    github_pr_id: int = 0
    github_author_id: int | None = None
    github_author_login: str | None = None
    queue_add_label: bool = False
    teams_to_request: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ReviewProgress:
    """Where the claimed reviewer's review stands and the GitHub event that decided it."""

    status: ReviewStatus = ReviewStatus.WAITING
    since: datetime | None = None
    event_id: str | None = None
    commits_pushed_at: datetime | None = None
    # A new claim has to read the whole timeline once to find the reviewer's earlier reviews
    history_read: bool = False
    rereview_ping_pending: bool = False
    # When a merge was found that may have resolved the conflicts, until GitHub confirms it
    conflict_merge_at: datetime | None = None

    def looks_like(self, other: ReviewProgress) -> bool:
        return (self.status, self.since, self.commits_pushed_at) == (
            other.status,
            other.since,
            other.commits_pushed_at,
        )


@dataclass(frozen=True, slots=True)
class Ticket:
    ticket_id: int
    guild_id: int
    channel_id: int
    message_id: int | None
    thread_id: int | None
    author_id: int | None
    pr_title: str
    pr_url: str
    team_display: str
    routing_mode: RoutingMode
    state: TicketState
    direct_target_id: int | None
    current_target_id: int | None
    assignee_id: int | None
    ping_count: int
    protection_until: datetime | None
    next_action: NextAction | None
    next_action_at: datetime | None
    pending_target_id: int | None
    pending_presence_tier: PresenceTier | None
    pending_ping_automatic: bool | None
    pending_response_deadline: datetime | None
    created_at: datetime
    # While claimed, this records when the assignment began, independent of metadata edits
    updated_at: datetime
    transition_version: int
    team_ids: tuple[int, ...]
    repository_id: int = 0
    pr_number: int = 0
    repository_full_name: str = ""
    github_pr_id: int = 0
    github_author_id: int | None = None
    github_author_login: str | None = None
    queue_add_label: bool = False
    teams_to_request: tuple[str, ...] = ()
    public_token: str = ""
    pending_ping_reserved_at: datetime | None = None
    github_direct_target_id: int | None = None
    automatic_ping_count: int = 0
    review_progress: ReviewProgress = ReviewProgress()
    has_conflicts: bool = False

    @property
    def status_since(self) -> datetime:
        return self.review_progress.since or self.created_at


@dataclass(frozen=True, slots=True)
class TicketExclusion:
    ticket_id: int
    user_id: int
    reason: ExclusionReason
    created_at: datetime


@dataclass(frozen=True, slots=True)
class TicketPing:
    ticket_id: int
    sequence_number: int
    target_user_id: int
    presence_tier: PresenceTier | None
    automatic: bool
    sent_at: datetime
    response_deadline: datetime


@dataclass(frozen=True, slots=True)
class PingReservation:
    ticket_id: int
    target_user_id: int
    presence_tier: PresenceTier | None
    automatic: bool
    reserved_at: datetime
    response_deadline: datetime


@dataclass(frozen=True, slots=True)
class GitHubOutboxItem:
    outbox_id: int
    guild_id: int
    repository_id: int
    pr_number: int
    repository_full_name: str
    operation: GitHubOutboxOperation
    payload: str
    attempts: int
    next_attempt_at: datetime
    created_at: datetime
    updated_at: datetime
    status: str = "pending"


@dataclass(frozen=True, slots=True)
class PullRequestSyncState:
    guild_id: int
    repository_id: int
    pr_number: int
    pr_etag: str | None
    timeline_etag: str | None
    last_timeline_at: datetime | None
    last_event_ids: tuple[str, ...]
    updated_at: datetime
    timeline_page: int = 1
    observed_assignee_ids: tuple[int, ...] = ()
    last_head_sha: str | None = None
    notified_review_ids: tuple[str, ...] = ()
    initial_reviews_checked: bool = False
    requested_reviewers: tuple[tuple[int, str], ...] = ()
