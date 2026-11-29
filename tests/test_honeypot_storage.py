import asyncio
import sqlite3
import threading
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.storage_loader import load_shared_storage


def load_storage_module():
    return load_shared_storage()


class SharedStorageTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.database_path = Path(self.directory.name) / "storage.sqlite3"

    def test_connect_configures_the_shared_sqlite_contract(self):
        storage = load_storage_module()

        with closing(storage.connect(self.database_path)) as connection:
            row = connection.execute("SELECT 1 AS value").fetchone()
            foreign_keys = connection.execute("PRAGMA foreign_keys").fetchone()[0]
            busy_timeout = connection.execute("PRAGMA busy_timeout").fetchone()[0]
            journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]

        self.assertIsInstance(row, sqlite3.Row)
        self.assertEqual(row["value"], 1)
        self.assertEqual(foreign_keys, 1)
        self.assertEqual(busy_timeout, 5000)
        self.assertEqual(journal_mode, "wal")

    def test_failed_migration_rolls_back_only_that_step_and_keeps_its_version(self):
        storage = load_storage_module()

        def create_retained_table(connection):
            connection.execute("CREATE TABLE retained (value TEXT NOT NULL)")
            connection.execute("INSERT INTO retained VALUES ('kept')")

        def fail_after_writing(connection):
            connection.execute("CREATE TABLE rolled_back (value TEXT NOT NULL)")
            connection.execute("INSERT INTO rolled_back VALUES ('discarded')")
            raise RuntimeError("planned migration failure")

        with closing(storage.connect(self.database_path)) as connection:
            with self.assertRaisesRegex(RuntimeError, "sample storage migration 1"):
                storage.apply_migrations(
                    connection,
                    (create_retained_table, fail_after_writing),
                    label="sample storage",
                )

            version = connection.execute("PRAGMA user_version").fetchone()[0]
            retained = connection.execute("SELECT value FROM retained").fetchone()[0]
            rolled_back = connection.execute(
                "SELECT name FROM sqlite_master WHERE name = 'rolled_back'"
            ).fetchone()

        self.assertEqual(version, 1)
        self.assertEqual(retained, "kept")
        self.assertIsNone(rolled_back)

    def test_migrations_reject_a_database_from_a_newer_schema(self):
        storage = load_storage_module()

        with closing(storage.connect(self.database_path)) as connection:
            connection.execute("PRAGMA user_version = 2")

            with self.assertRaisesRegex(
                ValueError, "sample storage schema version 2 is newer than supported version 1"
            ):
                storage.apply_migrations(connection, (lambda _connection: None,), label="sample storage")

    def test_connection_manager_reuses_persistent_connection_and_releases_on_close(self):
        storage = load_storage_module()
        manager = storage.SQLiteConnectionManager(self.database_path)
        manager.open()
        try:
            with manager.transaction() as first:
                first.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL)")
                first.execute("INSERT INTO items VALUES (1, 'alpha')")
            with manager.connection() as second:
                row = second.execute("SELECT name FROM items WHERE id = 1").fetchone()
            self.assertIs(first, second)
            self.assertEqual(row["name"], "alpha")
        finally:
            manager.close()

        self.assertFalse(manager.is_persistent)
        with manager.connection() as third:
            row = third.execute("SELECT name FROM items WHERE id = 1").fetchone()
        self.assertIsNot(first, third)
        self.assertEqual(row["name"], "alpha")

    def test_connection_manager_rolls_back_failed_transaction_without_poisoning_connection(self):
        storage = load_storage_module()
        manager = storage.SQLiteConnectionManager(self.database_path, persistent=True)
        try:
            with manager.transaction() as conn:
                conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
                conn.execute("INSERT INTO items VALUES (1)")
            with self.assertRaises(RuntimeError):
                with manager.transaction() as conn:
                    conn.execute("INSERT INTO items VALUES (2)")
                    raise RuntimeError("boom")
            with manager.connection() as conn:
                ids = [row["id"] for row in conn.execute("SELECT id FROM items ORDER BY id")]
            self.assertEqual(ids, [1])
        finally:
            manager.close()

    def test_nested_connection_inside_transaction_preserves_uncommitted_writes(self):
        storage = load_storage_module()
        manager = storage.SQLiteConnectionManager(self.database_path, persistent=True)
        try:
            with manager.transaction() as conn:
                conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
            with manager.transaction() as outer:
                outer.execute("INSERT INTO items VALUES (1)")
                with manager.connection() as inner:
                    self.assertIs(outer, inner)
                    count = inner.execute("SELECT COUNT(*) FROM items").fetchone()[0]
                    self.assertEqual(count, 1)
            with manager.connection() as verify:
                ids = [row["id"] for row in verify.execute("SELECT id FROM items")]
            self.assertEqual(ids, [1])
        finally:
            manager.close()

    def test_close_prevents_waiting_worker_from_reopening_persistent_connection(self):
        storage = load_storage_module()
        manager = storage.SQLiteConnectionManager(self.database_path, persistent=True)
        with manager.transaction() as conn:
            conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
            conn.execute("INSERT INTO items VALUES (7)")

        worker_started = threading.Event()
        worker_results: list[int] = []

        def worker():
            worker_started.set()
            with manager.connection() as conn:
                worker_results.append(
                    conn.execute("SELECT id FROM items").fetchone()["id"]
                )

        with manager._lock:
            thread = threading.Thread(target=worker)
            thread.start()
            self.assertTrue(worker_started.wait(timeout=5))
            manager.close()

        thread.join(timeout=5)
        self.assertEqual(worker_results, [7])
        self.assertFalse(manager.is_persistent)
        self.assertIsNone(manager._connection)

    def test_nested_transaction_rolls_back_together_with_outer_transaction(self):
        storage = load_storage_module()
        manager = storage.SQLiteConnectionManager(self.database_path, persistent=True)
        try:
            with manager.transaction() as conn:
                conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY)")
            with self.assertRaisesRegex(RuntimeError, "abort outer"):
                with manager.transaction() as outer:
                    outer.execute("INSERT INTO items VALUES (1)")
                    with manager.transaction() as inner:
                        inner.execute("INSERT INTO items VALUES (2)")
                    raise RuntimeError("abort outer")
            with manager.connection() as verify:
                ids = [row["id"] for row in verify.execute("SELECT id FROM items")]
            self.assertEqual(ids, [])
        finally:
            manager.close()

    def test_close_sqlite_async_does_not_rerun_closer_on_closer_runtime_error(self):
        storage = load_storage_module()
        calls = 0

        def failing_closer():
            nonlocal calls
            calls += 1
            raise RuntimeError("closer failure")

        async def run():
            with self.assertRaisesRegex(RuntimeError, "closer failure"):
                await storage.close_sqlite_async(failing_closer)

        asyncio.run(run())
        self.assertEqual(calls, 1)


if __name__ == "__main__":
    unittest.main()
