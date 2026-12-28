import asyncio
import time
import unittest
from datetime import datetime, timedelta, timezone
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from tests.harness import permission_context
from tests.test_chatchart import load_nhmisc_module

nhmisc = load_nhmisc_module()
reminders = nhmisc.reminders
GUILD = 181078474394566657


class ReminderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "reminders.sqlite"
        self.queue = reminders.ReminderQueue(self.path)
        self.queue.open()
        self.addCleanup(self.queue.close)
        await self.queue.initialize()
        self.user = SimpleNamespace(id=42, mention="<@42>")
        self.permissions = SimpleNamespace(view_channel=True, read_message_history=True, send_messages=True)
        self.channel = SimpleNamespace(
            id=80, send=AsyncMock(), permissions_for=lambda _: self.permissions, get_partial_message=Mock()
        )
        self.guild = SimpleNamespace(
            id=GUILD, unavailable=False, me=object(), get_member=Mock(return_value=self.user),
            get_channel_or_thread=Mock(return_value=self.channel),
        )
        self.cog = object.__new__(nhmisc.NHMisc)
        self.cog.bot = SimpleNamespace(
            wait_until_ready=AsyncMock(), get_guild=Mock(return_value=self.guild),
            cog_disabled_in_guild=AsyncMock(return_value=False),
        )
        self.cog._reminders = self.queue
        self.ctx = permission_context(manage_messages=False)
        self.ctx.bot = self.cog.bot
        self.ctx.author = self.user
        self.ctx.guild = self.guild
        self.ctx.channel = self.channel
        self.ctx.clean_prefix = "?"
        self.ctx.send = AsyncMock()
        self.ctx.message = SimpleNamespace(
            id=123, type=reminders.discord.MessageType.reply, attachments=[],
            reference=SimpleNamespace(message_id=101, channel_id=80),
            created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        self.item = reminders.Reminder(123, GUILD, 80, 101, 42, 1)
        mentions = Mock(side_effect=lambda **kwargs: kwargs)
        mentions_patch = patch.object(reminders.discord, "AllowedMentions", mentions)
        mentions_patch.start()
        self.addCleanup(mentions_patch.stop)

    async def test_reply_survives_reload_and_pings_only_requester(self):
        self.assertTrue(await nhmisc.NHMisc.remindme.can_run(self.ctx))
        with patch.object(reminders.commands, "parse_timedelta", return_value=timedelta(days=3), create=True):
            await self.cog.remindme(self.ctx, duration="3d")
        due = int((self.ctx.message.created_at + timedelta(days=3)).timestamp())
        self.assertIn(f"<t:{due}:R>", self.ctx.send.await_args.args[0])
        self.queue.close()
        reopened = reminders.ReminderQueue(self.path)
        await reopened.initialize()
        item = reopened._next()
        self.assertEqual(item, self.item._replace(due=due))
        await reopened._process(self.cog, item)
        self.channel.get_partial_message.assert_called_once_with(101)
        partial = self.channel.get_partial_message.return_value
        partial.to_reference.assert_called_once_with(fail_if_not_exists=True)
        self.channel.send.assert_awaited_once_with(
            "<@42> You asked me to remind you about this",
            reference=partial.to_reference.return_value,
            allowed_mentions={"users": [self.user], "roles": False, "everyone": False, "replied_user": False},
            nonce="123",
        )
        self.assertIsNone(reopened._next())

    async def test_non_reply_and_cross_channel_reference_do_not_schedule(self):
        for ref in (None, SimpleNamespace(message_id=101, channel_id=99)):
            self.ctx.message.reference = ref
            await self.cog.remindme(self.ctx, duration="3d")
            self.assertIn("?remindme <duration>", self.ctx.send.await_args.args[0])
        self.assertIsNone(self.queue._next())

    async def test_limit_is_atomic_and_deletion_scoped(self):
        results = await asyncio.gather(*(
            self.queue.add(self.item._replace(command_id=i)) for i in range(reminders.MAX_PENDING + 1)
        ))
        self.assertEqual(sum(results), reminders.MAX_PENDING)
        other = self.item._replace(user_id=99)
        self.assertTrue(await self.queue.add(other))
        await self.queue.forget_user(42)
        self.assertEqual(self.queue._next(), other)
        await self.cog.on_reminder_guild_remove(self.guild)
        self.assertIsNone(self.queue._next())

    async def test_existing_reminders_run_until_space_opens_below_three(self):
        with patch.object(reminders, "MAX_PENDING", 20):
            for command_id in range(4):
                self.assertTrue(await self.queue.add(self.item._replace(command_id=command_id)))

        with patch.object(reminders.commands, "parse_timedelta", return_value=timedelta(days=3), create=True):
            for command_id in (0, 1):
                await self.cog.remindme(self.ctx, duration="3d")
                self.assertIn("limit of 3 pending reminders", self.ctx.send.await_args.args[0])
                pending = self.queue._next()
                self.assertEqual(pending.command_id, command_id)
                await self.queue._process(self.cog, pending)
            await self.cog.remindme(self.ctx, duration="3d")
            self.assertIn("I'll ping you here", self.ctx.send.await_args.args[0])

        for command_id in (2, 3, self.ctx.message.id):
            pending = self.queue._next()
            self.assertEqual(pending.command_id, command_id)
            await self.queue._process(self.cog, pending)
        self.assertIsNone(self.queue._next())
        self.assertEqual(self.channel.send.await_count, 5)

    async def test_rechecks_access_and_deletion_after_waiting_for_admission(self):
        for change in ("access", "leave", "forget"):
            with self.subTest(change=change):
                await self.queue.add(self.item)
                self.permissions.view_channel = True
                self.guild.get_member.return_value = self.user

                async def admit(priority, channel_id, publish, change=change):
                    self.assertEqual(channel_id, 80)
                    if change == "access":
                        self.permissions.view_channel = False
                    elif change == "leave":
                        self.guild.get_member.return_value = None
                    else:
                        await self.queue.forget_user(42)
                    await publish()

                self.cog.bot._nh_discord_admission = SimpleNamespace(run_message=admit)
                await self.queue._process(self.cog, self.item)
                self.assertIsNone(self.queue._next())
                self.channel.send.assert_not_awaited()

    async def test_missing_original_never_sends_an_unthreaded_ping(self):
        await self.queue.add(self.item)
        with patch.object(reminders.discord, "NotFound", LookupError, create=True):
            self.channel.send.side_effect = LookupError()
            await self.queue._process(self.cog, self.item)
        self.channel.send.assert_awaited_once()
        self.assertIsNone(self.queue._next())

    async def test_archived_private_thread_requires_membership_and_an_unlocked_thread(self):
        thread = object.__new__(reminders.discord.Thread)
        thread.id = self.channel.id
        thread.is_private = lambda: True
        thread.get_partial_message = Mock()
        thread.fetch_member = AsyncMock()
        thread.send = AsyncMock()
        thread.permissions_for = lambda _: SimpleNamespace(
            view_channel=True, read_message_history=True, manage_threads=False,
            send_messages=False, send_messages_in_threads=True,
        )
        self.guild.get_channel_or_thread.return_value = None
        self.guild.fetch_channel = AsyncMock(return_value=thread)
        thread.locked = True
        await self.queue.add(self.item)
        await self.queue._process(self.cog, self.item)
        thread.send.assert_not_awaited()
        thread.locked = False
        thread.fetch_member.side_effect = LookupError()
        with patch.object(reminders.discord, "NotFound", LookupError, create=True):
            await self.queue.add(self.item)
            await self.queue._process(self.cog, self.item)
        thread.fetch_member.assert_awaited_with(42)
        thread.send.assert_not_awaited()
        thread.fetch_member.side_effect = None
        await self.queue.add(self.item)
        await self.queue._process(self.cog, self.item)
        thread.send.assert_awaited_once()
        self.channel.send.assert_not_awaited()

    async def test_unavailable_message_history_is_reported_at_creation(self):
        self.permissions.read_message_history = False
        await self.cog.remindme(self.ctx, duration="3d")
        self.assertIn("read message history", self.ctx.send.await_args.args[0])
        self.assertIsNone(self.queue._next())

    async def test_server_outage_does_not_block_other_reminders(self):
        await self.queue.add(self.item)
        self.guild.unavailable = True
        with patch.object(reminders.discord, "NotFound", LookupError, create=True), patch.object(
            reminders.discord, "RateLimited", TimeoutError, create=True
        ):
            await self.queue._process(self.cog, self.item)
        retry = self.queue._next()
        self.assertEqual(retry.retries, 1)
        self.assertGreater(retry.due, time.time())
        earlier = self.item._replace(command_id=234)
        await self.queue.add(earlier)
        self.assertEqual(self.queue._next(), earlier)

    async def test_recovers_after_a_long_outage_and_bounds_retries(self):
        await self.queue.add(self.item)
        self.guild.unavailable = True
        with patch.object(reminders.discord, "NotFound", LookupError, create=True), patch.object(
            reminders.discord, "RateLimited", TimeoutError, create=True
        ):
            for attempt in range(5):
                item = self.queue._next()
                self.assertEqual(item.retries, attempt)
                await self.queue._process(self.cog, item)
            self.guild.unavailable = False
            await self.queue._process(self.cog, self.queue._next())
            self.channel.send.assert_awaited_once()
            self.assertIsNone(self.queue._next())
            self.guild.unavailable = True
            exhausted = self.item._replace(retries=len(reminders.OUTAGE_RETRY_MINUTES))
            await self.queue.add(exhausted)
            with self.assertLogs("red.NHMisc", level="WARNING"):
                await self.queue._process(self.cog, exhausted)
            self.assertIsNone(self.queue._next())

    async def test_worker_wakes_for_earlier_deadline_and_finishes_delivery_before_shutdown(self):
        later = self.item._replace(command_id=456, due=int(time.time()) + 3600)
        await self.queue.add(later)
        sent = asyncio.Event()
        self.channel.send.side_effect = lambda *a, **kw: sent.set()
        ready = asyncio.Event()
        self.cog.bot.wait_until_ready.side_effect = ready.set
        worker = asyncio.create_task(self.queue.run(self.cog))
        try:
            await asyncio.wait_for(ready.wait(), 2)
            await self.queue.add(self.item)
            await asyncio.wait_for(sent.wait(), 2)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        self.assertEqual(self.queue._next(), later)

    async def test_real_red_arguments_and_usage(self):
        try:
            import_module("redbot.core.bot")
            real = import_module("NHCogs.nhmisc.nhmisc")
            view = import_module("discord.ext.commands.view").StringView
        except ImportError:
            self.skipTest("Requires Red and discord.py")
        command = real.NHMisc.remindme.copy()
        command.cog = self.cog
        self.ctx.command = command
        self.ctx.message.type = real.discord.MessageType.reply
        for arguments in ("", " 0s", " 366d", " tomorrow", " 3d more", " 3d"):
            self.ctx.view = view(arguments)
            await command._parse_arguments(self.ctx)
            await command.callback(*self.ctx.args, **self.ctx.kwargs)
            reply = self.ctx.send.await_args.args[0]
            if not arguments:
                self.assertIn("?remindme <duration>", reply)
            elif arguments == " 3d":
                self.assertIn("I'll ping you here", reply)
            else:
                self.assertIn("365 days", reply)
                self.assertIsNone(self.queue._next())
