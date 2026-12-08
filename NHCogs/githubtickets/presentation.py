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
DEVELOPER_PROFILE_SLASH_DESCRIPTION = catalog_text("githubtickets.ui.developer_profile_slash_description")
# Discord uses the context-menu name to look up the registered command
DEVELOPER_PROFILE_COMMAND = "Developer Profile"
DASHBOARD_TITLE = catalog_text("githubtickets.send_group_overview.github_tickets")
NEW_TICKET = catalog_text("githubtickets.ui.new_ticket")
EDIT_PROFILE = catalog_text("githubtickets.ui.edit_profile")
BROWSE_CATEGORIES = catalog_text("githubtickets.ui.browse_categories")
FIND_BY_GITHUB_USERNAME = catalog_text("githubtickets.ui.find_by_github_username")
CLEAR_PROFILE = catalog_text("githubtickets.ui.clear_profile")
GITHUB_USERNAME = catalog_text("githubtickets.ui.github_username")
GITHUB_USERNAME_DESCRIPTION = catalog_text("githubtickets.ui.github_username_description")
ENTER_GITHUB_USERNAME = catalog_text("githubtickets.ui.enter_github_username")
CATEGORIES = catalog_text("githubtickets.ui.categories")
SELECT_YOUR_CATEGORIES = catalog_text("githubtickets.ui.select_your_categories")
ALLOW_AUTOMATIC_PINGS = catalog_text("githubtickets.ui.allow_automatic_pings")
ARE_YOU_SURE = catalog_text("githubtickets.ui.are_you_sure")
NO_PROFILE = catalog_text("githubtickets.ui.no_profile")
SELECT_A_CATEGORY = catalog_text("githubtickets.ui.select_a_category")
NO_USERS_FOUND = catalog_text("githubtickets.ui.no_users_found")
NO_CATEGORIES_CONFIGURED = catalog_text("githubtickets.ui.no_categories_configured")
PREVIOUS = catalog_text("githubtickets.ui.previous")
NEXT = catalog_text("githubtickets.ui.next")
BACK = catalog_text("githubtickets.ui.back")
CONFIRM_CATEGORIES = catalog_text("githubtickets.ui.confirm_categories")
CREATE_TICKET = catalog_text("githubtickets.ui.create_ticket")
PR_TITLE = catalog_text("githubtickets.ui.pr_title")
ENTER_PR_TITLE = catalog_text("githubtickets.ui.enter_pr_title")
PR_LINK = catalog_text("githubtickets.ui.pr_link")
ENTER_PR_LINK = catalog_text("githubtickets.ui.enter_pr_link")
SELECT_CATEGORIES = catalog_text("githubtickets.ui.select_categories")
PING_BEHAVIOR = catalog_text("githubtickets.ui.ping_behavior")
SELECT_PING_BEHAVIOR = catalog_text("githubtickets.ui.select_ping_behavior")
DIRECT_REVIEWER = catalog_text("githubtickets.ui.direct_reviewer")
DIRECT_REVIEWER_DESCRIPTION = catalog_text("githubtickets.ui.direct_reviewer_description")
SELECT_A_REVIEWER = catalog_text("githubtickets.ui.select_a_reviewer")
NO_PING = catalog_text("githubtickets.ui.no_ping")
AUTOMATIC = catalog_text("githubtickets.ui.automatic")
DIRECT_THEN_WAIT = catalog_text("githubtickets.ui.direct_then_wait")
DIRECT_THEN_AUTOMATIC = catalog_text("githubtickets.ui.direct_then_automatic")
MARK_FINISHED = catalog_text("githubtickets.ui.mark_finished")
CLAIM = catalog_text("githubtickets.ui.claim")
DECLINE = catalog_text("githubtickets.ui.decline")
UNASSIGN = catalog_text("githubtickets.ui.unassign")
TICKET_CHANNEL_NOT_CONFIGURED = catalog_text("githubtickets.channel.ticket_channel_is_not_configured")
CANNOT_USE_ACTION = catalog_text("githubtickets.ui.cannot_use_action")
TICKET_NOT_ACTIVE = catalog_text("githubtickets.ui.ticket_not_active")
TICKET_ALREADY_CLAIMED = catalog_text("githubtickets.ui.ticket_already_claimed")
AUTOMATIC_REQUIRES_CATEGORY = catalog_text("githubtickets.ui.automatic_requires_category")
DIRECT_REQUIRES_REVIEWER = catalog_text("githubtickets.ui.direct_requires_reviewer")
SELF_REVIEW_DENIED = catalog_text("githubtickets.ui.self_review_denied")
CATEGORY_NO_LONGER_EXISTS = catalog_text("githubtickets.ui.category_no_longer_exists")
COULD_NOT_CREATE_TICKET = catalog_text("githubtickets.ui.could_not_create_ticket")
COULD_NOT_COMPLETE_ACTION = catalog_text("githubtickets.ui.could_not_complete_action")
TICKET_CHANNEL_CLEARED = catalog_text("githubtickets.ui.ticket_channel_cleared")
TICKET_CHANNEL_MUST_BE_TEXT = catalog_text("githubtickets.ui.ticket_channel_must_be_text")
LOG_CHANNEL_CLEARED = catalog_text("githubtickets.ui.log_channel_cleared")
ROLE_ALREADY_CONFIGURED = catalog_text("githubtickets.ui.role_already_configured")
ROLE_NOT_CONFIGURED = catalog_text("githubtickets.ui.role_not_configured")
CATEGORY_NAME_EMPTY = catalog_text("githubtickets.ui.category_name_empty")
CATEGORY_NAME_TOO_LONG = catalog_text("githubtickets.ui.category_name_too_long")
CATEGORY_ALREADY_EXISTS = catalog_text("githubtickets.ui.category_already_exists")
CATEGORY_NOT_FOUND = catalog_text("githubtickets.ui.category_not_found")
CATEGORY_LIMIT_REACHED = catalog_text("githubtickets.ui.category_limit_reached")
MAXIMUM_PINGS_NEGATIVE = catalog_text("githubtickets.ui.maximum_pings_negative")
INVALID_DURATION = catalog_text("githubtickets.ui.invalid_duration")
DURATION_NEGATIVE = catalog_text("githubtickets.ui.duration_negative")
INVALID_USER_ID = catalog_text("githubtickets.ui.invalid_user_id")

