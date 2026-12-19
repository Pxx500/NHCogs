from __future__ import annotations

import asyncio
import copy
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.storage_loader import load_shared_storage

PACKAGE_NAME = "nhmisc_bot_proxy_manager_test_package"
PACKAGE_PATH = Path(__file__).parents[1] / "NHCogs" / "nhmisc"


def _fake_discord() -> types.ModuleType:
    discord = types.ModuleType("discord")

    class View:
        def __init__(self, *, timeout=None):
            self.timeout = timeout
            self.children = []

        def add_item(self, item):
            self.children.append(item)

        def stop(self):
            return None

    class Button:
        def __init__(self, *, label, style, row=None, disabled=False):
            self.label = label
            self.style = style
            self.row = row
            self.disabled = disabled
            self.callback = None

    class Select:
        def __init__(self, *, placeholder, options, min_values=1, max_values=1, row=None):
            self.placeholder = placeholder
            self.options = options
            self.min_values = min_values
            self.max_values = max_values
            self.row = row
            self.callback = None

    class Modal:
        def __init__(self, *, title):
            self.title = title
            self.children = []

        def add_item(self, item):
            self.children.append(item)

    class TextInput:
        def __init__(self, **kwargs):
            self.value = kwargs.get("default") or ""

    class SelectOption:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class Embed:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class AllowedMentions:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        @classmethod
        def none(cls):
            return cls()

    class TextChannel:
        pass

    class Thread:
        pass

    discord.ui = SimpleNamespace(
        View=View,
        Button=Button,
        Select=Select,
        Modal=Modal,
        TextInput=TextInput,
    )
    discord.SelectOption = SelectOption
    discord.Embed = Embed
    discord.AllowedMentions = AllowedMentions
    discord.ButtonStyle = SimpleNamespace(secondary=1, primary=2, danger=3)
    discord.TextStyle = SimpleNamespace(paragraph=1)
    discord.Color = SimpleNamespace(blue=lambda: 1)
    discord.HTTPException = type("HTTPException", (Exception,), {})
    discord.NotFound = type("NotFound", (Exception,), {})
    discord.TextChannel = TextChannel
    discord.Thread = Thread
    discord.ForumChannel = type("ForumChannel", (), {})
    discord.MediaChannel = type("MediaChannel", (), {})
    discord.Guild = object
    discord.Member = object
    discord.Message = object
    discord.Interaction = object
    return discord


def _load_subject():
    load_shared_storage()
    package = types.ModuleType(PACKAGE_NAME)
    package.__path__ = [str(PACKAGE_PATH)]
    sys.modules[PACKAGE_NAME] = package
    discord = _fake_discord()
    previous = sys.modules.get("discord")
    sys.modules["discord"] = discord
    try:
        for name in (
            "bot_proxy_store",
            "bot_proxy",
            "bot_proxy_workflow",
            "bot_proxy_manager",
        ):
            qualified_name = f"{PACKAGE_NAME}.{name}"
            spec = importlib.util.spec_from_file_location(
                qualified_name,
                PACKAGE_PATH / f"{name}.py",
            )
            if spec is None or spec.loader is None:
                raise RuntimeError(f"Unable to load {name}")
            module = importlib.util.module_from_spec(spec)
            sys.modules[qualified_name] = module
            spec.loader.exec_module(module)
    finally:
        if previous is None:
            sys.modules.pop("discord", None)
        else:
            sys.modules["discord"] = previous
    return (
        discord,
        sys.modules[f"{PACKAGE_NAME}.bot_proxy_workflow"],
        sys.modules[f"{PACKAGE_NAME}.bot_proxy_manager"],
    )


discord, workflow, manager_module = _load_subject()


class _Workspace(discord.TextChannel):
    def __init__(self, launcher):
        self.id = 30
        self.mention = "<#30>"
        self._launcher = launcher
        self.send = mock.AsyncMock(return_value=launcher)

    def permissions_for(self, subject):
        if subject == "everyone":
            return SimpleNamespace(view_channel=False)
        return SimpleNamespace(
            view_channel=True,
            send_messages=True,
            create_public_threads=True,
            send_messages_in_threads=True,
            manage_threads=True,
            manage_messages=True,
            manage_webhooks=True,
        )


