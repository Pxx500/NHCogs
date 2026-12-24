"""Moderator-selected message punishments and their configuration."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any

import discord
from redbot.core import commands
from redbot.core.utils.chat_formatting import pagify

from NHCogs.approved_guilds import interaction_allowed
from NHCogs.command_reply import INTERACTIVE_VIEW_TIMEOUT_SECONDS, send_private_reply, send_reply
from NHCogs.discord_admission import DeletionReason, Priority, for_bot
from NHCogs.messages import message as discord_text

from ..role_hierarchy import require_role_below_member
from . import joinwatch_state
from . import manual_punishment_publication as publication
from .channel_routing import channel_scope_id
from .effects import EffectStatus, ModerationOrigin, resolve_member
from .settings import (
    MAX_MANUAL_PUNISHMENT_ROLES_PER_CHANNEL,
    GuildSettings,
    ManualPunishmentRoleSettings,
)

log = logging.getLogger("red.Honeypot")
UNKNOWN_INTERACTION_CODE = 10062
UNKNOWN_MESSAGE_CODE = 10008
MAX_CLAIMED_MESSAGES = 1024
MAX_MUTE_SECONDS = 28 * 24 * 60 * 60
PREVIEW_LENGTH = 1200
MAX_REASON_LENGTH = publication.MAX_REASON_LENGTH


class MemberAction(str, Enum):
    NONE = "none"
    MUTE = "mute"
    KICK = "kick"
    BAN = "ban"


@dataclass
class PunishmentSelection:
    capture_evidence: bool = True
    member_action: MemberAction = MemberAction.NONE
    role_ids: tuple[int, ...] = ()

    @property
    def mute(self) -> bool:
        return self.member_action is MemberAction.MUTE

    @property
    def has_punishment(self) -> bool:
        return self.member_action is not MemberAction.NONE or bool(self.role_ids)

    def toggle_evidence(self) -> None:
        self.capture_evidence = not self.capture_evidence

    def select_member_action(self, action: str) -> None:
        self.member_action = MemberAction(action)
        if self.member_action in (MemberAction.KICK, MemberAction.BAN):
            self.role_ids = ()

    def select_roles(self, role_ids: tuple[int, ...]) -> None:
        self.role_ids = tuple(dict.fromkeys(role_ids))
        if self.role_ids and self.member_action in (MemberAction.KICK, MemberAction.BAN):
            self.member_action = MemberAction.NONE


@dataclass(frozen=True)
class PreparedPunishment:
    settings: GuildSettings
    evidence_channel: Any
    member: Any | None
    roles: tuple[tuple[Any, ManualPunishmentRoleSettings], ...]


def parse_mute_duration(value: str) -> int:
    match = re.fullmatch(r"([1-9][0-9]*)([mhdw])", value.strip().lower())
    if match is None:
        raise ValueError(discord_text("honeypot_manual_punishment.commands_and_controls.use_a_duration_such_as_30m_2h"))
    amount = int(match.group(1))
    multiplier = {
        "m": 60,
        "h": 60 * 60,
        "d": 24 * 60 * 60,
        "w": 7 * 24 * 60 * 60,
    }[match.group(2)]
    duration = amount * multiplier
    if duration > MAX_MUTE_SECONDS:
        raise ValueError(discord_text("honeypot_manual_punishment.commands_and_controls.mute_duration_must_not_exceed_28_days"))
    return duration


class PunishmentDetailsModal(discord.ui.Modal):
    def __init__(
        self,
        controller: ManualPunishmentController,
        source_message: Any,
        selection: PunishmentSelection,
    ) -> None:
        super().__init__(title=discord_text("honeypot_manual_punishment.commands_and_controls.punishment_details"), timeout=INTERACTIVE_VIEW_TIMEOUT_SECONDS)
        self.controller = controller
        self.source_message = source_message
        self.selection = selection
        self.reason = discord.ui.TextInput(
            label=discord_text("honeypot_manual_punishment.commands_and_controls.reason"),
            style=discord.TextStyle.paragraph,
            required=True,
            max_length=MAX_REASON_LENGTH,
        )
        self.add_item(self.reason)
        self.mute_duration: discord.ui.TextInput | None = None
        if selection.mute:
            self.mute_duration = discord.ui.TextInput(
                label=discord_text("honeypot_manual_punishment.commands_and_controls.mute_duration"),
                placeholder=discord_text("honeypot_manual_punishment.commands_and_controls.duration_examples"),
                required=True,
                max_length=8,
            )
            self.add_item(self.mute_duration)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        duration_label = None
        duration_seconds = None
        if self.mute_duration is not None:
            duration_label = self.mute_duration.value.strip().lower()
            try:
                duration_seconds = parse_mute_duration(duration_label)
            except ValueError as exc:
                await interaction.response.send_message(str(exc), ephemeral=True)
                return
        await interaction.response.defer(ephemeral=True)
        await self.controller.execute(
            interaction,
            self.source_message,
            self.selection,
            reason=self.reason.value.strip(),
            mute_duration_label=duration_label,
            mute_duration_seconds=duration_seconds,
        )


class PunishmentActionView(discord.ui.View):
    def __init__(
        self,
        controller: ManualPunishmentController,
        source_message: Any,
        *,
        moderator_id: int,
        roles: tuple[Any, ...],
    ) -> None:
        super().__init__(timeout=INTERACTIVE_VIEW_TIMEOUT_SECONDS)
        self.controller = controller
        self.source_message = source_message
        self.moderator_id = moderator_id
        self.selection = PunishmentSelection()
        self.roles = roles

        self.evidence_button = discord.ui.Button(
            label=discord_text("honeypot_manual_punishment.commands_and_controls.add_evidence_on"),
            style=discord.ButtonStyle.success,
            row=0,
        )
        self.evidence_button.callback = self._toggle_evidence
        self.add_item(self.evidence_button)

        self.member_action = discord.ui.Select(
            placeholder=discord_text("honeypot_manual_punishment.commands_and_controls.member_action_none"),
            options=self._member_action_options(),
            row=1,
        )
        self.member_action.callback = self._select_member_action
        self.add_item(self.member_action)

        self.role_select: discord.ui.Select | None = None
        if roles:
            self.role_select = discord.ui.Select(
                placeholder=discord_text("honeypot_manual_punishment.commands_and_controls.role_n_t_none"),
                options=[
                    discord.SelectOption(
                        label=role.name,
                        value=str(role.id),
                        default=False,
                    )
                    for role in roles
                ],
                min_values=0,
                max_values=len(roles),
                row=2,
            )
            self.role_select.callback = self._select_roles
            self.add_item(self.role_select)

        self.confirm_button = discord.ui.Button(
            label=discord_text("honeypot_manual_punishment.commands_and_controls.confirm"),
            style=discord.ButtonStyle.danger,
            row=3,
        )
        self.confirm_button.callback = self._confirm
        self.add_item(self.confirm_button)

        self.cancel_button = discord.ui.Button(
            label=discord_text("honeypot_manual_punishment.commands_and_controls.cancel"),
            style=discord.ButtonStyle.secondary,
            row=3,
        )
        self.cancel_button.callback = self._cancel
        self.add_item(self.cancel_button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        permissions = interaction.permissions
        if (
            interaction.user.id == self.moderator_id
            and permissions is not None
            and permissions.manage_messages
        ):
            return True
        await interaction.response.send_message(
            discord_text("honeypot_manual_punishment.commands_and_controls.only_the_moderator_who_opened_this_panel"),
            ephemeral=True,
        )
        return False

    def _member_action_options(self) -> list[discord.SelectOption]:
        selected = self.selection.member_action
        return [
            discord.SelectOption(
                label=label,
                value=action.value,
                default=selected is action,
            )
            for label, action in (
                (discord_text("honeypot_manual_punishment.commands_and_controls.none"), MemberAction.NONE),
                (discord_text("honeypot_manual_punishment.commands_and_controls.mute"), MemberAction.MUTE),
                (discord_text("honeypot_manual_punishment.commands_and_controls.kick"), MemberAction.KICK),
                (discord_text("honeypot_manual_punishment.commands_and_controls.ban"), MemberAction.BAN),
            )
        ]

    def _refresh(self) -> None:
        self.evidence_button.label = (
            discord_text("honeypot_manual_punishment.commands_and_controls.add_evidence_on") if self.selection.capture_evidence else discord_text("honeypot_manual_punishment.commands_and_controls.add_evidence_off")
        )
        self.evidence_button.style = (
            discord.ButtonStyle.success
            if self.selection.capture_evidence
            else discord.ButtonStyle.secondary
        )
        self.member_action.placeholder = (
            discord_text("honeypot_manual_punishment.commands_and_controls.member_action", title=self.selection.member_action.value.title())
        )
        self.member_action.options = self._member_action_options()
        if self.role_select is not None:
            selected = set(self.selection.role_ids)
            for option in self.role_select.options:
                option.default = int(option.value) in selected
            self.role_select.placeholder = (
                discord_text("honeypot_manual_punishment.commands_and_controls.role_n_t_selected", selected_count=len(selected)) if selected else discord_text("honeypot_manual_punishment.commands_and_controls.role_n_t_none")
            )

    async def _toggle_evidence(self, interaction: discord.Interaction) -> None:
        self.selection.toggle_evidence()
        self._refresh()
        await interaction.response.edit_message(view=self)

    async def _select_member_action(self, interaction: discord.Interaction) -> None:
        self.selection.select_member_action(self.member_action.values[0])
        self._refresh()
        await interaction.response.edit_message(view=self)

    async def _select_roles(self, interaction: discord.Interaction) -> None:
        assert self.role_select is not None
        self.selection.select_roles(tuple(int(role_id) for role_id in self.role_select.values))
        self._refresh()
        await interaction.response.edit_message(view=self)

    async def _confirm(self, interaction: discord.Interaction) -> None:
        await self.controller.confirm(interaction, self)

    async def _cancel(self, interaction: discord.Interaction) -> None:
        self.stop()
        await interaction.response.edit_message(
            content=discord_text("honeypot_manual_punishment.commands_and_controls.manual_punishment_cancelled"),
            embed=None,
            view=None,
        )


class ManualPunishmentController:
    def __init__(self, cog: Any) -> None:
        self.cog = cog
        self.context_menu = discord.app_commands.ContextMenu(
            name="Moderation",
            callback=self.open,
        )
        self.context_menu.default_permissions = discord.Permissions(manage_messages=True)
        self.context_menu.guild_only = True
        self.context_menu.add_check(interaction_allowed)
        self._registered = False
        self._claimed: dict[int, None] = {}

    def register(self) -> None:
        command_type = discord.AppCommandType.message
        existing = self.cog.bot.tree.get_command(
            self.context_menu.name,
            type=command_type,
        )
        if existing is self.context_menu:
            self._registered = True
            return
        self.cog.bot.tree.add_command(self.context_menu, override=True)
        self._registered = True

    def unregister(self) -> None:
        if not self._registered:
            return
        existing = self.cog.bot.tree.get_command(
            self.context_menu.name,
            type=discord.AppCommandType.message,
        )
        # Red hides disabled menus from get_command but still holds their callbacks
        if existing is None or existing is self.context_menu:
            removed = self.cog.bot.tree.remove_command(
                self.context_menu.name,
                type=discord.AppCommandType.message,
            )
            if removed is not None and removed is not self.context_menu:
                self.cog.bot.tree.add_command(removed)
        self._registered = False

    async def shutdown(self) -> None:
        self.unregister()

    async def confirm(
        self,
        interaction: discord.Interaction,
        view: PunishmentActionView,
    ) -> None:
        selection = PunishmentSelection(
            capture_evidence=view.selection.capture_evidence,
            member_action=view.selection.member_action,
            role_ids=view.selection.role_ids,
        )
        if not selection.capture_evidence and not selection.has_punishment:
            await interaction.response.send_message(
                discord_text("honeypot_manual_punishment.commands_and_controls.select_a_punishment_or_enable_add_evidence"),
                ephemeral=True,
            )
            return
        view.stop()
        if selection.has_punishment:
            await interaction.response.send_modal(
                PunishmentDetailsModal(self, view.source_message, selection)
            )
            return
        await interaction.response.defer(ephemeral=True)
        await self.execute(
            interaction,
            view.source_message,
            selection,
            reason=None,
            mute_duration_label=None,
            mute_duration_seconds=None,
        )

    async def open(
        self,
        interaction: discord.Interaction,
        source_message: discord.Message,
    ) -> None:
        guild = interaction.guild
        permissions = interaction.permissions
        if guild is None or permissions is None or not permissions.manage_messages:
            await interaction.response.send_message(
                discord_text("honeypot_manual_punishment.commands_and_controls.you_need_manage_messages_permission"),
                ephemeral=True,
            )
            return
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
        except discord.NotFound as error:
            if getattr(error, "code", None) != UNKNOWN_INTERACTION_CODE:
                raise
            log.warning("Manual punishment interaction expired before defer")
            return
        settings = GuildSettings.from_mapping(await self.cog.config.guild(guild).all())
        evidence_channel = (
            guild.get_channel(settings.manual_evidence_channel)
            if settings.manual_evidence_channel is not None
            else None
        )
        if evidence_channel is None:
            await interaction.edit_original_response(
                content=discord_text("honeypot_manual_punishment.commands_and_controls.the_manual_evidence_channel_is_not_configured_2"),
            )
            return
        if evidence_channel.id == source_message.channel.id:
            await interaction.edit_original_response(
                content=discord_text("honeypot_manual_punishment.commands_and_controls.messages_in_the_manual_evidence_channel_cannot_2"),
            )
            return
        if not self.cog._channel_is_private(guild, evidence_channel):
            await interaction.edit_original_response(
                content=discord_text("honeypot_manual_punishment.commands_and_controls.the_manual_evidence_channel_must_be_private_2"),
            )
            return
        missing = self.cog._missing_channel_permissions(
            guild,
            evidence_channel,
            read_history=True,
            embed_links=True,
            attach_files=True,
        )
        if missing is None:
            missing = self.cog._missing_channel_permissions(
                guild,
                source_message.channel,
                send_messages=False,
                manage_messages=True,
            )
        if missing is not None:
            await interaction.edit_original_response(content=missing)
            return

        roles = self._applicable_roles(guild, source_message.channel, settings)
        preview = source_message.content or discord_text("honeypot_manual_punishment.commands_and_controls.no_text_content")
        if len(preview) > PREVIEW_LENGTH:
            preview = f"{preview[: PREVIEW_LENGTH - 3]}..."
        view = PunishmentActionView(
            self,
            source_message,
            moderator_id=interaction.user.id,
            roles=tuple(role for role, _entry in roles),
        )
        await interaction.edit_original_response(
            content=discord_text(
                "honeypot_manual_punishment.commands_and_controls.message_actions",
                jump_url=source_message.jump_url,
                author_id=source_message.author.id,
                channel_mention=source_message.channel.mention,
                preview=preview,
            ),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @staticmethod
    def _applicable_roles(
        guild: Any,
        channel: Any,
        settings: GuildSettings,
    ) -> tuple[tuple[Any, ManualPunishmentRoleSettings], ...]:
        channel_id = channel_scope_id(channel)
        applicable = []
        for entry in settings.manual_punishment_roles.values():
            if channel_id not in entry.source_channel_ids:
                continue
            role = guild.get_role(entry.role_id)
            if role is not None:
                applicable.append((role, entry))
        applicable.sort(
            key=lambda item: (
                -getattr(item[0], "position", 0),
                item[0].id,
            )
        )
        return tuple(applicable[:MAX_MANUAL_PUNISHMENT_ROLES_PER_CHANNEL])

    async def _prepare(  # noqa: PLR0911 - each failure stops before irreversible effects
        self,
        interaction: Any,
        source_message: Any,
        selection: PunishmentSelection,
    ) -> PreparedPunishment | None:
        guild = source_message.guild
        settings = GuildSettings.from_mapping(await self.cog.config.guild(guild).all())
        evidence_channel = (
            guild.get_channel(settings.manual_evidence_channel)
            if settings.manual_evidence_channel is not None
            else None
        )
        if evidence_channel is None:
            await for_bot(self.cog.bot).run_interaction_reply(interaction.followup.send,
                discord_text("honeypot_manual_punishment.commands_and_controls.the_manual_evidence_channel_is_not_configured"),
                ephemeral=True,
            )
            return None
        if evidence_channel.id == source_message.channel.id:
            await for_bot(self.cog.bot).run_interaction_reply(interaction.followup.send,
                discord_text("honeypot_manual_punishment.commands_and_controls.messages_in_the_manual_evidence_channel_cannot"),
                ephemeral=True,
            )
            return None
        if not self.cog._channel_is_private(guild, evidence_channel):
            await for_bot(self.cog.bot).run_interaction_reply(interaction.followup.send,
                discord_text("honeypot_manual_punishment.commands_and_controls.the_manual_evidence_channel_must_be_private"),
                ephemeral=True,
            )
            return None
        missing = self.cog._missing_channel_permissions(
            guild,
            evidence_channel,
            read_history=True,
            embed_links=True,
            attach_files=True,
        )
        if missing is None:
            missing = self.cog._missing_channel_permissions(
                guild,
                source_message.channel,
                send_messages=False,
                manage_messages=True,
            )
        if missing is not None:
            await for_bot(self.cog.bot).run_interaction_reply(interaction.followup.send, missing, ephemeral=True)
            return None

        needs_sanctions = selection.mute or selection.member_action in (MemberAction.KICK, MemberAction.BAN)
        if needs_sanctions and not settings.dry_run:
            sanctions = self.cog.sanctions
            if sanctions is None or not sanctions.enabled(guild.id):
                await for_bot(self.cog.bot).run_interaction_reply(
                    interaction.followup.send, discord_text("honeypot.sanctions_unavailable"), ephemeral=True,
                )
                return None

        member, unavailable = await self._prepare_member(source_message, selection, settings)
        if unavailable is not None:
            await for_bot(self.cog.bot).run_interaction_reply(
                interaction.followup.send, unavailable, ephemeral=True,
            )
            return None

        applicable_roles = self._applicable_roles(guild, source_message.channel, settings)
        applicable = {role.id: (role, entry) for role, entry in applicable_roles}
        selected_ids = set(selection.role_ids)
        for role_id in selection.role_ids:
            selected = applicable.get(role_id)
            if selected is None:
                await for_bot(self.cog.bot).run_interaction_reply(interaction.followup.send,
                    discord_text("honeypot_manual_punishment.commands_and_controls.a_selected_role_n_t_is_no"),
                    ephemeral=True,
                )
                return None
            role_error = _role_nt_role_error(self.cog, guild, selected[0])
            if role_error is not None:
                await for_bot(self.cog.bot).run_interaction_reply(interaction.followup.send,
                    discord_text("honeypot_manual_punishment.commands_and_controls.the_source_message_was_not_deleted", role_error=role_error),
                    ephemeral=True,
                )
                return None
        selected_roles = tuple(
            (role, entry) for role, entry in applicable_roles if role.id in selected_ids
        )
        return PreparedPunishment(
            settings=settings,
            evidence_channel=evidence_channel,
            member=member,
            roles=selected_roles,
        )

    async def _prepare_member(self, source_message, selection, settings):
        if not selection.has_punishment:
            return None, None
        guild = source_message.guild
        try:
            member = await resolve_member(self.cog.bot, guild, source_message.author.id)
        except discord.HTTPException:
            return None, discord_text("honeypot.sanction_membership_unconfirmed")
        can_warn = selection.member_action is MemberAction.KICK and settings.automated_kick_fail_warning
        if member is None and not can_warn:
            return None, discord_text("honeypot_manual_punishment.commands_and_controls.the_source_author_is_no_longer_available")
        if member is not None and await self.cog._is_protected_member(member, guild):
            return None, discord_text("honeypot_manual_punishment.commands_and_controls.the_source_author_is_protected_from_moderation")
        return member, None

    def _claim(self, message_id: int) -> bool:
        """Let one punishment run per message. A failed deletion can't tell authors and moderators apart."""
        if message_id in self._claimed:
            return False
        self._claimed[message_id] = None
        if len(self._claimed) > MAX_CLAIMED_MESSAGES:
            self._claimed.pop(next(iter(self._claimed)))
        return True

    async def execute(
        self,
        interaction: Any,
        source_message: Any,
        selection: PunishmentSelection,
        *,
        reason: str | None,
        mute_duration_label: str | None,
        mute_duration_seconds: int | None,
    ) -> None:
        permissions = getattr(interaction, "permissions", None)
        if permissions is None or not permissions.manage_messages:
            await for_bot(self.cog.bot).run_interaction_reply(interaction.followup.send,
                discord_text("honeypot_manual_punishment.commands_and_controls.you_need_manage_messages_permission_so_the"),
                ephemeral=True,
            )
            return
        prepared = await self._prepare(interaction, source_message, selection)
        if prepared is None:
            return
        if selection.has_punishment and not self._claim(source_message.id):
            await for_bot(self.cog.bot).run_interaction_reply(
                interaction.followup.send,
                discord_text("honeypot_manual_punishment.commands_and_controls.punishment_already_attempted"),
                ephemeral=True,
            )
            return
        role_names = tuple(role.name for role, _entry in prepared.roles)
        secured = None
        try:
            secured = await self._secure_message(
                interaction,
                source_message,
                selection,
                prepared,
                reason=reason,
                mute_duration_label=mute_duration_label,
                role_names=role_names,
            )
        finally:
            # No punishment has started, so another attempt is safe
            if secured is None and selection.has_punishment:
                self._claimed.pop(source_message.id, None)
        if secured is None:
            return
        audit, source_deletion = secured

        outcomes = await self._execute_punishments(
            source_message,
            interaction.user,
            selection,
            prepared,
            reason=reason,
            mute_duration_label=mute_duration_label,
            mute_duration_seconds=mute_duration_seconds,
        )
        await self._finalize_audit(
            source_message,
            interaction.user,
            selection,
            audit,
            reason=reason,
            mute_duration_label=mute_duration_label,
            role_names=role_names,
            source_deletion=source_deletion,
            outcomes=outcomes,
            notification_result=None,
        )

        notification_result = None
        if reason is not None and any(outcome.succeeded for outcome in outcomes):
            notification_result = await publication.publish_public_result(
                source_message.guild,
                source_message.channel,
                prepared.member or source_message.author,
                interaction.user,
                outcomes,
                bot=self.cog.bot,
                reason=reason,
            )
            if notification_result is not None and notification_result.status != "sent":
                await self._record_failure(
                    source_message.guild.id,
                    "manual_punishment_publication",
                    discord_text("honeypot_manual_punishment.commands_and_controls.public_notification", status=notification_result.status),
                )
            await self._finalize_audit(
                source_message,
                interaction.user,
                selection,
                audit,
                reason=reason,
                mute_duration_label=mute_duration_label,
                role_names=role_names,
                source_deletion=source_deletion,
                outcomes=outcomes,
                notification_result=notification_result,
            )

        result_lines = [outcome.detail for outcome in outcomes]
        summary = discord_text("honeypot_manual_punishment.commands_and_controls.manual_punishment_completed")
        if not outcomes:
            summary = discord_text("honeypot_manual_punishment.commands_and_controls.evidence_saved_and_the_source_message_was")
        if result_lines:
            summary += "\n" + "\n".join(result_lines)
        await for_bot(self.cog.bot).run_interaction_reply(
            interaction.followup.send,
            discord_text("honeypot_manual_punishment.commands_and_controls.notification_with_evidence_link", summary=summary, primary_jump_url=audit.primary.jump_url),
            ephemeral=True,
        )

    async def _secure_message(
        self,
        interaction: Any,
        source_message: Any,
        selection: PunishmentSelection,
        prepared: PreparedPunishment,
        *,
        reason: str | None,
        mute_duration_label: str | None,
        role_names: tuple[str, ...],
    ) -> tuple[publication.PrivateAudit, str] | None:
        """Save the private audit, then make sure the source message is gone."""
        try:
            audit = await publication.create_private_audit(
                for_bot(self.cog.bot),
                prepared.evidence_channel,
                source_message,
                interaction.user,
                selection,
                reason=reason,
                mute_duration_label=mute_duration_label,
                role_names=role_names,
            )
        except publication.DISCORD_ERRORS:
            await for_bot(self.cog.bot).run_interaction_reply(interaction.followup.send,
                discord_text("honeypot_manual_punishment.commands_and_controls.the_private_audit_could_not_be_created"),
                ephemeral=True,
            )
            return None

        source_deletion = discord_text("honeypot_manual_punishment.commands_and_controls.completed")
        try:
            await for_bot(self.cog.bot).delete_message(
                Priority.ENFORCEMENT, source_message, reason=DeletionReason.MODERATOR,
            )
        except publication.DISCORD_ERRORS as error:
            if getattr(error, "code", None) != UNKNOWN_MESSAGE_CODE:
                await self._finalize_audit(
                    source_message,
                    interaction.user,
                    selection,
                    audit,
                    reason=reason,
                    mute_duration_label=mute_duration_label,
                    role_names=role_names,
                    source_deletion=discord_text("honeypot_manual_punishment.commands_and_controls.failed_2"),
                    outcomes=(),
                    notification_result=None,
                )
                await for_bot(self.cog.bot).run_interaction_reply(interaction.followup.send,
                    discord_text("honeypot_manual_punishment.commands_and_controls.the_private_audit_was_created_but_the", primary_jump_url=audit.primary.jump_url),
                    ephemeral=True,
                )
                return None
            source_deletion = discord_text("honeypot_manual_punishment.commands_and_controls.already_deleted")
        return audit, source_deletion

    async def _execute_punishments(
        self,
        source_message: Any,
        moderator: Any,
        selection: PunishmentSelection,
        prepared: PreparedPunishment,
        *,
        reason: str | None,
        mute_duration_label: str | None,
        mute_duration_seconds: int | None,
    ) -> tuple[publication.PunishmentOutcome, ...]:
        if not selection.has_punishment:
            return ()
        assert reason is not None
        if selection.member_action in (MemberAction.KICK, MemberAction.BAN):
            kind = selection.member_action.value
            target = prepared.member or discord.Object(id=source_message.author.id)
            effect = await self.cog._execute_action(
                source_message.guild,
                target,
                prepared.settings,
                request_id=f"honeypot:manual:{source_message.id}:{kind}:{target.id}",
                reason=reason,
                origin=ModerationOrigin.MANUAL,
                action=selection.member_action.value,
                moderator=moderator,
                confirmed_absent=prepared.member is None,
            )
            if effect.status is EffectStatus.SUCCEEDED:
                return (
                    publication.PunishmentOutcome.succeeded_action(
                        kind,
                        effect.label or discord_text("honeypot_manual_punishment.commands_and_controls.applied", title=kind.title()),
                    ),
                )
            if effect.status is EffectStatus.PLANNED:
                return (
                    publication.PunishmentOutcome.planned(
                        kind,
                        effect.label or discord_text("honeypot_manual_punishment.commands_and_controls.planned_by_dry_run", title=kind.title()),
                    ),
                )
            return (
                publication.PunishmentOutcome.failed(
                    kind,
                    effect.label or effect.failed_message or discord_text("honeypot_manual_punishment.commands_and_controls.failed", title=kind.title()),
                ),
            )

        if not await self.cog._punitive_effect_allowed(source_message.guild):
            planned = [
                publication.PunishmentOutcome.planned(
                    "role",
                    discord_text("honeypot_manual_punishment.commands_and_controls.role_n_t_planned_by_dry_run", role_name=role.name),
                    role_id=role.id,
                    role_name=role.name,
                    notification_channel_id=entry.notification_channel_id,
                )
                for role, entry in prepared.roles
            ]
            if selection.mute:
                planned.append(
                    publication.PunishmentOutcome.planned(
                        "mute",
                        discord_text("honeypot_manual_punishment.commands_and_controls.mute_planned_for", mute_duration_label=mute_duration_label),
                        duration_label=mute_duration_label,
                    )
                )
            return tuple(planned)

        outcomes = list(
            await self._apply_roles(
                prepared.member,
                prepared.roles,
                moderator,
                reason,
            )
        )
        if selection.mute:
            assert mute_duration_label is not None
            assert mute_duration_seconds is not None
            outcomes.append(
                await self._apply_mute(
                    source_message,
                    member=prepared.member,
                    moderator=moderator,
                    duration_label=mute_duration_label,
                    duration_seconds=mute_duration_seconds,
                    reason=reason,
                )
            )
        return tuple(outcomes)

    async def _apply_roles(
        self,
        member: Any,
        roles: tuple[tuple[Any, ManualPunishmentRoleSettings], ...],
        moderator: Any,
        reason: str,
    ) -> tuple[publication.PunishmentOutcome, ...]:
        async with joinwatch_state.member_lock(self.cog, member.guild.id, member.id):
            newly_marked = await joinwatch_state.mark_manual_role_reason(
                self.cog, member, {role.id for role, _entry in roles}
            )
            outcomes = await self._apply_roles_locked(member, roles, moderator, reason, newly_marked)
            store = getattr(self.cog, "_case_store", None)
            if store is not None:
                for outcome in outcomes:
                    if outcome.role_id is not None and outcome.status in ("succeeded", "already_applied"):
                        owner = await asyncio.to_thread(store.role_owner_case, member.guild.id, member.id, outcome.role_id)
                        if owner is not None:
                            await asyncio.to_thread(store.release_role_ownership, owner, outcome.role_id)
            return outcomes

    async def _apply_roles_locked(
        self,
        member,
        roles,
        moderator,
        reason,
        newly_marked,
    ) -> tuple[publication.PunishmentOutcome, ...]:
        existing_ids = {role.id for role in getattr(member, "roles", ())}
        outcomes = []
        pending = []
        pending_entries = []
        for role, entry in roles:
            if role.id in existing_ids:
                outcomes.append(
                    publication.PunishmentOutcome.already_applied(
                        role.id,
                        role.name,
                        notification_channel_id=entry.notification_channel_id,
                    )
                )
            else:
                pending.append(role)
                pending_entries.append(entry)
        if not pending:
            return tuple(outcomes)
        try:
            await for_bot(self.cog.bot).run(Priority.ENFORCEMENT, member.add_roles,
                *pending,
                reason=discord_text("honeypot_manual_punishment.commands_and_controls.manual_punishment_by", moderator=moderator, moderator_id=moderator.id, reason=reason),
            )
        except discord.HTTPException as error:
            if getattr(error, "status", None) in (400, 403, 404):
                await joinwatch_state.mark_manual_role_reason(
                    self.cog, member, {role.id for role in pending} & newly_marked, remove=True
                )
            outcomes.extend(
                publication.PunishmentOutcome.failed("role", discord_text("honeypot_manual_punishment.commands_and_controls.role_n_t_failed", role_name=role.name))
                for role in pending
            )
        else:
            outcomes.extend(
                publication.PunishmentOutcome.role_succeeded(
                    role.id,
                    role.name,
                    notification_channel_id=entry.notification_channel_id,
                )
                for role, entry in zip(pending, pending_entries, strict=True)
            )
        return tuple(outcomes)

    async def _apply_mute(
        self,
        source_message: Any,
        *,
        member: Any,
        moderator: Any,
        duration_label: str,
        duration_seconds: int,
        reason: str,
    ) -> publication.PunishmentOutcome:
        sanctions = self.cog.sanctions
        if sanctions is None or not sanctions.enabled(source_message.guild.id):
            return publication.PunishmentOutcome.failed(
                "mute", discord_text("honeypot.sanctions_unavailable")
            )
        until = datetime.now(timezone.utc) + timedelta(seconds=duration_seconds)
        try:
            await sanctions.execute(
                guild=source_message.guild, target=member, actor=moderator, action="smute",
                expires_at=until.timestamp(), reason=reason,
                request_id=f"honeypot:manual:{source_message.id}:smute:{member.id}",
            )
        except commands.UserFeedbackCheckFailure as error:
            return publication.PunishmentOutcome.failed("mute", str(error))
        return publication.PunishmentOutcome.mute_succeeded(duration_label)

    async def _finalize_audit(
        self,
        source_message: Any,
        moderator: Any,
        selection: PunishmentSelection,
        audit: publication.PrivateAudit,
        *,
        reason: str | None,
        mute_duration_label: str | None,
        role_names: tuple[str, ...],
        source_deletion: str,
        outcomes: tuple[publication.PunishmentOutcome, ...],
        notification_result: publication.PublicNotificationResult | None,
    ) -> None:
        try:
            await publication.finalize_private_audit(
                self.cog.bot,
                audit,
                source_message,
                moderator,
                selection,
                reason=reason,
                mute_duration_label=mute_duration_label,
                role_names=role_names,
                source_deletion=source_deletion,
                outcomes=outcomes,
                notification_result=notification_result,
            )
        except publication.DISCORD_ERRORS:
            await self._record_failure(
                source_message.guild.id,
                "manual_punishment_audit",
                discord_text("honeypot_manual_punishment.commands_and_controls.private_audit_could_not_be_finalized"),
            )

    async def _record_failure(self, guild_id: int, source: str, summary: str) -> None:
        record = getattr(self.cog, "_record_operational_failure", None)
        if callable(record):
            await record(guild_id, source, summary)


