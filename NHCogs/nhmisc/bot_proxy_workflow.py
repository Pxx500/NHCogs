from __future__ import annotations

import asyncio
import copy
from enum import Enum
from typing import TYPE_CHECKING, Any

import discord

from NHCogs.discord_admission import DeletionReason, Priority, for_bot
from NHCogs.messages import message as discord_text

from .bot_proxy import (
    MAX_PROXY_CONTENT_LENGTH,
    ActiveSession,
    BotProxyDraft,
    BotProxySession,
    IdentityType,
    ProxyDestination,
    ProxyIdentity,
    SessionStatus,
)
from .bot_proxy_store import CharacterPreset, CharacterPresetSummary

if TYPE_CHECKING:
    from .bot_proxy_manager import BotProxyWorkflowManager

SESSION_TIMEOUT_SECONDS = 10 * 60
PRESETS_PER_PAGE = 20
CONTENT_PREVIEW_LENGTH = 300
BOT_PROXY_WORKFLOW_BUTTONS = (
    discord_text('nhmisc_bot_proxy.bot_proxy_workflow.set_destination_choose_a_channel_channel_id')
)


def bot_proxy_guide_embed() -> discord.Embed:
    return discord.Embed(
        title=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.bot_proxy_guide'),
        description=BOT_PROXY_WORKFLOW_BUTTONS,
        color=discord.Color.blue(),
    )


class InputMode(str, Enum):
    DESTINATION = "destination"
    CONTENT = "content"
    AVATAR = "avatar"


class WorkflowInputError(ValueError):
    pass


async def _interaction_is_authorized(
    owner_id: int,
    interaction: discord.Interaction,
    *,
    control: str,
) -> bool:
    if interaction.user.id != owner_id:
        await interaction.response.send_message(
            discord_text('nhmisc_bot_proxy.bot_proxy_workflow.only_the_moderator_who_opened_this_can', control=control),
            ephemeral=True,
        )
        return False
    permissions = getattr(interaction, "permissions", None)
    if permissions is None or not permissions.manage_messages:
        await interaction.response.send_message(
            discord_text('nhmisc_bot_proxy.bot_proxy_workflow.you_need_manage_messages_permission'),
            ephemeral=True,
        )
        return False
    return True


def _no_mentions() -> discord.AllowedMentions:
    return discord.AllowedMentions.none()


def _moderator_mention(member: discord.Member) -> discord.AllowedMentions:
    return discord.AllowedMentions(
        everyone=False,
        users=[member],
        roles=False,
        replied_user=False,
    )


def _get_channel_or_thread(guild: discord.Guild, channel_id: int) -> Any:
    resolver = getattr(guild, "get_channel_or_thread", guild.get_channel)
    return resolver(channel_id)


