import asyncio
import csv
import importlib.util
import sqlite3
import sys
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

HISTORY_PATH = Path(__file__).parents[1] / "NHCogs" / "traffic" / "history.py"
SPEC = importlib.util.spec_from_file_location("traffic_history_under_test", HISTORY_PATH)
history_module = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = history_module
SPEC.loader.exec_module(history_module)


class TrafficHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.start = datetime(2026, 12, 10, tzinfo=timezone.utc)
        self.end = self.start + timedelta(minutes=1)
        clock = patch.object(
            history_module, "_now", return_value=int(self.start.timestamp()) * 1_000_000
        )
        clock.start()
        self.addCleanup(clock.stop)

    async def start_history(self, path=None):
        history = history_module.TrafficHistory(path or (self.directory / "traffic.sqlite3"))
        self.addAsyncCleanup(history.close)
        await history.start()
        return history

    async def export(self, history, guild_id=1, part_bytes=4096, max_parts=5):
        return await history.export(
            guild_id,
            self.start,
            self.end,
            self.directory,
            part_bytes,
            max_parts,
        )

    async def test_export_flushes_and_filters_rows_by_guild(self):
        history = await self.start_history()
        history.emit("operation_started", guild_id=1, operation_id=10, handler="chosen")
        history.emit("operation_started", guild_id=2, operation_id=11, handler="other")
        history.emit("operation_started", channel_id=21, operation_id=12, handler="unscoped")
        history.emit("transport_traced", guild_id=2, handler="private")
        history.emit("http_attempt_response", guild_id=1, operation_id=10, status=200)
        rows = read_csv(await self.export(history))

        self.assertNotIn("coverage_scope", rows[0])
        self.assertEqual(
            [row["event"] for row in rows],
            ["capture_start", "operation_started", "transport_traced", "http_attempt_response"],
        )
        self.assertEqual([row["guild_id"] for row in rows], ["", "1", "", "1"])
        self.assertEqual([row["handler"] for row in rows], ["", "chosen", "", ""])
        self.assertEqual([row["operation_id"] for row in rows], ["", "10", "", "10"])
        self.assertEqual(
            [(row["timestamp"], int(row["seq"])) for row in rows],
            sorted((row["timestamp"], int(row["seq"])) for row in rows),
        )

    async def test_export_rotates_whole_rows_sanitizes_cells_and_removes_oversized_parts(self):
        history = await self.start_history()
        for operation_id in range(5):
            history.emit(
                "operation_started",
                guild_id=1,
                operation_id=operation_id,
                handler=" \t\n=SUM(1,2)",
                cog="Café",
            )

        with self.assertRaisesRegex(ValueError, "too large"):
            await self.export(history, part_bytes=690, max_parts=1)
        self.assertEqual(list(self.directory.glob("*.csv")), [])

        parts = await self.export(history, part_bytes=690, max_parts=8)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(path.stat().st_size <= 690 for path in parts))
        rows = [row for row in read_csv(parts) if row["event"] == "operation_started"]
        self.assertEqual([row["operation_id"] for row in rows], ["0", "1", "2", "3", "4"])
        self.assertEqual({row["handler"] for row in rows}, {"' \t\n=SUM(1,2)"})
        self.assertEqual({row["cog"] for row in rows}, {"Café"})

    async def test_export_excludes_rows_emitted_after_its_capture_boundary(self):
        history = await self.start_history()
        history.emit("operation_started", guild_id=1, operation_id=10)
        file_requested, resume_file = Event(), Event()
        open_file = Path.open

        def delayed_csv(path, *args, **kwargs):
            if path.suffix == ".csv":
                file_requested.set()
                if not resume_file.wait(5):
                    raise TimeoutError("The test did not release the CSV writer")
            return open_file(path, *args, **kwargs)

        with patch.object(Path, "open", delayed_csv):
            pending = asyncio.create_task(self.export(history))
            try:
                self.assertTrue(await asyncio.to_thread(file_requested.wait, 5))
                history.emit("operation_started", guild_id=1, operation_id=11)
                await history.forget_guild(2)
            finally:
                resume_file.set()
                parts = await pending

        self.assertEqual([row["operation_id"] for row in read_csv(parts)], ["", "10"])

    async def test_export_pages_same_timestamp_events_in_sequence_order(self):
        fixed_time = history_module._now()
        with patch.object(history_module, "_now", return_value=fixed_time):
            history = await self.start_history()
            for operation_id in range(600):
                history.emit("operation_started", guild_id=1, operation_id=operation_id)
                history.emit("http_attempt_response", guild_id=2, operation_id=operation_id)
            rows = read_csv(await self.export(history, part_bytes=50_000))

        self.assertEqual([int(row["operation_id"]) for row in rows[1:]], list(range(600)))
        self.assertEqual(len({row["timestamp"] for row in rows}), 1)

    async def test_forget_guild_removes_its_queued_rows_and_preserves_other_guilds(self):
        history = await self.start_history()
        history.emit("operation_started", guild_id=1, operation_id=10)
        history.emit("operation_started", guild_id=2, operation_id=11)
        await history.forget_guild(1)
        await history.close()
        reloaded = await self.start_history()

        own_parts = await self.export(reloaded)
        own_rows = read_csv(own_parts)
        for part in own_parts:
            part.unlink()
        other_rows = read_csv(await self.export(reloaded, guild_id=2))

        self.assertEqual({row["guild_id"] for row in own_rows}, {""})
        self.assertEqual({row["operation_id"] for row in other_rows}, {"", "11"})
        self.assertEqual(len({row["run"] for row in own_rows}), 2)
        self.assertIn("capture_end", {row["event"] for row in own_rows})
        self.assertIn("capture_stopped", {row["reason"] for row in own_rows})

    async def test_mid_run_export_uses_versions_recorded_before_reload(self):
        begin = history_module._now()
        historical_versions = {"Red-DiscordBot": "3.5.23", "discord.py": "2.7.0"}
        new_versions = {"Red-DiscordBot": "3.5.24", "discord.py": "2.7.1"}
        with (
            patch("importlib.metadata.version", side_effect=historical_versions.__getitem__),
            patch.object(history_module, "_now", return_value=begin - 1_000_000),
        ):
            history = await self.start_history()
        with patch.object(history_module, "_now", return_value=begin + 1_000_000):
            history.emit("operation_started", guild_id=1, operation_id=10)
            await history.close()
        with (
            patch("importlib.metadata.version", side_effect=new_versions.__getitem__),
            patch.object(history_module, "_now", return_value=begin + 2_000_000),
        ):
            reloaded = await self.start_history()
            reloaded.emit("operation_started", guild_id=1, operation_id=11)
            rows = read_csv(await self.export(reloaded))

        self.assertEqual([row["event"] for row in rows].count("capture_start"), 1)
        operations = {row["operation_id"]: row for row in rows if row["operation_id"]}
        self.assertEqual(operations["10"]["capture_started_at"], "2026-12-09T23:59:59.000000Z")
        self.assertEqual(operations["10"]["red_version"], "3.5.23")
        self.assertEqual(operations["10"]["discord_py_version"], "2.7.0")
        self.assertEqual(operations["11"]["capture_started_at"], "2026-12-10T00:00:02.000000Z")
        self.assertEqual(operations["11"]["red_version"], "3.5.24")
        self.assertEqual(operations["11"]["discord_py_version"], "2.7.1")

    async def test_storage_limit_retains_recent_rows_and_marks_older_windows(self):
        base = history_module._now()
        with patch.object(history_module, "_ROW_LIMIT", 8):
            history = await self.start_history()
            with patch.object(history_module, "_now", return_value=base + 100):
                history.emit("operation_started", guild_id=1, operation_id=10)
            with patch.object(history_module, "_now", return_value=base + 3_000_000):
                for operation_id in range(11, 25):
                    history.emit("operation_started", guild_id=1, operation_id=operation_id)
                older = await history.export(
                    1,
                    self.start,
                    self.start + timedelta(seconds=1),
                    self.directory,
                    4096,
                    3,
                )
                older_rows = read_csv(older)
                for part in older:
                    part.unlink()
                rows = read_csv(await self.export(history))

        self.assertLessEqual(len(rows), 8)
        self.assertIn("24", {row["operation_id"] for row in rows})
        self.assertNotIn("10", {row["operation_id"] for row in older_rows})
        self.assertIn("storage_limit", {row["reason"] for row in older_rows})

    async def test_retention_excludes_expired_events_after_restart(self):
        now = history_module._now()
        shift = timedelta(days=history_module.RETENTION_DAYS + 1)
        offset = int(shift.total_seconds() * 1_000_000)
        with patch.object(history_module, "_now", return_value=now - offset):
            history = await self.start_history()
            history.emit("operation_started", guild_id=1, operation_id=10)
            await history.close()
        reloaded = await self.start_history()
        reloaded.emit("operation_started", guild_id=1, operation_id=11)

        expired = await reloaded.export(
            1,
            self.start - shift,
            self.end - shift,
            self.directory,
            4096,
            2,
        )
        self.assertEqual(expired, [])
        rows = read_csv(await self.export(reloaded))
        self.assertEqual({row["operation_id"] for row in rows}, {"", "11"})

    async def test_removal_drops_ongoing_operations_even_after_rejoining(self):
        history = await self.start_history()
        history.emit("operation_started", guild_id=1, operation_id=10)
        await history.forget_guild(1)
        history.emit("http_attempt_response", guild_id=1, operation_id=10)
        history.emit("operation_started", guild_id=1, operation_id=11)
        history.allow_guild(1)
        history.emit("operation_finished", guild_id=1, operation_id=10)
        history.emit("operation_finished", guild_id=1, operation_id=11)
        history.emit("operation_started", guild_id=1, operation_id=12)

        rows = read_csv(await self.export(history))
        self.assertEqual([row["operation_id"] for row in rows], ["", "12"])

    async def test_unavailable_storage_recovers_and_exports_queue_and_writer_gaps(self):
        parent = self.directory / "unavailable"
        parent.write_text("Blocks database directory creation", encoding="utf-8")
        with (
            patch.object(history_module, "_RETRY_SECONDS", 0.01),
            patch.object(history_module, "_EVENT_LIMIT", 1),
        ):
            with self.assertLogs(history_module.logger, level="WARNING"):
                history = await self.start_history(parent / "traffic.sqlite3")
            self.assertEqual(history.health, "unavailable")
            history.emit("operation_started", guild_id=1, operation_id=10)
            history.emit("operation_started", guild_id=1, operation_id=11)
            history.emit("operation_started", guild_id=2, operation_id=12)
            parent.unlink()
            await asyncio.wait_for(self.wait_for_writer(history), 5)
            rows = read_csv(await self.export(history))

        self.assertEqual({row["operation_id"] for row in rows}, {"", "10"})
        self.assertIn("writer_failure", {row["reason"] for row in rows})
        overflow = [row for row in rows if row["reason"] == "queue_overflow"]
        self.assertEqual([row["dropped_events"] for row in overflow], ["2"])

    async def test_failed_write_batch_is_reported_as_a_gap(self):
        path = self.directory / "traffic.sqlite3"
        with patch.object(history_module, "_RETRY_SECONDS", 0.01):
            history = await self.start_history(path)
            with closing(sqlite3.connect(path)) as external_writer:
                external_writer.execute("BEGIN IMMEDIATE")
                with self.assertLogs(history_module.logger, level="WARNING"):
                    history.emit("operation_started", guild_id=1, operation_id=10)
                    await self.wait_for_health(history, {"unavailable"})
            await self.wait_for_health(history, {"capturing", "degraded"})
            history.emit("operation_started", guild_id=1, operation_id=11)
            rows = read_csv(await self.export(history))

        self.assertEqual({row["operation_id"] for row in rows}, {"", "11"})
        self.assertEqual(
            [row["dropped_events"] for row in rows if row["reason"] == "writer_failure"],
            ["1"],
        )

    @staticmethod
    async def wait_for_writer(history):
        await TrafficHistoryTests.wait_for_health(history, {"capturing", "degraded"})

    @staticmethod
    async def wait_for_health(history, states):
        for _ in range(500):
            if history.health in states:
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"Expected writer state in {states}, got {history.health}")


def read_csv(parts):
    rows = []
    for path in parts:
        with path.open(encoding="utf-8", newline="") as stream:
            rows.extend(csv.DictReader(stream))
    return rows
