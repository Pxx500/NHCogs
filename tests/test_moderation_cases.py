import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, mock

from tests.test_nhmoderation_case_import import RedSnapshot, case
from tests.test_nhmoderation_cog import loaded_nhmoderation


class CaseCommandsTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        modules = loaded_nhmoderation()
        self.module = modules.__enter__()
        self.addCleanup(modules.__exit__, None, None, None)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "moderation.sqlite"
        self.history = self.module.NHModerationHistory(self.path)
        self.snapshot = RedSnapshot(
            guild_id=10, bot_id=99, digest="first", imported_at=self.history.utc_now(),
            cases={
                1: case(1, "ban", message=101, reason="Spam"),
                2: case(2, "unban", message=102),
                3: case(3, "smute", until=None, message=103),
                4: case(4, "sunmute", user=46),
                5: case(5, "kick", reason="Testing", message=None),
                6: case(6, "ban"),
            },
            log_settings={"mod_log": 51, "latest_case_number": 6},
            warnings={}, mutes={"42": {"member": 42, "until": None}}, mod={},
        )
        self.history._store.import_red_cases(self.snapshot)
        await self.history.initialize()

    async def test_delete_is_atomic_across_aliases_restart_and_chart_rebuild(self):
        query = self.module.BanChartQuery(10, include_automation=True)
        self.assertEqual((await self.history.get_ban_chart(query)).total_count, 2)
        original = await self.history.case_detail(10, 2)
        self.assertEqual(original["case_number"], 1)
        self.assertIsNone(await self.history.case_detail(11, 1))
        self.assertEqual(len(await self.history.member_cases(10, 42, "ban")), 2)
        self.assertFalse(await self.history.delete_case(dict(original, revision=10), 42, None))
        results = await asyncio.gather(
            self.history.delete_case(original, 42, "test"),
            self.history.delete_case(original, 43, "other"),
        )
        self.assertCountEqual(results, [True, False])
        self.assertFalse(self.history._store.import_red_cases(self.snapshot))
        history = self.module.NHModerationHistory(self.path)
        await history.initialize()
        await history.rebuild(10)
        self.assertEqual((await history.get_ban_chart(query)).total_count, 1)
        for number in (1, 2):
            self.assertIsNone(await history.case_detail(10, number))
            detail = await history.case_detail(10, number, deleted=True)
            self.assertEqual(detail["case_number"], 1)
            self.assertEqual(len(detail["events"]), 3)
        self.assertEqual(len(await history.deleted_cases(10)), 1)
        self.assertFalse(await history.deleted_cases(11))
        self.assertEqual([r["case_number"] for r in await history.member_cases(10, 42, "ban")], [6])
        pending = await history.pending_removals()
        self.assertCountEqual([row["message_id"] for row in pending], [101, 102])
        await history.finish_removal(pending[0], "removed")
        await history.finish_removal(pending[0], "failed")
        self.assertEqual(len(await history.pending_removals()), 1)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    async def test_active_unknown_and_unresolved_are_protected(self):
        self.assertEqual((await self.history.case_detail(10, 4))["status"], "unresolved")
        for number in (3, 6):
            detail = await self.history.case_detail(10, number)
            self.assertFalse(await self.history.delete_case(detail, 42, None))
        self.assertFalse(await self.history.pending_removals())
        self.assertTrue(await self.history.delete_case(await self.history.case_detail(10, 5), 42, None))
        self.assertFalse(await self.history.pending_removals())
        detail = await self.history.case_detail(10, 5, deleted=True)
        self.assertEqual(detail["publications"][0]["state"], "missing")

    async def test_confirmation_requires_same_moderator_private_channel_and_current_rights(self):
        subject = object.__new__(self.module.NHModeration)
        subject.history = self.history
        subject.case_removals = mock.Mock()
        author = SimpleNamespace(id=42)
        role = SimpleNamespace(id=10)
        perms = SimpleNamespace(manage_messages=True)
        audience = SimpleNamespace(view_channel=False)
        channel = SimpleNamespace(id=12, permissions_for=lambda who: audience if who is role else perms)
        guild = SimpleNamespace(
            id=10, default_role=role, unavailable=False, get_member=lambda uid: author,
            get_channel_or_thread=lambda cid: channel,
        )
        subject.bot = SimpleNamespace(get_guild=lambda gid: guild, get_cog=lambda name: subject)
        ctx = SimpleNamespace(author=author, channel=channel, clean_prefix="!")
        detail = await self.history.case_detail(10, 1)
        view = self.module.DeleteCaseView(subject, ctx, detail, None)
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=43), guild_id=10, channel_id=12, response=mock.AsyncMock(),
        )
        self.assertFalse(await view.interaction_check(interaction))
        interaction.user = author
        perms.manage_messages = False
        await view.confirm(interaction)
        perms.manage_messages = True
        audience.view_channel = True
        await view.confirm(interaction)
        self.assertFalse(await self.history.deleted_cases(10))
        audience.view_channel = False
        await view.confirm(interaction)
        subject.case_removals.wake.assert_called_once()
        self.assertEqual(len(await self.history.deleted_cases(10)), 1)

    async def test_prompt_edit_checks_privacy_after_scheduler_admission(self):
        module = self.module
        audience = SimpleNamespace(view_channel=False)
        channel = SimpleNamespace(id=8, permissions_for=lambda member: audience)
        guild = SimpleNamespace(id=10, default_role=object(), get_channel_or_thread=lambda cid: channel)
        ctx = SimpleNamespace(guild=guild, channel=channel)
        cog = SimpleNamespace(bot=SimpleNamespace(get_guild=lambda gid: guild))
        view = module.DeleteCaseView(cog, ctx, {}, None)
        view.prompt = mock.AsyncMock()

        async def change_visibility(priority, channel_id, operation):
            self.assertEqual(priority, module.Priority.REPLY)
            self.assertEqual(channel_id, 8)
            audience.view_channel = True
            await operation()

        with mock.patch.object(module.for_bot(cog.bot), "run_message", side_effect=change_visibility):
            await view._finish("private status")
        view.prompt.edit.assert_not_awaited()

    async def test_full_reasons_and_emoji_survive_packing(self):
        renderer = self.module.case_messages
        rows = [dict(row) for row in await self.history.member_cases(10, 42, None)]
        emoji = "<:test:123456789012345678>"
        rows[0]["reason"] = "x" * 1948 + emoji + "y" * 100
        rows[1]["reason"] = "first\nsecond"
        pages = list(renderer.pack(renderer.history_lines(rows)))
        self.assertTrue(all(len(page) <= 2000 for page in pages))
        self.assertTrue(any(emoji in page for page in pages))
        self.assertIn(rows[0]["reason"], "".join(pages))
        self.assertIn("first second", "".join(pages))
        self.assertEqual(list(renderer.pack(["a" * 1990, "b" * 20])), ["a" * 1990, "b" * 20])

    async def test_private_entry_points_accept_mentions_and_reject_public_channels(self):
        module = self.module
        subject = object.__new__(module.NHModeration)
        subject.history = self.history
        role = SimpleNamespace(id=10)
        author = SimpleNamespace(id=42)
        permissions = SimpleNamespace(view_channel=False, manage_messages=True)
        channel = SimpleNamespace(id=51, permissions_for=lambda member: permissions)
        guild = SimpleNamespace(
            id=10, unavailable=False, default_role=role, get_member=lambda uid: author,
            get_channel_or_thread=lambda cid: channel,
        )
        ctx = SimpleNamespace(
            bot=SimpleNamespace(get_guild=lambda gid: guild), author=author,
            channel=channel, guild=guild, send=mock.AsyncMock(),
        )
        await subject.read(ctx, "<@!42>", action="BAN")
        self.assertIn("Spam", ctx.send.await_args.args[0])
        self.assertNotIn("Server Mute", ctx.send.await_args.args[0])
        self.assertFalse(ctx.send.await_args.kwargs["allowed_mentions"].users)
        for invalid in ("0", "999999999999999999999", "<@&42>", "12junk"):
            with self.assertRaises((module.commands.BadArgument, module.commands.UserFeedbackCheckFailure)):
                await subject.read(ctx, invalid)
        permissions.view_channel = True
        with self.assertRaises(module.commands.UserFeedbackCheckFailure):
            await subject.nhmod_history_deleted(ctx)
        with self.assertRaises(module.commands.UserFeedbackCheckFailure):
            await subject.read(ctx, "42")
        with self.assertRaises(module.commands.UserFeedbackCheckFailure):
            await subject.case(ctx, case_id="1")
        with self.assertRaises(module.commands.UserFeedbackCheckFailure):
            await subject.delcase(ctx, "1")
        ctx.send.assert_awaited_once()

    async def test_removal_outcomes_and_guild_isolation(self):
        detail = await self.history.case_detail(10, 2)
        await self.history.delete_case(detail, 42, None)
        post = (await self.history.pending_removals())[0]
        guild = SimpleNamespace(id=10, unavailable=False)
        message = SimpleNamespace(delete=mock.AsyncMock())
        channel = SimpleNamespace(id=51, guild=guild, get_partial_message=mock.Mock(return_value=message))
        guild.get_channel_or_thread = lambda channel_id: channel
        bot = SimpleNamespace(get_guild=lambda gid: guild)
        worker = self.module.CaseRemovals(SimpleNamespace(bot=bot, history=self.history))
        self.assertEqual(await worker.remove(post), "removed")
        channel.get_partial_message.assert_called_once_with(post["message_id"])
        message.delete.side_effect = OSError("network")
        self.assertIsNone(await worker.remove(post))
        missing = self.module.discord.NotFound()
        missing.code = 10008
        message.delete.side_effect = missing
        self.assertEqual(await worker.remove(post), "absent")
        denied = self.module.discord.HTTPException()
        denied.status = 403
        message.delete.side_effect = denied
        self.assertEqual(await worker.remove(post), "failed")
        denied.status = 503
        self.assertIsNone(await worker.remove(post))
        channel.guild = SimpleNamespace(id=11)
        self.assertEqual(await worker.remove(post), "failed")
        self.assertEqual(message.delete.await_count, 5)
        bot.get_guild = lambda gid: None
        self.assertIsNone(await worker.remove(post))
