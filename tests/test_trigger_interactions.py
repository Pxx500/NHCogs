"""Run against Red's command parser and discord.py with local Discord objects."""

import sys
import unittest
from contextlib import AsyncExitStack
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

if "redbot" in sys.modules and sys.modules["redbot"].__spec__ is None:
    raise unittest.SkipTest("These interaction tests require the real Red-DiscordBot module")
if find_spec("redbot") is None:
    raise unittest.SkipTest("These interaction tests require Red-DiscordBot")

import discord
from discord.ext.commands import Bot
from discord.ext.commands.view import StringView
from redbot.core import commands

from NHCogs.trigger import MessageTriggers
from NHCogs.trigger.rules import Rule


class TriggerInteractionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stack = AsyncExitStack()
        self.addAsyncCleanup(stack.aclose)
        self.bot = await stack.enter_async_context(
            Bot(command_prefix="!", intents=discord.Intents.none())
        )
        config = Mock()
        config.all_guilds = AsyncMock(return_value={})
        config.guild.return_value.catalog.set = AsyncMock()
        with patch("NHCogs.trigger.cog.Config.get_conf", return_value=config):
            self.cog = MessageTriggers(self.bot, Mock())
        await self.bot.add_cog(self.cog)
        self.guild = Mock()
        self.guild.id = 1
        self.channel = Mock(spec=discord.TextChannel)
        self.channel.id = 42
        self.channel.guild = self.guild
        message = Mock(spec=discord.Message)
        message.attachments = []
        message.guild = self.guild
        message.channel = self.channel
        self.ctx = commands.Context(message=message, bot=self.bot, prefix="!", view=StringView(""))
        self.ctx.send = AsyncMock()

    async def test_invalid_cooldown_from_prefix_parser_leaves_settings_intact(self):
        catalog = self.cog.catalog(self.guild)
        catalog.set_cooldowns(10, 60)
        cmd = self.bot.get_command("trigger cooldown")
        self.ctx.command = cmd
        for arguments in ("86401 0", "0 -1", "0 0.5"):
            with self.subTest(arguments=arguments):
                self.ctx.view = StringView(arguments)
                self.ctx.send.reset_mock()
                with self.assertRaises(commands.BadArgument) as caught:
                    await cmd._parse_arguments(self.ctx)
                with patch.object(self.bot, "dispatch"):
                    await cmd.dispatch_error(self.ctx, caught.exception)
                self.ctx.send.assert_awaited_once()
                self.assertEqual(
                    self.ctx.send.await_args.args,
                    ("Enter whole seconds from 0 to 86400 for both cooldowns",),
                )
                self.assertEqual((catalog.any_reply, catalog.same_trigger), (10, 60))

    async def invoke_setting(self, name, arguments=""):
        cmd = self.bot.get_command(f"trigger {name}")
        self.ctx.command = cmd
        self.ctx.view = StringView(arguments)
        self.ctx.send.reset_mock()
        await cmd._parse_arguments(self.ctx)
        await cmd.callback(*self.ctx.args, **self.ctx.kwargs)

    async def test_bare_settings_read_saved_values_without_writing(self):
        await self.invoke_setting("cooldown", "10 60")
        self.guild.get_channel.return_value = self.channel
        self.channel.mention = "<#42>"
        await self.invoke_setting("global-filter", "whitelist add 42")
        with patch.object(self.cog, "change", new_callable=AsyncMock) as change:
            await self.invoke_setting("cooldown")
            self.assertEqual(
                self.ctx.send.await_args.args[0].splitlines(),
                [
                    "Between any trigger replies in a channel: 10 s",
                    "Between repeats of the same trigger in a channel: 60 s",
                ],
            )
            await self.invoke_setting("global-filter")
            self.assertEqual(
                self.ctx.send.await_args.args[0].splitlines(),
                [
                    "Server whitelist: <#42>",
                    "Server blacklist: No channels",
                ],
            )
            self.ctx.send_help = AsyncMock()
            for name, arguments in (("cooldown", "0"), ("global-filter", "blacklist remove")):
                await self.invoke_setting(name, arguments)
                self.ctx.send_help.assert_awaited()
                self.ctx.send_help.reset_mock()
            change.assert_not_awaited()

    async def test_failed_editor_cleanup_reports_once(self):
        forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "denied")
        thread = self.channel.create_thread.return_value
        thread.send = AsyncMock(side_effect=forbidden)
        thread.edit = AsyncMock(side_effect=forbidden)
        await self.cog.open_editor(self.ctx, Rule())
        self.ctx.send.assert_awaited_once()
        self.assertEqual(
            self.ctx.send.await_args.args,
            ("Could not open the editor. Check my thread permissions",),
        )
        self.cog.support.schedule_error.assert_called_once()
        self.assertFalse(self.cog.editors)

    async def test_last_channel_warning_and_recoverable_server_filter(self):
        catalog = self.cog.catalog(self.guild)
        catalog.change_filter("whitelist", 42, add=True)
        for name, enabled in (("active", True), ("paused", False)):
            catalog.save(
                Rule(name=name, phrase=name, response=name, channels=(42,), enabled=enabled)
            )
        log = self.cog.support.send_configured_log = AsyncMock()
        self.guild.get_channel.return_value = None
        await self.cog.on_guild_channel_delete(self.channel)
        await self.cog.on_guild_channel_delete(self.channel)
        log.assert_awaited_once_with(
            self.guild,
            "moderation_log_channel",
            "Trigger `active` (id:1) was disabled because the last channel on its whitelist was deleted",
            require_private=True,
        )
        self.assertTrue(
            all(
                not r.enabled and not r.channels
                for r in self.cog.catalog(self.guild).rules.values()
            )
        )
        await self.cog.status(self.ctx)
        self.assertIn("Server whitelist: `42`", self.ctx.send.await_args.args[0])
        await self.cog.change_filter(self.ctx, "whitelist", "remove", "42")
        self.assertFalse(self.cog.catalog(self.guild).whitelist)

    async def test_expired_delete_prompt_removes_buttons_and_keeps_rule(self):
        rule = self.cog.catalog(self.guild).save(Rule(name="map", phrase="map", response="here"))
        message = self.ctx.send.return_value
        await self.cog.remove(self.ctx, rule.name)
        prompt = self.ctx.send.await_args.kwargs["view"]
        await prompt.on_timeout()
        message.edit.assert_awaited_once_with(content="Deletion cancelled", view=None)
        self.assertEqual(self.cog.catalog(self.guild).resolve(rule.name), rule)
