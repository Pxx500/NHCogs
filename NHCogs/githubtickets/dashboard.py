from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timezone
from typing import Any

import discord

from NHCogs.command_reply import INTERACTIVE_VIEW_TIMEOUT_SECONDS, send_followup
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as catalog_text

from . import presentation
from .coordinator import SELF_REVIEW_DENIED, TicketActor, TicketRequest, TicketResult
from .credentials import InvalidGitHubAppCredentials, parse_github_app_credentials
from .github_app import (
    GitHubAppCredentials,
    GitHubRequestError,
    GitHubUser,
    normalize_github_username,
)
from .models import GitHubAccountAlreadyLinked, Profile, ReviewTeam, RoutingMode
from .store import GitHubTicketsStore

CreateTicket = Callable[[TicketRequest, TicketActor], Awaitable[TicketResult]]
ResolveGitHubUser = Callable[[str], Awaitable[tuple[str, GitHubUser | None]]]
ActorFactory = Callable[[discord.Interaction], TicketActor]
MemberLookup = Callable[[int], discord.Member | None]
MemberActorFactory = Callable[[discord.Member], TicketActor]
OwnerCheck = Callable[[Any], Awaitable[bool]]
ConfigureGitHubApp = Callable[[GitHubAppCredentials], Awaitable[None]]
ClearGitHubApp = Callable[[], Awaitable[None]]
CheckOrgInviteEligibility = Callable[[int, int, str], Awaitable[str | None]]
SendOrgInviteRequest = Callable[[int, int, str, str], Awaitable[str]]
log = logging.getLogger("red.NHCogs.GitHubTickets")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


async def _check_participant(
    interaction: discord.Interaction,
    actor_factory: ActorFactory,
) -> bool:
    if actor_factory(interaction).can_participate:
        return True
    await interaction.response.send_message(
        presentation.CANNOT_USE_ACTION,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    return False


async def _send_interaction_failure(
    interaction: discord.Interaction,
    error: Exception,
    support,
) -> None:
    await support.report_operational_error(
        guild_id=interaction.guild_id,
        source="GitHubTickets",
        action="dashboard interaction",
        error=error,
        channel_id=getattr(interaction, "channel_id", None),
        message_id=getattr(getattr(interaction, "message", None), "id", None),
    )
    log.error(
        "GitHub Tickets dashboard interaction failed",
        exc_info=(type(error), error, error.__traceback__),
    )
    kwargs = {
        "ephemeral": True,
        "allowed_mentions": discord.AllowedMentions.none(),
    }
    try:
        if interaction.response.is_done():
            await send_followup(
                interaction,
                presentation.COULD_NOT_COMPLETE_ACTION,
                **kwargs,
            )
        else:
            await interaction.response.send_message(
                presentation.COULD_NOT_COMPLETE_ACTION,
                **kwargs,
            )
    except Exception as feedback_error:
        log.exception("Failed to send GitHub Tickets interaction error feedback")
        await support.report_operational_error(
            guild_id=interaction.guild_id,
            source="GitHubTickets",
            action="dashboard error feedback",
            error=feedback_error,
            channel_id=getattr(interaction, "channel_id", None),
        )


class _DashboardView(discord.ui.View):
    def __init__(self) -> None:
        super().__init__(timeout=INTERACTIVE_VIEW_TIMEOUT_SECONDS)

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        _item: discord.ui.Item,
    ) -> None:
        await _send_interaction_failure(interaction, error, self._support)


class _DashboardModal(discord.ui.Modal):
    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
    ) -> None:
        await _send_interaction_failure(interaction, error, self._support)


def _team_options(teams: Sequence[ReviewTeam]) -> list[discord.SelectOption]:
    if teams:
        return [
            discord.SelectOption(label=team.name[:100], value=str(team.team_id))
            for team in teams[:25]
        ]
    return [
        discord.SelectOption(
            label=presentation.NO_TEAMS_SYNCED,
            value="none",
        )
    ]


def _visible_profiles(
    profiles: Sequence[Profile],
    member_lookup: MemberLookup,
    member_actor_factory: MemberActorFactory,
) -> tuple[tuple[Profile, discord.Member], ...]:
    visible: list[tuple[Profile, discord.Member]] = []
    for profile in profiles:
        member = member_lookup(profile.user_id)
        if member is None or not member_actor_factory(member).can_participate:
            continue
        visible.append((profile, member))
    return tuple(visible)