def _role_nt_payload(
    configured: dict[int, ManualPunishmentRoleSettings],
) -> dict[str, dict[str, object]]:
    return {
        str(role_id): {
            "source_channel_ids": list(entry.source_channel_ids),
            "notification_channel_id": entry.notification_channel_id,
        }
        for role_id, entry in configured.items()
    }


async def _configured_role_nt(
    cog: Any, guild: Any
) -> tuple[Any, dict[int, ManualPunishmentRoleSettings]]:
    setting = cog.config.guild(guild).manual_punishment_roles
    raw = await setting()
    configured = GuildSettings.from_mapping(
        {"manual_punishment_roles": raw}
    ).manual_punishment_roles
    return setting, configured


async def _send_pagified(ctx: Any, content: str, *, send=send_reply) -> None:
    for page in pagify(content, page_length=2_000, delims=["\n", ", "]):
        await send(ctx,
            page,
            allowed_mentions=discord.AllowedMentions.none(),
        )


def _role_nt_role_error(cog: Any, guild: Any, role: Any) -> str | None:
    is_default = getattr(role, "is_default", None)
    if callable(is_default) and is_default():
        return discord_text("honeypot_manual_punishment.commands_and_controls.the_default_server_role_cannot_be_a")
    if getattr(role, "managed", False):
        return discord_text("honeypot_manual_punishment.commands_and_controls.managed_roles_cannot_be_used_as_role")
    return cog._missing_role_assignment_permission(guild, role)


