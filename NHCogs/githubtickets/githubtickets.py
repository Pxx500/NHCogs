from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

import discord
from redbot.core import Config, commands
from redbot.core.bot import Red
from redbot.core.data_manager import cog_data_path

from NHCogs.approved_guilds import add_persistent_view, approved_guilds, is_approved
from NHCogs.command_reply import send_interaction_reply, send_private_reply, send_reply
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.gateway_capabilities import (
    GatewayCapabilityUnavailable,
    complete_guild_members,
    require,
)
from NHCogs.messages import message as catalog_text
from NHCogs.messages import message_doc, with_problem_counts

from .. import command_overview
from ..settings_store import resolve_settings_store
from . import presentation, settings
from .coordinator import TicketActor, TicketCoordinator, TicketResult
from .credentials import (
    InvalidGitHubAppCredentials,
    clear_github_app_credentials,
    load_github_app_credentials,
    save_github_app_credentials,
)
from .dashboard import (
    ActorFactory,
    DeviceFlowManager,
    GitHubAppSetupView,
    GitHubTicketsDashboard,
    OnboardingBackfillView,
    RebuildConfirmation,
    send_developer_profile,
    send_new_ticket_modal,
)
from .discord_projection import DiscordTicketProjection, ticket_status_of
from .github_app import (
    GitHubAppClient,
    GitHubAppCredentials,
    GitHubRequestError,
    ParentTeamNotFoundError,
    select_leaf_child_teams,
)
from .github_relay import (
    RELAY_TOKEN_SERVICE,
    GitHubRelay,
    InvalidRelaySettings,
    load_relay_settings,
)
from .github_sync import GitHubSyncService
from .models import PresenceTier, Profile, ReviewTeam, Ticket, TicketState
from .my_tickets import group_my_tickets, is_author
from .routing import CandidateFacts
from .scheduler import DeadlineScheduler
from .store import GitHubTicketsStore
from .ticket_views import TicketControls

log = logging.getLogger(__name__)


@dataclass
class _OnboardingBackfillRun:
    generation: int
    task: asyncio.Task[None]
    message: discord.Message | None
    started: bool = False


def _my_ticket_entry(ticket: Ticket, viewer_id: int, profile: Profile | None) -> str:
    return presentation.my_tickets_entry(
        title=ticket.pr_title,
        url=ticket.pr_url,
        repository_full_name=ticket.repository_full_name,
        pr_number=ticket.pr_number,
        status=ticket_status_of(ticket, viewer_id=viewer_id, author=is_author(ticket, viewer_id, profile)),
        ticket_url=(
            f"https://discord.com/channels/{ticket.guild_id}/{ticket.channel_id}"
            f"/{ticket.message_id}"
            if ticket.message_id is not None
            else None
        ),
    )


def profile_user_id(value: str) -> int | None:
    """Return a positive user id from a mention or a digits-only token."""
    token = value.strip()
    if token.startswith("<@") and token.endswith(">"):
        token = token[2:-1]
        if token.startswith("!"):
            token = token[1:]
    if not token.isdigit():
        return None
    parsed = int(token)
    if parsed <= 0:
        return None
    return parsed


