from __future__ import annotations

import importlib
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_NAME = "NHCogs"
PACKAGE_PATH = ROOT / PACKAGE_NAME
GITHUBTICKETS_PACKAGE_NAME = f"{PACKAGE_NAME}.githubtickets"
GITHUBTICKETS_PACKAGE_PATH = PACKAGE_PATH / "githubtickets"


def _install_discord_stub():
    discord = types.ModuleType("discord")
    ui = types.ModuleType("discord.ui")

    class ButtonStyle:
        primary = "primary"
        secondary = "secondary"
        success = "success"
        danger = "danger"

    class View:
        def __init__(self, *, timeout=None):
            self.timeout = timeout
            self.children = []

        def add_item(self, item):
            self.children.append(item)

    class Button:
        def __init__(self, *, label, style, custom_id):
            self.label = label
            self.style = style
            self.custom_id = custom_id
            self.callback = None

    class Select:
        def __init__(self, *, placeholder, options):
            self.placeholder = placeholder
            self.options = options
            self.values = []

    ui.Select = Select
    discord.SelectOption = types.SimpleNamespace
    ui.View = View
    ui.Button = Button
    discord.ui = ui
    discord.ButtonStyle = ButtonStyle
    discord.Interaction = type("Interaction", (), {})
    sys.modules["discord"] = discord
    sys.modules["discord.ui"] = ui
    if "redbot.core" not in sys.modules:
        redbot = types.ModuleType("redbot")
        redbot_core = types.ModuleType("redbot.core")
        redbot_commands = types.ModuleType("redbot.core.commands")
        redbot_commands.Context = type("Context", (), {})
        redbot_core.commands = redbot_commands
        redbot.core = redbot_core
        sys.modules["redbot"] = redbot
        sys.modules["redbot.core"] = redbot_core
        sys.modules["redbot.core.commands"] = redbot_commands
    return discord


discord = _install_discord_stub()


def _load_ticket_views():
    package = sys.modules.get(PACKAGE_NAME)
    if package is None:
        package = types.ModuleType(PACKAGE_NAME)
        package.__path__ = [str(PACKAGE_PATH)]
        sys.modules[PACKAGE_NAME] = package

    githubtickets_package = sys.modules.get(GITHUBTICKETS_PACKAGE_NAME)
    if githubtickets_package is None:
        githubtickets_package = types.ModuleType(GITHUBTICKETS_PACKAGE_NAME)
        githubtickets_package.__path__ = [str(GITHUBTICKETS_PACKAGE_PATH)]
        sys.modules[GITHUBTICKETS_PACKAGE_NAME] = githubtickets_package

    return importlib.import_module(f"{GITHUBTICKETS_PACKAGE_NAME}.ticket_views")


ticket_views = _load_ticket_views()


class FakeResponse:
    def __init__(self):
        self.defer_calls = 0
        self.messages = []

    async def defer(self):
        self.defer_calls += 1

    async def send_message(self, content, *, ephemeral):
        self.messages.append((content, ephemeral))


class FakeInteraction:
    def __init__(self):
        self.response = FakeResponse()
        self.client = types.SimpleNamespace()
        self.followup = types.SimpleNamespace(send=mock.AsyncMock())


