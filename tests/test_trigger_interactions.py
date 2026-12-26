"""Run against Red's command parser and discord.py with local Discord objects."""

import asyncio
import json
import sys
import unittest
from contextlib import AsyncExitStack
from dataclasses import replace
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
        config.migrate_from_red_config = AsyncMock()
        settings_store = Mock(initialize=AsyncMock(), namespace=Mock(return_value=config))
        with (
            patch("NHCogs.trigger.cog.Config.get_conf", return_value=config),
            patch("NHCogs.trigger.cog.cog_data_path"),
            patch("NHCogs.trigger.cog.resolve_settings_store", return_value=settings_store),
        ):
            self.cog = MessageTriggers(self.bot, Mock(bot=self.bot))
        await self.bot.add_cog(self.cog)
        self.guild = Mock()
        self.guild.id = 1
        self.guild.filesize_limit = 10_485_760
        self.channel = Mock(spec=discord.TextChannel)
        self.channel.id = 42
        self.channel.type = discord.ChannelType.text
        self.channel.guild = self.guild
        message = Mock(spec=discord.Message)
        message.attachments = []
        message.guild = self.guild
        message.channel = self.channel
        self.ctx = commands.Context(message=message, bot=self.bot, prefix="!", view=StringView(""))
        self.ctx.send = AsyncMock()
        self.ctx.send_help = AsyncMock()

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
        self.channel.mention = f"<#{self.channel.id}>"
        self.channel.id = 123456789012345678
        await self.invoke_setting("global-filter whitelist add", "<#123456789012345678>")
        with patch.object(self.cog, "change", new_callable=AsyncMock) as change:
            await self.invoke_setting("cooldown")
            self.assertEqual(
                self.ctx.send.await_args.args[0].splitlines(),
                [
                    "Between any trigger replies in a channel: 10 s",
                    "Between repeats of the same trigger in a channel: 60 s",
                    "`!trigger cooldown <any_reply> <same_trigger>`",
                ],
            )
            await self.invoke_setting("global-filter")
            values, overview = self.ctx.send.await_args_list
            self.assertIn(f"Server whitelist: {self.channel.mention}", values.args[0])
            self.assertIn("Server blacklist: No channels", values.args[0])
            choices = overview.kwargs["embed"].fields[0].value
            self.assertIn("!trigger global-filter blacklist`", choices)
            self.assertNotIn("blacklist remove", choices)
            with self.assertRaises(commands.MissingRequiredArgument):
                await self.invoke_setting("cooldown", "0")
            with self.assertRaises(commands.MissingRequiredArgument):
                await self.invoke_setting("global-filter blacklist remove")
            change.assert_not_awaited()

    async def test_root_summary_and_cooldown_help_use_the_live_prefix_and_saved_settings(self):
        self.ctx.prefix = "??"
        self.ctx.me.id = 100
        self.ctx.command = self.cog.trigger
        await self.cog.trigger.callback(self.cog, self.ctx)
        fields = self.ctx.send.await_args.kwargs["embed"].fields
        self.assertIn("0 enabled, 0 disabled", fields[0].value)
        self.assertIn("Server filter: off", fields[0].value)
        self.assertEqual(fields[0].value.count("0 s (off)"), 2)

        catalog = self.cog.catalog(self.guild)
        catalog.save(Rule(name="on", phrase="one", response="yes"))
        catalog.save(Rule(name="off", phrase="two", response="no", enabled=False))
        catalog.set_cooldowns(10, 60)
        for mode in ("whitelist", "blacklist"):
            catalog.change_filter(mode, 42, add=True)
            self.ctx.command = self.cog.trigger
            await self.cog.trigger.callback(self.cog, self.ctx)
            summary, menu = self.ctx.send.await_args.kwargs["embed"].fields
            self.assertIn("1 enabled, 1 disabled", summary.value)
            self.assertIn(f"Server filter: {mode} (1 channel)", summary.value)
            self.assertIn("10 s", summary.value)
            self.assertIn("60 s", summary.value)
            catalog.change_filter(mode, 42, add=False)

        read = "`??trigger cooldown`"
        write = "`??trigger cooldown <any_reply> <same_trigger>`"
        self.assertIn(read, menu.value)
        self.assertIn(write, menu.value)
        await self.invoke_setting("cooldown")
        self.assertIn(write, self.ctx.send.await_args.args[0])
        help_text = self.ctx.command.format_help_for_context(self.ctx)
        self.assertIn(read, help_text)
        self.assertIn(write, help_text)

    async def test_prefix_dispatch_shows_direct_children_and_routes_filter_actions(self):
        self.guild.text_channels = []
        self.guild.get_channel.return_value = None
        self.ctx.me.id = 100

        async def invoke(arguments):
            self.ctx.view = StringView(arguments)
            self.ctx.invoked_with = "trigger"
            self.ctx.send.reset_mock()
            self.ctx.send_help.reset_mock()
            # The test bot has no Red permission service
            with patch.object(
                commands.Command, "can_run", new_callable=AsyncMock, return_value=True
            ):
                try:
                    await self.cog.trigger.invoke(self.ctx)
                except commands.CommandError as error:
                    with patch.object(self.bot, "dispatch"):
                        await self.ctx.command.dispatch_error(self.ctx, error)
            if self.ctx.send_help.await_count:
                self.ctx.send_help.assert_awaited_once_with(self.ctx.command)
                self.ctx.send.assert_not_awaited()
                return self.ctx.send_help.await_args
            return self.ctx.send.await_args

        root = (await invoke("")).kwargs["embed"]
        overview = next(f.value for f in root.fields if f.name == "Commands")
        self.assertIn("!trigger global-filter`", overview)
        self.assertNotIn("whitelist add", overview)
        nested = (await invoke("global-filter whitelist")).kwargs["embed"]
        self.assertIn(
            "!trigger global-filter whitelist add <channel or ID>", nested.fields[0].value
        )
        self.assertEqual(
            (await invoke("global-filter whitelist add nowhere")).args,
            ("That channel does not exist",),
        )
        for name in ("global-filter whitelist add", "show", "edit", "delete"):
            self.assertEqual((await invoke(name)).args, (self.bot.get_command(f"trigger {name}"),))
        self.assertEqual(
            (await invoke("cooldown 10")).args, ("Missing required argument `same_trigger`",)
        )
        self.assertIn("0 s", (await invoke("cooldown")).args[0])

    async def test_create_opens_on_the_command_message_and_cancel_deletes_the_thread(self):
        thread = Mock(spec=discord.Thread)
        thread.guild = self.guild
        dashboard_message = Mock(spec=discord.Message)
        thread.send.return_value = dashboard_message
        self.ctx.message.create_thread.return_value = thread

        await self.invoke_setting("create")

        self.ctx.message.create_thread.assert_awaited_once_with(
            name="Trigger editor",
            auto_archive_duration=60,
        )
        self.channel.create_thread.assert_not_awaited()
        thread.add_user.assert_not_awaited()
        thread.send.assert_awaited_once()
        dashboard = thread.send.await_args.kwargs
        self.assertEqual(dashboard["embed"].title, "New trigger")
        buttons = {
            item.label: item
            for item in dashboard["view"].children
            if isinstance(item, discord.ui.Button)
        }
        self.assertIn("Save", buttons)
        self.ctx.send.assert_not_awaited()

        await buttons["Cancel"].callback(
            SimpleNamespace(response=SimpleNamespace(defer=AsyncMock()))
        )

        thread.delete.assert_awaited_once()
        dashboard_message.edit.assert_not_awaited()
        thread.edit.assert_not_awaited()
        self.assertFalse(self.cog.catalog(self.guild).rules)

    async def test_cancel_discards_and_archives_when_discord_denies_deletion(self):
        thread = Mock(spec=discord.Thread, guild=self.guild)
        thread.delete.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "denied")
        self.ctx.message.create_thread.return_value = thread
        await self.invoke_setting("create")
        editor = thread.send.await_args.kwargs["view"]
        await editor.cancel.callback(SimpleNamespace(response=SimpleNamespace(defer=AsyncMock())))
        thread.edit.assert_awaited_once_with(archived=True, locked=True)
        self.assertIn("could not be deleted", thread.send.return_value.edit.await_args.kwargs["content"])
        self.assertFalse(self.cog.editors)
        self.assertFalse(self.cog.catalog(self.guild).rules)

    async def test_save_requires_evidence_before_committing_and_deleting_the_thread(self):
        stored = self.cog.catalog(self.guild).save(Rule(name="map", phrase="map", response="old"))
        thread = Mock(spec=discord.Thread, id=123, guild=self.guild)
        self.ctx.author.id = 42
        self.ctx.message.create_thread.return_value = thread
        await self.invoke_setting("edit", "map")
        editor = thread.send.await_args.kwargs["view"]
        self.assertFalse(thread.send.await_args.kwargs["embed"].fields)
        preview = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
        await editor.preview.callback(preview)
        reply = preview.response.send_message.await_args.kwargs
        self.assertTrue(reply["ephemeral"])
        self.assertIn("old", str(reply["embed"].to_dict()))
        editor.draft = replace(editor.draft, response="new")
        interaction = SimpleNamespace(
            guild=self.guild, client=self.bot, response=SimpleNamespace(defer=AsyncMock(), is_done=lambda: True),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        log_channel = Mock(spec=discord.TextChannel, guild=self.guild)
        self.bot.get_guild = Mock(return_value=self.guild)
        self.guild.unavailable = False
        self.cog.support.require_private_log_channel = AsyncMock(return_value=log_channel)
        denied = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "denied")
        log_channel.send.side_effect = denied

        await editor.save.callback(interaction)

        self.assertEqual(self.cog.catalog(self.guild).resolve("map"), stored)
        self.assertFalse(editor.closed)
        thread.delete.assert_not_awaited()

        receipt = Mock(spec=discord.Message)
        recovery = Mock(spec=discord.Message)

        async def deliver(_content, *, file, allowed_mentions):
            self.assertEqual(allowed_mentions.to_dict(), discord.AllowedMentions.none().to_dict())
            record = json.load(file.fp)
            self.assertEqual(record["before"]["response"], "old")
            self.assertEqual(record["after"]["response"], "new")
            self.assertEqual(record["moderator_id"], 42)
            self.assertEqual(record["thread_id"], 123)
            self.assertEqual(self.cog.catalog(self.guild).resolve("map"), stored)
            return recovery if _content.startswith("Recovery copy") else receipt

        async def delete(*, reason):
            self.assertEqual(self.cog.catalog(self.guild).resolve("map").response, "new")
            self.assertIn("revision 2", receipt.edit.await_args.kwargs["content"])

        log_channel.send.side_effect = deliver
        thread.delete.side_effect = delete
        await editor.save.callback(interaction)

        thread.delete.assert_awaited_once()
        recovery.delete.assert_awaited_once()
        thread.send.assert_awaited_once()
        self.assertTrue(editor.closed)
        self.ctx.send.assert_not_awaited()

    async def test_failed_editor_cleanup_reports_once(self):
        forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "denied")
        thread = self.ctx.message.create_thread.return_value
        thread.id = 123
        thread.add_user = AsyncMock()
        thread.send = AsyncMock(side_effect=forbidden)
        thread.edit = AsyncMock(side_effect=forbidden)
        self.cog.support.report_operational_error = AsyncMock()
        with self.assertRaisesRegex(commands.UserFeedbackCheckFailure, "Check my thread permissions"):
            await self.invoke_setting("create")
        self.ctx.send.assert_not_awaited()
        self.cog.support.report_operational_error.assert_awaited_once()
        self.assertFalse(self.cog.editors)

    async def test_trigger_editor_expires_after_inactivity_instead_of_time_since_open(self):
        thread = Mock(spec=discord.Thread)
        thread.guild = self.guild
        dashboard = Mock(spec=discord.Message)
        thread.send.return_value = dashboard
        self.ctx.message.create_thread.return_value = thread
        loop = asyncio.get_running_loop()
        clock = loop.time
        elapsed = 0

        with (
            patch.object(loop, "time", side_effect=lambda: clock() + elapsed),
            patch("NHCogs.editor_threads.monotonic", side_effect=loop.time),
            patch.object(self.cog, "authorized", new=AsyncMock(return_value=True)),
        ):
            await self.invoke_setting("create")
            view = thread.send.await_args.kwargs["view"]
            elapsed += 20 * 60
            self.assertTrue(await view.interaction_check(SimpleNamespace(user=self.ctx.author)))

            elapsed += 15 * 60
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            thread.edit.assert_not_awaited()

            release = asyncio.Event()
            refreshing = asyncio.Event()

            async def delayed_edit(**_kwargs):
                refreshing.set()
                await release.wait()

            thread.edit.side_effect = delayed_edit
            check = asyncio.create_task(view.interaction_check(SimpleNamespace(user=self.ctx.author)))
            try:
                await asyncio.sleep(0)
                self.assertTrue(check.done(), "A delayed archive refresh must not block a button")
                self.assertTrue(check.result())
                await asyncio.wait_for(refreshing.wait(), 2)
            finally:
                release.set()
                await check
            await asyncio.wait_for(view.thread_activity.task, 2)
            thread.edit.assert_awaited_once_with(auto_archive_duration=1440)
            thread.edit.reset_mock()
            archived = asyncio.Event()
            thread.edit.side_effect = lambda **kwargs: archived.set()
            elapsed += 31 * 60
            await asyncio.wait_for(archived.wait(), 2)

        self.assertEqual(dashboard.edit.await_args.kwargs["content"], "Timed out")
        thread.edit.assert_awaited_once_with(archived=True, locked=True)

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
                not r.enabled and r.channels == (42,)
                for r in self.cog.catalog(self.guild).rules.values()
            )
        )
        await self.cog.status(self.ctx)
        self.assertIn("Server whitelist: `42`", self.ctx.send.await_args.args[0])
        await self.invoke_setting("global-filter whitelist remove", "42")
        self.assertFalse(self.cog.catalog(self.guild).whitelist)

    async def test_deleted_channel_allows_reply_edits_but_requires_rescoping_to_enable(self):
        catalog = self.cog.catalog(self.guild)
        catalog.save(Rule(name="atlas", phrase="map", response="Local", channels=(42,)))
        global_rule = catalog.save(Rule(name="guide", phrase="map", response="Guide"))
        self.guild.get_channel.return_value = None
        self.cog.support.send_configured_log = AsyncMock()
        await self.cog.on_guild_channel_delete(self.channel)

        local = self.cog.catalog(self.guild).resolve("atlas")
        updated = await self.cog.save(self.guild, replace(local, response="New local"))
        await self.cog.save(self.guild, replace(global_rule, response="New guide"))
        with self.assertRaisesRegex(ValueError, "Clear channels"):
            await self.cog.save(self.guild, replace(updated, enabled=True))
        self.assertEqual(self.cog.catalog(self.guild).resolve("atlas"), updated)

        thread = Mock(spec=discord.Thread, guild=self.guild)
        self.ctx.message.create_thread.return_value = thread
        await self.invoke_setting("edit", "atlas")
        editor = thread.send.await_args.kwargs["view"]
        interaction = SimpleNamespace(response=SimpleNamespace(edit_message=AsyncMock()))
        await editor.clear.callback(interaction)
        await editor.state.callback(interaction)
        with self.assertRaisesRegex(ValueError, "already exists"):
            await self.cog.save(self.guild, editor.draft)
        channel = Mock(spec=discord.TextChannel, id=43)
        self.guild.get_channel.return_value = channel
        editor.channels._values = [channel]
        await editor.channels.callback(interaction)
        await self.cog.save(self.guild, editor.draft)
        catalog = self.cog.catalog(self.guild)
        self.assertEqual(catalog.winner(43, "map").response, "New local")
        self.assertEqual(catalog.winner(44, "map").response, "New guide")

    async def test_expired_delete_prompt_removes_buttons_and_keeps_rule(self):
        rule = self.cog.catalog(self.guild).save(Rule(name="map", phrase="map", response="here"))
        message = self.ctx.send.return_value
        await self.cog.remove(self.ctx, rule.name)
        prompt = self.ctx.send.await_args.kwargs["view"]
        await prompt.on_timeout()
        message.edit.assert_awaited_once_with(content="Deletion cancelled", view=None)
        self.assertEqual(self.cog.catalog(self.guild).resolve(rule.name), rule)
