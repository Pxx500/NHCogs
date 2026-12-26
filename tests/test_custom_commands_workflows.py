import asyncio
import importlib.util
import inspect
import json
import sys
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

import aiohttp

PACKAGE_PATH = Path(__file__).parents[1] / "NHCogs" / "custom_commands"


class EntitySelect:
    def __init__(
        self, *, placeholder=None, min_values=1, max_values=1,
        default_values=None, row=None, disabled=False, channel_types=None,
        required=True,
    ):
        self.placeholder = placeholder
        self.min_values = min_values
        self.max_values = max_values
        self.default_values = default_values or []
        self.row = row
        self.disabled = disabled
        self.channel_types = channel_types
        self.required = required
        self.values = []
        self.callback = None


class UserSelect(EntitySelect):
    pass


class RoleSelect(EntitySelect):
    pass


class ChannelSelect(EntitySelect):
    pass


class Label:
    def __init__(self, *, text, component, description=None):
        self.text = text
        self.component = component
        self.description = description


class RadioGroupOption:
    def __init__(self, *, label, value, default=False):
        self.label = label
        self.value = value
        self.default = default


class RadioGroup:
    def __init__(self, *, options, required=True):
        self.options = options
        self.required = required
        self.value = next((item.value for item in options if item.default), None)


def load_workflow_modules():
    package_name = "custom_commands_workflow_subject"
    package = types.ModuleType(package_name)
    package.__path__ = [str(PACKAGE_PATH)]
    sys.modules[package_name] = package
    discord = types.ModuleType("discord")

    class View:
        def __init__(self, *, timeout=None):
            self.timeout = timeout
            self.children = []

        def add_item(self, item):
            self.children.append(item)

        def clear_items(self):
            self.children.clear()

        def stop(self):
            return None

    class Button:
        def __init__(self, *, label, style, row=None):
            self.label = label
            self.style = style
            self.row = row
            self.disabled = False
            self.callback = None

    class Select:
        def __init__(self, *, placeholder, options, row=None):
            self.placeholder = placeholder
            self.options = options
            self.row = row
            self.values = []
            self.disabled = False
            self.callback = None

    class SelectOption:
        def __init__(self, *, label, value, default=False):
            self.label = label
            self.value = value
            self.default = default

    class TextInput:
        def __init__(
            self,
            *,
            label,
            style=None,
            default=None,
            placeholder=None,
            required=True,
            max_length=None,
        ):
            self.label = label
            self.style = style
            self.default = default
            self.placeholder = placeholder
            self.required = required
            self.max_length = max_length
            self.value = default or ""

    class Modal:
        def __init__(self, *, title):
            self.title = title
            self.children = []

        def add_item(self, item):
            self.children.append(item)

    class Embed:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.fields = []

        def add_field(self, **kwargs):
            self.fields.append(kwargs)

    class File:
        def __init__(self, fp, *, filename):
            self.fp = fp
            self.filename = filename

    discord.ui = types.SimpleNamespace(
        View=View,
        Button=Button,
        Select=Select,
        UserSelect=UserSelect,
        RoleSelect=RoleSelect,
        ChannelSelect=ChannelSelect,
        RadioGroup=RadioGroup,
        Label=Label,
        TextInput=TextInput,
        Modal=Modal,
    )
    discord.SelectOption = SelectOption
    discord.RadioGroupOption = RadioGroupOption
    discord.Object = SimpleNamespace
    discord.ChannelType = types.SimpleNamespace(
        text=0, voice=2, news=5, stage_voice=13,
        public_thread=11, private_thread=12, news_thread=10,
    )
    discord.TextStyle = types.SimpleNamespace(paragraph=1, short=2)
    discord.ButtonStyle = types.SimpleNamespace(
        green=1,
        secondary=2,
        primary=3,
        danger=4,
    )
    discord.AllowedMentions = types.SimpleNamespace(none=lambda: None)
    discord.DiscordException = type("DiscordException", (Exception,), {})
    discord.HTTPException = type("HTTPException", (discord.DiscordException,), {})
    discord.NotFound = type("NotFound", (discord.HTTPException,), {})
    discord.Interaction = object
    discord.Thread = object
    discord.Member = object
    discord.Message = object
    discord.Embed = Embed
    discord.File = File
    commands = types.ModuleType("redbot.core.commands")
    commands.Parameter = inspect.Parameter
    commands.UserFeedbackCheckFailure = type(
        "UserFeedbackCheckFailure",
        (Exception,),
        {},
    )
    core = types.ModuleType("redbot.core")
    core.commands = commands
    temporary = {
        "discord": discord,
        "redbot": types.ModuleType("redbot"),
        "redbot.core": core,
        "redbot.core.commands": commands,
    }
    catalog, workflows = load_workflow_subjects(package_name, temporary)
    return catalog, workflows, commands


def load_workflow_subjects(package_name, temporary):
    editor_threads_name = "NHCogs.editor_threads"
    editor_threads_spec = importlib.util.spec_from_file_location(
        editor_threads_name, PACKAGE_PATH.parent / "editor_threads.py",
    )
    assert editor_threads_spec is not None
    assert editor_threads_spec.loader is not None
    editor_threads = importlib.util.module_from_spec(editor_threads_spec)
    temporary[editor_threads_name] = editor_threads
    previous = {name: sys.modules.get(name) for name in temporary}
    sys.modules.update(temporary)
    try:
        editor_threads_spec.loader.exec_module(editor_threads)
        for module_name in ("arguments", "catalog", "workflows"):
            qualified_name = f"{package_name}.{module_name}"
            spec = importlib.util.spec_from_file_location(
                qualified_name,
                PACKAGE_PATH / f"{module_name}.py",
            )
            assert spec is not None
            assert spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            sys.modules[qualified_name] = module
            spec.loader.exec_module(module)
    finally:
        for name, old_module in previous.items():
            if old_module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old_module
    return (
        sys.modules[f"{package_name}.catalog"],
        sys.modules[f"{package_name}.workflows"],
    )


catalog, workflows, workflow_commands = load_workflow_modules()