def _profile_line(profile: Profile, member: discord.Member) -> str:
    discord_name = discord.utils.escape_mentions(
        discord.utils.escape_markdown(member.name)
    )
    return catalog_text(
        "githubtickets.profile_line",
        user_id=profile.user_id,
        discord_name=discord_name,
    ) + (
        catalog_text(
            "githubtickets.profile_line_github_username",
            github_username=profile.github_username,
        )
        if profile.github_username
        else ""
    )


async def send_developer_profile(
    interaction: discord.Interaction,
    store: GitHubTicketsStore,
    *,
    guild_id: int,
    user_id: int,
) -> None:
    await interaction.response.defer(ephemeral=True, thinking=True)
    profile = await store.get_profile(guild_id, user_id)
    team_names: tuple[str, ...] = ()
    if profile is not None:
        teams = await store.list_teams_for_profile(guild_id, profile)
        team_names = tuple(team.name for team in teams)
    content = presentation.developer_profile(
        mention=f"<@{user_id}>",
        has_profile=profile is not None,
        github_username=profile.github_username if profile is not None else None,
        teams=team_names,
    )
    allowed = discord.AllowedMentions.none()
    if len(content) <= presentation.DISCORD_MESSAGE_LIMIT:
        await interaction.edit_original_response(
            content=content,
            allowed_mentions=allowed,
        )
        return
    await interaction.edit_original_response(
        content=None,
        embed=discord.Embed(description=content),
        allowed_mentions=allowed,
    )