def _role_nt_channel_limit_exceeded(
    configured: dict[int, ManualPunishmentRoleSettings],
    role_id: int,
    channel_ids: set[int],
) -> bool:
    return any(
        sum(
            channel_id in entry.source_channel_ids
            for configured_role_id, entry in configured.items()
            if configured_role_id != role_id
        )
        >= MAX_MANUAL_PUNISHMENT_ROLES_PER_CHANNEL
        for channel_id in channel_ids
    )


async def role_nt_add(cog: Any, ctx: Any, role: Any, channels: list[Any]) -> None:
    channels = list(channels)
    if not channels:
        raise commands.UserFeedbackCheckFailure(discord_text("honeypot_manual_punishment.commands_and_controls.provide_at_least_one_source_channel"))
    role_error = _role_nt_role_error(cog, ctx.guild, role)
    if role_error is not None:
        raise commands.UserFeedbackCheckFailure(role_error)
    await require_role_below_member(cog.bot, ctx.guild, ctx.author, role)
    setting, configured = await _configured_role_nt(cog, ctx.guild)
    channel_ids = {channel.id for channel in channels}
    if _role_nt_channel_limit_exceeded(configured, role.id, channel_ids):
        raise commands.UserFeedbackCheckFailure(
            discord_text("honeypot_manual_punishment.commands_and_controls.a_source_channel_cannot_expose_more_than")
        )
    previous = configured.get(role.id)
    source_channel_ids = list(previous.source_channel_ids if previous else ())
    for channel in channels:
        if channel.id not in source_channel_ids:
            source_channel_ids.append(channel.id)
    configured[role.id] = ManualPunishmentRoleSettings(
        role_id=role.id,
        source_channel_ids=tuple(source_channel_ids),
        notification_channel_id=(
            previous.notification_channel_id if previous is not None else None
        ),
    )
    await setting.set(_role_nt_payload(configured))
    labels = ", ".join(f"#{channel.name}" for channel in channels)
    await _send_pagified(
        ctx,
        discord_text("honeypot_manual_punishment.commands_and_controls.role_n_t_is_available_in", role_name=role.name, labels=labels),
    )