def confirm_categories(candidate_count: int) -> str:
    if candidate_count == 0:
        detail = catalog_text("githubtickets.confirm_categories.no_one_can_receive_automatic_pings_for")
    elif candidate_count == 1:
        detail = catalog_text("githubtickets.confirm_categories.1_person_can_receive_automatic_pings_for")
    else:
        detail = (
            catalog_text("githubtickets.confirm_categories.people_can_receive_automatic_pings_for_all", candidate_count=candidate_count)
        )
    return catalog_text("githubtickets.confirm_categories", confirm_categories=CONFIRM_CATEGORIES, detail=detail)


def _linked_title(title: str, url: str) -> str:
    return catalog_text("githubtickets.linked_title", title=title, url=url)


def ticket_message(
    *,
    title: str,
    url: str,
    author_mention: str,
    categories: Sequence[str] = (),
    reviewer_mention: str | None = None,
    reviewer_github: str | None = None,
) -> str:
    metadata = [catalog_text("githubtickets.ticket_message.author", author_mention=author_mention)]
    if categories:
        metadata.append(", ".join(categories))
    if reviewer_mention is not None:
        reviewer = catalog_text("githubtickets.ticket_message.reviewer", reviewer_mention=reviewer_mention)
        if reviewer_github:
            reviewer = catalog_text("githubtickets.ticket_message", reviewer=reviewer, reviewer_github=reviewer_github)
        metadata.append(reviewer)
    return catalog_text("githubtickets.ticket_message_linked_title_metadata", linked_title=_linked_title(title, url), metadata=' | '.join(metadata))


