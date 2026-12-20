from __future__ import annotations

import asyncio
import logging
from collections import Counter
from datetime import datetime, timezone
from typing import Literal

import discord
from redbot.core import Config, commands
from redbot.core.bot import Red
from redbot.core.data_manager import cog_data_path

from NHCogs.command_reply import send_interaction_reply, send_private_reply, send_reply
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.gateway_capabilities import GatewayCapabilityUnavailable, require
from NHCogs.messages import message as catalog_text
from NHCogs.messages import message_doc

from .. import command_overview
from ..settings_store import resolve_settings_store
from ..storage import close_sqlite_async
from . import presentation, settings
from .coordinator import TicketActor, TicketCoordinator, TicketResult
from .dashboard import (
    GitHubTicketsDashboard,
    RebuildConfirmation,
    send_developer_profile,
    send_new_ticket_modal,
)
from .discord_projection import DiscordTicketProjection
from .models import (
    CategoryAlreadyExists,
    CategoryLimitReached,
    InvalidCategoryName,
    PresenceTier,
    Ticket,
    TicketState,
)
from .pull_requests import PullRequest, PullState
from .routing import CandidateFacts
from .scheduler import DeadlineScheduler
from .store import MAX_CATEGORY_NAME_LENGTH, GitHubTicketsStore
from .ticket_views import TicketControls