async def role_nt_remove_channels(cog: Any, ctx: Any, role: Any, channels: list[Any]) -> None:
    channels = list(channels)
    if not channels:
        raise commands.UserFeedbackCheckFailure(discord_text("honeypot_manual_punishment.commands_and_controls.provide_at_least_one_source_channel"))
    setting, configured = await _configured_role_nt(cog, ctx.guild)
    current = configured.get(role.id)
    if current is None:
        raise commands.UserFeedbackCheckFailure(discord_text("honeypot_manual_punishment.commands_and_controls.that_role_n_t_is_not_configured"))
    remove_ids = {channel.id for channel in channels}
    remaining = tuple(
        channel_id for channel_id in current.source_channel_ids if channel_id not in remove_ids
    )
    if not remaining:
        raise commands.UserFeedbackCheckFailure(
            discord_text("honeypot_manual_punishment.commands_and_controls.a_role_n_t_needs_at_least")
        )
    configured[role.id] = ManualPunishmentRoleSettings(
        role_id=role.id,
        source_channel_ids=remaining,
        notification_channel_id=current.notification_channel_id,
    )
    await setting.set(_role_nt_payload(configured))
    labels = ", ".join(f"#{channel.name}" for channel in channels)
    await _send_pagified(
        ctx,
        discord_text("honeypot_manual_punishment.commands_and_controls.removed_from_role_n_t", labels=labels, role_name=role.name),
    )


