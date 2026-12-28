from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from NHCogs.messages import message as catalog_text

from .models import AssignedReviewer, RequestedReviewer, ReviewProgress, ReviewStatus, SkippedPing

DISCORD_MESSAGE_LIMIT = 2_000
DISCORD_EMBED_AUTHOR_LIMIT = 256
DISCORD_EMBED_DESCRIPTION_LIMIT = 4_096
MAX_PR_TITLE_LENGTH = 256
MAX_PR_URL_LENGTH = 1_024
MAX_GITHUB_USERNAME_LENGTH = 100
TICKET_OPEN_COLOR = 0xF0B232
TICKET_WAITING_COLOR = 0x5865F2
TICKET_CHANGES_REQUESTED_COLOR = 0xF23F43
TICKET_APPROVED_COLOR = 0x23A55A
_ELLIPSIS = "..."
_PR_URL_REF_PATTERN = re.compile(
    r"https://github\.com/([a-z0-9_.-]+)/([a-z0-9_.-]+)/pull/([1-9][0-9]{0,17})(?:/|\?|#|$)",
    re.ASCII | re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class TicketEmbed:
    author_name: str | None
    title: str
    url: str
    description: str
    color: int


@dataclass(frozen=True, slots=True)
class TicketStatus:
    text: str
    color: int


NEW_TICKET_COMMAND = "newticket"
NEW_TICKET_COMMAND_DESCRIPTION = catalog_text("githubtickets.ui.new_ticket_command_description")
MY_TICKETS_COMMAND = "mytickets"
MY_TICKETS_COMMAND_DESCRIPTION = catalog_text(
    "githubtickets.ui.my_tickets_command_description"
)
DEVELOPER_PROFILE_SLASH_COMMAND = "developerprofile"
DEVELOPER_PROFILE_SLASH_DESCRIPTION = catalog_text(
    "githubtickets.ui.developer_profile_slash_description"
)
# Discord uses the context-menu name to look up the registered command
DEVELOPER_PROFILE_COMMAND = "Developer Profile"
DASHBOARD_TITLE = catalog_text("githubtickets.send_group_overview.github_tickets")
NEW_TICKET = catalog_text("githubtickets.ui.new_ticket")
LINK_GITHUB = catalog_text("githubtickets.ui.link_github")
LINK_WITHOUT_VERIFICATION = catalog_text(
    "githubtickets.ui.link_without_verification"
)
VERIFY_GITHUB = catalog_text("githubtickets.ui.verify_github")
CHANGE_GITHUB = catalog_text("githubtickets.ui.change_github")
PING_SETTINGS = catalog_text("githubtickets.ui.ping_settings")
BROWSE_TEAMS = catalog_text("githubtickets.ui.browse_teams")
FIND_BY_GITHUB_USERNAME = catalog_text("githubtickets.ui.find_by_github_username")
CLEAR_PROFILE = catalog_text("githubtickets.ui.clear_profile")
GITHUB_USERNAME = catalog_text("githubtickets.ui.github_username")
ENTER_GITHUB_USERNAME = catalog_text("githubtickets.ui.enter_github_username")
REVIEW_TEAMS = catalog_text("githubtickets.ui.review_teams")
REVIEW_TEAMS_DESCRIPTION = catalog_text("githubtickets.ui.review_teams_description")
PING_PREFERENCES = catalog_text("githubtickets.ui.ping_preferences")
PING_PREFERENCES_DESCRIPTION = catalog_text("githubtickets.ui.ping_preferences_description")
PING_PREFERENCES_PLACEHOLDER = catalog_text("githubtickets.ui.ping_preferences_placeholder")
AUTOMATIC_REVIEW_PINGS = catalog_text("githubtickets.ui.automatic_review_pings")
AUTOMATIC_REVIEW_PINGS_DESCRIPTION = catalog_text(
    "githubtickets.ui.automatic_review_pings_description"
)
PR_REVIEWS_PINGS = catalog_text("githubtickets.ui.pr_reviews")
PR_REVIEWS_PINGS_DESCRIPTION = catalog_text("githubtickets.ui.pr_reviews_description")
PR_REVIEW_COMMENTS_PINGS = catalog_text("githubtickets.ui.pr_review_comments")
PR_REVIEW_COMMENTS_PINGS_DESCRIPTION = catalog_text(
    "githubtickets.ui.pr_review_comments_description"
)
AUTHOR_PUSHES_PINGS = catalog_text("githubtickets.ui.author_pushes")
AUTHOR_PUSHES_PINGS_DESCRIPTION = catalog_text("githubtickets.ui.author_pushes_description")
ARE_YOU_SURE = catalog_text("githubtickets.ui.are_you_sure")
NO_PROFILE = catalog_text("githubtickets.ui.no_profile")
SELECT_A_TEAM = catalog_text("githubtickets.ui.select_a_team")
NO_USERS_FOUND = catalog_text("githubtickets.ui.no_users_found")
NO_TEAMS_SYNCED = catalog_text("githubtickets.ui.no_teams_synced")
PREVIOUS = catalog_text("githubtickets.ui.previous")
NEXT = catalog_text("githubtickets.ui.next")
BACK = catalog_text("githubtickets.ui.back")
PR_LINK = catalog_text("githubtickets.ui.pr_link")
ENTER_PR_LINK = catalog_text("githubtickets.ui.enter_pr_link")
SELECT_TEAMS = catalog_text("githubtickets.ui.select_teams")
PING_BEHAVIOR = catalog_text("githubtickets.ui.ping_behavior")
SELECT_PING_BEHAVIOR = catalog_text("githubtickets.ui.select_ping_behavior")
DIRECT_REVIEWER = catalog_text("githubtickets.ui.direct_reviewer")
DIRECT_REVIEWER_DESCRIPTION = catalog_text("githubtickets.ui.direct_reviewer_description")
SELECT_A_REVIEWER = catalog_text("githubtickets.ui.select_a_reviewer")
NO_PING = catalog_text("githubtickets.ui.no_ping")
AUTOMATIC = catalog_text("githubtickets.ui.automatic")
DIRECT_THEN_WAIT = catalog_text("githubtickets.ui.direct_then_wait")
DIRECT_THEN_AUTOMATIC = catalog_text("githubtickets.ui.direct_then_automatic")
ASSIGN = catalog_text("githubtickets.ui.assign")
DECLINE = catalog_text("githubtickets.ui.decline")
UNASSIGN = catalog_text("githubtickets.ui.unassign")
TICKET_CHANNEL_NOT_CONFIGURED = catalog_text(
    "githubtickets.channel.ticket_channel_is_not_configured"
)
CANNOT_USE_ACTION = catalog_text("githubtickets.ui.cannot_use_action")
TICKET_NOT_ACTIVE = catalog_text("githubtickets.ui.ticket_not_active")
SELECT_REVIEWER = catalog_text("githubtickets.ui.select_reviewer")
MORE_REVIEWERS = catalog_text("githubtickets.ui.more_reviewers")
AUTOMATIC_REQUIRES_TEAM = catalog_text("githubtickets.ui.automatic_requires_team")
DIRECT_REQUIRES_REVIEWER = catalog_text("githubtickets.ui.direct_requires_reviewer")
SELF_REVIEW_DENIED = catalog_text("githubtickets.ui.self_review_denied")
TEAM_NO_LONGER_EXISTS = catalog_text("githubtickets.ui.team_no_longer_exists")
COULD_NOT_CREATE_TICKET = catalog_text("githubtickets.ui.could_not_create_ticket")
COULD_NOT_COMPLETE_ACTION = catalog_text("githubtickets.ui.could_not_complete_action")
GITHUB_NOT_CONFIGURED = catalog_text("githubtickets.ui.github_not_configured")
GITHUB_ACCOUNT_ALREADY_LINKED = catalog_text(
    "githubtickets.ui.github_account_already_linked"
)
UNKNOWN_AUTHOR = catalog_text("githubtickets.ticket_embed.unknown_author")
TICKET_CHANNEL_CLEARED = catalog_text("githubtickets.ui.ticket_channel_cleared")
TICKET_CHANNEL_MUST_BE_TEXT = catalog_text("githubtickets.ui.ticket_channel_must_be_text")
ROLE_ALREADY_CONFIGURED = catalog_text("githubtickets.ui.role_already_configured")
ROLE_NOT_CONFIGURED = catalog_text("githubtickets.ui.role_not_configured")
MAXIMUM_PINGS_NEGATIVE = catalog_text("githubtickets.ui.maximum_pings_negative")
INVALID_DURATION = catalog_text("githubtickets.ui.invalid_duration")
DURATION_NEGATIVE = catalog_text("githubtickets.ui.duration_negative")
INVALID_USER_ID = catalog_text("githubtickets.ui.invalid_user_id")


_MARKDOWN_ESCAPE_TABLE = str.maketrans(
    {
        "\\": "\\\\",
        "[": "\\[",
        "]": "\\]",
        "*": "\\*",
        "_": "\\_",
        "`": "\\`",
        "~": "\\~",
        "|": "\\|",
    }
)


def _single_line(text: str) -> str:
    return " ".join(text.split())


def _parse_pr_url_ref(pr_url: str) -> tuple[str | None, int]:
    match = _PR_URL_REF_PATTERN.match(pr_url.strip())
    if match is None:
        return None, 0
    return match.group(2), int(match.group(3))


def repository_short_name(
    repository_full_name: str = "", pr_url: str = ""
) -> str | None:
    cleaned = _single_line(repository_full_name)
    if cleaned:
        short = cleaned.rsplit("/", 1)[-1].strip()
        if short:
            return short
    repo, _ = _parse_pr_url_ref(pr_url)
    return repo


def _truncate_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= len(_ELLIPSIS):
        return _ELLIPSIS[:limit]
    return text[: limit - len(_ELLIPSIS)].rstrip(" ,·") + _ELLIPSIS


def _truncate_escaped_markdown(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    if limit <= len(_ELLIPSIS):
        return _ELLIPSIS[:limit]
    prefix = text[: limit - len(_ELLIPSIS)]
    # Escaped markdown pairs backslashes; an odd trailing run splits an escape sequence
    trailing_backslashes = len(prefix) - len(prefix.rstrip("\\"))
    if trailing_backslashes % 2 == 1:
        prefix = prefix[:-1]
    return prefix + _ELLIPSIS


def _escape_link_title(title: str) -> str:
    return _single_line(title).translate(_MARKDOWN_ESCAPE_TABLE)


def _linked_title(title: str, url: str) -> str:
    return catalog_text(
        "githubtickets.linked_title", title=_escape_link_title(title), url=url
    )


def _ticket_author_name(repo_ref: str | None, teams_text: str) -> str | None:
    if not repo_ref:
        return _truncate_text(teams_text, DISCORD_EMBED_AUTHOR_LIMIT) if teams_text else None
    if not teams_text:
        return _truncate_text(repo_ref, DISCORD_EMBED_AUTHOR_LIMIT)
    full = catalog_text(
        "githubtickets.ticket_embed.author_repo_teams",
        repo_ref=repo_ref,
        teams=teams_text,
    )
    if len(full) <= DISCORD_EMBED_AUTHOR_LIMIT:
        return full
    if len(repo_ref) >= DISCORD_EMBED_AUTHOR_LIMIT:
        return _truncate_text(repo_ref, DISCORD_EMBED_AUTHOR_LIMIT)
    wrapper_len = len(
        catalog_text(
            "githubtickets.ticket_embed.author_repo_teams",
            repo_ref=repo_ref,
            teams="",
        )
    )
    available = DISCORD_EMBED_AUTHOR_LIMIT - wrapper_len
    trimmed_teams = (
        teams_text[: available - len(_ELLIPSIS)].rstrip(" ,")
        if available > len(_ELLIPSIS)
        else ""
    )
    if trimmed_teams:
        return catalog_text(
            "githubtickets.ticket_embed.author_repo_teams",
            repo_ref=repo_ref,
            teams=f"{trimmed_teams}{_ELLIPSIS}",
        )
    return repo_ref


def _relative_time(moment: datetime) -> str:
    return f"<t:{int(moment.timestamp())}:R>"


_CLAIMED_STATUS_PRESENTATION = {
    ReviewStatus.WAITING: ("githubtickets.ticket_status.waiting", TICKET_WAITING_COLOR),
    ReviewStatus.CHANGES_REQUESTED: (
        "githubtickets.ticket_status.changes_requested",
        TICKET_CHANGES_REQUESTED_COLOR,
    ),
    ReviewStatus.REREVIEW_REQUESTED: (
        "githubtickets.ticket_status.rereview_requested",
        TICKET_WAITING_COLOR,
    ),
    ReviewStatus.APPROVED: ("githubtickets.ticket_status.approved", TICKET_APPROVED_COLOR),
}


def ticket_status(
    *,
    author_mention: str,
    reviewer_mention: str | None,
    progress: ReviewProgress,
    since: datetime,
    has_conflicts: bool = False,
) -> TicketStatus:
    key, color = (
        _CLAIMED_STATUS_PRESENTATION[progress.status]
        if reviewer_mention is not None
        else ("githubtickets.ticket_status.needs_reviewer", TICKET_OPEN_COLOR)
    )
    text = catalog_text(
        key,
        author_mention=author_mention,
        reviewer_mention=reviewer_mention,
        since=_relative_time(since),
    )
    if progress.commits_pushed_at is not None:
        text = catalog_text(
            "githubtickets.ticket_status.with_new_commits",
            status=text,
            pushed=_relative_time(progress.commits_pushed_at),
        )
    if has_conflicts:
        text = catalog_text("githubtickets.ticket_status.with_conflicts", status=text)
    return TicketStatus(text, color)


def requested_status(since: datetime, *, has_conflicts: bool) -> TicketStatus:
    text = catalog_text("githubtickets.ticket_status.request", since=_relative_time(since))
    if has_conflicts:
        text = catalog_text("githubtickets.ticket_status.with_conflicts", status=text)
    return TicketStatus(text, TICKET_OPEN_COLOR)


def my_tickets_entry(
    *,
    title: str,
    url: str,
    repository_full_name: str,
    pr_number: int,
    status: TicketStatus,
    ticket_url: str | None,
) -> str:
    link_title = catalog_text(
        "githubtickets.my_tickets.entry_title",
        repo=repository_short_name(repository_full_name, url) or repository_full_name,
        pr_number=pr_number,
        title=_truncate_text(_single_line(title), MAX_PR_TITLE_LENGTH),
    )
    if ticket_url is None:
        details = status.text
    else:
        details = catalog_text(
            "githubtickets.my_tickets.entry_details",
            status=status.text,
            ticket_url=ticket_url,
        )
    return f"{_linked_title(link_title, url)}\n{details}"


def my_tickets_pages(
    *,
    waiting_for_you: Sequence[str],
    waiting_for_others: Sequence[str],
    open_in_your_teams: Sequence[str],
) -> tuple[str, ...]:
    """Render embed descriptions, repeating a section heading when it spans pages."""
    pages: list[str] = []
    page = ""
    for key, entries in (
        ("githubtickets.my_tickets.waiting_for_you", waiting_for_you),
        ("githubtickets.my_tickets.waiting_for_others", waiting_for_others),
        ("githubtickets.my_tickets.open_in_your_teams", open_in_your_teams),
    ):
        heading = catalog_text(key, count=len(entries))
        for index, entry in enumerate(entries):
            block = entry if index else f"{heading}\n{entry}"
            separator = "\n" if index else "\n\n"
            if not page:
                page = block
            elif len(page) + len(separator) + len(block) > DISCORD_EMBED_DESCRIPTION_LIMIT:
                pages.append(page)
                page = f"{heading}\n{entry}"
            else:
                page += separator + block
    if page:
        pages.append(page)
    return tuple(pages) or (catalog_text("githubtickets.my_tickets.empty"),)


def _reviewer_line(person: AssignedReviewer | RequestedReviewer) -> str:
    name = f"<@{person.user_id}>"
    login = _single_line((person.github_username or "").replace("`", "")).replace("@", "@\u200b")
    if login:
        name = catalog_text("githubtickets.ticket_embed.reviewer_github", mention=name, login=login)
    if isinstance(person, RequestedReviewer):
        return catalog_text(
            "githubtickets.ticket_embed.request", reviewer=name, since=_relative_time(person.requested_at)
        )
    progress = person.progress
    line = catalog_text(
        f"githubtickets.ticket_embed.{progress.status.value}",
        reviewer=name,
        since=_relative_time(progress.since or person.assigned_at),
    )
    if progress.commits_pushed_at:
        line = catalog_text(
            "githubtickets.ticket_status.with_new_commits",
            status=line, pushed=_relative_time(progress.commits_pushed_at),
        )
    return line


def _reviewer_group(
    heading: str, people: Sequence[AssignedReviewer | RequestedReviewer], budget: int
) -> str:
    lines = [heading]
    used = len(heading)
    for index, person in enumerate(people):
        line = _reviewer_line(person)
        remaining = len(people) - index
        reserve = (
            len(catalog_text("githubtickets.ticket_embed.more", count=remaining - 1)) + 1
            if remaining > 1 else 0
        )
        if used + len(line) + 1 + reserve > budget:
            lines.append(catalog_text("githubtickets.ticket_embed.more", count=remaining))
            break
        lines.append(line)
        used += len(line) + 1
    return "\n".join(lines)


def ticket_embed(
    *,
    title: str,
    url: str,
    author_mention: str,
    repository_full_name: str = "",
    pr_number: int = 0,
    teams: Sequence[str] = (),
    assigned: Sequence[AssignedReviewer] = (),
    review_requests: Sequence[RequestedReviewer] = (),
    has_conflicts: bool = False,
    status: TicketStatus,
) -> TicketEmbed:
    repo = repository_short_name(repository_full_name, url)
    number = pr_number if pr_number > 0 else _parse_pr_url_ref(url)[1]
    if repo and number > 0:
        repo_ref: str | None = catalog_text(
            "githubtickets.ticket_embed.author_repo_pr",
            repo=repo,
            pr_number=number,
        )
    else:
        repo_ref = repo
    cleaned_teams = [cleaned for team in teams if (cleaned := _single_line(team))]
    teams_text = ", ".join(cleaned_teams)
    author_name = _ticket_author_name(repo_ref, teams_text)
    safe_title = _truncate_escaped_markdown(
        _escape_link_title(title), MAX_PR_TITLE_LENGTH
    )
    description = catalog_text("githubtickets.ticket_embed.description_open", author_mention=author_mention)
    if not assigned:
        description += f"\n{status.text}"
    if has_conflicts:
        description += "\n" + catalog_text("githubtickets.ticket_embed.conflicts")
    if assigned:
        budget = DISCORD_EMBED_DESCRIPTION_LIMIT - len(description) - 2
        if review_requests:
            # Always leave room for the first request and a remaining count
            budget -= len(catalog_text("githubtickets.ticket_embed.requested")) + 3
            budget -= len(_reviewer_line(review_requests[0]))
            if len(review_requests) > 1:
                budget -= len(catalog_text(
                    "githubtickets.ticket_embed.more", count=len(review_requests) - 1
                )) + 1
        description += "\n\n" + _reviewer_group(
            catalog_text("githubtickets.ticket_embed.assigned"), assigned, budget
        )
    if review_requests:
        description += "\n\n" + _reviewer_group(
            catalog_text("githubtickets.ticket_embed.requested"), review_requests,
            DISCORD_EMBED_DESCRIPTION_LIMIT - len(description) - 2,
        )
    return TicketEmbed(
        author_name=author_name,
        title=safe_title,
        url=url,
        description=description,
        color=status.color,
    )


def direct_review_notification(target_mention: str) -> str:
    return catalog_text(
        "githubtickets.direct_review_notification.was_directly_requested_for_review",
        target_mention=target_mention,
    )


def pr_assigned_notification(target: int | SkippedPing) -> str:
    return _activity_notification("pr_assigned", target)


def automatic_review_notification(target_mention: str) -> str:
    return catalog_text(
        "githubtickets.automatic_review_notification.was_automatically_selected_for_review",
        target_mention=target_mention,
    )


def _safe_login(login: str) -> str:
    return _escape_link_title(login).replace("@", "@\u200b")


ActivityGroup = tuple[int, ...] | tuple[SkippedPing, ...]
ActivityTarget = int | SkippedPing | ActivityGroup


def bounded_activity_notification(
    recipients: ActivityGroup, render: Callable[[ActivityGroup], str]
) -> tuple[tuple[int, ...], str]:
    """Fit whole recipients and the omission count in one Discord message."""
    # Discord accepts at most 100 IDs in allowed_mentions.users.
    limit = min(100, len(recipients)) if isinstance(recipients[0], int) else len(recipients)
    content = render(recipients[:limit])
    if limit < len(recipients) or len(content) > DISCORD_MESSAGE_LIMIT:
        def shortened(count: int) -> str:
            return catalog_text(
                "githubtickets.activity.more", message=render(recipients[:count]),
                count=len(recipients) - count,
            )

        limit = bisect_right(
            range(1, limit + 1), DISCORD_MESSAGE_LIMIT, key=lambda count: len(shortened(count))
        )
        content = shortened(limit)
    return tuple(uid for uid in recipients[:limit] if isinstance(uid, int)), content


def _activity_notification(event: str, target: ActivityTarget, **values: object) -> str:
    recipients = target if isinstance(target, tuple) else (target,)
    mentions = " ".join(f"<@{uid}>" for uid in recipients if isinstance(uid, int))
    if mentions:
        return catalog_text(f"githubtickets.activity.{event}", target_mention=mentions, **values)
    reasons = [
        catalog_text(f"githubtickets.skipped_ping.{item.reason.value}", login=_safe_login(item.github_login))
        for item in recipients if isinstance(item, SkippedPing)
    ]
    return catalog_text(
        f"githubtickets.activity_without_ping.{event}", recipient=", ".join(reasons), **values
    )


def pr_review_activity_notification(
    target: int | SkippedPing,
    *,
    reviewer_login: str,
    review_state: str,
    url: str,
) -> str:
    event = {
        "approved": "pr_approved",
        "changes_requested": "pr_changes_requested",
        "commented": "pr_review_commented",
    }[review_state]
    return _activity_notification(
        event, target, reviewer=_safe_login(reviewer_login), url=url
    )


def pr_review_request_notification(skipped: SkippedPing) -> str:
    return _activity_notification("pr_review_requested", skipped)


def pr_rereview_activity_notification(target: int | SkippedPing, *, url: str) -> str:
    return _activity_notification("pr_rereview_requested", target, url=url)


def pr_conflicts_resolved_notification(target: ActivityTarget, *, url: str) -> str:
    return _activity_notification("pr_conflicts_resolved", target, url=url)


def pr_push_activity_notification(
    target: ActivityTarget,
    *,
    url: str,
    force_pushed: bool = False,
) -> str:
    return _activity_notification(
        "pr_force_pushed" if force_pushed else "pr_commits_pushed", target, url=url
    )


def developer_profile(
    *,
    mention: str,
    has_profile: bool,
    github_username: str | None = None,
    github_verified: bool = True,
    teams: Sequence[str] = (),
) -> str:
    if not has_profile:
        return NO_PROFILE
    first_line = mention
    if github_username:
        display_username = (
            github_username
            if github_verified
            else catalog_text(
                "githubtickets.developer_profile.unverified",
                github_username=github_username,
            )
        )
        first_line = catalog_text(
            "githubtickets.developer_profile",
            first_line=first_line,
            github_username=display_username,
        )
    if not teams:
        return first_line
    return catalog_text(
        "githubtickets.developer_profile_first_line_teams",
        first_line=first_line,
        teams=", ".join(teams),
    )


def linked_github_username(github_username: str, *, verified: bool) -> str:
    if verified:
        return github_username
    return catalog_text(
        "githubtickets.developer_profile.unverified", github_username=github_username
    )


def profile_dashboard_summary(
    *,
    has_profile: bool,
    github_username: str | None = None,
    github_verified: bool = False,
    teams: Sequence[str] = (),
    automatic_pings: bool = True,
    notify_pr_reviews: bool = True,
    notify_pr_review_comments: bool = True,
    notify_author_pushes: bool = True,
    guild_name: str | None = None,
    max_length: int = DISCORD_MESSAGE_LIMIT,
) -> str:
    safe_guild_name = (
        " ".join(guild_name.splitlines()).strip().replace("@", "@\u200b")
        if guild_name
        else ""
    )
    header = (
        catalog_text(
            "githubtickets.dashboard.header_with_guild",
            guild_name=safe_guild_name,
        )
        if safe_guild_name
        else catalog_text("githubtickets.ui.developer_profile")
    )
    if has_profile and github_username:
        safe_username = (
            " ".join(github_username.splitlines())
            .strip()
            .replace("`", "")
            .replace("@", "@\u200b")
        )
        github_key = (
            "githubtickets.dashboard.github_verified"
            if github_verified
            else "githubtickets.dashboard.github_unverified"
        )
        github_line = catalog_text(github_key, github_username=safe_username)
    else:
        github_line = catalog_text("githubtickets.dashboard.github_not_linked")

    enabled_pings = [
        label
        for enabled, label in (
            (automatic_pings, AUTOMATIC_REVIEW_PINGS),
            (notify_pr_reviews, PR_REVIEWS_PINGS),
            (notify_pr_review_comments, PR_REVIEW_COMMENTS_PINGS),
            (notify_author_pushes, AUTHOR_PUSHES_PINGS),
        )
        if enabled
    ]
    pings_text = (
        ", ".join(enabled_pings)
        if enabled_pings
        else catalog_text("githubtickets.dashboard.pings_none")
    )
    pings_line = catalog_text("githubtickets.dashboard.pings", pings=pings_text)

    if has_profile and teams:
        full_teams = ", ".join(teams)
        teams_line = catalog_text("githubtickets.dashboard.teams", teams=full_teams)
        fixed_len = len(header) + len(github_line) + len(pings_line) + 3
        max_teams_line = max_length - fixed_len
        if len(teams_line) > max_teams_line:
            wrapper_len = len(catalog_text("githubtickets.dashboard.teams", teams=""))
            available = max(0, max_teams_line - wrapper_len)
            ellipsis = "..."
            if available <= len(ellipsis):
                trimmed = ellipsis[:available]
            else:
                trimmed = full_teams[: available - len(ellipsis)].rstrip(" ,") + ellipsis
            teams_line = catalog_text("githubtickets.dashboard.teams", teams=trimmed)
    else:
        teams_line = catalog_text(
            "githubtickets.dashboard.teams",
            teams=catalog_text("githubtickets.dashboard.teams_none"),
        )
    return "\n".join((header, github_line, teams_line, pings_line))


def message_chunks(
    content: str,
    *,
    limit: int = DISCORD_MESSAGE_LIMIT,
) -> tuple[str, ...]:
    if not content:
        return (content,)
    chunks: list[str] = []
    remaining = content
    separators = (("\n", 1), (", ", 2), (" ", 1))
    while len(remaining) > limit:
        cut = 0
        for separator, width in separators:
            position = remaining.rfind(separator, 0, limit + 1)
            if position > 0:
                cut = position + width
                break
        if cut == 0:
            cut = limit
        chunks.append(remaining[:cut])
        remaining = remaining[cut:]
    if remaining:
        chunks.append(remaining)
    return tuple(chunks)


def ping_summary(*, total: int, enabled: int) -> str:
    disabled = total - enabled
    enabled_percent = enabled / total * 100 if total else 0.0
    disabled_percent = disabled / total * 100 if total else 0.0
    return catalog_text(
        "githubtickets.ping_summary.automatic_ping_preferences_total_developer_profiles_enabled",
        total=total,
        enabled=enabled,
        enabled_percent=enabled_percent,
        disabled=disabled,
        disabled_percent=disabled_percent,
    )


def _report_pages(heading: str, users: Sequence[str]) -> tuple[str, ...]:
    page_counter_space = 50
    chunks = message_chunks(
        "\n".join(users) if users else NO_USERS_FOUND,
        limit=DISCORD_MESSAGE_LIMIT - len(heading) - page_counter_space,
    )
    if len(chunks) == 1:
        return (
            catalog_text(
                "githubtickets.ping_profile_pages",
                heading=heading,
                content=chunks[0].rstrip(),
            ),
        )
    return tuple(
        catalog_text(
            "githubtickets.ping_profile_pages.page_of",
            heading=heading,
            content=chunk.rstrip(),
            index=index,
            page_count=len(chunks),
        )
        for index, chunk in enumerate(chunks, start=1)
    )


def ping_profile_pages(*, enabled: bool, users: Sequence[str]) -> tuple[str, ...]:
    status = (
        catalog_text("githubtickets.ping_profile_pages.enabled")
        if enabled
        else catalog_text("githubtickets.ping_profile_pages.disabled")
    )
    heading = catalog_text(
        "githubtickets.ping_profile_pages.automatic_pings",
        status=status,
        user_count=len(users),
    )
    return _report_pages(heading, users)


def github_verification_summary(
    *,
    total: int,
    verified: int,
    unverified_linked: int = 0,
) -> str:
    unverified = total - verified
    not_linked = max(0, unverified - unverified_linked)
    verified_percent = verified / total * 100 if total else 0.0
    unverified_percent = unverified / total * 100 if total else 0.0
    return catalog_text(
        "githubtickets.github_verification_summary",
        total=total,
        verified=verified,
        verified_percent=verified_percent,
        unverified=unverified,
        unverified_percent=unverified_percent,
        unverified_linked=unverified_linked,
        not_linked=not_linked,
    )


def github_verification_pages(
    *, verified: bool, users: Sequence[str]
) -> tuple[str, ...]:
    heading_key = (
        "githubtickets.github_verification_pages.verified"
        if verified
        else "githubtickets.github_verification_pages.unverified"
    )
    heading = catalog_text(heading_key, user_count=len(users))
    return _report_pages(heading, users)


def team_page(
    *,
    team: str,
    users: Sequence[str],
    page: int,
    page_count: int,
) -> str:
    lines = [team]
    if users:
        lines.extend(users)
        if page_count > 1:
            lines.append(
                catalog_text(
                    "githubtickets.team_page.page_of", page=page, page_count=page_count
                )
            )
    else:
        lines.append(NO_USERS_FOUND)
    return "\n".join(lines)


def thread_name(
    title: str,
    *,
    repository_full_name: str = "",
    pr_url: str = "",
) -> str:
    clean_title = _single_line(title)
    repo = repository_short_name(repository_full_name, pr_url)
    if repo:
        return f"[{repo}] {clean_title}"[:100]
    return clean_title[:100]


def duration_text(seconds: int) -> str:
    if seconds and seconds % 3600 == 0:
        value = seconds // 3600
        unit = (
            catalog_text("githubtickets.duration_text.hour")
            if value == 1
            else catalog_text("githubtickets.duration_text.hours")
        )
    elif seconds and seconds % 60 == 0:
        value = seconds // 60
        unit = (
            catalog_text("githubtickets.duration_text.minute")
            if value == 1
            else catalog_text("githubtickets.duration_text.minutes")
        )
    else:
        value = seconds
        unit = (
            catalog_text("githubtickets.duration_text.second")
            if value == 1
            else catalog_text("githubtickets.duration_text.seconds")
        )
    return catalog_text("githubtickets.duration_text", value=value, unit=unit)


def org_invite_notification(
    *,
    user_id: int,
    github_login: str,
    ping_mention: str | None = None,
) -> str:
    github_link = _linked_title(github_login, f"https://github.com/{github_login}")
    if ping_mention:
        return catalog_text(
            "githubtickets.invite.notification_with_ping",
            ping_mention=ping_mention,
            user_id=user_id,
            github_link=github_link,
        )
    return catalog_text(
        "githubtickets.invite.notification",
        user_id=user_id,
        github_link=github_link,
    )


def configuration_overview(
    *,
    github_organization: str | None,
    parent_team_slug: str,
    ticket_channel: str | None,
    invite_channel: str | None = None,
    invite_ping: str | None = None,
    participant_roles: Sequence[str],
    onboarding_dm: bool = False,
    teams: Sequence[str],
    excluded_teams: Sequence[str] = (),
    max_pings: int,
    protection_seconds: int,
    volunteer_seconds: int,
    online_response_seconds: int,
    idle_response_seconds: int,
    dnd_response_seconds: int,
    offline_response_seconds: int,
    direct_response_seconds: int,
) -> str:
    github_status = (
        catalog_text(
            "githubtickets.configuration_overview.github_app_connected",
            organization=github_organization,
        )
        if github_organization
        else catalog_text(
            "githubtickets.configuration_overview.github_app_not_configured"
        )
    )
    channel = ticket_channel or catalog_text("githubtickets.configuration_overview.not_set")
    invite = invite_channel or catalog_text("githubtickets.configuration_overview.not_set")
    invite_ping_text = invite_ping or catalog_text(
        "githubtickets.configuration_overview.none"
    )
    roles = (
        ", ".join(participant_roles)
        if participant_roles
        else catalog_text("githubtickets.configuration_overview.none")
    )
    onboarding_status = (
        catalog_text("githubtickets.configuration_overview.onboarding_dm_enabled")
        if onboarding_dm
        else catalog_text("githubtickets.configuration_overview.onboarding_dm_disabled")
    )
    team_text = (
        ", ".join(teams)
        if teams
        else catalog_text("githubtickets.configuration_overview.none")
    )
    lines = [
        catalog_text("githubtickets.configuration_overview.github_app", status=github_status),
        catalog_text(
            "githubtickets.configuration_overview.parent_team", parent_team=parent_team_slug
        ),
        catalog_text("githubtickets.configuration_overview.ticket_channel", channel=channel),
        catalog_text(
            "githubtickets.configuration_overview.invite_channel", invite_channel=invite
        ),
        catalog_text(
            "githubtickets.configuration_overview.invite_ping",
            invite_ping=invite_ping_text,
        ),
        catalog_text("githubtickets.configuration_overview.participant_roles", roles=roles),
        catalog_text(
            "githubtickets.configuration_overview.onboarding_dm",
            status=onboarding_status,
        ),
        catalog_text(
            "githubtickets.configuration_overview.review_teams", team_text=team_text
        ),
    ]
    if excluded_teams:
        lines.append(
            catalog_text(
                "githubtickets.configuration_overview.excluded_teams",
                excluded_teams=", ".join(excluded_teams),
            )
        )
    lines.extend(
        (
            catalog_text(
                "githubtickets.configuration_overview.maximum_pings", max_pings=max_pings
            ),
            catalog_text(
                "githubtickets.configuration_overview.protection_period",
                protection_duration=duration_text(protection_seconds),
            ),
            catalog_text(
                "githubtickets.configuration_overview.initial_volunteer_window",
                volunteer_duration=duration_text(volunteer_seconds),
            ),
            catalog_text(
                "githubtickets.configuration_overview.online_response_time",
                online_response_duration=duration_text(online_response_seconds),
            ),
            catalog_text(
                "githubtickets.configuration_overview.idle_response_time",
                idle_response_duration=duration_text(idle_response_seconds),
            ),
            catalog_text(
                "githubtickets.configuration_overview.do_not_disturb_response_time",
                dnd_response_duration=duration_text(dnd_response_seconds),
            ),
            catalog_text(
                "githubtickets.configuration_overview.offline_response_time",
                offline_response_duration=duration_text(offline_response_seconds),
            ),
            catalog_text(
                "githubtickets.configuration_overview.direct_response_time",
                direct_response_duration=duration_text(direct_response_seconds),
            ),
        )
    )
    return "\n".join(lines)


def ticket_channel_set(channel_mention: str) -> str:
    return catalog_text(
        "githubtickets.ticket_channel_set.ticket_channel_set_to",
        channel_mention=channel_mention,
    )


def participant_role_added(role_mention: str) -> str:
    return catalog_text(
        "githubtickets.participant_role_added.participant_role_added",
        role_mention=role_mention,
    )


def participant_role_removed(role_mention: str) -> str:
    return catalog_text(
        "githubtickets.participant_role_removed.participant_role_removed",
        role_mention=role_mention,
    )


def maximum_pings_set(count: int) -> str:
    return catalog_text(
        "githubtickets.maximum_pings_set.maximum_pings_set_to", count=count
    )


def timing_set(label: str, seconds: int) -> str:
    return catalog_text(
        "githubtickets.timing_set.set_to",
        label=label,
        seconds_duration=duration_text(seconds),
    )


def profile_cleared(user_id: int) -> str:
    return catalog_text("githubtickets.profile_cleared.profile_cleared", user_id=user_id)
