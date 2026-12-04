from __future__ import annotations

import asyncio
import logging
from dataclasses import asdict, dataclass, field
from io import BytesIO
from typing import Any

import discord
from redbot.core import commands

from NHCogs.editor_threads import (
    EDITOR_TIMEOUT_SECONDS,
    EditorThreadActivity,
    complete_editor_save,
    delete_editor_thread,
    open_editor_thread,
    record_editor_save,
)

from .arguments import ArgumentSignatureError, argument_signature
from .catalog import (
    MAX_ACCESS_IDS,
    MAX_RESPONSE_LENGTH,
    MAX_WEIGHT,
    AccessRules,
    CatalogError,
    CustomCommand,
    CustomCommandCatalog,
    ResponseDraft,
    StaleRevision,
)
from .presentation import present_exact_response

SESSION_TIMEOUT_SECONDS = EDITOR_TIMEOUT_SECONDS
RESPONSES_PER_PAGE = 5
DASHBOARD_PREVIEW_LENGTH = 160
ACCESS_ITEMS_PER_KIND = 3
ACCESS_NAME_LENGTH = 40
WEIGHT_COMMAND_PARTS = 3
INDEX_COMMAND_PARTS = 2
MOVE_COMMAND_PARTS = 3


class WorkflowInputError(ValueError):
    pass


@dataclass
class WorkflowDraft:
    name: str
    responses: list[ResponseDraft] = field(default_factory=list)
    cooldowns: dict[str, int] = field(default_factory=dict)
    access: AccessRules = field(default_factory=AccessRules)
    expected_revision: int | None = None
    pending_replacement: int | None = None
    original: dict | None = None

    def edit_record(self):
        return {
            "name": self.name,
            "responses": [asdict(response) for response in self.responses],
            "cooldowns": dict(self.cooldowns),
            "access": asdict(self.access),
        }

    @classmethod
    def from_command(cls, command: CustomCommand) -> WorkflowDraft:
        draft = cls(
            name=command.name,
            responses=[
                ResponseDraft(
                    content=response.content,
                    weight=response.weight,
                    response_id=response.response_id,
                )
                for response in command.responses
            ],
            cooldowns=dict(command.cooldowns),
            access=command.access,
            expected_revision=command.revision,
        )
        draft.original = {**draft.edit_record(), "revision": command.revision}
        return draft

    def add_response(self, content: str) -> int:
        self._validate_content(content)
        self.responses.append(ResponseDraft(content=content))
        return len(self.responses) - 1

    def replace_response(self, index: int, content: str) -> None:
        self._validate_content(content)
        index = self._existing_index(index)
        current = self.responses[index]
        self.responses[index] = ResponseDraft(
            content=content,
            weight=current.weight,
            response_id=current.response_id,
        )
        if self.pending_replacement == index:
            self.pending_replacement = None

    def remove_response(self, index: int) -> ResponseDraft:
        removed = self.responses.pop(self._existing_index(index))
        if self.pending_replacement == index:
            self.pending_replacement = None
        elif self.pending_replacement is not None and index < self.pending_replacement:
            self.pending_replacement -= 1
        return removed

    def set_weight(self, index: int, weight: int) -> None:
        index = self._existing_index(index)
        if type(weight) is not int or not 1 <= weight <= MAX_WEIGHT:
            raise WorkflowInputError("Weight must be between 1 and 1000")
        current = self.responses[index]
        self.responses[index] = ResponseDraft(
            content=current.content,
            weight=weight,
            response_id=current.response_id,
        )

    def move_response(self, source: int, destination: int) -> int:
        source = self._existing_index(source)
        destination = self._existing_index(destination)
        pending = self.responses[self.pending_replacement] if self.pending_replacement is not None else None
        response = self.responses.pop(source)
        self.responses.insert(destination, response)
        if pending is not None:
            self.pending_replacement = next(i for i, item in enumerate(self.responses) if item is pending)
        return destination

    def process_message(self, content: str) -> str:
        self._validate_content(content)
        if self.pending_replacement is not None:
            index = self.pending_replacement
            self.replace_response(index, content)
            return "response replaced"

        parts = content.split()
        command = parts[0].casefold()
        if command == "weight":
            if len(parts) != WEIGHT_COMMAND_PARTS:
                raise WorkflowInputError("Use: weight <response number> <1-1000>")
            index = self._response_index(parts[1])
            try:
                weight = int(parts[2])
            except ValueError as error:
                raise WorkflowInputError("Weight must be a whole number") from error
            self.set_weight(index, weight)
            return "weight updated"
        if command == "remove":
            if len(parts) != INDEX_COMMAND_PARTS:
                raise WorkflowInputError("Use: remove <response number>")
            self.remove_response(self._response_index(parts[1]))
            return "response removed"
        if command == "replace":
            if len(parts) != INDEX_COMMAND_PARTS:
                raise WorkflowInputError("Use: replace <response number>")
            self.pending_replacement = self._response_index(parts[1])
            return "replacement requested"
        if command == "move":
            if len(parts) != MOVE_COMMAND_PARTS:
                raise WorkflowInputError("Use: move <response number> <new position>")
            source = self._response_index(parts[1])
            destination = self._response_index(parts[2])
            self.move_response(source, destination)
            return "response moved"
        self.add_response(content)
        return "added"

    @staticmethod
    def _validate_content(content: str) -> None:
        if not content.strip():
            raise WorkflowInputError("Responses cannot be empty")

    def _existing_index(self, index: int) -> int:
        if type(index) is not int or not 0 <= index < len(self.responses):
            raise WorkflowInputError("That response does not exist")
        return index

    def _response_index(self, value: str) -> int:
        try:
            index = int(value) - 1
        except ValueError as error:
            raise WorkflowInputError("Response number must be a whole number") from error
        if not 0 <= index < len(self.responses):
            raise WorkflowInputError("That response does not exist")
        return index