class BotProxyWorkflowManagerTests(unittest.IsolatedAsyncioTestCase):
    def _session(self, *, store=None, draft=None):
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(),
            store=store or SimpleNamespace(),
            moderation_log=mock.AsyncMock(),
            error_reporter=mock.AsyncMock(),
        )
        return workflow.BotProxyWorkflowSession(
            manager,
            active=manager_module.ActiveSession("session", 10, 20, 50),
            guild=SimpleNamespace(id=10),
            moderator=SimpleNamespace(id=20),
            launcher=SimpleNamespace(),
            thread=SimpleNamespace(id=50),
            dashboard=SimpleNamespace(id=60, edit=mock.AsyncMock()),
            draft=draft or manager_module.BotProxyDraft(),
        )

    def _interaction(self, *, value=None):
        response = SimpleNamespace(acknowledged=False)

        def acknowledge(*args, **kwargs):
            response.acknowledged = True

        response.defer = mock.AsyncMock(side_effect=acknowledge)
        response.send_message = mock.AsyncMock(side_effect=acknowledge)
        response.edit_message = mock.AsyncMock(side_effect=acknowledge)
        response.send_modal = mock.AsyncMock(side_effect=acknowledge)
        response.is_done = lambda: response.acknowledged
        return SimpleNamespace(
            data={"values": [value]},
            response=response,
            edit_original_response=mock.AsyncMock(),
        )

    async def test_input_buttons_acknowledge_before_deleting_previous_prompt(self):
        for label in ("Set destination", "Set content", "Upload avatar"):
            with self.subTest(label=label):
                session = self._session(draft=manager_module.BotProxyDraft(
                    identity=workflow.ProxyIdentity(
                        manager_module.IdentityType.CHARACTER, display_name="Guide",
                    ),
                ))
                interaction = self._interaction()
                acknowledged_at_cleanup = []

                async def delete_previous(interaction=interaction, observed=acknowledged_at_cleanup):
                    observed.append(interaction.response.is_done())

                previous = SimpleNamespace(delete_original_response=mock.AsyncMock(side_effect=delete_previous))
                await session.begin_input(workflow.InputMode.CONTENT, previous)
                view = workflow.IdentityPickerView(session, ()) if label == "Upload avatar" else session.view
                button = next(item for item in view.children if getattr(item, "label", None) == label)

                await button.callback(interaction)

                self.assertEqual(acknowledged_at_cleanup, [True], "cleanup delayed acknowledgement")
                previous.delete_original_response.assert_awaited_once()
                self.assertTrue(interaction.response.is_done())
                interaction.edit_original_response.assert_awaited_once()
                self.assertEqual(session.input_mode, {
                    "Set destination": workflow.InputMode.DESTINATION,
                    "Set content": workflow.InputMode.CONTENT,
                    "Upload avatar": workflow.InputMode.AVATAR,
                }[label])

    async def test_identity_picker_acknowledges_before_loading_and_refreshing(self):
        opening = self._interaction()
        selection = self._interaction(value="preset:Guide")
        observed = []
        preset = SimpleNamespace(
            preset_name="Guide", display_name="The Guide", avatar_bytes=b"avatar",
            avatar_media_type="image/png", avatar_sha256="digest",
        )

        async def list_presets(guild_id):
            observed.append(("list", opening.response.is_done()))
            return (SimpleNamespace(preset_name="Guide", display_name="The Guide"),)

        async def get_preset(guild_id, preset_name):
            observed.append(("get", selection.response.is_done()))
            return preset

        async def refresh_dashboard(**kwargs):
            observed.append(("refresh", selection.response.is_done()))

        session = self._session(store=SimpleNamespace(
            list_character_summaries=mock.AsyncMock(side_effect=list_presets),
            get_character=mock.AsyncMock(side_effect=get_preset),
        ))
        session.dashboard.edit.side_effect = refresh_dashboard
        button = next(item for item in session.view.children if item.label == "Identity")

        await button.callback(opening)

        self.assertEqual(observed, [("list", True)], "preset loading delayed acknowledgement")
        opening.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        picker = opening.edit_original_response.await_args.kwargs["view"]
        self.assertEqual(picker.children[0].options[2].kwargs["label"], "Guide")
        await picker.children[0].callback(selection)
        self.assertEqual(observed, [("list", True), ("get", True), ("refresh", True)])
        self.assertEqual(session.draft.identity.display_name, "The Guide")
        self.assertEqual(session.draft.identity.avatar_bytes, b"avatar")
        self.assertEqual(selection.edit_original_response.await_args.kwargs["content"], "Character selected")

        selection = self._interaction(value="bot")
        picker = workflow.IdentityPickerView(session, ())
        await picker.children[0].callback(selection)
        self.assertEqual(observed[-1], ("refresh", True))
        self.assertEqual(session.draft.identity.kind, workflow.IdentityType.BOT)

    async def test_disabled_manager_rejects_session_before_workspace_lookup(self) -> None:
        guild = SimpleNamespace(id=10)
        moderator = SimpleNamespace(id=20)
        guild_config = SimpleNamespace(
            bot_proxy_enabled=mock.AsyncMock(return_value=False)
        )
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(guild=lambda _guild: guild_config),
            store=SimpleNamespace(),
            moderation_log=mock.AsyncMock(),
            error_reporter=mock.AsyncMock(),
        )
        manager.workspace_channel = mock.AsyncMock()

        with self.assertRaisesRegex(workflow.WorkflowInputError, "disabled"):
            await manager.create_session(guild, moderator)

        manager.workspace_channel.assert_not_awaited()

    async def test_user_deletion_drains_admitted_write_and_closes_only_owned_sessions(self):
        events = []
        store = SimpleNamespace(
            delete_user_data=mock.AsyncMock(side_effect=lambda _user: events.append("erase")),
            remove_active_session=mock.AsyncMock(),
        )
        session = self._session(store=store)
        session.thread.edit = mock.AsyncMock()
        manager = session.manager
        manager.sessions[session.active.session_id] = session
        manager.registry.add(session.active)
        other = SimpleNamespace(opener_id=21, finish=mock.AsyncMock())
        manager.sessions["other"] = other
        manager._session_sequences[(10, 20)] = 1
        entered, release = asyncio.Event(), asyncio.Event()

        async def admitted_save():
            async with manager.enabled_operation(session.guild):
                entered.set()
                await release.wait()
                events.append("save")

        save = asyncio.create_task(admitted_save())
        await entered.wait()
        deletion = asyncio.create_task(manager.delete_user_data(20))
        await asyncio.sleep(0)
        self.assertTrue(session._data_deleted)
        store.delete_user_data.assert_not_awaited()
        with self.assertRaisesRegex(workflow.WorkflowInputError, "being deleted"):
            await manager.create_session(session.guild, session.moderator)
        release.set()
        await asyncio.gather(save, deletion)
        self.assertEqual(events, ["save", "erase"])
        self.assertEqual(session._terminal.status, workflow.SessionStatus.CANCELLED)
        self.assertNotIn(session.active.session_id, manager.sessions)
        self.assertNotIn((10, 20), manager._session_sequences)
        self.assertIs(manager.sessions["other"], other)
        other.finish.assert_not_awaited()
        with self.assertRaisesRegex(workflow.WorkflowInputError, "user-data deletion"):
            session.set_identity(workflow.ProxyIdentity(manager_module.IdentityType.BOT))

    async def test_modal_loading_avatar_cannot_restore_persona_after_user_deletion(self):
        store = SimpleNamespace(
            create_character=mock.AsyncMock(), update_character=mock.AsyncMock(),
            delete_user_data=mock.AsyncMock(), remove_active_session=mock.AsyncMock(),
        )
        session = self._session(store=store)
        session.thread.edit = mock.AsyncMock()
        session.manager.sessions[session.active.session_id] = session
        session.manager.registry.add(session.active)
        entered, release = asyncio.Event(), asyncio.Event()

        async def load_avatar(_url):
            entered.set()
            await release.wait()

        session.manager.load_avatar_url = load_avatar
        modal = workflow.CharacterModal(session, save_preset=True)
        modal.preset_name.value = "Guide"
        modal.display_name.value = "Guide"
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=20), permissions=SimpleNamespace(manage_messages=True),
            response=SimpleNamespace(defer=mock.AsyncMock(), is_done=lambda: True),
            edit_original_response=mock.AsyncMock(),
        )
        submission = asyncio.create_task(modal.on_submit(interaction))
        await entered.wait()
        await session.manager.delete_user_data(20)
        release.set()
        await submission
        store.create_character.assert_not_awaited()
        store.update_character.assert_not_awaited()
        self.assertIn("user-data deletion", interaction.edit_original_response.await_args.kwargs["content"])

    async def test_user_deletion_rolls_back_session_creation_waiting_for_store(self):
        entered, release = asyncio.Event(), asyncio.Event()

        async def record_session(_record):
            entered.set()
            await release.wait()

        store = SimpleNamespace(
            record_active_session=mock.AsyncMock(side_effect=record_session),
            remove_active_session=mock.AsyncMock(), delete_user_data=mock.AsyncMock(),
        )
        dashboard = SimpleNamespace(id=60, edit=mock.AsyncMock())
        thread = SimpleNamespace(
            id=50, send=mock.AsyncMock(return_value=dashboard), edit=mock.AsyncMock(),
        )
        launcher = SimpleNamespace(id=40, create_thread=mock.AsyncMock(return_value=thread))
        workspace = _Workspace(launcher)
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(guild=lambda _guild: SimpleNamespace(
                bot_proxy_enabled=mock.AsyncMock(return_value=True),
            )),
            store=store, moderation_log=mock.AsyncMock(), error_reporter=mock.AsyncMock(),
        )
        manager.workspace_channel = mock.AsyncMock(return_value=workspace)
        creation = asyncio.create_task(manager.create_session(
            SimpleNamespace(id=10),
            SimpleNamespace(id=20, mention="<@20>", display_name="Mod"),
        ))
        await entered.wait()
        deletion = asyncio.create_task(manager.delete_user_data(20))
        await asyncio.sleep(0)
        release.set()
        with self.assertRaisesRegex(workflow.WorkflowInputError, "being deleted"):
            await creation
        await deletion
        self.assertEqual(manager.sessions, {})
        self.assertEqual(manager.registry.sessions_for(10, 20), ())
        store.remove_active_session.assert_awaited_once()
        thread.edit.assert_awaited_once_with(archived=True, locked=True)
        store.delete_user_data.assert_awaited_once_with(20)

    async def test_disabling_persists_before_closing_guild_sessions(self) -> None:
        events: list[str] = []
        setting = mock.AsyncMock(return_value=True)
        setting.set = mock.AsyncMock(
            side_effect=lambda value: events.append(f"set:{value}")
        )
        config = SimpleNamespace(
            guild=lambda _guild: SimpleNamespace(bot_proxy_enabled=setting)
        )
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=config,
            store=SimpleNamespace(),
            moderation_log=mock.AsyncMock(),
            error_reporter=mock.AsyncMock(),
        )
        guild = SimpleNamespace(id=10)
        matching = SimpleNamespace(
            guild=SimpleNamespace(id=10),
            finish=mock.AsyncMock(side_effect=lambda _status: events.append("close")),
        )
        other = SimpleNamespace(
            guild=SimpleNamespace(id=11),
            finish=mock.AsyncMock(),
        )
        manager.sessions = {"matching": matching, "other": other}

        await manager.set_enabled(guild, False)

        self.assertEqual(events, ["set:False", "close"])
        matching.finish.assert_awaited_once_with(workflow.SessionStatus.DISABLED)
        other.finish.assert_not_awaited()
        with self.assertRaisesRegex(workflow.WorkflowInputError, "disabled"):
            manager.require_enabled_now(guild.id)

    async def test_stale_enabled_read_cannot_override_completed_disable(self) -> None:
        read_started = asyncio.Event()
        release_read = asyncio.Event()

        class Setting:
            value = True

            async def __call__(self):
                captured = self.value
                read_started.set()
                await release_read.wait()
                return captured

            async def set(self, value):
                self.value = value

        setting = Setting()
        guild = SimpleNamespace(id=10)
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(
                guild=lambda _guild: SimpleNamespace(bot_proxy_enabled=setting)
            ),
            store=SimpleNamespace(),
            moderation_log=mock.AsyncMock(),
            error_reporter=mock.AsyncMock(),
        )

        read_task = asyncio.create_task(manager.enabled(guild))
        await read_started.wait()
        disable_task = asyncio.create_task(manager.set_enabled(guild, False))
        await asyncio.sleep(0)
        release_read.set()
        await asyncio.gather(read_task, disable_task)

        self.assertFalse(setting.value)
        with self.assertRaisesRegex(workflow.WorkflowInputError, "disabled"):
            manager.require_enabled_now(guild.id)

    async def test_disable_waits_for_in_flight_publication_before_persisting(
        self,
    ) -> None:
        publish_started = asyncio.Event()
        release_publish = asyncio.Event()
        events: list[str] = []
        setting = mock.AsyncMock(return_value=True)
        setting.set = mock.AsyncMock(
            side_effect=lambda value: events.append(f"set:{value}")
        )
        guild = SimpleNamespace(id=10)
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(
                guild=lambda _guild: SimpleNamespace(bot_proxy_enabled=setting)
            ),
            store=SimpleNamespace(remove_active_session=mock.AsyncMock()),
            moderation_log=mock.AsyncMock(return_value=True),
            error_reporter=mock.AsyncMock(),
        )

        async def resolve_channel(*_args, **_kwargs):
            publish_started.set()
            await release_publish.wait()
            return SimpleNamespace()

        manager.resolve_publish_channel = mock.AsyncMock(side_effect=resolve_channel)
        manager.publisher.publish = mock.AsyncMock(
            side_effect=lambda **_kwargs: events.append("publish")
            or SimpleNamespace()
        )
        manager.log_publication = mock.AsyncMock()
        session = workflow.BotProxyWorkflowSession(
            manager,
            active=manager_module.ActiveSession("session", 10, 20, 50),
            guild=guild,
            moderator=SimpleNamespace(id=20),
            launcher=SimpleNamespace(),
            thread=SimpleNamespace(id=50),
            dashboard=SimpleNamespace(id=60),
            draft=manager_module.BotProxyDraft(
                destination=manager_module.ProxyDestination(10, 30),
                content="Hello",
            ),
        )
        interaction = SimpleNamespace(user=SimpleNamespace(id=20))

        publish_task = asyncio.create_task(
            session._publish_frozen(
                interaction,
                copy.deepcopy(session.draft),
                action="publish Bot Proxy message",
            )
        )
        await publish_started.wait()
        disable_task = asyncio.create_task(manager.set_enabled(guild, False))
        await asyncio.sleep(0)

        setting.set.assert_not_awaited()
        release_publish.set()
        self.assertTrue(await publish_task)
        await disable_task
        self.assertEqual(events, ["publish", "set:False"])

    async def test_disabled_session_rejects_stale_input_and_publication(self) -> None:
        active = manager_module.ActiveSession("session", 10, 20, 50)
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(),
            store=SimpleNamespace(remove_active_session=mock.AsyncMock()),
            moderation_log=mock.AsyncMock(return_value=True),
            error_reporter=mock.AsyncMock(),
        )
        manager._disabled_guild_ids.add(10)
        manager.publisher.publish = mock.AsyncMock()
        manager.handle_expected_or_reported_error = mock.AsyncMock()
        session = workflow.BotProxyWorkflowSession(
            manager,
            active=active,
            guild=SimpleNamespace(id=10),
            moderator=SimpleNamespace(id=20),
            launcher=SimpleNamespace(),
            thread=SimpleNamespace(id=50),
            dashboard=SimpleNamespace(id=60),
            draft=manager_module.BotProxyDraft(
                destination=manager_module.ProxyDestination(10, 30),
                content="Hello",
            ),
        )
        interaction = SimpleNamespace(user=SimpleNamespace(id=20))

        with self.assertRaisesRegex(workflow.WorkflowInputError, "disabled"):
            await session.begin_input(workflow.InputMode.CONTENT, interaction)

        published = await session._publish_frozen(
            interaction,
            copy.deepcopy(session.draft),
            action="publish Bot Proxy message",
        )

        self.assertFalse(published)
        manager.publisher.publish.assert_not_awaited()
        manager.handle_expected_or_reported_error.assert_awaited_once()

    async def test_disabled_manager_does_not_consume_thread_input(self) -> None:
        setting = mock.AsyncMock(return_value=False)
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(
                guild=lambda _guild: SimpleNamespace(bot_proxy_enabled=setting)
            ),
            store=SimpleNamespace(),
            moderation_log=mock.AsyncMock(),
            error_reporter=mock.AsyncMock(),
        )
        thread = SimpleNamespace(id=50, send=mock.AsyncMock())
        session = SimpleNamespace(
            guild=SimpleNamespace(id=10),
            thread=thread,
            handle_message=mock.AsyncMock(),
        )
        manager.sessions = {"session": session}
        message = SimpleNamespace(channel=SimpleNamespace(id=50))

        consumed = await manager.handle_message(message)

        self.assertTrue(consumed)
        session.handle_message.assert_not_awaited()
        thread.send.assert_awaited_once()

    async def test_create_session_always_uses_configured_private_workspace(self) -> None:
        dashboard = SimpleNamespace(id=60, edit=mock.AsyncMock())
        thread = SimpleNamespace(
            id=50,
            mention="<#50>",
            send=mock.AsyncMock(return_value=dashboard),
            edit=mock.AsyncMock(),
        )
        launcher = SimpleNamespace(
            id=40,
            create_thread=mock.AsyncMock(return_value=thread),
        )
        workspace = _Workspace(launcher)
        guild = SimpleNamespace(
            id=10,
            default_role="everyone",
            me="bot",
            get_channel=lambda channel_id: workspace if channel_id == 30 else None,
        )
        moderator = SimpleNamespace(id=20, mention="<@20>", display_name="Mod")
        guild_config = SimpleNamespace(
            bot_proxy_channel=mock.AsyncMock(return_value=30),
            bot_proxy_enabled=mock.AsyncMock(return_value=True),
        )
        config = SimpleNamespace(guild=lambda _guild: guild_config)
        store = SimpleNamespace(
            record_active_session=mock.AsyncMock(),
            remove_active_session=mock.AsyncMock(),
        )
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=config,
            store=store,
            moderation_log=mock.AsyncMock(),
            error_reporter=mock.AsyncMock(),
        )

        session = await manager.create_session(guild, moderator)

        workspace.send.assert_awaited_once()
        launcher.create_thread.assert_awaited_once()
        self.assertEqual(
            launcher.create_thread.await_args.kwargs["name"],
            "bot-proxy-Mod-1",
        )
        store.record_active_session.assert_awaited_once()
        self.assertEqual(session.thread, thread)
        self.assertEqual(manager.registry.sessions_for(10, 20), (session.active,))

        await session.finish(workflow.SessionStatus.CANCELLED)
        store.remove_active_session.assert_awaited_once()

    async def test_public_workspace_is_rejected_before_creating_launcher(self) -> None:
        workspace = _Workspace(SimpleNamespace())
        workspace.permissions_for = lambda _subject: SimpleNamespace(
            view_channel=True
        )
        guild = SimpleNamespace(
            id=10,
            default_role="everyone",
            me="bot",
            get_channel=lambda _channel_id: workspace,
        )
        config = SimpleNamespace(
            guild=lambda _guild: SimpleNamespace(
                bot_proxy_channel=mock.AsyncMock(return_value=30)
            )
        )
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=config,
            store=SimpleNamespace(),
            moderation_log=mock.AsyncMock(),
            error_reporter=mock.AsyncMock(),
        )

        with self.assertRaisesRegex(
            workflow.WorkflowInputError,
            "visible to `@everyone`",
        ):
            await manager.workspace_channel(guild)

        workspace.send.assert_not_awaited()

    async def test_timeout_does_not_cancel_its_own_terminal_cleanup(self) -> None:
        active = manager_module.ActiveSession("session", 10, 20, 50)
        store = SimpleNamespace(remove_active_session=mock.AsyncMock())
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(),
            store=store,
            moderation_log=mock.AsyncMock(return_value=True),
            error_reporter=mock.AsyncMock(),
        )
        manager.registry.add(active)
        dashboard = SimpleNamespace(id=60, edit=mock.AsyncMock())
        thread = SimpleNamespace(id=50, edit=mock.AsyncMock())
        session = workflow.BotProxyWorkflowSession(
            manager,
            active=active,
            guild=SimpleNamespace(id=10),
            moderator=SimpleNamespace(id=20),
            launcher=SimpleNamespace(),
            thread=thread,
            dashboard=dashboard,
            draft=manager_module.BotProxyDraft(),
        )
        manager.sessions[active.session_id] = session

        async def expire_now() -> None:
            session._timeout_task = asyncio.current_task()
            await session.finish(workflow.SessionStatus.TIMED_OUT)

        await asyncio.create_task(expire_now())

        dashboard.edit.assert_awaited_once()
        thread.edit.assert_awaited_once_with(archived=True, locked=True)
        store.remove_active_session.assert_awaited_once_with("session")

    async def test_concurrent_send_clicks_publish_only_once(self) -> None:
        active = manager_module.ActiveSession("session", 10, 20, 50)
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(),
            store=SimpleNamespace(remove_active_session=mock.AsyncMock()),
            moderation_log=mock.AsyncMock(return_value=True),
            error_reporter=mock.AsyncMock(),
        )
        manager.registry.add(active)
        release = asyncio.Event()

        async def publish_once(**_kwargs):
            await release.wait()
            return SimpleNamespace(id=70, jump_url="https://example.invalid/message")

        manager.publisher.preview = mock.AsyncMock(side_effect=publish_once)
        manager.resolve_publish_channel = mock.AsyncMock(
            return_value=SimpleNamespace()
        )
        manager.log_publication = mock.AsyncMock()
        dashboard = SimpleNamespace(id=60, edit=mock.AsyncMock())
        control = SimpleNamespace(id=57, delete=mock.AsyncMock())
        thread = SimpleNamespace(id=50, edit=mock.AsyncMock(), send=mock.AsyncMock(return_value=control))
        draft = manager_module.BotProxyDraft(
            destination=manager_module.ProxyDestination(10, 30),
            content="Hello",
        )
        session = workflow.BotProxyWorkflowSession(
            manager,
            active=active,
            guild=SimpleNamespace(id=10),
            moderator=SimpleNamespace(id=20),
            launcher=SimpleNamespace(),
            thread=thread,
            dashboard=dashboard,
            draft=draft,
        )
        manager.sessions[active.session_id] = session
        user = SimpleNamespace(id=20)
        first = SimpleNamespace(
            user=user,
            response=SimpleNamespace(is_done=lambda: True),
            edit_original_response=mock.AsyncMock(),
            delete_original_response=mock.AsyncMock(),
        )
        second = SimpleNamespace(
            user=user,
            response=SimpleNamespace(is_done=lambda: True),
            edit_original_response=mock.AsyncMock(),
            delete_original_response=mock.AsyncMock(),
        )

        first_task = asyncio.create_task(session.prepare_preview(first))
        await asyncio.sleep(0)
        second_task = asyncio.create_task(session.prepare_preview(second))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first_task, second_task)

        self.assertEqual(manager.publisher.preview.await_count, 1)

    async def test_cancel_waits_for_committed_publication_and_keeps_sent_status(
        self,
    ) -> None:
        active = manager_module.ActiveSession("session", 10, 20, 50)
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(),
            store=SimpleNamespace(remove_active_session=mock.AsyncMock()),
            moderation_log=mock.AsyncMock(return_value=True),
            error_reporter=mock.AsyncMock(),
        )
        manager.registry.add(active)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def publish_once(**_kwargs):
            entered.set()
            await release.wait()
            return SimpleNamespace(id=70, jump_url="https://example.invalid/message")

        manager.publisher.publish = mock.AsyncMock(side_effect=publish_once)
        manager.resolve_publish_channel = mock.AsyncMock(return_value=SimpleNamespace())
        manager.log_publication = mock.AsyncMock()
        session = workflow.BotProxyWorkflowSession(
            manager,
            active=active,
            guild=SimpleNamespace(id=10),
            moderator=SimpleNamespace(id=20),
            launcher=SimpleNamespace(),
            thread=SimpleNamespace(id=50, edit=mock.AsyncMock()),
            dashboard=SimpleNamespace(id=60, edit=mock.AsyncMock()),
            draft=manager_module.BotProxyDraft(
                destination=manager_module.ProxyDestination(10, 30),
                content="Hello",
            ),
        )
        manager.sessions[active.session_id] = session
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=20),
            response=SimpleNamespace(is_done=lambda: True),
            edit_original_response=mock.AsyncMock(),
        )

        session._preview_draft = copy.deepcopy(session.draft)
        session._preview_message = SimpleNamespace(id=56, delete=mock.AsyncMock())
        session._preview_control = SimpleNamespace(id=57, delete=mock.AsyncMock())
        session._publishing = True
        interaction.delete_original_response = mock.AsyncMock()
        publish_task = asyncio.create_task(session.confirm_publish(interaction))
        await entered.wait()
        cancel_task = asyncio.create_task(
            session.finish(workflow.SessionStatus.CANCELLED)
        )
        await asyncio.sleep(0)
        cancelled_before_publication = cancel_task.done()
        release.set()
        await asyncio.gather(publish_task, cancel_task)

        self.assertFalse(cancelled_before_publication)
        self.assertEqual(session._terminal.status, workflow.SessionStatus.CANCELLED)

    def test_send_button_tracks_draft_validity(self) -> None:
        session = SimpleNamespace(
            opener_id=20,
            draft=manager_module.BotProxyDraft(),
        )
        empty_view = workflow.DashboardView(session)
        empty_send = next(item for item in empty_view.children if item.label == "Send")
        self.assertTrue(empty_send.disabled)

        session.draft = manager_module.BotProxyDraft(
            destination=manager_module.ProxyDestination(10, 30),
            content="Ready",
        )
        ready_view = workflow.DashboardView(session)
        ready_send = next(item for item in ready_view.children if item.label == "Send")
        self.assertFalse(ready_send.disabled)

    async def test_component_defers_create_separate_ephemeral_response(self) -> None:
        session = SimpleNamespace(
            opener_id=20,
            draft=manager_module.BotProxyDraft(
                destination=manager_module.ProxyDestination(10, 30),
                content="Ready",
            ),
            persistent_messaging=False,
            send_confirmation=True,
            prepare_preview=mock.AsyncMock(),
        )
        interaction = SimpleNamespace(
            response=SimpleNamespace(defer=mock.AsyncMock()),
        )

        await workflow.DashboardView(session)._send(interaction)

        interaction.response.defer.assert_awaited_once_with(
            ephemeral=True,
            thinking=True,
        )

    async def test_session_controls_recheck_manage_messages(self) -> None:
        session = SimpleNamespace(
            opener_id=20,
            draft=manager_module.BotProxyDraft(),
            touch=mock.Mock(),
        )
        view = workflow.DashboardView(session)
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=20),
            permissions=SimpleNamespace(manage_messages=False),
            response=SimpleNamespace(send_message=mock.AsyncMock()),
        )

        self.assertFalse(await view.interaction_check(interaction))
        interaction.response.send_message.assert_awaited_once_with(
            "You need Manage Messages permission",
            ephemeral=True,
        )
        session.touch.assert_not_called()

    async def test_invalid_avatar_attachment_is_private_feedback_not_operational_error(
        self,
    ) -> None:
        active = manager_module.ActiveSession("session", 10, 20, 50)
        reporter = mock.AsyncMock()
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(),
            store=SimpleNamespace(),
            moderation_log=mock.AsyncMock(return_value=True),
            error_reporter=reporter,
        )
        manager.load_avatar_attachment = mock.AsyncMock(
            side_effect=ValueError("unsupported avatar media type")
        )
        thread = SimpleNamespace(
            id=50,
            send=mock.AsyncMock(),
            permissions_for=lambda _member: SimpleNamespace(manage_messages=True),
        )
        session = workflow.BotProxyWorkflowSession(
            manager,
            active=active,
            guild=SimpleNamespace(id=10),
            moderator=SimpleNamespace(id=20),
            launcher=SimpleNamespace(),
            thread=thread,
            dashboard=SimpleNamespace(id=60, edit=mock.AsyncMock()),
            draft=manager_module.BotProxyDraft(
                identity=workflow.ProxyIdentity(
                    manager_module.IdentityType.CHARACTER,
                    display_name="Guide",
                )
            ),
        )
        prompt = SimpleNamespace(edit_original_response=mock.AsyncMock())
        await session.begin_input(workflow.InputMode.AVATAR, prompt)
        message = SimpleNamespace(
            author=SimpleNamespace(id=20),
            channel=thread,
            attachments=(object(),),
            id=55, delete=mock.AsyncMock(),
        )

        self.assertTrue(await session.handle_message(message))

        thread.send.assert_not_awaited()
        self.assertIn(
            "unsupported avatar",
            prompt.edit_original_response.await_args.kwargs["content"],
        )
        message.delete.assert_awaited_once()
        reporter.assert_not_awaited()

    async def test_raw_channel_id_works_without_media_channel_class(self) -> None:
        channel = discord.TextChannel()
        channel.id = 30
        guild = SimpleNamespace(
            id=10,
            get_channel=lambda channel_id: channel if channel_id == 30 else None,
        )
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(),
            store=SimpleNamespace(),
            moderation_log=mock.AsyncMock(),
            error_reporter=mock.AsyncMock(),
        )
        media_channel = discord.MediaChannel
        del discord.MediaChannel
        try:
            destination = await manager.resolve_destination(guild, "30")
        finally:
            discord.MediaChannel = media_channel

        self.assertEqual(destination, manager_module.ProxyDestination(10, 30))

    async def test_raw_category_id_is_rejected_before_publication(self) -> None:
        category = SimpleNamespace(id=30)
        guild = SimpleNamespace(id=10, get_channel=lambda _channel_id: category)
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(),
            store=SimpleNamespace(),
            moderation_log=mock.AsyncMock(),
            error_reporter=mock.AsyncMock(),
        )

        with self.assertRaisesRegex(workflow.WorkflowInputError, "text channel"):
            await manager.resolve_destination(guild, "30")

    async def test_character_and_reply_are_rejected_at_mutation_boundary(self) -> None:
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(),
            store=SimpleNamespace(),
            moderation_log=mock.AsyncMock(),
            error_reporter=mock.AsyncMock(),
        )
        session = workflow.BotProxyWorkflowSession(
            manager,
            active=manager_module.ActiveSession("session", 10, 20, 50),
            guild=SimpleNamespace(id=10),
            moderator=SimpleNamespace(id=20),
            launcher=SimpleNamespace(),
            thread=SimpleNamespace(id=50),
            dashboard=SimpleNamespace(id=60),
            draft=manager_module.BotProxyDraft(
                destination=manager_module.ProxyDestination(10, 30, 40)
            ),
        )

        with self.assertRaisesRegex(workflow.WorkflowInputError, "cannot reply"):
            session.set_identity(
                workflow.ProxyIdentity(
                    manager_module.IdentityType.CHARACTER,
                    display_name="Guide",
                )
            )

        session.draft = manager_module.BotProxyDraft(
            identity=workflow.ProxyIdentity(
                manager_module.IdentityType.CHARACTER,
                display_name="Guide",
            )
        )
        with self.assertRaisesRegex(workflow.WorkflowInputError, "cannot reply"):
            await session.set_destination(manager_module.ProxyDestination(10, 30, 40))

    async def test_reply_rejects_character_modal_before_preset_is_saved(self) -> None:
        store = SimpleNamespace(
            create_character=mock.AsyncMock(),
            update_character=mock.AsyncMock(),
        )
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(),
            store=store,
            moderation_log=mock.AsyncMock(),
            error_reporter=mock.AsyncMock(),
        )
        session = workflow.BotProxyWorkflowSession(
            manager,
            active=manager_module.ActiveSession("session", 10, 20, 50),
            guild=SimpleNamespace(id=10),
            moderator=SimpleNamespace(id=20),
            launcher=SimpleNamespace(),
            thread=SimpleNamespace(id=50),
            dashboard=SimpleNamespace(id=60),
            draft=manager_module.BotProxyDraft(
                destination=manager_module.ProxyDestination(10, 30, 40)
            ),
        )
        modal = workflow.CharacterModal(session, save_preset=True)
        modal.preset_name.value = "guide"
        modal.display_name.value = "Guide"
        modal.avatar_url.value = ""
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=20),
            permissions=SimpleNamespace(manage_messages=True),
            response=SimpleNamespace(
                defer=mock.AsyncMock(),
                is_done=lambda: True,
            ),
            edit_original_response=mock.AsyncMock(),
        )

        await modal.on_submit(interaction)

        store.create_character.assert_not_awaited()
        store.update_character.assert_not_awaited()
        self.assertIn(
            "cannot reply",
            interaction.edit_original_response.await_args.kwargs["content"],
        )

    async def test_valid_queued_content_removes_input_and_ephemeral_prompt(self) -> None:
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(),
            store=SimpleNamespace(),
            moderation_log=mock.AsyncMock(),
            error_reporter=mock.AsyncMock(),
        )
        thread = SimpleNamespace(
            id=50,
            permissions_for=lambda _member: SimpleNamespace(manage_messages=True),
        )
        prompt = SimpleNamespace(delete_original_response=mock.AsyncMock())
        session = workflow.BotProxyWorkflowSession(
            manager,
            active=manager_module.ActiveSession("session", 10, 20, 50),
            guild=SimpleNamespace(id=10),
            moderator=SimpleNamespace(id=20),
            launcher=SimpleNamespace(),
            thread=thread,
            dashboard=SimpleNamespace(id=60, edit=mock.AsyncMock()),
            draft=manager_module.BotProxyDraft(),
        )
        await session.begin_input(workflow.InputMode.CONTENT, prompt)
        message = SimpleNamespace(
            author=SimpleNamespace(id=20),
            channel=thread,
            content="New content",
            id=55, delete=mock.AsyncMock(),
        )

        self.assertTrue(await session.handle_message(message))

        self.assertEqual(session.draft.content, "New content")
        message.delete.assert_awaited_once()
        prompt.delete_original_response.assert_awaited_once()

    async def test_revoked_permission_input_is_still_consumed_and_deleted(self) -> None:
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(),
            store=SimpleNamespace(),
            moderation_log=mock.AsyncMock(),
            error_reporter=mock.AsyncMock(),
        )
        thread = SimpleNamespace(
            id=50,
            send=mock.AsyncMock(),
            permissions_for=lambda _member: SimpleNamespace(manage_messages=False),
        )
        session = workflow.BotProxyWorkflowSession(
            manager,
            active=manager_module.ActiveSession("session", 10, 20, 50),
            guild=SimpleNamespace(id=10),
            moderator=SimpleNamespace(id=20),
            launcher=SimpleNamespace(),
            thread=thread,
            dashboard=SimpleNamespace(id=60, edit=mock.AsyncMock()),
            draft=manager_module.BotProxyDraft(),
        )
        session.input_mode = workflow.InputMode.CONTENT
        message = SimpleNamespace(
            author=SimpleNamespace(id=20),
            channel=thread,
            content="Must not be accepted",
            id=55, delete=mock.AsyncMock(),
        )

        self.assertTrue(await session.handle_message(message))

        message.delete.assert_awaited_once()
        self.assertIsNone(session.draft.content)

    async def test_confirmation_off_publishes_valid_content_on_enter(self) -> None:
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(),
            store=SimpleNamespace(),
            moderation_log=mock.AsyncMock(return_value=True),
            error_reporter=mock.AsyncMock(),
        )
        manager.resolve_publish_channel = mock.AsyncMock(return_value=SimpleNamespace())
        manager.publisher.publish = mock.AsyncMock(
            return_value=SimpleNamespace(jump_url="https://example.invalid/message")
        )
        manager.log_publication = mock.AsyncMock()
        thread = SimpleNamespace(
            id=50,
            permissions_for=lambda _member: SimpleNamespace(manage_messages=True),
        )
        moderator = SimpleNamespace(id=20)
        prompt = SimpleNamespace(
            user=moderator,
            response=SimpleNamespace(is_done=lambda: True),
            edit_original_response=mock.AsyncMock(),
            delete_original_response=mock.AsyncMock(),
        )
        destination = manager_module.ProxyDestination(10, 30)
        session = workflow.BotProxyWorkflowSession(
            manager,
            active=manager_module.ActiveSession("session", 10, 20, 50),
            guild=SimpleNamespace(id=10),
            moderator=moderator,
            launcher=SimpleNamespace(),
            thread=thread,
            dashboard=SimpleNamespace(id=60, edit=mock.AsyncMock()),
            draft=manager_module.BotProxyDraft(destination=destination),
        )
        session.send_confirmation = False
        session.persistent_messaging = True
        await session.begin_input(workflow.InputMode.CONTENT, prompt)
        message = SimpleNamespace(
            author=moderator,
            channel=thread,
            content="Rapid fire",
            id=55, delete=mock.AsyncMock(),
        )

        await session.handle_message(message)

        manager.publisher.publish.assert_awaited_once()
        self.assertEqual(
            manager.publisher.publish.await_args.kwargs["draft"].content,
            "Rapid fire",
        )
        self.assertEqual(session.draft.destination, destination)
        self.assertIsNone(session.draft.content)
        message.delete.assert_awaited_once()
        prompt.delete_original_response.assert_awaited_once()

    async def test_preview_freezes_draft_without_publishing_destination(self) -> None:
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(),
            store=SimpleNamespace(),
            moderation_log=mock.AsyncMock(),
            error_reporter=mock.AsyncMock(),
        )
        preview = SimpleNamespace(id=56, delete=mock.AsyncMock())
        control = SimpleNamespace(id=57, delete=mock.AsyncMock())
        manager.publisher.preview = mock.AsyncMock(return_value=preview)
        manager.publisher.publish = mock.AsyncMock()
        manager.resolve_publish_channel = mock.AsyncMock(return_value=SimpleNamespace())
        thread = SimpleNamespace(id=50, send=mock.AsyncMock(return_value=control))
        session = workflow.BotProxyWorkflowSession(
            manager,
            active=manager_module.ActiveSession("session", 10, 20, 50),
            guild=SimpleNamespace(id=10),
            moderator=SimpleNamespace(id=20),
            launcher=SimpleNamespace(),
            thread=thread,
            dashboard=SimpleNamespace(id=60, edit=mock.AsyncMock()),
            draft=manager_module.BotProxyDraft(
                destination=manager_module.ProxyDestination(10, 30),
                content="First",
            ),
        )
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=20),
            response=SimpleNamespace(is_done=lambda: True),
            edit_original_response=mock.AsyncMock(),
            delete_original_response=mock.AsyncMock(),
        )

        await session.prepare_preview(interaction)
        session.draft.content = "Changed"

        manager.publisher.publish.assert_not_awaited()
        self.assertEqual(session._preview_draft.content, "First")
        self.assertIs(manager.publisher.preview.await_args.kwargs["draft"], session._preview_draft)

    async def test_confirm_keeps_session_and_persistent_mode_clears_only_content(self) -> None:
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(),
            store=SimpleNamespace(remove_active_session=mock.AsyncMock()),
            moderation_log=mock.AsyncMock(return_value=True),
            error_reporter=mock.AsyncMock(),
        )
        manager.resolve_publish_channel = mock.AsyncMock(return_value=SimpleNamespace())
        manager.publisher.publish = mock.AsyncMock(
            return_value=SimpleNamespace(jump_url="https://example.invalid/message")
        )
        manager.log_publication = mock.AsyncMock()
        draft = manager_module.BotProxyDraft(
            destination=manager_module.ProxyDestination(10, 30),
            content="First",
            identity=workflow.ProxyIdentity(
                manager_module.IdentityType.CHARACTER,
                display_name="Guide",
            ),
        )
        session = workflow.BotProxyWorkflowSession(
            manager,
            active=manager_module.ActiveSession("session", 10, 20, 50),
            guild=SimpleNamespace(id=10),
            moderator=SimpleNamespace(id=20),
            launcher=SimpleNamespace(),
            thread=SimpleNamespace(id=50),
            dashboard=SimpleNamespace(id=60, edit=mock.AsyncMock()),
            draft=draft,
        )
        manager.sessions["session"] = session
        session.persistent_messaging = True
        session._publishing = True
        session._preview_draft = copy.deepcopy(draft)
        session._preview_message = SimpleNamespace(id=56, delete=mock.AsyncMock())
        session._preview_control = SimpleNamespace(id=57, delete=mock.AsyncMock())
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=20),
            delete_original_response=mock.AsyncMock(),
        )

        await session.confirm_publish(interaction)

        self.assertIsNone(session.draft.content)
        self.assertEqual(session.draft.destination, draft.destination)
        self.assertEqual(session.draft.identity, draft.identity)
        self.assertIn("session", manager.sessions)
        manager.store.remove_active_session.assert_not_awaited()

    async def test_stale_confirm_cannot_publish_after_session_closes(self) -> None:
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(),
            store=SimpleNamespace(remove_active_session=mock.AsyncMock()),
            moderation_log=mock.AsyncMock(return_value=True),
            error_reporter=mock.AsyncMock(),
        )
        manager.publisher.publish = mock.AsyncMock()
        manager.resolve_publish_channel = mock.AsyncMock()
        session = workflow.BotProxyWorkflowSession(
            manager,
            active=manager_module.ActiveSession("session", 10, 20, 50),
            guild=SimpleNamespace(id=10),
            moderator=SimpleNamespace(id=20),
            launcher=SimpleNamespace(),
            thread=SimpleNamespace(id=50, edit=mock.AsyncMock()),
            dashboard=SimpleNamespace(id=60, edit=mock.AsyncMock()),
            draft=manager_module.BotProxyDraft(
                destination=manager_module.ProxyDestination(10, 30),
                content="Do not send",
            ),
        )
        session._preview_draft = copy.deepcopy(session.draft)
        await session.finish(workflow.SessionStatus.CANCELLED)
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=20),
            response=SimpleNamespace(is_done=lambda: True),
            edit_original_response=mock.AsyncMock(),
        )

        await session.confirm_publish(interaction)

        manager.publisher.publish.assert_not_awaited()
        self.assertIn("closed", interaction.edit_original_response.await_args.kwargs["content"])

    async def test_prompt_cleanup_failure_does_not_block_session_close(self) -> None:
        reporter = mock.AsyncMock()
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(),
            store=SimpleNamespace(remove_active_session=mock.AsyncMock()),
            moderation_log=mock.AsyncMock(return_value=True),
            error_reporter=reporter,
        )
        prompt = SimpleNamespace(
            delete_original_response=mock.AsyncMock(
                side_effect=RuntimeError("Discord unavailable")
            )
        )
        session = workflow.BotProxyWorkflowSession(
            manager,
            active=manager_module.ActiveSession("session", 10, 20, 50),
            guild=SimpleNamespace(id=10),
            moderator=SimpleNamespace(id=20),
            launcher=SimpleNamespace(),
            thread=SimpleNamespace(id=50, edit=mock.AsyncMock()),
            dashboard=SimpleNamespace(id=60, edit=mock.AsyncMock()),
            draft=manager_module.BotProxyDraft(),
        )
        session._input_interaction = prompt

        await session.finish(workflow.SessionStatus.CANCELLED)

        self.assertEqual(session._terminal.status, workflow.SessionStatus.CANCELLED)
        manager.store.remove_active_session.assert_awaited_once_with("session")
        reporter.assert_awaited_once()

    async def test_undelivered_moderation_log_reports_operational_error(self) -> None:
        reporter = mock.AsyncMock()
        moderation_log = mock.AsyncMock(return_value=False)
        manager = manager_module.BotProxyWorkflowManager(
            bot=SimpleNamespace(),
            config=SimpleNamespace(),
            store=SimpleNamespace(),
            moderation_log=moderation_log,
            error_reporter=reporter,
        )
        session = SimpleNamespace(
            guild=SimpleNamespace(id=10),
            thread=SimpleNamespace(id=50),
            dashboard=SimpleNamespace(id=60),
            draft=manager_module.BotProxyDraft(
                destination=manager_module.ProxyDestination(10, 30),
                content="Hello",
                identity=workflow.ProxyIdentity(
                    manager_module.IdentityType.CHARACTER,
                    display_name="Guide",
                    preset_name="guide",
                    avatar_sha256="abc123",
                ),
            ),
        )
        moderator = SimpleNamespace(id=20, mention="<@20>")
        message = SimpleNamespace(
            id=70,
            jump_url="https://discord.com/channels/10/30/70",
        )

        await manager.log_publication(session, moderator, message)

        metadata = moderation_log.await_args.args[1]
        self.assertIn("<@20> sent Bot Proxy as Guide", metadata)
        self.assertNotIn("Character preset", metadata)
        self.assertNotIn("Avatar digest", metadata)
        self.assertLessEqual(len(metadata.splitlines()), 2)
        reporter.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