class OrgInviteRequestView(_DashboardView):
    def __init__(
        self,
        support,
        *,
        user_id: int,
        github_user_id: int,
        github_login: str,
        organization: str,
        actor_factory: ActorFactory,
        send_request: SendOrgInviteRequest,
    ) -> None:
        super().__init__()
        self._support = support
        self._user_id = user_id
        self._github_user_id = github_user_id
        self._github_login = github_login
        self._organization = organization
        self._actor_factory = actor_factory
        self._send_request = send_request
        self._consumed = False

        button = discord.ui.Button(
            label=catalog_text("githubtickets.invite.button"),
            style=discord.ButtonStyle.primary,
        )
        button.callback = self._request_invite
        self.add_item(button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self._consumed or interaction.user.id != self._user_id:
            await interaction.response.send_message(
                presentation.CANNOT_USE_ACTION,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return False
        return await _check_participant(interaction, self._actor_factory)

    async def _request_invite(self, interaction: discord.Interaction) -> None:
        self._consumed = True
        await interaction.response.defer(ephemeral=True)
        outcome = await self._send_request(
            self._user_id,
            self._github_user_id,
            self._github_login,
            self._organization,
        )
        await interaction.edit_original_response(
            content=outcome,
            view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class EditProfileModal(_DashboardModal):
    def __init__(
        self,
        store: GitHubTicketsStore,
        support,
        *,
        guild_id: int,
        profile: Profile | None,
        actor_factory: ActorFactory,
        resolve_github_user: ResolveGitHubUser,
        clock: Callable[[], datetime],
        check_org_invite_eligibility: CheckOrgInviteEligibility | None = None,
        send_org_invite_request: SendOrgInviteRequest | None = None,
    ) -> None:
        super().__init__(title=presentation.EDIT_PROFILE)
        self._support = support
        self._store = store
        self._guild_id = guild_id
        self._profile = profile
        self._actor_factory = actor_factory
        self._resolve_github_user = resolve_github_user
        self._clock = clock
        self._check_org_invite_eligibility = check_org_invite_eligibility
        self._send_org_invite_request = send_org_invite_request

        self.github_username = discord.ui.TextInput(
            default=profile.github_username if profile is not None else None,
            placeholder=presentation.ENTER_GITHUB_USERNAME,
            required=False,
            max_length=presentation.MAX_GITHUB_USERNAME_LENGTH,
        )
        self.ping_preferences = discord.ui.Select(
            placeholder=presentation.PING_PREFERENCES_PLACEHOLDER,
            options=[
                discord.SelectOption(
                    label=presentation.AUTOMATIC_REVIEW_PINGS,
                    description=presentation.AUTOMATIC_REVIEW_PINGS_DESCRIPTION,
                    value="automatic_pings",
                    default=profile.automatic_pings if profile is not None else False,
                ),
                discord.SelectOption(
                    label=presentation.PR_REVIEWS_PINGS,
                    description=presentation.PR_REVIEWS_PINGS_DESCRIPTION,
                    value="notify_pr_reviews",
                    default=profile.notify_pr_reviews if profile is not None else True,
                ),
                discord.SelectOption(
                    label=presentation.PR_REVIEW_COMMENTS_PINGS,
                    description=presentation.PR_REVIEW_COMMENTS_PINGS_DESCRIPTION,
                    value="notify_pr_review_comments",
                    default=(
                        profile.notify_pr_review_comments
                        if profile is not None
                        else True
                    ),
                ),
                discord.SelectOption(
                    label=presentation.AUTHOR_PUSHES_PINGS,
                    description=presentation.AUTHOR_PUSHES_PINGS_DESCRIPTION,
                    value="notify_author_pushes",
                    default=profile.notify_author_pushes if profile is not None else True,
                ),
            ],
            min_values=0,
            max_values=4,
            required=False,
        )
        self.add_item(
            discord.ui.Label(
                text=presentation.GITHUB_USERNAME,
                description=presentation.GITHUB_USERNAME_DESCRIPTION,
                component=self.github_username,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=presentation.PING_PREFERENCES,
                description=presentation.PING_PREFERENCES_DESCRIPTION,
                component=self.ping_preferences,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await _check_participant(interaction, self._actor_factory):
            return
        raw_username = str(self.github_username.value or "").strip()
        github_user_id: int | None = None
        github_login: str | None = None
        if raw_username:
            normalized = normalize_github_username(raw_username)
            if normalized is None:
                await interaction.response.send_message(
                    presentation.GITHUB_USER_INVALID,
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return
            unchanged = (
                self._profile is not None
                and self._profile.github_user_id is not None
                and self._profile.github_username is not None
                and self._profile.github_username.casefold() == normalized.casefold()
            )
            await interaction.response.defer()
            if unchanged:
                assert self._profile is not None
                github_user_id = self._profile.github_user_id
                github_login = self._profile.github_username
            else:
                status, resolved = await self._resolve_github_user(normalized)
                if status != "ok" or resolved is None:
                    message = {
                        "not_found": presentation.GITHUB_USER_NOT_FOUND,
                        "unconfigured": presentation.GITHUB_NOT_CONFIGURED,
                    }.get(status, presentation.GITHUB_USER_UNAVAILABLE)
                    await send_followup(interaction, message, ephemeral=True)
                    return
                github_user_id = resolved.user_id
                github_login = resolved.login
        else:
            await interaction.response.defer()

        actor = self._actor_factory(interaction)
        selected_pings = set(self.ping_preferences.values)
        try:
            await self._store.save_profile(
                guild_id=self._guild_id,
                user_id=actor.user_id,
                github_user_id=github_user_id,
                github_username=github_login,
                automatic_pings="automatic_pings" in selected_pings,
                notify_pr_reviews="notify_pr_reviews" in selected_pings,
                notify_pr_review_comments="notify_pr_review_comments" in selected_pings,
                notify_author_pushes="notify_author_pushes" in selected_pings,
                updated_at=self._clock(),
            )
        except GitHubAccountAlreadyLinked:
            await send_followup(
                interaction,
                presentation.GITHUB_ACCOUNT_ALREADY_LINKED,
                ephemeral=True,
            )
            return

        if (
            github_user_id is not None
            and github_login is not None
            and self._check_org_invite_eligibility is not None
            and self._send_org_invite_request is not None
        ):
            organization = await self._check_org_invite_eligibility(
                actor.user_id, github_user_id, github_login
            )
            if organization is not None:
                await send_followup(
                    interaction,
                    catalog_text(
                        "githubtickets.invite.prompt",
                        github_username=github_login,
                        organization=organization,
                    ),
                    view=OrgInviteRequestView(
                        self._support,
                        user_id=actor.user_id,
                        github_user_id=github_user_id,
                        github_login=github_login,
                        organization=organization,
                        actor_factory=self._actor_factory,
                        send_request=self._send_org_invite_request,
                    ),
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )


class NewTicketModal(_DashboardModal):
    def __init__(
        self,
        store: GitHubTicketsStore,
        support,
        *,
        guild_id: int,
        teams: Sequence[ReviewTeam],
        create_ticket: CreateTicket,
        actor_factory: ActorFactory,
        draft: TicketRequest | None = None,
    ) -> None:
        super().__init__(title=presentation.NEW_TICKET)
        self._support = support
        self._store = store
        self._guild_id = guild_id
        self._create_ticket = create_ticket
        self._actor_factory = actor_factory
        visible_teams = tuple(teams[:25])

        self.pr_link = discord.ui.TextInput(
            placeholder=presentation.ENTER_PR_LINK,
            default=draft.pr_url if draft is not None else None,
            required=True,
            max_length=presentation.MAX_PR_URL_LENGTH,
        )
        self.teams = discord.ui.Select(
            placeholder=presentation.SELECT_TEAMS,
            options=_team_options(visible_teams),
            min_values=0,
            max_values=min(
                max(1, len(visible_teams)),
                presentation.ticket_team_selection_limit(
                    tuple(team.name for team in visible_teams)
                ),
            ),
            required=False,
            disabled=not visible_teams,
        )
        self.ping_behavior = discord.ui.RadioGroup(
            options=[
                discord.RadioGroupOption(
                    label=presentation.NO_PING,
                    value=RoutingMode.NONE.value,
                    default=draft is not None and draft.routing_mode is RoutingMode.NONE,
                ),
                discord.RadioGroupOption(
                    label=presentation.AUTOMATIC,
                    value=RoutingMode.AUTOMATIC.value,
                    default=draft is not None
                    and draft.routing_mode is RoutingMode.AUTOMATIC,
                ),
                discord.RadioGroupOption(
                    label=presentation.DIRECT_THEN_WAIT,
                    value=RoutingMode.DIRECT_WAIT.value,
                    default=draft is not None
                    and draft.routing_mode is RoutingMode.DIRECT_WAIT,
                ),
                discord.RadioGroupOption(
                    label=presentation.DIRECT_THEN_AUTOMATIC,
                    value=RoutingMode.DIRECT_AUTOMATIC.value,
                    default=draft is not None
                    and draft.routing_mode is RoutingMode.DIRECT_AUTOMATIC,
                ),
            ],
            required=True,
        )
        self.direct_reviewer = discord.ui.UserSelect(
            placeholder=presentation.SELECT_A_REVIEWER,
            min_values=0,
            max_values=1,
            required=False,
            default_values=(
                [discord.Object(id=draft.direct_target_id)]
                if draft is not None and draft.direct_target_id is not None
                else None
            ),
        )
        if draft is not None:
            selected_ids = set(draft.team_ids)
            for option in self.teams.options:
                option.default = (
                    int(option.value) in selected_ids if option.value != "none" else False
                )

        for label, component, description in (
            (presentation.PR_LINK, self.pr_link, None),
            (
                presentation.REVIEW_TEAMS,
                self.teams,
                presentation.REVIEW_TEAMS_DESCRIPTION,
            ),
            (
                presentation.PING_BEHAVIOR,
                self.ping_behavior,
                presentation.SELECT_PING_BEHAVIOR,
            ),
            (
                presentation.DIRECT_REVIEWER,
                self.direct_reviewer,
                presentation.DIRECT_REVIEWER_DESCRIPTION,
            ),
        ):
            self.add_item(
                discord.ui.Label(
                    text=label,
                    description=description,
                    component=component,
                )
            )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await _check_participant(interaction, self._actor_factory):
            return
        actor = self._actor_factory(interaction)
        routing_mode = RoutingMode(self.ping_behavior.value)
        team_ids = tuple(
            int(value) for value in self.teams.values if value != "none"
        )
        selected_direct_target_id = (
            self.direct_reviewer.values[0].id if self.direct_reviewer.values else None
        )
        direct_routing = routing_mode in (
            RoutingMode.DIRECT_WAIT,
            RoutingMode.DIRECT_AUTOMATIC,
        )
        if direct_routing and selected_direct_target_id is None:
            await self._send_error(interaction, presentation.DIRECT_REQUIRES_REVIEWER)
            return
        direct_target_id = selected_direct_target_id if direct_routing else None
        if direct_target_id == actor.user_id:
            await self._send_error(interaction, SELF_REVIEW_DENIED)
            return

        request = TicketRequest(
            guild_id=self._guild_id,
            pr_url=str(self.pr_link.value).strip(),
            routing_mode=routing_mode,
            direct_target_id=direct_target_id,
            team_ids=team_ids,
        )
        await _create_ticket_request(
            interaction,
            request=request,
            create_ticket=self._create_ticket,
            actor_factory=self._actor_factory,
        )

    @staticmethod
    async def _send_error(
        interaction: discord.Interaction,
        message: str | None,
    ) -> None:
        await interaction.response.send_message(
            message,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def _create_ticket_request(
    interaction: discord.Interaction,
    *,
    request: TicketRequest,
    create_ticket: CreateTicket,
    actor_factory: ActorFactory,
) -> bool:
    await interaction.response.defer()
    result = await create_ticket(request, actor_factory(interaction))
    if result.success:
        return True
    await send_followup(interaction, result.response, ephemeral=True)
    return False


async def send_new_ticket_modal(
    interaction: discord.Interaction,
    store: GitHubTicketsStore,
    support,
    *,
    guild_id: int,
    create_ticket: CreateTicket,
    actor_factory: ActorFactory,
) -> None:
    if not await _check_participant(interaction, actor_factory):
        return
    teams = await store.list_teams(guild_id)
    await interaction.response.send_modal(
        NewTicketModal(
            store,
            support,
            guild_id=guild_id,
            teams=teams,
            create_ticket=create_ticket,
            actor_factory=actor_factory,
        )
    )


class RebuildConfirmation(_DashboardView):
    def __init__(
        self, support, owner_id: int, rebuild: Callable[[], Awaitable[str]]
    ) -> None:
        super().__init__()
        self._support = support
        self._owner_id = owner_id
        self._rebuild = rebuild
        self._used = False
        for label, style, callback in (
            (
                catalog_text("githubtickets.rebuild.confirm"),
                discord.ButtonStyle.danger,
                self._confirm,
            ),
            (
                catalog_text("githubtickets.rebuild.cancel"),
                discord.ButtonStyle.secondary,
                self._cancel,
            ),
        ):
            button = discord.ui.Button(label=label, style=style)
            button.callback = callback
            self.add_item(button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if (
            self._used
            or interaction.user.id != self._owner_id
            or not interaction.permissions.manage_messages
        ):
            await interaction.response.send_message(
                presentation.CANNOT_USE_ACTION, ephemeral=True
            )
            return False
        self._used = True
        self.stop()
        return True

    async def _cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(
            content=catalog_text("githubtickets.rebuild.cancelled"), view=None
        )

    async def _confirm(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(
            content=catalog_text("githubtickets.rebuild.running"), view=None
        )
        result = await self._rebuild()
        await for_bot(interaction.client).run_scoped(
            Priority.REPLY,
            ("edit-message", interaction.channel_id),
            interaction.message.edit,
            content=result,
            view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class ClearProfileConfirmation(_DashboardView):
    def __init__(
        self,
        store: GitHubTicketsStore,
        support,
        *,
        guild_id: int,
        actor_factory: ActorFactory,
        clock: Callable[[], datetime],
    ) -> None:
        super().__init__()
        self._support = support
        self._store = store
        self._guild_id = guild_id
        self._actor_factory = actor_factory
        self._clock = clock
        button = discord.ui.Button(
            label=presentation.CLEAR_PROFILE,
            style=discord.ButtonStyle.danger,
        )
        button.callback = self._clear
        self.add_item(button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _check_participant(interaction, self._actor_factory)

    async def _clear(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        actor = self._actor_factory(interaction)
        await self._store.save_profile(
            guild_id=self._guild_id,
            user_id=actor.user_id,
            github_user_id=None,
            github_username=None,
            automatic_pings=False,
            updated_at=self._clock(),
        )
        await interaction.delete_original_response()


class TeamBrowser(_DashboardView):
    PAGE_SIZE = 10

    def __init__(
        self,
        store: GitHubTicketsStore,
        support,
        *,
        guild_id: int,
        teams: Sequence[ReviewTeam],
        back_view: GitHubTicketsDashboard,
        actor_factory: ActorFactory,
        member_lookup: MemberLookup,
        member_actor_factory: MemberActorFactory,
    ) -> None:
        super().__init__()
        self._support = support
        self._store = store
        self._guild_id = guild_id
        self._teams = {team.team_id: team for team in teams[:25]}
        self._back_view = back_view
        self._actor_factory = actor_factory
        self._member_lookup = member_lookup
        self._member_actor_factory = member_actor_factory
        self._selected_team: ReviewTeam | None = None
        self._profiles: Sequence[tuple[Profile, discord.Member]] = ()
        self._page = 0

        self.team_select = discord.ui.Select(
            placeholder=presentation.SELECT_A_TEAM,
            options=[
                discord.SelectOption(label=team.name[:100], value=str(team.team_id))
                for team in teams[:25]
            ],
        )
        self.team_select.callback = self._select_team
        self.add_item(self.team_select)

        self.previous = discord.ui.Button(
            label=presentation.PREVIOUS,
            style=discord.ButtonStyle.secondary,
            disabled=True,
        )
        self.next = discord.ui.Button(
            label=presentation.NEXT,
            style=discord.ButtonStyle.secondary,
            disabled=True,
        )
        back = discord.ui.Button(
            label=presentation.BACK,
            style=discord.ButtonStyle.secondary,
        )
        self.previous.callback = self._previous_page
        self.next.callback = self._next_page
        back.callback = self._back
        self.add_item(self.previous)
        self.add_item(self.next)
        self.add_item(back)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _check_participant(interaction, self._actor_factory)

    async def _select_team(self, interaction: discord.Interaction) -> None:
        team_id = int(self.team_select.values[0])
        current_teams = {
            team.team_id: team for team in await self._store.list_teams(self._guild_id)
        }
        team = current_teams.get(team_id)
        if team is None:
            await interaction.response.send_message(
                presentation.TEAM_NO_LONGER_EXISTS,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        self._selected_team = team
        profiles = await self._store.list_profiles_for_team(self._guild_id, team_id)
        self._profiles = _visible_profiles(
            profiles,
            self._member_lookup,
            self._member_actor_factory,
        )
        self._page = 0
        await self._render(interaction)

    async def _previous_page(self, interaction: discord.Interaction) -> None:
        self._page = max(0, self._page - 1)
        await self._render(interaction)

    async def _next_page(self, interaction: discord.Interaction) -> None:
        self._page = min(self._page_count - 1, self._page + 1)
        await self._render(interaction)

    async def _back(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(
            content=catalog_text("githubtickets.ui.developer_profile"),
            view=self._back_view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @property
    def _page_count(self) -> int:
        return max(1, (len(self._profiles) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)

    async def _render(self, interaction: discord.Interaction) -> None:
        if self._selected_team is None:
            return
        page_count = self._page_count
        start = self._page * self.PAGE_SIZE
        visible_profiles = self._profiles[start : start + self.PAGE_SIZE]
        users = [_profile_line(profile, member) for profile, member in visible_profiles]
        self.previous.disabled = self._page == 0
        self.next.disabled = self._page >= page_count - 1
        await interaction.response.edit_message(
            content=presentation.team_page(
                team=self._selected_team.name,
                users=users,
                page=self._page + 1,
                page_count=page_count,
            ),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class GitHubUsernameLookupModal(_DashboardModal):
    def __init__(
        self,
        store: GitHubTicketsStore,
        support,
        *,
        guild_id: int,
        actor_factory: ActorFactory,
        member_lookup: MemberLookup,
        member_actor_factory: MemberActorFactory,
    ) -> None:
        super().__init__(title=presentation.FIND_BY_GITHUB_USERNAME)
        self._support = support
        self._store = store
        self._guild_id = guild_id
        self._actor_factory = actor_factory
        self._member_lookup = member_lookup
        self._member_actor_factory = member_actor_factory
        self.github_username = discord.ui.TextInput(
            placeholder=presentation.ENTER_GITHUB_USERNAME,
            required=True,
            max_length=presentation.MAX_GITHUB_USERNAME_LENGTH,
        )
        self.add_item(
            discord.ui.Label(
                text=presentation.GITHUB_USERNAME,
                component=self.github_username,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await _check_participant(interaction, self._actor_factory):
            return
        profiles = await self._store.search_profiles_by_github_username(
            self._guild_id,
            str(self.github_username.value),
        )
        visible = _visible_profiles(
            profiles,
            self._member_lookup,
            self._member_actor_factory,
        )
        content = "\n".join(
            _profile_line(profile, member) for profile, member in visible
        )
        await interaction.response.send_message(
            content or presentation.NO_PROFILE,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class GitHubTicketsDashboard(_DashboardView):
    def __init__(
        self,
        store: GitHubTicketsStore,
        support,
        *,
        guild_id: int,
        actor_factory: ActorFactory,
        member_lookup: MemberLookup,
        member_actor_factory: MemberActorFactory,
        resolve_github_user: ResolveGitHubUser,
        clock: Callable[[], datetime] = _utc_now,
        check_org_invite_eligibility: CheckOrgInviteEligibility | None = None,
        send_org_invite_request: SendOrgInviteRequest | None = None,
    ) -> None:
        super().__init__()
        self._support = support
        self._store = store
        self._guild_id = guild_id
        self._actor_factory = actor_factory
        self._member_lookup = member_lookup
        self._member_actor_factory = member_actor_factory
        self._resolve_github_user = resolve_github_user
        self._clock = clock
        self._check_org_invite_eligibility = check_org_invite_eligibility
        self._send_org_invite_request = send_org_invite_request
        for label, style, callback in (
            (presentation.EDIT_PROFILE, discord.ButtonStyle.secondary, self._edit_profile),
            (
                presentation.BROWSE_TEAMS,
                discord.ButtonStyle.secondary,
                self._browse_teams,
            ),
            (
                presentation.FIND_BY_GITHUB_USERNAME,
                discord.ButtonStyle.secondary,
                self._find_by_github_username,
            ),
            (presentation.CLEAR_PROFILE, discord.ButtonStyle.danger, self._clear_profile),
        ):
            button = discord.ui.Button(label=label, style=style)
            button.callback = callback
            self.add_item(button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _check_participant(interaction, self._actor_factory)

    async def send(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(
            catalog_text("githubtickets.ui.developer_profile"),
            view=self,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _edit_profile(self, interaction: discord.Interaction) -> None:
        actor = self._actor_factory(interaction)
        profile = await self._store.get_profile(self._guild_id, actor.user_id)
        await interaction.response.send_modal(
            EditProfileModal(
                self._store,
                self._support,
                guild_id=self._guild_id,
                profile=profile,
                actor_factory=self._actor_factory,
                resolve_github_user=self._resolve_github_user,
                clock=self._clock,
                check_org_invite_eligibility=self._check_org_invite_eligibility,
                send_org_invite_request=self._send_org_invite_request,
            )
        )

    async def _browse_teams(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        teams = await self._store.list_teams(self._guild_id)
        if not teams:
            await send_followup(
                interaction,
                presentation.NO_TEAMS_SYNCED,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await interaction.edit_original_response(
            content=presentation.BROWSE_TEAMS,
            view=TeamBrowser(
                self._store,
                self._support,
                guild_id=self._guild_id,
                teams=teams,
                back_view=self,
                actor_factory=self._actor_factory,
                member_lookup=self._member_lookup,
                member_actor_factory=self._member_actor_factory,
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _find_by_github_username(
        self,
        interaction: discord.Interaction,
    ) -> None:
        await interaction.response.send_modal(
            GitHubUsernameLookupModal(
                self._store,
                self._support,
                guild_id=self._guild_id,
                actor_factory=self._actor_factory,
                member_lookup=self._member_lookup,
                member_actor_factory=self._member_actor_factory,
            )
        )

    async def _clear_profile(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(
            presentation.ARE_YOU_SURE,
            view=ClearProfileConfirmation(
                self._store,
                self._support,
                guild_id=self._guild_id,
                actor_factory=self._actor_factory,
                clock=self._clock,
            ),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


_CREDENTIAL_FIELD_ERRORS = {
    "organization": "githubtickets.app.invalid_organization",
    "app_id": "githubtickets.app.invalid_app_id",
    "installation_id": "githubtickets.app.invalid_installation_id",
    "private_key": "githubtickets.app.invalid_private_key",
}


class GitHubAppSetupModal(_DashboardModal):
    def __init__(
        self,
        support,
        *,
        owner_id: int,
        is_owner: OwnerCheck,
        configure_app: ConfigureGitHubApp,
        current_organization: str | None = None,
    ) -> None:
        super().__init__(title=catalog_text("githubtickets.app.configure"))
        self._support = support
        self._owner_id = owner_id
        self._is_owner = is_owner
        self._configure_app = configure_app

        self.organization = discord.ui.TextInput(
            default=current_organization or "GTNewHorizons",
            placeholder=catalog_text("githubtickets.app.organization_placeholder"),
            required=True,
            max_length=100,
        )
        self.app_id = discord.ui.TextInput(
            placeholder=catalog_text("githubtickets.app.app_id_placeholder"),
            required=True,
            max_length=32,
        )
        self.installation_id = discord.ui.TextInput(
            placeholder=catalog_text("githubtickets.app.installation_id_placeholder"),
            required=True,
            max_length=32,
        )
        self.private_key = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            placeholder=catalog_text("githubtickets.app.private_key_placeholder"),
            required=True,
            max_length=4000,
        )
        self.add_item(
            discord.ui.Label(
                text=catalog_text("githubtickets.app.organization"),
                component=self.organization,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=catalog_text("githubtickets.app.app_id"),
                component=self.app_id,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=catalog_text("githubtickets.app.installation_id"),
                component=self.installation_id,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=catalog_text("githubtickets.app.private_key"),
                description=catalog_text("githubtickets.app.private_key_description"),
                component=self.private_key,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self._owner_id or not await self._is_owner(
            interaction.user
        ):
            await interaction.response.send_message(
                presentation.CANNOT_USE_ACTION,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            credentials = await asyncio.to_thread(
                parse_github_app_credentials,
                organization=str(self.organization.value or ""),
                app_id=str(self.app_id.value or ""),
                installation_id=str(self.installation_id.value or ""),
                private_key_pem=str(self.private_key.value or ""),
            )
        except InvalidGitHubAppCredentials as error:
            key = _CREDENTIAL_FIELD_ERRORS.get(
                error.field or "",
                "githubtickets.app.verify_failed",
            )
            await send_followup(
                interaction,
                catalog_text(key),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        try:
            await self._configure_app(credentials)
        except (GitHubRequestError, InvalidGitHubAppCredentials):
            await send_followup(
                interaction,
                catalog_text("githubtickets.app.verify_failed"),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await send_followup(
            interaction,
            catalog_text(
                "githubtickets.app.configured",
                organization=credentials.organization,
            ),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class GitHubAppSetupView(_DashboardView):
    def __init__(
        self,
        support,
        *,
        owner_id: int,
        is_owner: OwnerCheck,
        configure_app: ConfigureGitHubApp,
        clear_app: ClearGitHubApp,
        current_organization: str | None = None,
    ) -> None:
        super().__init__()
        self._support = support
        self._owner_id = owner_id
        self._is_owner = is_owner
        self._configure_app = configure_app
        self._clear_app = clear_app
        self._current_organization = current_organization

        configure_button = discord.ui.Button(
            label=catalog_text("githubtickets.app.configure"),
            style=discord.ButtonStyle.primary,
        )
        configure_button.callback = self._open_modal
        self.add_item(configure_button)

        if current_organization is not None:
            clear_button = discord.ui.Button(
                label=catalog_text("githubtickets.app.clear"),
                style=discord.ButtonStyle.danger,
            )
            clear_button.callback = self._clear_credentials
            self.add_item(clear_button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self._owner_id and await self._is_owner(
            interaction.user
        ):
            return True
        await interaction.response.send_message(
            presentation.CANNOT_USE_ACTION,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return False

    async def _open_modal(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            GitHubAppSetupModal(
                self._support,
                owner_id=self._owner_id,
                is_owner=self._is_owner,
                configure_app=self._configure_app,
                current_organization=self._current_organization,
            )
        )

    async def _clear_credentials(self, interaction: discord.Interaction) -> None:
        await self._clear_app()
        self._current_organization = None
        await interaction.response.edit_message(
            content=catalog_text("githubtickets.app.status_not_configured"),
            view=None,
        )
        await send_followup(
            interaction,
            catalog_text("githubtickets.app.cleared"),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
