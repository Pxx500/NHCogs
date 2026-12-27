import asyncio
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from NHCogs import approved_guilds
from NHCogs.discord_admission import Priority, for_bot
from tests.test_forum_autopin import (
    ALLOWED_MENTIONS_NONE,
    FakeConfigRoot,
    FakeGuild,
    FakeTextChannel,
    UserFeedbackCheckFailure,
    discord,
    make_support,
    nhmisc,
)


class OperationalSupportTests(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_refresh_waits_for_global_limit_as_background_work(self):
        waiting = asyncio.Event()

        class GlobalLimit(asyncio.Event):
            async def wait(self):
                waiting.set()
                return await super().wait()

        resumed = GlobalLimit()
        self.bot.http = SimpleNamespace(_global_over=resumed)
        self.bot.application_info = mock.AsyncMock(return_value=SimpleNamespace(flags=None))
        gate = for_bot(self.bot)
        with mock.patch.object(gate, "run", wraps=gate.run) as run:
            refresh = asyncio.create_task(self.support._refresh_gateway_grants())
            await asyncio.wait_for(waiting.wait(), timeout=2)
            self.bot.application_info.assert_not_called()
            run.assert_awaited_once_with(Priority.BACKGROUND, self.bot.application_info)
            resumed.set()
            await asyncio.wait_for(refresh, timeout=2)
        self.bot.application_info.assert_awaited_once_with()

    async def test_fresh_gateway_grants_pause_and_restore_dependent_work(self):
        self.bot.intents = SimpleNamespace(members=True, presences=True, message_content=True)
        flags = SimpleNamespace(
            gateway_guild_members=True, gateway_guild_members_limited=False,
            gateway_presence=True, gateway_presence_limited=False,
            gateway_message_content=True, gateway_message_content_limited=False,
        )
        self.bot.application_flags = flags
        self.bot.application_info = mock.AsyncMock(return_value=SimpleNamespace(flags=flags))
        module = sys.modules[self.support.__class__.__module__]
        await self.support._refresh_gateway_grants()
        self.assertTrue(module.available(self.bot, "members"))

        denied = SimpleNamespace(**dict.fromkeys(vars(flags), False))
        self.bot.application_info.return_value = SimpleNamespace(flags=denied)
        await self.support._refresh_gateway_grants()
        self.assertFalse(module.available(self.bot, "members"))
        self.assertFalse(module.available(self.bot, "message_content"))
        self.bot.application_info.side_effect = RuntimeError("temporary API outage")
        with self.assertRaises(RuntimeError):
            await self.support._refresh_gateway_grants()
        self.assertFalse(module.available(self.bot, "members"))

        self.bot.application_info.side_effect = None
        self.bot.application_info.return_value = SimpleNamespace(flags=flags)
        await self.support._refresh_gateway_grants()
        self.assertTrue(module.available(self.bot, "members"))

    async def test_activity_survives_honeypot_absence_and_tracks_clean_shutdown(self):
        module = sys.modules[self.support.__class__.__module__].bot_activity
        start = datetime(2026, 10, 19, 12, tzinfo=timezone.utc)
        self.bot.uptime = start.replace(tzinfo=None)
        self.bot.wait_until_red_ready = mock.AsyncMock()
        sampled = asyncio.Event()
        save = self.support.config.set_raw

        async def sample(key, *, value):
            await save(key, value=value)
            sampled.set()

        with mock.patch.object(module, "datetime", wraps=datetime) as clock:
            clock.now.return_value = start + timedelta(hours=13)
            with mock.patch.object(self.support.config, "set_raw", side_effect=sample):
                await self.support.cog_load()
                await asyncio.wait_for(sampled.wait(), timeout=2)
            activity = await self.support.config.get_raw("bot_activity")
            self.assertEqual(activity["last_online"], clock.now.return_value.isoformat())
            clock.now.return_value += timedelta(seconds=30)
            task = self.support._activity_task
            await self.support.cog_unload()
            self.assertTrue(task.cancelled())
            self.bot.uptime = (clock.now.return_value + timedelta(hours=12)).replace(tzinfo=None)
            self.assertIsNone(await module.last_recovery(self.bot, self.support.config))
            self.bot.uptime += timedelta(seconds=1)
            recovered = self.bot.uptime.replace(tzinfo=timezone.utc)
            self.assertEqual(await module.last_recovery(self.bot, self.support.config), recovered)

    async def test_gateway_monitor_is_cancelled_when_support_unloads(self):
        ready = asyncio.Event()
        self.bot.wait_until_ready = mock.AsyncMock(side_effect=ready.wait)
        self.bot.application_info = mock.AsyncMock()
        await self.support.cog_load()
        task = self.support._gateway_task
        await asyncio.sleep(0)
        await self.support.cog_unload()
        self.assertTrue(task.cancelled())
        self.assertIsNone(self.support._gateway_task)
        self.bot.application_info.assert_not_awaited()

    def test_error_configuration_is_separate_from_cog_settings(self):
        old_config = FakeConfigRoot()
        common_config = FakeConfigRoot()
        support = make_support(SimpleNamespace(), old_config, error_config=common_config)

        self.assertIs(support._legacy_error_config, common_config)
        self.assertIs(support._legacy_log_config, old_config)
        self.assertIsNot(support.config, support.log_config)
        self.assertEqual(support.config.name, "OperationalSupport")
        self.assertEqual(support.log_config.name, "NHMisc")

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name)
        self.guild = FakeGuild()
        self.bot = SimpleNamespace(
            get_channel=self.guild.channels.get,
            get_guild=lambda guild_id: self.guild if guild_id == self.guild.id else None,
        )
        self.config = FakeConfigRoot()
        self.error_config = FakeConfigRoot()
        self.support = make_support(self.bot, self.config, self.path, error_config=self.error_config)
        self.addAsyncCleanup(self.support.cog_unload)

    async def test_reopening_preserves_configured_destinations_and_failure_history(self):
        settings = self.config.store_for(self.guild)
        settings.update(moderation_log_channel=42)
        self.error_config.store_for(self.guild)["error_maintainer_id"] = 73
        await self.support.cog_load()
        self.assertIsNone(await self.support.config.error_maintainer_id())
        await self.support.config.error_maintainer_id.set(97)
        await self.support.config.githubtickets_guild_id.set(self.guild.id)
        await self.support.report_operational_error(
            guild_id=self.guild.id,
            source="CustomCommands",
            action="dispatch response",
            error=RuntimeError("send failed"),
        )

        await self.support.cog_unload()
        reopened = make_support(self.bot, self.config, self.path, error_config=self.error_config)
        self.addAsyncCleanup(reopened.cog_unload)
        await reopened.cog_load()

        self.assertEqual(await reopened.log_config.guild(self.guild).moderation_log_channel(), 42)
        self.assertEqual(await reopened.config.error_maintainer_id(), 97)
        self.assertEqual(await reopened.config.githubtickets_guild_id(), self.guild.id)
        self.assertEqual(await reopened.config.guild(self.guild).error_maintainer_id(), 73)
        self.assertEqual(await reopened.operational_errors.active_count(self.guild.id), 1)
        self.assertTrue((self.path / "operational_errors.sqlite").is_file())

    async def test_guild_removal_clears_only_its_shared_reporting_data_after_reopen(self):
        other = FakeGuild(self.guild.id + 1)
        self.config.store_for(self.guild)["moderation_log_channel"] = 42
        self.error_config.store_for(self.guild).update(error_channel=51, error_maintainer_id=73)
        self.error_config.store_for(other).update(error_channel=52, error_maintainer_id=74)
        await self.support.cog_load()
        await self.support.config.error_maintainer_id.set(97)
        destination = {"guild_id": other.id, "channel_id": 888}
        await self.support.config.error_destination.set(destination)
        reporter = self.support.operational_errors
        with mock.patch.object(reporter, "_publish_alert"):
            for guild, source in (
                (self.guild, "NHModeration"), (self.guild, "NHMisc"), (other, "NHMisc")
            ):
                await reporter.report(
                    guild_id=guild.id, source=source, action="sync", error=RuntimeError("failed")
                )
        recovered = await reporter.mark_action_recovered(
            guild_id=self.guild.id, source="NHModeration", action="sync"
        )
        self.assertEqual(recovered, 1)
        self.assertEqual(await reporter.active_count(self.guild.id), 1)

        await self.support.on_guild_remove(self.guild)
        await self.support.cog_unload()
        reopened = make_support(self.bot, self.config, self.path, error_config=self.error_config)
        self.addAsyncCleanup(reopened.cog_unload)
        await reopened.cog_load()

        self.assertEqual(await reopened.config.error_maintainer_id(), 97)
        self.assertEqual(await reopened.config.error_destination(), destination)
        self.assertNotIn(self.guild.id, await reopened.config.all_guilds())
        self.assertIsNone(await self.error_config.guild(self.guild).error_channel())
        self.assertIsNone(await self.error_config.guild(self.guild).error_maintainer_id())
        self.assertEqual(await reopened.config.guild(other).error_channel(), 52)
        self.assertEqual(await reopened.config.guild(other).error_maintainer_id(), 74)
        self.assertEqual(await reopened.log_config.guild(self.guild).moderation_log_channel(), 42)
        with closing(sqlite3.connect(self.path / "operational_errors.sqlite")) as db:
            failures = db.execute("SELECT guild_id, source FROM operational_failures").fetchall()
        self.assertEqual(failures, [(other.id, "NHMisc")])

    @mock.patch.object(discord, "File")
    async def test_guild_removal_invalidates_pending_and_late_error_writes(self, _file):
        await self.support.cog_load()
        other = FakeGuild(self.guild.id + 1)
        guilds = {self.guild.id: self.guild, other.id: other}
        self.bot.get_guild = guilds.get
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = asyncio.Event()
        submit = loop.run_in_executor

        def pause_worker(executor, callback, *args):
            async def paused():
                started.set()
                await release.wait()
                return await submit(executor, callback, *args)

            return asyncio.create_task(paused())

        details = {"source": "NHMisc", "action": "sync", "error": RuntimeError("failed")}
        try:
            with mock.patch.object(loop, "run_in_executor", pause_worker):
                self.support.schedule_error(guild_id=self.guild.id, **details)
                await asyncio.wait_for(started.wait(), timeout=2)
            # A join notification can arrive after the first work was scheduled
            await self.support.on_guild_join(self.guild)
            guilds.pop(self.guild.id)
            await self.support.on_guild_remove(self.guild)
            await self.support.report_operational_error(guild_id=self.guild.id, **details)
            await self.support.report_operational_error(guild_id=other.id, **details)
            guilds[self.guild.id] = FakeGuild(self.guild.id)
            await self.support.on_guild_join(guilds[self.guild.id])
            await self.support.report_operational_error(guild_id=self.guild.id, **details)
        finally:
            release.set()
        await self.support.cog_unload()
        with closing(sqlite3.connect(self.path / "operational_errors.sqlite")) as db:
            failures = db.execute("SELECT guild_id, occurrences FROM operational_failures").fetchall()
        self.assertCountEqual(failures, [(self.guild.id, 1), (other.id, 1)])

    async def test_old_recovery_cannot_resolve_a_new_failure_after_rejoin(self):
        await self.support.cog_load()
        reporter = self.support.operational_errors
        details = {"guild_id": self.guild.id, "source": "NHModeration", "action": "sync"}
        loop = asyncio.get_running_loop()
        submit = loop.run_in_executor
        waiting = []
        release = asyncio.Event()

        def pause_worker(executor, callback, *args):
            async def paused():
                await release.wait()
                return await submit(executor, callback, *args)

            waiting.append(callback)
            return asyncio.create_task(paused())

        with mock.patch.object(reporter, "_publish_alert"):
            failure = await reporter.report(**details, error=RuntimeError("failed"))
            with mock.patch.object(loop, "run_in_executor", pause_worker):
                recovery = asyncio.gather(
                    reporter.mark_recovered(guild_id=self.guild.id, fingerprint=failure.fingerprint),
                    reporter.mark_action_recovered(**details),
                )
                await asyncio.sleep(0)
            self.assertEqual(len(waiting), 2)
            try:
                await self.support.on_guild_remove(self.guild)
                await self.support.on_guild_join(self.guild)
                await reporter.report(**details, error=RuntimeError("failed"))
            finally:
                release.set()
            self.assertEqual(await recovery, [False, 0])
            self.assertEqual(await reporter.active_count(self.guild.id), 1)

    def test_uses_the_existing_nhmisc_persistence_identity(self):
        module = sys.modules[nhmisc.OperationalSupport.__module__]
        with (
            mock.patch.object(module.Config, "get_conf", return_value=self.config) as config,
            mock.patch.object(module, "cog_data_path", return_value=self.path) as data_path,
        ):
            nhmisc.OperationalSupport(self.bot)

        config.assert_any_call(
            None,
            identifier=8597423150612235807,
            cog_name="NHMisc",
            force_registration=True,
        )
        data_path.assert_any_call(raw_name="NHMisc")
        data_path.assert_any_call(raw_name="NHCogs")

    async def test_moderation_logs_keep_private_destination_and_suppress_mentions(self):
        channel = FakeTextChannel()
        self.guild.channels[channel.id] = channel
        await self.support.log_config.guild(self.guild).moderation_log_channel.set(channel.id)

        delivered = await self.support.send_moderation_log(self.guild, "<@42> <@&73>")

        self.assertTrue(delivered)
        self.assertEqual(channel.sent[0], "<@42> <@&73>")
        self.assertIs(channel.allowed_mentions[0], ALLOWED_MENTIONS_NONE)

    async def test_public_moderation_channel_is_not_used(self):
        channel = FakeTextChannel()
        channel.permissions_for = lambda _role: SimpleNamespace(view_channel=True)
        self.guild.channels[channel.id] = channel
        await self.support.log_config.guild(self.guild).moderation_log_channel.set(channel.id)

        self.assertFalse(await self.support.send_moderation_log(self.guild, "private log"))
        self.assertEqual(channel.sent, [])

    async def test_required_error_destination_rechecks_privacy_and_bot_permissions(self):
        channel = FakeTextChannel()
        channel.permissions_for = lambda role: SimpleNamespace(
            view_channel=role is not self.guild.default_role, send_messages=True
        )
        self.guild.channels[channel.id] = channel
        await self.support.config.error_destination.set({"guild_id": self.guild.id, "channel_id": channel.id})
        self.assertIs(await self.support.require_private_error_channel(self.guild), channel)

        for public, can_send in ((True, True), (False, False)):
            with self.subTest(public=public, can_send=can_send):
                channel.permissions_for = lambda role, public=public, can_send=can_send: SimpleNamespace(
                    view_channel=public if role is self.guild.default_role else True,
                    send_messages=can_send,
                )
                with self.assertRaises(UserFeedbackCheckFailure):
                    await self.support.require_private_error_channel(self.guild)

    async def test_missing_required_error_destination_is_rejected(self):
        with self.assertRaises(UserFeedbackCheckFailure):
            await self.support.require_private_error_channel(self.guild)

    @mock.patch.object(discord, "File", mock.Mock())
    async def test_nhmisc_records_each_guild_before_configuration_and_sends_one_alert(self):
        other = FakeGuild(self.guild.id + 1)
        self.bot.guilds = [self.guild, other]
        self.bot.get_guild = {guild.id: guild for guild in self.bot.guilds}.get
        self.bot.wait_until_ready = mock.AsyncMock()
        await self.support.cog_load()
        cog = object.__new__(nhmisc.NHMisc)
        cog.bot = self.bot
        cog._support = self.support
        cog._role_analytics = SimpleNamespace(
            reconcile_enabled_guilds=mock.AsyncMock(side_effect=RuntimeError("failed"))
        )
        reporter = self.support.operational_errors
        await cog._role_analytics_startup_reconcile()
        for guild in self.bot.guilds:
            self.assertEqual(await reporter.active_count(guild.id), 1)
        channel = FakeTextChannel()
        channel.guild = other
        channel.send = mock.AsyncMock()
        other.channels[channel.id] = channel
        await self.support.config.error_destination.set({"guild_id": other.id, "channel_id": channel.id})
        await cog._role_analytics_startup_reconcile()
        channel.send.assert_awaited_once()
        self.assertNotIn("Server:", channel.send.await_args.args[0])
        with closing(sqlite3.connect(self.path / "operational_errors.sqlite")) as db:
            rows = db.execute("SELECT guild_id, occurrences FROM operational_failures").fetchall()
        self.assertCountEqual(rows, [(self.guild.id, 2), (other.id, 2)])

    async def test_global_errors_reach_only_approved_servers(self):
        self.support.config = SimpleNamespace(
            error_destination=mock.AsyncMock(side_effect=[None, {"guild_id": 2}, {"guild_id": 1}])
        )
        self.support.report_operational_error = mock.AsyncMock()
        with mock.patch.object(approved_guilds, "APPROVED_GUILD_IDS", frozenset({1})):
            for _ in range(3):
                await self.support.report_global_error(source="A", action="b", error=RuntimeError("c"))
        (call,) = self.support.report_operational_error.await_args_list
        self.assertEqual(call.kwargs["guild_id"], 1)
        self.assertTrue(call.kwargs["bot_wide"])

    async def test_undelivered_ping_notice_is_persisted_without_raising(self):
        await self.support.cog_load()

        message = await self.support.send_error_notice(
            self.guild.id,
            "Stopped tracking deleted role",
            ping=True,
        )

        self.assertIsNone(message)
        self.assertEqual(await self.support.operational_errors.active_count(self.guild.id), 1)

    async def test_notice_failure_after_rejoin_does_not_create_an_error_for_the_new_membership(self):
        await self.support.cog_load()
        channel = FakeTextChannel()
        channel.guild = self.guild
        await self.support.config.error_destination.set({"guild_id": self.guild.id, "channel_id": channel.id})
        reporter = self.support.operational_errors

        async def change_membership():
            await self.support.on_guild_remove(self.guild)
            await self.support.on_guild_join(self.guild)

        async def interrupted_send(*args, **kwargs):
            await change_membership()
            raise ConnectionError("delivery interrupted")

        channel.send = mock.AsyncMock(side_effect=interrupted_send)
        gate = for_bot(self.bot)
        run_message = gate.run_message

        async def delayed_admission(*args, **kwargs):
            await change_membership()
            return await run_message(*args, **kwargs)

        with mock.patch.object(gate, "run_message", delayed_admission):
            self.assertIsNone(await self.support.send_error_notice(
                self.guild.id, "Queued notice", ping=True, channel=channel,
            ))
        channel.send.assert_not_awaited()
        self.assertEqual(await reporter.active_count(self.guild.id), 0)

        self.assertIsNone(await self.support.config.error_destination())
        await self.support.config.error_destination.set({"guild_id": self.guild.id, "channel_id": channel.id})
        self.assertIsNone(await self.support.send_error_notice(
            self.guild.id, "In-flight notice", ping=True, channel=channel,
        ))
        channel.send.assert_awaited_once()
        self.assertEqual(await reporter.active_count(self.guild.id), 0)

    async def test_undelivered_quiet_notice_is_not_persisted(self):
        await self.support.cog_load()

        message = await self.support.send_error_notice(
            self.guild.id,
            "Achievement grant partially failed",
            ping=False,
        )

        self.assertIsNone(message)
        self.assertEqual(await self.support.operational_errors.active_count(self.guild.id), 0)

    async def test_ping_notice_failure_is_persisted_without_raising(self):
        await self.support.cog_load()
        channel = FakeTextChannel()
        channel.guild = self.guild
        channel.send = mock.AsyncMock(side_effect=discord.HTTPException("send failed"))
        self.guild.channels[channel.id] = channel
        await self.support.config.error_destination.set({"guild_id": self.guild.id, "channel_id": channel.id})

        message = await self.support.send_error_notice(
            self.guild.id,
            "Stopped tracking deleted role",
            ping=True,
            failure_action="publish deleted achievement role notice",
        )

        self.assertIsNone(message)
        self.assertEqual(await self.support.operational_errors.active_count(self.guild.id), 1)

    async def test_quiet_notice_failure_is_not_persisted(self):
        await self.support.cog_load()
        channel = FakeTextChannel()
        channel.guild = self.guild
        channel.send = mock.AsyncMock(side_effect=discord.HTTPException("send failed"))
        self.guild.channels[channel.id] = channel
        await self.support.config.error_destination.set({"guild_id": self.guild.id, "channel_id": channel.id})

        message = await self.support.send_error_notice(
            self.guild.id,
            "Achievement grant partially failed",
            ping=False,
        )

        self.assertIsNone(message)
        self.assertEqual(await self.support.operational_errors.active_count(self.guild.id), 0)

    async def test_caller_cannot_override_missing_or_changed_destination(self):
        channel = FakeTextChannel(channel_id=777)
        channel.guild = self.guild
        channel.send = mock.AsyncMock()
        await self.support.send_error_notice(self.guild.id, "Unset", channel=channel)
        await self.support.config.error_destination.set({"guild_id": self.guild.id, "channel_id": 778})
        await self.support.send_error_notice(self.guild.id, "Wrong destination", channel=channel)
        await self.support.config.error_destination.set({"guild_id": self.guild.id, "channel_id": 777})
        gate = for_bot(self.bot)
        run_message = gate.run_message

        async def change_destination(*args, **kwargs):
            await self.support.config.error_destination.clear()
            return await run_message(*args, **kwargs)

        with mock.patch.object(gate, "run_message", change_destination):
            await self.support.send_error_notice(self.guild.id, "Changed", channel=channel)
        channel.send.assert_not_awaited()

    async def test_alert_drops_an_unapproved_destination_even_for_an_approved_source(self):
        channel = FakeTextChannel()
        other = FakeGuild(self.guild.id + 1)
        channel.guild = other
        other.channels[channel.id] = channel
        channel.send = mock.AsyncMock()
        self.bot.get_guild = {self.guild.id: self.guild, other.id: other}.get
        await self.support.config.error_destination.set({"guild_id": other.id, "channel_id": channel.id})
        with mock.patch.object(approved_guilds, "APPROVED_GUILD_IDS", frozenset({self.guild.id})):
            await self.support.send_error_notice(self.guild.id, "Do not deliver")
        channel.send.assert_not_awaited()

    async def test_ping_notice_uses_the_channel_the_caller_already_resolved(self):
        await self.support.cog_load()
        channel = FakeTextChannel(channel_id=777)
        await self.support.config.error_destination.set({"guild_id": self.guild.id, "channel_id": channel.id})
        channel.guild = self.guild
        delivered = SimpleNamespace(id=9)
        channel.send = mock.AsyncMock(return_value=delivered)

        message = await self.support.send_error_notice(
            self.guild.id,
            "Sticky role DB entry needs a decision.",
            ping=False,
            channel=channel,
        )

        self.assertIs(message, delivered)
        channel.send.assert_awaited_once()

    async def test_failed_log_releases_its_channel_before_reporting_to_the_same_channel(self):
        channel = FakeTextChannel()
        channel.guild = self.guild
        channel.send = mock.AsyncMock(side_effect=[discord.HTTPException("send failed"), "delivered"])
        self.guild.channels[channel.id] = channel
        await self.support.log_config.guild(self.guild).moderation_log_channel.set(channel.id)

        async def report(**details):
            self.assertEqual(details["channel_id"], channel.id)
            await self.support.send_log_message(channel, "delivery failed", log_failure=False)

        self.support.report_operational_error = report
        sent = await asyncio.wait_for(self.support.send_moderation_log(self.guild, "private log"), timeout=2)
        self.assertFalse(sent)
        self.assertEqual([call.args[0] for call in channel.send.await_args_list],
                         ["private log", "delivery failed"])

    async def test_log_transport_failure_is_recorded_without_raising(self):
        await self.support.cog_load()
        channel = FakeTextChannel()
        channel.guild = self.guild
        channel.send = mock.AsyncMock(side_effect=discord.HTTPException("send failed"))
        self.guild.channels[channel.id] = channel
        await self.support.log_config.guild(self.guild).moderation_log_channel.set(channel.id)

        self.assertFalse(await self.support.send_moderation_log(self.guild, "private log"))
        self.assertEqual(await self.support.operational_errors.active_count(self.guild.id), 1)

    async def test_command_errors_always_reply_and_do_not_delegate_to_red(self):
        self.support.report_operational_error = mock.AsyncMock()
        ctx = SimpleNamespace(
            guild=self.guild,
            channel=SimpleNamespace(id=20),
            message=SimpleNamespace(id=30),
            command=SimpleNamespace(qualified_name="nhmisc forumautopin add"),
            send=mock.AsyncMock(),
            bot=SimpleNamespace(on_command_error=mock.AsyncMock()),
        )
        feedback = UserFeedbackCheckFailure("I need the View Channel permission in <#1>.")

        await self.support.handle_command_error(ctx, feedback, source="NHMisc")

        ctx.send.assert_awaited_once_with(
            "I need the View Channel permission in <#1>.",
            allowed_mentions=ALLOWED_MENTIONS_NONE,
        )
        ctx.bot.on_command_error.assert_not_awaited()
        self.support.report_operational_error.assert_not_awaited()

        class CheckFailure(Exception):
            pass

        class MissingRequiredArgument(Exception):
            def __init__(self, param):
                self.param = param

        class BadArgument(Exception):
            pass

        with mock.patch.multiple(
            nhmisc.commands,
            CheckFailure=CheckFailure,
            MissingRequiredArgument=MissingRequiredArgument,
            BadArgument=BadArgument,
            create=True,
        ):
            ctx.send.reset_mock()
            await self.support.handle_command_error(ctx, CheckFailure(), source="NHMisc")
            self.assertEqual(
                ctx.send.await_args.args[0],
                "You do not have permission to use this command",
            )

            ctx.send.reset_mock()
            await self.support.handle_command_error(
                ctx,
                CheckFailure(
                    "The check functions for command nhmisc forumautopin add failed."
                ),
                source="NHMisc",
            )
            self.assertEqual(
                ctx.send.await_args.args[0],
                "You do not have permission to use this command",
            )
            self.support.report_operational_error.assert_not_awaited()

            ctx.send.reset_mock()
            await self.support.handle_command_error(
                ctx,
                CheckFailure(
                    "The global check functions for command nhmisc forumautopin add failed."
                ),
                source="NHMisc",
            )
            ctx.send.assert_not_awaited()
            self.support.report_operational_error.assert_not_awaited()
            ctx.bot.on_command_error.assert_not_awaited()

            ctx.send.reset_mock()
            await self.support.handle_command_error(
                ctx,
                MissingRequiredArgument(SimpleNamespace(name="channel")),
                source="NHMisc",
            )
            self.assertEqual(
                ctx.send.await_args.args[0],
                "Missing required argument `channel`"
            )

            ctx.send.reset_mock()
            await self.support.handle_command_error(
                ctx,
                BadArgument('Channel "general" not found.'),
                source="NHMisc",
            )
            self.assertEqual(ctx.send.await_args.args[0], 'Channel "general" not found.')

        ctx.send.reset_mock()
        failure = RuntimeError("send failed")
        await self.support.handle_command_error(
            ctx,
            SimpleNamespace(original=failure),
            source="NHMisc",
        )
        self.support.report_operational_error.assert_awaited_once()
        self.assertIs(self.support.report_operational_error.await_args.kwargs["error"], failure)
        self.assertEqual(
            ctx.send.await_args.args[0],
            "Something went wrong while running this command and the error was logged",
        )
        ctx.bot.on_command_error.assert_not_awaited()

        ctx.guild = None
        ctx.send.reset_mock()
        self.support.report_operational_error.reset_mock()
        await self.support.handle_command_error(ctx, RuntimeError("dm"), source="NHMisc")
        self.support.report_operational_error.assert_not_awaited()
        self.assertIn("Something went wrong", ctx.send.await_args.args[0])

    async def test_bot_missing_permissions_names_red_and_discord_flags(self):
        self.support.report_operational_error = mock.AsyncMock()
        ctx = SimpleNamespace(
            guild=self.guild,
            channel=SimpleNamespace(id=20),
            message=SimpleNamespace(id=30),
            command=SimpleNamespace(qualified_name="honeypot channel"),
            send=mock.AsyncMock(),
            bot=SimpleNamespace(on_command_error=mock.AsyncMock()),
        )

        class Permissions:
            def __init__(self, flags):
                self._flags = flags

            def __iter__(self):
                return iter(self._flags)

        class BotMissingPermissions(Exception):
            def __init__(self, *, missing=None, missing_permissions=None):
                self.missing = missing
                self.missing_permissions = missing_permissions

        previous_permissions = getattr(discord, "Permissions", None)
        discord.Permissions = Permissions
        try:
            with mock.patch.multiple(
                nhmisc.commands,
                BotMissingPermissions=BotMissingPermissions,
                create=True,
            ):
                await self.support.handle_command_error(
                    ctx,
                    BotMissingPermissions(
                        missing=Permissions((("manage_channels", True), ("send_messages", False)))
                    ),
                    source="Honeypot",
                )
                self.assertEqual(
                    ctx.send.await_args.args[0],
                    "I need these permissions: Manage Channels",
                )

                ctx.send.reset_mock()
                await self.support.handle_command_error(
                    ctx,
                    BotMissingPermissions(missing_permissions=["pin_messages", "view_channel"]),
                    source="Honeypot",
                )
                self.assertEqual(
                    ctx.send.await_args.args[0],
                    "I need these permissions: Pin Messages, View Channel",
                )
        finally:
            if previous_permissions is None:
                del discord.Permissions
            else:
                discord.Permissions = previous_permissions
        self.support.report_operational_error.assert_not_awaited()

    async def test_maintainer_deletion_does_not_require_nhmisc_or_clear_other_settings(self):
        await self.support.config.error_maintainer_id.set(73)
        await self.support.config.guild(self.guild).error_maintainer_id.set(73)
        await self.support.config.guild(self.guild).error_channel.set(42)
        other_guild = SimpleNamespace(id=self.guild.id + 1)
        await self.support.config.guild(other_guild).error_maintainer_id.set(99)

        await self.support.red_delete_data_for_user(requester="user", user_id=73)

        self.assertIsNone(await self.support.config.error_maintainer_id())
        self.assertIsNone(await self.support.config.guild(self.guild).error_maintainer_id())
        self.assertEqual(await self.support.config.guild(self.guild).error_channel(), 42)
        self.assertEqual(await self.support.config.guild(other_guild).error_maintainer_id(), 99)
