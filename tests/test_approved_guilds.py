"""NHCogs works only in approved servers and direct messages."""

import ast
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from NHCogs import approved_guilds
from tests.harness import _Bot, _isolated_honeypot_modules, _operational_support

GTNH = 181078474394566657
FOREIGN = 978241510866837575
SOURCE = Path(__file__).parents[1] / "NHCogs"


def guild(guild_id):
    value = approved_guilds.discord.Guild()
    value.id = guild_id
    return value


class ApprovedGuildTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        patcher = mock.patch.object(approved_guilds, "APPROVED_GUILD_IDS", frozenset({GTNH}))
        patcher.start()
        self.addCleanup(patcher.stop)


class GateTests(ApprovedGuildTestCase):
    async def test_listeners_ignore_other_servers(self):
        calls = []

        class Cog:
            __cog_listeners__ = [
                ("on_message", "on_message"),
                ("on_member_ban", "on_case_ban"),
                ("on_guild_remove", "on_guild_remove"),
                ("on_ready", "on_ready"),
            ]

            async def on_message(self, message):
                calls.append(message)

            async def on_case_ban(self, server, user):
                calls.append((server, user))

            async def on_guild_remove(self, server):
                calls.append(server)

            async def on_ready(self):
                calls.append("ready")

        cog = Cog()
        approved_guilds.gate_listeners(cog)
        for source in (
            SimpleNamespace(guild=guild(FOREIGN)),
            SimpleNamespace(guild_id=FOREIGN),
        ):
            await cog.on_message(source)
        await cog.on_case_ban(guild(FOREIGN), "user")
        self.assertEqual(calls, [])

        accepted = [
            SimpleNamespace(guild=guild(GTNH)),
            SimpleNamespace(guild_id=GTNH),
            SimpleNamespace(guild=None),
        ]
        for source in accepted:
            await cog.on_message(source)
        await cog.on_case_ban(home := guild(GTNH), "user")
        await cog.on_guild_remove(left := guild(FOREIGN))
        await cog.on_ready()
        self.assertEqual(calls, [*accepted, (home, "user"), left, "ready"])

    async def test_commands_are_limited_without_touching_other_cogs(self):
        ours = type("Ours", (), {"__module__": "NHCogs.nhmisc.nhmisc"})()
        other = type("Other", (), {"__module__": "redbot.cogs.admin.admin"})()
        for cog, server, allowed in (
            (ours, guild(FOREIGN), False),
            (ours, guild(GTNH), True),
            (ours, None, True),
            (other, guild(FOREIGN), True),
            (None, guild(FOREIGN), True),
        ):
            with self.subTest(cog=cog, server=server):
                ctx = SimpleNamespace(cog=cog, guild=server)
                self.assertIs(await approved_guilds.command_allowed(ctx), allowed)

    async def test_persistent_views_keep_their_own_check(self):
        own_check = mock.AsyncMock(return_value=False)
        view = SimpleNamespace(interaction_check=own_check)
        bot = mock.Mock()
        approved_guilds.add_persistent_view(bot, view, message_id=5)
        bot.add_view.assert_called_once_with(view, message_id=5)

        self.assertFalse(await view.interaction_check(SimpleNamespace(guild_id=FOREIGN)))
        own_check.assert_not_awaited()
        self.assertFalse(await view.interaction_check(SimpleNamespace(guild_id=GTNH)))
        own_check.return_value = True
        self.assertTrue(await view.interaction_check(SimpleNamespace(guild_id=GTNH)))
        self.assertTrue(await view.interaction_check(SimpleNamespace(guild_id=None)))

    async def test_honeypot_menu_rejects_other_servers(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            cog = honeypot.Honeypot(_Bot(), _operational_support())
            (check,) = cog._manual_punishment.context_menu.checks
            self.assertFalse(await check(SimpleNamespace(guild_id=FOREIGN)))
            self.assertTrue(await check(SimpleNamespace(guild_id=GTNH)))

    def test_background_work_and_views_go_through_the_shared_helpers(self):
        # Erasing a user's data must also reach servers that are no longer approved
        erasure = {"red_delete_data_for_user", "redact_user_context", "delete_user_data"}
        found = []
        for path in SOURCE.rglob("*.py"):
            if path.name == "approved_guilds.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            allowed = {
                id(node)
                for function in ast.walk(tree)
                if getattr(function, "name", None) in erasure
                for node in ast.walk(function)
            }
            for node in ast.walk(tree):
                if not isinstance(node, ast.Attribute) or id(node) in allowed:
                    continue
                owner = ast.unparse(node.value)
                if owner.split(".")[-1] == "bot" and node.attr in {"guilds", "add_view"}:
                    found.append(f"{path.relative_to(SOURCE)}:{node.lineno} {ast.unparse(node)}")
        self.assertEqual(found, [])
