import importlib.util
import logging
import sqlite3
import sys
import types
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from NHCogs import approved_guilds
from tests.storage_loader import load_shared_storage
from tests.test_chatchart import nhmisc
from tests.test_forum_autopin import FakeConfigRoot, FakeGuild, make_support

load_shared_storage()

MODULE_PATH = (
    Path(__file__).parents[1] / "NHCogs" / "operational_errors.py"
)


def load_operational_errors_module():
    module_name = "test_operational_errors_subject"
    discord = types.ModuleType("discord")

    class AllowedMentions:
        def __init__(self, **values):
            self.__dict__.update(values)

        @classmethod
        def none(cls):
            return cls(everyone=False, users=False, roles=False, replied_user=False)

    class File:
        def __init__(self, fp, *, filename):
            self.fp = fp
            self.filename = filename

    discord.AllowedMentions = AllowedMentions
    discord.File = File
    discord.Object = lambda *, id: SimpleNamespace(id=id)
    spec = importlib.util.spec_from_file_location(module_name, MODULE_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    old_discord = sys.modules.get("discord")
    sys.modules[module_name] = module
    sys.modules["discord"] = discord
    try:
        spec.loader.exec_module(module)
    finally:
        if old_discord is None:
            sys.modules.pop("discord", None)
        else:
            sys.modules["discord"] = old_discord
    return module


operational_errors = load_operational_errors_module()


class _Setting:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        async def read():
            return self.value

        return read()


class _Config:
    def __init__(self, *, channel_id, maintainer_id):
        self.error_destination = _Setting(
            {"guild_id": 100, "channel_id": channel_id} if channel_id is not None else None
        )
        self.error_maintainer_id = _Setting(maintainer_id)


class _Channel:
    def __init__(self, channel_id):
        self.id = channel_id
        self.send = mock.AsyncMock()

    @staticmethod
    def permissions_for(_role):
        return SimpleNamespace(view_channel=False)


class _Guild:
    def __init__(self, channel, maintainer):
        self.id = 100
        self.name = "Workshop"
        channel.guild = self
        self.default_role = object()
        self._channel = channel
        self._maintainer = maintainer

    def get_channel(self, channel_id):
        return self._channel if channel_id == self._channel.id else None

    def get_member(self, member_id):
        return self._maintainer if member_id == self._maintainer.id else None


class _Bot:
    def __init__(self, guild_id, guild):
        self._guild_id = guild_id
        self._guild = guild

    def get_guild(self, guild_id):
        return self._guild if guild_id == self._guild_id else None


class OperationalErrorReporterTests(unittest.IsolatedAsyncioTestCase):
    async def test_report_persists_occurrences_and_alerts_each_time(self):
        guild_id = 100
        maintainer = SimpleNamespace(id=300, mention="<@300>")
        channel = _Channel(200)
        bot = _Bot(guild_id, _Guild(channel, maintainer))
        config = _Config(channel_id=channel.id, maintainer_id=maintainer.id)

        with TemporaryDirectory() as directory:
            reporter = operational_errors.OperationalErrorReporter(
                bot,
                config,
                Path(directory) / "operational_errors.sqlite",
                logger=logging.getLogger("test.operational-errors"),
            )
            await reporter.initialize()
            try:
                raise ValueError("Discord rejected the message")
            except ValueError as error:
                first = await reporter.report(
                    guild_id=guild_id,
                    source="CustomCommands",
                    action="send response",
                    error=error,
                    channel_id=400,
                    message_id=500,
                )
                second = await reporter.report(
                    guild_id=guild_id,
                    source="CustomCommands",
                    action="send response",
                    error=error,
                    channel_id=400,
                    message_id=500,
                )

        self.assertIsNotNone(first)
        self.assertEqual(first.occurrences, 1)
        self.assertEqual(second.occurrences, 2)
        self.assertEqual(first.fingerprint, second.fingerprint)
        self.assertEqual(channel.send.await_count, 2)
        self.assertIn("Server: `Workshop` (`100`)", channel.send.await_args.args[0])

    async def test_recovery_closes_the_active_fingerprint(self):
        guild_id = 100
        maintainer = SimpleNamespace(id=300, mention="<@300>")
        channel = _Channel(200)
        with TemporaryDirectory() as directory:
            reporter = operational_errors.OperationalErrorReporter(
                _Bot(guild_id, _Guild(channel, maintainer)),
                _Config(channel_id=channel.id, maintainer_id=maintainer.id),
                Path(directory) / "operational_errors.sqlite",
                logger=logging.getLogger("test.operational-errors"),
            )
            await reporter.initialize()
            failure = await reporter.report(
                guild_id=guild_id,
                source="NHMisc",
                action="daily reconciliation",
                error=RuntimeError("failed"),
            )

            self.assertEqual(await reporter.active_count(guild_id), 1)
            self.assertTrue(
                await reporter.mark_recovered(
                    guild_id=guild_id,
                    fingerprint=failure.fingerprint,
                )
            )
            self.assertEqual(await reporter.active_count(guild_id), 0)

    async def test_action_recovery_closes_all_active_fingerprints(self):
        guild_id = 100
        channel = _Channel(200)
        with TemporaryDirectory() as directory:
            reporter = operational_errors.OperationalErrorReporter(
                _Bot(guild_id, _Guild(channel, None)),
                _Config(channel_id=None, maintainer_id=None),
                Path(directory) / "operational_errors.sqlite",
                logger=logging.getLogger("test.operational-errors"),
            )
            await reporter.initialize()
            for summary in ("first failure", "second failure"):
                await reporter.report(
                    guild_id=guild_id,
                    source="NHModeration",
                    action="weekly reconciliation",
                    error=RuntimeError(summary),
                )

            self.assertEqual(await reporter.active_count(guild_id), 2)
            self.assertEqual(
                await reporter.mark_action_recovered(
                    guild_id=guild_id,
                    source="NHModeration",
                    action="weekly reconciliation",
                ),
                2,
            )
            self.assertEqual(await reporter.active_count(guild_id), 0)

    async def test_alert_failure_stays_persisted_and_is_logged(self):
        guild_id = 100
        channel = _Channel(200)
        channel.send.side_effect = RuntimeError("Discord unavailable")
        logger = mock.Mock()
        with TemporaryDirectory() as directory:
            reporter = operational_errors.OperationalErrorReporter(
                _Bot(guild_id, _Guild(channel, None)),
                _Config(channel_id=channel.id, maintainer_id=None),
                Path(directory) / "operational_errors.sqlite",
                logger=logger,
            )
            await reporter.initialize()

            await reporter.report(
                guild_id=guild_id,
                source="NHModeration",
                action="weekly reconciliation",
                error=RuntimeError("failed"),
            )

            self.assertEqual(await reporter.active_count(guild_id), 1)
            logger.exception.assert_called_once()

    async def test_quiet_notice_posts_without_pinging_the_maintainer(self):
        guild_id = 100
        maintainer = SimpleNamespace(id=300, mention="<@300>")
        channel = _Channel(200)
        with TemporaryDirectory() as directory:
            reporter = operational_errors.OperationalErrorReporter(
                _Bot(guild_id, _Guild(channel, maintainer)),
                _Config(channel_id=channel.id, maintainer_id=maintainer.id),
                Path(directory) / "operational_errors.sqlite",
                logger=logging.getLogger("test.operational-errors"),
            )
            await reporter.initialize()
            message = await reporter.send_alert(guild_id, "Sticky role deleted", ping=False)

        self.assertIs(message, channel.send.return_value)
        sent = channel.send.await_args
        self.assertEqual(sent.args[0], "Server: `Workshop` (`100`)\nSticky role deleted")
        self.assertNotIn("<@300>", sent.args[0])
        self.assertIs(sent.kwargs["allowed_mentions"].users, False)

    async def test_alerts_do_not_reach_other_servers(self):
        channel = _Channel(200)
        with TemporaryDirectory() as directory, mock.patch.object(
            approved_guilds, "APPROVED_GUILD_IDS", frozenset({1})
        ):
            reporter = operational_errors.OperationalErrorReporter(
                _Bot(100, _Guild(channel, None)),
                _Config(channel_id=channel.id, maintainer_id=None),
                Path(directory) / "operational_errors.sqlite",
                logger=mock.Mock(),
            )
            self.assertIsNone(await reporter.send_alert(100, "Private failure"))
        channel.send.assert_not_awaited()

    async def test_ping_mentions_only_the_configured_maintainer(self):
        guild_id = 100
        maintainer = SimpleNamespace(id=300, mention="<@300>")
        channel = _Channel(200)
        with TemporaryDirectory() as directory:
            reporter = operational_errors.OperationalErrorReporter(
                _Bot(guild_id, _Guild(channel, maintainer)),
                _Config(channel_id=channel.id, maintainer_id=maintainer.id),
                Path(directory) / "operational_errors.sqlite",
                logger=logging.getLogger("test.operational-errors"),
            )
            await reporter.initialize()
            await reporter.send_alert(
                guild_id,
                "Stopped tracking deleted role for <@400>",
                ping=True,
            )

        sent = channel.send.await_args
        self.assertEqual(
            sent.args[0],
            "<@300>\nServer: `Workshop` (`100`)\nStopped tracking deleted role for <@400>",
        )
        self.assertEqual([user.id for user in sent.kwargs["allowed_mentions"].users], [300])

    async def test_alert_uses_the_bot_channel_cache_when_the_guild_cache_misses(self):
        guild_id = 100
        channel = _Channel(200)
        guild = _Guild(channel, None)
        guild.get_channel = lambda _channel_id: None
        bot = _Bot(guild_id, guild)
        bot.get_channel = lambda channel_id: channel if channel_id == channel.id else None
        with TemporaryDirectory() as directory:
            reporter = operational_errors.OperationalErrorReporter(
                bot,
                _Config(channel_id=channel.id, maintainer_id=None),
                Path(directory) / "operational_errors.sqlite",
                logger=logging.getLogger("test.operational-errors"),
            )
            await reporter.initialize()
            message = await reporter.send_alert(guild_id, "Sticky role deleted", ping=False)

        self.assertIs(message, channel.send.return_value)
        self.assertEqual(channel.send.await_args.args[0], "Server: `Workshop` (`100`)\nSticky role deleted")

    async def test_achievement_interaction_failure_is_reported(self):
        cog = object.__new__(nhmisc.NHMisc)
        cog._send_achievement_interaction_error = mock.AsyncMock()
        cog.report_operational_error = mock.AsyncMock()
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=100),
            channel_id=200,
            user=SimpleNamespace(id=300),
        )
        error = RuntimeError("database unavailable")

        await nhmisc.NHMisc._handle_achievement_interaction_failure(
            cog,
            interaction,
            "load profile",
            error,
            public_defer=False,
        )

        cog.report_operational_error.assert_awaited_once_with(
            guild_id=100,
            source="NHMisc",
            action="load profile",
            error=error,
            channel_id=200,
        )

    async def test_prefix_command_failure_replies_safely_and_survives_restart(self):
        with TemporaryDirectory() as directory:
            guild = FakeGuild(guild_id=100)
            bot = SimpleNamespace(
                get_guild=lambda _guild_id: guild,
                get_channel=guild.get_channel,
            )
            config = FakeConfigRoot()
            error_config = FakeConfigRoot()
            support = make_support(
                bot, config, Path(directory), module=nhmisc, error_config=error_config
            )
            await support.cog_load()
            cog = object.__new__(nhmisc.NHMisc)
            cog._support = support
            ctx = SimpleNamespace(
                bot=bot,
                guild=guild,
                channel=SimpleNamespace(id=200),
                message=SimpleNamespace(id=300),
                command=SimpleNamespace(qualified_name="nhmisc log voice"),
                send=mock.AsyncMock(),
            )

            await nhmisc.NHMisc.cog_command_error(
                cog, ctx, RuntimeError("private database detail")
            )

            self.assertEqual(ctx.send.await_count, 1)
            self.assertEqual(
                ctx.send.await_args.args[0],
                "Something went wrong while running this command and the error was logged",
            )
            self.assertEqual(await support.operational_errors.active_count(guild.id), 1)

            await support.cog_unload()
            reopened = make_support(
                bot, config, Path(directory), module=nhmisc, error_config=error_config
            )
            await reopened.cog_load()
            self.assertEqual(await reopened.operational_errors.active_count(guild.id), 1)
            await reopened.operational_errors.mark_action_recovered(
                guild_id=guild.id,
                source="NHMisc",
                action="nhmisc log voice",
            )
            self.assertEqual(await reopened.operational_errors.active_count(guild.id), 0)
            await reopened.cog_unload()

    async def test_delete_guild_respects_optional_source_filter(self):
        guild_id = 100
        with TemporaryDirectory() as directory:
            reporter = operational_errors.OperationalErrorReporter(
                _Bot(guild_id, _Guild(_Channel(200), None)),
                _Config(channel_id=None, maintainer_id=None),
                Path(directory) / "operational_errors.sqlite",
                logger=logging.getLogger("test.operational-errors"),
            )
            await reporter.initialize()
            await reporter.report(
                guild_id=guild_id,
                source="NHModeration",
                action="startup sync",
                error=RuntimeError("mod fail"),
            )
            await reporter.report(
                guild_id=guild_id,
                source="NHMisc",
                action="voice log",
                error=RuntimeError("misc fail"),
            )
            self.assertEqual(await reporter.active_count(guild_id), 2)

            await reporter.delete_guild(guild_id, source="NHModeration")
            self.assertEqual(await reporter.active_count(guild_id), 1)

            await reporter.delete_guild(guild_id)
            self.assertEqual(await reporter.active_count(guild_id), 0)

    async def test_format_context_omits_duplicate_channel_mention_when_message_link_is_present(
        self,
    ):
        guild_id = 100
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "operational_errors.sqlite"
            error_channel = _Channel(999)
            reporter = operational_errors.OperationalErrorReporter(
                _Bot(guild_id, _Guild(error_channel, None)),
                _Config(channel_id=999, maintainer_id=None),
                db_path,
                logger=logging.getLogger("test.operational-errors"),
            )
            await reporter.initialize()
            with closing(sqlite3.connect(db_path)) as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)

            await reporter.report(
                guild_id=guild_id,
                source="CustomCommands",
                action="read stored custom command",
                error=RuntimeError("boom"),
                channel_id=200,
                message_id=300,
            )
            content_with_message = error_channel.send.await_args_list[0].args[0]
            self.assertIn(
                "Context: https://discord.com/channels/100/200/300",
                content_with_message,
            )
            self.assertNotIn("<#200>", content_with_message)

            await reporter.report(
                guild_id=guild_id,
                source="CustomCommands",
                action="background cleanup",
                error=RuntimeError("boom2"),
                channel_id=200,
                message_id=None,
            )
            content_without_message = error_channel.send.await_args_list[1].args[0]
            self.assertIn("Context: <#200>", content_without_message)


if __name__ == "__main__":
    unittest.main()