class CharacterModal(discord.ui.Modal):
    def __init__(
        self,
        session: BotProxyWorkflowSession,
        *,
        preset: CharacterPreset | None = None,
        save_preset: bool = False,
    ) -> None:
        title = discord_text('nhmisc_bot_proxy.bot_proxy_workflow.save_character') if save_preset else discord_text('nhmisc_bot_proxy.bot_proxy_workflow.one_time_character')
        super().__init__(title=title)
        self.session = session
        self.preset = preset
        self.save_preset = save_preset
        self.preset_name = discord.ui.TextInput(
            label=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.preset_name'),
            required=save_preset,
            max_length=80,
            default=preset.preset_name if preset is not None else None,
        )
        self.display_name = discord.ui.TextInput(
            label=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.public_name'),
            required=True,
            max_length=80,
            default=preset.display_name if preset is not None else None,
        )
        self.avatar_url = discord.ui.TextInput(
            label=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.avatar_https_url_optional'),
            required=False,
            max_length=2000,
        )
        if save_preset:
            self.add_item(self.preset_name)
        self.add_item(self.display_name)
        self.add_item(self.avatar_url)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await _interaction_is_authorized(
            self.session.opener_id,
            interaction,
            control=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.session'),
        ):
            return
        if not await self.session.enabled_for(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        try:
            self.session.ensure_character_allowed()
            avatar = await self.session.manager.load_avatar_url(
                str(self.avatar_url.value).strip()
            )
            async with self.session.manager.enabled_operation(self.session.guild):
                self.session.require_enabled()
                self.session.ensure_character_allowed()
                if self.save_preset:
                    preset_name = str(self.preset_name.value)
                    if self.preset is None:
                        preset = await self.session.manager.store.create_character(
                            guild_id=self.session.guild.id,
                            preset_name=preset_name,
                            display_name=str(self.display_name.value),
                            avatar_bytes=avatar.data if avatar is not None else None,
                            avatar_media_type=(
                                avatar.media_type if avatar is not None else None
                            ),
                            moderator_id=interaction.user.id,
                        )
                    else:
                        preset = await self.session.manager.store.update_character(
                            guild_id=self.session.guild.id,
                            preset_name=self.preset.preset_name,
                            expected_revision=self.preset.revision,
                            new_preset_name=preset_name,
                            display_name=str(self.display_name.value),
                            avatar_bytes=(
                                avatar.data
                                if avatar is not None
                                else self.preset.avatar_bytes
                            ),
                            avatar_media_type=(
                                avatar.media_type
                                if avatar is not None
                                else self.preset.avatar_media_type
                            ),
                            moderator_id=interaction.user.id,
                        )
                    self.session.set_character(preset)
                    await self.session.manager.log_preset_change(
                        self.session.guild,
                        interaction.user,
                        "updated" if self.preset is not None else "created",
                        preset,
                    )
                else:
                    self.session.set_identity(ProxyIdentity(
                        IdentityType.CHARACTER,
                        display_name=str(self.display_name.value).strip(),
                        avatar_bytes=avatar.data if avatar is not None else None,
                        avatar_media_type=(
                            avatar.media_type if avatar is not None else None
                        ),
                        avatar_sha256=avatar.sha256 if avatar is not None else None,
                    ))
                await self.session.refresh()
                await interaction.edit_original_response(content=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.character_selected'))
        except Exception as error:  # noqa: BLE001
            await self.session.manager.handle_expected_or_reported_error(
                interaction,
                error,
                action="configure Bot Proxy character",
                session=self.session,
            )


class IdentityPickerView(discord.ui.View):
    def __init__(
        self,
        session: BotProxyWorkflowSession,
        presets: tuple[CharacterPresetSummary, ...],
        *,
        page: int = 0,
    ) -> None:
        super().__init__(timeout=SESSION_TIMEOUT_SECONDS)
        self.session = session
        self.presets = presets
        self.page = page
        self._build()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        allowed = await _interaction_is_authorized(
            self.session.opener_id,
            interaction,
            control=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.session'),
        )
        return allowed and await self.session.enabled_for(interaction)

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[Any],
    ) -> None:
        await self.session.manager.handle_expected_or_reported_error(
            interaction,
            error,
            action=f"use Bot Proxy identity control {type(item).__name__}",
            session=self.session,
        )

    def _build(self) -> None:
        start = self.page * PRESETS_PER_PAGE
        page_presets = self.presets[start : start + PRESETS_PER_PAGE]
        options = [
            discord.SelectOption(label=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.bot'), value="bot"),
            discord.SelectOption(label=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.one_time_character'), value="one-time"),
            *(
                discord.SelectOption(
                    label=preset.preset_name,
                    description=preset.display_name,
                    value=f"preset:{preset.preset_name}",
                )
                for preset in page_presets
            ),
        ]
        select = discord.ui.Select(
            placeholder=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.choose_identity'),
            options=options,
            min_values=1,
            max_values=1,
            row=0,
        )
        select.callback = self._select
        self.add_item(select)
        create = discord.ui.Button(
            label=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.save_new_character'),
            style=discord.ButtonStyle.secondary,
            row=1,
        )
        create.callback = self._create
        self.add_item(create)
        if self.session.draft.identity.kind is IdentityType.CHARACTER:
            upload = discord.ui.Button(
                label=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.upload_avatar'),
                style=discord.ButtonStyle.secondary,
                row=1,
            )
            upload.callback = self._upload
            self.add_item(upload)
        if self.session.draft.identity.preset_name is not None:
            edit = discord.ui.Button(
                label=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.edit_preset'),
                style=discord.ButtonStyle.secondary,
                row=1,
            )
            edit.callback = self._edit
            self.add_item(edit)
            delete = discord.ui.Button(
                label=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.delete_preset'),
                style=discord.ButtonStyle.danger,
                row=1,
            )
            delete.callback = self._delete
            self.add_item(delete)
        previous = discord.ui.Button(
            label=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.previous'),
            style=discord.ButtonStyle.secondary,
            row=2,
            disabled=self.page == 0,
        )
        previous.callback = self._previous
        self.add_item(previous)
        has_next = start + PRESETS_PER_PAGE < len(self.presets)
        next_button = discord.ui.Button(
            label=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.next'),
            style=discord.ButtonStyle.secondary,
            row=2,
            disabled=not has_next,
        )
        next_button.callback = self._next
        self.add_item(next_button)

    async def _select(self, interaction: discord.Interaction) -> None:
        value = interaction.data["values"][0]
        if value == "one-time":
            await interaction.response.send_modal(CharacterModal(self.session))
            return
        await interaction.response.defer()
        if value == "bot":
            self.session.draft.identity = ProxyIdentity(IdentityType.BOT)
            content = discord_text('nhmisc_bot_proxy.bot_proxy_workflow.bot_selected')
        else:
            preset_name = value.removeprefix("preset:")
            summary = next(item for item in self.presets if item.preset_name == preset_name)
            preset = await self.session.manager.store.get_character(
                self.session.guild.id, summary.preset_name,
            )
            if preset is None:
                raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_workflow.this_character_preset_no_longer_exists'))
            self.session.set_character(preset)
            content = discord_text('nhmisc_bot_proxy.bot_proxy_workflow.character_selected')
        await interaction.edit_original_response(content=content, view=None)
        await self.session.refresh()

    async def _create(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            CharacterModal(self.session, save_preset=True)
        )

    async def _upload(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        await self.session.begin_input(InputMode.AVATAR, interaction)
        await interaction.edit_original_response(
            content=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.send_one_image_attachment_in_the_bot'),
            view=None,
        )

    async def _edit(self, interaction: discord.Interaction) -> None:
        preset_name = self.session.draft.identity.preset_name
        if preset_name is None:
            await interaction.response.edit_message(
                content=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.select_a_saved_character_preset_first'),
                view=None,
            )
            return
        preset = await self.session.manager.store.get_character(
            self.session.guild.id,
            preset_name,
        )
        if preset is None:
            await interaction.response.edit_message(
                content=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.this_character_preset_no_longer_exists'),
                view=None,
            )
            return
        await interaction.response.send_modal(
            CharacterModal(self.session, preset=preset, save_preset=True)
        )

    async def _delete(self, interaction: discord.Interaction) -> None:
        preset_name = self.session.draft.identity.preset_name
        if preset_name is None:
            await interaction.response.edit_message(
                content=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.select_a_saved_character_preset_first'),
                view=None,
            )
            return
        preset = await self.session.manager.store.get_character(
            self.session.guild.id,
            preset_name,
        )
        if preset is None:
            await interaction.response.edit_message(
                content=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.this_character_preset_no_longer_exists'),
                view=None,
            )
            return
        await interaction.response.edit_message(
            content=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.delete_character_preset', preset_name=preset.preset_name),
            view=ConfirmDeleteCharacterView(self.session, preset),
        )

    async def _previous(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(
            view=IdentityPickerView(
                self.session,
                self.presets,
                page=max(0, self.page - 1),
            )
        )

    async def _next(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(
            view=IdentityPickerView(self.session, self.presets, page=self.page + 1)
        )


class ConfirmDeleteCharacterView(discord.ui.View):
    def __init__(
        self,
        session: BotProxyWorkflowSession,
        preset: CharacterPreset,
    ) -> None:
        super().__init__(timeout=SESSION_TIMEOUT_SECONDS)
        self.session = session
        self.preset = preset
        confirm = discord.ui.Button(
            label=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.delete'),
            style=discord.ButtonStyle.danger,
        )
        confirm.callback = self._confirm
        self.add_item(confirm)
        cancel = discord.ui.Button(
            label=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.cancel'),
            style=discord.ButtonStyle.secondary,
        )
        cancel.callback = self._cancel
        self.add_item(cancel)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _interaction_is_authorized(
            self.session.opener_id,
            interaction,
            control=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.session'),
        )

    async def _confirm(self, interaction: discord.Interaction) -> None:
        if not await self.session.enabled_for(interaction):
            return
        await interaction.response.defer(ephemeral=True)
        async with self.session.manager.enabled_operation(self.session.guild):
            self.session.require_enabled()
            deleted = await self.session.manager.store.delete_character(
                guild_id=self.session.guild.id,
                preset_name=self.preset.preset_name,
                expected_revision=self.preset.revision,
            )
            self.session.draft.identity = ProxyIdentity(IdentityType.BOT)
            await self.session.refresh()
            await self.session.manager.log_preset_change(
                self.session.guild,
                interaction.user,
                "deleted",
                deleted,
            )
            await interaction.edit_original_response(
                content=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.character_preset_deleted'),
                view=None,
            )

    async def _cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(content=discord_text("nhmisc_bot_proxy.bot_proxy_workflow.cancelled"), view=None)

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[Any],
    ) -> None:
        await self.session.manager.handle_expected_or_reported_error(
            interaction,
            error,
            action=f"delete Bot Proxy character {type(item).__name__}",
            session=self.session,
        )


class DashboardView(discord.ui.View):
    def __init__(self, session: BotProxyWorkflowSession) -> None:
        super().__init__(timeout=None)
        self.session = session
        busy = getattr(session, "_publishing", False)
        self._add_button(discord_text('nhmisc_bot_proxy.bot_proxy_workflow.set_destination'), self._destination, row=0, disabled=busy)
        self._add_button(discord_text('nhmisc_bot_proxy.bot_proxy_workflow.set_content'), self._content, row=0, disabled=busy)
        self._add_button(discord_text('nhmisc_bot_proxy.bot_proxy_workflow.identity'), self._identity, row=0, disabled=busy)
        self._add_button(discord_text('nhmisc_bot_proxy.bot_proxy_workflow.help'), self._help, row=0, disabled=busy)
        standalone_destination = (
            session.draft.destination is not None
            and session.draft.destination.message_id is None
        )
        self._add_button(
            discord_text('nhmisc_bot_proxy.bot_proxy_workflow.persistent_messaging')
            + (discord_text('nhmisc_bot_proxy.bot_proxy_workflow.on') if getattr(session, "persistent_messaging", False) else discord_text('nhmisc_bot_proxy.bot_proxy_workflow.off')),
            self._persistent,
            row=1,
            disabled=busy or not standalone_destination,
        )
        self._add_button(
            discord_text('nhmisc_bot_proxy.bot_proxy_workflow.send_confirmation')
            + (discord_text('nhmisc_bot_proxy.bot_proxy_workflow.on') if getattr(session, "send_confirmation", True) else discord_text('nhmisc_bot_proxy.bot_proxy_workflow.off')),
            self._confirmation,
            row=1,
            disabled=busy,
        )
        self._add_button(
            discord_text('nhmisc_bot_proxy.bot_proxy_workflow.send') if getattr(session, "send_confirmation", True) else discord_text('nhmisc_bot_proxy.bot_proxy_workflow.send_now'),
            self._send,
            row=2,
            primary=True,
            disabled=busy or bool(session.draft.validation_errors()),
        )
        self._add_button(discord_text('nhmisc_bot_proxy.bot_proxy_workflow.cancel'), self._cancel, row=2, danger=True, disabled=busy)

    def _add_button(
        self,
        label: str,
        callback: Any,
        *,
        row: int,
        primary: bool = False,
        danger: bool = False,
        disabled: bool = False,
    ) -> None:
        style = discord.ButtonStyle.secondary
        if primary:
            style = discord.ButtonStyle.primary
        if danger:
            style = discord.ButtonStyle.danger
        button = discord.ui.Button(
            label=label,
            style=style,
            row=row,
            disabled=disabled,
        )
        button.callback = callback
        self.add_item(button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        allowed = await _interaction_is_authorized(
            self.session.opener_id,
            interaction,
            control=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.session'),
        )
        if allowed and (
            self.session._publishing or self.session._publish_lock.locked()
        ):
            await self.session.manager.private_feedback(
                interaction,
                discord_text('nhmisc_bot_proxy.bot_proxy_workflow.bot_proxy_is_already_sending_this_message'),
            )
            return False
        if allowed:
            self.session.touch()
        return allowed

    async def _destination(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.session.begin_input(InputMode.DESTINATION, interaction)
        await interaction.edit_original_response(
            content=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.send_a_channel_mention_or_id_for'),
        )

    async def _content(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.session.begin_input(InputMode.CONTENT, interaction)
        await interaction.edit_original_response(
            content=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.send_the_exact_text_bot_proxy_should'),
        )

    async def _identity(self, interaction: discord.Interaction) -> None:
        if not await self.session.enabled_for(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        presets = await self.session.manager.store.list_character_summaries(
            self.session.guild.id
        )
        await interaction.edit_original_response(
            content=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.choose_an_identity'),
            view=IdentityPickerView(self.session, presets),
        )

    async def _help(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(
            embed=bot_proxy_guide_embed(),
            allowed_mentions=_no_mentions(),
            ephemeral=True,
        )

    async def _persistent(self, interaction: discord.Interaction) -> None:
        if not await self.session.enabled_for(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        destination = self.session.draft.destination
        if destination is None or destination.message_id is not None:
            await self.session.manager.private_feedback(
                interaction,
                discord_text('nhmisc_bot_proxy.bot_proxy_workflow.persistent_messaging_requires_a_standalone_channel_destination'),
            )
            return
        self.session.persistent_messaging = not self.session.persistent_messaging
        await self.session.refresh()
        await interaction.delete_original_response()

    async def _confirmation(self, interaction: discord.Interaction) -> None:
        if not await self.session.enabled_for(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        self.session.send_confirmation = not self.session.send_confirmation
        await self.session.refresh()
        await interaction.delete_original_response()

    async def _send(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        if self.session.send_confirmation:
            await self.session.prepare_preview(interaction)
        else:
            await self.session.publish_immediately(interaction)

    async def _cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.session.finish(SessionStatus.CANCELLED)
        await interaction.delete_original_response()

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[Any],
    ) -> None:
        await self.session.manager.handle_expected_or_reported_error(
            interaction,
            error,
            action=f"use Bot Proxy dashboard {type(item).__name__}",
            session=self.session,
        )


class ConfirmSendingView(discord.ui.View):
    def __init__(self, session: BotProxyWorkflowSession) -> None:
        super().__init__(timeout=None)
        self.session = session
        self._add(discord_text('nhmisc_bot_proxy.bot_proxy_workflow.confirm_sending'), self._confirm, primary=True)
        self._add(discord_text('nhmisc_bot_proxy.bot_proxy_workflow.go_back'), self._back)
        self._add(discord_text('nhmisc_bot_proxy.bot_proxy_workflow.cancel'), self._cancel, danger=True)

    def _add(
        self,
        label: str,
        callback: Any,
        *,
        primary: bool = False,
        danger: bool = False,
    ) -> None:
        style = discord.ButtonStyle.secondary
        if primary:
            style = discord.ButtonStyle.primary
        if danger:
            style = discord.ButtonStyle.danger
        button = discord.ui.Button(label=label, style=style)
        button.callback = callback
        self.add_item(button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        allowed = await _interaction_is_authorized(
            self.session.opener_id,
            interaction,
            control=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.preview'),
        )
        if allowed:
            self.session.touch()
        return allowed

    async def _confirm(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.session.confirm_publish(interaction)

    async def _back(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.session.discard_preview()
        await interaction.delete_original_response()

    async def _cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.session.finish(SessionStatus.CANCELLED)
        await interaction.delete_original_response()

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[Any],
    ) -> None:
        await self.session.manager.handle_expected_or_reported_error(
            interaction,
            error,
            action=f"use Bot Proxy confirmation {type(item).__name__}",
            session=self.session,
        )


class BotProxyWorkflowSession:
    def __init__(
        self,
        manager: BotProxyWorkflowManager,
        *,
        active: ActiveSession,
        guild: discord.Guild,
        moderator: discord.Member,
        launcher: discord.Message,
        thread: discord.Thread,
        dashboard: discord.Message,
        draft: BotProxyDraft,
    ) -> None:
        self.manager = manager
        self.active = active
        self.guild = guild
        self.moderator = moderator
        self.launcher = launcher
        self.thread = thread
        self.dashboard = dashboard
        self.draft = draft
        self.input_mode: InputMode | None = None
        self._input_interaction: discord.Interaction | None = None
        self.persistent_messaging = False
        self.send_confirmation = True
        self.view = DashboardView(self)
        self._timeout_task: asyncio.Task[None] | None = None
        self._publish_lock = asyncio.Lock()
        self._publishing = False
        self._data_deleted = False
        self._preview_draft: BotProxyDraft | None = None
        self._preview_message: discord.Message | None = None
        self._preview_control: discord.Message | None = None
        self._confirm_view: ConfirmSendingView | None = None
        self._terminal = BotProxySession(
            bot=manager.bot,
            active=active,
            registry=manager.registry,
            store=manager.store,
            thread=thread,
            dashboard=dashboard,
        )

    @property
    def opener_id(self) -> int:
        return self.active.moderator_id

    def touch(self) -> None:
        if self._timeout_task is not None:
            self._timeout_task.cancel()
        self._timeout_task = asyncio.create_task(self._expire())

    def require_enabled(self) -> None:
        if self._data_deleted:
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_workflow.bot_proxy_session_is_closed_after_user'))
        self.manager.require_enabled_now(self.guild.id)

    async def enabled_for(self, interaction: discord.Interaction) -> bool:
        try:
            self.require_enabled()
        except WorkflowInputError as error:
            await self.manager.private_feedback(interaction, str(error))
            return False
        return True

    async def _expire(self) -> None:
        try:
            await asyncio.sleep(SESSION_TIMEOUT_SECONDS)
            await self.finish(SessionStatus.TIMED_OUT)
        except asyncio.CancelledError:
            return
        except Exception as error:  # noqa: BLE001
            await self.manager.report_session_error(
                self,
                error,
                action="expire Bot Proxy session",
            )

    async def begin_input(
        self,
        mode: InputMode,
        interaction: discord.Interaction,
    ) -> None:
        self.require_enabled()
        await self._delete_input_prompt()
        self.input_mode = mode
        self._input_interaction = interaction

    def set_identity(self, identity: ProxyIdentity) -> None:
        self.require_enabled()
        if identity.kind is IdentityType.CHARACTER:
            self.ensure_character_allowed()
        self.draft.identity = identity

    def ensure_character_allowed(self) -> None:
        if (
            self.draft.destination is not None
            and self.draft.destination.message_id is not None
        ):
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_workflow.characters_cannot_reply_to_an_existing_message'))

    def set_character(self, preset: CharacterPreset) -> None:
        self.set_identity(ProxyIdentity(
            IdentityType.CHARACTER,
            display_name=preset.display_name,
            preset_name=preset.preset_name,
            avatar_bytes=preset.avatar_bytes,
            avatar_media_type=preset.avatar_media_type,
            avatar_sha256=preset.avatar_sha256,
        ))

    def render_embed(self) -> discord.Embed:
        destination = discord_text('nhmisc_bot_proxy.bot_proxy_workflow.not_set')
        if self.draft.destination is not None:
            if self.draft.destination.message_id is None:
                destination = f"<#{self.draft.destination.channel_id}>"
            else:
                destination = (
                    discord_text(
                        'nhmisc_bot_proxy.bot_proxy_workflow.reply_target_https_discord_com_channels',
                        guild_id=self.draft.destination.guild_id,
                        channel_id=self.draft.destination.channel_id,
                        message_id=self.draft.destination.message_id,
                    )
                )
        content = self.draft.content or discord_text('nhmisc_bot_proxy.bot_proxy_workflow.not_set')
        if len(content) > CONTENT_PREVIEW_LENGTH:
            content = f"{content[: CONTENT_PREVIEW_LENGTH - 3]}..."
        identity = discord_text('nhmisc_bot_proxy.bot_proxy_workflow.bot')
        if self.draft.identity.kind is IdentityType.CHARACTER:
            identity = self.draft.identity.display_name or discord_text('nhmisc_bot_proxy.bot_proxy_workflow.invalid_character')
        errors = self.draft.validation_errors()
        return discord.Embed(
            title=discord_text('nhmisc_bot_proxy.bot_proxy_workflow.bot_proxy'),
            description=(
                discord_text(
                    'nhmisc_bot_proxy.bot_proxy_workflow.destination_identity_content_status',
                    destination=destination,
                    identity=identity,
                    content=content,
                    errors=discord_text("nhmisc_bot_proxy.bot_proxy_workflow.ready") if not errors else errors[0],
                )
            ),
            color=discord.Color.blue(),
        )

    async def refresh(self) -> None:
        if self._data_deleted:
            return
        self.touch()
        previous_view = self.view
        self.view = DashboardView(self)
        previous_view.stop()
        await for_bot(self.manager.bot).run(Priority.REPLY, self.dashboard.edit,
            content=None,
            embed=self.render_embed(),
            view=self.view,
            allowed_mentions=_no_mentions(),
        )

    async def handle_message(self, message: discord.Message) -> bool:
        if self._data_deleted:
            return False
        if message.author.id != self.opener_id or self.input_mode is None:
            return False
        self.touch()
        mode = self.input_mode
        try:
            permissions = message.channel.permissions_for(message.author)
            if not permissions.manage_messages:
                await for_bot(self.manager.bot).send_message(Priority.REPLY, self.thread,
                    discord_text('nhmisc_bot_proxy.bot_proxy_workflow.you_need_manage_messages_permission'),
                    allowed_mentions=_no_mentions(),
                )
                return True
            await self._apply_input(message, mode)
            self.input_mode = None
            if (
                mode is InputMode.CONTENT
                and not self.send_confirmation
                and not self.draft.validation_errors()
                and self._input_interaction is not None
            ):
                await self.publish_immediately(self._input_interaction)
            else:
                await self.refresh()
                await self._delete_input_prompt()
        except (WorkflowInputError, ValueError) as error:
            await self._show_input_error(str(error))
        finally:
            try:
                await for_bot(self.manager.bot).delete_message(
                    Priority.REPLY, message, reason=DeletionReason.TEMPORARY,
                )
            except Exception as error:  # noqa: BLE001
                await self.manager.report_session_error(
                    self,
                    error,
                    action="delete consumed Bot Proxy input",
                )
        return True

    async def _apply_input(
        self,
        message: discord.Message,
        mode: InputMode,
    ) -> None:
        if mode is InputMode.CONTENT:
            if not message.content.strip():
                raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_workflow.content_cannot_be_empty'))
            if len(message.content) > MAX_PROXY_CONTENT_LENGTH:
                raise WorkflowInputError(
                    discord_text(
                        'nhmisc_bot_proxy.bot_proxy_workflow.content_cannot_exceed_characters',
                        MAX_PROXY_CONTENT_LENGTH=MAX_PROXY_CONTENT_LENGTH,
                    )
                )
            self.draft.content = message.content
            return
        if mode is InputMode.DESTINATION:
            destination = await self.manager.resolve_destination(
                self.guild,
                message.content.strip(),
            )
            if (
                destination.message_id is not None
                and self.draft.identity.kind is IdentityType.CHARACTER
            ):
                raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_workflow.characters_cannot_reply_to_an_existing_message'))
            self.draft.destination = destination
            if destination.message_id is not None:
                self.persistent_messaging = False
            return
        await self._apply_avatar_input(message)

    async def _show_input_error(self, content: str) -> None:
        if self._input_interaction is None:
            await for_bot(self.manager.bot).send_message(Priority.REPLY, self.thread, content, allowed_mentions=_no_mentions())
            return
        await self._input_interaction.edit_original_response(content=content, view=None)

    async def _delete_input_prompt(self) -> None:
        interaction = self._input_interaction
        self._input_interaction = None
        if interaction is None:
            return
        try:
            await interaction.delete_original_response()
        except discord.NotFound:
            return
        except Exception as error:  # noqa: BLE001
            await self.manager.report_session_error(
                self,
                error,
                action="clean up Bot Proxy input prompt",
            )

    async def _apply_avatar_input(self, message: discord.Message) -> None:
        if len(message.attachments) != 1:
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_workflow.send_exactly_one_image_attachment'))
        loaded = await self.manager.load_avatar_attachment(message.attachments[0])
        async with self.manager.enabled_operation(self.guild):
            self.require_enabled()
            identity = self.draft.identity
            if identity.kind is not IdentityType.CHARACTER:
                raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_workflow.choose_a_character_before_uploading_an_avatar'))
            if identity.preset_name is None:
                self.draft.identity = ProxyIdentity(
                    IdentityType.CHARACTER,
                    display_name=identity.display_name,
                    avatar_bytes=loaded.data,
                    avatar_media_type=loaded.media_type,
                    avatar_sha256=loaded.sha256,
                )
                return
            preset = await self.manager.store.get_character(
                self.guild.id,
                identity.preset_name,
            )
            if preset is None:
                raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_workflow.character_preset_no_longer_exists'))
            updated = await self.manager.store.update_character(
                guild_id=self.guild.id,
                preset_name=preset.preset_name,
                expected_revision=preset.revision,
                new_preset_name=preset.preset_name,
                display_name=preset.display_name,
                avatar_bytes=loaded.data,
                avatar_media_type=loaded.media_type,
                moderator_id=message.author.id,
            )
            self.set_character(updated)
            await self.manager.log_preset_change(
                self.guild,
                message.author,
                "updated",
                updated,
            )

    async def set_destination(self, destination: ProxyDestination) -> None:
        self.require_enabled()
        if (
            destination.message_id is not None
            and self.draft.identity.kind is IdentityType.CHARACTER
        ):
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_workflow.characters_cannot_reply_to_an_existing_message'))
        self.draft.destination = destination
        if destination.message_id is not None:
            self.persistent_messaging = False
        await self.refresh()
        await for_bot(self.manager.bot).send_message(Priority.REPLY, self.thread,
            discord_text('nhmisc_bot_proxy.bot_proxy_workflow.destination_updated', mention=self.moderator.mention),
            allowed_mentions=_moderator_mention(self.moderator),
        )

    async def prepare_preview(self, interaction: discord.Interaction) -> None:
        if self._publish_lock.locked():
            await self.manager.private_feedback(
                interaction,
                discord_text('nhmisc_bot_proxy.bot_proxy_workflow.bot_proxy_is_already_sending_this_message'),
            )
            return
        async with self._publish_lock:
            preview_message = None
            try:
                self.require_enabled()
                errors = self.draft.validation_errors()
                if errors:
                    await interaction.edit_original_response(content=errors[0])
                    return
                draft = copy.deepcopy(self.draft)
                await self.manager.resolve_publish_channel(
                    self.guild,
                    draft.destination,
                    interaction.user,
                    identity_type=draft.identity.kind,
                )
                preview_message = await self.manager.publisher.preview(
                    draft=draft,
                    channel=self.thread,
                )
                confirm_view = ConfirmSendingView(self)
                control = await for_bot(self.manager.bot).send_message(Priority.REPLY, self.thread,
                    discord_text('nhmisc_bot_proxy.bot_proxy_workflow.confirm_this_exact_bot_proxy_message'),
                    view=confirm_view,
                    allowed_mentions=_no_mentions(),
                )
            except Exception as error:  # noqa: BLE001
                if preview_message is not None:
                    try:
                        await for_bot(self.manager.bot).delete_message(
                            Priority.REPLY, preview_message, reason=DeletionReason.TEMPORARY,
                        )
                    except Exception as cleanup_error:  # noqa: BLE001
                        await self.manager.report_session_error(
                            self,
                            cleanup_error,
                            action="clean up failed Bot Proxy preview",
                        )
                await self.manager.handle_expected_or_reported_error(
                    interaction,
                    error,
                    action="publish Bot Proxy message",
                    session=self,
                )
                return
            self._preview_draft = draft
            self._preview_message = preview_message
            self._preview_control = control
            self._confirm_view = confirm_view
            self._publishing = True
            await self.refresh()
            await interaction.delete_original_response()

    async def confirm_publish(self, interaction: discord.Interaction) -> None:
        async with self._publish_lock:
            if self._terminal.status is not None:
                await self.manager.private_feedback(
                    interaction,
                    discord_text('nhmisc_bot_proxy.bot_proxy_workflow.bot_proxy_session_is_already_closed'),
                )
                return
            draft = self._preview_draft
            if draft is None:
                await self.manager.private_feedback(interaction, discord_text('nhmisc_bot_proxy.bot_proxy_workflow.preview_is_no_longer_active'))
                return
            if not await self._publish_frozen(
                interaction,
                draft,
                action="publish confirmed Bot Proxy message",
            ):
                return
            await self._clear_preview_messages()
            await self._complete_publication(interaction)

    async def publish_immediately(self, interaction: discord.Interaction) -> None:
        if self._publish_lock.locked():
            await self.manager.private_feedback(
                interaction,
                discord_text('nhmisc_bot_proxy.bot_proxy_workflow.bot_proxy_is_already_sending_this_message'),
            )
            return
        async with self._publish_lock:
            if self._terminal.status is not None:
                await self.manager.private_feedback(
                    interaction,
                    discord_text('nhmisc_bot_proxy.bot_proxy_workflow.bot_proxy_session_is_already_closed'),
                )
                return
            errors = self.draft.validation_errors()
            if errors:
                await self.manager.private_feedback(interaction, errors[0])
                return
            draft = copy.deepcopy(self.draft)
            self._publishing = True
            await self.refresh()
            if not await self._publish_frozen(
                interaction,
                draft,
                action="publish immediate Bot Proxy message",
            ):
                self._publishing = False
                await self.refresh()
                return
            await self._complete_publication(interaction)

    async def _publish_frozen(
        self,
        interaction: discord.Interaction,
        draft: BotProxyDraft,
        *,
        action: str,
    ) -> bool:
        try:
            async with self.manager.enabled_operation(self.guild):
                self.require_enabled()
                channel = await self.manager.resolve_publish_channel(
                    self.guild,
                    draft.destination,
                    interaction.user,
                    identity_type=draft.identity.kind,
                )
                message = await self.manager.publisher.publish(
                    draft=draft,
                    moderator_id=interaction.user.id,
                    channel=channel,
                )
                await self.manager.log_publication(
                    self,
                    interaction.user,
                    message,
                    draft=draft,
                )
        except Exception as error:  # noqa: BLE001
            await self.manager.handle_expected_or_reported_error(
                interaction,
                error,
                action=action,
                session=self,
            )
            return False
        return True

    async def _complete_publication(self, interaction: discord.Interaction) -> None:
        if self.persistent_messaging:
            self.draft.content = None
        else:
            self.draft = BotProxyDraft()
        self._publishing = False
        await self.refresh()
        if self._input_interaction is interaction:
            await self._delete_input_prompt()
        else:
            await interaction.delete_original_response()

    async def discard_preview(self) -> None:
        async with self._publish_lock:
            self._preview_draft = None
            await self._clear_preview_messages()
            self._publishing = False
            await self.refresh()

    async def _clear_preview_messages(self) -> None:
        self._preview_draft = None
        if self._confirm_view is not None:
            self._confirm_view.stop()
        messages = (self._preview_message, self._preview_control)
        self._preview_message = None
        self._preview_control = None
        self._confirm_view = None
        for message in messages:
            if message is None:
                continue
            try:
                await for_bot(self.manager.bot).delete_message(
                    Priority.REPLY, message, reason=DeletionReason.TEMPORARY,
                )
            except discord.NotFound:
                pass
            except Exception as error:  # noqa: BLE001
                await self.manager.report_session_error(
                    self,
                    error,
                    action="clean up Bot Proxy preview",
                )

    async def finish(self, status: SessionStatus) -> None:
        async with self._publish_lock:
            if self._terminal.status is not None:
                return
            current_task = asyncio.current_task()
            if self._timeout_task is not None and self._timeout_task is not current_task:
                self._timeout_task.cancel()
            self._timeout_task = None
            await self._delete_input_prompt()
            await self._clear_preview_messages()
            self.view.stop()
            self.manager.sessions.pop(self.active.session_id, None)
            delete_closed = await self.manager.delete_closed_sessions(self.guild)
            if delete_closed:
                await self._terminal.finish(status, launcher=self.launcher, delete=True)
            else:
                await self._terminal.finish(status)