class WorkflowModal(discord.ui.Modal):
    def __init__(self, session: WorkflowSession, *, title: str, target: ResponseDraft | None = None):
        super().__init__(title=title)
        self._session = session
        self._target = target

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not await self._session.check_interaction(interaction):
            return False
        if self._target is not None:
            index = self._session.selected_index
            if index is None or self._session.draft.responses[index] is not self._target:
                await interaction.response.send_message("The selected response changed. Open the form again", ephemeral=True)
                return False
        return True

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await self._session.report_interaction_error(interaction, error)


class AccessModal(WorkflowModal):
    def __init__(self, session: WorkflowSession):
        super().__init__(session, title="Command access")
        access = session.draft.access

        self.users = discord.ui.UserSelect(
            placeholder="Select allowed users",
            min_values=0,
            max_values=MAX_ACCESS_IDS,
            required=False,
            default_values=[discord.Object(id=user_id) for user_id in access.user_ids],
        )
        self.roles = discord.ui.RoleSelect(
            placeholder="Select allowed roles",
            min_values=0,
            max_values=MAX_ACCESS_IDS,
            required=False,
            default_values=[discord.Object(id=role_id) for role_id in access.role_ids],
        )
        self.channels = discord.ui.ChannelSelect(
            placeholder="Select allowed channels or threads",
            min_values=0,
            max_values=MAX_ACCESS_IDS,
            required=False,
            channel_types=[
                discord.ChannelType.text,
                discord.ChannelType.voice,
                discord.ChannelType.news,
                discord.ChannelType.stage_voice,
                discord.ChannelType.public_thread,
                discord.ChannelType.private_thread,
                discord.ChannelType.news_thread,
            ],
            default_values=[discord.Object(id=channel_id) for channel_id in access.channel_ids],
        )
        self.private = discord.ui.RadioGroup(
            options=[
                discord.RadioGroupOption(
                    label="Off", value="off", default=not access.private_only,
                ),
                discord.RadioGroupOption(
                    label="On", value="on", default=access.private_only,
                ),
            ],
            required=True,
        )
        self.hide = discord.ui.RadioGroup(
            options=[
                discord.RadioGroupOption(
                    label="Off", value="off", default=not access.hide_preview,
                ),
                discord.RadioGroupOption(
                    label="On", value="on", default=access.hide_preview,
                ),
            ],
            required=True,
        )
        for label, component in (
            ("Allowed users", self.users),
            ("Allowed roles", self.roles),
            ("Allowed channels or threads", self.channels),
            ("Private channels only", self.private),
            ("Hide response preview", self.hide),
        ):
            self.add_item(discord.ui.Label(text=label, component=component))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        self._session.draft.access = AccessRules(
            user_ids=tuple(item.id for item in self.users.values),
            role_ids=tuple(item.id for item in self.roles.values),
            channel_ids=tuple(item.id for item in self.channels.values),
            private_only=self.private.value == "on",
            hide_preview=self.hide.value == "on",
        )
        self._session.validation_error = None
        await interaction.response.defer()
        await self._session.update_dashboard()