async def role_nt_notification(cog: Any, ctx: Any, role: Any, channel: Any | None = None) -> None:
    setting, configured = await _configured_role_nt(cog, ctx.guild)
    current = configured.get(role.id)
    if current is None:
        raise commands.UserFeedbackCheckFailure(discord_text("honeypot_manual_punishment.commands_and_controls.that_role_n_t_is_not_configured"))
    if channel is None:
        configured_channel = (
            ctx.guild.get_channel(current.notification_channel_id)
            if current.notification_channel_id is not None
            else None
        )
        label = (
            f"#{configured_channel.name}"
            if configured_channel is not None
            else discord_text("honeypot_manual_punishment.commands_and_controls.the_source_channel")
        )
        await send_reply(ctx,
            discord_text("honeypot_manual_punishment.commands_and_controls.role_n_t_notifications_use", role_name=role.name, label=label),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return
    permission_error = cog._missing_channel_permissions(ctx.guild, channel)
    if permission_error is not None:
        raise commands.UserFeedbackCheckFailure(permission_error)
    configured[role.id] = ManualPunishmentRoleSettings(
        role_id=role.id,
        source_channel_ids=current.source_channel_ids,
        notification_channel_id=channel.id,
    )
    await setting.set(_role_nt_payload(configured))
    await send_reply(ctx,
        discord_text("honeypot_manual_punishment.commands_and_controls.role_n_t_notifications_will_be_sent", role_name=role.name, channel_name=channel.name),
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def role_nt_notification_clear(cog: Any, ctx: Any, role: Any) -> None:
    setting, configured = await _configured_role_nt(cog, ctx.guild)
    current = configured.get(role.id)
    if current is None:
        raise commands.UserFeedbackCheckFailure(discord_text("honeypot_manual_punishment.commands_and_controls.that_role_n_t_is_not_configured"))
    configured[role.id] = ManualPunishmentRoleSettings(
        role_id=role.id,
        source_channel_ids=current.source_channel_ids,
        notification_channel_id=None,
    )
    await setting.set(_role_nt_payload(configured))
    await send_reply(ctx,
        discord_text("honeypot_manual_punishment.commands_and_controls.role_n_t_notifications_will_use_the", role_name=role.name),
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def role_nt_remove(cog: Any, ctx: Any, role: Any) -> None:
    setting, configured = await _configured_role_nt(cog, ctx.guild)
    if configured.pop(role.id, None) is None:
        raise commands.UserFeedbackCheckFailure(discord_text("honeypot_manual_punishment.commands_and_controls.that_role_n_t_is_not_configured"))
    await setting.set(_role_nt_payload(configured))
    await send_reply(ctx,
        discord_text("honeypot_manual_punishment.commands_and_controls.removed_role_n_t", role_name=role.name),
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def role_nt_list(cog: Any, ctx: Any) -> None:
    send = send_private_reply if cog._group_overview_is_private(ctx) else send_reply
    _, configured = await _configured_role_nt(cog, ctx.guild)
    if not configured:
        await send(ctx, discord_text("honeypot_manual_punishment.commands_and_controls.no_role_n_t_punishments_are_configured"))
        return
    lines = []
    for role_id, entry in sorted(configured.items()):
        role = ctx.guild.get_role(role_id)
        role_label = role.name if role is not None else discord_text("honeypot_manual_punishment.commands_and_controls.deleted_role", role_id=role_id)
        channel_labels = []
        for channel_id in entry.source_channel_ids:
            channel = ctx.guild.get_channel(channel_id)
            channel_labels.append(
                f"#{channel.name}" if channel is not None else discord_text("honeypot_manual_punishment.commands_and_controls.deleted_channel_2", channel_id=channel_id)
            )
        notification = ctx.guild.get_channel(entry.notification_channel_id)
        if notification is not None:
            notification_label = f"#{notification.name}"
        elif entry.notification_channel_id is None:
            notification_label = discord_text("honeypot_manual_punishment.commands_and_controls.source_channel")
        else:
            notification_label = discord_text("honeypot_manual_punishment.commands_and_controls.deleted_channel", notification_channel_id=entry.notification_channel_id)
        lines.append(
            discord_text(
                "honeypot_manual_punishment.commands_and_controls.role_channel_summary",
                role_label=role_label,
                channels=", ".join(channel_labels),
                notification_label=notification_label,
            )
        )
    await _send_pagified(
        ctx,
        discord_text("honeypot_manual_punishment.commands_and_controls.role_n_t_punishments") + "\n".join(lines),
        send=send,
    )


async def show_status(cog: Any, ctx: Any) -> None:
    if not cog._group_overview_is_private(ctx):
        await send_reply(ctx, discord_text("honeypot_manual_punishment.commands_and_controls.run_this_command_in_a_private_staff"))
        return
    settings = GuildSettings.from_mapping(await cog.config.guild(ctx.guild).all())
    channel = ctx.guild.get_channel(settings.manual_evidence_channel)
    label = f"#{channel.name}" if channel is not None else discord_text("honeypot_manual_punishment.commands_and_controls.not_set")
    await send_private_reply(ctx,
        discord_text("honeypot_manual_punishment.commands_and_controls.manual_punishment_settings_private_audit_channel_configured", label=label, manual_punishment_roles_count=len(settings.manual_punishment_roles)),
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def clear_deleted_channel(cog: Any, channel: Any) -> None:
    setting, configured = await _configured_role_nt(cog, channel.guild)
    changed = False
    for role_id, entry in tuple(configured.items()):
        source_channel_ids = tuple(
            source_channel_id
            for source_channel_id in entry.source_channel_ids
            if source_channel_id != channel.id
        )
        notification_channel_id = entry.notification_channel_id
        if notification_channel_id == channel.id:
            notification_channel_id = None
        if not source_channel_ids:
            del configured[role_id]
            changed = True
        elif (
            source_channel_ids != entry.source_channel_ids
            or notification_channel_id != entry.notification_channel_id
        ):
            configured[role_id] = ManualPunishmentRoleSettings(
                role_id=role_id,
                source_channel_ids=source_channel_ids,
                notification_channel_id=notification_channel_id,
            )
            changed = True
    if changed:
        await setting.set(_role_nt_payload(configured))


async def clear_deleted_role(cog: Any, role: Any) -> None:
    setting, configured = await _configured_role_nt(cog, role.guild)
    if configured.pop(role.id, None) is not None:
        await setting.set(_role_nt_payload(configured))
