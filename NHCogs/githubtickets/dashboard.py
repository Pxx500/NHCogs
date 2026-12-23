from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol

import discord

from NHCogs.command_reply import INTERACTIVE_VIEW_TIMEOUT_SECONDS, send_followup
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as catalog_text

from . import presentation
from .coordinator import SELF_REVIEW_DENIED, TicketActor, TicketRequest, TicketResult
from .credentials import InvalidGitHubAppCredentials, parse_github_app_credentials
from .github_app import (
    GitHubAppClient,
    GitHubAppCredentials,
    GitHubRequestError,
    GitHubUser,
)
from .models import (
    GitHubAccountAlreadyLinked,
    GitHubAccountAlreadyVerified,
    Profile,
    ReviewTeam,
    RoutingMode,
)
from .store import GitHubTicketsStore

CreateTicket = Callable[[TicketRequest, TicketActor], Awaitable[TicketResult]]
GetGitHubClient = Callable[[], Awaitable[GitHubAppClient | None]]
BeginUnverifiedLink = Callable[[int, int], Callable[[], bool]]
class StartDeviceFlow(Protocol):
    def __call__(
        self,
        interaction: discord.Interaction,
        *,
        on_linked: Callable[[], Awaitable[None]] | None = None,
    ) -> Awaitable[None]: ...
ActorFactory = Callable[[discord.Interaction], TicketActor]
MemberLookup = Callable[[int], discord.Member | None]
MemberActorFactory = Callable[[discord.Member], TicketActor]
OwnerCheck = Callable[[Any], Awaitable[bool]]
ConfigureGitHubApp = Callable[[GitHubAppCredentials], Awaitable[None]]
ClearGitHubApp = Callable[[], Awaitable[None]]
CheckOrgInviteEligibility = Callable[[int, int, str], Awaitable[str | None]]
SendOrgInviteRequest = Callable[[int, int, str, str], Awaitable[str]]
log = logging.getLogger("red.NHCogs.GitHubTickets")
_DEVICE_FLOW_MAX_DURATION = timedelta(minutes=14)
_DEVICE_FLOW_MAX_CONSECUTIVE_ERRORS = 5
_EXPIRED_INTERACTION_CODES = frozenset({10008, 10015, 50027})


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


async def _run_best_effort(
    callback: Callable[[], Awaitable[None]] | None,
    *,
    action: str,
) -> None:
    if callback is None:
        return
    try:
        await callback()
    except asyncio.CancelledError:
        raise
    except Exception:
        log.warning("GitHub Tickets %s failed", action, exc_info=True)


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
    *,
    guild_id: int | None = None,
) -> None:
    effective_guild_id = (
        interaction.guild_id if interaction.guild_id is not None else guild_id
    )
    await support.report_operational_error(
        guild_id=effective_guild_id,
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
            guild_id=effective_guild_id,
            source="GitHubTickets",
            action="dashboard error feedback",
            error=feedback_error,
            channel_id=getattr(interaction, "channel_id", None),
        )


class _DashboardView(discord.ui.View):
    def __init__(self, *, timeout: float | None = INTERACTIVE_VIEW_TIMEOUT_SECONDS) -> None:
        super().__init__(timeout=timeout)

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        _item: discord.ui.Item,
    ) -> None:
        await _send_interaction_failure(
            interaction,
            error,
            self._support,
            guild_id=getattr(self, "_guild_id", None),
        )


class _DashboardModal(discord.ui.Modal):
    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
    ) -> None:
        await _send_interaction_failure(
            interaction,
            error,
            self._support,
            guild_id=getattr(self, "_guild_id", None),
        )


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
            github_username=presentation.linked_github_username(
                profile.github_username, verified=profile.github_verified
            ),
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
        github_verified=profile.github_verified if profile is not None else True,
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


