import importlib
import sqlite3
import sys
import types
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from tests.storage_loader import load_shared_storage

PACKAGE_NAME = "_honeypot_imagescan_store_tests"
PACKAGE_PATH = Path(__file__).resolve().parents[1] / "NHCogs" / "honeypot"


def load_imagescan_store_module():
    load_shared_storage()
    package = sys.modules.get(PACKAGE_NAME)
    if package is None:
        package = types.ModuleType(PACKAGE_NAME)
        package.__path__ = [str(PACKAGE_PATH)]
        sys.modules[PACKAGE_NAME] = package
    try:
        return importlib.import_module(f"{PACKAGE_NAME}.imagescan_store")
    except ModuleNotFoundError as error:
        if error.name == f"{PACKAGE_NAME}.imagescan_store":
            raise AssertionError("the imagescan store interface is missing") from error
        raise


class ImageScanStoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.directory.cleanup)
        self.data_path = Path(self.directory.name)
        self.database_path = self.data_path / "imagescan.sqlite"
        self.files_path = self.data_path / "imagescan_files"

    def store(self, **kwargs):
        module = load_imagescan_store_module()
        return module.ImageScanStore(self.database_path, self.files_path, **kwargs)

    @staticmethod
    def sample(
        sample_id="sample-1",
        *,
        decision="true_positive",
        sha256="a" * 64,
        file_path=None,
        file_size_bytes=0,
    ):
        return {
            "sample_id": sample_id,
            "guild_id": "10",
            "decision": decision,
            "sha256": sha256,
            "phash": "1" * 16,
            "dhash": "2" * 16,
            "ahash": "3" * 16,
            "source_message_id": "20",
            "source_channel_id": "30",
            "source_jump_url": "https://discord.test/messages/20",
            "file_path": file_path,
            "file_size_bytes": file_size_bytes,
            "created_at": 100,
            "moderator_id": "40",
        }

    def test_initialize_creates_an_empty_versioned_store_and_file_root(self):
        store = self.store()

        store.initialize()

        self.assertEqual(store.load_active(10), [])
        self.assertEqual(store.rows(10), [])
        self.assertEqual(store.export_rows(10), [])
        self.assertEqual(store.stored_size(10), 0)
        self.assertTrue(self.files_path.is_dir())
        with closing(sqlite3.connect(self.database_path)) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, 1)

    def test_insert_reports_duplicate_and_conflicting_active_hashes(self):
        store = self.store()
        store.initialize()

        inserted = store.insert(self.sample())
        duplicate = store.insert(self.sample("sample-2"))
        conflict = store.insert(
            self.sample("sample-3", decision="false_positive")
        )

        self.assertEqual((inserted, duplicate, conflict), ("inserted", "duplicate", "conflict"))
        self.assertEqual([sample.sample_id for sample in store.load_active(10)], ["sample-1"])

    def test_update_deactivate_and_delete_preserve_sample_result_semantics(self):
        store = self.store()
        store.initialize()
        store.insert(self.sample())

        store.update_file(10, "sample-1", "samples/sample-1.png", 128)

        self.assertEqual(store.stored_size(10), 128)
        self.assertEqual(store.rows(10)[0]["file_path"], "samples/sample-1.png")
        store.deactivate(10, "sample-1")
        self.assertEqual(store.load_active(10), [])
        self.assertEqual(store.rows(10), [])
        self.assertEqual(store.rows(10, include_inactive=True)[0]["active"], 0)
        store.delete(10, "sample-1")
        self.assertEqual(store.rows(10, include_inactive=True), [])

    async def test_model_reuse_invalidation_and_restart(self):
        store = self.store()
        store.open(flush_interval=60)
        self.addAsyncCleanup(store.close)
        store.initialize()
        store.insert(self.sample())
        module = load_imagescan_store_module()
        with mock.patch.object(module, "rebuild_model_state", wraps=module.rebuild_model_state) as rebuild:
            first = store.verify(10, 20)
            first["effective_threshold"] = 0
            with store._db.connection() as connection:
                written = connection.total_changes
                for _ in range(10):
                    self.assertEqual(store.verify(10, 20)["effective_threshold"], 20)
                self.assertEqual(connection.total_changes, written)
            self.assertEqual(rebuild.call_count, 1)
            self.assertEqual(store.verify(10, 5)["effective_threshold"], 5)
            self.assertEqual(rebuild.call_count, 2)
            store.insert(dict(self.sample("other"), guild_id="11"))
            self.assertEqual(store.verify(10, 5)["sample_count_tp"], 1)
            self.assertEqual(rebuild.call_count, 2)
            store.insert(self.sample("second", sha256="b" * 64))
            self.assertEqual(len(store.verify(10, 5)["samples"]), 2)
            self.assertEqual(len(first["samples"]), 1)
            store.update_file(10, "second", "sample.png", 17)
            self.assertEqual(store.verify(10, 5)["stored_size_bytes"], 17)
            store.deactivate(10, "second")
            self.assertEqual(store.verify(10, 5)["samples"], first["samples"])
            store.delete(10, "sample-1")
            self.assertEqual(store.verify(10, 5)["samples"], ())
            await store.close()
            self.store().insert(self.sample("after-close"))
            store.open(flush_interval=60)
            store.initialize()
            self.assertEqual(store.verify(10, 5)["samples"][0].sample_id, "after-close")

    async def test_failed_write_preserves_the_previous_snapshot_until_a_successful_retry(self):
        store = self.store()
        store.open(flush_interval=60)
        self.addAsyncCleanup(store.close)
        store.initialize()
        store.insert(self.sample())
        before = store.verify(10, 20)
        with store._db.connection() as connection:
            connection.execute("""
                CREATE TEMP TRIGGER fail_sample BEFORE INSERT ON imagescan_samples
                BEGIN SELECT RAISE(ABORT, 'sample write'); END
            """)
            second = self.sample("second", sha256="b" * 64)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "sample write"):
                store.insert(second)
            self.assertIs(store.verify(10, 20)["samples"], before["samples"])
            self.assertEqual(connection.execute("SELECT sample_count_tp FROM imagescan_model_state").fetchone()[0], 1)
            connection.execute("DROP TRIGGER fail_sample")
            store.insert(second)
            self.assertIsNone(connection.execute("SELECT * FROM imagescan_model_state").fetchone())
            self.assertEqual(store.verify(10, 20)["sample_count_tp"], 2)

    def test_failed_removal_restores_the_original_file_and_cached_model(self):
        store = self.store()
        store.initialize()
        path = self.files_path / "evidence.png"
        path.write_bytes(b"evidence")
        store.insert(self.sample(file_path=str(path), file_size_bytes=8))
        before = store.verify(10, 20)
        transaction = store._db.transaction

        @contextmanager
        def fail_commit():
            with transaction() as connection:
                yield connection
                raise sqlite3.OperationalError("failed commit")

        with mock.patch.object(store._db, "transaction", fail_commit), self.assertRaisesRegex(
            sqlite3.OperationalError, "failed commit"
        ):
            store.delete(10, "sample-1", path)
        self.assertEqual(list(self.files_path.iterdir()), [path])
        self.assertEqual(path.read_bytes(), b"evidence")
        self.assertEqual(len(store.rows(10)), 1)
        self.assertIs(store.verify(10, 20)["samples"], before["samples"])
        self.assertTrue(store.delete(10, "sample-1", path))
        self.assertEqual(list(self.files_path.iterdir()), [])
        self.assertEqual(store.verify(10, 20)["samples"], ())

    def test_restart_finishes_a_committed_removal_after_unlink_failure(self):
        store = self.store()
        store.initialize()
        path = self.files_path / "10" / "samples" / "file.png"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"evidence")
        store.insert(self.sample(file_path=str(path), file_size_bytes=8))
        with mock.patch.object(Path, "unlink", side_effect=PermissionError), self.assertRaises(OSError):
            store.delete(10, "sample-1", path)

        self.assertEqual(store.rows(10), [])
        self.assertTrue(any(p.is_file() for p in self.files_path.rglob("*")))
        reopened = self.store()
        reopened.initialize()
        self.assertEqual(reopened.rows(10), [])
        self.assertFalse(any(p.is_file() for p in self.files_path.rglob("*")))

    def test_restart_leaves_unrelated_temporary_files_alone(self):
        store = self.store()
        store.initialize()
        other = self.files_path / ".remove-other.tmp"
        other.write_bytes(b"unrelated")
        self.store().initialize()
        self.assertEqual(other.read_bytes(), b"unrelated")

    def test_restart_restores_file_if_process_stops_before_removal_commits(self):
        store = self.store()
        store.initialize()
        path = self.files_path / "10" / "samples" / "file.png"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"evidence")
        store.insert(self.sample(file_path=str(path), file_size_bytes=8))
        rename = Path.rename

        def interrupt_after_move(source, target):
            rename(source, target)
            raise InterruptedError

        with mock.patch.object(Path, "rename", interrupt_after_move), self.assertRaises(InterruptedError):
            store.delete(10, "sample-1", path)

        self.assertFalse(path.exists())
        reopened = self.store()
        reopened.initialize()
        self.assertEqual(reopened.rows(10)[0]["file_path"], str(path))
        self.assertEqual(path.read_bytes(), b"evidence")

    def test_removal_cannot_leave_the_other_samples_overlapping(self):
        store = self.store()
        store.initialize()
        # Two tight TP pairs. Removing one of the first pair isolates the other.
        for index, value in enumerate(("0", "1", "ff", "fe", "700")):
            decision = "false_positive" if index == 4 else "true_positive"
            sample = self.sample(str(index), sha256=str(index), decision=decision)
            store.insert(dict(sample, phash=value))
        before = store.verify(10, 20)
        self.assertTrue(before["valid"])
        path = self.files_path / "zero.png"
        path.write_bytes(b"evidence")
        self.assertFalse(store.delete(10, "0", path))
        self.assertEqual(path.read_bytes(), b"evidence")
        self.assertFalse(store.deactivate(10, "0"))
        self.assertEqual(store.verify(10, 20), before)
        self.assertEqual(len(store.load_active(10)), 5)

    async def test_profile_batch_rolls_back_across_guilds_and_retries_once_on_close(self):
        store = self.store()
        store.open(flush_interval=60)
        self.addAsyncCleanup(store.close)
        store.initialize()
        with store._db.connection() as db:
            db.execute("""
                CREATE TEMP TRIGGER fail_second BEFORE INSERT ON imagescan_profile
                WHEN NEW.guild_id = '20' BEGIN SELECT RAISE(ABORT, 'second guild'); END
            """)
        for guild in (10, 20, 10):
            await store.record_profile(guild, {"messages_scanned": 1})
        with self.assertRaisesRegex(sqlite3.IntegrityError, "second guild"):
            await store.flush()
        self.assertEqual(self.store().profile(10)["messages_scanned"], 0)
        with store._db.connection() as db:
            db.execute("DROP TRIGGER fail_second")
        await store.close()
        self.assertEqual(self.store().profile(10)["messages_scanned"], 2)
        self.assertEqual(self.store().profile(20)["messages_scanned"], 1)

    async def test_profile_and_model_verification_use_persisted_samples(self):
        store = self.store()
        store.initialize()
        store.insert(self.sample(file_size_bytes=64))

        await store.record_profile(
            10,
            {"messages_scanned": 2, "hash_ms_total": 25, "unknown": 99},
        )
        profile = store.profile(10)
        state = store.verify(10, 20)

        self.assertEqual(profile["messages_scanned"], 2)
        self.assertEqual(profile["hash_ms_total"], 25)
        self.assertNotIn("unknown", profile)
        self.assertEqual(state["sample_count_tp"], 1)
        self.assertEqual(state["sample_count_fp"], 0)
        self.assertEqual(state["stored_size_bytes"], 64)

    def stage(self, sample, path, data=b"payload"):
        temporary = self.files_path / f".sample-{sample['sample_id']}.tmp"
        temporary.write_bytes(data)
        self.addCleanup(temporary.unlink, missing_ok=True)
        return dict(sample, file_path=str(path), file_size_bytes=len(data)), temporary

    def test_publish_file_sample_commits_file_and_row_then_detects_duplicate(self):
        store = self.store()
        store.initialize()
        path = self.files_path / "10" / "samples" / "sample.png"
        path.parent.mkdir(parents=True)
        sample = self.sample(file_path=str(path), file_size_bytes=7)

        self.assertEqual(store.verify(10, 20)["samples"], ())
        inserted = store.publish_samples(10, [self.stage(sample, path)])
        duplicate = store.publish_samples(10, [self.stage(self.sample("sample-2"), path, b"changed")])

        self.assertEqual((inserted, duplicate), ({"inserted": 1}, {"duplicate": 1}))
        self.assertEqual(store.verify(10, 20)["sample_count_tp"], 1)
        self.assertEqual(path.read_bytes(), b"payload")
        self.assertEqual(store.rows(10)[0]["sample_id"], "sample-1")

    def test_publish_file_sample_rejects_an_untracked_canonical_path(self):
        store = self.store()
        store.initialize()
        path = self.files_path / "10" / "samples" / "sample.png"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"pre-existing")

        status = store.publish_samples(10, [self.stage(self.sample(), path)])

        self.assertEqual(status, {"conflict": 1})
        self.assertEqual(path.read_bytes(), b"pre-existing")
        self.assertEqual(store.rows(10), [])

    def test_inactive_identifier_does_not_abort_unrelated_uploads(self):
        store = self.store()
        store.initialize()
        first = self.sample("upload-a")
        store.insert(first)
        store.deactivate(10, "upload-a")
        renamed, other = self.files_path / "renamed.png", self.files_path / "other.png"
        staged = [
            self.stage(first, renamed),
            self.stage(self.sample("upload-b", sha256="b" * 64), other),
        ]
        self.assertEqual(store.publish_samples(10, staged), {"inserted": 1, "conflict": 1})
        self.assertEqual([item.sample_id for item in store.load_active(10)], ["upload-b"])
        self.assertFalse(renamed.exists())
        self.assertEqual(other.read_bytes(), b"payload")

    def test_publish_batch_rejects_overlap_without_activating_a_valid_subset(self):
        store = self.store()
        store.initialize()
        store.insert(self.sample())
        before = store.verify(10, 20)
        staged = [
            self.stage(self.sample("second", sha256="b" * 64), self.files_path / "second.png"),
            self.stage(
                self.sample("third", sha256="c" * 64, decision="false_positive"),
                self.files_path / "third.png",
            ),
        ]
        self.assertEqual(store.publish_samples(10, staged), {"overlap": 2})
        self.assertEqual(store.verify(10, 20), before)
        self.assertEqual(len(store.rows(10, include_inactive=True)), 1)
        self.assertEqual(list(self.files_path.glob("*.png")), [])

    def test_publish_batch_rolls_back_if_the_second_file_cannot_be_published(self):
        store = self.store()
        store.initialize()
        path = self.files_path / "missing" / "sample.png"

        first = self.files_path / "first.png"
        staged = [
            self.stage(self.sample(), first),
            self.stage(self.sample("second", sha256="b" * 64), path),
        ]
        with self.assertRaises(FileNotFoundError):
            store.publish_samples(10, staged)

        self.assertEqual(store.rows(10), [])
        self.assertFalse(first.exists())
        self.assertFalse(path.exists())

    def test_publish_file_sample_removes_row_file_and_temp_after_commit_failure(self):
        store = self.store()
        store.initialize()
        path = self.files_path / "10" / "samples" / "sample.png"
        path.parent.mkdir(parents=True)
        published_before_commit = []

        class CommitFailingConnection:
            def __init__(self, connection):
                object.__setattr__(self, "_connection", connection)

            def __getattr__(self, name):
                return getattr(self._connection, name)

            def __setattr__(self, name, value):
                setattr(self._connection, name, value)

            def commit(self):
                published_before_commit.append(path.exists())
                self._connection.rollback()
                raise sqlite3.OperationalError("injected commit failure")

            def close(self):
                self._connection.close()

        def commit_failing_connect(*args, **kwargs):
            return CommitFailingConnection(sqlite3.connect(*args, **kwargs))

        failing_store = self.store(connection_factory=commit_failing_connect)

        with self.assertRaisesRegex(sqlite3.OperationalError, "injected commit failure"):
            failing_store.publish_samples(10, [self.stage(self.sample(), path)])

        self.assertEqual(published_before_commit, [True])
        self.assertFalse(path.exists())
        self.assertEqual(list(path.parent.glob(".sample-*.tmp")), [])
        self.assertEqual(store.rows(10), [])

    def test_initialize_preserves_existing_rows_and_far_export_data(self):
        store = self.store()
        store.initialize()
        store.insert(self.sample())
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                """INSERT INTO imagescan_events (
                    event_id, guild_id, user_id, channel_id, message_id,
                    message_jump_url, created_at, image_count
                ) VALUES ('event-1', '10', '20', '30', '40',
                          'https://discord.test/messages/40', 100, 1)"""
            )
            connection.execute(
                """INSERT INTO imagescan_files (
                    event_id, file_index, filename, path, size, sha256
                ) VALUES ('event-1', 0, 'proof.png', 'events/proof.png', 128, 'abc')"""
            )
            connection.execute("PRAGMA user_version = 0")

        store.initialize()

        exported = store.export_rows(10)
        self.assertEqual(store.rows(10)[0]["sample_id"], "sample-1")
        self.assertEqual(exported[0]["event_id"], "event-1")
        self.assertEqual(exported[0]["files"][0]["filename"], "proof.png")
        with closing(sqlite3.connect(self.database_path)) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, 1)


if __name__ == "__main__":
    unittest.main()