class ResponseModal(WorkflowModal):
    def __init__(self, session: WorkflowSession, *, editing: bool):
        target = session.draft.responses[session._require_selection()] if editing else None
        super().__init__(session, title="Edit response" if editing else "Add response", target=target)
        self._editing = editing
        self.content = discord.ui.TextInput(
            label="Response",
            style=discord.TextStyle.paragraph,
            default=target.content if target is not None else None,
            required=True,
            max_length=MAX_RESPONSE_LENGTH,
        )
        self.add_item(self.content)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            if self._editing:
                self._session.replace_selected(self.content.value)
            else:
                self._session.add_response(self.content.value)
        except WorkflowInputError as error:
            self._session.validation_error = str(error)
            await interaction.response.send_message(str(error), ephemeral=True)
            await self._session.update_dashboard()
            return
        self._session.validation_error = None
        self._session.delete_confirmation_index = None
        await interaction.response.defer()
        await self._session.update_dashboard()


class NumberModal(WorkflowModal):
    def __init__(self, session: WorkflowSession, *, action: str):
        if action not in {"weight", "move"}:
            raise ValueError("Unknown workflow number action")
        selected = session._require_selection()
        current = session.draft.responses[selected]
        super().__init__(
            session, title="Set response weight" if action == "weight" else "Move response", target=current,
        )
        self._action = action
        self.value = discord.ui.TextInput(
            label="Weight" if action == "weight" else "New position",
            style=discord.TextStyle.short,
            default=str(current.weight if action == "weight" else selected + 1),
            required=True,
            max_length=4,
        )
        self.add_item(self.value)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        try:
            number = int(self.value.value)
        except ValueError:
            message = (
                "Weight must be a whole number"
                if self._action == "weight"
                else "Response number must be a whole number"
            )
            await interaction.response.send_message(message, ephemeral=True)
            return
        try:
            if self._action == "weight":
                self._session.set_selected_weight(number)
            else:
                self._session.move_selected(number - 1)
        except WorkflowInputError as error:
            self._session.validation_error = str(error)
            await interaction.response.send_message(str(error), ephemeral=True)
            await self._session.update_dashboard()
            return
        self._session.validation_error = None
        self._session.delete_confirmation_index = None
        await interaction.response.defer()
        await self._session.update_dashboard()