class DeviceFlowView(_DashboardView):
    def __init__(
        self,
        support,
        *,
        user_id: int,
        verification_uri: str,
        actor_factory: ActorFactory,
        on_invalidate: Callable[[], None],
        on_cancel: Callable[[], Awaitable[None]],
        timeout: float = _DEVICE_FLOW_MAX_DURATION.total_seconds(),
    ) -> None:
        super().__init__(timeout=timeout)
        self._support = support
        self._user_id = user_id
        self._actor_factory = actor_factory
        self._on_invalidate = on_invalidate
        self._on_cancel = on_cancel

        self.add_item(
            discord.ui.Button(
                label=catalog_text("githubtickets.device_flow.open_github"),
                style=discord.ButtonStyle.link,
                url=verification_uri,
            )
        )
        cancel_button = discord.ui.Button(
            label=catalog_text("githubtickets.device_flow.cancel"),
            style=discord.ButtonStyle.secondary,
        )
        cancel_button.callback = self._cancel
        self.add_item(cancel_button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self._user_id:
            await interaction.response.send_message(
                presentation.CANNOT_USE_ACTION,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return False
        return await _check_participant(interaction, self._actor_factory)

    async def _cancel(self, interaction: discord.Interaction) -> None:
        self.stop()
        self._on_invalidate()
        try:
            await interaction.response.edit_message(
                content=catalog_text("githubtickets.device_flow.cancelled"),
                view=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        finally:
            await self._on_cancel()


class DeviceFlowManager:
    def __init__(self) -> None:
        self._closed = False
        self._next_gen = 0
        self._generations: dict[tuple[int, int], int] = {}
        self._tasks: dict[tuple[int, int], asyncio.Task[None]] = {}
        self._pending_links: dict[tuple[int, int], int] = {}

    def begin_unverified_link(self, guild_id: int, user_id: int) -> Callable[[], bool]:
        """Track an unverified link while its account is looked up.

        The returned callable must be called right before saving. It returns ``False``
        when the profile was cleared, the member left or a newer attempt started.
        """
        key = (guild_id, user_id)
        self._next_gen += 1
        generation = self._next_gen
        self._pending_links[key] = generation

        def claim() -> bool:
            if self._closed or self._pending_links.get(key) != generation:
                return False
            del self._pending_links[key]
            return True

        return claim

    def _is_active(self, guild_id: int, user_id: int, generation: int) -> bool:
        return (
            not self._closed
            and self._generations.get((guild_id, user_id)) == generation
        )

    def invalidate(
        self,
        guild_id: int,
        user_id: int,
        *,
        generation: int | None = None,
    ) -> asyncio.Task[None] | None:
        key = (guild_id, user_id)
        if generation is not None and self._generations.get(key) != generation:
            return None
        if generation is None:
            self._pending_links.pop(key, None)
        self._generations.pop(key, None)
        task = self._tasks.pop(key, None)
        if task is not None and not task.done():
            task.cancel()
        return task

    async def cancel(
        self,
        guild_id: int,
        user_id: int,
        *,
        generation: int | None = None,
    ) -> None:
        task = self.invalidate(guild_id, user_id, generation=generation)
        if task is not None:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

    async def cancel_user(self, user_id: int) -> None:
        keys = [
            key
            for key in set(self._generations) | set(self._tasks) | set(self._pending_links)
            if key[1] == user_id
        ]
        tasks = [
            task
            for guild_id, uid in keys
            if (task := self.invalidate(guild_id, uid)) is not None
        ]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self) -> None:
        self._closed = True
        self._generations.clear()
        self._pending_links.clear()
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    async def _update_prompt(
        interaction: discord.Interaction,
        message_id: int | None,
        content: str,
        *,
        next_view: discord.ui.View | None = None,
    ) -> None:
        allowed = discord.AllowedMentions.none()
        if message_id is None:
            kwargs: dict[str, Any] = {
                "ephemeral": True,
                "allowed_mentions": allowed,
            }
            if next_view is not None:
                kwargs["view"] = next_view
            await send_followup(interaction, content, **kwargs)
            return
        try:
            await for_bot(interaction.client).run_interaction_reply(
                interaction.followup.edit_message,
                message_id,
                content=content,
                view=next_view,
                allowed_mentions=allowed,
            )
        except discord.NotFound:
            pass
        except discord.HTTPException as error:
            if getattr(error, "code", None) in _EXPIRED_INTERACTION_CODES:
                return
            log.warning(
                "GitHub Tickets device flow follow-up edit failed (status=%s, code=%s)",
                getattr(error, "status", None),
                getattr(error, "code", None),
            )

    @staticmethod
    async def _notify_linked(on_linked: Callable[[], Awaitable[None]] | None) -> None:
        await _run_best_effort(
            on_linked,
            action="dashboard refresh after account link",
        )

    @staticmethod
    async def _build_linked_outcome(
        *,
        support,
        user_id: int,
        gh_user: Any,
        actor_factory: ActorFactory,
        check_org_invite_eligibility: CheckOrgInviteEligibility | None,
        send_org_invite_request: SendOrgInviteRequest | None,
        is_active: Callable[[], bool],
    ) -> tuple[str, discord.ui.View | None]:
        organization: str | None = None
        if (
            is_active()
            and check_org_invite_eligibility is not None
            and send_org_invite_request is not None
        ):
            organization = await check_org_invite_eligibility(
                user_id, gh_user.user_id, gh_user.login
            )
        if organization is not None and send_org_invite_request is not None:
            content = catalog_text(
                "githubtickets.device_flow.linked_with_invite",
                github_username=gh_user.login,
                organization=organization,
            )
            next_view = OrgInviteRequestView(
                support,
                user_id=user_id,
                github_user_id=gh_user.user_id,
                github_login=gh_user.login,
                organization=organization,
                actor_factory=actor_factory,
                send_request=send_org_invite_request,
            )
            return content, next_view
        return (
            catalog_text(
                "githubtickets.device_flow.linked",
                github_username=gh_user.login,
            ),
            None,
        )

    @classmethod
    async def _complete_authorization(
        cls,
        *,
        interaction: discord.Interaction,
        message_id: int | None,
        guild_id: int,
        user_id: int,
        store: GitHubTicketsStore,
        support,
        client: GitHubAppClient,
        access_token: str,
        actor_factory: ActorFactory,
        clock: Callable[[], datetime],
        check_org_invite_eligibility: CheckOrgInviteEligibility | None,
        send_org_invite_request: SendOrgInviteRequest | None,
        is_active: Callable[[], bool],
        on_linked: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        if not is_active():
            return
        content: str | None = None
        next_view: discord.ui.View | None = None
        try:
            gh_user = await client.get_authenticated_user(access_token)
        except GitHubRequestError:
            content = catalog_text("githubtickets.device_flow.unavailable")
        else:
            if not is_active():
                return
            if not actor_factory(interaction).can_participate:
                content = presentation.CANNOT_USE_ACTION
            else:
                try:
                    await store.link_verified_github_account(
                        guild_id=guild_id,
                        user_id=user_id,
                        github_user_id=gh_user.user_id,
                        github_username=gh_user.login,
                        updated_at=clock(),
                    )
                except GitHubAccountAlreadyLinked:
                    content = presentation.GITHUB_ACCOUNT_ALREADY_LINKED
                else:
                    if is_active():
                        await cls._notify_linked(on_linked)
                    content, next_view = await cls._build_linked_outcome(
                        support=support,
                        user_id=user_id,
                        gh_user=gh_user,
                        actor_factory=actor_factory,
                        check_org_invite_eligibility=check_org_invite_eligibility,
                        send_org_invite_request=send_org_invite_request,
                        is_active=is_active,
                    )
        if content is not None and is_active():
            await cls._update_prompt(
                interaction,
                message_id,
                content,
                next_view=next_view,
            )

    async def _poll_until_terminal(
        self,
        *,
        client: GitHubAppClient,
        device_code: str,
        initial_interval: int,
        deadline: datetime,
        clock: Callable[[], datetime],
        sleep: Callable[[float], Awaitable[object]],
    ) -> tuple[str, str | None]:
        interval = initial_interval
        next_wait = float(interval)
        consecutive_errors = 0
        while True:
            remaining = (deadline - clock()).total_seconds()
            if remaining <= 0:
                break
            await sleep(min(next_wait, remaining))
            if clock() >= deadline:
                break
            try:
                result = await client.poll_device_flow_token(
                    device_code,
                    current_interval=interval,
                )
            except GitHubRequestError as error:
                if not error.retryable:
                    return "error", None
                consecutive_errors += 1
                if consecutive_errors >= _DEVICE_FLOW_MAX_CONSECUTIVE_ERRORS:
                    return "error", None
                next_wait = float(interval)
                if error.retry_at is not None:
                    next_wait = max(
                        next_wait, (error.retry_at - clock()).total_seconds()
                    )
                continue
            if result.status == "pending":
                consecutive_errors = 0
                interval = result.interval_seconds or interval
                next_wait = float(interval)
                continue
            return result.status, result.access_token
        return "expired", None

    async def _reserve_and_open_session(
        self,
        interaction: discord.Interaction,
        *,
        guild_id: int,
        user_id: int,
        get_github_client: GetGitHubClient,
    ) -> tuple[int, GitHubAppClient, Any] | None:
        allowed = discord.AllowedMentions.none()
        if self._closed:
            await send_followup(
                interaction,
                catalog_text("githubtickets.device_flow.unavailable"),
                ephemeral=True,
                allowed_mentions=allowed,
            )
            return None

        key = (guild_id, user_id)
        previous_task = self.invalidate(guild_id, user_id)
        self._next_gen += 1
        generation = self._next_gen
        self._generations[key] = generation
        await self._await_tasks((previous_task,) if previous_task is not None else ())
        if not self._is_active(guild_id, user_id, generation):
            return None

        error_message: str | None = None
        result: tuple[int, GitHubAppClient, Any] | None = None
        client = await get_github_client()
        if self._is_active(guild_id, user_id, generation):
            if client is None:
                error_message = presentation.GITHUB_NOT_CONFIGURED
            else:
                try:
                    session = await client.start_device_flow()
                except GitHubRequestError:
                    error_message = catalog_text("githubtickets.device_flow.unavailable")
                else:
                    if self._is_active(guild_id, user_id, generation):
                        result = (generation, client, session)
        if error_message is not None and self._is_active(guild_id, user_id, generation):
            self.invalidate(guild_id, user_id, generation=generation)
            await send_followup(
                interaction,
                error_message,
                ephemeral=True,
                allowed_mentions=allowed,
            )
        return result

    @staticmethod
    async def _await_tasks(tasks: Sequence[asyncio.Task[None]]) -> None:
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

    def _make_cancel_callbacks(
        self, guild_id: int, user_id: int, generation: int
    ) -> tuple[Callable[[], None], Callable[[], Awaitable[None]]]:
        cancelled_tasks: list[asyncio.Task[None]] = []

        def on_invalidate() -> None:
            task = self.invalidate(guild_id, user_id, generation=generation)
            if task is not None:
                cancelled_tasks.append(task)

        async def on_cancel() -> None:
            tasks = list(cancelled_tasks)
            cancelled_tasks.clear()
            pending = self.invalidate(guild_id, user_id, generation=generation)
            if pending is not None:
                tasks.append(pending)
            await self._await_tasks(tasks)

        return on_invalidate, on_cancel

    async def start(
        self,
        interaction: discord.Interaction,
        *,
        guild_id: int,
        store: GitHubTicketsStore,
        support,
        actor_factory: ActorFactory,
        get_github_client: GetGitHubClient,
        clock: Callable[[], datetime] = _utc_now,
        check_org_invite_eligibility: CheckOrgInviteEligibility | None = None,
        send_org_invite_request: SendOrgInviteRequest | None = None,
        on_linked: Callable[[], Awaitable[None]] | None = None,
        sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    ) -> None:
        if not await _check_participant(interaction, actor_factory):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        user_id = actor_factory(interaction).user_id
        opened = await self._reserve_and_open_session(
            interaction,
            guild_id=guild_id,
            user_id=user_id,
            get_github_client=get_github_client,
        )
        if opened is None:
            return
        generation, client, session = opened
        key = (guild_id, user_id)
        started_at = clock()
        deadline = min(session.expires_at, started_at + _DEVICE_FLOW_MAX_DURATION)
        minutes = max(1, round((deadline - started_at).total_seconds() / 60))
        on_invalidate, on_cancel = self._make_cancel_callbacks(
            guild_id, user_id, generation
        )
        view = DeviceFlowView(
            support,
            user_id=user_id,
            verification_uri=session.verification_uri,
            actor_factory=actor_factory,
            on_invalidate=on_invalidate,
            on_cancel=on_cancel,
            timeout=max(1.0, (deadline - started_at).total_seconds()),
        )
        try:
            message = await send_followup(
                interaction,
                catalog_text(
                    "githubtickets.device_flow.prompt",
                    code=session.user_code,
                    minutes=minutes,
                ),
                view=view,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
                wait=True,
            )
        except Exception:
            self.invalidate(guild_id, user_id, generation=generation)
            raise
        if not self._is_active(guild_id, user_id, generation):
            view.stop()
            return

        message_id = getattr(message, "id", None)
        terminal_messages = {
            "expired": "githubtickets.device_flow.expired",
            "denied": "githubtickets.device_flow.denied",
            "error": "githubtickets.device_flow.unavailable",
        }

        def is_active() -> bool:
            return self._is_active(guild_id, user_id, generation)

        async def poll_loop() -> None:
            try:
                status, access_token = await self._poll_until_terminal(
                    client=client,
                    device_code=session.device_code,
                    initial_interval=session.interval_seconds,
                    deadline=deadline,
                    clock=clock,
                    sleep=sleep,
                )
                view.stop()
                if not is_active():
                    return
                if status == "authorized" and access_token:
                    await self._complete_authorization(
                        interaction=interaction,
                        message_id=message_id,
                        guild_id=guild_id,
                        user_id=user_id,
                        store=store,
                        support=support,
                        client=client,
                        access_token=access_token,
                        actor_factory=actor_factory,
                        clock=clock,
                        check_org_invite_eligibility=check_org_invite_eligibility,
                        send_org_invite_request=send_org_invite_request,
                        is_active=is_active,
                        on_linked=on_linked,
                    )
                    return
                message_key = terminal_messages.get(
                    status, "githubtickets.device_flow.unavailable"
                )
                await self._update_prompt(
                    interaction, message_id, catalog_text(message_key)
                )
            except asyncio.CancelledError:
                view.stop()
                raise
            except Exception as error:
                view.stop()
                log.exception("GitHub Tickets device flow polling failed")
                await support.report_operational_error(
                    guild_id=guild_id,
                    source="GitHubTickets",
                    action="github device flow",
                    error=error,
                    channel_id=getattr(interaction, "channel_id", None),
                )
                if is_active():
                    await self._update_prompt(
                        interaction, message_id, presentation.COULD_NOT_COMPLETE_ACTION
                    )

        task = asyncio.create_task(
            poll_loop(),
            name=f"github-device-flow-{guild_id}-{user_id}",
        )
        self._tasks[key] = task

        def _cleanup(completed: asyncio.Task[None]) -> None:
            if (
                self._tasks.get(key) is completed
                and self._generations.get(key) == generation
            ):
                self._tasks.pop(key, None)
                self._generations.pop(key, None)

        task.add_done_callback(_cleanup)


class EditProfileModal(_DashboardModal):
    def __init__(
        self,
        store: GitHubTicketsStore,
        support,
        *,
        guild_id: int,
        profile: Profile | None,
        actor_factory: ActorFactory,
        clock: Callable[[], datetime],
        on_updated: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__(title=presentation.PING_SETTINGS)
        self._support = support
        self._store = store
        self._guild_id = guild_id
        self._profile = profile
        self._actor_factory = actor_factory
        self._clock = clock
        self._on_updated = on_updated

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
                text=presentation.PING_PREFERENCES,
                description=presentation.PING_PREFERENCES_DESCRIPTION,
                component=self.ping_preferences,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await _check_participant(interaction, self._actor_factory):
            return
        await interaction.response.defer()
        actor = self._actor_factory(interaction)
        selected_pings = set(self.ping_preferences.values)
        await self._store.update_profile_ping_preferences(
            guild_id=self._guild_id,
            user_id=actor.user_id,
            automatic_pings="automatic_pings" in selected_pings,
            notify_pr_reviews="notify_pr_reviews" in selected_pings,
            notify_pr_review_comments="notify_pr_review_comments" in selected_pings,
            notify_author_pushes="notify_author_pushes" in selected_pings,
            updated_at=self._clock(),
        )
        await _run_best_effort(
            self._on_updated,
            action="dashboard refresh after ping settings update",
        )


class LinkUnverifiedGitHubModal(_DashboardModal):
    def __init__(
        self,
        store: GitHubTicketsStore,
        support,
        *,
        guild_id: int,
        actor_factory: ActorFactory,
        get_github_client: GetGitHubClient,
        begin_link: BeginUnverifiedLink,
        clock: Callable[[], datetime],
        on_linked: Callable[[], Awaitable[None]],
    ) -> None:
        super().__init__(title=presentation.LINK_WITHOUT_VERIFICATION)
        self._support = support
        self._store = store
        self._guild_id = guild_id
        self._actor_factory = actor_factory
        self._get_github_client = get_github_client
        self._begin_link = begin_link
        self._clock = clock
        self._on_linked = on_linked
        self.github_username = discord.ui.TextInput(
            placeholder=presentation.ENTER_GITHUB_USERNAME,
            required=True,
            max_length=presentation.MAX_GITHUB_USERNAME_LENGTH,
        )
        self.add_item(
            discord.ui.Label(
                text=presentation.GITHUB_USERNAME,
                description=catalog_text("githubtickets.unverified_link.description"),
                component=self.github_username,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await _check_participant(interaction, self._actor_factory):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        content = await self._link(interaction)
        await send_followup(
            interaction,
            content,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _link(self, interaction: discord.Interaction) -> str:
        claim_link = self._begin_link(
            self._guild_id, self._actor_factory(interaction).user_id
        )
        client = await self._get_github_client()
        if client is None:
            return presentation.GITHUB_NOT_CONFIGURED
        try:
            github_user = await client.get_user(str(self.github_username.value or ""))
        except GitHubRequestError:
            return catalog_text("githubtickets.unverified_link.unavailable")
        if github_user is None:
            return catalog_text("githubtickets.unverified_link.not_found")
        return await self._save(interaction, github_user, claim_link)

    async def _save(
        self,
        interaction: discord.Interaction,
        github_user: GitHubUser,
        claim_link: Callable[[], bool],
    ) -> str:
        actor = self._actor_factory(interaction)
        if not actor.can_participate:
            return presentation.CANNOT_USE_ACTION
        if not claim_link():
            return catalog_text("githubtickets.unverified_link.cancelled")
        try:
            await self._store.link_unverified_github_account(
                guild_id=self._guild_id,
                user_id=actor.user_id,
                github_user=github_user,
                updated_at=self._clock(),
            )
        except GitHubAccountAlreadyLinked:
            return catalog_text("githubtickets.unverified_link.already_linked")
        except GitHubAccountAlreadyVerified:
            return catalog_text("githubtickets.unverified_link.already_verified")
        await _run_best_effort(
            self._on_linked,
            action="dashboard refresh after unverified account link",
        )
        return catalog_text(
            "githubtickets.unverified_link.linked", github_username=github_user.login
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
            max_values=max(1, len(visible_teams)),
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


class OnboardingBackfillView(_DashboardView):
    def __init__(
        self,
        support,
        *,
        guild_id: int,
        owner_id: int,
        count: int,
        on_confirm: Callable[[discord.Interaction], Awaitable[None]],
    ) -> None:
        super().__init__()
        self._support = support
        self._guild_id = guild_id
        self._owner_id = owner_id
        self._on_confirm = on_confirm
        self._used = False
        for label, style, callback in (
            (
                catalog_text("githubtickets.onboarding.backfill_confirm", count=count),
                discord.ButtonStyle.primary,
                self._confirm,
            ),
            (
                catalog_text("githubtickets.onboarding.backfill_skip"),
                discord.ButtonStyle.secondary,
                self._skip,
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
                presentation.CANNOT_USE_ACTION,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return False
        self._used = True
        self.stop()
        return True

    async def _skip(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(
            content=catalog_text("githubtickets.onboarding.backfill_cancelled"),
            view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _confirm(self, interaction: discord.Interaction) -> None:
        await self._on_confirm(interaction)


class ClearProfileConfirmation(_DashboardView):
    def __init__(
        self,
        store: GitHubTicketsStore,
        support,
        *,
        guild_id: int,
        actor_factory: ActorFactory,
        clock: Callable[[], datetime],
        on_profile_cleared: Callable[[int, int], Awaitable[None]] | None = None,
        on_updated: Callable[[], Awaitable[None]] | None = None,
        user_id: int | None = None,
    ) -> None:
        super().__init__()
        self._support = support
        self._store = store
        self._guild_id = guild_id
        self._actor_factory = actor_factory
        self._clock = clock
        self._on_profile_cleared = on_profile_cleared
        self._on_updated = on_updated
        self._user_id = user_id
        button = discord.ui.Button(
            label=presentation.CLEAR_PROFILE,
            style=discord.ButtonStyle.danger,
        )
        button.callback = self._clear
        self.add_item(button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self._user_id is not None and interaction.user.id != self._user_id:
            await interaction.response.send_message(
                presentation.CANNOT_USE_ACTION,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return False
        return await _check_participant(interaction, self._actor_factory)

    async def _clear(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        actor = self._actor_factory(interaction)
        if self._on_profile_cleared is not None:
            await self._on_profile_cleared(self._guild_id, actor.user_id)
        await self._store.save_profile(
            guild_id=self._guild_id,
            user_id=actor.user_id,
            github_user_id=None,
            github_username=None,
            automatic_pings=False,
            updated_at=self._clock(),
        )
        try:
            await interaction.delete_original_response()
        except (discord.NotFound, discord.HTTPException, OSError, asyncio.TimeoutError):
            pass
        await _run_best_effort(
            self._on_updated,
            action="dashboard refresh after profile clear",
        )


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
        user_id: int | None = None,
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
        self._user_id = user_id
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
        if self._user_id is not None and interaction.user.id != self._user_id:
            await interaction.response.send_message(
                presentation.CANNOT_USE_ACTION,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return False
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
        actor = self._actor_factory(interaction)
        async with self._back_view._view_lock:
            self._back_view._browsing_teams = False
            content = await self._back_view.render_content(actor.user_id)
            if self._back_view.is_finished():
                self.stop()
                next_view: discord.ui.View | None = None
            else:
                next_view = self._back_view
            await interaction.response.edit_message(
                content=content,
                view=next_view,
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
        start_device_flow: StartDeviceFlow,
        get_github_client: GetGitHubClient,
        begin_unverified_link: BeginUnverifiedLink,
        on_profile_cleared: Callable[[int, int], Awaitable[None]] | None = None,
        clock: Callable[[], datetime] = _utc_now,
        bot: Any = None,
        user_id: int | None = None,
        guild_name: str | None = None,
        intro: str | None = None,
        is_eligible: Callable[[int], bool] | None = None,
    ) -> None:
        super().__init__()
        self._support = support
        self._store = store
        self._guild_id = guild_id
        self._actor_factory = actor_factory
        self._member_lookup = member_lookup
        self._member_actor_factory = member_actor_factory
        self._start_device_flow = start_device_flow
        self._get_github_client = get_github_client
        self._begin_unverified_link = begin_unverified_link
        self._on_profile_cleared = on_profile_cleared
        self._clock = clock
        self._bot = bot
        self._user_id = user_id
        self._guild_name = guild_name
        self._is_eligible = is_eligible
        self._origin_interaction: discord.Interaction | None = None
        self._dm_message: discord.Message | None = None
        self._intro: str | None = intro
        self._view_lock = asyncio.Lock()
        self._browsing_teams = False
        self._link_button = discord.ui.Button(
            label=presentation.LINK_GITHUB,
            style=discord.ButtonStyle.primary,
            row=0,
        )
        self._link_button.callback = self._link_github
        self.add_item(self._link_button)
        for label, style, callback in (
            (
                presentation.PING_SETTINGS,
                discord.ButtonStyle.secondary,
                self._edit_profile,
            ),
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
        ):
            button = discord.ui.Button(label=label, style=style, row=1)
            button.callback = callback
            self.add_item(button)
        self._clear_button = discord.ui.Button(
            label=presentation.CLEAR_PROFILE,
            style=discord.ButtonStyle.danger,
            row=1,
        )
        self._clear_button.callback = self._clear_profile
        self.add_item(self._clear_button)
        self._link_unverified_button = discord.ui.Button(
            label=presentation.LINK_WITHOUT_VERIFICATION,
            style=discord.ButtonStyle.secondary,
            row=0,
        )
        self._link_unverified_button.callback = self._link_unverified_github
        self.add_item(self._link_unverified_button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self._user_id is not None and interaction.user.id != self._user_id:
            await interaction.response.send_message(
                presentation.CANNOT_USE_ACTION,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return False
        return await _check_participant(interaction, self._actor_factory)

    async def _render_state(
        self,
        user_id: int,
        *,
        max_length: int = presentation.DISCORD_MESSAGE_LIMIT,
    ) -> str:
        profile = await self._store.get_profile(self._guild_id, user_id)
        teams = (
            await self._store.list_teams_for_profile(self._guild_id, profile)
            if profile is not None
            else ()
        )
        if profile is None or not profile.github_username:
            self._link_button.label = presentation.LINK_GITHUB
            self._link_button.style = discord.ButtonStyle.primary
        elif not profile.github_verified:
            self._link_button.label = presentation.VERIFY_GITHUB
            self._link_button.style = discord.ButtonStyle.primary
        else:
            self._link_button.label = presentation.CHANGE_GITHUB
            self._link_button.style = discord.ButtonStyle.secondary
        self._link_unverified_button.disabled = (
            profile is not None and profile.github_verified
        )
        self._clear_button.disabled = profile is None
        if profile is None:
            return presentation.profile_dashboard_summary(
                has_profile=False,
                guild_name=self._guild_name,
                max_length=max_length,
            )
        return presentation.profile_dashboard_summary(
            has_profile=True,
            github_username=profile.github_username,
            github_verified=profile.github_verified,
            teams=tuple(team.name for team in teams),
            automatic_pings=profile.automatic_pings,
            notify_pr_reviews=profile.notify_pr_reviews,
            notify_pr_review_comments=profile.notify_pr_review_comments,
            notify_author_pushes=profile.notify_author_pushes,
            guild_name=self._guild_name,
            max_length=max_length,
        )

    async def render_content(self, user_id: int) -> str:
        if self._intro:
            budget = max(
                1, presentation.DISCORD_MESSAGE_LIMIT - len(self._intro) - 2
            )
            summary = await self._render_state(user_id, max_length=budget)
            return f"{self._intro}\n\n{summary}"
        return await self._render_state(user_id)

    def _can_refresh(self, user_id: int) -> bool:
        if self.is_finished() or self._browsing_teams:
            return False
        return self._is_eligible is None or self._is_eligible(user_id)

    def attach_dm_message(self, message: discord.Message | None) -> None:
        self._dm_message = message

    async def refresh(self, user_id: int) -> None:
        async with self._view_lock:
            if not self._can_refresh(user_id):
                return
            content = await self.render_content(user_id)
            allowed = discord.AllowedMentions.none()
            if self._dm_message is not None and self._bot is not None:
                dm_message = self._dm_message

                async def publish_dm() -> None:
                    if not self._can_refresh(user_id):
                        return
                    await dm_message.edit(
                        content=content,
                        view=self,
                        allowed_mentions=allowed,
                    )

                try:
                    await for_bot(self._bot).run_scoped(
                        Priority.REPLY,
                        ("edit-message", dm_message.channel.id),
                        publish_dm,
                    )
                except discord.NotFound:
                    pass
                except discord.HTTPException as error:
                    log.warning(
                        "GitHub Tickets DM dashboard refresh failed (status=%s, code=%s)",
                        getattr(error, "status", None),
                        getattr(error, "code", None),
                    )
                except (OSError, asyncio.TimeoutError) as error:
                    log.warning(
                        "GitHub Tickets DM dashboard refresh failed (%s)",
                        type(error).__name__,
                    )
            elif self._origin_interaction is not None:
                origin = self._origin_interaction

                async def publish_interaction() -> None:
                    if not self._can_refresh(user_id):
                        return
                    await origin.edit_original_response(
                        content=content,
                        view=self,
                        allowed_mentions=allowed,
                    )

                try:
                    await for_bot(origin.client).run_interaction_reply(
                        publish_interaction
                    )
                except discord.NotFound:
                    pass
                except discord.HTTPException as error:
                    if getattr(error, "code", None) in _EXPIRED_INTERACTION_CODES:
                        return
                    log.warning(
                        "GitHub Tickets dashboard refresh failed (status=%s, code=%s)",
                        getattr(error, "status", None),
                        getattr(error, "code", None),
                    )
                except (OSError, asyncio.TimeoutError) as error:
                    log.warning(
                        "GitHub Tickets dashboard refresh failed (%s)",
                        type(error).__name__,
                    )

    async def send(self, interaction: discord.Interaction) -> None:
        actor = self._actor_factory(interaction)
        self._origin_interaction = interaction
        content = await self.render_content(actor.user_id)
        await interaction.response.send_message(
            content,
            view=self,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def send_dm(
        self,
        destination,
        user_id: int,
        *,
        intro: str | None = None,
        priority: Priority = Priority.REPLY,
        bot: Any = None,
    ) -> discord.Message:
        target_bot = bot if bot is not None else self._bot
        if target_bot is None:
            raise ValueError("bot is required to send DM dashboard")
        if self._bot is None:
            self._bot = target_bot
        self._intro = intro
        content = await self.render_content(user_id)
        message = await for_bot(target_bot).send_message(
            priority,
            destination,
            content,
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        self._dm_message = message
        return message

    async def _link_github(self, interaction: discord.Interaction) -> None:
        actor = self._actor_factory(interaction)
        await self._start_device_flow(
            interaction,
            on_linked=lambda: self.refresh(actor.user_id),
        )

    async def _link_unverified_github(self, interaction: discord.Interaction) -> None:
        actor = self._actor_factory(interaction)
        await interaction.response.send_modal(
            LinkUnverifiedGitHubModal(
                self._store,
                self._support,
                guild_id=self._guild_id,
                actor_factory=self._actor_factory,
                get_github_client=self._get_github_client,
                begin_link=self._begin_unverified_link,
                clock=self._clock,
                on_linked=lambda: self.refresh(actor.user_id),
            )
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
                clock=self._clock,
                on_updated=lambda: self.refresh(actor.user_id),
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
        async with self._view_lock:
            if self.is_finished():
                return
            self._browsing_teams = True
            try:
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
                        user_id=self._user_id,
                    ),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except BaseException:
                self._browsing_teams = False
                raise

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
        actor = self._actor_factory(interaction)
        await interaction.response.send_message(
            presentation.ARE_YOU_SURE,
            view=ClearProfileConfirmation(
                self._store,
                self._support,
                guild_id=self._guild_id,
                actor_factory=self._actor_factory,
                clock=self._clock,
                on_profile_cleared=self._on_profile_cleared,
                on_updated=lambda: self.refresh(actor.user_id),
                user_id=self._user_id,
            ),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class DMGuildSelectView(_DashboardView):
    PAGE_SIZE = 25

    def __init__(
        self,
        support,
        *,
        user_id: int,
        guilds: Sequence[discord.Guild],
        is_eligible: Callable[[int, int], bool],
        build_dashboard: Callable[[int], GitHubTicketsDashboard],
    ) -> None:
        super().__init__()
        self._support = support
        self._user_id = user_id
        self._guilds = tuple(guilds)
        self._is_eligible = is_eligible
        self._build_dashboard = build_dashboard
        self._page = 0

        self.guild_select = discord.ui.Select(
            placeholder=catalog_text("githubtickets.dm.choose_server_placeholder"),
            options=self._page_options(),
        )
        self.guild_select.callback = self._select_guild
        self.add_item(self.guild_select)

        self.previous: discord.ui.Button | None = None
        self.next: discord.ui.Button | None = None
        if len(self._guilds) > self.PAGE_SIZE:
            self.previous = discord.ui.Button(
                label=presentation.PREVIOUS,
                style=discord.ButtonStyle.secondary,
                disabled=True,
            )
            self.next = discord.ui.Button(
                label=presentation.NEXT,
                style=discord.ButtonStyle.secondary,
                disabled=self._page_count <= 1,
            )
            self.previous.callback = self._previous_page
            self.next.callback = self._next_page
            self.add_item(self.previous)
            self.add_item(self.next)

    @property
    def _page_count(self) -> int:
        return max(1, (len(self._guilds) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)

    def _page_options(self) -> list[discord.SelectOption]:
        start = self._page * self.PAGE_SIZE
        return [
            discord.SelectOption(label=guild.name[:100], value=str(guild.id))
            for guild in self._guilds[start : start + self.PAGE_SIZE]
        ]

    def prompt_text(self) -> str:
        if len(self._guilds) > self.PAGE_SIZE:
            return catalog_text(
                "githubtickets.dm.choose_server_page",
                page=self._page + 1,
                page_count=self._page_count,
            )
        return catalog_text("githubtickets.dm.choose_server")

    async def _render_page(self, interaction: discord.Interaction) -> None:
        self.guild_select.options = self._page_options()
        if self.previous is not None:
            self.previous.disabled = self._page == 0
        if self.next is not None:
            self.next.disabled = self._page >= self._page_count - 1
        await interaction.response.edit_message(
            content=self.prompt_text(),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _previous_page(self, interaction: discord.Interaction) -> None:
        self._page = max(0, self._page - 1)
        await self._render_page(interaction)

    async def _next_page(self, interaction: discord.Interaction) -> None:
        self._page = min(self._page_count - 1, self._page + 1)
        await self._render_page(interaction)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self._user_id:
            await interaction.response.send_message(
                presentation.CANNOT_USE_ACTION,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return False
        return True

    async def _select_guild(self, interaction: discord.Interaction) -> None:
        guild_id = int(self.guild_select.values[0])
        self._guild_id = guild_id
        if not self._is_eligible(guild_id, self._user_id):
            await interaction.response.send_message(
                presentation.CANNOT_USE_ACTION,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        dashboard = self._build_dashboard(guild_id)
        content = await dashboard.render_content(self._user_id)
        await interaction.response.edit_message(
            content=content,
            view=dashboard,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        dashboard.attach_dm_message(interaction.message)
        self.stop()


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