class TicketControlsTests(unittest.IsolatedAsyncioTestCase):
    def actions(self, result=None):
        calls = []
        action_result = result or types.SimpleNamespace(success=True, response=None)

        def action(name):
            async def callback(public_token, actor):
                calls.append((name, public_token, actor))
                if isinstance(action_result, Exception):
                    raise action_result
                return action_result

            return callback

        return calls, {
            "claim": action("claim"),
            "decline": action("decline"),
            "unassign": action("unassign"),
        }

    def view(self, *, claimed, result=None):
        actor = object()
        actor_interactions = []
        calls, actions = self.actions(result)

        def actor_factory(interaction):
            actor_interactions.append(interaction)
            return actor

        view = ticket_views.TicketControls(
            321,
            "opaque-ticket-token",
            support=mock.Mock(report_operational_error=mock.AsyncMock()),
            guild_id=10,
            claimed=claimed,
            actor_factory=actor_factory,
            **actions,
        )
        return view, actor, actor_interactions, calls

    def test_open_and_claimed_controls_have_exact_order_styles_and_stable_ids(self):
        open_view, *_ = self.view(claimed=False)
        claimed_view, *_ = self.view(claimed=True)

        self.assertIsNone(open_view.timeout)
        self.assertEqual(
            [(button.label, button.style, button.custom_id) for button in open_view.children],
            [
                ("Assign", discord.ButtonStyle.primary, "githubtickets:opaque-ticket-token:claim"),
                ("Decline", discord.ButtonStyle.secondary, "githubtickets:opaque-ticket-token:decline"),
            ],
        )
        self.assertIsNone(claimed_view.timeout)
        self.assertEqual(
            [(button.label, button.style, button.custom_id) for button in claimed_view.children],
            [
                ("Assign", discord.ButtonStyle.primary, "githubtickets:opaque-ticket-token:claim"),
                ("Unassign", discord.ButtonStyle.secondary, "githubtickets:opaque-ticket-token:unassign"),
            ],
        )

    async def test_each_button_routes_ticket_and_cached_actor_then_stays_quiet_on_success(self):
        open_view, actor, open_actor_interactions, open_calls = self.view(claimed=False)
        claimed_view, claimed_actor, claimed_actor_interactions, claimed_calls = self.view(
            claimed=True
        )

        open_interactions = [FakeInteraction() for _button in open_view.children]
        for button, interaction in zip(open_view.children, open_interactions, strict=True):
            await button.callback(interaction)

        claimed_interactions = [FakeInteraction() for _button in claimed_view.children]
        for button, interaction in zip(claimed_view.children, claimed_interactions, strict=True):
            await button.callback(interaction)

        self.assertEqual(
            open_calls,
            [
                ("claim", "opaque-ticket-token", actor),
                ("decline", "opaque-ticket-token", actor),
            ],
        )
        self.assertEqual(
            claimed_calls,
            [
                ("claim", "opaque-ticket-token", claimed_actor),
                ("unassign", "opaque-ticket-token", claimed_actor),
            ],
        )
        self.assertEqual(open_actor_interactions, open_interactions)
        self.assertEqual(claimed_actor_interactions, claimed_interactions)
        for interaction in (*open_interactions, *claimed_interactions):
            self.assertEqual(interaction.response.defer_calls, 1)
            self.assertEqual(interaction.response.messages, [])

    async def test_failed_action_returns_only_ticket_result_response_ephemerally(self):
        result = types.SimpleNamespace(success=False, unassign_choices=(), response="This ticket is no longer active")
        view, _actor, actor_interactions, calls = self.view(claimed=False, result=result)
        interaction = FakeInteraction()

        await view.children[0].callback(interaction)

        self.assertEqual([name for name, _ticket_id, _actor in calls], ["claim"])
        self.assertEqual(actor_interactions, [interaction])
        self.assertEqual(interaction.response.defer_calls, 1)
        self.assertEqual(interaction.response.messages, [])
        interaction.followup.send.assert_awaited_once_with(
            "This ticket is no longer active",
            ephemeral=True,
        )

    async def test_ephemeral_unassign_select_uses_fresh_actor_and_selected_id(self):
        choices = tuple(
            types.SimpleNamespace(user_id=uid, github_username=f"dev{uid}") for uid in (41, 42)
        )
        result = types.SimpleNamespace(success=False, response=None, unassign_choices=choices)
        view, actor, interactions, _ = self.view(claimed=True, result=result)
        interaction = FakeInteraction()
        interaction.guild = None
        await view.children[1].callback(interaction)
        reply = interaction.followup.send.await_args
        self.assertTrue(reply.kwargs["ephemeral"])
        select = reply.kwargs["view"].children[0]
        self.assertEqual([o.value for o in select.options], ["41", "42"])
        select.values = ["42"]
        view._unassign = mock.AsyncMock(return_value=types.SimpleNamespace(success=True))
        click = FakeInteraction()
        await select.callback(click)
        view._unassign.assert_awaited_once_with("opaque-ticket-token", actor, selected_id=42)
        self.assertEqual(interactions, [interaction, click])
        self.assertEqual(click.response.defer_calls, 1)

    async def test_unexpected_action_failure_is_logged_and_accepted_ephemerally(self):
        view, _actor, _actor_interactions, _calls = self.view(
            claimed=False,
            result=RuntimeError("controlled callback failure"),
        )
        interaction = FakeInteraction()

        with self.assertLogs(ticket_views.log, level="ERROR"):
            await view.children[0].callback(interaction)

        view._support.report_operational_error.assert_awaited_once()
        self.assertEqual(view._support.report_operational_error.await_args.kwargs["guild_id"], 10)

        interaction.followup.send.assert_awaited_once_with(
            ticket_views.presentation.COULD_NOT_COMPLETE_ACTION,
            ephemeral=True,
        )