class WorkflowView(discord.ui.View):
    def __init__(self, session: WorkflowSession, *, public: bool = False):
        super().__init__(timeout=None)
        self._session = session
        self.public = public
        self.refresh()

    def refresh(self) -> None:
        self.clear_items()
        if self.public:
            for label, style, callback in (
                ("View draft", discord.ButtonStyle.primary, self._preview),
                ("Add", discord.ButtonStyle.secondary, self._add),
                ("Access", discord.ButtonStyle.secondary, self._access),
                ("Save", discord.ButtonStyle.green, self._save),
                ("Cancel", discord.ButtonStyle.secondary, self._cancel),
            ):
                button = discord.ui.Button(label=label, style=style)
                button.callback = callback
                self.add_item(button)
            return
        visible = self._session.visible_response_indices
        if visible:
            select = discord.ui.Select(
                placeholder="Select a response",
                options=[
                    discord.SelectOption(
                        label=f"#{index + 1}",
                        value=str(index),
                        default=index == self._session.selected_index,
                    )
                    for index in visible
                ],
                row=0,
            )
            select.callback = self._select_response
            self.add_item(select)

        has_selection = self._session.selected_index is not None
        controls = (
            (
                "Previous",
                discord.ButtonStyle.secondary,
                1,
                self._previous,
                self._session.page == 0,
            ),
            (
                "Next",
                discord.ButtonStyle.secondary,
                1,
                self._next,
                self._session.page == self._session.page_count - 1,
            ),
            ("Add", discord.ButtonStyle.primary, 1, self._add, False),
            ("Edit", discord.ButtonStyle.secondary, 1, self._edit, not has_selection),
            (
                (
                    "Confirm delete"
                    if self._session.delete_confirmation_index
                    == self._session.selected_index
                    and has_selection
                    else "Delete"
                ),
                discord.ButtonStyle.danger,
                1,
                self._delete,
                not has_selection,
            ),
            ("Weight", discord.ButtonStyle.secondary, 2, self._weight, not has_selection),
            ("Move", discord.ButtonStyle.secondary, 2, self._move, not has_selection),
            (
                "View exact",
                discord.ButtonStyle.secondary,
                2,
                self._view_exact,
                not has_selection,
            ),
            (
                "Save",
                discord.ButtonStyle.green,
                2,
                self._save,
                not self._session.draft.responses,
            ),
            ("Cancel", discord.ButtonStyle.secondary, 2, self._cancel, False),
        )
        for label, style, row, callback, disabled in controls:
            button = discord.ui.Button(label=label, style=style, row=row)
            button.callback = callback
            button.disabled = disabled
            self.add_item(button)
        access_button = discord.ui.Button(
            label="Access", style=discord.ButtonStyle.secondary, row=3,
        )
        access_button.callback = self._access
        self.add_item(access_button)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not await self._session.check_interaction(interaction):
            return False
        if not self.public:
            preview = self._session.preview_interaction
            if self is not self._session.view or preview is None or preview.is_expired():
                await interaction.response.send_message("Open View draft again to refresh these controls", ephemeral=True)
                return False
        return True

    async def _select_response(self, interaction: discord.Interaction) -> None:
        select = next(
            item for item in self.children if isinstance(item, discord.ui.Select)
        )
        self._session.select_response(int(select.values[0]))
        self._session.delete_confirmation_index = None
        self._session.validation_error = None
        await self._edit_dashboard(interaction)

    async def _previous(self, interaction: discord.Interaction) -> None:
        self._session.set_page(self._session.page - 1)
        self._session.delete_confirmation_index = None
        self._session.validation_error = None
        await self._edit_dashboard(interaction)

    async def _next(self, interaction: discord.Interaction) -> None:
        self._session.set_page(self._session.page + 1)
        self._session.delete_confirmation_index = None
        self._session.validation_error = None
        await self._edit_dashboard(interaction)

    async def _add(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(ResponseModal(self._session, editing=False))

    async def _edit(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(ResponseModal(self._session, editing=True))

    async def _delete(self, interaction: discord.Interaction) -> None:
        selected = self._session._require_selection()
        if self._session.delete_confirmation_index != selected:
            self._session.delete_confirmation_index = selected
            self._session.validation_error = None
        else:
            self._session.remove_selected()
            self._session.delete_confirmation_index = None
            self._session.validation_error = None
        await self._edit_dashboard(interaction)

    async def _weight(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(NumberModal(self._session, action="weight"))

    async def _move(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(NumberModal(self._session, action="move"))

    async def _access(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(AccessModal(self._session))

    async def _view_exact(self, interaction: discord.Interaction) -> None:
        await self._session.send_exact_response(interaction)

    async def _preview(self, interaction: discord.Interaction) -> None:
        session = self._session
        view = WorkflowView(session)
        await interaction.response.send_message(
            content="If these controls stop responding, open View draft again in the thread.",
            embed=session.render_embed(), view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(),
        )
        session.view.stop()
        session.view = view
        session.preview_interaction = interaction

    async def _edit_dashboard(self, interaction: discord.Interaction) -> None:
        self.refresh()
        await interaction.response.edit_message(
            embed=self._session.render_embed(),
            view=self,
        )

    async def _save(self, interaction: discord.Interaction) -> None:
        await self._session.save(interaction)

    async def _cancel(self, interaction: discord.Interaction) -> None:
        await self._session.cancel(interaction)

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        _item: discord.ui.Item[Any],
    ) -> None:
        await self._session.report_interaction_error(interaction, error)


class WorkflowSession:
    def __init__(
        self,
        manager: WorkflowManager,
        *,
        thread: discord.Thread,
        opener: discord.Member,
        draft: WorkflowDraft,
    ):
        self._manager = manager
        self.thread = thread
        self.opener_id = opener.id
        self.opener_name = str(opener)
        self.draft = draft
        self.dashboard: discord.Message | None = None
        self.status = "Editing"
        self.validation_error: str | None = None
        self.thread_activity = EditorThreadActivity()
        self.finished = False
        self.submitting = False
        self.page = 0
        self.selected_index: int | None = None
        self.delete_confirmation_index: int | None = None
        self._timeout_task: asyncio.Task[None] | None = None
        self.view = WorkflowView(self)
        self.public_view = WorkflowView(self, public=True)
        self.preview_interaction: discord.Interaction | None = None

    @property
    def page_count(self) -> int:
        return max(
            1,
            (len(self.draft.responses) + RESPONSES_PER_PAGE - 1)
            // RESPONSES_PER_PAGE,
        )

    @property
    def visible_response_indices(self) -> tuple[int, ...]:
        start = self.page * RESPONSES_PER_PAGE
        stop = min(start + RESPONSES_PER_PAGE, len(self.draft.responses))
        return tuple(range(start, stop))

    def set_page(self, page: int) -> None:
        self.page = max(0, min(page, self.page_count - 1))
        if self.selected_index not in self.visible_response_indices:
            self.selected_index = None

    def select_response(self, index: int) -> None:
        if index not in self.visible_response_indices:
            raise WorkflowInputError("That response is not on this page")
        self.selected_index = index

    def add_response(self, content: str) -> int:
        index = self.draft.add_response(content)
        self._show_response(index)
        return index

    def replace_selected(self, content: str) -> None:
        self.draft.replace_response(self._require_selection(), content)

    def remove_selected(self) -> ResponseDraft:
        index = self._require_selection()
        removed = self.draft.remove_response(index)
        if not self.draft.responses:
            self.page = 0
            self.selected_index = None
        else:
            self._show_response(min(index, len(self.draft.responses) - 1))
        return removed

    def set_selected_weight(self, weight: int) -> None:
        self.draft.set_weight(self._require_selection(), weight)

    def move_selected(self, destination: int) -> int:
        moved = self.draft.move_response(self._require_selection(), destination)
        self._show_response(moved)
        return moved

    def _require_selection(self) -> int:
        if self.selected_index is None:
            raise WorkflowInputError("Select a response first")
        return self.selected_index

    def _show_response(self, index: int) -> None:
        self.page = index // RESPONSES_PER_PAGE
        self.selected_index = index

    async def send_exact_response(self, interaction: discord.Interaction) -> None:
        index = self._require_selection()
        content = self.draft.responses[index].content
        presentation = present_exact_response(content)
        if presentation.description is not None:
            await interaction.response.send_message(
                embed=discord.Embed(
                    title=f"Response {index + 1}",
                    description=presentation.description,
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await interaction.response.send_message(
            file=discord.File(
                BytesIO(presentation.attachment or b""),
                filename=f"{self.draft.name}-response-{index + 1}.txt",
            ),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    def touch(self) -> None:
        if self.finished:
            return
        if self._timeout_task is not None:
            self._timeout_task.cancel()
        self._timeout_task = asyncio.create_task(self._expire_after_inactivity())

    async def check_interaction(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.opener_id:
            feedback = "Only the moderator who opened this editor can change it"
        elif not interaction.permissions.manage_messages:
            feedback = "Manage Messages is required"
        else:
            if not self.finished and not self.submitting and not await self._manager.available(interaction):
                return False
            if not self.finished and not self.submitting:
                self.touch()
                self.thread_activity.touch(self.thread)
                return True
            feedback = "This editor has closed" if self.finished else "The editor is busy"
        await interaction.response.send_message(feedback, ephemeral=True)
        return False

    async def _expire_after_inactivity(self) -> None:
        try:
            await asyncio.sleep(self._manager.session_timeout_seconds)
        except asyncio.CancelledError:
            return
        if self.submitting:
            return
        try:
            await self.finish("Timed out")
        except Exception as error:
            await self._manager._report_failure(
                guild_id=self.thread.guild.id,
                action="expire inactive custom command workflow",
                error=error,
                thread_id=self.thread.id,
            )

    def dashboard_embed(self) -> discord.Embed:
        description = self.status
        if self.draft.pending_replacement is not None:
            description = (
                f"Send the replacement for response #{self.draft.pending_replacement + 1} in this public thread, "
                "or open View draft and use Edit to enter it privately."
            )
        return discord.Embed(title=self.draft.name, description=description)

    def render_embed(self) -> discord.Embed:
        response_count = len(self.draft.responses)
        total_weight = sum(response.weight for response in self.draft.responses)
        embed = self.dashboard_embed()
        lines: list[str] = []
        visible = self.visible_response_indices
        for index in visible:
            response = self.draft.responses[index]
            preview = response.content.replace("\n", " ↵ ")
            if len(preview) > DASHBOARD_PREVIEW_LENGTH:
                preview = preview[: DASHBOARD_PREVIEW_LENGTH - 3] + "..."
            probability = (
                f"{response.weight / total_weight:.1%}" if total_weight else "0%"
            )
            lines.append(
                f"#{index + 1} · weight {response.weight} · {probability}\n{preview}"
            )
        if response_count == 1:
            response_field_name = "Response"
        elif visible:
            response_field_name = (
                f"Responses {visible[0] + 1}-{visible[-1] + 1} of {response_count}"
            )
        else:
            response_field_name = "Responses"
        embed.add_field(
            name=response_field_name,
            value="\n\n".join(lines) or "No responses yet",
            inline=False,
        )
        if self.draft.cooldowns:
            embed.add_field(
                name="Cooldowns",
                value=", ".join(
                    f"{scope}: {seconds}s"
                    for scope, seconds in sorted(self.draft.cooldowns.items())
                ),
                inline=True,
            )
        access = self.draft.access
        if access.restricted or access.hide_preview:
            embed.add_field(
                name="Access", value=self._access_summary(access), inline=False,
            )
        signature = self._signature_label()
        if signature != "None":
            embed.add_field(name="Arguments", value=signature, inline=True)
        if self.validation_error is not None:
            embed.add_field(
                name="Error",
                value=self.validation_error[:1_024],
                inline=False,
            )
        return embed

    def _access_summary(self, access: AccessRules) -> str:
        guild = self.thread.guild
        lines = []
        if access.private_only:
            lines.append("Private channels only")
        lines.append("Hide preview: " + ("On" if access.hide_preview else "Off"))
        if access.user_ids:
            users = []
            for user_id in access.user_ids[:ACCESS_ITEMS_PER_KIND]:
                member = guild.get_member(user_id)
                users.append(
                    f"@{member.display_name}"[:ACCESS_NAME_LENGTH] if member else str(user_id)
                )
            if len(access.user_ids) > ACCESS_ITEMS_PER_KIND:
                users.append(f"+{len(access.user_ids) - ACCESS_ITEMS_PER_KIND} more")
            lines.append("Users: " + ", ".join(users))
        if access.role_ids:
            roles = []
            for role_id in access.role_ids[:ACCESS_ITEMS_PER_KIND]:
                role = guild.get_role(role_id)
                roles.append(f"@{role.name}"[:ACCESS_NAME_LENGTH] if role else str(role_id))
            if len(access.role_ids) > ACCESS_ITEMS_PER_KIND:
                roles.append(f"+{len(access.role_ids) - ACCESS_ITEMS_PER_KIND} more")
            lines.append("Roles: " + ", ".join(roles))
        if access.channel_ids:
            channels = []
            for channel_id in access.channel_ids[:ACCESS_ITEMS_PER_KIND]:
                channel = guild.get_channel_or_thread(channel_id)
                channels.append(
                    f"#{channel.name}"[:ACCESS_NAME_LENGTH] if channel else str(channel_id)
                )
            if len(access.channel_ids) > ACCESS_ITEMS_PER_KIND:
                channels.append(f"+{len(access.channel_ids) - ACCESS_ITEMS_PER_KIND} more")
            lines.append("Channels: " + ", ".join(channels))
        return "\n".join(lines)

    def _signature_label(self) -> str:
        if not self.draft.responses:
            return "None"
        try:
            signatures = tuple(
                argument_signature(response.content)
                for response in self.draft.responses
            )
        except ArgumentSignatureError as error:
            return str(error)
        if any(signature != signatures[0] for signature in signatures[1:]):
            return "Responses use different argument signatures"
        if not signatures[0]:
            return "None"
        return ", ".join(
            f"argument {index + 1}: {converter or 'text'}"
            for index, converter in enumerate(signatures[0])
        )

    async def handle_message(self, message: discord.Message) -> None:
        if (
            self.finished
            or self.submitting
            or message.author.id != self.opener_id
            or not self.thread.permissions_for(message.author).manage_messages
        ):
            return
        self.touch()
        pending_replacement = self.draft.pending_replacement
        try:
            outcome = self.draft.process_message(message.content)
        except WorkflowInputError as error:
            self.validation_error = str(error)
            await self.thread.send(
                str(error),
                allowed_mentions=discord.AllowedMentions.none(),
                delete_after=15,
            )
        else:
            self.validation_error = None
            if outcome == "added":
                self._show_response(len(self.draft.responses) - 1)
            elif outcome == "replacement requested":
                self._show_response(self.draft.pending_replacement or 0)
            elif outcome == "response replaced" and pending_replacement is not None:
                self._show_response(pending_replacement)
            elif outcome == "response removed":
                self.set_page(self.page)
        await self.update_dashboard()

    async def update_dashboard(self) -> None:
        if self.dashboard is not None:
            await self.dashboard.edit(embed=self.dashboard_embed(), view=self.public_view)
        preview = self.preview_interaction
        if preview is not None and not preview.is_expired():
            self.view.refresh()
            try:
                await preview.edit_original_response(embed=self.render_embed(), view=self.view)
            except discord.NotFound:
                self.preview_interaction = None
            except Exception:
                self.preview_interaction = None
                raise

    async def save(self, interaction: discord.Interaction) -> None:
        if self.finished or self.submitting:
            return
        self.submitting = True
        try:
            await self._submit(interaction)
        finally:
            self.submitting = False
            if not self.finished:
                self.touch()

    async def _submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        subject = f"custom command `{self.draft.name}`"
        try:
            async with record_editor_save(
                self._manager.support, self.thread, self.opener_id, subject,
                before=self.draft.original, after=self.draft.edit_record(),
            ) as receipt:
                saved = await self._write_draft()
        except StaleRevision:
            self.validation_error = (
                "This command changed after you opened this session, start a new edit session"
            )
            await interaction.followup.send(self.validation_error, ephemeral=True)
            await self.update_dashboard()
            return
        except (CatalogError, commands.UserFeedbackCheckFailure) as error:
            self.validation_error = str(error)
            await interaction.followup.send(self.validation_error, ephemeral=True)
            await self.update_dashboard()
            return
        self._close("Saved")
        retained = await complete_editor_save(
            self.thread, receipt, subject, self.opener_id, saved.revision
        )
        if retained:
            await self._archive(retained)

    async def _write_draft(self) -> CustomCommand:
        values = {
            "guild_id": self.thread.guild.id,
            "name": self.draft.name,
            "responses": tuple(self.draft.responses),
            "cooldowns": self.draft.cooldowns,
            "access": self.draft.access,
        }
        if self.draft.expected_revision is None:
            return await self._manager.catalog.create(
                **values, author_id=self.opener_id, author_name=self.opener_name,
            )
        return await self._manager.catalog.edit(
            **values, expected_revision=self.draft.expected_revision,
            editor_id=self.opener_id, editor_name=self.opener_name,
        )

    async def cancel(self, interaction: discord.Interaction) -> None:
        if self.finished or self.submitting:
            return
        self.submitting = True
        try:
            await interaction.response.defer()
            self._close("Cancelled")
            if not await delete_editor_thread(self.thread, "Custom command editor cancelled"):
                await self._archive("Cancelled, but the editor thread could not be deleted")
        finally:
            self.submitting = False
            if not self.finished:
                self.touch()

    def _close(self, status: str) -> None:
        self.finished = True
        self.thread_activity.stop()
        current_task = asyncio.current_task()
        if self._timeout_task is not None and self._timeout_task is not current_task:
            self._timeout_task.cancel()
        self._timeout_task = None
        self.status = status
        self.view.stop()
        self.public_view.stop()
        self._manager.remove(self.thread.id)

    async def finish(self, status: str) -> None:
        if not self.finished:
            self._close(status)
            await self._archive(status)

    async def _archive(self, status: str) -> None:
        if self.dashboard is not None:
            try:
                await self.dashboard.edit(
                    content=status,
                    embed=None,
                    view=None,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except Exception as error:
                await self._manager._report_failure(
                    guild_id=self.thread.guild.id,
                    action="update completed custom command workflow",
                    error=error,
                    thread_id=self.thread.id,
                    message_id=self.dashboard.id,
                )
        try:
            await self.thread.edit(archived=True, locked=True)
        except discord.HTTPException as error:
            await self._manager._report_failure(
                guild_id=self.thread.guild.id,
                action="archive completed custom command workflow",
                error=error,
                thread_id=self.thread.id,
            )

    async def report_interaction_error(
        self,
        interaction: discord.Interaction,
        error: BaseException,
    ) -> None:
        await self._manager.report_interaction_error(
            interaction,
            "process workflow control",
            error,
        )


class WorkflowManager:
    def __init__(
        self,
        catalog: CustomCommandCatalog,
        support: Any,
        *,
        available,
        logger: logging.Logger,
        session_timeout_seconds: float = SESSION_TIMEOUT_SECONDS,
    ):
        self.catalog = catalog
        self.available = available
        self.support = support
        self._operational_errors = support.operational_errors
        self.logger = logger
        self.session_timeout_seconds = session_timeout_seconds
        self._sessions: dict[int, WorkflowSession] = {}

    async def open(
        self,
        ctx: Any,
        draft: WorkflowDraft,
    ) -> WorkflowSession:
        async def report_cleanup_error(thread, error):
            await self._report_failure(
                guild_id=thread.guild.id,
                action="clean up failed custom command workflow",
                error=error,
                thread_id=thread.id,
            )

        async with open_editor_thread(
            ctx, "Custom command editor", report_cleanup_error=report_cleanup_error
        ) as thread:
            session = WorkflowSession(self, thread=thread, opener=ctx.author, draft=draft)
            session.dashboard = await thread.send(
                embed=session.dashboard_embed(),
                view=session.public_view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        self._sessions[thread.id] = session
        session.touch()
        return session

    async def on_message(self, message: discord.Message) -> bool:
        session = self._sessions.get(message.channel.id)
        if session is None or message.author.bot:
            return False
        try:
            await session.handle_message(message)
        except Exception as error:
            await self._report(message, "process workflow message", error)
        return True

    def remove(self, thread_id: int) -> None:
        self._sessions.pop(thread_id, None)

    async def close_all(self) -> None:
        for session in tuple(self._sessions.values()):
            try:
                await session.finish("Editor closed")
            except Exception as error:
                await self._report_failure(
                    guild_id=session.thread.guild.id,
                    action="close workflow during reload",
                    error=error,
                    thread_id=session.thread.id,
                )

    async def _report(
        self,
        message: discord.Message,
        action: str,
        error: BaseException,
    ) -> None:
        await self._report_failure(
            guild_id=message.guild.id,
            action=action,
            error=error,
            thread_id=message.channel.id,
            message_id=message.id,
        )

    async def report_interaction_error(
        self,
        interaction: discord.Interaction,
        action: str,
        error: BaseException,
    ) -> None:
        await self._report_failure(
            guild_id=interaction.guild_id,
            action=action,
            error=error,
            thread_id=getattr(interaction.channel, "id", None),
            message_id=getattr(interaction.message, "id", None),
        )
        try:
            if interaction.response.is_done():
                await interaction.followup.send(
                    "The workflow action failed and the error was logged",
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    "The workflow action failed and the error was logged",
                    ephemeral=True,
                )
        except Exception:
            self.logger.exception("Failed to send CustomCommands workflow error feedback")

    async def _report_failure(
        self,
        *,
        guild_id: int,
        action: str,
        error: BaseException,
        thread_id: int | None = None,
        message_id: int | None = None,
    ) -> None:
        try:
            await self._operational_errors.report(
                guild_id=guild_id,
                source="CustomCommands",
                action=action,
                error=error,
                thread_id=thread_id,
                message_id=message_id,
            )
        except Exception:
            self.logger.exception("Failed to report CustomCommands workflow error")
