import asyncio
import importlib.util
import logging
import sqlite3
import sys
import types
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from tests.test_chatchart import nhmisc
from tests.test_forum_autopin import FakeConfigRoot, FakeGuild, make_support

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
        self._guild = SimpleNamespace(
            error_channel=_Setting(channel_id),
            error_maintainer_id=_Setting(maintainer_id),
        )

    def guild_from_id(self, _guild_id):
        return self._guild


class _Channel:
    def __init__(self, channel_id):
        self.id = channel_id
        self.send = mock.AsyncMock()

    @staticmethod
    def permissions_for(_role):
        return SimpleNamespace(view_channel=False)


class _Guild:
    def __init__(self, channel, maintainer):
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
        self.assertEqual(sent.args[0], "Sticky role deleted")
        self.assertNotIn("<@300>", sent.args[0])
        self.assertIs(sent.kwargs["allowed_mentions"].users, False)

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
            "<@300>\nStopped tracking deleted role for <@400>",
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
        self.assertEqual(channel.send.await_args.args[0], "Sticky role deleted")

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

    async def test_migrate_from_transfers_rows_merges_open_conflicts_and_drops_legacy(self):
        guild_id = 100
        with TemporaryDirectory() as directory:
            legacy_path = Path(directory) / "moderation.sqlite"
            shared_path = Path(directory) / "operational_errors.sqlite"
            bot = _Bot(guild_id, _Guild(_Channel(200), None))
            config = _Config(channel_id=None, maintainer_id=None)
            logger = logging.getLogger("test.operational-errors")

            legacy = operational_errors.OperationalErrorReporter(
                bot, config, legacy_path, logger=logger
            )
            shared = operational_errors.OperationalErrorReporter(
                bot, config, shared_path, logger=logger
            )
            await legacy.initialize()
            await shared.initialize()

            t1 = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
            t2 = datetime(2026, 1, 1, 11, 0, tzinfo=timezone.utc)
            t3 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
            fp_conflict = legacy._fingerprint(
                source="NHModeration",
                action="startup sync",
                summary="timeout",
                exception_type="RuntimeError",
            )
            fp_open = legacy._fingerprint(
                source="NHModeration",
                action="weekly reconciliation",
                summary="db busy",
                exception_type="RuntimeError",
            )
            fp_closed = legacy._fingerprint(
                source="NHModeration",
                action="repair",
                summary="old failure",
                exception_type="RuntimeError",
            )
            legacy._record_sync(
                guild_id=guild_id,
                fingerprint=fp_conflict,
                source="NHModeration",
                action="startup sync",
                summary="timeout",
                exception_type="RuntimeError",
                occurred_at=t1,
                channel_id=10,
                thread_id=None,
                message_id=None,
            )
            legacy._record_sync(
                guild_id=guild_id,
                fingerprint=fp_conflict,
                source="NHModeration",
                action="startup sync",
                summary="timeout",
                exception_type="RuntimeError",
                occurred_at=t3,
                channel_id=30,
                thread_id=None,
                message_id=300,
            )
            legacy._record_sync(
                guild_id=guild_id,
                fingerprint=fp_open,
                source="NHModeration",
                action="weekly reconciliation",
                summary="db busy",
                exception_type="RuntimeError",
                occurred_at=t2,
                channel_id=20,
                thread_id=None,
                message_id=None,
            )
            legacy._record_sync(
                guild_id=guild_id,
                fingerprint=fp_closed,
                source="NHModeration",
                action="repair",
                summary="old failure",
                exception_type="RuntimeError",
                occurred_at=t1,
                channel_id=None,
                thread_id=None,
                message_id=None,
            )
            await legacy.mark_recovered(guild_id=guild_id, fingerprint=fp_closed)
            shared._record_sync(
                guild_id=guild_id,
                fingerprint=fp_conflict,
                source="NHModeration",
                action="startup sync",
                summary="timeout",
                exception_type="RuntimeError",
                occurred_at=t2,
                channel_id=20,
                thread_id=None,
                message_id=200,
            )

            migrated = await shared.migrate_from(legacy_path)
            self.assertEqual(migrated, 3)
            self.assertEqual(await shared.migrate_from(legacy_path), 0)
            self.assertEqual(await shared.active_count(guild_id), 2)

            with closing(sqlite3.connect(legacy_path)) as conn:
                legacy_table = conn.execute(
                    """SELECT name FROM sqlite_master
                       WHERE type = 'table' AND name = 'operational_failures'"""
                ).fetchone()
            self.assertIsNone(legacy_table)

            with closing(sqlite3.connect(shared_path)) as conn:
                conn.row_factory = sqlite3.Row
                merged = conn.execute(
                    """SELECT * FROM operational_failures
                       WHERE guild_id = ? AND fingerprint = ? AND recovered_at IS NULL""",
                    (guild_id, fp_conflict),
                ).fetchone()
                closed = conn.execute(
                    """SELECT * FROM operational_failures
                       WHERE guild_id = ? AND fingerprint = ? AND recovered_at IS NOT NULL""",
                    (guild_id, fp_closed),
                ).fetchone()
            self.assertIsNotNone(merged)
            self.assertEqual(merged["occurrences"], 3)
            self.assertEqual(merged["first_seen_at"], t1.isoformat())
            self.assertEqual(merged["last_seen_at"], t3.isoformat())
            self.assertEqual(merged["channel_id"], 30)
            self.assertEqual(merged["message_id"], 300)
            self.assertIsNotNone(closed)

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

    async def test_migrate_from_wal_source_does_not_lose_concurrent_write_or_double_count(self):
        guild_id = 100
        with TemporaryDirectory() as directory:
            legacy_path = Path(directory) / "moderation.sqlite"
            shared_path = Path(directory) / "operational_errors.sqlite"
            bot = _Bot(guild_id, _Guild(_Channel(200), None))
            config = _Config(channel_id=None, maintainer_id=None)
            logger = logging.getLogger("test.operational-errors")

            with closing(sqlite3.connect(legacy_path)) as conn:
                conn.execute("PRAGMA journal_mode = WAL")

            legacy = operational_errors.OperationalErrorReporter(
                bot, config, legacy_path, logger=logger
            )
            shared = operational_errors.OperationalErrorReporter(
                bot, config, shared_path, logger=logger
            )
            await legacy.initialize()
            await shared.initialize()
            open_failure = await legacy.report(
                guild_id=guild_id,
                source="NHModeration",
                action="startup sync",
                error=RuntimeError("timeout"),
            )
            closed_failure = await legacy.report(
                guild_id=guild_id,
                source="NHModeration",
                action="repair",
                error=RuntimeError("old error"),
            )
            await legacy.mark_recovered(guild_id=guild_id, fingerprint=closed_failure.fingerprint)

            # A concurrent writer holding BEGIN IMMEDIATE on WAL moderation.sqlite prevents
            # migrate_from from snapshotting stale count=1 before the writer commits count=2.
            with closing(sqlite3.connect(legacy_path)) as writer:
                writer.isolation_level = None
                writer.execute("BEGIN IMMEDIATE")
                writer.execute(
                    "UPDATE operational_failures SET occurrences = 2 WHERE fingerprint = ?",
                    (open_failure.fingerprint,),
                )
                try:
                    original_connect_legacy = shared._connect_legacy

                    def fast_timeout_legacy(path):
                        connection = original_connect_legacy(path)
                        connection.execute("PRAGMA busy_timeout = 0")
                        return connection

                    with mock.patch.object(
                        shared, "_connect_legacy", side_effect=fast_timeout_legacy
                    ):
                        with self.assertRaises(sqlite3.OperationalError):
                            await shared.migrate_from(legacy_path)
                    # Nothing was copied or marked yet, so the concurrent update cannot be lost.
                    self.assertEqual(await shared.active_count(guild_id), 0)
                    writer.execute("COMMIT")
                except BaseException:
                    if writer.in_transaction:
                        writer.execute("ROLLBACK")
                    raise

            # Two overlapping migrate_from calls serialize on the source write lock and
            # never double-count occurrences or duplicate closed rows.
            counts = await asyncio.gather(
                shared.migrate_from(legacy_path),
                shared.migrate_from(legacy_path),
            )
            self.assertEqual(sum(counts), 2)
            self.assertEqual(await shared.active_count(guild_id), 1)
            with closing(sqlite3.connect(shared_path)) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    "SELECT * FROM operational_failures ORDER BY failure_id ASC"
                ).fetchall()
            self.assertEqual(len(rows), 2)
            open_row = next(row for row in rows if row["fingerprint"] == open_failure.fingerprint)
            self.assertEqual(open_row["occurrences"], 2)

            with closing(sqlite3.connect(legacy_path)) as conn:
                legacy_table = conn.execute(
                    """SELECT name FROM sqlite_master
                       WHERE type = 'table' AND name = 'operational_failures'"""
                ).fetchone()
            self.assertIsNone(legacy_table)

    async def test_migrate_from_recovers_idempotently_after_drop_failure(self):
        guild_id = 100
        with TemporaryDirectory() as directory:
            legacy_path = Path(directory) / "moderation.sqlite"
            shared_path = Path(directory) / "operational_errors.sqlite"
            bot = _Bot(guild_id, _Guild(_Channel(200), None))
            config = _Config(channel_id=None, maintainer_id=None)
            logger = logging.getLogger("test.operational-errors")

            with closing(sqlite3.connect(legacy_path)) as conn:
                conn.execute("PRAGMA journal_mode = WAL")

            legacy = operational_errors.OperationalErrorReporter(
                bot, config, legacy_path, logger=logger
            )
            shared = operational_errors.OperationalErrorReporter(
                bot, config, shared_path, logger=logger
            )
            await legacy.initialize()
            await shared.initialize()
            open_failure = await legacy.report(
                guild_id=guild_id,
                source="NHModeration",
                action="startup sync",
                error=RuntimeError("timeout"),
            )
            closed_failure = await legacy.report(
                guild_id=guild_id,
                source="NHModeration",
                action="repair",
                error=RuntimeError("old error"),
            )
            await legacy.mark_recovered(guild_id=guild_id, fingerprint=closed_failure.fingerprint)

            original_connect_legacy = shared._connect_legacy

            class DropFailConnection:
                def __init__(self, inner):
                    self._inner = inner

                @property
                def isolation_level(self):
                    return self._inner.isolation_level

                @isolation_level.setter
                def isolation_level(self, value):
                    self._inner.isolation_level = value

                @property
                def in_transaction(self):
                    return self._inner.in_transaction

                def execute(self, sql, *args):
                    if "DROP TABLE" in sql:
                        raise sqlite3.OperationalError("simulated crash before drop")
                    return self._inner.execute(sql, *args)

                def close(self):
                    self._inner.close()

            with mock.patch.object(
                shared,
                "_connect_legacy",
                side_effect=lambda path: DropFailConnection(original_connect_legacy(path)),
            ):
                with self.assertRaisesRegex(sqlite3.OperationalError, "simulated crash"):
                    await shared.migrate_from(legacy_path)

            # Retry sees the permanent migration marker, skips copying, and drops the source table.
            self.assertEqual(await shared.migrate_from(legacy_path), 0)
            self.assertEqual(await shared.active_count(guild_id), 1)
            with closing(sqlite3.connect(shared_path)) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(
                    "SELECT * FROM operational_failures ORDER BY failure_id ASC"
                ).fetchall()
            self.assertEqual(len(rows), 2)
            open_row = next(row for row in rows if row["fingerprint"] == open_failure.fingerprint)
            self.assertEqual(open_row["occurrences"], 1)
            with closing(sqlite3.connect(legacy_path)) as conn:
                legacy_table = conn.execute(
                    """SELECT name FROM sqlite_master
                       WHERE type = 'table' AND name = 'operational_failures'"""
                ).fetchone()
            self.assertIsNone(legacy_table)

    async def test_migrate_from_rolls_back_target_when_target_is_locked(self):
        guild_id = 100
        with TemporaryDirectory() as directory:
            legacy_path = Path(directory) / "moderation.sqlite"
            shared_path = Path(directory) / "operational_errors.sqlite"
            bot = _Bot(guild_id, _Guild(_Channel(200), None))
            config = _Config(channel_id=None, maintainer_id=None)
            logger = logging.getLogger("test.operational-errors")

            legacy = operational_errors.OperationalErrorReporter(
                bot, config, legacy_path, logger=logger
            )
            shared = operational_errors.OperationalErrorReporter(
                bot, config, shared_path, logger=logger
            )
            await legacy.initialize()
            await shared.initialize()
            await legacy.report(
                guild_id=guild_id,
                source="NHModeration",
                action="startup sync",
                error=RuntimeError("timeout"),
            )

            with closing(sqlite3.connect(shared_path)) as blocker:
                blocker.isolation_level = None
                blocker.execute("BEGIN EXCLUSIVE")
                try:
                    original_connect = shared._connect

                    def fast_timeout_connect():
                        connection = original_connect()
                        connection.execute("PRAGMA busy_timeout = 0")
                        return connection

                    with mock.patch.object(shared, "_connect", side_effect=fast_timeout_connect):
                        with self.assertRaises(sqlite3.OperationalError):
                            await shared.migrate_from(legacy_path)
                finally:
                    blocker.execute("ROLLBACK")

            self.assertEqual(await shared.active_count(guild_id), 0)
            self.assertEqual(await legacy.active_count(guild_id), 1)
            self.assertEqual(await shared.migrate_from(legacy_path), 1)
            self.assertEqual(await shared.active_count(guild_id), 1)


if __name__ == "__main__":
    unittest.main()