def finished_ticket_log(
    *,
    title: str,
    url: str,
    actor_id: int,
    author_id: int,
    reviewer_id: int | None,
) -> str:
    metadata = [catalog_text("githubtickets.finished_ticket_log.finished_by", actor_id=actor_id), catalog_text("githubtickets.finished_ticket_log.author", author_id=author_id)]
    if reviewer_id is not None:
        metadata.append(catalog_text("githubtickets.finished_ticket_log.reviewer", reviewer_id=reviewer_id))
    return catalog_text("githubtickets.ticket_message_linked_title_metadata", linked_title=_linked_title(title, url), metadata=' | '.join(metadata))


def ticket_category_selection_limit(categories: Sequence[str]) -> int:
    if not categories:
        return 1
    selected: list[str] = []
    for category in sorted(categories, key=len, reverse=True):
        candidate = [*selected, category]
        content = ticket_message(
            title="x" * MAX_PR_TITLE_LENGTH,
            url="x" * MAX_PR_URL_LENGTH,
            author_mention=_MAX_USER_MENTION,
            categories=candidate,
            reviewer_mention=_MAX_USER_MENTION,
            reviewer_github="x" * MAX_GITHUB_USERNAME_LENGTH,
        )
        if len(content) > DISCORD_MESSAGE_LIMIT:
            break
        selected.append(category)
    return max(1, len(selected))


def direct_review_notification(target_mention: str) -> str:
    return catalog_text("githubtickets.direct_review_notification.was_directly_requested_for_review", target_mention=target_mention)


def automatic_review_notification(target_mention: str) -> str:
    return catalog_text("githubtickets.automatic_review_notification.was_automatically_selected_for_review", target_mention=target_mention)


def developer_profile(
    *,
    mention: str,
    has_profile: bool,
    github_username: str | None = None,
    categories: Sequence[str] = (),
) -> str:
    if not has_profile:
        return NO_PROFILE
    first_line = mention
    if github_username:
        first_line = catalog_text("githubtickets.developer_profile", first_line=first_line, github_username=github_username)
    if not categories:
        return first_line
    return catalog_text("githubtickets.developer_profile_first_line_categories", first_line=first_line, categories=', '.join(categories))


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
    return (
        catalog_text("githubtickets.ping_summary.automatic_ping_preferences_total_developer_profiles_enabled", total=total, enabled=enabled, enabled_percent=enabled_percent, disabled=disabled, disabled_percent=disabled_percent)
    )


def ping_profile_pages(*, enabled: bool, users: Sequence[str]) -> tuple[str, ...]:
    status = catalog_text("githubtickets.ping_profile_pages.enabled") if enabled else catalog_text("githubtickets.ping_profile_pages.disabled")
    heading = catalog_text("githubtickets.ping_profile_pages.automatic_pings", status=status, user_count=len(users))
    # Leave room for the heading and page counter around each message chunk.
    page_counter_space = 50
    chunks = message_chunks(
        "\n".join(users) if users else NO_USERS_FOUND,
        limit=DISCORD_MESSAGE_LIMIT - len(heading) - page_counter_space,
    )
    if len(chunks) == 1:
        return (catalog_text("githubtickets.ping_profile_pages", heading=heading, content=chunks[0].rstrip()),)
    return tuple(
        catalog_text("githubtickets.ping_profile_pages.page_of", heading=heading, content=chunk.rstrip(), index=index, page_count=len(chunks))
        for index, chunk in enumerate(chunks, start=1)
    )


def category_page(
    *,
    category: str,
    users: Sequence[str],
    page: int,
    page_count: int,
) -> str:
    lines = [category]
    if users:
        lines.extend(users)
        if page_count > 1:
            lines.append(catalog_text("githubtickets.category_page.page_of", page=page, page_count=page_count))
    else:
        lines.append(NO_USERS_FOUND)
    return "\n".join(lines)


def thread_name(title: str) -> str:
    return title[:100]


