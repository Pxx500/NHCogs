import asyncio
import importlib
import sqlite3
import sys
import threading
import types
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.storage_loader import load_shared_storage

PACKAGE_NAME = "_honeypot_message_registry_tests"
PACKAGE_PATH = Path(__file__).resolve().parents[1] / "NHCogs" / "honeypot"


def load_message_registry_module():
    load_shared_storage()
    package = sys.modules.get(PACKAGE_NAME)
    if package is None:
        package = types.ModuleType(PACKAGE_NAME)
        package.__path__ = [str(PACKAGE_PATH)]
        sys.modules[PACKAGE_NAME] = package
    try:
        return importlib.import_module(f"{PACKAGE_NAME}.message_registry")
    except ModuleNotFoundError as error:
        if error.name == f"{PACKAGE_NAME}.message_registry":
            raise AssertionError("the message registry interface is missing") from error
        raise


class MessageRegistryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.directory.cleanup)
        self.database_path = Path(self.directory.name) / "message_registry.sqlite"

    def registry(self):
        module = load_message_registry_module()
        return module.MessageRegistry(self.database_path)

    def record(
        self,
        message_id,
        *,
        guild_id=10,
        channel_id=20,
        author_id=30,
        minute=0,
        pinned=False,
        fingerprint=None,
        created_at=None,
    ):
        module = load_message_registry_module()
        return module.MessageRecord(
            message_id=message_id,
            guild_id=guild_id,
            channel_id=channel_id,
            author_id=author_id,
            created_at=created_at or datetime(2026, 7, 30, 8, minute, tzinfo=timezone.utc),
            pinned=pinned,
            author_kind="member",
            fingerprint=fingerprint,
        )

    async def test_initialize_creates_versioned_registry(self):
        registry = self.registry()

        await registry.initialize()

        with closing(sqlite3.connect(self.database_path)) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, 1)

    async def test_duplicate_observation_persists_once_across_registry_restart(self):
        module = load_message_registry_module()
        registry = module.MessageRegistry(self.database_path)
        await registry.initialize()
        record = module.MessageRecord(
            message_id=900,
            guild_id=10,
            channel_id=20,
            author_id=30,
            created_at=datetime(2026, 7, 30, 8, 15, tzinfo=timezone.utc),
            pinned=False,
            author_kind="member",
            fingerprint="fingerprint",
        )

        await registry.observe(record)
        await registry.observe(record)
        restarted = module.MessageRegistry(self.database_path)

        persisted = await restarted.recent_by_author(10, 30)

        self.assertEqual(persisted, (record,))

    async def test_channel_selection_is_scoped_bounded_and_skips_pins(self):
        registry = self.registry()
        await registry.initialize()
        records = (
            self.record(100, minute=1),
            self.record(200, minute=2, pinned=True),
            self.record(300, minute=3),
            self.record(400, minute=4),
            self.record(500, channel_id=99, minute=5),
            self.record(600, guild_id=11, minute=6),
        )
        for record in records:
            await registry.observe(record)

        selected = await registry.recent_in_channel(
            10,
            20,
            limit=2,
            before_message_id=400,
        )

        self.assertEqual(selected, (records[2], records[0]))

    async def test_channel_range_uses_snowflake_bounds_retention_and_pin_state(self):
        registry = self.registry()
        await registry.initialize()
        records = (
            self.record(100, minute=1),
            self.record(200, minute=2),
            self.record(300, minute=3, pinned=True),
            self.record(400, minute=4),
            self.record(500, minute=5),
            self.record(350, channel_id=21, minute=3),
        )
        for record in records:
            await registry.observe(record)
        cutoff = datetime(2026, 7, 30, 8, 1, 30, tzinfo=timezone.utc)

        selected = await registry.recent_in_channel(
            10,
            20,
            limit=1001,
            after_message_id=100,
            before_message_id=500,
            since_utc=cutoff,
        )
        boundary = await registry.get_in_channel(
            10,
            20,
            200,
            since_utc=cutoff,
        )
        expired_boundary = await registry.get_in_channel(
            10,
            20,
            100,
            since_utc=cutoff,
        )

        self.assertEqual(selected, (records[3], records[1]))
        self.assertEqual(boundary, records[1])
        self.assertIsNone(expired_boundary)

    async def test_author_selection_supports_window_exclusion_limit_and_pins(self):
        registry = self.registry()
        await registry.initialize()
        records = (
            self.record(100, minute=1),
            self.record(200, channel_id=21, minute=2),
            self.record(300, channel_id=22, minute=3, pinned=True),
            self.record(400, channel_id=23, minute=4),
            self.record(500, author_id=31, minute=5),
        )
        for record in records:
            await registry.observe(record)

        selected = await registry.recent_by_author(
            10,
            30,
            limit=2,
            since_utc=datetime(2026, 7, 30, 8, 1, 30, tzinfo=timezone.utc),
            exclude_message_id=400,
        )

        self.assertEqual(selected, (records[1],))

    async def test_author_selection_excludes_messages_after_invocation(self):
        registry = self.registry()
        await registry.initialize()
        records = (
            self.record(900, minute=1),
            self.record(1001, minute=2),
        )
        for record in records:
            await registry.observe(record)

        selected = await registry.recent_by_author(
            10,
            30,
            before_message_id=999,
        )

        self.assertEqual(selected, (records[0],))

    async def test_matching_channel_count_counts_distinct_channels_in_window(self):
        registry = self.registry()
        await registry.initialize()
        records = (
            self.record(100, channel_id=20, minute=1, fingerprint="same"),
            self.record(200, channel_id=20, minute=2, fingerprint="same"),
            self.record(300, channel_id=21, minute=3, fingerprint="same"),
            self.record(400, channel_id=22, minute=4, fingerprint="other"),
            self.record(500, channel_id=23, author_id=31, minute=5, fingerprint="same"),
        )
        for record in records:
            await registry.observe(record)

        count = await registry.matching_channel_count(
            10,
            30,
            "same",
            since_utc=datetime(2026, 7, 30, 8, 1, 30, tzinfo=timezone.utc),
        )

        self.assertEqual(count, 2)

    async def test_pin_updates_and_forgetting_remove_only_requested_records(self):
        registry = self.registry()
        await registry.initialize()
        records = (
            self.record(100),
            self.record(200, channel_id=21),
            self.record(300, guild_id=11, channel_id=22),
            self.record(400, guild_id=11, channel_id=23, author_id=31),
            self.record(500, guild_id=12, channel_id=24, author_id=32),
        )
        for record in records:
            await registry.observe(record)

        await registry.set_pinned(100, True)
        self.assertEqual(await registry.recent_by_author(10, 30), (records[1],))
        await registry.set_pinned(100, False)
        await registry.forget(200)
        await registry.forget_many((100,))
        await registry.forget_channel(11, 22)
        await registry.forget_user(31)
        await registry.forget_guild(12)

        self.assertEqual(await registry.recent_by_author(10, 30), ())
        self.assertEqual(await registry.recent_by_author(11, 30), ())
        self.assertEqual(await registry.recent_by_author(11, 31), ())
        self.assertEqual(await registry.recent_by_author(12, 32), ())

    async def test_prune_removes_records_before_cutoff_and_reports_count(self):
        registry = self.registry()
        await registry.initialize()
        old = self.record(
            100,
            created_at=datetime(2026, 7, 15, tzinfo=timezone.utc),
        )
        boundary = self.record(
            200,
            created_at=datetime(2026, 7, 16, tzinfo=timezone.utc),
        )
        for record in (old, boundary):
            await registry.observe(record)

        removed = await registry.prune(datetime(2026, 7, 16, tzinfo=timezone.utc))

        self.assertEqual(removed, 1)
        self.assertEqual(await registry.recent_by_author(10, 30), (boundary,))

    async def test_initialize_rejects_schema_from_newer_software(self):
        with closing(sqlite3.connect(self.database_path)) as connection:
            connection.execute("PRAGMA user_version = 2")

        with self.assertRaisesRegex(ValueError, "newer than supported"):
            await self.registry().initialize()

    async def test_batched_observations_flush_on_query_and_close(self):
        registry = self.registry()
        registry.open(flush_interval=60.0)
        try:
            await registry.initialize()
            first = self.record(101, minute=1, fingerprint="spam")
            second = self.record(102, channel_id=21, minute=2, fingerprint="spam")
            await registry.observe(first)
            await registry.observe(second)
            self.assertEqual(len(registry._pending), 2)

            # Querying flushes pending records immediately
            channels = await registry.matching_channel_count(
                10,
                30,
                "spam",
                since_utc=datetime(2026, 7, 30, 8, 0, tzinfo=timezone.utc),
            )
            self.assertEqual(channels, 2)
            self.assertEqual(len(registry._pending), 0)

            third = self.record(103, minute=3)
            await registry.observe(third)
            self.assertEqual(len(registry._pending), 1)
        finally:
            await registry.close()

        reopened = self.registry()
        persisted = await reopened.recent_by_author(10, 30)
        self.assertEqual([item.message_id for item in persisted], [103, 102, 101])

    async def test_failed_query_flush_rearms_periodic_timer(self):
        registry = self.registry()
        registry.open(flush_interval=0.05)
        try:
            await registry.initialize()
            record = self.record(501, minute=1)
            await registry.observe(record)

            real_apply = registry._observe_batch_sync
            calls = {"count": 0}

            def fail_once(records):
                calls["count"] += 1
                if calls["count"] == 1:
                    raise sqlite3.OperationalError("transient busy")
                return real_apply(records)

            registry._observe_batch_sync = fail_once
            with self.assertRaises(sqlite3.OperationalError):
                await registry.recent_by_author(10, 30)
            self.assertEqual(len(registry._pending), 1)
            self.assertIsNotNone(registry._flush_handle)

            await asyncio.sleep(0.15)
            self.assertEqual(len(registry._pending), 0)
        finally:
            await registry.close()

        reopened = self.registry()
        persisted = await reopened.recent_by_author(10, 30)
        self.assertEqual([item.message_id for item in persisted], [501])

    async def test_asyncio_run_shutdown_with_inflight_close_does_not_hang(self):
        entered = threading.Event()
        proceed = threading.Event()
        record = self.record(601, minute=1)

        async def runner():
            registry = self.registry()
            registry.open(flush_interval=60.0)
            await registry.initialize()
            await registry.observe(record)
            real_apply = registry._observe_batch_sync

            def slow_apply(records):
                entered.set()
                proceed.wait(5)
                return real_apply(records)

            registry._observe_batch_sync = slow_apply
            asyncio.create_task(registry.close())
            await asyncio.to_thread(entered.wait, 5)

        thread = threading.Thread(target=lambda: asyncio.run(runner()))
        thread.start()
        self.assertTrue(await asyncio.to_thread(entered.wait, 5))
        await asyncio.sleep(0.05)
        proceed.set()
        await asyncio.to_thread(thread.join, 5)
        self.assertFalse(thread.is_alive())

        reopened = self.registry()
        persisted = await reopened.recent_by_author(10, 30)
        self.assertEqual([item.message_id for item in persisted], [601])

    async def test_close_retries_transient_database_locked_and_persists_batch(self):
        registry = self.registry()
        registry.CLOSE_FLUSH_RETRY_DELAYS = (0.01, 0.01)
        registry.open(flush_interval=60.0)
        await registry.initialize()
        await registry.observe(self.record(602, minute=2))

        real_apply = registry._observe_batch_sync
        attempts = {"count": 0}

        def fail_once_locked(records):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return real_apply(records)

        registry._observe_batch_sync = fail_once_locked
        await registry.close()

        self.assertEqual(attempts["count"], 2)
        self.assertEqual(len(registry._pending), 0)
        self.assertIsNone(registry._db._connection)
        reopened = self.registry()
        persisted = await reopened.recent_by_author(10, 30)
        self.assertEqual([item.message_id for item in persisted], [602])


if __name__ == "__main__":
    unittest.main()