class WorkflowDraftTests(unittest.TestCase):
    def test_weight_range_feedback_uses_concise_copy(self):
        draft = workflows.WorkflowDraft(
            "hello",
            responses=[catalog.ResponseDraft("response")],
        )

        with self.assertRaisesRegex(
            workflows.WorkflowInputError,
            "Weight must be between 1 and 1000",
        ):
            draft.set_weight(0, 0)

    def test_component_operations_share_one_draft_and_preserve_whitespace(self):
        draft = workflows.WorkflowDraft(
            "hello",
            responses=[catalog.ResponseDraft("first", 25, "first-id")],
        )

        added = draft.add_response("  second   response  \n")
        draft.set_weight(added, 250)
        draft.replace_response(added, "  replacement  \n")
        moved = draft.move_response(added, 0)
        removed = draft.remove_response(1)

        self.assertEqual(moved, 0)
        self.assertEqual(removed.response_id, "first-id")
        self.assertEqual(
            draft.responses,
            [catalog.ResponseDraft("  replacement  \n", 250)],
        )

    def test_messages_and_controls_update_one_ordered_draft(self):
        draft = workflows.WorkflowDraft("hello")

        self.assertEqual(draft.process_message("first response"), "added")
        self.assertEqual(draft.process_message("second response"), "added")
        self.assertEqual(draft.process_message("weight 2 250"), "weight updated")
        self.assertEqual(draft.process_message("replace 1"), "replacement requested")
        self.assertEqual(draft.process_message("replacement"), "response replaced")
        self.assertEqual(draft.process_message("remove 2"), "response removed")

        self.assertEqual(
            draft.responses,
            [catalog.ResponseDraft("replacement", 100)],
        )

    def test_private_edits_and_reordering_respect_a_pending_text_replacement(self):
        draft = workflows.WorkflowDraft("hello")
        for value in ("one", "two", "three"):
            draft.add_response(value)
        draft.process_message("replace 2")
        draft.remove_response(0)
        self.assertEqual(draft.pending_replacement, 0)
        draft.move_response(0, 1)
        self.assertEqual(draft.pending_replacement, 1)
        draft.replace_response(1, "private edit")
        self.assertEqual(draft.process_message("move 2 1"), "response moved")
        self.assertEqual([r.content for r in draft.responses], ["private edit", "three"])
        draft.process_message("replace 1")
        draft.remove_response(0)
        self.assertIsNone(draft.pending_replacement)

    def test_move_reorders_responses_without_changing_identity_or_weight(self):
        first = catalog.ResponseDraft("first", 25, "first-id")
        second = catalog.ResponseDraft("second", 75, "second-id")
        third = catalog.ResponseDraft("third", 100, "third-id")
        draft = workflows.WorkflowDraft(
            "hello",
            responses=[first, second, third],
        )

        self.assertEqual(draft.process_message("move 3 1"), "response moved")

        self.assertEqual(draft.responses, [third, first, second])


def editor_log_support():
    channel = SimpleNamespace(id=20, guild=SimpleNamespace(id=100, filesize_limit=10_485_760), send=mock.AsyncMock())
    bot = SimpleNamespace(get_guild=mock.Mock(return_value=channel.guild))
    return SimpleNamespace(bot=bot, require_private_log_channel=mock.AsyncMock(return_value=channel))


class WorkflowSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_editor_stops_before_uploading_a_copy_when_the_log_becomes_public(self):
        support = editor_log_support()
        channel = support.require_private_log_channel.return_value
        thread = SimpleNamespace(id=10, guild=channel.guild)

        async def change_visibility(*args, **kwargs):
            support.require_private_log_channel.side_effect = workflows.commands.UserFeedbackCheckFailure("public")
            return channel.send.return_value

        channel.send.side_effect = change_visibility
        with self.assertRaises(workflows.commands.UserFeedbackCheckFailure):
            async with workflows.record_editor_save(support, thread, 42, "command", before=None, after={"name": "new"}):
                self.fail("An incomplete private log must prevent the save")
        channel.send.assert_awaited_once()

    def test_invalid_argument_indices_fit_in_the_thread_dashboard(self):
        first = 10 ** 128
        content = f"{{{first}}} {{{first + 9}}}"
        session = workflows.WorkflowSession(
            SimpleNamespace(bot=SimpleNamespace()), thread=SimpleNamespace(id=10), opener=SimpleNamespace(id=200),
            draft=workflows.WorkflowDraft("example", responses=[catalog.ResponseDraft(content)]),
        )
        fields = {field["name"]: field["value"] for field in session.render_embed().fields}
        self.assertIn("Arguments must be sequential", fields["Arguments"])
        self.assertLessEqual(len(fields["Arguments"]), 1024)

    def test_thread_dashboard_shows_responses_and_keeps_access_lists_in_the_form(self):
        ids = tuple(1_000_000_000_000_000_000 + value for value in range(25))
        session = workflows.WorkflowSession(
            SimpleNamespace(bot=SimpleNamespace(), session_timeout_seconds=30 * 60),
            thread=SimpleNamespace(
                id=10, guild=SimpleNamespace(get_member=lambda _: None),
            ),
            opener=SimpleNamespace(id=200),
            draft=workflows.WorkflowDraft(
                "limited", responses=[catalog.ResponseDraft("response")],
                access=catalog.AccessRules(
                    user_ids=ids, private_only=True, hide_preview=True,
                ),
            ),
        )
        fields = session.render_embed().fields
        self.assertIn("response", str(fields))
        self.assertNotIn("Access", [field["name"] for field in fields])
        self.assertEqual([user.id for user in workflows.AccessModal(session).users.default_values], list(ids))

    async def test_access_control_is_configured_and_saved_with_command(self):
        stored = SimpleNamespace(create=mock.AsyncMock())
        manager = SimpleNamespace(
            bot=SimpleNamespace(),
            catalog=stored, session_timeout_seconds=30 * 60,
            remove=mock.Mock(), support=editor_log_support(),
        )
        guild = SimpleNamespace(
            id=100, filesize_limit=10_485_760,
            get_member=lambda user_id: SimpleNamespace(display_name="User") if user_id == 200 else None,
            get_role=lambda role_id: SimpleNamespace(name="Role") if role_id == 300 else None,
            get_channel_or_thread=lambda channel_id: SimpleNamespace(name="channel")
            if channel_id == 400 else None,
        )
        thread = SimpleNamespace(id=10, guild=guild, delete=mock.AsyncMock(), send=mock.AsyncMock(), edit=mock.AsyncMock())
        session = workflows.WorkflowSession(
            manager, thread=thread, opener=SimpleNamespace(id=200),
            draft=workflows.WorkflowDraft(
                "hello", responses=[catalog.ResponseDraft("response")],
            ),
        )
        session.dashboard = SimpleNamespace(edit=mock.AsyncMock(), id=20)
        access_button = next(
            item for item in session.view.children if getattr(item, "label", None) == "Access"
        )
        open_interaction = SimpleNamespace(
            response=SimpleNamespace(send_modal=mock.AsyncMock()),
        )
        await access_button.callback(open_interaction)
        modal = open_interaction.response.send_modal.await_args.args[0]
        self.assertEqual(
            [type(item.component).__name__ for item in modal.children],
            ["UserSelect", "RoleSelect", "ChannelSelect", "RadioGroup", "RadioGroup"],
        )
        self.assertEqual(modal.users.max_values, 25)
        self.assertEqual(modal.channels.max_values, 25)
        self.assertIn(workflows.discord.ChannelType.voice, modal.channels.channel_types)
        self.assertIn(workflows.discord.ChannelType.stage_voice, modal.channels.channel_types)
        self.assertEqual([option.value for option in modal.private.options if option.default], ["off"])
        self.assertEqual([option.value for option in modal.hide.options if option.default], ["off"])
        modal.users.values = [SimpleNamespace(id=200), SimpleNamespace(id=201)]
        modal.roles.values = [SimpleNamespace(id=300)]
        modal.channels.values = [SimpleNamespace(id=400), SimpleNamespace(id=401)]
        modal.private.value = "on"
        modal.hide.value = "on"
        await modal.on_submit(SimpleNamespace(response=SimpleNamespace(defer=mock.AsyncMock())))
        self.assertEqual(session.draft.access, catalog.AccessRules(
            user_ids=(200, 201), role_ids=(300,), channel_ids=(400, 401),
            private_only=True, hide_preview=True,
        ))
        self.assertEqual(
            [item.id for item in workflows.AccessModal(session).users.default_values],
            [200, 201],
        )
        reopened = workflows.AccessModal(session)
        self.assertEqual([item.id for item in reopened.channels.default_values], [400, 401])
        self.assertEqual([option.value for option in reopened.private.options if option.default], ["on"])
        self.assertEqual([option.value for option in reopened.hide.options if option.default], ["on"])
        await session.save(SimpleNamespace(
            response=SimpleNamespace(defer=mock.AsyncMock()),
            followup=SimpleNamespace(send=mock.AsyncMock()),
        ))
        self.assertEqual(stored.create.await_args.kwargs["access"], session.draft.access)

        reopened.users.values = []
        reopened.roles.values = []
        reopened.channels.values = []
        reopened.private.value = "off"
        reopened.hide.value = "off"
        late_submission = SimpleNamespace(
            user=SimpleNamespace(id=200),
            permissions=SimpleNamespace(manage_messages=True),
            response=SimpleNamespace(send_message=mock.AsyncMock()),
        )
        self.assertFalse(await reopened.interaction_check(late_submission))
        late_submission.response.send_message.assert_awaited_once()
        self.assertEqual(stored.create.await_args.kwargs["access"], session.draft.access)

    async def test_add_modal_preserves_content_and_refreshes_the_dashboard(self):
        manager = SimpleNamespace(
            bot=SimpleNamespace(),
            catalog=SimpleNamespace(),
            session_timeout_seconds=workflows.SESSION_TIMEOUT_SECONDS,
            remove=mock.Mock(),
            logger=mock.Mock(),
        )
        session = workflows.WorkflowSession(
            manager,
            thread=SimpleNamespace(id=10),
            opener=SimpleNamespace(id=200, __str__=lambda self: "Moderator"),
            draft=workflows.WorkflowDraft("new"),
        )
        session.dashboard = SimpleNamespace(edit=mock.AsyncMock())
        open_interaction = SimpleNamespace(
            response=SimpleNamespace(send_modal=mock.AsyncMock())
        )
        add = next(item for item in session.view.children if item.label == "Add")

        await add.callback(open_interaction)

        modal = open_interaction.response.send_modal.await_args.args[0]
        modal.content.value = "  exact   response  \n"
        submit = SimpleNamespace(response=SimpleNamespace(defer=mock.AsyncMock()))
        await modal.on_submit(submit)

        self.assertEqual(
            session.draft.responses,
            [catalog.ResponseDraft("  exact   response  \n")],
        )
        self.assertEqual(session.selected_index, 0)
        session.dashboard.edit.assert_awaited_once()

    async def test_weight_move_and_confirmed_delete_use_the_selected_response(self):
        manager = SimpleNamespace(
            bot=SimpleNamespace(),
            catalog=SimpleNamespace(),
            session_timeout_seconds=workflows.SESSION_TIMEOUT_SECONDS,
            remove=mock.Mock(),
            logger=mock.Mock(),
        )
        session = workflows.WorkflowSession(
            manager,
            thread=SimpleNamespace(id=10),
            opener=SimpleNamespace(id=200, __str__=lambda self: "Moderator"),
            draft=workflows.WorkflowDraft(
                "edit",
                responses=[
                    catalog.ResponseDraft("first"),
                    catalog.ResponseDraft("second"),
                    catalog.ResponseDraft("third"),
                ],
            ),
        )
        session.dashboard = SimpleNamespace(edit=mock.AsyncMock())
        session.select_response(0)
        session.view.refresh()

        weight = next(
            item
            for item in session.view.children
            if getattr(item, "label", None) == "Weight"
        )
        open_weight = SimpleNamespace(
            response=SimpleNamespace(send_modal=mock.AsyncMock())
        )
        await weight.callback(open_weight)
        weight_modal = open_weight.response.send_modal.await_args.args[0]
        weight_modal.value.value = "250"
        await weight_modal.on_submit(
            SimpleNamespace(response=SimpleNamespace(defer=mock.AsyncMock()))
        )
        self.assertEqual(session.draft.responses[0].weight, 250)

        move = next(
            item
            for item in session.view.children
            if getattr(item, "label", None) == "Move"
        )
        open_move = SimpleNamespace(response=SimpleNamespace(send_modal=mock.AsyncMock()))
        await move.callback(open_move)
        move_modal = open_move.response.send_modal.await_args.args[0]
        move_modal.value.value = "3"
        await move_modal.on_submit(
            SimpleNamespace(response=SimpleNamespace(defer=mock.AsyncMock()))
        )
        self.assertEqual(session.selected_index, 2)
        self.assertEqual(
            [response.content for response in session.draft.responses],
            ["second", "third", "first"],
        )

        delete_interaction = SimpleNamespace(
            response=SimpleNamespace(edit_message=mock.AsyncMock())
        )
        delete = next(
            item
            for item in session.view.children
            if getattr(item, "label", None) == "Delete"
        )
        await delete.callback(delete_interaction)
        self.assertEqual(len(session.draft.responses), 3)
        self.assertNotIn(
            "Error",
            {field["name"] for field in session.render_embed().fields},
        )
        confirm = next(
            item
            for item in session.view.children
            if getattr(item, "label", None) == "Confirm delete"
        )
        await confirm.callback(delete_interaction)
        self.assertEqual(
            [response.content for response in session.draft.responses],
            ["second", "third"],
        )

    async def test_view_exact_sends_selected_whitespace_in_a_private_code_block(self):
        manager = SimpleNamespace(
            bot=SimpleNamespace(),
            catalog=SimpleNamespace(),
            session_timeout_seconds=workflows.SESSION_TIMEOUT_SECONDS,
            remove=mock.Mock(),
            logger=mock.Mock(),
        )
        content = "  left   right\ntrailing  "
        session = workflows.WorkflowSession(
            manager,
            thread=SimpleNamespace(id=10),
            opener=SimpleNamespace(id=200, __str__=lambda self: "Moderator"),
            draft=workflows.WorkflowDraft(
                "edit",
                responses=[catalog.ResponseDraft(content)],
            ),
        )
        session.select_response(0)
        session.view.refresh()
        exact = next(
            item
            for item in session.view.children
            if getattr(item, "label", None) == "View exact"
        )
        interaction = SimpleNamespace(
            response=SimpleNamespace(send_message=mock.AsyncMock())
        )

        await exact.callback(interaction)

        sent = interaction.response.send_message.await_args.kwargs
        self.assertTrue(sent["ephemeral"])
        self.assertEqual(sent["embed"].kwargs["description"], f"```\n{content}\n```")

    async def test_view_exact_attaches_code_fence_content_without_rewriting_it(self):
        manager = SimpleNamespace(
            bot=SimpleNamespace(),
            catalog=SimpleNamespace(),
            session_timeout_seconds=workflows.SESSION_TIMEOUT_SECONDS,
            remove=mock.Mock(),
            logger=mock.Mock(),
        )
        content = "  before\n```py\nprint('exact')\n```\nafter  "
        session = workflows.WorkflowSession(
            manager,
            thread=SimpleNamespace(id=10),
            opener=SimpleNamespace(id=200, __str__=lambda self: "Moderator"),
            draft=workflows.WorkflowDraft(
                "edit",
                responses=[catalog.ResponseDraft(content)],
            ),
        )
        session.select_response(0)
        interaction = SimpleNamespace(
            response=SimpleNamespace(send_message=mock.AsyncMock())
        )

        await session.send_exact_response(interaction)

        sent = interaction.response.send_message.await_args.kwargs
        self.assertTrue(sent["ephemeral"])
        self.assertEqual(sent["file"].filename, "edit-response-1.txt")
        self.assertEqual(sent["file"].fp.getvalue(), content.encode("utf-8"))

    async def test_view_exposes_paged_response_controls_and_selection(self):
        manager = SimpleNamespace(
            bot=SimpleNamespace(),
            catalog=SimpleNamespace(),
            session_timeout_seconds=workflows.SESSION_TIMEOUT_SECONDS,
            remove=mock.Mock(),
            logger=mock.Mock(),
        )
        session = workflows.WorkflowSession(
            manager,
            thread=SimpleNamespace(id=10),
            opener=SimpleNamespace(id=200, __str__=lambda self: "Moderator"),
            draft=workflows.WorkflowDraft(
                "large",
                responses=[
                    catalog.ResponseDraft(f"response {index}")
                    for index in range(7)
                ],
            ),
        )
        interaction = SimpleNamespace(
            response=SimpleNamespace(edit_message=mock.AsyncMock())
        )

        select = session.view.children[0]
        buttons = {item.label: item for item in session.view.children[1:]}
        self.assertEqual([option.label for option in select.options], ["#1", "#2", "#3", "#4", "#5"])
        self.assertEqual({item.row for item in session.view.children}, {0, 1, 2, 3})
        self.assertEqual(
            set(buttons),
            {
                "Previous",
                "Next",
                "Add",
                "Edit",
                "Delete",
                "Weight",
                "Move",
                "View exact",
                "Save",
                "Cancel",
                "Access",
            },
        )
        for label in ("Edit", "Delete", "Weight", "Move", "View exact"):
            self.assertTrue(buttons[label].disabled)

        session.dashboard = SimpleNamespace(edit=mock.AsyncMock())
        await session.update_dashboard()
        dashboard = session.dashboard.edit.await_args.kwargs
        self.assertIs(dashboard["view"], session.view)
        self.assertIn("response 0", str(dashboard["embed"].fields))
        select = dashboard["view"].children[0]
        select.values = ["1"]
        await select.callback(interaction)
        self.assertEqual(session.selected_index, 1)

        await buttons["Next"].callback(interaction)
        self.assertEqual(session.page, 1)
        self.assertIsNone(session.selected_index)
        refreshed_select = session.view.children[0]
        self.assertEqual(
            [option.label for option in refreshed_select.options],
            ["#6", "#7"],
        )

    async def test_failed_edit_keeps_the_published_controls_available_to_refresh(self):
        manager = SimpleNamespace(bot=SimpleNamespace(), available=mock.AsyncMock(return_value=True), session_timeout_seconds=1800)
        session = workflows.WorkflowSession(
            manager, thread=SimpleNamespace(id=10), opener=SimpleNamespace(id=200),
            draft=workflows.WorkflowDraft("hello", responses=[catalog.ResponseDraft("first")]),
        )
        self.addCleanup(lambda: session._timeout_task.cancel() if session._timeout_task else None)
        session.dashboard = SimpleNamespace(edit=mock.AsyncMock(side_effect=RuntimeError("edit failed")))
        published = session.view
        cancel = next(item for item in published.children if getattr(item, "label", None) == "Cancel")
        session.add_response("second")
        with self.assertRaisesRegex(RuntimeError, "edit failed"):
            await session.update_dashboard()
        self.assertIn(cancel, published.children)
        click = SimpleNamespace(user=SimpleNamespace(id=200), permissions=SimpleNamespace(manage_messages=True),
                                response=SimpleNamespace(edit_message=mock.AsyncMock()))
        self.assertFalse(await published.interaction_check(click))
        self.assertIn("second", str(click.response.edit_message.await_args.kwargs["embed"].fields))
        self.assertTrue(await session.view.interaction_check(click))

    async def test_open_response_forms_reject_a_changed_selection(self):
        manager = SimpleNamespace(bot=SimpleNamespace(), available=mock.AsyncMock(return_value=True), session_timeout_seconds=1800)
        session = workflows.WorkflowSession(
            manager, thread=SimpleNamespace(id=10), opener=SimpleNamespace(id=200),
            draft=workflows.WorkflowDraft("hello", responses=[catalog.ResponseDraft("first")]),
        )
        self.addCleanup(session.thread_activity.stop)
        self.addCleanup(lambda: session._timeout_task.cancel() if session._timeout_task else None)
        session.select_response(0)
        forms = (
            workflows.ResponseModal(session, editing=True), workflows.NumberModal(session, action="weight"),
            workflows.NumberModal(session, action="move"),
        )
        submit = SimpleNamespace(user=SimpleNamespace(id=200), permissions=SimpleNamespace(manage_messages=True),
                                 response=SimpleNamespace(send_message=mock.AsyncMock()))
        self.assertTrue(await forms[0].interaction_check(submit))
        session.add_response("second")
        for form in forms:
            self.assertFalse(await form.interaction_check(submit))
        session.select_response(0)
        session.replace_selected("updated elsewhere")
        self.assertFalse(await forms[0].interaction_check(submit))

    async def test_page_navigation_clears_pending_delete_confirmation(self):
        manager = SimpleNamespace(
            bot=SimpleNamespace(),
            catalog=SimpleNamespace(),
            session_timeout_seconds=workflows.SESSION_TIMEOUT_SECONDS,
            remove=mock.Mock(),
            logger=mock.Mock(),
        )
        session = workflows.WorkflowSession(
            manager,
            thread=SimpleNamespace(id=10),
            opener=SimpleNamespace(id=200, __str__=lambda self: "Moderator"),
            draft=workflows.WorkflowDraft(
                "large",
                responses=[
                    catalog.ResponseDraft(f"response {index}") for index in range(6)
                ],
            ),
        )
        session.dashboard = SimpleNamespace(edit=mock.AsyncMock())
        session.select_response(0)
        session.view.refresh()
        interaction = SimpleNamespace(
            response=SimpleNamespace(edit_message=mock.AsyncMock())
        )

        delete = next(
            item
            for item in session.view.children
            if getattr(item, "label", None) == "Delete"
        )
        await delete.callback(interaction)
        next_button = next(
            item
            for item in session.view.children
            if getattr(item, "label", None) == "Next"
        )
        await next_button.callback(interaction)

        self.assertIsNone(session.delete_confirmation_index)
        self.assertNotIn("Error", {field["name"] for field in session.render_embed().fields})
    def test_dashboard_renders_only_the_current_five_response_page(self):
        manager = SimpleNamespace(
            bot=SimpleNamespace(),
            catalog=SimpleNamespace(),
            session_timeout_seconds=workflows.SESSION_TIMEOUT_SECONDS,
            remove=mock.Mock(),
            logger=mock.Mock(),
        )
        responses = [
            catalog.ResponseDraft(
                f"response {index}\nsecond   line",
                100,
            )
            for index in range(12)
        ]
        session = workflows.WorkflowSession(
            manager,
            thread=SimpleNamespace(id=10),
            opener=SimpleNamespace(id=200, __str__=lambda self: "Moderator"),
            draft=workflows.WorkflowDraft("large", responses=responses),
        )
        session.set_page(1)

        embed = session.render_embed()

        self.assertEqual(embed.kwargs["title"], "large")
        self.assertEqual(embed.kwargs["description"], "Editing")
        response_field = next(
            field for field in embed.fields if field["name"].startswith("Responses")
        )
        self.assertEqual(response_field["name"], "Responses 6-10 of 12")
        self.assertIn("#6 · weight 100 · 8.3%", response_field["value"])
        self.assertIn("#10 · weight 100 · 8.3%", response_field["value"])
        self.assertIn("response 5 ↵ second   line", response_field["value"])
        self.assertNotIn("response 4 ", response_field["value"])
        self.assertNotIn("response 10 ", response_field["value"])
        self.assertEqual(
            {field["name"] for field in embed.fields},
            {"Responses 6-10 of 12"},
        )

    def test_dashboard_uses_a_singular_response_heading(self):
        manager = SimpleNamespace(
            bot=SimpleNamespace(),
            catalog=SimpleNamespace(),
            session_timeout_seconds=workflows.SESSION_TIMEOUT_SECONDS,
            remove=mock.Mock(),
            logger=mock.Mock(),
        )
        session = workflows.WorkflowSession(
            manager,
            thread=SimpleNamespace(id=10),
            opener=SimpleNamespace(id=200),
            draft=workflows.WorkflowDraft(
                "single",
                responses=[catalog.ResponseDraft("only response")],
            ),
        )

        embed = session.render_embed()

        self.assertEqual(embed.fields[0]["name"], "Response")

    def test_dashboard_keeps_configured_cooldowns_and_arguments(self):
        manager = SimpleNamespace(
            bot=SimpleNamespace(),
            catalog=SimpleNamespace(),
            session_timeout_seconds=workflows.SESSION_TIMEOUT_SECONDS,
            remove=mock.Mock(),
            logger=mock.Mock(),
        )
        session = workflows.WorkflowSession(
            manager,
            thread=SimpleNamespace(id=10),
            opener=SimpleNamespace(id=200),
            draft=workflows.WorkflowDraft(
                "configured",
                responses=[catalog.ResponseDraft("hello {1}")],
                cooldowns={"member": 10},
            ),
        )

        embed = session.render_embed()
        fields = {field["name"]: field["value"] for field in embed.fields}

        self.assertEqual(fields["Cooldowns"], "member: 10s")
        self.assertEqual(fields["Arguments"], "argument 1: text")

    def test_page_and_selection_follow_add_move_and_delete(self):
        manager = SimpleNamespace(
            bot=SimpleNamespace(),
            catalog=SimpleNamespace(),
            session_timeout_seconds=workflows.SESSION_TIMEOUT_SECONDS,
            remove=mock.Mock(),
            logger=mock.Mock(),
        )
        session = workflows.WorkflowSession(
            manager,
            thread=SimpleNamespace(id=10),
            opener=SimpleNamespace(id=200, __str__=lambda self: "Moderator"),
            draft=workflows.WorkflowDraft(
                "large",
                responses=[
                    catalog.ResponseDraft(f"response {index}")
                    for index in range(12)
                ],
            ),
        )

        self.assertEqual(session.visible_response_indices, tuple(range(5)))
        session.set_page(1)
        session.select_response(7)
        self.assertEqual(session.visible_response_indices, tuple(range(5, 10)))

        session.move_selected(11)
        self.assertEqual(session.selected_index, 11)
        self.assertEqual(session.page, 2)
        session.remove_selected()
        self.assertEqual(session.selected_index, 10)
        self.assertEqual(session.page, 2)
        added = session.add_response("  exact   spacing  ")
        self.assertEqual(added, 11)
        self.assertEqual(session.selected_index, 11)
        self.assertEqual(session.page, 2)
        self.assertEqual(session.draft.responses[11].content, "  exact   spacing  ")

    async def test_only_opener_messages_change_session_state(self):
        manager = SimpleNamespace(
            bot=SimpleNamespace(),
            catalog=SimpleNamespace(),
            session_timeout_seconds=workflows.SESSION_TIMEOUT_SECONDS,
            remove=mock.Mock(),
            logger=mock.Mock(),
        )
        thread = SimpleNamespace(
            id=10,
            guild=SimpleNamespace(id=100, filesize_limit=10_485_760),
            mention="#thread",
            permissions_for=mock.Mock(return_value=SimpleNamespace(manage_messages=True)),
            send=mock.AsyncMock(),
            edit=mock.AsyncMock(),
        )
        opener = SimpleNamespace(id=200, __str__=lambda self: "Moderator")
        session = workflows.WorkflowSession(
            manager,
            thread=thread,
            opener=opener,
            draft=workflows.WorkflowDraft("hello"),
        )

        await session.handle_message(
            SimpleNamespace(author=SimpleNamespace(id=300), content="ignored")
        )
        await session.handle_message(
            SimpleNamespace(author=SimpleNamespace(id=200), content="accepted")
        )
        await session.handle_message(SimpleNamespace(author=opener, content="replace 1"))
        self.assertIn("replacement for response #1", session.render_embed().kwargs["description"])
        thread.permissions_for.return_value.manage_messages = False
        await session.handle_message(
            SimpleNamespace(author=SimpleNamespace(id=200), content="permission revoked")
        )

        self.assertEqual(
            session.draft.responses,
            [catalog.ResponseDraft("accepted")],
        )
        self.assertEqual(session.selected_index, 0)
        self.assertEqual(session.page, 0)

    async def test_ordinary_message_addition_selects_the_new_response_page(self):
        manager = SimpleNamespace(
            bot=SimpleNamespace(),
            catalog=SimpleNamespace(),
            session_timeout_seconds=workflows.SESSION_TIMEOUT_SECONDS,
            remove=mock.Mock(),
            logger=mock.Mock(),
        )
        thread = SimpleNamespace(
            id=10,
            guild=SimpleNamespace(id=100, filesize_limit=10_485_760),
            mention="#thread",
            permissions_for=mock.Mock(return_value=SimpleNamespace(manage_messages=True)),
            send=mock.AsyncMock(),
            edit=mock.AsyncMock(),
        )
        session = workflows.WorkflowSession(
            manager,
            thread=thread,
            opener=SimpleNamespace(id=200),
            draft=workflows.WorkflowDraft(
                "hello",
                responses=[
                    catalog.ResponseDraft(f"response {index}") for index in range(5)
                ],
            ),
        )

        await session.handle_message(
            SimpleNamespace(author=SimpleNamespace(id=200), content="sixth response")
        )

        self.assertEqual(session.selected_index, 5)
        self.assertEqual(session.page, 1)
        self.assertEqual(session.draft.responses[5].content, "sixth response")

    async def test_save_uses_one_catalog_operation_and_closes_thread(self):
        stored = SimpleNamespace(revision=1)
        catalog_store = SimpleNamespace(create=mock.AsyncMock(return_value=stored))
        manager = SimpleNamespace(
            bot=SimpleNamespace(),
            catalog=catalog_store,
            session_timeout_seconds=workflows.SESSION_TIMEOUT_SECONDS,
            support=editor_log_support(),
            remove=mock.Mock(),
            logger=mock.Mock(),
        )
        thread = SimpleNamespace(
            id=10,
            guild=SimpleNamespace(id=100, filesize_limit=10_485_760),
            delete=mock.AsyncMock(), send=mock.AsyncMock(),
            edit=mock.AsyncMock(),
        )
        opener = SimpleNamespace(id=200)
        opener.__str__ = mock.Mock(return_value="Moderator")
        session = workflows.WorkflowSession(
            manager,
            thread=thread,
            opener=opener,
            draft=workflows.WorkflowDraft(
                "hello",
                responses=[catalog.ResponseDraft("response")],
            ),
        )
        interaction = SimpleNamespace(
            response=SimpleNamespace(defer=mock.AsyncMock()),
            followup=SimpleNamespace(send=mock.AsyncMock()),
        )

        channel = manager.support.require_private_log_channel.return_value
        evidence = {}

        async def deliver(_content, *, file, allowed_mentions):
            evidence.update(json.load(file.fp))
            catalog_store.create.assert_not_awaited()
            return channel.send.return_value

        channel.send.side_effect = deliver
        await session.save(interaction)

        catalog_store.create.assert_awaited_once()
        self.assertEqual(evidence["moderator_id"], 200)
        self.assertIsNone(evidence["before"])
        self.assertEqual(evidence["after"]["responses"][0]["content"], "response")
        self.assertIn("revision 1", channel.send.return_value.edit.await_args.kwargs["content"])
        manager.remove.assert_called_once_with(10)
        thread.delete.assert_awaited_once()
        self.assertTrue(session.finished)

    async def test_old_editor_cannot_replace_a_recreated_command(self):
        with TemporaryDirectory() as directory:
            store = catalog.CustomCommandCatalog(Path(directory) / "commands.sqlite")
            await store.initialize()
            values = {
                "guild_id": 100, "name": "hello", "author_id": 200, "author_name": "Moderator",
                "responses": (catalog.ResponseDraft("hello"),),
            }
            original = await store.create(**values)
            draft = workflows.WorkflowDraft.from_command(original)
            draft.remove_response(0)
            draft.add_response("edited")
            manager = SimpleNamespace(
                bot=SimpleNamespace(), catalog=store, support=editor_log_support(),
                session_timeout_seconds=60, remove=mock.Mock(),
            )
            thread = SimpleNamespace(
                id=10, guild=SimpleNamespace(id=100, filesize_limit=10_485_760),
                delete=mock.AsyncMock(), edit=mock.AsyncMock(),
            )
            session = workflows.WorkflowSession(
                manager, thread=thread, opener=SimpleNamespace(id=200), draft=draft,
            )
            self.addAsyncCleanup(session.finish, "Closed")
            await store.delete(expected=original)
            replacement = await store.create(**values, created_at=original.created_at)
            click = SimpleNamespace(
                client=manager.bot, response=SimpleNamespace(defer=mock.AsyncMock()),
                followup=SimpleNamespace(send=mock.AsyncMock()),
            )
            save = next(item for item in session.view.children if getattr(item, "label", None) == "Save")
            await save.callback(click)
            click.followup.send.assert_awaited_once_with(
                "This command changed after you opened this session, start a new edit session",
                ephemeral=True,
            )
            thread.delete.assert_not_awaited()
            self.assertEqual(await store.get(100, "hello"), replacement)

    async def test_edit_cannot_save_twice_or_cancel_while_the_write_is_pending(self):
        writing = asyncio.Event()
        release_write = asyncio.Event()

        async def edit(**_kwargs):
            writing.set()
            await release_write.wait()
            return SimpleNamespace(revision=3)

        manager = SimpleNamespace(
            bot=SimpleNamespace(),
            catalog=SimpleNamespace(edit=mock.AsyncMock(side_effect=edit)),
            session_timeout_seconds=60,
            support=editor_log_support(),
            remove=mock.Mock(),
        )
        thread = SimpleNamespace(
            id=10, guild=SimpleNamespace(id=100, filesize_limit=10_485_760), delete=mock.AsyncMock(), send=mock.AsyncMock(), edit=mock.AsyncMock(),
        )
        session = workflows.WorkflowSession(
            manager,
            thread=thread,
            opener=SimpleNamespace(id=200),
            draft=workflows.WorkflowDraft(
                "hello", responses=[catalog.ResponseDraft("new response")],
                expected=SimpleNamespace(revision=2),
            ),
        )
        controls = {item.label: item for item in session.view.children if hasattr(item, "label")}
        interaction = SimpleNamespace(response=SimpleNamespace(defer=mock.AsyncMock()))
        saving = asyncio.create_task(controls["Save"].callback(interaction))
        try:
            await asyncio.wait_for(writing.wait(), timeout=1)
            await asyncio.wait_for(controls["Save"].callback(interaction), timeout=1)
            await controls["Cancel"].callback(interaction)
            thread.edit.assert_not_awaited()
        finally:
            release_write.set()
            await saving

        manager.catalog.edit.assert_awaited_once()
        self.assertIs(manager.catalog.edit.await_args.kwargs["expected"], session.draft.expected)
        thread.delete.assert_awaited_once()

    async def test_post_commit_discord_failures_keep_a_closed_thread_and_one_catalog_write(self):
        for failure, error in (
            ("confirm", workflows.discord.HTTPException("denied")),
            ("delete", ConnectionResetError()),
            ("confirm", aiohttp.ServerDisconnectedError()),
            ("delete", asyncio.TimeoutError()),
        ):
            with self.subTest(failure=failure):
                manager = SimpleNamespace(
                    bot=SimpleNamespace(),
                    catalog=SimpleNamespace(create=mock.AsyncMock(return_value=SimpleNamespace(revision=1))),
                    support=editor_log_support(), remove=mock.Mock(), session_timeout_seconds=60,
                )
                thread = SimpleNamespace(
                    id=10, guild=SimpleNamespace(id=100, filesize_limit=10_485_760), edit=mock.AsyncMock(), delete=mock.AsyncMock(), send=mock.AsyncMock(),
                )
                receipt = manager.support.require_private_log_channel.return_value.send.return_value
                operation = thread.delete if failure == "delete" else receipt.edit
                operation.side_effect = error
                session = workflows.WorkflowSession(
                    manager, thread=thread, opener=SimpleNamespace(id=200),
                    draft=workflows.WorkflowDraft("hello", responses=[catalog.ResponseDraft("text")]),
                )
                session.dashboard = SimpleNamespace(edit=mock.AsyncMock())
                interaction = SimpleNamespace(response=SimpleNamespace(defer=mock.AsyncMock()))
                await session.save(interaction)
                await session.save(interaction)

                manager.catalog.create.assert_awaited_once()
                thread.edit.assert_awaited_once_with(archived=True, locked=True)
                if failure == "confirm":
                    thread.delete.assert_not_awaited()
                self.assertIn("Saved", session.dashboard.edit.await_args.kwargs["content"])

    async def test_missing_receipt_keeps_complete_multipart_evidence_in_the_private_log(self):
        manager = SimpleNamespace(
            bot=SimpleNamespace(),
            catalog=SimpleNamespace(edit=mock.AsyncMock(return_value=SimpleNamespace(revision=2))),
            support=editor_log_support(), remove=mock.Mock(), session_timeout_seconds=60,
        )
        thread = SimpleNamespace(
            id=10, guild=SimpleNamespace(id=100, filesize_limit=64), edit=mock.AsyncMock(),
            delete=mock.AsyncMock(), send=mock.AsyncMock(),
        )
        original = SimpleNamespace(
            name="hello", responses=[catalog.ResponseDraft("original")], revision=1,
            cooldowns={}, access=catalog.AccessRules(),
        )
        draft = workflows.WorkflowDraft.from_command(original)
        draft.replace_response(0, "replacement")
        session = workflows.WorkflowSession(manager, thread=thread, opener=SimpleNamespace(id=200), draft=draft)
        channel = manager.support.require_private_log_channel.return_value
        log_parts, recovery_parts = {}, {}

        def deliver(content, *, file, allowed_mentions):
            manager.catalog.edit.assert_not_awaited()
            data = file.fp.read()
            self.assertLessEqual(len(data), thread.guild.filesize_limit)
            parts = recovery_parts if content.startswith("Recovery copy") else log_parts
            parts[file.filename] = data
            return SimpleNamespace(edit=mock.AsyncMock(side_effect=workflows.discord.NotFound("removed")))

        channel.send.side_effect = deliver
        interaction = SimpleNamespace(response=SimpleNamespace(defer=mock.AsyncMock()))
        await session.save(interaction)
        await session.save(interaction)

        thread.send.assert_not_awaited()
        self.assertGreater(len(recovery_parts), 1)
        self.assertEqual(log_parts, recovery_parts)
        evidence = json.loads(b"".join(recovery_parts[name] for name in sorted(recovery_parts)))
        self.assertEqual(evidence["before"]["responses"][0]["content"], "original")
        self.assertEqual(evidence["after"]["responses"][0]["content"], "replacement")
        manager.catalog.edit.assert_awaited_once()
        thread.delete.assert_not_awaited()
        thread.edit.assert_awaited_once_with(archived=True, locked=True)

    async def test_disabling_the_cog_rejects_open_controls_and_modal_submissions(self):
        manager = SimpleNamespace(bot=SimpleNamespace(), available=mock.AsyncMock(return_value=False))
        session = workflows.WorkflowSession(
            manager, thread=SimpleNamespace(id=10), opener=SimpleNamespace(id=200),
            draft=workflows.WorkflowDraft("hello"),
        )
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=200), permissions=SimpleNamespace(manage_messages=True),
        )
        self.assertFalse(await session.view.interaction_check(interaction))
        self.assertFalse(await workflows.AccessModal(session).interaction_check(interaction))
        self.assertEqual(manager.available.await_count, 2)

    async def test_dashboard_send_failure_archives_thread_without_registering_session(self):
        reporter = SimpleNamespace(report=mock.AsyncMock())
        support = SimpleNamespace(operational_errors=reporter)
        manager = workflows.WorkflowManager(
            SimpleNamespace(),
            support,
            bot=SimpleNamespace(), available=mock.AsyncMock(return_value=True), logger=mock.Mock(),
        )
        thread = SimpleNamespace(
            id=10,
            guild=SimpleNamespace(id=100, filesize_limit=10_485_760),
            add_user=mock.AsyncMock(),
            send=mock.AsyncMock(side_effect=RuntimeError("send failed")),
            edit=mock.AsyncMock(),
        )
        ctx = SimpleNamespace(
            bot=SimpleNamespace(),
            author=SimpleNamespace(id=200),
            channel=SimpleNamespace(
                type=workflows.discord.ChannelType.text,
            ),
            message=SimpleNamespace(create_thread=mock.AsyncMock(return_value=thread)),
        )

        with self.assertRaisesRegex(RuntimeError, "send failed"):
            await manager.open(ctx, workflows.WorkflowDraft("hello"))

        self.assertEqual(manager._sessions, {})
        thread.edit.assert_awaited_once_with(archived=True, locked=True)

    async def test_open_rejects_channels_that_cannot_start_a_thread(self):
        manager = workflows.WorkflowManager(
            SimpleNamespace(),
            SimpleNamespace(operational_errors=SimpleNamespace(report=mock.AsyncMock())),
            bot=SimpleNamespace(), available=mock.AsyncMock(return_value=True), logger=mock.Mock(),
        )
        for channel_type in (
            workflows.discord.ChannelType.news,
            workflows.discord.ChannelType.public_thread,
            workflows.discord.ChannelType.news_thread,
            workflows.discord.ChannelType.voice,
        ):
            create_thread = mock.AsyncMock()
            ctx = SimpleNamespace(
                bot=SimpleNamespace(),
                channel=SimpleNamespace(type=channel_type, create_thread=create_thread),
                message=SimpleNamespace(create_thread=create_thread),
            )
            with self.assertRaises(workflow_commands.UserFeedbackCheckFailure) as caught:
                await manager.open(ctx, workflows.WorkflowDraft("hello"))
            self.assertEqual(str(caught.exception), "Open the editor in a server text channel")
            create_thread.assert_not_awaited()

    async def test_edit_opens_on_the_command_message_and_cancel_deletes_the_thread(self):
        manager = workflows.WorkflowManager(
            SimpleNamespace(),
            SimpleNamespace(operational_errors=SimpleNamespace(report=mock.AsyncMock())),
            bot=SimpleNamespace(), available=mock.AsyncMock(return_value=True), logger=mock.Mock(),
        )
        thread = SimpleNamespace(
            id=11,
            guild=SimpleNamespace(id=100, filesize_limit=10_485_760),
            delete=mock.AsyncMock(),
            add_user=mock.AsyncMock(),
            send=mock.AsyncMock(),
            edit=mock.AsyncMock(),
        )
        ctx = SimpleNamespace(
            bot=SimpleNamespace(),
            author=SimpleNamespace(id=200),
            channel=SimpleNamespace(
                type=workflows.discord.ChannelType.text,
                create_thread=mock.AsyncMock(return_value=thread),
            ),
            message=SimpleNamespace(create_thread=mock.AsyncMock(return_value=thread)),
            send=mock.AsyncMock(),
        )

        await manager.open(ctx, workflows.WorkflowDraft(
            "hello", responses=[catalog.ResponseDraft("stored response")],
            expected=SimpleNamespace(revision=2),
        ))
        self.addAsyncCleanup(manager.close_all)

        ctx.message.create_thread.assert_awaited_once_with(
            name="Custom command editor",
            auto_archive_duration=60,
        )
        ctx.channel.create_thread.assert_not_awaited()
        ctx.send.assert_not_awaited()
        thread.add_user.assert_not_awaited()
        self.assertEqual(thread.send.await_args.kwargs["embed"].kwargs["title"], "hello")

        dashboard = thread.send.await_args.kwargs
        self.assertIn("stored response", str(dashboard["embed"].fields))
        controls = {item.label: item for item in dashboard["view"].children if hasattr(item, "label")}
        self.assertIn("Edit", controls)
        self.assertNotIn("View draft", controls)
        cancel = controls["Cancel"]
        interaction = SimpleNamespace(response=SimpleNamespace(defer=mock.AsyncMock()))
        await cancel.callback(interaction)
        thread.delete.assert_awaited_once()
        thread.edit.assert_not_awaited()
        self.assertNotIn(thread.id, manager._sessions)

    async def test_activity_replaces_the_pending_inactivity_timeout(self):
        manager = SimpleNamespace(
            bot=SimpleNamespace(),
            session_timeout_seconds=60,
            remove=mock.Mock(),
            _report_failure=mock.AsyncMock(),
        )
        session = workflows.WorkflowSession(
            manager,
            thread=SimpleNamespace(
                id=10,
                guild=SimpleNamespace(id=100, filesize_limit=10_485_760),
                edit=mock.AsyncMock(),
            ),
            opener=SimpleNamespace(id=200),
            draft=workflows.WorkflowDraft("hello"),
        )

        session.touch()
        first_timeout = session._timeout_task
        session.touch()
        second_timeout = session._timeout_task
        await asyncio.sleep(0)

        self.assertIsNot(first_timeout, second_timeout)
        self.assertTrue(first_timeout.cancelled())
        await session.finish("Editor closed")
        await asyncio.sleep(0)
        self.assertTrue(second_timeout.done())

    async def test_finish_removes_controls_from_the_terminal_dashboard(self):
        manager = SimpleNamespace(
            bot=SimpleNamespace(),
            session_timeout_seconds=60,
            remove=mock.Mock(),
            _report_failure=mock.AsyncMock(),
        )
        thread = SimpleNamespace(
            id=10,
            guild=SimpleNamespace(id=100, filesize_limit=10_485_760),
            edit=mock.AsyncMock(),
        )
        session = workflows.WorkflowSession(
            manager,
            thread=thread,
            opener=SimpleNamespace(id=200),
            draft=workflows.WorkflowDraft(
                "hello",
                responses=[catalog.ResponseDraft("response")],
            ),
        )
        session.dashboard = SimpleNamespace(id=300, edit=mock.AsyncMock())

        await session.finish("Editor closed")

        edited = session.dashboard.edit.await_args.kwargs
        self.assertEqual(edited["content"], "Editor closed")
        self.assertIsNone(edited["embed"])
        self.assertIsNone(edited["view"])

    async def test_zero_inactivity_timeout_finishes_and_archives_session(self):
        manager = SimpleNamespace(
            bot=SimpleNamespace(),
            session_timeout_seconds=0,
            remove=mock.Mock(),
            _report_failure=mock.AsyncMock(),
        )
        thread = SimpleNamespace(
            id=10,
            guild=SimpleNamespace(id=100, filesize_limit=10_485_760),
            edit=mock.AsyncMock(),
        )
        session = workflows.WorkflowSession(
            manager,
            thread=thread,
            opener=SimpleNamespace(id=200),
            draft=workflows.WorkflowDraft("hello"),
        )

        session.touch()
        await asyncio.wait_for(session._timeout_task, 2)

        self.assertTrue(session.finished)
        self.assertEqual(session.status, "Timed out")
        thread.edit.assert_awaited_once_with(archived=True, locked=True)

    async def test_dashboard_edit_failure_is_reported_without_blocking_cleanup(self):
        manager = SimpleNamespace(
            bot=SimpleNamespace(),
            session_timeout_seconds=0,
            remove=mock.Mock(),
            _report_failure=mock.AsyncMock(),
        )
        thread = SimpleNamespace(
            id=10,
            guild=SimpleNamespace(id=100, filesize_limit=10_485_760),
            edit=mock.AsyncMock(),
        )
        session = workflows.WorkflowSession(
            manager,
            thread=thread,
            opener=SimpleNamespace(id=200),
            draft=workflows.WorkflowDraft("hello"),
        )
        failure = RuntimeError("dashboard edit failed")
        session.dashboard = SimpleNamespace(
            id=300,
            edit=mock.AsyncMock(side_effect=failure),
        )

        session.touch()
        await asyncio.wait_for(session._timeout_task, 2)

        self.assertTrue(session.finished)
        manager.remove.assert_called_once_with(10)
        thread.edit.assert_awaited_once_with(archived=True, locked=True)
        manager._report_failure.assert_awaited_once_with(
            guild_id=100,
            action="update completed custom command workflow",
            error=failure,
            thread_id=10,
            message_id=300,
        )


if __name__ == "__main__":
    unittest.main()