def duration_text(seconds: int) -> str:
    if seconds and seconds % 3600 == 0:
        value = seconds // 3600
        unit = catalog_text("githubtickets.duration_text.hour") if value == 1 else catalog_text("githubtickets.duration_text.hours")
    elif seconds and seconds % 60 == 0:
        value = seconds // 60
        unit = catalog_text("githubtickets.duration_text.minute") if value == 1 else catalog_text("githubtickets.duration_text.minutes")
    else:
        value = seconds
        unit = catalog_text("githubtickets.duration_text.second") if value == 1 else catalog_text("githubtickets.duration_text.seconds")
    return catalog_text("githubtickets.duration_text", value=value, unit=unit)


def configuration_overview(
    *,
    ticket_channel: str | None,
    log_channel: str | None,
    participant_roles: Sequence[str],
    categories: Sequence[str],
    max_pings: int,
    protection_seconds: int,
    volunteer_seconds: int,
    online_response_seconds: int,
    idle_response_seconds: int,
    dnd_response_seconds: int,
    offline_response_seconds: int,
    direct_response_seconds: int,
) -> str:
    channel = ticket_channel or catalog_text("githubtickets.configuration_overview.not_set")
    log = log_channel or catalog_text("githubtickets.configuration_overview.not_set")
    roles = ", ".join(participant_roles) if participant_roles else catalog_text("githubtickets.configuration_overview.none")
    category_text = ", ".join(categories) if categories else catalog_text("githubtickets.configuration_overview.none")
    lines = (
        catalog_text("githubtickets.configuration_overview.ticket_channel", channel=channel),
        catalog_text("githubtickets.configuration_overview.log_channel", log=log),
        catalog_text("githubtickets.configuration_overview.participant_roles", roles=roles),
        catalog_text("githubtickets.configuration_overview.categories", category_text=category_text),
        catalog_text("githubtickets.configuration_overview.maximum_pings", max_pings=max_pings),
        catalog_text("githubtickets.configuration_overview.protection_period", protection_duration=duration_text(protection_seconds)),
        catalog_text("githubtickets.configuration_overview.initial_volunteer_window", volunteer_duration=duration_text(volunteer_seconds)),
        catalog_text("githubtickets.configuration_overview.online_response_time", online_response_duration=duration_text(online_response_seconds)),
        catalog_text("githubtickets.configuration_overview.idle_response_time", idle_response_duration=duration_text(idle_response_seconds)),
        catalog_text("githubtickets.configuration_overview.do_not_disturb_response_time", dnd_response_duration=duration_text(dnd_response_seconds)),
        catalog_text("githubtickets.configuration_overview.offline_response_time", offline_response_duration=duration_text(offline_response_seconds)),
        catalog_text("githubtickets.configuration_overview.direct_response_time", direct_response_duration=duration_text(direct_response_seconds)),
    )
    return "\n".join(lines)


def ticket_channel_set(channel_mention: str) -> str:
    return catalog_text("githubtickets.ticket_channel_set.ticket_channel_set_to", channel_mention=channel_mention)


def log_channel_set(channel_mention: str) -> str:
    return catalog_text("githubtickets.log_channel_set.log_channel_set_to", channel_mention=channel_mention)


def participant_role_added(role_mention: str) -> str:
    return catalog_text("githubtickets.participant_role_added.participant_role_added", role_mention=role_mention)


def participant_role_removed(role_mention: str) -> str:
    return catalog_text("githubtickets.participant_role_removed.participant_role_removed", role_mention=role_mention)


def category_added(category: str) -> str:
    return catalog_text("githubtickets.category_added.category_added", category=category)


def category_renamed(old_name: str, new_name: str) -> str:
    return catalog_text("githubtickets.category_renamed.category_renamed_from_to", old_name=old_name, new_name=new_name)


def category_removed(category: str) -> str:
    return catalog_text("githubtickets.category_removed.category_removed", category=category)


def maximum_pings_set(count: int) -> str:
    return catalog_text("githubtickets.maximum_pings_set.maximum_pings_set_to", count=count)


def timing_set(label: str, seconds: int) -> str:
    return catalog_text("githubtickets.timing_set.set_to", label=label, seconds_duration=duration_text(seconds))


def profile_cleared(user_id: int) -> str:
    return catalog_text("githubtickets.profile_cleared.profile_cleared", user_id=user_id)
