import asyncio
import importlib.util
import sqlite3
import sys
import threading
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.storage_loader import load_shared_storage

load_shared_storage()
MODULE_PATH = Path(__file__).parents[1] / "NHCogs" / "nhmisc" / "activity_storage.py"
SPEC = importlib.util.spec_from_file_location("nhmisc_activity_storage_test", MODULE_PATH)
activity_storage = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = activity_storage
SPEC.loader.exec_module(activity_storage)


class ActivityStoreLeaderboardTests(unittest.IsolatedAsyncioTestCase):
    async def test_member_activity_summary_does_not_infer_zero_from_guild_history(self):
        with TemporaryDirectory() as directory:
            store = activity_storage.ActivityStore(Path(directory) / "activity.sqlite3")
            await store.initialize()
            await store.record_message(
                guild_id=1,
                date_utc=date(2026, 7, 25),
                hour_utc=12,
                user_id=42,
                channel_id=100,
                thread_id=None,
                now_utc=datetime(2026, 7, 25, 12, tzinfo=timezone.utc),
            )
            await store.close_stale_days(
                guild_id=1, current_date_utc=date(2026, 7, 26), member_count=100,
            )
            await store.prune_detail_rows_older_than(1, date(2026, 7, 26))
            for guild_id, user_id in ((1, 42), (1, 99), (2, 42)):
                with self.subTest(guild_id=guild_id, user_id=user_id):
                    summary = await store.get_member_activity_summary(
                        guild_id=guild_id,
                        user_id=user_id,
                        start_date_utc=date(2026, 7, 25),
                        end_date_utc=date(2026, 7, 27),
                    )
                    self.assertEqual(summary, {
                        "messages": None,
                        "active_days": None,
                        "distinct_channels": None,
                        "availability": "no_data",
                        "coverage": "unknown",
                    })

    async def test_member_activity_summary_counts_retained_days_and_parent_channels(self):
        with TemporaryDirectory() as directory:
            store = activity_storage.ActivityStore(Path(directory) / "activity.sqlite3")
            await store.initialize()
            for guild_id, user_id, day, channel_id, thread_id in (
                (1, 42, 24, 100, None),
                (1, 42, 25, 100, None),
                (1, 42, 25, 100, 101),
                (1, 42, 27, 200, None),
                (1, 42, 28, 300, None),
                (1, 99, 26, 300, None),
                (2, 42, 26, 300, None),
            ):
                await store.record_message(
                    guild_id=guild_id,
                    date_utc=date(2026, 7, day),
                    hour_utc=12,
                    user_id=user_id,
                    channel_id=channel_id,
                    thread_id=thread_id,
                    now_utc=datetime(2026, 7, day, 12, tzinfo=timezone.utc),
                )
            await store.close_stale_days(
                guild_id=1,
                current_date_utc=date(2026, 7, 29),
                member_count=100,
            )

            summary = await store.get_member_activity_summary(
                guild_id=1,
                user_id=42,
                start_date_utc=date(2026, 7, 25),
                end_date_utc=date(2026, 7, 27),
            )

        self.assertEqual(summary, {
            "messages": 3,
            "active_days": 2,
            "distinct_channels": 2,
            "availability": "observed",
            "coverage": "unknown",
        })

    async def test_guild_user_counts_aggregate_date_range_and_apply_limit(self):
        with TemporaryDirectory() as directory:
            store = activity_storage.ActivityStore(Path(directory) / "activity.sqlite3")
            await store.initialize()

            async def record(
                *,
                guild_id: int,
                day: date,
                user_id: int,
                channel_id: int,
                count: int,
            ) -> None:
                for _ in range(count):
                    await store.record_message(
                        guild_id=guild_id,
                        date_utc=day,
                        hour_utc=12,
                        user_id=user_id,
                        channel_id=channel_id,
                        thread_id=None,
                        now_utc=datetime(2026, 7, 27, 12, tzinfo=timezone.utc),
                    )

            await record(
                guild_id=1,
                day=date(2026, 7, 26),
                user_id=20,
                channel_id=100,
                count=2,
            )
            await record(
                guild_id=1,
                day=date(2026, 7, 27),
                user_id=20,
                channel_id=200,
                count=2,
            )
            await record(
                guild_id=1,
                day=date(2026, 7, 27),
                user_id=10,
                channel_id=100,
                count=3,
            )
            await record(
                guild_id=1,
                day=date(2026, 7, 27),
                user_id=30,
                channel_id=200,
                count=3,
            )
            await record(
                guild_id=1,
                day=date(2026, 7, 25),
                user_id=40,
                channel_id=100,
                count=10,
            )
            await record(
                guild_id=2,
                day=date(2026, 7, 27),
                user_id=50,
                channel_id=100,
                count=20,
            )

            rows = await store.get_guild_user_counts(
                guild_id=1,
                end_date_utc=date(2026, 7, 27),
                days=2,
                limit=2,
            )

        self.assertEqual(
            [(row.user_id, row.message_count) for row in rows],
            [(20, 4), (10, 3)],
        )

    async def test_guild_user_counts_include_closed_days(self):
        with TemporaryDirectory() as directory:
            store = activity_storage.ActivityStore(Path(directory) / "activity.sqlite3")
            await store.initialize()

            for _ in range(100):
                await store.record_message(
                    guild_id=1,
                    date_utc=date(2026, 7, 26),
                    hour_utc=12,
                    user_id=10,
                    channel_id=100,
                    thread_id=None,
                    now_utc=datetime(2026, 7, 26, 12, tzinfo=timezone.utc),
                )
            await store.close_stale_days(
                guild_id=1,
                current_date_utc=date(2026, 7, 27),
                member_count=1_000,
            )
            for _ in range(5):
                await store.record_message(
                    guild_id=1,
                    date_utc=date(2026, 7, 27),
                    hour_utc=12,
                    user_id=20,
                    channel_id=100,
                    thread_id=None,
                    now_utc=datetime(2026, 7, 27, 12, tzinfo=timezone.utc),
                )

            rows = await store.get_guild_user_counts(
                guild_id=1,
                end_date_utc=date(2026, 7, 27),
                days=2,
                limit=20,
            )

        self.assertEqual(
            [(row.user_id, row.message_count) for row in rows],
            [(10, 100), (20, 5)],
        )

    async def test_delete_user_everywhere_removes_personal_activity_details(self):
        with TemporaryDirectory() as directory:
            store = activity_storage.ActivityStore(Path(directory) / "activity.sqlite3")
            await store.initialize()
            day = date(2026, 8, 4)
            now = datetime(2026, 8, 4, 12, tzinfo=timezone.utc)
            for user_id in (42, 42, 99):
                await store.record_message(
                    guild_id=1,
                    date_utc=day,
                    hour_utc=12,
                    user_id=user_id,
                    channel_id=100,
                    thread_id=None,
                    now_utc=now,
                )

            await store.delete_user_everywhere(42)

            rows = await store.get_guild_user_counts(
                guild_id=1,
                end_date_utc=day,
                days=1,
                limit=20,
            )
            deleted_distribution = await store.get_user_channel_distribution(
                guild_id=1,
                user_id=42,
                end_date_utc=day,
                days=1,
            )
            remaining_distribution = await store.get_user_channel_distribution(
                guild_id=1,
                user_id=99,
                end_date_utc=day,
                days=1,
            )

        self.assertEqual(
            [(row.user_id, row.message_count) for row in rows],
            [(99, 1)],
        )
        self.assertEqual(deleted_distribution.total_messages, 0)
        self.assertEqual(deleted_distribution.top_locations, [])
        self.assertEqual(remaining_distribution.total_messages, 1)

    async def test_batched_writes_aggregate_in_memory_and_flush_on_read_and_close(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "activity.sqlite3"
            store = activity_storage.ActivityStore(path)
            store.open(flush_interval=60.0)
            try:
                await store.initialize()
                day = date(2026, 7, 25)
                emoji = activity_storage.EmojiInfo(77, "wave", False)
                for minute in range(3):
                    await store.record_message(
                        guild_id=1,
                        date_utc=day,
                        hour_utc=12,
                        user_id=42,
                        channel_id=100,
                        thread_id=None,
                        now_utc=datetime(2026, 7, 25, 12, minute, tzinfo=timezone.utc),
                        emojis=(emoji,),
                    )
                await store.record_emoji_reaction(1, day, 100, emoji, 1)

                # Still buffered before a read or explicit flush
                self.assertEqual(store._pending.event_count, 4)

                # Reading flushes buffered counters atomically
                rows = await store.get_guild_user_counts(
                    guild_id=1, end_date_utc=day, days=1, limit=10,
                )
                counts = await store.get_emoji_counts(1, day, days=1)
                self.assertEqual(store._pending.event_count, 0)
                self.assertEqual([(row.user_id, row.message_count) for row in rows], [(42, 3)])
                self.assertEqual([(c.message_uses, c.reaction_uses) for c in counts], [(3, 1)])

                # Another buffered write is flushed automatically on close()
                await store.record_message(
                    guild_id=1,
                    date_utc=day,
                    hour_utc=13,
                    user_id=42,
                    channel_id=100,
                    thread_id=None,
                    now_utc=datetime(2026, 7, 25, 13, 0, tzinfo=timezone.utc),
                )
            finally:
                await store.close()

            reopened = activity_storage.ActivityStore(path)
            rows_after = await reopened.get_guild_user_counts(
                guild_id=1, end_date_utc=day, days=1, limit=10,
            )
            self.assertEqual([(row.user_id, row.message_count) for row in rows_after], [(42, 4)])

    async def test_cancelled_flush_does_not_double_count_committed_batch(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "activity.sqlite3"
            store = activity_storage.ActivityStore(path)
            store.open(flush_interval=60.0)
            await store.initialize()
            day = date(2026, 7, 25)
            await store.record_message(
                guild_id=1,
                date_utc=day,
                hour_utc=12,
                user_id=42,
                channel_id=100,
                thread_id=None,
                now_utc=datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc),
            )

            entered = threading.Event()
            proceed = threading.Event()
            real_apply = store._apply_batch_sync

            def slow_apply(batch):
                entered.set()
                proceed.wait(5)
                return real_apply(batch)

            store._apply_batch_sync = slow_apply
            flush_task = asyncio.create_task(store.flush())
            await asyncio.to_thread(entered.wait, 5)
            flush_task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await flush_task
            proceed.set()
            await store.close()

            reopened = activity_storage.ActivityStore(path)
            rows = await reopened.get_guild_user_counts(
                guild_id=1, end_date_utc=day, days=1, limit=10,
            )
            self.assertEqual([(row.user_id, row.message_count) for row in rows], [(42, 1)])

    async def test_failed_read_flush_rearms_periodic_timer(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "activity.sqlite3"
            store = activity_storage.ActivityStore(path)
            store.open(flush_interval=0.05)
            try:
                await store.initialize()
                day = date(2026, 7, 25)
                await store.record_message(
                    guild_id=1,
                    date_utc=day,
                    hour_utc=12,
                    user_id=42,
                    channel_id=100,
                    thread_id=None,
                    now_utc=datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc),
                )

                real_apply = store._apply_batch_sync
                calls = {"count": 0}

                def fail_once(batch):
                    calls["count"] += 1
                    if calls["count"] == 1:
                        raise sqlite3.OperationalError("transient busy")
                    return real_apply(batch)

                store._apply_batch_sync = fail_once
                with self.assertRaises(sqlite3.OperationalError):
                    await store.get_guild_user_counts(
                        guild_id=1, end_date_utc=day, days=1, limit=10,
                    )
                self.assertEqual(store._pending.event_count, 1)
                self.assertIsNotNone(store._flush_handle)

                await asyncio.sleep(0.15)
                self.assertEqual(store._pending.event_count, 0)
            finally:
                await store.close()

            reopened = activity_storage.ActivityStore(path)
            rows = await reopened.get_guild_user_counts(
                guild_id=1, end_date_utc=day, days=1, limit=10,
            )
            self.assertEqual([(row.user_id, row.message_count) for row in rows], [(42, 1)])

    async def test_cancelled_close_still_flushes_and_releases_sqlite_handle(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "activity.sqlite3"
            store = activity_storage.ActivityStore(path)
            store.open(flush_interval=0.01)
            await store.initialize()
            day = date(2026, 11, 29)
            await store.record_message(
                guild_id=1,
                date_utc=day,
                hour_utc=12,
                user_id=42,
                channel_id=100,
                thread_id=None,
                now_utc=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
            )

            entered = threading.Event()
            proceed = threading.Event()
            real_apply = store._apply_batch_sync

            def slow_apply(batch):
                entered.set()
                proceed.wait(5)
                return real_apply(batch)

            store._apply_batch_sync = slow_apply
            await asyncio.to_thread(entered.wait, 5)

            close_task = asyncio.create_task(store.close())
            await asyncio.sleep(0)
            close_task.cancel()
            await asyncio.sleep(0)
            proceed.set()
            with self.assertRaises(asyncio.CancelledError):
                await close_task

            self.assertIsNone(store._db._connection)
            reopened = activity_storage.ActivityStore(path)
            rows = await reopened.get_guild_user_counts(
                guild_id=1, end_date_utc=day, days=1, limit=10,
            )
            self.assertEqual([(row.user_id, row.message_count) for row in rows], [(42, 1)])
            path.unlink()

    async def test_failed_flush_merge_preserves_earlier_message_started_at_over_later_reaction(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "activity.sqlite3"
            store = activity_storage.ActivityStore(path)
            store.open(flush_interval=60.0)
            await store.initialize()
            day = date(2026, 11, 29)
            message_time = datetime(2026, 11, 29, 12, 23, tzinfo=timezone.utc)
            await store.record_message(
                guild_id=1,
                date_utc=day,
                hour_utc=12,
                user_id=42,
                channel_id=100,
                thread_id=None,
                now_utc=message_time,
            )

            entered = threading.Event()
            proceed = threading.Event()
            real_apply = store._apply_batch_sync
            calls = {"count": 0}

            def fail_first(batch):
                calls["count"] += 1
                if calls["count"] == 1:
                    entered.set()
                    proceed.wait(5)
                    raise sqlite3.OperationalError("transient busy")
                return real_apply(batch)

            store._apply_batch_sync = fail_first
            try:
                flush_task = asyncio.create_task(store.flush())
                await asyncio.to_thread(entered.wait, 5)
                flush_task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await flush_task

                await store.record_emoji_reaction(
                    guild_id=1,
                    date_utc=day,
                    channel_id=100,
                    emoji=activity_storage.EmojiInfo(emoji_id=9001, name="spark", animated=False),
                    delta=1,
                )
            finally:
                proceed.set()
                await store.close()

            conn = sqlite3.connect(path)
            try:
                started_at = conn.execute(
                    "SELECT started_at_utc FROM activity_open_day WHERE guild_id = 1"
                ).fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(started_at, message_time.isoformat())

    async def test_asyncio_run_shutdown_with_inflight_close_does_not_hang_or_double_count(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "activity.sqlite3"
            day = date(2026, 11, 29)
            entered = threading.Event()
            proceed = threading.Event()

            async def runner():
                store = activity_storage.ActivityStore(path)
                store.open(flush_interval=60.0)
                await store.initialize()
                await store.record_message(
                    guild_id=1,
                    date_utc=day,
                    hour_utc=12,
                    user_id=42,
                    channel_id=100,
                    thread_id=None,
                    now_utc=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
                )
                real_apply = store._apply_batch_sync

                def slow_apply(batch):
                    entered.set()
                    proceed.wait(5)
                    return real_apply(batch)

                store._apply_batch_sync = slow_apply
                asyncio.create_task(store.close())
                await asyncio.to_thread(entered.wait, 5)
                # Return immediately so asyncio.run() cancels all remaining tasks

            def run_loop():
                asyncio.run(runner())

            thread = threading.Thread(target=run_loop)
            thread.start()
            self.assertTrue(await asyncio.to_thread(entered.wait, 5))
            await asyncio.sleep(0.05)
            proceed.set()
            await asyncio.to_thread(thread.join, 5)
            self.assertFalse(thread.is_alive())

            reopened = activity_storage.ActivityStore(path)
            rows = await reopened.get_guild_user_counts(
                guild_id=1, end_date_utc=day, days=1, limit=10,
            )
            self.assertEqual([(row.user_id, row.message_count) for row in rows], [(42, 1)])

    async def test_close_retries_transient_database_locked_and_persists_batch(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "activity.sqlite3"
            store = activity_storage.ActivityStore(path)
            store.CLOSE_FLUSH_RETRY_DELAYS = (0.01, 0.01)
            store.open(flush_interval=60.0)
            await store.initialize()
            day = date(2026, 11, 29)
            await store.record_message(
                guild_id=1,
                date_utc=day,
                hour_utc=12,
                user_id=42,
                channel_id=100,
                thread_id=None,
                now_utc=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
            )
            real_apply = store._apply_batch_sync
            attempts = {"count": 0}

            def fail_once_locked(batch):
                attempts["count"] += 1
                if attempts["count"] == 1:
                    raise sqlite3.OperationalError("database is locked")
                return real_apply(batch)

            store._apply_batch_sync = fail_once_locked
            await store.close()

            self.assertEqual(attempts["count"], 2)
            self.assertEqual(store._pending.event_count, 0)
            self.assertIsNone(store._db._connection)
            reopened = activity_storage.ActivityStore(path)
            rows = await reopened.get_guild_user_counts(
                guild_id=1, end_date_utc=day, days=1, limit=10,
            )
            self.assertEqual([(row.user_id, row.message_count) for row in rows], [(42, 1)])


    async def test_cancelled_sync_operation_close_does_not_block_event_loop(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "activity.sqlite3"
            store = activity_storage.ActivityStore(path)
            store.open(flush_interval=60.0)
            await store.initialize()

            entered = threading.Event()
            proceed = threading.Event()
            real_close_stale = store._close_stale_days_sync

            def slow_close_stale(*args):
                entered.set()
                proceed.wait(5)
                return real_close_stale(*args)

            store._close_stale_days_sync = slow_close_stale
            op_task = asyncio.create_task(
                store.close_stale_days(
                    guild_id=1, current_date_utc=date(2026, 11, 30), member_count=10
                )
            )
            await asyncio.to_thread(entered.wait, 5)
            op_task.cancel()
            await asyncio.sleep(0)

            close_task = asyncio.create_task(store.close())
            tick_fired = asyncio.Event()
            asyncio.get_running_loop().call_later(0.01, tick_fired.set)
            # Event loop stays responsive while close() waits for the cancelled worker
            await asyncio.wait_for(tick_fired.wait(), timeout=0.2)
            proceed.set()
            with self.assertRaises(asyncio.CancelledError):
                await op_task
            await close_task
            self.assertIsNone(store._db._connection)

    async def test_flush_preserves_pending_batch_when_run_in_executor_fails(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "activity.sqlite3"
            store = activity_storage.ActivityStore(path)
            store.open(flush_interval=60.0)
            try:
                await store.initialize()
                await store.record_message(
                    guild_id=1,
                    date_utc=date(2026, 11, 29),
                    hour_utc=12,
                    user_id=42,
                    channel_id=100,
                    thread_id=None,
                    now_utc=datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc),
                )
                loop = asyncio.get_running_loop()
                real_run_in_executor = loop.run_in_executor
                loop.run_in_executor = lambda *_args, **_kwargs: (_ for _ in ()).throw(
                    RuntimeError("Executor shutdown has been called")
                )
                try:
                    with self.assertRaisesRegex(RuntimeError, "Executor shutdown"):
                        await store.flush()
                finally:
                    loop.run_in_executor = real_run_in_executor
                self.assertEqual(store._pending.event_count, 1)
            finally:
                await store.close()


if __name__ == "__main__":
    unittest.main()