class GitHubTickets(commands.Cog):
    __doc__ = catalog_text("githubtickets.help.githubtickets")

    CONFIG_IDENTIFIER = 228724500916148494760637198509440112622

    def __init__(self, bot: Red, support) -> None:
        self.bot = bot
        self.support = support
        self._data_path = cog_data_path(self)
        self._settings_store = resolve_settings_store(
            support, cog_data_path(raw_name="NHCogs")
        )
        self._legacy_config = Config.get_conf(
            self,
            identifier=self.CONFIG_IDENTIFIER,
            force_registration=True,
        )
        self._legacy_config.register_guild(**settings.DEFAULTS)
        self.config = self._settings_store.namespace(
            "GitHubTickets",
            guild_defaults=settings.DEFAULTS,
        )
        self.store = GitHubTicketsStore(self._data_path / "githubtickets.sqlite")
        self._participant_roles: dict[int, frozenset[int]] = {}
        self._github_client: GitHubAppClient | None = None
        self._github_sync: GitHubSyncService | None = None
        self._github_relay: GitHubRelay | None = None
        self._github_lock = asyncio.Lock()
        self.projection = DiscordTicketProjection(bot, self._ticket_view)
        self.coordinator = TicketCoordinator(
            self.store,
            self.projection,
            support=support,
            get_settings=self._get_guild_settings,
            get_candidates=self._get_candidates,
            wake_deadlines=self._wake_deadlines,
            get_github_client=self._current_github_client,
            wake_outbox=self._wake_outbox,
            is_eligible_member=self._is_eligible_member,
        )
        self.scheduler = DeadlineScheduler(
            self.store,
            self._process_due_deadline,
            support=support,
            report_ticket_error=self._report_deadline_error,
        )
        self._startup_task: asyncio.Task[None] | None = None
        self._device_flows = DeviceFlowManager()
        self._onboarding_generations: dict[int, int] = {}
        self._onboarding_backfills: dict[int, _OnboardingBackfillRun] = {}
        self._onboarding_inflight: set[tuple[int, int]] = set()
        self._onboarding_sent: set[tuple[int, int]] = set()
        self._rebuild_lock = asyncio.Lock()
        self._ticket_operations: set[asyncio.Future[None]] = set()
        self._stopping = False
        self._listeners_closed = False
        self._restoring_ticket_id: int | None = None
        self._new_ticket_command = discord.app_commands.Command(
            name=presentation.NEW_TICKET_COMMAND,
            description=presentation.NEW_TICKET_COMMAND_DESCRIPTION,
            callback=self._safe_open_new_ticket,
        )
        self._my_tickets_command = discord.app_commands.Command(
            name=presentation.MY_TICKETS_COMMAND,
            description=presentation.MY_TICKETS_COMMAND_DESCRIPTION,
            callback=self._safe_open_my_tickets,
        )
        self._developer_profile_slash_command = discord.app_commands.Command(
            name=presentation.DEVELOPER_PROFILE_SLASH_COMMAND,
            description=presentation.DEVELOPER_PROFILE_SLASH_DESCRIPTION,
            callback=self._safe_open_profile_dashboard,
        )
        self._developer_profile_context_command = discord.app_commands.ContextMenu(
            name=presentation.DEVELOPER_PROFILE_COMMAND,
            callback=self._safe_open_developer_profile,
        )
        for command in self._application_commands():
            command.add_check(self._interaction_allowed)
        self._application_commands_registered = False
        self._replaced_application_commands: dict[
            tuple[str, discord.AppCommandType],
            (
                discord.app_commands.Command
                | discord.app_commands.ContextMenu
                | discord.app_commands.Group
                | None
            ),
        ] = {}
        self._restored_view_message_ids: set[int] = set()

    async def cog_command_error(
        self, ctx: commands.Context, error: commands.CommandError
    ) -> None:
        await self.support.handle_command_error(ctx, error, source="GitHubTickets")

    def _serves(self, guild_id: int | None) -> bool:
        return (
            not self._stopping
            and guild_id is not None
            and guild_id == self.store.runtime_guild_id
            and is_approved(guild_id)
        )

    async def _interaction_allowed(self, interaction: discord.Interaction) -> bool:
        return self._serves(self._interaction_guild_id(interaction))

    async def cog_check(self, ctx: commands.Context) -> bool:
        if ctx.guild is None or not self._serves(ctx.guild.id):
            return False
        permissions = ctx.channel.permissions_for(ctx.author)
        return bool(permissions.manage_messages)

    async def cog_load(self) -> None:
        TicketControls.retire_registered(self.bot)
        self._restored_view_message_ids.clear()
        self._stopping = False
        self._listeners_closed = False
        self.store.open()
        await self.store.initialize()
        await self._settings_store.initialize()
        await self.config.migrate_from_red_config(self._legacy_config)
        # Keep cleanup available while disabled. A reload switches all workers,
        # command checks and restored controls to the same selection together.
        selected = await self.support.config.githubtickets_guild_id()
        self.store.runtime_guild_id = selected if is_approved(selected) else None
        if self.store.runtime_guild_id is None:
            return
        await self._refresh_participant_roles()
        self._register_application_commands()
        if self._startup_task is None or self._startup_task.done():
            self._startup_task = asyncio.create_task(
                self._restore_runtime(),
                name="github-tickets-startup",
            )
            self._startup_task.add_done_callback(self._observe_startup_task)

    async def cog_unload(self) -> None:
        try:
            await self._stop_workers()
        finally:
            await self.store.aclose()

    async def _stop_workers(self) -> None:
        self._stopping = True
        self._unregister_application_commands()
        # discord.py removed the listeners before unloading. Let callbacks already
        # scheduled by dispatch enter the operation registry before draining it.
        await asyncio.sleep(0)
        self._listeners_closed = True
        if self._ticket_operations:
            await asyncio.wait(self._ticket_operations)
        startup_task = self._startup_task
        self._startup_task = None
        if startup_task is not None:
            startup_task.cancel()
            try:
                await startup_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        await self._device_flows.close()
        backfill_runs = list(self._onboarding_backfills.values())
        self._onboarding_backfills.clear()
        self._onboarding_generations.clear()
        self._onboarding_inflight.clear()
        self._onboarding_sent.clear()
        backfill_tasks = [run.task for run in backfill_runs]
        for task in backfill_tasks:
            task.cancel()
        if backfill_tasks:
            await asyncio.gather(*backfill_tasks, return_exceptions=True)
        await self._close_github_relay()
        sync_service = self._github_sync
        self._github_sync = None
        if sync_service is not None:
            await sync_service.close()
        client = self._github_client
        self._github_client = None
        if client is not None:
            await client.close()
        async with self._rebuild_lock:
            await self.scheduler.close()

    def _current_github_client(self) -> GitHubAppClient | None:
        return self._github_client

    def _wake_outbox(self) -> None:
        if self._github_sync is not None:
            self._github_sync.wake_outbox()

    async def _ensure_github_runtime(
        self, *, start_loops: bool = True
    ) -> GitHubSyncService | None:
        async with self._github_lock:
            if not self._serves(self.store.runtime_guild_id):
                return None
            if self._github_sync is not None:
                if start_loops and not self._stopping:
                    self._github_sync.start()
                return self._github_sync
            try:
                credentials = await load_github_app_credentials(
                    self.bot, self._data_path
                )
            except InvalidGitHubAppCredentials as error:
                await self.support.report_global_error(
                    source="GitHubTickets",
                    action="load GitHub App credentials",
                    error=error,
                )
                return None
            if credentials is None:
                return None
            sync_service = self._attach_github_runtime(credentials, start_loops=start_loops)
            if start_loops:
                await self._start_github_relay_locked()
            return sync_service

    async def _reload_github_runtime(self) -> None:
        async with self._github_lock:
            await self._close_github_runtime_locked()
            if self._stopping:
                return
            try:
                credentials = await load_github_app_credentials(
                    self.bot, self._data_path
                )
            except InvalidGitHubAppCredentials as error:
                await self.support.report_global_error(
                    source="GitHubTickets",
                    action="reload GitHub App credentials",
                    error=error,
                )
                return
            if credentials is None:
                return
            await self._resume_after_credential_change(credentials)

    async def _resume_after_credential_change(self, credentials: GitHubAppCredentials) -> None:
        # The app is shared. Only the selected server can drain its queued writes.
        await self.store.requeue_failed_outbox(datetime.now(timezone.utc))
        if self._serves(self.store.runtime_guild_id):
            self._attach_github_runtime(credentials, start_loops=True)
            await self._start_github_relay_locked()

    def _attach_github_runtime(
        self,
        credentials: GitHubAppCredentials,
        *,
        start_loops: bool,
    ) -> GitHubSyncService:
        client = GitHubAppClient(credentials)
        sync_service = GitHubSyncService(
            self.store,
            client,
            self.coordinator,
            support=self.support,
            get_guild_ids=self._guild_ids,
            get_settings=self._get_guild_settings,
            is_eligible_member=self._is_eligible_member,
            send_activity_ping=self.projection.send_thread_activity_ping,
        )
        self._github_client = client
        self._github_sync = sync_service
        if start_loops and not self._stopping:
            sync_service.start()
        return sync_service

    async def _start_github_relay_locked(self) -> None:
        sync_service = self._github_sync
        if self._github_relay is not None or sync_service is None:
            return
        try:
            settings = await load_relay_settings(self.bot)
        except InvalidRelaySettings as error:
            await self.support.report_global_error(
                source="GitHubTickets", action="load GitHub relay settings", error=error
            )
            return
        if settings is None or self._stopping:
            return
        self._github_relay = GitHubRelay(
            settings,
            support=self.support,
            on_pull_request=sync_service.notify_pull_request,
            on_connection_change=sync_service.set_relay_connected,
        )
        self._github_relay.start()

    async def _close_github_relay(self) -> None:
        relay = self._github_relay
        self._github_relay = None
        if relay is not None:
            await relay.close()

    async def _reload_github_relay(self) -> None:
        async with self._github_lock:
            await self._close_github_relay()
            await self._start_github_relay_locked()

    async def _close_github_runtime_locked(self) -> None:
        await self._close_github_relay()
        sync_service = self._github_sync
        self._github_sync = None
        if sync_service is not None:
            await sync_service.close()
        client = self._github_client
        self._github_client = None
        if client is not None:
            await client.close()

    async def _configure_github_app(self, credentials: GitHubAppCredentials) -> None:
        probe = GitHubAppClient(credentials)
        try:
            await probe.verify_installation()
        finally:
            await probe.close()
        async with self._github_lock:
            await save_github_app_credentials(self.bot, self._data_path, credentials)
            await self._close_github_runtime_locked()
            await self._resume_after_credential_change(credentials)

    async def _clear_github_app(self) -> None:
        async with self._github_lock:
            await self._close_github_runtime_locked()
            await clear_github_app_credentials(self.bot, self._data_path)

    async def _is_bot_owner(self, user: discord.abc.User) -> bool:
        if self._stopping:
            return False
        check = getattr(self.bot, "is_owner", None)
        if not callable(check):
            return False
        return bool(await check(user))

    def _guild_ids(self) -> tuple[int, ...]:
        return tuple(guild.id for guild in approved_guilds(self.bot) if self._serves(guild.id))

    def _is_eligible_member(self, guild_id: int, user_id: int) -> bool:
        member = self._cached_member(guild_id, user_id)
        if member is None:
            return False
        return self._actor_for_member(guild_id, member).can_participate

    async def _get_github_client(self) -> GitHubAppClient | None:
        await self._ensure_github_runtime(start_loops=True)
        return self._github_client

    async def _check_org_invite_eligibility(
        self,
        guild_id: int,
        user_id: int,
        github_user_id: int,
        github_login: str,
    ) -> str | None:
        guild_settings = await self._get_guild_settings(guild_id)
        guild = self.bot.get_guild(guild_id)
        channel = (
            guild.get_channel(guild_settings.invite_channel_id)
            if guild is not None and guild_settings.invite_channel_id is not None
            else None
        )
        if (
            guild is None
            or not isinstance(channel, discord.TextChannel)
            or not command_overview.channel_is_private(guild, channel)
            or await self.store.has_org_invite_request(guild_id, user_id, github_user_id)
        ):
            return None
        await self._ensure_github_runtime(start_loops=True)
        client = self._github_client
        if client is None:
            return None
        try:
            is_member = await client.is_org_member(github_login)
        except GitHubRequestError:
            return None
        return None if is_member else client.organization

    async def _send_org_invite_request(
        self,
        guild_id: int,
        user_id: int,
        github_user_id: int,
        github_login: str,
        expected_organization: str | None = None,
    ) -> str:
        guild_settings = await self._get_guild_settings(guild_id)
        guild = self.bot.get_guild(guild_id)
        channel_id = guild_settings.invite_channel_id
        channel = (
            guild.get_channel(channel_id)
            if guild is not None and channel_id is not None
            else None
        )
        client = self._github_client
        profile = await self.store.get_profile(guild_id, user_id)
        if (
            client is None
            or guild is None
            or channel_id is None
            or not isinstance(channel, discord.TextChannel)
            or not command_overview.channel_is_private(guild, channel)
            or profile is None
            or profile.github_user_id != github_user_id
            or (
                expected_organization is not None
                and client.organization.casefold() != expected_organization.casefold()
            )
        ):
            return catalog_text("githubtickets.invite.unavailable")
        try:
            if await client.is_org_member(github_login):
                await self.store.delete_org_invite_request(
                    guild_id, user_id, github_user_id
                )
                return catalog_text(
                    "githubtickets.invite.already_member",
                    organization=client.organization,
                )
        except GitHubRequestError:
            return catalog_text("githubtickets.invite.unavailable")

        recorded = await self.store.record_org_invite_request(
            guild_id,
            user_id,
            github_user_id,
            github_login,
            datetime.now(timezone.utc),
        )
        if not recorded:
            return catalog_text("githubtickets.invite.already_requested")

        async def publish() -> bool:
            live_settings = await self._get_guild_settings(guild_id)
            live_guild = self.bot.get_guild(guild_id)
            if (
                live_guild is None
                or live_settings.invite_channel_id != channel_id
            ):
                return False
            live_channel = live_guild.get_channel(channel_id)
            if not isinstance(
                live_channel, discord.TextChannel
            ) or not command_overview.channel_is_private(live_guild, live_channel):
                return False
            ping_mention, allowed_mentions = self._invite_ping_delivery(
                live_guild, live_settings
            )
            content = presentation.org_invite_notification(
                user_id=user_id,
                github_login=github_login,
                ping_mention=ping_mention,
            )
            await live_channel.send(content, allowed_mentions=allowed_mentions)
            return True

        delivered = False
        try:
            delivered = await for_bot(self.bot).run_message(
                Priority.REPLY,
                channel_id,
                publish,
            )
        except asyncio.CancelledError:
            await self._rollback_pending_invite_request(
                guild_id, user_id, github_user_id
            )
            raise
        except Exception as error:
            await self._rollback_pending_invite_request(
                guild_id, user_id, github_user_id
            )
            await self.support.report_operational_error(
                guild_id=guild_id,
                source="GitHubTickets",
                action="send organization invite request",
                error=error,
                channel_id=channel_id,
            )
            log.exception("GitHub Tickets organization invite request send failed")
            return catalog_text("githubtickets.invite.unavailable")
        if not delivered:
            await self._rollback_pending_invite_request(
                guild_id, user_id, github_user_id
            )
            outcome = catalog_text("githubtickets.invite.unavailable")
        else:
            await self.store.mark_org_invite_request_sent(
                guild_id, user_id, github_user_id
            )
            outcome = catalog_text(
                "githubtickets.invite.sent",
                github_username=github_login,
            )
        return outcome

    async def _rollback_pending_invite_request(
        self,
        guild_id: int,
        user_id: int,
        github_user_id: int,
    ) -> None:
        task = asyncio.create_task(
            self.store.delete_org_invite_request(guild_id, user_id, github_user_id)
        )
        while True:
            try:
                await asyncio.shield(task)
                return
            except asyncio.CancelledError:
                if task.done():
                    return

    @staticmethod
    def _invite_ping_delivery(
        guild: discord.Guild,
        guild_settings: settings.GuildSettings,
    ) -> tuple[str | None, discord.AllowedMentions]:
        target_id = guild_settings.invite_ping_target_id
        target_type = guild_settings.invite_ping_target_type
        if target_id is None or target_type is None:
            return None, discord.AllowedMentions.none()
        if target_type == "role":
            role = guild.get_role(target_id)
            if role is None:
                return None, discord.AllowedMentions.none()
            return role.mention, discord.AllowedMentions(
                everyone=False, roles=[role], users=False, replied_user=False
            )
        member = guild.get_member(target_id)
        if member is None:
            return None, discord.AllowedMentions.none()
        return member.mention, discord.AllowedMentions(
            everyone=False, roles=False, users=[member], replied_user=False
        )

    async def _restore_runtime(self) -> None:
        await self.bot.wait_until_red_ready()
        while True:
            try:
                await self._restore_runtime_once()
                self.scheduler.start()
                await self._ensure_github_runtime(start_loops=True)
                return
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.exception("GitHub Tickets startup restore iteration failed")
                if self._restoring_ticket_id is not None:
                    await self._report_deadline_error(
                        self._restoring_ticket_id, error, action="restore ticket"
                    )
                else:
                    await self.support.report_global_error(
                        source="GitHubTickets", action="startup restore", error=error
                    )
                self.scheduler.start()
                await asyncio.sleep(1)

    async def _restore_runtime_once(self) -> None:
        self._restoring_ticket_id = None
        await self._refresh_participant_roles()
        await self.store.clear_pending_org_invite_requests()
        for ticket in await self.store.list_projection_cleanup_tickets():
            self._restoring_ticket_id = ticket.ticket_id
            await self.coordinator.recover_projection_cleanup(ticket.ticket_id)
        self._restoring_ticket_id = None
        for ticket in await self.store.list_active_tickets():
            if (
                ticket.message_id is None
                or ticket.message_id in self._restored_view_message_ids
            ):
                continue
            self._restoring_ticket_id = ticket.ticket_id
            add_persistent_view(
                self.bot, self._ticket_view(ticket), message_id=ticket.message_id
            )
            self._restored_view_message_ids.add(ticket.message_id)
        self._restoring_ticket_id = None
        now = datetime.now(timezone.utc)
        for ticket_id in await self.store.due_ticket_ids(now):
            self._restoring_ticket_id = ticket_id
            await self.coordinator.process_due(ticket_id)
        self._restoring_ticket_id = None

    def _observe_startup_task(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        try:
            error = task.exception()
        except asyncio.CancelledError:
            return
        if error is not None:
            self.support.schedule_error(
                source="GitHubTickets", action="startup task", error=error
            )
            log.error(
                "GitHub Tickets startup failed",
                exc_info=(type(error), error, error.__traceback__),
            )

    def _register_application_commands(self) -> None:
        if self._application_commands_registered:
            return
        commands_to_add = self._application_commands()
        previous = {
            (command.name, self._application_command_type(command)): self.bot.tree.get_command(
                command.name,
                type=self._application_command_type(command),
            )
            for command in commands_to_add
        }
        try:
            for command in commands_to_add:
                self.bot.tree.add_command(command, override=True)
        except Exception:
            for command in commands_to_add:
                command_type = self._application_command_type(command)
                existing = self.bot.tree.get_command(command.name, type=command_type)
                if existing is command:
                    self.bot.tree.remove_command(command.name, type=command_type)
            for _key, command in previous.items():
                if command is not None:
                    try:
                        self.bot.tree.add_command(command, override=True)
                    except Exception as error:
                        self.support.schedule_error(
                            source="GitHubTickets",
                            action="restore application command",
                            error=error,
                        )
                        log.exception(
                            "GitHub Tickets failed to restore an application command"
                        )
            raise
        self._replaced_application_commands = previous
        self._application_commands_registered = True

    def _unregister_application_commands(self) -> None:
        if not self._application_commands_registered:
            return
        previous = self._replaced_application_commands
        self._replaced_application_commands = {}
        for command in self._application_commands():
            command_type = self._application_command_type(command)
            existing = self.bot.tree.get_command(command.name, type=command_type)
            if existing is command:
                self.bot.tree.remove_command(command.name, type=command_type)
                displaced = previous.get((command.name, command_type))
                if displaced is not None:
                    try:
                        self.bot.tree.add_command(displaced, override=True)
                    except Exception as error:
                        self.support.schedule_error(
                            source="GitHubTickets",
                            action="restore application command",
                            error=error,
                        )
                        log.exception(
                            "GitHub Tickets failed to restore a displaced application command"
                        )
        self._application_commands_registered = False

    @staticmethod
    def _application_command_type(command) -> discord.AppCommandType:
        return getattr(command, "type", discord.AppCommandType.chat_input)

    def _application_commands(self):
        return (
            self._new_ticket_command,
            self._my_tickets_command,
            self._developer_profile_slash_command,
            self._developer_profile_context_command,
        )

    @discord.app_commands.guild_only()
    async def _open_new_ticket(self, interaction: discord.Interaction) -> None:
        guild_id = self._interaction_guild_id(interaction)
        if guild_id is None:
            await interaction.response.send_message(
                presentation.CANNOT_USE_ACTION,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await send_new_ticket_modal(
            interaction,
            self.store,
            self.support,
            guild_id=guild_id,
            create_ticket=self._create_ticket_from_modal,
            actor_factory=self._actor_from_interaction,
        )

    async def _create_ticket_from_modal(
        self, request, actor: TicketActor
    ) -> TicketResult:
        with self._ticket_operation() as admitted:
            if not admitted or not self._serves(request.guild_id):
                return TicketResult(False, presentation.CANNOT_USE_ACTION)
            await self._ensure_github_runtime(start_loops=True)
            if not self._serves(request.guild_id):
                return TicketResult(False, presentation.CANNOT_USE_ACTION)
            return await self.coordinator.create_ticket(request, actor)

    def eligible_dm_guilds(self, user_id: int) -> tuple[discord.Guild, ...]:
        return tuple(
            guild for guild in approved_guilds(self.bot)
            if self._serves(guild.id) and self._is_eligible_member(guild.id, user_id)
        )

    def _actor_factory_for_guild(self, guild_id: int) -> ActorFactory:
        def factory(interaction: discord.Interaction) -> TicketActor:
            user_id = int(interaction.user.id)
            member = self._cached_member(guild_id, user_id)
            if not self._serves(guild_id) or member is None:
                return TicketActor(user_id, False, False)
            return self._actor_for_member(guild_id, member)

        return factory

    def _build_dashboard(
        self,
        guild_id: int,
        *,
        actor_factory: ActorFactory | None = None,
        user_id: int | None = None,
        guild_name: str | None = None,
        intro: str | None = None,
    ) -> GitHubTicketsDashboard:
        resolved_actor_factory = actor_factory or self._actor_from_interaction
        return GitHubTicketsDashboard(
            self.store,
            self.support,
            guild_id=guild_id,
            actor_factory=resolved_actor_factory,
            member_lookup=lambda member_id: self._cached_member(guild_id, member_id),
            member_actor_factory=lambda member: self._actor_for_member(
                guild_id, member
            ),
            start_device_flow=lambda flow_interaction, *, on_linked=None: self._device_flows.start(
                flow_interaction,
                guild_id=guild_id,
                store=self.store,
                support=self.support,
                actor_factory=resolved_actor_factory,
                get_github_client=self._get_github_client,
                check_org_invite_eligibility=lambda uid, gh_id, gh_login: (
                    self._check_org_invite_eligibility(guild_id, uid, gh_id, gh_login)
                ),
                send_org_invite_request=lambda uid, gh_id, gh_login, org: (
                    self._send_org_invite_request(guild_id, uid, gh_id, gh_login, org)
                ),
                on_linked=on_linked,
            ),
            get_github_client=self._get_github_client,
            begin_unverified_link=self._device_flows.begin_unverified_link,
            on_profile_cleared=self._device_flows.cancel,
            bot=self.bot,
            user_id=user_id,
            guild_name=guild_name,
            intro=intro,
            is_eligible=lambda uid: self._is_eligible_member(guild_id, uid),
        )

    async def open_dm_profile_menu(
        self,
        channel,
        user_id: int,
        guilds: Sequence[discord.Guild],
    ) -> None:
        for guild in guilds:
            if self._serves(guild.id) and self._is_eligible_member(guild.id, user_id):
                dashboard = self._build_dashboard(
                    guild.id,
                    actor_factory=self._actor_factory_for_guild(guild.id),
                    user_id=user_id,
                    guild_name=guild.name,
                )
                await dashboard.send_dm(channel, user_id, priority=Priority.REPLY)
                return

    @discord.app_commands.guild_only()
    async def _open_profile_dashboard(
        self,
        interaction: discord.Interaction,
    ) -> None:
        guild_id = self._interaction_guild_id(interaction)
        actor = self._actor_from_interaction(interaction)
        if guild_id is None or not actor.can_participate:
            await interaction.response.send_message(
                presentation.CANNOT_USE_ACTION,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await self._build_dashboard(guild_id).send(interaction)

    @discord.app_commands.guild_only()
    async def _safe_open_new_ticket(self, interaction: discord.Interaction) -> None:
        try:
            await self._open_new_ticket(interaction)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self.support.report_operational_error(
                guild_id=interaction.guild_id,
                source="GitHubTickets",
                action="open new ticket",
                error=error,
                channel_id=getattr(interaction, "channel_id", None),
            )
            log.exception("GitHub Tickets new ticket callback failed")
            await self._send_interaction_failure(interaction)

    @discord.app_commands.guild_only()
    async def _open_my_tickets(self, interaction: discord.Interaction) -> None:
        guild_id = self._interaction_guild_id(interaction)
        actor = self._actor_from_interaction(interaction)
        if guild_id is None or not actor.can_participate:
            await interaction.response.send_message(
                presentation.CANNOT_USE_ACTION,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        for description in await self._my_tickets_pages(guild_id, actor.user_id):
            await send_interaction_reply(
                interaction,
                embed=discord.Embed(
                    title=catalog_text("githubtickets.my_tickets.title"),
                    description=description,
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    async def _my_tickets_pages(self, guild_id: int, user_id: int) -> tuple[str, ...]:
        profile = await self.store.get_profile(guild_id, user_id)
        teams = (
            await self.store.list_teams_for_profile(guild_id, profile)
            if profile is not None
            else ()
        )
        groups = group_my_tickets(
            (
                ticket
                for ticket in await self.store.list_active_tickets()
                if ticket.guild_id == guild_id
            ),
            user_id=user_id,
            profile=profile,
            team_ids={team.team_id for team in teams},
            excluded_ticket_ids=await self.store.excluded_ticket_ids(guild_id, user_id),
        )
        return presentation.my_tickets_pages(
            waiting_for_you=[_my_ticket_entry(t, user_id, profile) for t in groups.waiting_for_you],
            waiting_for_others=[_my_ticket_entry(t, user_id, profile) for t in groups.waiting_for_others],
            open_in_your_teams=[_my_ticket_entry(t, user_id, profile) for t in groups.open_in_your_teams],
        )

    @discord.app_commands.guild_only()
    async def _safe_open_my_tickets(self, interaction: discord.Interaction) -> None:
        try:
            await self._open_my_tickets(interaction)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self.support.report_operational_error(
                guild_id=interaction.guild_id,
                source="GitHubTickets",
                action="open my tickets",
                error=error,
                channel_id=getattr(interaction, "channel_id", None),
            )
            log.exception("GitHub Tickets my tickets callback failed")
            await self._send_interaction_failure(interaction)

    @discord.app_commands.guild_only()
    async def _safe_open_profile_dashboard(
        self,
        interaction: discord.Interaction,
    ) -> None:
        try:
            await self._open_profile_dashboard(interaction)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self.support.report_operational_error(
                guild_id=interaction.guild_id,
                source="GitHubTickets",
                action="open profile dashboard",
                error=error,
                channel_id=getattr(interaction, "channel_id", None),
            )
            log.exception("GitHub Tickets developer profile dashboard callback failed")
            await self._send_interaction_failure(interaction)

    @discord.app_commands.guild_only()
    async def _safe_open_developer_profile(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
    ) -> None:
        try:
            await self._open_developer_profile(interaction, member)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self.support.report_operational_error(
                guild_id=interaction.guild_id,
                source="GitHubTickets",
                action="open developer profile",
                error=error,
                channel_id=getattr(interaction, "channel_id", None),
            )
            log.exception("GitHub Tickets profile callback failed")
            await self._send_interaction_failure(interaction)

    @staticmethod
    async def _send_interaction_failure(interaction: discord.Interaction) -> None:
        await send_interaction_reply(
            interaction,
            presentation.COULD_NOT_COMPLETE_ACTION,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.app_commands.guild_only()
    async def _open_developer_profile(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
    ) -> None:
        guild_id = self._interaction_guild_id(interaction)
        actor = self._actor_from_interaction(interaction)
        if guild_id is None or not actor.can_participate:
            await interaction.response.send_message(
                presentation.CANNOT_USE_ACTION,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await send_developer_profile(
            interaction,
            self.store,
            guild_id=guild_id,
            user_id=member.id,
        )

    @staticmethod
    def _interaction_guild_id(interaction: discord.Interaction) -> int | None:
        guild_id = getattr(interaction, "guild_id", None)
        if guild_id is not None:
            return int(guild_id)
        guild = getattr(interaction, "guild", None)
        return int(guild.id) if guild is not None else None

    def _actor_from_interaction(self, interaction: discord.Interaction) -> TicketActor:
        guild_id = self._interaction_guild_id(interaction)
        if guild_id is None or not self._serves(guild_id):
            return TicketActor(interaction.user.id, False, False)
        return self._actor_for_member(guild_id, interaction.user)

    def _actor_for_member(
        self,
        guild_id: int,
        member: discord.Member,
    ) -> TicketActor:
        permissions = getattr(member, "guild_permissions", None)
        can_manage_messages = bool(
            permissions is not None and permissions.manage_messages
        )
        participant_role_ids = self._participant_roles.get(guild_id, frozenset())
        member_role_ids = {int(role.id) for role in getattr(member, "roles", ())}
        return TicketActor(
            user_id=int(member.id),
            is_participant=bool(participant_role_ids.intersection(member_role_ids)),
            can_manage_messages=can_manage_messages,
        )

    def _cached_member(self, guild_id: int, user_id: int) -> discord.Member | None:
        guild = self.bot.get_guild(guild_id)
        return guild.get_member(user_id) if guild is not None else None

    def _ticket_view(self, ticket: Ticket) -> TicketControls:
        view = TicketControls(
            ticket.ticket_id,
            ticket.public_token,
            support=self.support,
            guild_id=ticket.guild_id,
            claimed=ticket.state is TicketState.CLAIMED,
            actor_factory=self._actor_from_interaction,
            claim=self._claim_ticket,
            decline=self._decline_ticket,
            unassign=self._unassign_ticket,
        )

        view.interaction_check = self._interaction_allowed
        return view

    @contextmanager
    def _ticket_operation(self, *, listener: bool = False) -> Iterator[bool]:
        """Keep resources open until an admitted operation ends, excluding caller follow-ups."""
        closed = self._listeners_closed if listener else self._stopping
        if closed:
            yield False
            return
        done = asyncio.get_running_loop().create_future()
        self._ticket_operations.add(done)
        try:
            yield True
        finally:
            self._ticket_operations.discard(done)
            done.set_result(None)

    async def _ticket_action(self, action, public_token: str, actor: TicketActor, **kwargs):
        with self._ticket_operation() as admitted:
            if not admitted:
                return TicketResult(False, presentation.TICKET_NOT_ACTIVE)
            ticket = await self.store.get_ticket_by_public_token(public_token)
            if ticket is None or not self._serves(ticket.guild_id):
                return TicketResult(False, presentation.TICKET_NOT_ACTIVE)
            return await action(ticket.ticket_id, actor, **kwargs)

    async def _claim_ticket(self, public_token: str, actor: TicketActor):
        return await self._ticket_action(self.coordinator.claim, public_token, actor)

    async def _decline_ticket(self, public_token: str, actor: TicketActor):
        return await self._ticket_action(self.coordinator.decline, public_token, actor)

    async def _unassign_ticket(
        self, public_token: str, actor: TicketActor, *, selected_id: int | None = None
    ):
        return await self._ticket_action(
            self.coordinator.unassign, public_token, actor, selected_id=selected_id
        )

    async def _finish_ticket(self, public_token: str, actor: TicketActor):
        return await self._ticket_action(self.coordinator.mark_finished, public_token, actor)

    async def _get_guild_settings(self, guild_id: int) -> settings.GuildSettings:
        raw = await self.config.guild_from_id(guild_id).all()
        return settings.GuildSettings.from_mapping(raw)

    async def _refresh_participant_roles(self) -> None:
        guild_id = self.store.runtime_guild_id
        if guild_id is not None:
            current = await self._get_guild_settings(guild_id)
            self._participant_roles = {guild_id: frozenset(current.participant_role_ids)}

    def _wake_deadlines(self) -> None:
        self.scheduler.wake()

    async def _report_deadline_error(
        self,
        ticket_id: int,
        error: Exception,
        *,
        action: str = "process ticket deadline",
    ) -> None:
        try:
            ticket = await self.store.get_ticket(ticket_id)
        except Exception:
            log.exception("Could not identify the guild for ticket %s failure", ticket_id)
            log.exception(
                "Ticket %s failed during %s",
                ticket_id,
                action,
                exc_info=(type(error), error, error.__traceback__),
            )
            return
        if ticket is not None:
            await self.support.report_operational_error(
                guild_id=ticket.guild_id,
                source="GitHubTickets",
                action=action,
                error=error,
                channel_id=ticket.channel_id,
                thread_id=ticket.thread_id,
                message_id=ticket.message_id,
            )
        else:
            log.error(
                "Removed ticket %s failed during %s",
                ticket_id,
                action,
                exc_info=(type(error), error, error.__traceback__),
            )

    async def _process_due_deadline(self, ticket_id: int) -> None:
        await self.coordinator.process_due(ticket_id)

    def _routing_guild(self, guild_id: int) -> discord.Guild:
        require(self.bot, "members")
        require(self.bot, "presences")
        guild = self.bot.get_guild(guild_id)
        if (
            guild is None
            or guild.unavailable
            or not guild.chunked
            or guild.member_count != len(guild.members)
        ):
            raise GatewayCapabilityUnavailable("members")
        return guild

    async def _automatic_candidate_ids(
        self,
        guild_id: int,
        team_ids: tuple[int, ...],
        excluded_user_ids: frozenset[int],
        *,
        excluded_github_user_id: int | None = None,
        excluded_github_login: str | None = None,
    ) -> frozenset[int]:
        profiles = await self.store.list_matching_profiles(guild_id, team_ids)
        guild = self._routing_guild(guild_id)
        eligible_profile_ids = set()
        for index, profile in enumerate(profiles):
            if index and index % 50 == 0:
                await asyncio.sleep(0)
                guild = self._routing_guild(guild_id)
            if profile.user_id in excluded_user_ids:
                continue
            if (
                excluded_github_user_id is not None
                and profile.github_user_id == excluded_github_user_id
            ):
                continue
            if (
                excluded_github_login is not None
                and profile.github_username is not None
                and profile.github_username.casefold()
                == excluded_github_login.casefold()
            ):
                continue
            member = guild.get_member(profile.user_id)
            if member is not None and self._actor_for_member(guild_id, member).can_participate:
                eligible_profile_ids.add(profile.user_id)
        return frozenset(eligible_profile_ids)

    async def _get_candidates(self, ticket: Ticket) -> tuple[CandidateFacts, ...]:
        excluded_user_ids = (
            frozenset({ticket.author_id}) if ticket.author_id is not None else frozenset()
        )
        matching_profile_ids = await self._automatic_candidate_ids(
            ticket.guild_id,
            ticket.team_ids,
            excluded_user_ids,
            excluded_github_user_id=ticket.github_author_id,
            excluded_github_login=ticket.github_author_login,
        )
        histories = await self.store.candidate_history(
            ticket.ticket_id,
            matching_profile_ids,
        )
        guild = self._routing_guild(ticket.guild_id)
        candidates: list[CandidateFacts] = []
        for index, history in enumerate(histories):
            if index and index % 50 == 0:
                await asyncio.sleep(0)
                guild = self._routing_guild(ticket.guild_id)
            if (
                history.was_pinged
                or history.timed_out
                or history.declined
                or history.unassigned
            ):
                continue
            user_id = history.user_id
            member = guild.get_member(user_id)
            if member is None:
                continue
            actor = self._actor_for_member(ticket.guild_id, member)
            if not actor.can_participate:
                continue
            candidates.append(
                CandidateFacts(
                    user_id=user_id,
                    is_cached_member=True,
                    has_participant_role=actor.is_participant,
                    can_manage_messages=actor.can_manage_messages,
                    matches_profile=True,
                    was_pinged=history.was_pinged,
                    timed_out=history.timed_out,
                    declined=history.declined,
                    unassigned=history.unassigned,
                    presence_tier=self._presence_tier(member),
                    active_assignment_count=history.active_assignment_count,
                    last_ping_at=history.last_ping_at,
                )
            )
        return tuple(candidates)

    @staticmethod
    def _presence_tier(member: discord.Member) -> PresenceTier:
        status = getattr(member, "status", None)
        value = getattr(status, "value", str(status)).lower()
        if value == "online":
            return PresenceTier.ONLINE
        if value == "idle":
            return PresenceTier.IDLE
        if value in ("dnd", "do_not_disturb"):
            return PresenceTier.DO_NOT_DISTURB
        return PresenceTier.OFFLINE

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload) -> None:
        if payload.guild_id is None:
            return
        await self._run_listener(
            lambda: self.coordinator.handle_message_deleted(payload.guild_id, int(payload.message_id)),
            "raw message deletion",
            guild_id=payload.guild_id,
        )

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload) -> None:
        if payload.guild_id is None:
            return
        with self._ticket_operation(listener=True) as admitted:
            if not admitted:
                return
            for message_id in payload.message_ids:
                await self._retry_listener_operation(
                    lambda message_id=message_id: self.coordinator.handle_message_deleted(
                        payload.guild_id, int(message_id)
                    ),
                    "bulk message deletion",
                    guild_id=payload.guild_id,
                )

    @commands.Cog.listener()
    async def on_raw_thread_delete(self, payload) -> None:
        if payload.guild_id is None:
            return
        await self._run_listener(
            lambda: self.coordinator.handle_thread_deleted(payload.guild_id, int(payload.thread_id)),
            "thread deletion",
            guild_id=payload.guild_id,
        )

    @commands.Cog.listener()
    async def on_red_api_tokens_update(
        self, service_name: str, _entry: Mapping[str, str]
    ) -> None:
        if self._stopping:
            return
        if service_name == RELAY_TOKEN_SERVICE and self._serves(self.store.runtime_guild_id):
            await self._run_listener(
                self._reload_github_relay, "reload GitHub relay settings", guild_id=None
            )
            return
        if service_name != "githubtickets":
            return
        await self._run_listener(
            self._reload_github_runtime,
            "reload GitHub App credentials",
            guild_id=None,
        )

    def _bump_onboarding_generation(self, guild_id: int) -> int:
        next_gen = self._onboarding_generations.get(guild_id, 0) + 1
        self._onboarding_generations[guild_id] = next_gen
        return next_gen

    async def _edit_onboarding_message(
        self,
        message: discord.Message | None,
        content: str,
        *,
        guild_id: int,
    ) -> None:
        if message is None or getattr(message, "channel", None) is None:
            return
        try:
            await for_bot(self.bot).run_scoped(
                Priority.REPLY,
                ("edit-message", message.channel.id),
                message.edit,
                content=content,
                view=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException as error:
            log.warning(
                "GitHub Tickets onboarding backfill message edit failed (guild=%s, status=%s, code=%s)",
                guild_id,
                getattr(error, "status", None),
                getattr(error, "code", None),
            )

    async def _cancel_onboarding_backfill(
        self,
        guild_id: int,
        *,
        expected_run: _OnboardingBackfillRun | None = None,
        edit_cancelled: bool = True,
    ) -> _OnboardingBackfillRun | None:
        run = self._onboarding_backfills.get(guild_id)
        if run is None or (expected_run is not None and run is not expected_run):
            return None
        self._onboarding_backfills.pop(guild_id, None)
        if not run.task.done():
            run.task.cancel()
            try:
                await run.task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        if edit_cancelled and not self._stopping and run.message is not None:
            await self._edit_onboarding_message(
                run.message,
                catalog_text("githubtickets.onboarding.backfill_cancelled"),
                guild_id=guild_id,
            )
        return run

    @commands.Cog.listener()
    async def on_member_update(
        self,
        before: discord.Member,
        after: discord.Member,
    ) -> None:
        guild = getattr(after, "guild", None)
        if after.bot or guild is None or not self._serves(guild.id):
            return
        guild_id = int(guild.id)
        member_id = int(after.id)
        participant_roles = self._participant_roles.get(guild_id, frozenset())
        if not participant_roles:
            return
        before_ids = {int(role.id) for role in getattr(before, "roles", ())}
        after_ids = {int(role.id) for role in getattr(after, "roles", ())}
        if (before_ids & participant_roles) or not (after_ids & participant_roles):
            return
        expected_gen = self._onboarding_generations.get(guild_id, 0)
        guild_settings = await self._get_guild_settings(guild_id)
        if (
            not guild_settings.onboarding_dm
            or self._stopping
            or self._onboarding_generations.get(guild_id, 0) != expected_gen
        ):
            return
        profile = await self.store.get_profile(guild_id, member_id)
        if profile is not None and profile.github_verified:
            return
        if (
            self._stopping
            or self._onboarding_generations.get(guild_id, 0) != expected_gen
        ):
            return
        await self._send_onboarding_dm(
            guild_id,
            member_id,
            expected_generation=expected_gen,
        )

    async def _onboarding_member_target(
        self,
        guild_id: int,
        member_id: int,
    ) -> tuple[discord.Guild, discord.Member] | None:
        live_guild = self.bot.get_guild(guild_id)
        live_member = (
            live_guild.get_member(member_id) if live_guild is not None else None
        )
        participant_roles = self._participant_roles.get(guild_id, frozenset())
        if (
            live_guild is None
            or live_member is None
            or getattr(live_member, "bot", False)
            or not participant_roles
            or not (
                {int(role.id) for role in getattr(live_member, "roles", ())}
                & participant_roles
            )
        ):
            return None
        profile = await self.store.get_profile(guild_id, member_id)
        if profile is not None and profile.github_verified:
            return None
        return live_guild, live_member

    async def _send_onboarding_dm(
        self,
        guild_id: int,
        member_id: int,
        *,
        expected_generation: int | None = None,
    ) -> str:
        expected_gen = (
            expected_generation
            if expected_generation is not None
            else self._onboarding_generations.get(guild_id, 0)
        )
        key = (guild_id, member_id)
        if key in self._onboarding_inflight or key in self._onboarding_sent:
            return "skipped"
        self._onboarding_inflight.add(key)

        async def publish() -> str:
            if (
                self._stopping
                or self._onboarding_generations.get(guild_id, 0) != expected_gen
            ):
                return "skipped"
            guild_settings = await self._get_guild_settings(guild_id)
            if not guild_settings.onboarding_dm:
                return "skipped"
            target = await self._onboarding_member_target(guild_id, member_id)
            if target is None:
                return "skipped"
            live_guild, live_member = target
            if (
                self._stopping
                or self._onboarding_generations.get(guild_id, 0) != expected_gen
                or key in self._onboarding_sent
            ):
                return "skipped"
            intro = catalog_text(
                "githubtickets.onboarding.dm_intro", guild=live_guild.name
            )
            dashboard = self._build_dashboard(
                guild_id,
                actor_factory=self._actor_factory_for_guild(guild_id),
                user_id=member_id,
                guild_name=live_guild.name,
                intro=intro,
            )
            content = await dashboard.render_content(member_id)
            message = await live_member.send(
                content,
                view=dashboard,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            dashboard.attach_dm_message(message)
            return "sent"

        try:
            outcome = await for_bot(self.bot).run_message(
                Priority.BACKGROUND, member_id, publish
            )
        except discord.Forbidden:
            return "blocked"
        except (discord.HTTPException, OSError, asyncio.TimeoutError) as error:
            log.warning(
                "GitHub Tickets onboarding DM failed (guild=%s, error=%s, status=%s, code=%s)",
                guild_id,
                type(error).__name__,
                getattr(error, "status", None),
                getattr(error, "code", None),
            )
            return "failed"
        finally:
            self._onboarding_inflight.discard(key)
        if outcome == "sent":
            self._onboarding_sent.add(key)
        return outcome

    def _onboarding_backfill_active(self, guild_id: int) -> bool:
        run = self._onboarding_backfills.get(guild_id)
        return run is not None and not run.task.done()

    async def _run_onboarding_backfill(
        self,
        guild_id: int,
        member_ids: tuple[int, ...],
        message: discord.Message | None,
        ready: asyncio.Event,
        *,
        generation: int | None = None,
    ) -> None:
        expected_gen = (
            generation
            if generation is not None
            else self._onboarding_generations.get(guild_id, 0)
        )
        try:
            await ready.wait()
            counts: Counter[str] = Counter()
            for index, member_id in enumerate(member_ids):
                if index > 0 and index % 25 == 0:
                    await asyncio.sleep(0)
                if (
                    self._stopping
                    or self._onboarding_generations.get(guild_id, 0) != expected_gen
                ):
                    return
                if await self._onboarding_member_target(guild_id, member_id) is None:
                    counts["skipped"] += 1
                    continue
                counts[
                    await self._send_onboarding_dm(
                        guild_id,
                        member_id,
                        expected_generation=expected_gen,
                    )
                ] += 1
            if (
                self._stopping
                or self._onboarding_generations.get(guild_id, 0) != expected_gen
                or message is None
            ):
                return
            result_text = with_problem_counts(
                catalog_text("githubtickets.onboarding.backfill_result", sent=counts["sent"]),
                {
                    "githubtickets.onboarding.backfill_blocked": counts["blocked"],
                    "githubtickets.onboarding.backfill_skipped": counts["skipped"],
                    "githubtickets.onboarding.backfill_failed": counts["failed"],
                },
            )
            await self._edit_onboarding_message(
                message, result_text, guild_id=guild_id
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            log.exception(
                "GitHub Tickets onboarding backfill failed for guild %s", guild_id
            )
            await self.support.report_operational_error(
                guild_id=guild_id,
                source="GitHubTickets",
                action="onboarding DM backfill",
                error=error,
                channel_id=(
                    getattr(getattr(message, "channel", None), "id", None)
                    if message is not None
                    else None
                ),
                message_id=getattr(message, "id", None),
            )
            if (
                not self._stopping
                and self._onboarding_generations.get(guild_id, 0) == expected_gen
                and message is not None
            ):
                await self._edit_onboarding_message(
                    message,
                    presentation.COULD_NOT_COMPLETE_ACTION,
                    guild_id=guild_id,
                )

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        with self._ticket_operation(listener=True) as admitted:
            if admitted:
                await self._delete_member_profile(member)

    async def _delete_member_profile(self, member: discord.Member) -> None:
        # Membership cleanup applies to dormant profiles as well.
        guild_id = int(member.guild.id)
        member_id = int(member.id)
        self._onboarding_sent.discard((guild_id, member_id))
        try:
            await self._device_flows.cancel(guild_id, member_id)
            await self.store.delete_profile(guild_id, member_id)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self.support.report_operational_error(
                guild_id=member.guild.id,
                source="GitHubTickets",
                action="delete member profile",
                error=error,
            )
            log.exception("GitHub Tickets member profile deletion failed")

    async def _run_listener(self, operation, label: str, guild_id: int | None) -> None:
        with self._ticket_operation(listener=True) as admitted:
            if admitted:
                await self._retry_listener_operation(operation, label, guild_id)

    async def _retry_listener_operation(self, operation, label: str, guild_id: int | None) -> None:
        for attempt in range(2):
            try:
                await operation()
                return
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.exception("GitHub Tickets %s failed", label)
                if guild_id is not None:
                    await self.support.report_operational_error(
                        guild_id=guild_id,
                        source="GitHubTickets",
                        action=label,
                        error=error,
                    )
                else:
                    await self.support.report_global_error(
                        source="GitHubTickets", action=label, error=error
                    )
                if attempt == 0:
                    await asyncio.sleep(1)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        await self._run_listener(
            lambda: self._handle_guild_channel_delete(channel),
            "guild channel deletion",
            guild_id=channel.guild.id,
        )

    async def _handle_guild_channel_delete(self, channel) -> None:
        guild_id = int(channel.guild.id)
        config_error: Exception | None = None
        try:
            guild_config = self.config.guild_from_id(guild_id)
            configured_channel_id = await guild_config.get_raw(
                "ticket_channel_id",
                default=None,
            )
            if configured_channel_id == channel.id:
                await guild_config.clear_raw("ticket_channel_id")
            configured_invite_channel_id = await guild_config.get_raw(
                "invite_channel_id",
                default=None,
            )
            if configured_invite_channel_id == channel.id:
                await guild_config.clear_raw("invite_channel_id")
        except Exception as error:
            config_error = error
        try:
            await self.coordinator.handle_channel_deleted(guild_id, int(channel.id))
        except Exception as store_error:
            if config_error is not None:
                raise store_error from config_error
            raise
        if config_error is not None:
            raise config_error

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        await self._run_listener(
            lambda: self._handle_guild_role_delete(role),
            "guild role deletion",
            guild_id=role.guild.id,
        )

    async def _handle_guild_role_delete(self, role) -> None:
        guild_id = int(role.guild.id)
        guild_config = self.config.guild_from_id(guild_id)
        role_ids = list(await guild_config.get_raw("participant_role_ids", default=[]))
        if role.id in role_ids:
            role_ids.remove(role.id)
            await guild_config.set_raw("participant_role_ids", value=role_ids)
            if self._serves(guild_id):
                self._participant_roles[guild_id] = frozenset(role_ids)
        ping_id = await guild_config.get_raw("invite_ping_target_id", default=None)
        ping_type = await guild_config.get_raw("invite_ping_target_type", default=None)
        if ping_id == role.id and ping_type == "role":
            await guild_config.clear_raw("invite_ping_target_id")
            await guild_config.clear_raw("invite_ping_target_type")

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        await self._run_listener(
            lambda: self._handle_guild_remove(guild),
            "guild removal",
            guild_id=guild.id,
        )

    async def _handle_guild_remove(self, guild) -> None:
        guild_id = int(guild.id)
        await self.store.delete_guild_state(guild_id)
        await self.config.guild_from_id(guild_id).clear()
        self._participant_roles.pop(guild_id, None)

    async def red_delete_data_for_user(
        self,
        *,
        requester: Literal["discord_deleted_user", "owner", "user", "user_strict"],
        user_id: int,
    ) -> None:
        del requester
        uid = int(user_id)
        self._onboarding_sent = {
            key for key in self._onboarding_sent if key[1] != uid
        }
        await self._device_flows.cancel_user(uid)
        now = datetime.now(timezone.utc)
        affected = await self.coordinator.redact_user(user_id, updated_at=now)
        for ticket in affected:
            if not self._serves(ticket.guild_id) or ticket.state is TicketState.CLAIMED:
                continue
            await self.coordinator.sync_projection(ticket.ticket_id)
        if any(ticket.next_action_at is not None for ticket in affected):
            self.scheduler.wake()

    @commands.group(name="githubtickets", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("githubtickets.help.githubtickets")
    async def githubtickets(self, ctx: commands.Context) -> None:
        await self._send_group_overview(ctx)

    @githubtickets.command(name="setupapp")
    @commands.is_owner()
    @message_doc("githubtickets.help.githubtickets_setupapp")
    async def githubtickets_setupapp(self, ctx: commands.Context) -> None:
        await self._ensure_github_runtime(start_loops=True)
        organization = (
            self._github_client.organization
            if self._github_client is not None
            else None
        )
        status = (
            catalog_text(
                "githubtickets.app.status_connected",
                organization=organization,
            )
            if organization is not None
            else catalog_text("githubtickets.app.status_not_configured")
        )
        if self._github_relay is not None:
            relay_status = (
                catalog_text("githubtickets.app.relay_connected")
                if self._github_relay.connected
                else catalog_text("githubtickets.app.relay_disconnected")
            )
            status = f"{status}\n{relay_status}"
        view = GitHubAppSetupView(
            self.support,
            owner_id=ctx.author.id,
            is_owner=self._is_bot_owner,
            configure_app=self._configure_github_app,
            clear_app=self._clear_github_app,
            current_organization=organization,
        )
        await send_reply(
            ctx,
            status,
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @githubtickets.command(name="rebuild")
    @message_doc("githubtickets.help.githubtickets_rebuild")
    async def githubtickets_rebuild(self, ctx: commands.Context) -> None:
        channel_id = (await self._get_guild_settings(ctx.guild.id)).ticket_channel_id
        if channel_id is None:
            await send_reply(ctx, presentation.TICKET_CHANNEL_NOT_CONFIGURED)
            return
        tickets = [
            ticket
            for ticket in await self.store.list_active_tickets()
            if ticket.guild_id == ctx.guild.id and ticket.channel_id == channel_id
        ]
        if not tickets:
            await send_reply(ctx, catalog_text("githubtickets.rebuild.empty"))
            return

        async def rebuild() -> str:
            async with self._rebuild_lock:
                return await self._rebuild_tickets(ctx.guild, channel_id, tickets)

        channel = ctx.guild.get_channel(channel_id)
        if channel is None or not self._can_rebuild(channel):
            await send_reply(ctx, catalog_text("githubtickets.rebuild.permissions"))
            return
        await send_reply(
            ctx,
            catalog_text(
                "githubtickets.rebuild.prompt",
                count=len(tickets),
                channel=channel.mention,
            ),
            view=RebuildConfirmation(self.support, ctx.author.id, rebuild),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _rebuild_tickets(
        self, guild: discord.Guild, channel_id: int, tickets: list[Ticket]
    ) -> str:
        counts: Counter[str] = Counter()
        for ticket in tickets:
            channel = guild.get_channel(channel_id)
            if (
                self._stopping
                or channel is None
                or not self._can_rebuild(channel)
                or (await self._get_guild_settings(guild.id)).ticket_channel_id
                != channel_id
            ):
                counts["failed"] += len(tickets) - sum(counts.values())
                break
            counts[await self.coordinator.rebuild(ticket)] += 1
        return with_problem_counts(
            catalog_text("githubtickets.rebuild.result", rebuilt=counts["rebuilt"] + counts["pending"]),
            {
                "githubtickets.rebuild.skipped": counts["skipped"],
                "githubtickets.rebuild.failed": counts["failed"],
                "githubtickets.rebuild.pending_cleanup": counts["pending"],
            },
        )

    @staticmethod
    def _can_rebuild(channel: discord.TextChannel) -> bool:
        permissions = channel.permissions_for(channel.guild.me)
        return (
            permissions.view_channel
            and permissions.read_message_history
            and permissions.send_messages
            and permissions.embed_links
            and permissions.create_public_threads
            and permissions.send_messages_in_threads
            and permissions.manage_messages
            and permissions.manage_threads
        )

    async def _send_group_overview(self, ctx: commands.Context) -> None:
        titles = {
            "githubtickets": catalog_text(
                "githubtickets.send_group_overview.github_tickets"
            ),
        }
        await command_overview.send_group_overview(
            ctx,
            lambda: self._send_configuration_overview(ctx),
            title=titles.get(ctx.command.name),
        )

    async def _send_configuration_overview(self, ctx: commands.Context) -> None:
        guild_settings = settings.GuildSettings.from_mapping(
            await self.config.guild(ctx.guild).all()
        )
        all_teams = await self.store.list_teams(ctx.guild.id, include_excluded=True)
        active_teams = tuple(team.name for team in all_teams if not team.excluded)
        excluded_teams = tuple(team.name for team in all_teams if team.excluded)
        content = presentation.configuration_overview(
            github_organization=(
                self._github_client.organization
                if self._github_client is not None
                else None
            ),
            parent_team_slug=guild_settings.parent_team_slug,
            ticket_channel=(
                f"<#{guild_settings.ticket_channel_id}>"
                if guild_settings.ticket_channel_id is not None
                else None
            ),
            invite_channel=(
                f"<#{guild_settings.invite_channel_id}>"
                if guild_settings.invite_channel_id is not None
                else None
            ),
            invite_ping=self._invite_ping_display(guild_settings),
            participant_roles=tuple(
                f"<@&{role_id}>" for role_id in guild_settings.participant_role_ids
            ),
            onboarding_dm=guild_settings.onboarding_dm,
            teams=active_teams,
            excluded_teams=excluded_teams,
            max_pings=guild_settings.max_pings,
            protection_seconds=guild_settings.protection_seconds,
            volunteer_seconds=guild_settings.volunteer_seconds,
            online_response_seconds=guild_settings.online_response_seconds,
            idle_response_seconds=guild_settings.idle_response_seconds,
            dnd_response_seconds=guild_settings.dnd_response_seconds,
            offline_response_seconds=guild_settings.offline_response_seconds,
            direct_response_seconds=guild_settings.direct_response_seconds,
        )
        for chunk in presentation.message_chunks(content):
            await send_private_reply(
                ctx,
                chunk,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    @githubtickets.group(
        name="channel",
        invoke_without_command=True,
        usage="[channel|clear]",
    )
    @message_doc("githubtickets.help.githubtickets_channel")
    async def githubtickets_channel(
        self,
        ctx: commands.Context,
        channel: discord.abc.GuildChannel | str | None = None,
    ) -> None:
        await self._configure_text_channel(
            ctx,
            channel,
            raw_key="ticket_channel_id",
            label=catalog_text("githubtickets.channel.ticket_channel"),
            missing=catalog_text(
                "githubtickets.channel.ticket_channel_is_not_configured"
            ),
        )

    @githubtickets_channel.command(name="set", hidden=True)
    @message_doc("githubtickets.help.githubtickets_channel_set")
    async def githubtickets_channel_set(
        self,
        ctx: commands.Context,
        channel: discord.abc.GuildChannel,
    ) -> None:
        if not isinstance(channel, discord.TextChannel):
            await send_reply(ctx, presentation.TICKET_CHANNEL_MUST_BE_TEXT)
            return
        await self._store_text_channel(
            ctx,
            channel,
            raw_key="ticket_channel_id",
        )

    async def _configure_text_channel(
        self,
        ctx: commands.Context,
        channel: discord.abc.GuildChannel | str | None,
        *,
        raw_key: str,
        label: str,
        missing: str,
    ) -> None:
        if channel is None:
            await self._show_text_channel(
                ctx, raw_key=raw_key, label=label, missing=missing
            )
            return
        if isinstance(channel, str):
            if channel.casefold() != "clear":
                raise commands.UserFeedbackCheckFailure(
                    catalog_text(
                        "githubtickets.configure_text_channel.provide_a_channel_or_use_clear"
                    )
                )
            await self.config.guild(ctx.guild).clear_raw(raw_key)
            await send_reply(ctx, presentation.TICKET_CHANNEL_CLEARED)
            return
        if not isinstance(channel, discord.TextChannel):
            await send_reply(ctx, presentation.TICKET_CHANNEL_MUST_BE_TEXT)
            return
        await self._store_text_channel(ctx, channel, raw_key=raw_key)

    async def _show_text_channel(
        self,
        ctx: commands.Context,
        *,
        raw_key: str,
        label: str,
        missing: str,
    ) -> None:
        if not command_overview.group_overview_is_private(ctx):
            await send_reply(
                ctx,
                catalog_text(
                    "githubtickets.show_text_channel.run_this_command_in_a_private_moderator"
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        guild_settings = settings.GuildSettings.from_mapping(
            await self.config.guild(ctx.guild).all()
        )
        channel_id = getattr(guild_settings, raw_key)
        text = (
            missing
            if channel_id is None
            else catalog_text(
                "githubtickets.show_text_channel", label=label, channel_id=channel_id
            )
        )
        await send_private_reply(
            ctx,
            text,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _store_text_channel(
        self,
        ctx: commands.Context,
        channel: discord.abc.GuildChannel,
        *,
        raw_key: str,
    ) -> None:
        await self.config.guild(ctx.guild).set_raw(raw_key, value=channel.id)
        await send_reply(
            ctx,
            presentation.ticket_channel_set(channel.mention),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @githubtickets.group(name="invite", invoke_without_command=True)
    @message_doc("githubtickets.help.githubtickets_invite")
    async def githubtickets_invite(self, ctx: commands.Context) -> None:
        await self._send_group_overview(ctx)

    @githubtickets_invite.command(name="channel", usage="[channel|clear]")
    @message_doc("githubtickets.help.githubtickets_invite_channel")
    async def githubtickets_invite_channel(
        self,
        ctx: commands.Context,
        channel: discord.abc.GuildChannel | str | None = None,
    ) -> None:
        if channel is None:
            await self._show_text_channel(
                ctx,
                raw_key="invite_channel_id",
                label=catalog_text("githubtickets.invite.channel_label"),
                missing=catalog_text("githubtickets.invite.channel_not_configured"),
            )
            return
        if isinstance(channel, str):
            if channel.casefold() != "clear":
                raise commands.UserFeedbackCheckFailure(
                    catalog_text(
                        "githubtickets.configure_text_channel.provide_a_channel_or_use_clear"
                    )
                )
            await self.config.guild(ctx.guild).clear_raw("invite_channel_id")
            await send_reply(ctx, catalog_text("githubtickets.invite.channel_cleared"))
            return
        if not isinstance(channel, discord.TextChannel) or not command_overview.channel_is_private(
            ctx.guild, channel
        ):
            await send_reply(
                ctx,
                catalog_text("githubtickets.invite.channel_must_be_private"),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await self.config.guild(ctx.guild).set_raw("invite_channel_id", value=channel.id)
        await send_reply(
            ctx,
            catalog_text(
                "githubtickets.invite.channel_set",
                channel_mention=channel.mention,
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @githubtickets_invite.command(name="ping", usage="[role|member|clear]")
    @message_doc("githubtickets.help.githubtickets_invite_ping")
    async def githubtickets_invite_ping(
        self,
        ctx: commands.Context,
        target: discord.Role | discord.Member | str | None = None,
    ) -> None:
        if target is None:
            if not command_overview.group_overview_is_private(ctx):
                await send_reply(
                    ctx,
                    catalog_text(
                        "githubtickets.show_text_channel.run_this_command_in_a_private_moderator"
                    ),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return
            guild_settings = await self._get_guild_settings(ctx.guild.id)
            display = self._invite_ping_display(guild_settings)
            text = (
                catalog_text("githubtickets.invite.ping_current", target=display)
                if display is not None
                else catalog_text("githubtickets.invite.ping_not_configured")
            )
            await send_private_reply(
                ctx,
                text,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if isinstance(target, str):
            if target.casefold() != "clear":
                raise commands.UserFeedbackCheckFailure(
                    catalog_text("githubtickets.invite.ping_invalid")
                )
            await self.config.guild(ctx.guild).clear_raw("invite_ping_target_id")
            await self.config.guild(ctx.guild).clear_raw("invite_ping_target_type")
            await send_reply(ctx, catalog_text("githubtickets.invite.ping_cleared"))
            return
        target_type = "role" if isinstance(target, discord.Role) else "user"
        await self.config.guild(ctx.guild).set_raw(
            "invite_ping_target_id", value=target.id
        )
        await self.config.guild(ctx.guild).set_raw(
            "invite_ping_target_type", value=target_type
        )
        await send_reply(
            ctx,
            catalog_text("githubtickets.invite.ping_set", target=target.mention),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @staticmethod
    def _invite_ping_display(guild_settings: settings.GuildSettings) -> str | None:
        if (
            guild_settings.invite_ping_target_id is None
            or guild_settings.invite_ping_target_type is None
        ):
            return None
        if guild_settings.invite_ping_target_type == "role":
            return f"<@&{guild_settings.invite_ping_target_id}>"
        return f"<@{guild_settings.invite_ping_target_id}>"

    @githubtickets.group(name="role", invoke_without_command=True)
    @message_doc("githubtickets.help.githubtickets_role")
    async def githubtickets_role(self, ctx: commands.Context) -> None:
        await self._send_group_overview(ctx)

    @githubtickets_role.command(name="add")
    @message_doc("githubtickets.help.githubtickets_role_add")
    async def githubtickets_role_add(
        self,
        ctx: commands.Context,
        role: discord.Role,
    ) -> None:
        guild_config = self.config.guild(ctx.guild)
        role_ids = list(await guild_config.get_raw("participant_role_ids", default=[]))
        if role.id in role_ids:
            await send_reply(ctx, presentation.ROLE_ALREADY_CONFIGURED)
            return
        role_ids.append(role.id)
        await guild_config.set_raw("participant_role_ids", value=role_ids)
        self._participant_roles[ctx.guild.id] = frozenset(role_ids)
        await send_reply(
            ctx,
            presentation.participant_role_added(role.mention),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @githubtickets_role.command(name="remove")
    @message_doc("githubtickets.help.githubtickets_role_remove")
    async def githubtickets_role_remove(
        self,
        ctx: commands.Context,
        role: discord.Role,
    ) -> None:
        guild_config = self.config.guild(ctx.guild)
        role_ids = list(await guild_config.get_raw("participant_role_ids", default=[]))
        if role.id not in role_ids:
            await send_reply(ctx, presentation.ROLE_NOT_CONFIGURED)
            return
        role_ids.remove(role.id)
        await guild_config.set_raw("participant_role_ids", value=role_ids)
        self._participant_roles[ctx.guild.id] = frozenset(role_ids)
        await send_reply(
            ctx,
            presentation.participant_role_removed(role.mention),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @githubtickets.group(name="team", invoke_without_command=True)
    @message_doc("githubtickets.help.githubtickets_team")
    async def githubtickets_team(self, ctx: commands.Context) -> None:
        await self._send_group_overview(ctx)

    @githubtickets_team.command(name="parent", usage="[slug]")
    @message_doc("githubtickets.help.githubtickets_team_parent")
    async def githubtickets_team_parent(
        self,
        ctx: commands.Context,
        *,
        slug: str | None = None,
    ) -> None:
        if slug is None or not self._strip_matching_quotes(slug):
            guild_settings = await self._get_guild_settings(ctx.guild.id)
            prefix = getattr(ctx, "clean_prefix", "[p]")
            await send_reply(
                ctx,
                catalog_text(
                    "githubtickets.team.parent_current",
                    parent_team=guild_settings.parent_team_slug,
                    prefix=prefix,
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        cleaned = self._strip_matching_quotes(slug)
        if self._github_client is not None:
            try:
                all_teams = await self._github_client.list_org_teams()
                select_leaf_child_teams(all_teams, cleaned, raise_if_missing=True)
            except ParentTeamNotFoundError:
                await send_reply(
                    ctx,
                    catalog_text(
                        "githubtickets.team.parent_not_found",
                        parent_team=cleaned,
                        organization=self._github_client.organization,
                    ),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return
            except GitHubRequestError:
                await send_reply(ctx, catalog_text("githubtickets.team.sync_failed"))
                return
        await self.config.guild(ctx.guild).set_raw("parent_team_slug", value=cleaned)
        await send_reply(
            ctx,
            catalog_text("githubtickets.team.parent_set", parent_team=cleaned),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @githubtickets_team.command(name="sync")
    @message_doc("githubtickets.help.githubtickets_team_sync")
    async def githubtickets_team_sync(self, ctx: commands.Context) -> None:
        sync_service = await self._ensure_github_runtime(start_loops=True)
        if sync_service is None:
            await send_reply(ctx, presentation.GITHUB_NOT_CONFIGURED)
            return
        guild_settings = await self._get_guild_settings(ctx.guild.id)
        try:
            teams = await sync_service.sync_guild_teams(
                ctx.guild.id, parent_slug=guild_settings.parent_team_slug
            )
        except ParentTeamNotFoundError:
            org = (
                self._github_client.organization
                if self._github_client is not None
                else "GitHub"
            )
            await send_reply(
                ctx,
                catalog_text(
                    "githubtickets.team.parent_not_found",
                    parent_team=guild_settings.parent_team_slug,
                    organization=org,
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        except GitHubRequestError:
            await send_reply(ctx, catalog_text("githubtickets.team.sync_failed"))
            return
        await send_reply(
            ctx,
            catalog_text(
                "githubtickets.team.synced",
                count=len(teams),
                parent_team=guild_settings.parent_team_slug,
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @githubtickets_team.command(name="exclude")
    @message_doc("githubtickets.help.githubtickets_team_exclude")
    async def githubtickets_team_exclude(
        self,
        ctx: commands.Context,
        *,
        team: str,
    ) -> None:
        await self._toggle_team_excluded(ctx, team, excluded=True)

    @githubtickets_team.command(name="include")
    @message_doc("githubtickets.help.githubtickets_team_include")
    async def githubtickets_team_include(
        self,
        ctx: commands.Context,
        *,
        team: str,
    ) -> None:
        await self._toggle_team_excluded(ctx, team, excluded=False)

    async def _toggle_team_excluded(
        self,
        ctx: commands.Context,
        query: str,
        *,
        excluded: bool,
    ) -> None:
        matched = await self._find_synced_team(ctx.guild.id, query)
        if matched is None:
            await send_reply(ctx, catalog_text("githubtickets.team.not_found"))
            return
        updated = await self.store.set_team_excluded(
            ctx.guild.id, matched.team_id, excluded
        )
        if updated is None:
            await send_reply(ctx, catalog_text("githubtickets.team.not_found"))
            return
        key = "githubtickets.team.excluded" if excluded else "githubtickets.team.included"
        await send_reply(
            ctx,
            catalog_text(key, team=updated.name),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @staticmethod
    def _strip_matching_quotes(value: str) -> str:
        cleaned = value.strip()
        if cleaned and cleaned[0] in ('"', "'") and cleaned.endswith(cleaned[0]) and len(cleaned) > 1:
            cleaned = cleaned[1:-1].strip()
        return cleaned

    async def _find_synced_team(
        self, guild_id: int, query: str
    ) -> ReviewTeam | None:
        target = self._strip_matching_quotes(query).casefold()
        if not target:
            return None
        for team in await self.store.list_teams(guild_id, include_excluded=True):
            if team.slug.casefold() == target or team.name.casefold() == target:
                return team
        return None

    async def _load_complete_guild_members(
        self, guild: discord.Guild
    ) -> tuple[discord.Member, ...] | None:
        guild_id = int(guild.id)
        if getattr(guild, "unavailable", False):
            return None
        chunked_members = None
        if not bool(getattr(guild, "chunked", True)) and callable(
            getattr(guild, "chunk", None)
        ):
            try:
                chunked_members = await asyncio.wait_for(
                    guild.chunk(cache=True), timeout=30
                )
            except (asyncio.TimeoutError, discord.HTTPException, OSError) as error:
                log.warning(
                    "GitHub Tickets guild member chunk failed (guild=%s, error=%s)",
                    guild_id,
                    type(error).__name__,
                )
                return None
        if hasattr(guild, "chunked"):
            return complete_guild_members(guild, chunked_members)
        return tuple(getattr(guild, "members", ()))

    async def _collect_onboarding_candidates(
        self, guild: discord.Guild
    ) -> tuple[int, ...] | None:
        guild_id = int(guild.id)
        participant_roles = self._participant_roles.get(guild_id, frozenset())
        if not participant_roles:
            return ()
        members = await self._load_complete_guild_members(guild)
        if members is None:
            return None
        profiles_by_id = {
            profile.user_id: profile
            for profile in await self.store.list_profiles(guild_id)
        }
        candidate_ids: list[int] = []
        for index, member in enumerate(members):
            if index > 0 and index % 50 == 0:
                await asyncio.sleep(0)
            if getattr(member, "bot", False):
                continue
            role_ids = {int(role.id) for role in getattr(member, "roles", ())}
            if not (role_ids & participant_roles):
                continue
            profile = profiles_by_id.get(int(member.id))
            if profile is not None and profile.github_verified:
                continue
            candidate_ids.append(int(member.id))
        return tuple(candidate_ids)

    async def _start_onboarding_backfill(
        self,
        interaction: discord.Interaction,
        *,
        guild_id: int,
        member_ids: tuple[int, ...],
        prompt_gen: int,
    ) -> None:
        no_mentions = discord.AllowedMentions.none()
        onboarding_enabled = (await self._get_guild_settings(guild_id)).onboarding_dm
        if (
            self._stopping
            or self._onboarding_generations.get(guild_id, 0) != prompt_gen
            or not onboarding_enabled
        ):
            await interaction.response.edit_message(
                content=catalog_text("githubtickets.onboarding.backfill_cancelled"),
                view=None,
                allowed_mentions=no_mentions,
            )
            return
        if self._onboarding_backfill_active(guild_id):
            await interaction.response.edit_message(
                content=catalog_text(
                    "githubtickets.onboarding.backfill_already_running"
                ),
                view=None,
                allowed_mentions=no_mentions,
            )
            return
        ready = asyncio.Event()
        task = asyncio.create_task(
            self._run_onboarding_backfill(
                guild_id,
                member_ids,
                interaction.message,
                ready,
                generation=prompt_gen,
            ),
            name=f"github-onboarding-backfill-{guild_id}",
        )
        run = _OnboardingBackfillRun(
            generation=prompt_gen,
            task=task,
            message=interaction.message,
        )
        self._onboarding_backfills[guild_id] = run

        def _cleanup(completed: asyncio.Task[None]) -> None:
            current = self._onboarding_backfills.get(guild_id)
            if current is run and current.task is completed:
                self._onboarding_backfills.pop(guild_id, None)

        task.add_done_callback(_cleanup)
        try:
            await interaction.response.edit_message(
                content=catalog_text(
                    "githubtickets.onboarding.backfill_running",
                    count=len(member_ids),
                ),
                view=None,
                allowed_mentions=no_mentions,
            )
        except Exception:
            if self._onboarding_backfills.get(guild_id) is run:
                self._onboarding_backfills.pop(guild_id, None)
            task.cancel()
            raise
        if (
            self._stopping
            or self._onboarding_generations.get(guild_id, 0) != prompt_gen
        ):
            await self._cancel_onboarding_backfill(
                guild_id, expected_run=run, edit_cancelled=False
            )
            if not self._stopping and interaction.message is not None:
                await self._edit_onboarding_message(
                    interaction.message,
                    catalog_text("githubtickets.onboarding.backfill_cancelled"),
                    guild_id=guild_id,
                )
            return
        run.started = True
        ready.set()

    async def _enable_onboarding_dm(
        self,
        ctx: commands.Context,
        guild_id: int,
    ) -> None:
        no_mentions = discord.AllowedMentions.none()
        await self.config.guild(ctx.guild).onboarding_dm.set(True)
        if self._onboarding_backfill_active(guild_id):
            await send_reply(
                ctx,
                catalog_text("githubtickets.onboarding.backfill_already_running"),
                allowed_mentions=no_mentions,
            )
            return
        prompt_gen = self._bump_onboarding_generation(guild_id)
        member_ids = await self._collect_onboarding_candidates(ctx.guild)
        if (
            self._stopping
            or self._onboarding_generations.get(guild_id, 0) != prompt_gen
        ):
            return
        if member_ids is None:
            await send_reply(
                ctx,
                catalog_text("githubtickets.onboarding.incomplete_cache"),
                allowed_mentions=no_mentions,
            )
            return
        if not member_ids:
            await send_reply(
                ctx,
                catalog_text("githubtickets.onboarding.enabled"),
                allowed_mentions=no_mentions,
            )
            return

        async def start_backfill(interaction: discord.Interaction) -> None:
            await self._start_onboarding_backfill(
                interaction,
                guild_id=guild_id,
                member_ids=member_ids,
                prompt_gen=prompt_gen,
            )

        await send_reply(
            ctx,
            catalog_text(
                "githubtickets.onboarding.backfill_prompt",
                count=len(member_ids),
            ),
            view=OnboardingBackfillView(
                self.support,
                guild_id=guild_id,
                owner_id=int(ctx.author.id),
                count=len(member_ids),
                on_confirm=start_backfill,
            ),
            allowed_mentions=no_mentions,
        )

    @githubtickets.command(
        name="onboardingdm",
        usage="<on|off>",
        extras={
            "read_help": catalog_text("githubtickets.help.githubtickets_onboardingdm_read")
        },
    )
    @message_doc("githubtickets.help.githubtickets_onboardingdm")
    async def githubtickets_onboardingdm(
        self,
        ctx: commands.Context,
        state: str | None = None,
    ) -> None:
        prefix = getattr(ctx, "clean_prefix", "[p]")
        guild_id = int(ctx.guild.id)
        no_mentions = discord.AllowedMentions.none()
        if state is None:
            guild_settings = await self._get_guild_settings(guild_id)
            status = (
                catalog_text("githubtickets.configuration_overview.onboarding_dm_enabled")
                if guild_settings.onboarding_dm
                else catalog_text("githubtickets.configuration_overview.onboarding_dm_disabled")
            )
            await send_reply(
                ctx,
                catalog_text(
                    "githubtickets.onboarding.status",
                    status=status,
                    prefix=prefix,
                ),
                allowed_mentions=no_mentions,
            )
            return
        normalized = state.strip().casefold()
        if normalized not in ("on", "off"):
            await send_reply(
                ctx,
                catalog_text("githubtickets.onboarding.usage", prefix=prefix),
                allowed_mentions=no_mentions,
            )
            return
        if normalized == "off":
            await self.config.guild(ctx.guild).onboarding_dm.set(False)
            self._bump_onboarding_generation(guild_id)
            await self._cancel_onboarding_backfill(guild_id, edit_cancelled=True)
            await send_reply(
                ctx,
                catalog_text("githubtickets.onboarding.disabled"),
                allowed_mentions=no_mentions,
            )
            return
        await self._enable_onboarding_dm(ctx, guild_id)

    @githubtickets.command(name="maxpings")
    @message_doc("githubtickets.help.githubtickets_maxpings")
    async def githubtickets_maxpings(
        self,
        ctx: commands.Context,
        count: int,
    ) -> None:
        if count < 0:
            await send_reply(ctx, presentation.MAXIMUM_PINGS_NEGATIVE)
            return
        await self.config.guild(ctx.guild).set_raw("max_pings", value=count)
        await send_reply(ctx, presentation.maximum_pings_set(count))

    @githubtickets.group(name="timing", invoke_without_command=True)
    @message_doc("githubtickets.help.githubtickets_timing")
    async def githubtickets_timing(self, ctx: commands.Context) -> None:
        await self._send_group_overview(ctx)

    @githubtickets_timing.command(name="protection")
    @message_doc("githubtickets.help.githubtickets_timing_protection")
    async def githubtickets_timing_protection(
        self, ctx: commands.Context, duration: str
    ) -> None:
        await self._set_timing(
            ctx,
            "protection_seconds",
            catalog_text("githubtickets.timing_protection.protection_period"),
            duration,
        )

    @githubtickets_timing.command(name="volunteer")
    @message_doc("githubtickets.help.githubtickets_timing_volunteer")
    async def githubtickets_timing_volunteer(
        self, ctx: commands.Context, duration: str
    ) -> None:
        await self._set_timing(
            ctx,
            "volunteer_seconds",
            catalog_text("githubtickets.timing_volunteer.initial_volunteer_window"),
            duration,
        )

    @githubtickets_timing.command(name="online")
    @message_doc("githubtickets.help.githubtickets_timing_online")
    async def githubtickets_timing_online(
        self, ctx: commands.Context, duration: str
    ) -> None:
        await self._set_timing(
            ctx,
            "online_response_seconds",
            catalog_text("githubtickets.timing_online.online_response_time"),
            duration,
        )

    @githubtickets_timing.command(name="idle")
    @message_doc("githubtickets.help.githubtickets_timing_idle")
    async def githubtickets_timing_idle(
        self, ctx: commands.Context, duration: str
    ) -> None:
        await self._set_timing(
            ctx,
            "idle_response_seconds",
            catalog_text("githubtickets.timing_idle.idle_response_time"),
            duration,
        )

    @githubtickets_timing.command(name="donotdisturb")
    @message_doc("githubtickets.help.githubtickets_timing_donotdisturb")
    async def githubtickets_timing_donotdisturb(
        self, ctx: commands.Context, duration: str
    ) -> None:
        await self._set_timing(
            ctx,
            "dnd_response_seconds",
            catalog_text(
                "githubtickets.timing_donotdisturb.do_not_disturb_response_time"
            ),
            duration,
        )

    @githubtickets_timing.command(name="offline")
    @message_doc("githubtickets.help.githubtickets_timing_offline")
    async def githubtickets_timing_offline(
        self, ctx: commands.Context, duration: str
    ) -> None:
        await self._set_timing(
            ctx,
            "offline_response_seconds",
            catalog_text("githubtickets.timing_offline.offline_response_time"),
            duration,
        )

    @githubtickets_timing.command(name="direct")
    @message_doc("githubtickets.help.githubtickets_timing_direct")
    async def githubtickets_timing_direct(
        self, ctx: commands.Context, duration: str
    ) -> None:
        await self._set_timing(
            ctx,
            "direct_response_seconds",
            catalog_text("githubtickets.timing_direct.direct_response_time"),
            duration,
        )

    async def _set_timing(
        self,
        ctx: commands.Context,
        key: str,
        label: str,
        duration: str,
    ) -> None:
        try:
            seconds = settings.parse_duration(duration)
        except settings.NegativeDuration:
            await send_reply(ctx, presentation.DURATION_NEGATIVE)
            return
        except settings.InvalidDuration:
            await send_reply(ctx, presentation.INVALID_DURATION)
            return
        await self.config.guild(ctx.guild).set_raw(key, value=seconds)
        await send_reply(ctx, presentation.timing_set(label, seconds))

    @githubtickets.group(name="profile", invoke_without_command=True)
    @message_doc("githubtickets.help.githubtickets_profile")
    async def githubtickets_profile(self, ctx: commands.Context) -> None:
        await self._send_group_overview(ctx)

    @githubtickets_profile.command(name="clear")
    @message_doc("githubtickets.help.githubtickets_profile_clear")
    async def githubtickets_profile_clear(
        self,
        ctx: commands.Context,
        user_id: str,
    ) -> None:
        parsed_user_id = profile_user_id(user_id)
        if parsed_user_id is None:
            await send_reply(ctx, presentation.INVALID_USER_ID)
            return
        await self._device_flows.cancel(ctx.guild.id, parsed_user_id)
        await self.store.save_profile(
            guild_id=ctx.guild.id,
            user_id=parsed_user_id,
            github_user_id=None,
            github_username=None,
            automatic_pings=False,
            updated_at=datetime.now(timezone.utc),
        )
        await send_reply(ctx, presentation.profile_cleared(parsed_user_id))

    @githubtickets_profile.group(name="pings", invoke_without_command=True)
    @message_doc("githubtickets.help.githubtickets_profile_pings")
    async def githubtickets_profile_pings(self, ctx: commands.Context) -> None:
        await self._send_group_overview(ctx)

    @githubtickets_profile_pings.command(name="summary")
    @message_doc("githubtickets.help.githubtickets_profile_pings_summary")
    async def githubtickets_profile_pings_summary(self, ctx: commands.Context) -> None:
        await self._send_ping_report(ctx)

    @githubtickets_profile_pings.command(name="enabled")
    @message_doc("githubtickets.help.githubtickets_profile_pings_enabled")
    async def githubtickets_profile_pings_enabled(self, ctx: commands.Context) -> None:
        await self._send_ping_report(ctx, automatic_pings=True)

    @githubtickets_profile_pings.command(name="disabled")
    @message_doc("githubtickets.help.githubtickets_profile_pings_disabled")
    async def githubtickets_profile_pings_disabled(
        self, ctx: commands.Context
    ) -> None:
        await self._send_ping_report(ctx, automatic_pings=False)

    async def _send_ping_report(
        self, ctx: commands.Context, *, automatic_pings: bool | None = None
    ) -> None:
        if not command_overview.channel_is_private(ctx.guild, ctx.channel):
            raise commands.UserFeedbackCheckFailure(
                catalog_text(
                    "githubtickets.send_ping_report.run_this_command_in_a_channel_hidden"
                )
            )
        profiles = await self.store.list_profiles(ctx.guild.id)
        pages: tuple[str, ...]
        if automatic_pings is None:
            pages = (
                presentation.ping_summary(
                    total=len(profiles),
                    enabled=sum(profile.automatic_pings for profile in profiles),
                ),
            )
        else:
            users = []
            for profile in profiles:
                if profile.automatic_pings != automatic_pings:
                    continue
                member = ctx.guild.get_member(profile.user_id)
                name = (
                    member.name
                    if member is not None
                    else catalog_text(
                        "githubtickets.send_ping_report.discord_username_unavailable"
                    )
                )
                labels = [f"<@{profile.user_id}>", name]
                if profile.github_username:
                    labels.append(
                        presentation.linked_github_username(
                            profile.github_username, verified=profile.github_verified
                        )
                    )
                line = " | ".join(
                    discord.utils.escape_mentions(discord.utils.escape_markdown(label))
                    if index
                    else label
                    for index, label in enumerate(labels)
                )
                users.append((name.casefold(), profile.user_id, line))
            users.sort()
            pages = presentation.ping_profile_pages(
                enabled=automatic_pings, users=[line for _, _, line in users]
            )
        for page in pages:
            await send_private_reply(
                ctx, page, allowed_mentions=discord.AllowedMentions.none()
            )

    @githubtickets_profile.group(name="github", invoke_without_command=True)
    @message_doc("githubtickets.help.githubtickets_profile_github")
    async def githubtickets_profile_github(self, ctx: commands.Context) -> None:
        await self._send_group_overview(ctx)

    @githubtickets_profile_github.command(name="summary")
    @message_doc("githubtickets.help.githubtickets_profile_github_summary")
    async def githubtickets_profile_github_summary(self, ctx: commands.Context) -> None:
        await self._send_github_verification_report(ctx)

    @githubtickets_profile_github.command(name="verified")
    @message_doc("githubtickets.help.githubtickets_profile_github_verified")
    async def githubtickets_profile_github_verified(
        self, ctx: commands.Context
    ) -> None:
        await self._send_github_verification_report(ctx, verified=True)

    @githubtickets_profile_github.command(name="unverified")
    @message_doc("githubtickets.help.githubtickets_profile_github_unverified")
    async def githubtickets_profile_github_unverified(
        self, ctx: commands.Context
    ) -> None:
        await self._send_github_verification_report(ctx, verified=False)

    @staticmethod
    def _github_verification_line(
        member_id: int,
        member_name: str,
        github_username: str | None,
        *,
        is_verified: bool,
    ) -> str:
        escaped_name = discord.utils.escape_mentions(
            discord.utils.escape_markdown(member_name)
        )
        line = catalog_text(
            "githubtickets.profile_line",
            user_id=member_id,
            discord_name=escaped_name,
        )
        if not github_username:
            return line
        escaped_github = discord.utils.escape_mentions(
            discord.utils.escape_markdown(github_username)
        )
        github_label = (
            escaped_github
            if is_verified
            else catalog_text(
                "githubtickets.developer_profile.unverified",
                github_username=escaped_github,
            )
        )
        return line + catalog_text(
            "githubtickets.profile_line_github_username",
            github_username=github_label,
        )

    async def _build_github_verification_pages(
        self,
        guild_id: int,
        members: tuple[discord.Member, ...],
        participant_roles: frozenset[int],
        *,
        verified: bool | None,
    ) -> tuple[str, ...]:
        profiles_by_id = {
            profile.user_id: profile
            for profile in await self.store.list_profiles(guild_id)
        }
        total = 0
        verified_count = 0
        unverified_linked = 0
        users: list[tuple[str, int, str]] = []
        for index, member in enumerate(members):
            if index > 0 and index % 50 == 0:
                await asyncio.sleep(0)
            if getattr(member, "bot", False):
                continue
            role_ids = {int(role.id) for role in getattr(member, "roles", ())}
            if not (role_ids & participant_roles):
                continue
            member_id = int(member.id)
            profile = profiles_by_id.get(member_id)
            github_username = profile.github_username if profile is not None else None
            is_verified = (
                profile is not None
                and profile.github_verified
                and bool(github_username)
            )
            total += 1
            if is_verified:
                verified_count += 1
            elif github_username:
                unverified_linked += 1
            if verified is None or is_verified != verified:
                continue
            line = self._github_verification_line(
                member_id, member.name, github_username, is_verified=is_verified
            )
            users.append((member.name.casefold(), member_id, line))
        if verified is None:
            return (
                presentation.github_verification_summary(
                    total=total,
                    verified=verified_count,
                    unverified_linked=unverified_linked,
                ),
            )
        users.sort()
        return presentation.github_verification_pages(
            verified=verified, users=[line for _, _, line in users]
        )

    async def _send_github_verification_report(
        self, ctx: commands.Context, *, verified: bool | None = None
    ) -> None:
        if not command_overview.channel_is_private(ctx.guild, ctx.channel):
            raise commands.UserFeedbackCheckFailure(
                catalog_text(
                    "githubtickets.send_ping_report.run_this_command_in_a_channel_hidden"
                )
            )
        guild_id = int(ctx.guild.id)
        participant_roles = self._participant_roles.get(guild_id, frozenset())
        no_mentions = discord.AllowedMentions.none()
        if not participant_roles:
            pages = (
                (
                    presentation.github_verification_summary(
                        total=0, verified=0, unverified_linked=0
                    ),
                )
                if verified is None
                else presentation.github_verification_pages(verified=verified, users=())
            )
        else:
            members = await self._load_complete_guild_members(ctx.guild)
            if members is None:
                await send_private_reply(
                    ctx,
                    catalog_text("githubtickets.github_verification.incomplete_cache"),
                    allowed_mentions=no_mentions,
                )
                return
            pages = await self._build_github_verification_pages(
                guild_id, members, participant_roles, verified=verified
            )
        for page in pages:
            await send_private_reply(ctx, page, allowed_mentions=no_mentions)
