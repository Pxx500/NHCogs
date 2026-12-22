from __future__ import annotations

from collections.abc import Sequence

from NHCogs.messages import message as catalog_text

DISCORD_MESSAGE_LIMIT = 2_000
DISCORD_EMBED_DESCRIPTION_LIMIT = 4_096
MAX_PR_TITLE_LENGTH = 256
MAX_PR_URL_LENGTH = 1_024
MAX_GITHUB_USERNAME_LENGTH = 100
_MAX_USER_MENTION = "<@18446744073709551615>"

NEW_TICKET_COMMAND = "newticket"
NEW_TICKET_COMMAND_DESCRIPTION = catalog_text("githubtickets.ui.new_ticket_command_description")
DEVELOPER_PROFILE_SLASH_COMMAND = "developerprofile"
DEVELOPER_PROFILE_SLASH_DESCRIPTION = catalog_text(
    "githubtickets.ui.developer_profile_slash_description"
)
# Discord uses the context-menu name to look up the registered command
DEVELOPER_PROFILE_COMMAND = "Developer Profile"
DASHBOARD_TITLE = catalog_text("githubtickets.send_group_overview.github_tickets")
NEW_TICKET = catalog_text("githubtickets.ui.new_ticket")
LINK_GITHUB = catalog_text("githubtickets.ui.link_github")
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
TICKET_ALREADY_CLAIMED = catalog_text("githubtickets.ui.ticket_already_claimed")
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
UNKNOWN_AUTHOR = catalog_text("githubtickets.ticket_message.unknown_author")
TICKET_CHANNEL_CLEARED = catalog_text("githubtickets.ui.ticket_channel_cleared")
TICKET_CHANNEL_MUST_BE_TEXT = catalog_text("githubtickets.ui.ticket_channel_must_be_text")
LOG_CHANNEL_CLEARED = catalog_text("githubtickets.ui.log_channel_cleared")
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


def _escape_link_title(title: str) -> str:
    single_line = " ".join(title.splitlines()).strip()
    return single_line.translate(_MARKDOWN_ESCAPE_TABLE)


def _linked_title(title: str, url: str) -> str:
    return catalog_text(
        "githubtickets.linked_title", title=_escape_link_title(title), url=url
    )


def ticket_message(
    *,
    title: str,
    url: str,
    author_mention: str,
    teams: Sequence[str] = (),
    reviewer_mention: str | None = None,
    reviewer_github: str | None = None,
) -> str:
    metadata = [
        catalog_text("githubtickets.ticket_message.author", author_mention=author_mention)
    ]
    if teams:
        metadata.append(", ".join(teams))
    if reviewer_mention is not None:
        reviewer = catalog_text(
            "githubtickets.ticket_message.reviewer", reviewer_mention=reviewer_mention
        )
        if reviewer_github:
            reviewer = catalog_text(
                "githubtickets.ticket_message",
                reviewer=reviewer,
                reviewer_github=reviewer_github,
            )
        metadata.append(reviewer)
    return catalog_text(
        "githubtickets.ticket_message_linked_title_metadata",
        linked_title=_linked_title(title, url),
        metadata=" | ".join(metadata),
    )


def finished_ticket_log(
    *,
    title: str,
    url: str,
    actor_id: int,
    author_display: str,
    reviewer_id: int | None,
) -> str:
    metadata = [
        catalog_text("githubtickets.finished_ticket_log.finished_by", actor_id=actor_id),
        catalog_text(
            "githubtickets.finished_ticket_log.author", author_display=author_display
        ),
    ]
    if reviewer_id is not None:
        metadata.append(
            catalog_text(
                "githubtickets.finished_ticket_log.reviewer", reviewer_id=reviewer_id
            )
        )
    return catalog_text(
        "githubtickets.ticket_message_linked_title_metadata",
        linked_title=_linked_title(title, url),
        metadata=" | ".join(metadata),
    )


def ticket_team_selection_limit(teams: Sequence[str]) -> int:
    if not teams:
        return 1
    selected: list[str] = []
    for team in sorted(teams, key=len, reverse=True):
        candidate = [*selected, team]
        content = ticket_message(
            title="x" * MAX_PR_TITLE_LENGTH,
            url="x" * MAX_PR_URL_LENGTH,
            author_mention=_MAX_USER_MENTION,
            teams=candidate,
            reviewer_mention=_MAX_USER_MENTION,
            reviewer_github="x" * MAX_GITHUB_USERNAME_LENGTH,
        )
        if len(content) > DISCORD_MESSAGE_LIMIT:
            break
        selected.append(team)
    return max(1, len(selected))


def direct_review_notification(target_mention: str) -> str:
    return catalog_text(
        "githubtickets.direct_review_notification.was_directly_requested_for_review",
        target_mention=target_mention,
    )


def automatic_review_notification(target_mention: str) -> str:
    return catalog_text(
        "githubtickets.automatic_review_notification.was_automatically_selected_for_review",
        target_mention=target_mention,
    )


def pr_review_activity_notification(
    target_mention: str,
    *,
    reviewer_login: str,
    review_state: str,
    url: str,
) -> str:
    key = {
        "approved": "githubtickets.activity.pr_approved",
        "changes_requested": "githubtickets.activity.pr_changes_requested",
        "commented": "githubtickets.activity.pr_review_commented",
    }[review_state]
    safe_reviewer = _escape_link_title(reviewer_login).replace("@", "@\u200b")
    return catalog_text(
        key,
        target_mention=target_mention,
        reviewer=safe_reviewer,
        url=url,
    )


def pr_push_activity_notification(
    target_mention: str,
    *,
    url: str,
    force_pushed: bool = False,
) -> str:
    key = (
        "githubtickets.activity.pr_force_pushed"
        if force_pushed
        else "githubtickets.activity.pr_commits_pushed"
    )
    return catalog_text(key, target_mention=target_mention, url=url)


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


def profile_dashboard_summary(
    *,
    has_profile: bool,
    github_username: str | None = None,
    github_verified: bool = False,
    teams: Sequence[str] = (),
    automatic_pings: bool = False,
    notify_pr_reviews: bool = True,
    notify_pr_review_comments: bool = True,
    notify_author_pushes: bool = True,
) -> str:
    header = catalog_text("githubtickets.ui.developer_profile")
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

    if has_profile:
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
    else:
        pings_text = catalog_text("githubtickets.dashboard.pings_none")
    pings_line = catalog_text("githubtickets.dashboard.pings", pings=pings_text)

    if has_profile and teams:
        full_teams = ", ".join(teams)
        teams_line = catalog_text("githubtickets.dashboard.teams", teams=full_teams)
        fixed_len = len(header) + len(github_line) + len(pings_line) + 3
        max_teams_line = DISCORD_MESSAGE_LIMIT - fixed_len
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


def thread_name(title: str) -> str:
    return title[:100]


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
    log_channel: str | None,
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
    log = log_channel or catalog_text("githubtickets.configuration_overview.not_set")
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
        catalog_text("githubtickets.configuration_overview.log_channel", log=log),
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


def log_channel_set(channel_mention: str) -> str:
    return catalog_text(
        "githubtickets.log_channel_set.log_channel_set_to",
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