log = logging.getLogger(__name__)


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
        self._settings_store = resolve_settings_store(support, cog_data_path(raw_name="NHCogs"))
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
        self.store = GitHubTicketsStore(cog_data_path(self) / "githubtickets.sqlite")
        self._participant_roles: dict[int, frozenset[int]] = {}
        self.projection = DiscordTicketProjection(bot, self._ticket_view)
        self.coordinator = TicketCoordinator(
            self.store,
            self.projection,
            support=support,
            get_settings=self._get_guild_settings,
            get_candidates=self._get_candidates,
            wake_deadlines=self._wake_deadlines,
        )
        self.scheduler = DeadlineScheduler(
            self.store, self._process_due_deadline, support=support,
            report_ticket_error=self._report_deadline_error,
        )
        self._startup_task: asyncio.Task[None] | None = None
        self._prune_task: asyncio.Task[None] | None = None
        self._rebuild_lock = asyncio.Lock()
        self._stopping = False
        self._restoring_ticket_id: int | None = None
        self._new_ticket_command = discord.app_commands.Command(
            name=presentation.NEW_TICKET_COMMAND,
            description=presentation.NEW_TICKET_COMMAND_DESCRIPTION,
            callback=self._safe_open_new_ticket,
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

    async def cog_command_error(self, ctx: commands.Context, error: commands.CommandError) -> None:
        await self.support.handle_command_error(ctx, error, source="GitHubTickets")

    async def cog_check(self, ctx: commands.Context) -> bool:
        if ctx.guild is None:
            return False
        permissions = ctx.channel.permissions_for(ctx.author)
        return bool(permissions.manage_messages)

    async def cog_load(self) -> None:
        self._stopping = False
        self.store.open()
        await self.store.initialize()
        await self._settings_store.initialize()
        await self.config.migrate_from_red_config(self._legacy_config)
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
            await close_sqlite_async(self.store.close)

    async def _stop_workers(self) -> None:
        self._stopping = True
        self._unregister_application_commands()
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
        if self._prune_task is not None:
            self._prune_task.cancel()
            await asyncio.gather(self._prune_task, return_exceptions=True)
            self._prune_task = None
        # Drain the in-flight ticket before closing the scheduler and SQLite
        async with self._rebuild_lock:
            await self.scheduler.close()

    async def _restore_runtime(self) -> None:
        await self.bot.wait_until_red_ready()
        while True:
            try:
                await self._restore_runtime_once()
                self.scheduler.start()
                self._prune_task = asyncio.create_task(self._prune_loop(), name="github-tickets-prune")
                return
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.exception("GitHub Tickets startup restore iteration failed")
                if self._restoring_ticket_id is not None:
                    await self._report_deadline_error(self._restoring_ticket_id, error, action="restore ticket")
                else:
                    await self.support.report_global_error(source="GitHubTickets", action="startup restore", error=error)
                self.scheduler.start()
                await asyncio.sleep(1)

    async def _prune_loop(self) -> None:
        await asyncio.sleep(60)
        while True:
            try:
                await self._prune_tickets()
            except Exception as error:
                log.exception("GitHub Tickets cleanup failed")
                await self.support.report_global_error(
                    source="GitHubTickets", action="check pull requests", error=error,
                )
            await asyncio.sleep(6 * 3600)

    async def _prune_tickets(self) -> None:
        grouped: dict[str, tuple[PullRequest, list[int]]] = {}
        for ticket in await self.store.list_active_tickets():
            pull = PullRequest.parse(ticket.pr_url)
            if pull is not None:
                _, ids = grouped.setdefault(pull.link.casefold(), (pull, []))
                ids.append(ticket.ticket_id)

        pulls = self.coordinator.pulls
        for pull, ticket_ids in grouped.values():
            for _ in range(2):
                delay = pulls.background_delay()
                if delay > 0:
                    await asyncio.sleep(delay)
                state = await pulls.check(pull, background=True)
                if state is not PullState.RATE_LIMITED:
                    break
            else:
                return
            if state is not PullState.CLOSED:
                continue
            for ticket_id in ticket_ids:
                result = await self.coordinator.prune_closed(ticket_id, pull)
                if result.finished_ticket is not None:
                    await self._log_finished_ticket(result.finished_ticket, self.bot.user.id)

    async def _restore_runtime_once(self) -> None:
        self._restoring_ticket_id = None
        await self._refresh_participant_roles()
        for ticket in await self.store.list_projection_cleanup_tickets():
            self._restoring_ticket_id = ticket.ticket_id
            await self.coordinator.recover_projection_cleanup(ticket.ticket_id)
        self._restoring_ticket_id = None
        for ticket in await self.store.list_active_tickets():
            if ticket.message_id is None or ticket.message_id in self._restored_view_message_ids:
                continue
            self._restoring_ticket_id = ticket.ticket_id
            self.bot.add_view(self._ticket_view(ticket), message_id=ticket.message_id)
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
            self.support.schedule_error(source="GitHubTickets", action="startup task", error=error)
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
                        self.support.schedule_error(source="GitHubTickets", action="restore application command", error=error)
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
                        self.support.schedule_error(source="GitHubTickets", action="restore application command", error=error)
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
            create_ticket=self.coordinator.create_ticket,
            actor_factory=self._actor_from_interaction,
            count_automatic_candidates=self._count_automatic_candidates,
        )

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
        await GitHubTicketsDashboard(
            self.store,
            self.support,
            guild_id=guild_id,
            actor_factory=self._actor_from_interaction,
            member_lookup=lambda user_id: self._cached_member(guild_id, user_id),
            member_actor_factory=lambda member: self._actor_for_member(
                guild_id,
                member,
            ),
        ).send(interaction)

    @discord.app_commands.guild_only()
    async def _safe_open_new_ticket(self, interaction: discord.Interaction) -> None:
        try:
            await self._open_new_ticket(interaction)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self.support.report_operational_error(
                guild_id=interaction.guild_id, source="GitHubTickets", action="open new ticket", error=error,
                channel_id=getattr(interaction, "channel_id", None),
            )
            log.exception("GitHub Tickets new ticket callback failed")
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
                guild_id=interaction.guild_id, source="GitHubTickets", action="open profile dashboard", error=error,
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
                guild_id=interaction.guild_id, source="GitHubTickets", action="open developer profile", error=error,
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
        return self._actor_for_member(guild_id or 0, interaction.user)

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
        return TicketControls(
            ticket.ticket_id,
            ticket.public_token,
            support=self.support,
            guild_id=ticket.guild_id,
            claimed=ticket.state is TicketState.CLAIMED,
            actor_factory=self._actor_from_interaction,
            claim=self._claim_ticket,
            decline=self._decline_ticket,
            unassign=self._unassign_ticket,
            mark_finished=self._finish_ticket,
        )

    async def _ticket_action(self, action, public_token: str, actor: TicketActor):
        ticket = await self.store.get_ticket_by_public_token(public_token)
        if ticket is None:
            return TicketResult(False, presentation.TICKET_NOT_ACTIVE)
        return await action(ticket.ticket_id, actor)

    async def _claim_ticket(self, public_token: str, actor: TicketActor):
        return await self._ticket_action(self.coordinator.claim, public_token, actor)

    async def _decline_ticket(self, public_token: str, actor: TicketActor):
        return await self._ticket_action(self.coordinator.decline, public_token, actor)

    async def _unassign_ticket(self, public_token: str, actor: TicketActor):
        return await self._ticket_action(self.coordinator.unassign, public_token, actor)

    async def _finish_ticket(self, public_token: str, actor: TicketActor):
        ticket = await self.store.get_ticket_by_public_token(public_token)
        if ticket is None:
            return TicketResult(False, presentation.TICKET_NOT_ACTIVE)
        result = await self.coordinator.mark_finished(ticket.ticket_id, actor)
        if result.success and result.finished_ticket is not None:
            await self._log_finished_ticket(result.finished_ticket, actor.user_id)
        return result

    async def _log_finished_ticket(self, ticket: Ticket, actor_id: int) -> None:
        try:
            guild_settings = await self._get_guild_settings(ticket.guild_id)
            if guild_settings.log_channel_id is None:
                return
            channel = self.bot.get_channel(guild_settings.log_channel_id)
            if channel is None:
                return
            await for_bot(self.bot).send_message(
                Priority.BACKGROUND, channel,
                presentation.finished_ticket_log(
                    title=ticket.pr_title,
                    url=ticket.pr_url,
                    actor_id=actor_id,
                    author_id=ticket.author_id,
                    reviewer_id=ticket.assignee_id,
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self.support.report_operational_error(
                guild_id=ticket.guild_id, source="GitHubTickets", action="finished ticket log", error=error,
            )
            log.exception("GitHub Tickets finished ticket log failed")

    async def _get_guild_settings(self, guild_id: int) -> settings.GuildSettings:
        raw = await self.config.guild_from_id(guild_id).all()
        return settings.GuildSettings.from_mapping(raw)

    async def _refresh_participant_roles(self) -> None:
        guilds = await self.config.all_guilds()
        self._participant_roles = {
            int(guild_id): frozenset(
                settings.GuildSettings.from_mapping(raw).participant_role_ids
            )
            for guild_id, raw in guilds.items()
        }

    def _wake_deadlines(self) -> None:
        self.scheduler.wake()

    async def _report_deadline_error(
        self, ticket_id: int, error: Exception, *, action: str = "process ticket deadline"
    ) -> None:
        try:
            ticket = await self.store.get_ticket(ticket_id)
        except Exception:
            log.exception("Could not identify the guild for ticket %s failure", ticket_id)
            log.exception("Ticket %s failed during %s", ticket_id, action,
                      exc_info=(type(error), error, error.__traceback__))
            return
        if ticket is not None:
            await self.support.report_operational_error(
                guild_id=ticket.guild_id, source="GitHubTickets", action=action, error=error,
                channel_id=ticket.channel_id, thread_id=ticket.thread_id, message_id=ticket.message_id,
            )
        else:
            log.error("Removed ticket %s failed during %s", ticket_id, action,
                      exc_info=(type(error), error, error.__traceback__))

    async def _process_due_deadline(self, ticket_id: int) -> None:
        await self.coordinator.process_due(ticket_id)

    async def _automatic_candidate_ids(
        self,
        guild_id: int,
        category_ids: tuple[int, ...],
        excluded_user_ids: frozenset[int],
    ) -> frozenset[int]:
        guild = self.bot.get_guild(guild_id)
        if guild is None:
            return frozenset()
        profiles = await self.store.list_matching_profiles(guild_id, category_ids)
        profile_ids = {profile.user_id for profile in profiles}
        return frozenset(
            user_id
            for member in getattr(guild, "members", ())
            if (user_id := int(member.id)) not in excluded_user_ids
            and user_id in profile_ids
            and self._actor_for_member(guild_id, member).can_participate
        )

    async def _count_automatic_candidates(
        self,
        guild_id: int,
        category_ids: tuple[int, ...],
        excluded_user_ids: frozenset[int],
    ) -> int:
        return len(
            await self._automatic_candidate_ids(
                guild_id,
                category_ids,
                excluded_user_ids,
            )
        )

    async def _get_candidates(self, ticket: Ticket) -> tuple[CandidateFacts, ...]:
        require(self.bot, "members")
        require(self.bot, "presences")
        guild = self.bot.get_guild(ticket.guild_id)
        if guild is None:
            raise GatewayCapabilityUnavailable("members")
        if getattr(guild, "unavailable", False) or not getattr(guild, "chunked", True):
            raise GatewayCapabilityUnavailable("members")
        members = tuple(getattr(guild, "members", ()))
        reported_count = getattr(guild, "member_count", len(members))
        if reported_count is None or reported_count != len(members):
            raise GatewayCapabilityUnavailable("members")
        matching_profile_ids = await self._automatic_candidate_ids(
            ticket.guild_id,
            ticket.category_ids,
            frozenset({ticket.author_id}),
        )
        histories = await self.store.candidate_history(
            ticket.ticket_id,
            matching_profile_ids,
        )
        history_by_id = {history.user_id: history for history in histories}
        candidates: list[CandidateFacts] = []
        for member in members:
            user_id = int(member.id)
            if user_id not in matching_profile_ids:
                continue
            history = history_by_id.get(user_id)
            if history is None:
                continue
            if history.was_pinged or history.timed_out or history.declined or history.unassigned:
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
                    matches_profile=user_id in matching_profile_ids,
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
        await self._run_listener(
            lambda: self.coordinator.handle_message_deleted(int(payload.message_id)),
            "raw message deletion",
            guild_id=getattr(payload, "guild_id", None),
        )

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload) -> None:
        for message_id in payload.message_ids:
            await self._run_listener(
                lambda message_id=message_id: self.coordinator.handle_message_deleted(
                    int(message_id)
                ),
                "bulk message deletion",
                guild_id=getattr(payload, "guild_id", None),
            )

    @commands.Cog.listener()
    async def on_thread_delete(self, thread: discord.Thread) -> None:
        await self._run_listener(
            lambda: self.coordinator.handle_thread_deleted(int(thread.id)),
            "thread deletion",
            guild_id=thread.guild.id,
        )

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        try:
            await self.store.delete_profile(int(member.guild.id), int(member.id))
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self.support.report_operational_error(
                guild_id=member.guild.id, source="GitHubTickets", action="delete member profile", error=error,
            )
            log.exception("GitHub Tickets member profile deletion failed")

    async def _run_listener(self, operation, label: str, guild_id: int | None) -> None:
        for attempt in range(2):
            try:
                await operation()
                return
            except asyncio.CancelledError:
                raise
            except Exception as error:
                log.exception("GitHub Tickets %s failed", label)
                if guild_id is not None:
                    await self.support.report_operational_error(guild_id=guild_id, source="GitHubTickets", action=label, error=error)
                else:
                    await self.support.report_global_error(source="GitHubTickets", action=label, error=error)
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
            configured_log_channel_id = await guild_config.get_raw(
                "log_channel_id",
                default=None,
            )
            if configured_log_channel_id == channel.id:
                await guild_config.clear_raw("log_channel_id")
        except Exception as error:
            config_error = error
        try:
            await self.store.delete_tickets_for_channel(guild_id, int(channel.id))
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
        if role.id not in role_ids:
            return
        role_ids.remove(role.id)
        await guild_config.set_raw("participant_role_ids", value=role_ids)
        self._participant_roles[guild_id] = frozenset(role_ids)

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
        now = datetime.now(timezone.utc)
        affected = await self.coordinator.redact_user(
            user_id,
            updated_at=now,
        )
        for ticket in affected:
            if ticket.state is TicketState.CLAIMED:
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

    @githubtickets.command(name="rebuild")
    @message_doc("githubtickets.help.githubtickets_rebuild")
    async def githubtickets_rebuild(self, ctx: commands.Context) -> None:
        if not command_overview.channel_is_private(ctx.guild, ctx.channel):
            raise commands.UserFeedbackCheckFailure(catalog_text("shared.operational_support.private_only"))
        channel_id = (await self._get_guild_settings(ctx.guild.id)).ticket_channel_id
        if channel_id is None:
            await send_private_reply(ctx, presentation.TICKET_CHANNEL_NOT_CONFIGURED)
            return
        tickets = [
            ticket for ticket in await self.store.list_active_tickets()
            if ticket.guild_id == ctx.guild.id and ticket.channel_id == channel_id
        ]
        if not tickets:
            await send_private_reply(ctx, catalog_text("githubtickets.rebuild.empty"))
            return

        async def rebuild() -> str:
            async with self._rebuild_lock:
                return await self._rebuild_tickets(ctx.guild, channel_id, tickets)

        channel = ctx.guild.get_channel(channel_id)
        if channel is None or not self._can_rebuild(channel):
            await send_private_reply(ctx, catalog_text("githubtickets.rebuild.permissions"))
            return
        await send_private_reply(
            ctx, catalog_text("githubtickets.rebuild.prompt", count=len(tickets), channel=channel.mention),
            view=RebuildConfirmation(self.support, ctx, rebuild),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _rebuild_tickets(self, guild: discord.Guild, channel_id: int, tickets: list[Ticket]) -> str:
        counts: Counter[str] = Counter()
        for ticket in tickets:
            channel = guild.get_channel(channel_id)
            if (
                self._stopping or channel is None or not self._can_rebuild(channel)
                or (await self._get_guild_settings(guild.id)).ticket_channel_id != channel_id
            ):
                counts["failed"] += len(tickets) - sum(counts.values())
                break
            counts[await self.coordinator.rebuild(ticket)] += 1
        return catalog_text(
            "githubtickets.rebuild.result", rebuilt=counts["rebuilt"] + counts["pending"],
            skipped=counts["skipped"], pending=counts["pending"], failed=counts["failed"],
        )

    @staticmethod
    def _can_rebuild(channel: discord.TextChannel) -> bool:
        permissions = channel.permissions_for(channel.guild.me)
        return (
            permissions.view_channel and permissions.read_message_history
            and permissions.send_messages and permissions.create_public_threads
            and permissions.send_messages_in_threads and permissions.manage_messages
            and permissions.manage_threads
        )

    async def _send_group_overview(
        self,
        ctx: commands.Context,
    ) -> None:
        titles = {
            "githubtickets": catalog_text("githubtickets.send_group_overview.github_tickets"),
            "logchannel": catalog_text("githubtickets.send_group_overview.log_channel"),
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
        categories = await self.store.list_categories(ctx.guild.id)
        content = presentation.configuration_overview(
                ticket_channel=(
                    f"<#{guild_settings.ticket_channel_id}>"
                    if guild_settings.ticket_channel_id is not None
                    else None
                ),
                log_channel=(
                    f"<#{guild_settings.log_channel_id}>"
                    if guild_settings.log_channel_id is not None
                    else None
                ),
                participant_roles=tuple(
                    f"<@&{role_id}>" for role_id in guild_settings.participant_role_ids
                ),
                categories=tuple(category.name for category in categories),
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
                ctx, chunk,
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
            missing=catalog_text("githubtickets.channel.ticket_channel_is_not_configured"),
            require_text=True,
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
            label=catalog_text("githubtickets.channel.ticket_channel"),
        )

    @githubtickets.group(
        name="logchannel",
        invoke_without_command=True,
        usage="[channel|clear]",
    )
    @message_doc("githubtickets.help.githubtickets_logchannel")
    async def githubtickets_logchannel(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | str | None = None,
    ) -> None:
        await self._configure_text_channel(
            ctx,
            channel,
            raw_key="log_channel_id",
            label=catalog_text("githubtickets.send_group_overview.log_channel"),
            missing=catalog_text("githubtickets.logchannel.log_channel_is_not_configured"),
            require_text=False,
        )

    @githubtickets_logchannel.command(name="set", hidden=True)
    @message_doc("githubtickets.help.githubtickets_logchannel_set")
    async def githubtickets_logchannel_set(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel,
    ) -> None:
        await self._store_text_channel(
            ctx,
            channel,
            raw_key="log_channel_id",
            label=catalog_text("githubtickets.send_group_overview.log_channel"),
        )

    async def _configure_text_channel(
        self,
        ctx: commands.Context,
        channel: discord.abc.GuildChannel | str | None,
        *,
        raw_key: str,
        label: str,
        missing: str,
        require_text: bool,
    ) -> None:
        if channel is None:
            await self._show_text_channel(
                ctx,
                raw_key=raw_key,
                label=label,
                missing=missing,
            )
            return
        if isinstance(channel, str):
            if channel.casefold() != "clear":
                raise commands.UserFeedbackCheckFailure(catalog_text("githubtickets.configure_text_channel.provide_a_channel_or_use_clear"))
            await self.config.guild(ctx.guild).clear_raw(raw_key)
            cleared = (
                presentation.TICKET_CHANNEL_CLEARED
                if raw_key == "ticket_channel_id"
                else presentation.LOG_CHANNEL_CLEARED
            )
            await send_reply(ctx, cleared)
            return
        if require_text and not isinstance(channel, discord.TextChannel):
            await send_reply(ctx, presentation.TICKET_CHANNEL_MUST_BE_TEXT)
            return
        await self._store_text_channel(ctx, channel, raw_key=raw_key, label=label)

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
                ctx, catalog_text("githubtickets.show_text_channel.run_this_command_in_a_private_moderator"),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        guild_settings = settings.GuildSettings.from_mapping(
            await self.config.guild(ctx.guild).all()
        )
        channel_id = getattr(guild_settings, raw_key)
        text = missing if channel_id is None else catalog_text("githubtickets.show_text_channel", label=label, channel_id=channel_id)
        await send_private_reply(
            ctx, text,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _store_text_channel(
        self,
        ctx: commands.Context,
        channel: discord.abc.GuildChannel,
        *,
        raw_key: str,
        label: str,
    ) -> None:
        await self.config.guild(ctx.guild).set_raw(raw_key, value=channel.id)
        confirmation = (
            presentation.ticket_channel_set(channel.mention)
            if raw_key == "ticket_channel_id"
            else presentation.log_channel_set(channel.mention)
        )
        await send_reply(
            ctx, confirmation,
            allowed_mentions=discord.AllowedMentions.none(),
        )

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
            ctx, presentation.participant_role_added(role.mention),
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
            ctx, presentation.participant_role_removed(role.mention),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @githubtickets.group(name="category", invoke_without_command=True)
    @message_doc("githubtickets.help.githubtickets_category")
    async def githubtickets_category(self, ctx: commands.Context) -> None:
        await self._send_group_overview(ctx)

    @githubtickets_category.command(name="add")
    @message_doc("githubtickets.help.githubtickets_category_add")
    async def githubtickets_category_add(
        self,
        ctx: commands.Context,
        *,
        name: str,
    ) -> None:
        normalized = name.strip().lower()
        if not normalized:
            await send_reply(ctx, presentation.CATEGORY_NAME_EMPTY)
            return
        if len(normalized) > MAX_CATEGORY_NAME_LENGTH:
            await send_reply(ctx, presentation.CATEGORY_NAME_TOO_LONG)
            return
        try:
            category = await self.store.add_category(
                ctx.guild.id,
                normalized,
                datetime.now(timezone.utc),
            )
        except InvalidCategoryName:
            await send_reply(ctx, presentation.CATEGORY_NAME_EMPTY)
            return
        except CategoryAlreadyExists:
            await send_reply(ctx, presentation.CATEGORY_ALREADY_EXISTS)
            return
        except CategoryLimitReached:
            await send_reply(ctx, presentation.CATEGORY_LIMIT_REACHED)
            return
        await send_reply(ctx, presentation.category_added(category.name))

    @githubtickets_category.command(name="rename")
    @message_doc("githubtickets.help.githubtickets_category_rename")
    async def githubtickets_category_rename(
        self,
        ctx: commands.Context,
        old_name: str,
        *,
        new_name: str,
    ) -> None:
        normalized_old_name = old_name.strip().lower()
        normalized_new_name = new_name.strip().lower()
        if not normalized_new_name:
            await send_reply(ctx, presentation.CATEGORY_NAME_EMPTY)
            return
        if len(normalized_new_name) > MAX_CATEGORY_NAME_LENGTH:
            await send_reply(ctx, presentation.CATEGORY_NAME_TOO_LONG)
            return
        try:
            category = await self.store.rename_category(
                ctx.guild.id,
                normalized_old_name,
                normalized_new_name,
            )
        except InvalidCategoryName:
            await send_reply(ctx, presentation.CATEGORY_NAME_EMPTY)
            return
        except CategoryAlreadyExists:
            await send_reply(ctx, presentation.CATEGORY_ALREADY_EXISTS)
            return
        if category is None:
            await send_reply(ctx, presentation.CATEGORY_NOT_FOUND)
            return
        await send_reply(
            ctx, presentation.category_renamed(normalized_old_name, category.name)
        )

    @githubtickets_category.command(name="remove")
    @message_doc("githubtickets.help.githubtickets_category_remove")
    async def githubtickets_category_remove(
        self,
        ctx: commands.Context,
        *,
        name: str,
    ) -> None:
        normalized = name.strip().lower()
        category = next(
            (
                category
                for category in await self.store.list_categories(ctx.guild.id)
                if category.name == normalized
            ),
            None,
        )
        if category is None:
            await send_reply(ctx, presentation.CATEGORY_NOT_FOUND)
            return
        await self.store.delete_category(category.category_id)
        await send_reply(ctx, presentation.category_removed(category.name))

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
        await self._set_timing(ctx, "protection_seconds", catalog_text("githubtickets.timing_protection.protection_period"), duration)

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
        await self._set_timing(ctx, "online_response_seconds", catalog_text("githubtickets.timing_online.online_response_time"), duration)

    @githubtickets_timing.command(name="idle")
    @message_doc("githubtickets.help.githubtickets_timing_idle")
    async def githubtickets_timing_idle(
        self, ctx: commands.Context, duration: str
    ) -> None:
        await self._set_timing(ctx, "idle_response_seconds", catalog_text("githubtickets.timing_idle.idle_response_time"), duration)

    @githubtickets_timing.command(name="donotdisturb")
    @message_doc("githubtickets.help.githubtickets_timing_donotdisturb")
    async def githubtickets_timing_donotdisturb(
        self, ctx: commands.Context, duration: str
    ) -> None:
        await self._set_timing(
            ctx,
            "dnd_response_seconds",
            catalog_text("githubtickets.timing_donotdisturb.do_not_disturb_response_time"),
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
        await self._set_timing(ctx, "direct_response_seconds", catalog_text("githubtickets.timing_direct.direct_response_time"), duration)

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
        await self.store.save_profile(
            guild_id=ctx.guild.id,
            user_id=parsed_user_id,
            github_username=None,
            category_ids=(),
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
    async def githubtickets_profile_pings_disabled(self, ctx: commands.Context) -> None:
        await self._send_ping_report(ctx, automatic_pings=False)

    async def _send_ping_report(
        self, ctx: commands.Context, *, automatic_pings: bool | None = None
    ) -> None:
        if not command_overview.channel_is_private(ctx.guild, ctx.channel):
            raise commands.UserFeedbackCheckFailure(
                catalog_text("githubtickets.send_ping_report.run_this_command_in_a_channel_hidden")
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
                name = member.name if member is not None else catalog_text("githubtickets.send_ping_report.discord_username_unavailable")
                labels = [f"<@{profile.user_id}>", name]
                if profile.github_username:
                    labels.append(profile.github_username)
                line = " | ".join(
                    discord.utils.escape_mentions(discord.utils.escape_markdown(label))
                    if index else label
                    for index, label in enumerate(labels)
                )
                users.append((name.casefold(), profile.user_id, line))
            users.sort()
            pages = presentation.ping_profile_pages(
                enabled=automatic_pings, users=[line for _, _, line in users]
            )
        for page in pages:
            await send_private_reply(ctx, page, allowed_mentions=discord.AllowedMentions.none())
