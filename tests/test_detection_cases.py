import json
import sqlite3
import sys
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from importlib import util
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest import mock

from tests.detection_case_fixtures import capture_attachment, publish_primary
from tests.storage_loader import load_shared_storage

MODULE_PATH = Path(__file__).resolve().parents[1] / "NHCogs" / "honeypot" / "detection_cases.py"
PACKAGE_NAME = "_honeypot_detection_cases_tests"
load_shared_storage()
package = types.ModuleType(PACKAGE_NAME)
package.__path__ = [str(MODULE_PATH.parent)]
sys.modules[PACKAGE_NAME] = package
spec = util.spec_from_file_location(f"{PACKAGE_NAME}.detection_cases", MODULE_PATH)
detection_cases_under_test = util.module_from_spec(spec)
sys.modules[spec.name] = detection_cases_under_test
assert spec.loader is not None
spec.loader.exec_module(detection_cases_under_test)


AttachmentKey = detection_cases_under_test.AttachmentKey
CaseStatus = detection_cases_under_test.CaseStatus
ActionIntent = detection_cases_under_test.ActionIntent
DeleteStatus = detection_cases_under_test.DeleteStatus
OperationStatus = detection_cases_under_test.OperationStatus
OperationType = detection_cases_under_test.OperationType
DetectionSignal = detection_cases_under_test.DetectionSignal
new_case_expiry = detection_cases_under_test.new_case_expiry
_to_timestamp = detection_cases_under_test._to_timestamp
_from_timestamp = detection_cases_under_test._from_timestamp
CaseRecord = detection_cases_under_test.CaseRecord
MessageRecord = detection_cases_under_test.MessageRecord
AttachmentRecord = detection_cases_under_test.AttachmentRecord
OperationRecord = detection_cases_under_test.OperationRecord
NewAttachment = detection_cases_under_test.NewAttachment
NewMessage = detection_cases_under_test.NewMessage
AppendResult = detection_cases_under_test.AppendResult
SignalRecord = detection_cases_under_test.SignalRecord
CaseSnapshot = detection_cases_under_test.CaseSnapshot
DetectionCaseStore = detection_cases_under_test.DetectionCaseStore
ResolutionLease = detection_cases_under_test.ResolutionLease




class DetectionCaseStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.database_path = Path(self.temp_dir.name) / "cases.sqlite3"
        self.store = DetectionCaseStore(self.database_path)
        self.store.initialize()

    def test_startup_settles_only_raid_windows_that_expired_offline(self):
        now = datetime.now(timezone.utc)
        stamp = int(now.timestamp())
        for guild, deadline in ((1, stamp - 60), (2, stamp + 900)):
            self.store.set_raid(guild, True, now)
            self.store.observe_raid_join(guild, 42, observed=stamp - 100, earliest=0,
                                         backfill_from=0, extend_until=deadline, group_matches=())
        self.store.set_raid(3, True, now)
        restarted = DetectionCaseStore(self.database_path)
        restarted.verify_read_write()
        self.assertEqual(restarted.expired_raids(stamp), {1})
        restarted.initialize(startup=True)
        self.assertEqual(restarted.expired_raids(stamp), set())
        self.assertEqual([row[1] for row in restarted.pending_raid_notices()], [2])
        self.assertEqual(restarted.raid_until(1), 0)
        self.assertEqual(restarted.raid_queue(1), (42,))
        self.assertEqual(restarted.raid_until(2), stamp + 900)
        self.assertTrue(restarted.end_expired_raid(2, stamp + 900))
        self.assertEqual(restarted.raid_until(3), 0)
        self.assertIsNone(restarted.raid_until(4))

    def test_raid_recovers_pruned_first_joins_and_requeues_returning_members(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        stamp = int(now.timestamp())
        self.store.set_raid(1, True, now)
        for uid, offset in ((1, -601), (2, -600), (3, -300)):
            self.store.record_first_join(1, uid, now + timedelta(seconds=offset))
        self.store.observe_raid_join(1, 4, observed=stamp, earliest=0, backfill_from=stamp - 600,
                                     extend_until=stamp + 900, group_matches=())
        self.assertEqual(self.store.raid_queue(1), (2, 3, 4))
        self.store.finish_raid_member(1, 2, self.store.queued_raid_arrival(1, 2))
        self.store.end_expired_raid(1, stamp + 900)
        self.store.observe_raid_join(1, 5, observed=stamp + 7200, earliest=0, backfill_from=stamp + 6600,
                                     extend_until=stamp + 8100, group_matches=())
        self.assertNotIn(2, self.store.raid_queue(1))
        self.store.observe_raid_join(1, 2, observed=stamp + 7210, earliest=0, backfill_from=None,
                                     extend_until=None, group_matches=())
        old_arrival = self.store.queued_raid_arrival(1, 2)
        self.store.observe_raid_join(1, 2, observed=stamp + 7210, earliest=0, backfill_from=None,
                                     extend_until=None, group_matches=())
        self.store.finish_raid_member(1, 2, old_arrival)
        self.assertIn(2, self.store.raid_queue(1))

    def test_active_case_keeps_first_available_context_with_actual_capture_time(self):
        created_at = datetime(2026, 10, 4, 12, tzinfo=timezone.utc)
        captured_at = created_at + timedelta(hours=1)
        first = self.store.append_message(self.message(40, created_at), ())
        enriched = replace(
            self.message(41, captured_at),
            account_snapshot={"username": "first_available"},
            activity_summary={"availability": "observed", "messages": 5, "captured_at": captured_at.isoformat()},
            context_captured_at=captured_at,
        )
        second = self.store.append_message(enriched, ())
        self.assertEqual(second.case.case_id, first.case.case_id)
        self.store.append_message(replace(
            enriched, message_id=42, created_at=captured_at + timedelta(minutes=1),
            account_snapshot={"username": "later_profile"},
            activity_summary={"availability": "observed", "messages": 7},
            context_captured_at=captured_at + timedelta(minutes=1),
        ), ())
        record = DetectionCaseStore(self.database_path).export_detection_history(10)[0]
        self.assertEqual(record["account_snapshot"], enriched.account_snapshot)
        self.assertEqual(record["activity_summary"], enriched.activity_summary)
        self.assertEqual(record["context_captured_at"], captured_at.isoformat())
        self.assertEqual(record["created_at"], created_at.isoformat())

    def test_initialize_sets_the_detection_schema_version_on_an_empty_database(self):
        with closing(sqlite3.connect(self.database_path)) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }

        self.assertEqual(version, 13)
        self.assertIn("detection_cases", tables)
        self.assertIn("detection_attachments", tables)
        self.assertIn("public_daily_stats", tables)
        self.assertIn("joinwatch_raid_members", tables)
        self.assertIn("joinwatch_raids", tables)
        self.assertIn("joinwatch_live_state", tables)
        self.assertNotIn("joinwatch_cutover", tables)
        self.assertNotIn("joinwatch_live_backup", tables)
        self.assertNotIn("joinwatch_history", tables)

    def test_user_context_redaction_keeps_active_evidence_and_operations(self):
        now = datetime(2026, 10, 4, 12, tzinfo=timezone.utc)
        attachment = NewAttachment(0, "proof.png", 128, "image/png", 32, 16,
                                   "https://cdn.test/proof.png")
        message = replace(
            self.message(40, now, attachments=(attachment,)),
            display_name="Private name", avatar_url="https://cdn.test/avatar.png",
            account_created_at=now - timedelta(days=7), guild_joined_at=now,
            account_snapshot={"username": "private"}, activity_summary={"messages": 5},
            context_captured_at=now,
        )
        first = self.store.append_message(
            message, (DetectionSignal("firstpost", "Review evidence", ActionIntent.REVIEW,
                                      True, {}),),
            ((OperationType.MESSAGE_PROCESS, "message-process:{case_id}:{sequence}"),),
        )
        other = self.store.append_message(replace(message, user_id=21, message_id=41), ())
        before = self.store.get_case(first.case.case_id)
        other_before = self.store.get_case(other.case.case_id)

        self.store.redact_user_case_context(20)
        self.store.redact_user_case_context(20)

        current = DetectionCaseStore(self.database_path).get_case(first.case.case_id)
        self.assertEqual(current.case, before.case)
        self.assertEqual(current.messages, before.messages)
        self.assertEqual(current.attachments, before.attachments)
        self.assertEqual(current.signals, before.signals)
        self.assertEqual(current.operations, before.operations)
        self.assertEqual(self.store.get_case(other.case.case_id), other_before)
        self.assertIsNone(current.subject.display_name)
        self.assertIsNone(current.subject.avatar_url)
        history = self.store.export_detection_history(10)
        target = next(record for record in history if record["user_id"] == "20")
        for field in ("account_snapshot", "activity_summary", "context_captured_at",
                      "account_created_at", "guild_joined_at"):
            self.assertIsNone(target[field])
        self.assertIsNone(self.store.get_case_deletion_job(first.case.case_id))

    def test_initialize_preserves_current_schema_data_when_backfilling_version(self):
        now = datetime(2026, 7, 14, 12, tzinfo=timezone.utc)
        stored_case = self.store.append_message(
            self.message(40, now),
            (DetectionSignal("firstpost", "Historical first post", ActionIntent.REVIEW, True, {}),),
            ((OperationType.MESSAGE_PROCESS, "message-process:{case_id}:{sequence}"),),
        ).case
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute("PRAGMA user_version = 0")

        DetectionCaseStore(self.database_path).initialize()

        reopened = DetectionCaseStore(self.database_path)
        snapshot = reopened.get_case(stored_case.case_id)
        with closing(sqlite3.connect(self.database_path)) as connection:
            version = connection.execute("PRAGMA user_version").fetchone()[0]

        self.assertEqual(snapshot.case.case_id, stored_case.case_id)
        self.assertEqual(snapshot.messages[0].message_id, 40)
        self.assertEqual(snapshot.signals[0].signal.detector, "firstpost")
        self.assertEqual(snapshot.operations[0].status, OperationStatus.PENDING)
        self.assertEqual(version, 13)

    def test_initialize_preserves_timeline_publications_from_previous_schema(self):
        now = datetime(2026, 7, 14, 12, tzinfo=timezone.utc)
        case = self.store.append_message(self.message(40, now), ()).case
        publication = self.store.ensure_timeline_publication(
            case.case_id, kind="message", message_sequence=1
        )
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                "ALTER TABLE detection_timeline_publications "
                "DROP COLUMN render_fingerprint"
            )
            connection.execute("PRAGMA user_version = 2")

        DetectionCaseStore(self.database_path).initialize()

        reopened = DetectionCaseStore(self.database_path)
        restored = reopened.list_timeline_publications(case.case_id)
        self.assertEqual(len(restored), 1)
        self.assertEqual(restored[0].logical_key, publication.logical_key)
        self.assertIsNone(restored[0].render_fingerprint)

    def test_daily_stats_record_each_metric_by_guild_and_utc_date(self):
        occurred_at = datetime(2026, 8, 19, 23, 30, tzinfo=timezone.utc)
        for metric in (
            "detections",
            "automated_bans",
            "manual_bans",
            "shadowbans",
            "joinwatch_bans",
        ):
            self.store.record_daily_stat(100, occurred_at, metric)
        self.store.record_daily_stat(100, occurred_at, "automated_bans")

        snapshot = self.store.get_daily_stats(100, date(2026, 8, 19))
        empty_guild = self.store.get_daily_stats(200, date(2026, 8, 19))
        empty_day = self.store.get_daily_stats(100, date(2026, 8, 20))

        self.assertEqual(snapshot.detections, 1)
        self.assertEqual(snapshot.automated_bans, 2)
        self.assertEqual(snapshot.manual_bans, 1)
        self.assertEqual(snapshot.shadowbans, 1)
        self.assertEqual(snapshot.joinwatch_bans, 1)
        self.assertEqual(empty_guild.detections, 0)
        self.assertFalse(empty_guild.observed)
        self.assertEqual(empty_day.detections, 0)
        self.assertFalse(empty_day.observed)
        with self.assertRaisesRegex(ValueError, "unknown daily statistic"):
            self.store.record_daily_stat(100, occurred_at, "kicks")

    def test_wave_enrollment_is_counted_once_across_restart_on_success_utc_day(self):
        before_midnight = datetime(2026, 10, 3, 23, 59, tzinfo=timezone.utc)
        after_midnight = datetime(2026, 10, 4, 2, 1, tzinfo=timezone(timedelta(hours=2)))

        self.assertTrue(self.store.record_wave_enrollment(100, before_midnight, "first"))
        reopened = DetectionCaseStore(self.database_path)
        reopened.initialize()
        self.assertFalse(reopened.record_wave_enrollment(100, after_midnight, "first"))
        self.assertTrue(reopened.record_wave_enrollment(100, after_midnight, "second"))
        self.assertTrue(reopened.record_wave_enrollment(200, before_midnight, "first"))

        first_day = reopened.get_daily_stats(100, date(2026, 10, 3))
        second_day = reopened.get_daily_stats(100, date(2026, 10, 4))
        self.assertEqual(first_day.wave_guests, 1)
        self.assertEqual(second_day.wave_guests, 1)
        self.assertEqual(reopened.get_daily_stats(200, date(2026, 10, 3)).wave_guests, 1)
        self.assertEqual(first_day.shadowbans, 0)
        self.assertEqual(second_day.shadowbans, 0)
        self.assertEqual(first_day.joinwatch_bans, 0)
        self.assertTrue(first_day.observed)

    def test_daily_stats_migration_preserves_existing_counts_and_publication(self):
        occurred_at = datetime(2026, 10, 3, 23, 59, tzinfo=timezone.utc)
        self.store.record_daily_stat(100, occurred_at, "shadowbans")
        self.store.record_daily_stats_publication(
            100, occurred_at.date(), occurred_at, channel_id=300, message_id=400
        )
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute("ALTER TABLE public_daily_stats DROP COLUMN wave_guests")
            connection.execute("DROP TABLE public_wave_enrollments")
            connection.execute("PRAGMA user_version = 3")

        reopened = DetectionCaseStore(self.database_path)
        reopened.initialize()

        snapshot = reopened.get_daily_stats(100, occurred_at.date())
        self.assertEqual(snapshot.shadowbans, 1)
        self.assertEqual(snapshot.wave_guests, 0)
        self.assertEqual(snapshot.publication_message_id, 400)
        self.assertTrue(reopened.record_wave_enrollment(100, occurred_at, "new"))
        self.assertEqual(reopened.get_daily_stats(100, occurred_at.date()).wave_guests, 1)

    def test_rolled_back_wave_guests_are_retracted_once_from_original_day(self):
        enrolled_at = datetime(2026, 10, 3, 23, 59, tzinfo=timezone.utc)
        self.store.record_wave_enrollment(100, enrolled_at, "old-attempt")
        self.store.record_wave_enrollment(200, enrolled_at, "old-attempt")
        self.store.record_daily_stat(100, enrolled_at, "joinwatch_bans")
        wave = {"id": "old-wave", "status": "rolling_back", "entries": {
            "20": {"incident_id": "old-attempt", "status": "releasing"},
        }}
        self.store.save_joinwatch_wave(100, wave)
        self.assertEqual(self.store.get_daily_stats(100, enrolled_at.date()).wave_guests, 1)
        wave["entries"]["20"]["status"] = "released"
        self.store.save_joinwatch_wave(100, wave)
        self.store.save_joinwatch_wave(100, wave)
        self.assertEqual(self.store.get_daily_stats(100, enrolled_at.date()).wave_guests, 0)
        self.assertEqual(self.store.get_daily_stats(100, enrolled_at.date()).joinwatch_bans, 1)
        self.assertEqual(self.store.get_daily_stats(200, enrolled_at.date()).wave_guests, 1)
        self.assertFalse(self.store.record_wave_enrollment(100, enrolled_at, "old-attempt"))
        next_day = enrolled_at + timedelta(minutes=2)
        self.store.record_wave_enrollment(100, next_day, "new-attempt-same-member")
        self.assertEqual(self.store.get_daily_stats(100, next_day.date()).wave_guests, 1)

    def test_upgrade_reconciles_previously_rolled_back_test_rounds(self):
        enrolled_at = datetime(2026, 10, 4, 12, tzinfo=timezone.utc)
        entries = {}
        for index in range(214):
            incident_id = f"attempt-{index}"
            self.store.record_wave_enrollment(100, enrolled_at, incident_id)
            if index < 113:
                entries[str(index)] = {"incident_id": incident_id, "status": "released"}
        wave = {"id": "old-wave", "status": "rolled_back", "entries": entries}
        # Persist the old version's state, where rollback didn't adjust statistics.
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute(
                "INSERT INTO joinwatch_waves (guild_id, wave_id, record) VALUES (?, ?, ?)",
                (100, wave["id"], json.dumps(wave)),
            )
            columns = {row[1] for row in connection.execute("PRAGMA table_info(public_wave_enrollments)")}
            if "rolled_back" in columns:
                connection.execute("ALTER TABLE public_wave_enrollments DROP COLUMN rolled_back")
            self._create_history_snapshot_table(connection)
            connection.execute("PRAGMA user_version = 5")
        self.assertEqual(self.store.get_daily_stats(100, enrolled_at.date()).wave_guests, 214)
        reopened = DetectionCaseStore(self.database_path)
        reopened.initialize()
        self.assertEqual(reopened.get_daily_stats(100, enrolled_at.date()).wave_guests, 101)
        reopened.initialize()
        reopened.save_joinwatch_wave(100, wave)
        self.assertEqual(reopened.get_daily_stats(100, enrolled_at.date()).wave_guests, 101)

    def test_daily_stats_can_observe_a_zero_activity_day(self):
        report_date = date(2026, 8, 19)

        self.store.observe_daily_stats_day(100, report_date)

        snapshot = self.store.get_daily_stats(100, report_date)
        self.assertTrue(snapshot.observed)
        self.assertEqual(
            (
                snapshot.detections,
                snapshot.automated_bans,
                snapshot.manual_bans,
                snapshot.shadowbans,
                snapshot.joinwatch_bans,
            ),
            (0, 0, 0, 0, 0),
        )

    def test_joinwatch_history_roundtrip_survives_restart_and_is_guild_scoped(self):
        empty = {
            "version": 1, "revision": 0, "import_revision": 0,
            "sources": [], "observations": {},
        }
        joined = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
        self.assertEqual(self.store.all_observations(100), empty)
        self.assertTrue(self.store.record_first_join(100, 20, joined))
        self.assertFalse(self.store.record_first_join(100, 20, joined + timedelta(hours=4)))
        reopened = DetectionCaseStore(self.database_path)
        reopened.initialize()

        observation = {"first_joined_at": joined.isoformat(), "imported": False}
        self.assertEqual(reopened.get_joinwatch_observation(100, 20), observation)
        self.assertEqual(reopened.all_observations(100)["observations"], {"20": observation})
        self.assertEqual(reopened.all_observations(100)["revision"], 1)
        self.assertEqual(reopened.all_observations(200), empty)
        detached = reopened.all_observations(100)
        detached["observations"].clear()
        self.assertEqual(reopened.all_observations(100)["observations"], {"20": observation})
        self.assertEqual(
            reopened.observations_since(100, joined + timedelta(hours=1)),
            (),
        )
        self.assertEqual(
            reopened.observations_since(100, joined),
            ((20, joined.isoformat()),),
        )

    def test_daily_stats_store_successful_publication_metadata(self):
        report_date = date(2026, 8, 19)
        published_at = datetime(2026, 8, 20, 0, 5, tzinfo=timezone.utc)

        self.store.record_daily_stats_publication(
            100,
            report_date,
            published_at,
            channel_id=300,
            message_id=400,
        )

        snapshot = self.store.get_daily_stats(100, report_date)
        self.assertEqual(snapshot.published_at, published_at)
        self.assertEqual(snapshot.publication_channel_id, 300)
        self.assertEqual(snapshot.publication_message_id, 400)

    def test_joinwatch_wave_update_and_delete_preserve_other_waves_across_restart(self):
        self.assertEqual(self.store.get_joinwatch_waves(100), {})
        first = {"id": "first", "state": "paused", "targets": ["20"], "entries": {}}
        second = {"id": "second", "state": "prepared", "targets": ["30"], "entries": {}}
        self.store.save_joinwatch_wave(100, first)
        self.store.save_joinwatch_wave(100, second)
        self.store.save_joinwatch_wave(200, first)
        updated = {**first, "state": "running", "entries": {"20": {"state": "enrolled"}}}
        self.store.save_joinwatch_wave(100, updated)
        reopened = DetectionCaseStore(self.database_path)
        reopened.initialize()

        self.assertEqual(reopened.get_joinwatch_waves(100), {"first": updated, "second": second})
        reopened.delete_joinwatch_wave(100, "first")
        reopened.delete_joinwatch_wave(100, "first")
        self.assertEqual(reopened.get_joinwatch_waves(100), {"second": second})
        self.assertEqual(reopened.get_joinwatch_waves(200), {"first": first})

    def test_joinwatch_auxiliary_clear_is_guild_scoped_and_preserves_cases_and_stats(self):
        now = datetime(2026, 10, 3, 12, tzinfo=timezone.utc)
        case = self.store.append_message(self.message(40, now), ()).case
        joined = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
        wave = {"id": "wave", "targets": ["20"], "entries": {}}
        for guild_id in (100, 200):
            self.store.record_first_join(guild_id, 20, joined)
            self.store.save_joinwatch_wave(guild_id, wave)
        self.store.record_wave_enrollment(100, now, "enrollment")
        kept = self.store.all_observations(200)

        self.store.clear_joinwatch_auxiliary(100)
        self.store.clear_joinwatch_auxiliary(100)

        self.assertEqual(self.store.all_observations(100)["observations"], {})
        self.assertEqual(self.store.get_joinwatch_waves(100), {})
        self.assertEqual(self.store.all_observations(200), kept)
        self.assertEqual(self.store.get_joinwatch_waves(200), {"wave": wave})
        self.assertEqual(self.store.get_daily_stats(100, now.date()).wave_guests, 1)
        self.assertEqual(self.store.get_case(case.case_id).case.case_id, case.case_id)

    def test_joinwatch_auxiliary_migration_preserves_existing_cases_stats_and_receipts(self):
        now = datetime(2026, 10, 3, 12, tzinfo=timezone.utc)
        case = self.store.append_message(self.message(40, now), ()).case
        self.store.record_wave_enrollment(100, now, "enrollment")
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute("DROP TABLE joinwatch_waves")
            connection.execute("PRAGMA user_version = 4")
        reopened = DetectionCaseStore(self.database_path)
        reopened.initialize()

        self.assertEqual(reopened.get_joinwatch_waves(100), {})
        self.assertEqual(reopened.all_observations(100)["observations"], {})
        self.assertEqual(reopened.get_daily_stats(100, now.date()).wave_guests, 1)
        self.assertFalse(reopened.record_wave_enrollment(100, now, "enrollment"))
        self.assertEqual(reopened.get_case(case.case_id).case.case_id, case.case_id)

    @staticmethod
    def _create_history_snapshot_table(connection):
        connection.execute("CREATE TABLE joinwatch_history (guild_id INTEGER PRIMARY KEY, history TEXT NOT NULL)")

    def _rewind_joinwatch_history(self, documents: dict[int, str]) -> None:
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            connection.execute("DROP TABLE IF EXISTS joinwatch_observations")
            connection.execute("DROP TABLE IF EXISTS joinwatch_history_sources")
            connection.execute("DROP TABLE IF EXISTS joinwatch_history_meta")
            self._create_history_snapshot_table(connection)
            connection.executemany(
                "INSERT INTO joinwatch_history (guild_id, history) VALUES (?, ?)",
                tuple(documents.items()),
            )
            connection.execute("PRAGMA user_version = 7")

    def test_joinwatch_history_upgrade_copies_rows_before_dropping_the_json_document(self):
        joined = "2026-10-01T12:00:00+00:00"
        document = {
            "version": 1,
            "revision": 4,
            "import_revision": 2,
            "sources": [{
                "source": "moderator export",
                "generated_at": "2026-10-03T00:00:00+00:00",
                "range_start": "2026-10-01T00:00:00+00:00",
                "range_end": "2026-10-02T00:00:00+00:00",
                "complete": True,
            }],
            "observations": {
                "20": {"first_joined_at": joined, "imported": True},
                "21": {"first_joined_at": "2026-10-01T12:05:00+00:00", "imported": False},
            },
        }
        payload = json.dumps(document)
        self._rewind_joinwatch_history({100: payload})
        copied = DetectionCaseStore(self.database_path)
        copied.initialize()
        later = datetime(2026, 10, 4, tzinfo=timezone.utc)
        self.assertTrue(copied.record_first_join(100, 22, later))
        copied.initialize()

        with closing(sqlite3.connect(self.database_path)) as connection:
            legacy = connection.execute("SELECT name FROM sqlite_master WHERE name = 'joinwatch_history'").fetchone()
            version = connection.execute("PRAGMA user_version").fetchone()[0]
        history = copied.all_observations(100)
        self.assertIsNone(legacy)
        self.assertEqual(version, 13)
        self.assertEqual(history["revision"], 5)
        self.assertEqual(history["import_revision"], 2)
        self.assertEqual(history["sources"], document["sources"])
        self.assertEqual(set(history["observations"]), {"20", "21", "22"})
        self.assertEqual(history["observations"]["20"]["first_joined_at"], joined)
        self.assertTrue(history["observations"]["20"]["imported"])
        self.assertFalse(history["observations"]["22"]["imported"])

    def test_joinwatch_history_copy_failure_keeps_the_json_document_in_service(self):
        payload = "{not json"
        self._rewind_joinwatch_history({100: payload})
        with self.assertRaisesRegex(RuntimeError, "detection case storage migration 7 failed"):
            DetectionCaseStore(self.database_path).initialize()

        with closing(sqlite3.connect(self.database_path)) as connection:
            retained = connection.execute(
                "SELECT history FROM joinwatch_history WHERE guild_id = ?",
                (100,),
            ).fetchone()[0]
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            observations = connection.execute(
                "SELECT name FROM sqlite_master WHERE name = 'joinwatch_observations'"
            ).fetchone()
        self.assertEqual(retained, payload)
        self.assertEqual(version, 7)
        self.assertIsNone(observations)

    def test_joinwatch_import_keeps_the_earliest_join_and_is_idempotent(self):
        source = {
            "source": "moderator export",
            "generated_at": "2026-10-03T00:00:00+00:00",
            "range_start": "2026-10-01T00:00:00+00:00",
            "range_end": "2026-10-02T00:00:00+00:00",
            "complete": False,
        }
        later = {"sources": [source], "observations": {
            "20": {"first_joined_at": "2026-10-01T00:03:00+00:00", "imported": True},
        }}
        earlier = {"sources": [source], "observations": {
            "20": {"first_joined_at": "2026-10-01T00:01:00+00:00", "imported": True},
        }}
        first = self.store.import_observations(100, later)
        second = self.store.import_observations(100, earlier)
        third = self.store.import_observations(100, earlier)
        self.assertEqual(first["total"], 1)
        self.assertEqual(second["revision"], first["revision"] + 1)
        self.assertEqual(third["revision"], second["revision"])
        self.assertEqual(third["total"], 1)
        self.assertEqual(
            self.store.get_joinwatch_observation(100, 20)["first_joined_at"],
            "2026-10-01T00:01:00+00:00",
        )
        self.assertEqual(len(self.store.all_observations(100)["sources"]), 1)

    def test_history_import_counts_existing_and_new_accounts_without_repeated_scans(self):
        self.store.record_first_join(100, 20, datetime(2026, 10, 2, tzinfo=timezone.utc))
        source = {
            "source": "export", "complete": False,
            "generated_at": "2026-10-03T00:00:00+00:00",
            "range_start": "2026-10-01T00:00:00+00:00",
            "range_end": "2026-10-02T00:00:00+00:00",
        }
        incoming = {"sources": [source], "observations": {
            str(user_id): {"first_joined_at": "2026-10-01T00:00:00+00:00", "imported": True}
            for user_id in (20, 21, 22)
        }}
        statements = []
        original_factory = self.store.connection_factory

        def traced_factory(path, **kwargs):
            connection = original_factory(path, **kwargs)
            connection.set_trace_callback(statements.append)
            return connection

        self.store.connection_factory = traced_factory
        try:
            result = self.store.import_observations(100, incoming)
        finally:
            self.store.connection_factory = original_factory

        self.assertEqual(result["total"], 3)
        counts = [sql for sql in statements if "SELECT COUNT(*) FROM joinwatch_observations" in sql]
        self.assertEqual(len(counts), 1)
        retained = self.store.all_observations(100)
        self.assertEqual(set(retained["observations"]), {"20", "21", "22"})
        self.assertEqual(retained["observations"], incoming["observations"])

    def test_history_import_rolls_back_new_accounts_and_sources_at_the_limit(self):
        self.store.record_first_join(100, 20, datetime(2026, 10, 2, tzinfo=timezone.utc))
        before = self.store.all_observations(100)
        source = {
            "source": "export", "complete": False,
            "generated_at": "2026-10-03T00:00:00+00:00",
            "range_start": "2026-10-01T00:00:00+00:00",
            "range_end": "2026-10-02T00:00:00+00:00",
        }
        incoming = {"sources": [source], "observations": {
            str(user_id): {"first_joined_at": "2026-10-01T00:00:00+00:00", "imported": True}
            for user_id in (20, 21, 22)
        }}
        with mock.patch.object(detection_cases_under_test, "JOINWATCH_HISTORY_ACCOUNT_LIMIT", 2):
            with self.assertRaisesRegex(ValueError, "History account limit reached"):
                self.store.import_observations(100, incoming)
        self.assertEqual(self.store.all_observations(100), before)

    def test_version_12_drops_only_the_old_snapshot_and_preserves_live_history(self):
        joined = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
        self.store.record_first_join(100, 20, joined)
        snapshot = json.dumps(self.store.all_observations(100))
        self.store.record_first_join(100, 21, joined)
        before = self.store.all_observations(100)
        with closing(sqlite3.connect(self.database_path)) as connection, connection:
            self._create_history_snapshot_table(connection)
            connection.execute("INSERT INTO joinwatch_history VALUES (?, ?)", (100, snapshot))
            connection.execute("PRAGMA user_version = 12")

        reopened = DetectionCaseStore(self.database_path)
        reopened.initialize()
        reopened.initialize()
        self.assertEqual(reopened.all_observations(100), before)
        with closing(sqlite3.connect(self.database_path)) as connection:
            self.assertIsNone(connection.execute(
                "SELECT name FROM sqlite_master WHERE name = 'joinwatch_history'"
            ).fetchone())

    def test_delete_observation_is_guild_scoped_and_idempotent(self):
        joined = datetime(2026, 10, 1, 12, tzinfo=timezone.utc)
        self.store.record_first_join(100, 20, joined)
        self.store.record_first_join(100, 21, joined)
        self.store.record_first_join(200, 20, joined)
        before = self.store.all_observations(100)
        other = self.store.all_observations(200)

        self.store.delete_observation(100, 20)
        self.store.delete_observation(100, 20)

        history = self.store.all_observations(100)
        self.assertEqual(set(history["observations"]), {"21"})
        self.assertEqual(history["revision"], before["revision"] + 1)
        self.assertEqual(history["import_revision"], before["import_revision"] + 1)
        self.assertEqual(self.store.all_observations(200), other)

    def test_case_subject_identity_survives_store_restart(self):
        now = datetime(2026, 7, 14, 12, tzinfo=timezone.utc)
        message = NewMessage(
            guild_id=10,
            user_id=20,
            channel_id=30,
            message_id=40,
            content="evidence",
            created_at=now,
            jump_url=None,
            attachments=(),
            display_name="Suspicious User",
            avatar_url="https://cdn.discord.test/avatar.png",
            account_created_at=now - timedelta(days=2),
            guild_joined_at=now - timedelta(hours=1),
        )
        case = self.store.append_message(message, ()).case

        reopened = DetectionCaseStore(self.database_path)
        reopened.initialize()
        subject = reopened.get_case(case.case_id).subject

        self.assertEqual(subject.display_name, "Suspicious User")
        self.assertEqual(subject.avatar_url, "https://cdn.discord.test/avatar.png")
        self.assertEqual(subject.account_created_at, now - timedelta(days=2))
        self.assertEqual(subject.guild_joined_at, now - timedelta(hours=1))

    def message(
        self, message_id, created_at, *, user_id=20, content="evidence", attachments=()
    ):
        return NewMessage(
            guild_id=10,
            user_id=user_id,
            channel_id=30,
            message_id=message_id,
            content=content,
            created_at=created_at,
            jump_url=f"https://discord.test/messages/{message_id}",
            attachments=attachments,
        )

    def test_late_message_preserves_completed_ignore_until_evidence_finishes(self):
        now = datetime(2026, 7, 14, 12, tzinfo=timezone.utc)
        attachment = NewAttachment(
            0,
            "proof.png",
            128,
            "image/png",
            32,
            16,
            "https://cdn.test/proof.png",
        )
        first = self.store.append_message(
            self.message(40, now, attachments=(attachment,)),
            (),
        )
        ignored = self.store.record_moderator_ignore(
            first.case.case_id,
            99,
            now + timedelta(seconds=1),
        )

        second = self.store.append_message(
            self.message(41, now + timedelta(seconds=2)),
            (),
        )
        waiting = self.store.get_case(first.case.case_id)

        self.assertEqual(ignored.result, "ignore")
        self.assertEqual(second.case.case_id, first.case.case_id)
        self.assertEqual(waiting.case.status, CaseStatus.RESOLVING)
        self.assertIn(
            ignored.operation_id,
            {operation.operation_id for operation in waiting.operations},
        )

        self.store.fail_pending_attachment_captures(
            first.case.case_id,
            first.message.sequence,
            "capture failed",
        )
        reconciled = self.store.reconcile_moderator_actions(
            now + timedelta(seconds=3)
        )
        resolved = self.store.get_case(first.case.case_id)

        self.assertEqual(reconciled, (first.case.case_id,))
        self.assertEqual(resolved.case.status, CaseStatus.RESOLVED)
        self.assertEqual(resolved.case.resolution, "ignore")

    def test_reconciling_one_moderator_case_leaves_other_case_untouched(self):
        now = datetime(2026, 7, 14, 12, tzinfo=timezone.utc)
        attachment = NewAttachment(
            0, "proof.png", 128, "image/png", 32, 16, "https://cdn.test/proof.png"
        )
        first = self.store.append_message(
            self.message(40, now, attachments=(attachment,)), ()
        )
        second = self.store.append_message(
            self.message(41, now, user_id=21, attachments=(attachment,)), ()
        )
        for appended in (first, second):
            self.store.record_moderator_ignore(appended.case.case_id, 99, now)
            self.store.fail_pending_attachment_captures(
                appended.case.case_id, appended.message.sequence, "capture failed"
            )

        reconciled = self.store.reconcile_moderator_actions(
            now, case_id=first.case.case_id
        )

        self.assertEqual(reconciled, (first.case.case_id,))
        self.assertEqual(self.store.get_case(first.case.case_id).case.status, CaseStatus.RESOLVED)
        self.assertEqual(
            self.store.get_case(second.case.case_id).case.status, CaseStatus.RESOLVING
        )

    def test_attachment_description_and_spoiler_survive_store_roundtrip(self):
        now = datetime(2026, 7, 14, 12, tzinfo=timezone.utc)
        attachment = NewAttachment(
            0,
            "warning.png",
            128,
            "image/png",
            32,
            16,
            "https://cdn.test/warning.png",
            description="suspicious payment form",
            spoiler=True,
        )

        appended = self.store.append_message(
            self.message(40, now, attachments=(attachment,)),
            (),
        )
        stored = self.store.get_case(appended.case.case_id).attachments[0]

        self.assertEqual(stored.description, "suspicious payment form")
        self.assertTrue(stored.spoiler)

    def test_initialize_adds_attachment_metadata_columns_to_existing_database(self):
        legacy_path = Path(self.temp_dir.name) / "legacy.sqlite3"
        with closing(sqlite3.connect(legacy_path)) as connection, connection:
            connection.execute(
                """CREATE TABLE detection_attachments (
                    case_id TEXT NOT NULL,
                    message_sequence INTEGER NOT NULL,
                    position INTEGER NOT NULL,
                    filename TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    content_type TEXT,
                    width INTEGER,
                    height INTEGER,
                    source_url TEXT NOT NULL,
                    evidence_path TEXT,
                    capture_status TEXT NOT NULL,
                    sha256 TEXT,
                    perceptual_hash TEXT,
                    match_metadata TEXT NOT NULL,
                    learning_decision TEXT,
                    learning_metadata TEXT NOT NULL,
                    error TEXT,
                    publication_error TEXT,
                    PRIMARY KEY(case_id, message_sequence, position)
                )"""
            )
            connection.execute(
                """INSERT INTO detection_attachments (
                    case_id, message_sequence, position, filename, size,
                    source_url, capture_status, match_metadata, learning_metadata
                ) VALUES ('legacy-case', 1, 0, 'legacy.png', 128,
                          'https://cdn.test/legacy.png', 'captured', '{}', '{}')"""
            )

        DetectionCaseStore(legacy_path).initialize()

        with closing(sqlite3.connect(legacy_path)) as connection:
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(detection_attachments)")
            }
            row = connection.execute(
                """SELECT filename, description, spoiler
                   FROM detection_attachments
                   WHERE case_id = 'legacy-case'"""
            ).fetchone()
            version = connection.execute("PRAGMA user_version").fetchone()[0]
        self.assertIn("description", columns)
        self.assertIn("spoiler", columns)
        self.assertEqual(row, ("legacy.png", None, 0))
        self.assertEqual(version, 13)

    def test_projection_endpoint_survives_store_restart(self):
        now = datetime(2026, 7, 14, 12, tzinfo=timezone.utc)
        case = self.store.append_message(self.message(40, now), ()).case

        initial = self.store.ensure_projection_endpoint(case.case_id)
        active = self.store.activate_projection_endpoint(
            case.case_id,
            parent_channel_id=50,
            summary_message_id=60,
            thread_id=60,
            projected_revision=3,
            verified_at=now,
        )
        restarted = DetectionCaseStore(self.database_path)
        restarted.initialize()

        self.assertEqual(initial.state, "unpublished")
        self.assertEqual(active.generation, 1)
        self.assertEqual(active.summary_message_id, 60)
        self.assertEqual(active.thread_id, 60)
        self.assertEqual(restarted.ensure_projection_endpoint(case.case_id), active)

    def test_timeline_publications_use_semantic_identity_and_case_order(self):
        now = datetime(2026, 7, 14, 12, tzinfo=timezone.utc)
        case = self.store.append_message(self.message(40, now), ()).case
        self.store.append_message(self.message(41, now + timedelta(seconds=1)), ())

        second = self.store.ensure_timeline_publication(
            case.case_id,
            kind="message",
            message_sequence=2,
        )
        first = self.store.ensure_timeline_publication(
            case.case_id,
            kind="message",
            message_sequence=1,
        )
        duplicate = self.store.ensure_timeline_publication(
            case.case_id,
            kind="message",
            message_sequence=1,
        )
        claimed = self.store.claim_timeline_publication(first.logical_key, now)
        self.assertIsNotNone(claimed)
        completed = self.store.complete_timeline_publication(
            first.logical_key,
            claimed.claim_token,
            channel_id=60,
            message_id=70,
            revision=2,
        )

        self.assertEqual(first, duplicate)
        self.assertEqual(first.logical_key, f"case:{case.case_id}:message:1")
        self.assertEqual(second.logical_key, f"case:{case.case_id}:message:2")
        self.assertEqual(completed.state, "published")
        self.assertEqual(
            [entry.message_sequence for entry in self.store.list_timeline_publications(case.case_id)],
            [1, 2],
        )

    def test_deletion_tombstone_fences_late_projection_writes(self):
        now = datetime(2026, 7, 14, 12, tzinfo=timezone.utc)
        case = self.store.append_message(self.message(40, now), ()).case
        self.store.ensure_projection_endpoint(case.case_id)
        publication = self.store.ensure_timeline_publication(
            case.case_id,
            kind="message",
            message_sequence=1,
        )
        primary_token = self.store.claim_publication(case.case_id, "primary", now)
        self.assertIsNotNone(primary_token)

        self.store.plan_user_case_deletion(case.user_id)

        self.assertEqual(self.store.list_due_cases(now + timedelta(days=2)), ())
        self.assertEqual(
            self.store.list_reconcilable_cases(
                now + timedelta(days=2), now + timedelta(days=1)
            ),
            (),
        )
        self.assertIsNone(self.store.claim_resolution(case.case_id, now))

        with self.assertRaises(KeyError):
            self.store.activate_projection_endpoint(
                case.case_id,
                parent_channel_id=50,
                summary_message_id=60,
                thread_id=60,
                projected_revision=1,
                verified_at=now,
            )
        with self.assertRaises(KeyError):
            self.store.ensure_timeline_publication(
                case.case_id,
                kind="evidence",
                message_sequence=1,
            )
        with self.assertRaises(KeyError):
            self.store.complete_timeline_publication(
                publication.logical_key,
                "late-worker",
                channel_id=60,
                message_id=70,
                revision=1,
            )
        self.assertFalse(
            self.store.complete_primary_publication(
                case.case_id, primary_token, 50, 60
            )
        )

    def test_deletion_ignores_publication_claims_after_their_lease_expires(self):
        now = datetime.now(timezone.utc) - timedelta(minutes=6)
        case = self.store.append_message(self.message(40, now), ()).case
        publication = self.store.ensure_timeline_publication(
            case.case_id,
            kind="message",
            message_sequence=1,
        )
        self.assertIsNotNone(
            self.store.claim_publication(case.case_id, "primary", now)
        )
        self.assertIsNotNone(
            self.store.claim_timeline_publication(publication.logical_key, now)
        )
        self.store.plan_user_case_deletion(case.user_id)

        self.assertFalse(
            self.store.case_deletion_has_inflight_publications(case.case_id)
        )

    def test_messages_for_same_member_join_one_case_with_fixed_expiry(self):
        first_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        second_at = first_at + timedelta(hours=2)

        first = self.store.append_message(self.message(40, first_at), ())
        second = self.store.append_message(self.message(41, second_at), ())
        snapshot = self.store.get_case(first.case.case_id)

        self.assertTrue(first.case_created)
        self.assertTrue(first.message_created)
        self.assertFalse(second.case_created)
        self.assertEqual(second.case.case_id, first.case.case_id)
        self.assertEqual(first.case.created_at, first_at)
        self.assertEqual(first.case.expires_at, first_at + timedelta(hours=24))
        self.assertEqual([message.sequence for message in snapshot.messages], [1, 2])

    def test_started_moderator_effect_keeps_late_evidence_admissible(self):
        now = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        first = self.store.append_message(self.message(40, now), ())
        moderator = self.store.claim_moderator_action(
            first.case.case_id, "ban", 99, now
        )
        running = self.store.claim_operation(moderator.operation_id, now)
        self.assertTrue(
            self.store.start_operation_effect(
                running.operation_id, running.claim_token, now
            )
        )
        late = self.store.append_message(
            self.message(
                41,
                now + timedelta(seconds=1),
                attachments=(
                    NewAttachment(
                        0, "late.png", 8, "image/png", None, None, "late-url"
                    ),
                ),
            ),
            (),
        )

        self.assertTrue(
            self.store.case_accepts_evidence(
                late.case.guild_id, late.case.case_id
            )
        )

    def test_stale_resolution_is_not_expired_before_fixed_case_expiry(self):
        now = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        case = self.store.append_message(self.message(40, now), ()).case
        self.assertIsNotNone(self.store.claim_resolution(case.case_id, now))

        self.assertEqual(
            self.store.list_reconcilable_cases(
                now + timedelta(minutes=10),
                now + timedelta(minutes=5),
            ),
            (),
        )

    def test_duplicate_message_is_idempotent_for_whole_aggregate(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        attachment = NewAttachment(
            0, "proof.png", 100, "image/png", 10, 20, "https://cdn/proof"
        )
        message = self.message(40, created_at, attachments=(attachment,))
        signal = DetectionSignal(
            "spam", "known text", ActionIntent.REVIEW, True, {"matches": ["known"]}
        )

        first = self.store.append_message(message, (signal,), (("delete", "delete:10:40"),))
        duplicate = self.store.append_message(message, (signal,), (("delete", "delete:10:40"),))
        snapshot = self.store.get_case(first.case.case_id)

        self.assertFalse(duplicate.case_created)
        self.assertFalse(duplicate.message_created)
        self.assertEqual(duplicate.message.sequence, first.message.sequence)
        self.assertEqual(
            (len(snapshot.messages), len(snapshot.signals), len(snapshot.attachments), len(snapshot.operations)),
            (1, 1, 1, 1),
        )

    def test_new_message_reuses_case_scoped_initial_operation_without_rollback(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        initial_operations = (
            (
                OperationType.MESSAGE_PROCESS,
                "message-process:{case_id}:{sequence}",
            ),
            (OperationType.ROLE_APPLY, "role-apply:{case_id}:55"),
        )
        first = self.store.append_message(
            self.message(40, created_at), (), initial_operations
        )

        try:
            second = self.store.append_message(
                self.message(41, created_at + timedelta(seconds=1)),
                (),
                initial_operations,
            )
        except sqlite3.IntegrityError as exc:
            self.fail(f"second case message rolled back: {exc}")

        snapshot = self.store.get_case(first.case.case_id)
        message_process_operations = tuple(
            operation
            for operation in snapshot.operations
            if operation.operation_type == OperationType.MESSAGE_PROCESS
        )
        role_apply_operations = tuple(
            operation
            for operation in snapshot.operations
            if operation.operation_type == OperationType.ROLE_APPLY
        )

        self.assertTrue(second.message_created)
        self.assertEqual(
            tuple(message.message_id for message in snapshot.messages), (40, 41)
        )
        self.assertEqual(
            tuple(
                operation.message_sequence
                for operation in message_process_operations
            ),
            (1, 2),
        )
        self.assertEqual(len(role_apply_operations), 1)

    def test_containment_updates_are_atomic_and_refuse_second_delete_transition(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        attachment = NewAttachment(
            0, "proof.png", 100, "image/png", 10, 20, "https://cdn/proof"
        )
        appended = self.store.append_message(
            self.message(40, created_at, attachments=(attachment,)),
            (DetectionSignal("forward_purge", "active", ActionIntent.REVIEW, True, {}),),
        )

        self.assertTrue(
            capture_attachment(
                self.store, appended.case.case_id, 1, 0, "case/1/proof.png"
            )
        )
        self.assertTrue(
            self.store.update_attachment_scan(
                appended.case.case_id,
                1,
                0,
                "sha",
                "phash",
                match_metadata={"matched": True},
                error=None,
            )
        )
        self.assertTrue(
            self.store.update_message_delete(
                appended.case.case_id, 1, DeleteStatus.FORBIDDEN, "denied", True
            )
        )
        self.assertFalse(
            self.store.update_message_delete(
                appended.case.case_id, 1, DeleteStatus.DELETED, None, False
            )
        )
        self.assertTrue(publish_primary(self.store, appended.case.case_id, 50, 60))
        snapshot = self.store.get_case(appended.case.case_id)
        self.assertTrue(snapshot.case.needs_attention)
        self.assertEqual(
            (snapshot.case.review_channel_id, snapshot.case.review_message_id), (50, 60)
        )
        self.assertEqual(snapshot.messages[0].delete_status, DeleteStatus.FORBIDDEN)
        self.assertEqual(snapshot.messages[0].capture_status, "captured")
        self.assertEqual(snapshot.attachments[0].evidence_path, "case/1/proof.png")
        self.assertEqual(snapshot.attachments[0].sha256, "sha")
        self.assertTrue(snapshot.attachments[0].match_metadata["matched"])
        self.assertEqual(
            [signal.signal.detector for signal in snapshot.signals],
            ["forward_purge"],
        )

    def test_source_delete_failure_and_retry_commit_together(self):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        retry_at = now + timedelta(seconds=10)
        case_id = self.store.append_message(self.message(40, now), ()).case.case_id
        source = self.store.get_case(case_id).messages[0]
        with closing(sqlite3.connect(self.database_path)) as db:
            db.execute("""
                CREATE TRIGGER interrupt_retry BEFORE INSERT ON detection_operations
                WHEN NEW.operation_type = 'source_delete'
                BEGIN SELECT RAISE(ABORT, 'interrupted'); END
            """)
            with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupted"):
                self.store.record_source_delete_failure(
                    source, DeleteStatus.TRANSIENT_FAILURE, "timeout", now, retry_at
                )
            db.execute("DROP TRIGGER interrupt_retry")
        self.store.close()
        restarted = DetectionCaseStore(self.database_path)
        restarted.initialize()
        snapshot = restarted.get_case(case_id)
        self.assertIs(snapshot.messages[0].delete_status, DeleteStatus.PENDING)
        self.assertFalse(snapshot.case.needs_attention)
        self.assertFalse(snapshot.operations)
        retry = restarted.record_source_delete_failure(
            source, DeleteStatus.TRANSIENT_FAILURE, "timeout", now, retry_at
        )
        self.assertIsNone(restarted.record_source_delete_failure(
            source, DeleteStatus.FORBIDDEN, "denied", now, retry_at
        ))
        restarted.close()
        self.store.initialize()
        snapshot = self.store.get_case(case_id)
        self.assertIs(snapshot.messages[0].delete_status, DeleteStatus.TRANSIENT_FAILURE)
        self.assertTrue(snapshot.case.needs_attention)
        self.assertEqual(snapshot.operations, (retry,))
        self.assertEqual((retry.attempts, retry.last_error, retry.result), (1, "timeout", "transient_failure"))
        self.assertEqual(self.store.claim_due_operations(now), ())
        claimed, = self.store.claim_due_operations(retry_at)
        self.assertEqual((claimed.operation_id, claimed.attempts), (retry.operation_id, 2))

    def test_failed_message_delete_can_be_completed_by_a_retry(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        appended = self.store.append_message(self.message(40, created_at), ())
        case_id = appended.case.case_id
        self.assertTrue(
            self.store.update_message_delete(
                case_id, 1, DeleteStatus.FORBIDDEN, "denied", True
            )
        )

        self.assertTrue(
            self.store.complete_message_delete_retry(
                case_id, 1, DeleteStatus.DELETED
            )
        )

        message = self.store.get_case(case_id).messages[0]
        self.assertEqual(message.delete_status, DeleteStatus.DELETED)
        self.assertIsNone(message.error)

    def test_shared_sqlite_reservations_cap_concurrent_case_evidence(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        attachment_bytes = 8 * 1024 * 1024
        attachments = tuple(
            NewAttachment(
                position,
                f"proof-{position}.png",
                attachment_bytes,
                "image/png",
                10,
                20,
                f"https://cdn/proof-{position}",
            )
            for position in range(3)
        )
        first = self.store.append_message(
            self.message(40, created_at, attachments=attachments), ()
        )
        other_store = DetectionCaseStore(self.database_path)
        second = other_store.append_message(
            self.message(41, created_at + timedelta(seconds=1), attachments=attachments),
            (),
        )
        barrier = Barrier(6)

        def reserve(item):
            store, sequence, position = item
            barrier.wait()
            return store.reserve_attachment_capture(
                first.case.case_id,
                sequence,
                position,
                attachment_bytes,
                created_at + timedelta(minutes=1),
                stale_before=created_at,
                max_attachment_bytes=attachment_bytes,
                max_case_bytes=3 * attachment_bytes,
            )

        work = tuple(
            (self.store if sequence == first.message.sequence else other_store, sequence, position)
            for sequence in (first.message.sequence, second.message.sequence)
            for position in range(3)
        )
        with ThreadPoolExecutor(max_workers=6) as executor:
            reservations = tuple(executor.map(reserve, work))

        self.assertEqual(
            sum(reservation.status == "claimed" for reservation in reservations),
            3,
        )
        self.assertEqual(
            sum(reservation.status == "too_large" for reservation in reservations),
            3,
        )

    def test_stale_evidence_reservation_can_be_reclaimed_after_restart(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        attachment = NewAttachment(
            0, "proof.png", 100, "image/png", 10, 20, "https://cdn/proof"
        )
        appended = self.store.append_message(
            self.message(40, created_at, attachments=(attachment,)), ()
        )
        first = self.store.reserve_attachment_capture(
            appended.case.case_id,
            appended.message.sequence,
            0,
            100,
            created_at,
            stale_before=created_at - timedelta(microseconds=1),
            max_attachment_bytes=100,
            max_case_bytes=100,
        )

        reclaimed = DetectionCaseStore(self.database_path).reserve_attachment_capture(
            appended.case.case_id,
            appended.message.sequence,
            0,
            100,
            created_at + timedelta(minutes=5),
            stale_before=created_at,
            max_attachment_bytes=100,
            max_case_bytes=100,
        )

        self.assertEqual(first.status, "claimed")
        self.assertEqual(reclaimed.status, "claimed")
        self.assertNotEqual(reclaimed.claim_token, first.claim_token)

    def test_fail_pending_attachment_captures_keeps_a_fresh_claim(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        attachments = (
            NewAttachment(0, "stale.png", 10, "image/png", 1, 1, "https://cdn/stale"),
            NewAttachment(1, "fresh.png", 10, "image/png", 1, 1, "https://cdn/fresh"),
            NewAttachment(2, "open.png", 10, "image/png", 1, 1, "https://cdn/open"),
        )
        appended = self.store.append_message(
            self.message(40, created_at, attachments=attachments), ()
        )
        case_id = appended.case.case_id
        sequence = appended.message.sequence
        fresh_at = created_at + timedelta(minutes=5)
        stale = self.store.reserve_attachment_capture(
            case_id,
            sequence,
            0,
            10,
            created_at,
            stale_before=created_at - timedelta(microseconds=1),
            max_attachment_bytes=10,
            max_case_bytes=30,
        )
        fresh = self.store.reserve_attachment_capture(
            case_id,
            sequence,
            1,
            10,
            fresh_at,
            stale_before=fresh_at - timedelta(microseconds=1),
            max_attachment_bytes=10,
            max_case_bytes=30,
        )

        failed = self.store.fail_pending_attachment_captures(
            case_id,
            sequence,
            "source message is gone before attachment capture completed",
            stale_before=fresh_at - timedelta(minutes=5),
        )

        snapshot = self.store.get_case(case_id)
        by_position = {item.position: item for item in snapshot.attachments}
        self.assertEqual(failed, 2)
        self.assertEqual(by_position[0].capture_status, "capture_failed")
        self.assertEqual(by_position[2].capture_status, "capture_failed")
        self.assertEqual(by_position[1].capture_status, "pending")
        self.assertIsNone(by_position[1].error)
        self.assertIsNone(
            self.store.complete_attachment_capture(
                case_id,
                sequence,
                0,
                stale.claim_token,
                10,
                evidence_path="stale.png",
                now=fresh_at,
                max_attachment_bytes=10,
                max_case_bytes=30,
            )
        )
        self.assertEqual(
            self.store.complete_attachment_capture(
                case_id,
                sequence,
                1,
                fresh.claim_token,
                10,
                evidence_path="fresh.png",
                now=fresh_at,
                max_attachment_bytes=10,
                max_case_bytes=30,
            ),
            "captured",
        )

    def test_wrong_token_cannot_complete_evidence_reservation(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        attachment = NewAttachment(
            0, "proof.png", 100, "image/png", 10, 20, "https://cdn/proof"
        )
        appended = self.store.append_message(
            self.message(40, created_at, attachments=(attachment,)), ()
        )
        reservation = self.store.reserve_attachment_capture(
            appended.case.case_id,
            appended.message.sequence,
            0,
            100,
            created_at,
            stale_before=created_at - timedelta(microseconds=1),
            max_attachment_bytes=100,
            max_case_bytes=100,
        )

        rejected = self.store.complete_attachment_capture(
            appended.case.case_id,
            appended.message.sequence,
            0,
            "wrong-token",
            100,
            evidence_path="case/1/proof.png",
            now=created_at + timedelta(seconds=1),
            max_attachment_bytes=100,
            max_case_bytes=100,
        )
        accepted = self.store.complete_attachment_capture(
            appended.case.case_id,
            appended.message.sequence,
            0,
            reservation.claim_token,
            100,
            evidence_path="case/1/proof.png",
            now=created_at + timedelta(seconds=1),
            max_attachment_bytes=100,
            max_case_bytes=100,
        )

        self.assertIsNone(rejected)
        self.assertEqual(accepted, "captured")
        self.assertEqual(
            self.store.get_case(appended.case.case_id).attachments[0].evidence_path,
            "case/1/proof.png",
        )

    def test_actual_evidence_bytes_above_reservation_are_rejected(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        attachment = NewAttachment(
            0, "proof.png", 100, "image/png", 10, 20, "https://cdn/proof"
        )
        appended = self.store.append_message(
            self.message(40, created_at, attachments=(attachment,)), ()
        )
        reservation = self.store.reserve_attachment_capture(
            appended.case.case_id,
            appended.message.sequence,
            0,
            100,
            created_at,
            stale_before=created_at - timedelta(microseconds=1),
            max_attachment_bytes=100,
            max_case_bytes=100,
        )

        result = self.store.complete_attachment_capture(
            appended.case.case_id,
            appended.message.sequence,
            0,
            reservation.claim_token,
            101,
            evidence_path="case/1/proof.png",
            now=created_at + timedelta(seconds=1),
            max_attachment_bytes=100,
            max_case_bytes=100,
        )

        stored = self.store.get_case(appended.case.case_id).attachments[0]
        self.assertEqual(result, "too_large")
        self.assertEqual(stored.capture_status, "too_large")
        self.assertIsNone(stored.evidence_path)

    def test_late_capture_completion_cannot_attach_evidence_to_resolved_case(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        attachment = NewAttachment(
            0, "proof.png", 100, "image/png", 10, 20, "https://cdn/proof"
        )
        appended = self.store.append_message(
            self.message(40, created_at, attachments=(attachment,)), ()
        )
        reservation = self.store.reserve_attachment_capture(
            appended.case.case_id,
            appended.message.sequence,
            0,
            100,
            created_at,
            stale_before=created_at - timedelta(microseconds=1),
            max_attachment_bytes=100,
            max_case_bytes=100,
        )
        lease = self.store.claim_resolution(
            appended.case.case_id, created_at + timedelta(seconds=1)
        )
        self.assertTrue(
            self.store.finish_resolution(
                lease,
                CaseStatus.RESOLVED,
                "ignore",
                99,
                created_at + timedelta(seconds=2),
            )
        )

        result = self.store.complete_attachment_capture(
            appended.case.case_id,
            appended.message.sequence,
            0,
            reservation.claim_token,
            100,
            evidence_path="case/1/proof.png",
            now=created_at + timedelta(seconds=3),
            max_attachment_bytes=100,
            max_case_bytes=100,
        )

        stored = self.store.get_case(appended.case.case_id).attachments[0]
        self.assertIsNone(result)
        self.assertEqual(stored.capture_status, "pending")
        self.assertIsNone(stored.evidence_path)

    def test_failed_evidence_capture_releases_bytes_for_retry(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        attachment = NewAttachment(
            0, "proof.png", 100, "image/png", 10, 20, "https://cdn/proof"
        )
        appended = self.store.append_message(
            self.message(40, created_at, attachments=(attachment,)), ()
        )
        first = self.store.reserve_attachment_capture(
            appended.case.case_id,
            appended.message.sequence,
            0,
            100,
            created_at,
            stale_before=created_at - timedelta(microseconds=1),
            max_attachment_bytes=100,
            max_case_bytes=100,
        )

        released = self.store.release_attachment_capture(
            appended.case.case_id,
            appended.message.sequence,
            0,
            first.claim_token,
            "capture_failed",
            error="read failed",
        )
        failed = self.store.get_case(appended.case.case_id).attachments[0]
        retried = self.store.reserve_attachment_capture(
            appended.case.case_id,
            appended.message.sequence,
            0,
            100,
            created_at + timedelta(seconds=1),
            stale_before=created_at,
            max_attachment_bytes=100,
            max_case_bytes=100,
        )

        self.assertTrue(released)
        self.assertEqual(failed.capture_status, "capture_failed")
        self.assertEqual(retried.status, "claimed")
        self.assertNotEqual(retried.claim_token, first.claim_token)

    def test_snapshot_orders_children_and_preserves_signal_ownership(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        duplicate_names = (
            NewAttachment(1, "proof.png", 200, "image/png", None, None, "https://cdn/b"),
            NewAttachment(0, "proof.png", 100, "image/png", None, None, "https://cdn/a"),
        )
        first_signal = DetectionSignal(
            "spam", "first", ActionIntent.REVIEW, True,
            {"matches": [{"distance": 2}]},
        )
        second_signal = DetectionSignal(
            "links", "second", ActionIntent.BAN, True, {"domain": "bad.test"}
        )

        first = self.store.append_message(
            self.message(40, created_at, attachments=duplicate_names),
            (first_signal,),
            (("delete", "delete:10:40"),),
        )
        self.store.append_message(
            self.message(41, created_at + timedelta(minutes=1)),
            (second_signal,),
            (("delete", "delete:10:41"),),
        )
        snapshot = self.store.get_case(first.case.case_id)

        self.assertEqual([message.sequence for message in snapshot.messages], [1, 2])
        self.assertEqual(
            [
                (item.message_sequence, item.position, item.filename, item.source_url)
                for item in snapshot.attachments
            ],
            [
                (1, 0, "proof.png", "https://cdn/a"),
                (1, 1, "proof.png", "https://cdn/b"),
            ],
        )
        self.assertEqual(
            [(item.message_sequence, item.signal.detector) for item in snapshot.signals],
            [(1, "spam"), (2, "links")],
        )
        self.assertEqual(
            [(item.message_sequence, item.idempotency_key) for item in snapshot.operations],
            [(1, "delete:10:40"), (2, "delete:10:41")],
        )
        self.assertEqual(snapshot.signals[0].signal.metadata["matches"][0]["distance"], 2)
        with self.assertRaises(TypeError):
            snapshot.signals[0].signal.metadata["matches"][0]["distance"] = 9

    def test_active_and_open_queries_return_complete_snapshots(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        signal = DetectionSignal("spam", "known", ActionIntent.REVIEW, True, {})
        result = self.store.append_message(self.message(40, created_at), (signal,))

        open_cases = self.store.list_open_cases()
        active = open_cases[0]

        self.assertEqual(active, self.store.get_case(result.case.case_id))
        self.assertEqual(open_cases, (active,))
        self.assertIsNone(self.store.get_case("missing"))

    def test_list_due_cases_uses_persisted_expiry_and_stable_order(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        first = self.store.append_message(self.message(40, created_at, user_id=20), ()).case
        tied = self.store.append_message(self.message(41, created_at, user_id=21), ()).case
        later = self.store.append_message(
            self.message(42, created_at + timedelta(seconds=1), user_id=22), ()
        ).case

        due = self.store.list_due_cases(created_at + timedelta(hours=24))

        self.assertEqual(
            due,
            tuple(sorted((first, tied), key=lambda case: (case.created_at, case.case_id))),
        )
        self.assertNotIn(later, due)

    def test_only_one_concurrent_resolver_claims_a_pending_case(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        case_id = self.store.append_message(self.message(40, created_at), ()).case.case_id
        claimed_at = created_at + timedelta(minutes=1)

        barrier = Barrier(2)
        def claim(_):
            barrier.wait()
            return self.store.claim_resolution(case_id, claimed_at)
        with ThreadPoolExecutor(max_workers=2) as executor:
            claims = tuple(
                executor.map(claim, range(2))
            )

        self.assertEqual(sum(claim is not None for claim in claims), 1)
        claimed = self.store.get_case(case_id).case
        self.assertEqual(claimed.status, CaseStatus.RESOLVING)
        self.assertEqual(claimed.resolving_since, claimed_at)

    def test_resolution_claim_closes_evidence_admission(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        attachment = NewAttachment(
            0, "proof.png", 100, "image/png", 10, 20, "https://cdn/proof"
        )
        appended = self.store.append_message(
            self.message(40, created_at, attachments=(attachment,)), ()
        )

        lease = self.store.claim_resolution(appended.case.case_id, created_at)

        self.assertIsNotNone(lease)
        self.assertFalse(
            self.store.case_accepts_evidence(10, appended.case.case_id)
        )
        self.assertFalse(
            capture_attachment(
                self.store,
                appended.case.case_id,
                appended.message.sequence,
                0,
                "case/1/proof.png",
            )
        )
        attachment_record = self.store.get_case(
            appended.case.case_id
        ).attachments[0]
        self.assertEqual(attachment_record.capture_status, "pending")
        self.assertIsNone(attachment_record.evidence_path)

    def test_append_revokes_ordinary_resolution_and_stale_finisher_cannot_close_case(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        first = self.store.append_message(self.message(40, created_at), ())
        other_store = DetectionCaseStore(self.database_path)
        lease = other_store.claim_resolution(first.case.case_id, created_at)

        second = self.store.append_message(
            self.message(41, created_at + timedelta(seconds=1)), ()
        )

        self.assertIsNotNone(lease)
        self.assertFalse(second.case_created)
        self.assertEqual(second.case.case_id, first.case.case_id)
        self.assertEqual(second.case.status, CaseStatus.PENDING)
        self.assertEqual(
            [message.message_id for message in self.store.get_case(first.case.case_id).messages],
            [40, 41],
        )
        self.assertFalse(
            other_store.finish_resolution(
                lease,
                CaseStatus.RESOLVED,
                "stale",
                None,
                created_at + timedelta(seconds=2),
            )
        )
        self.assertEqual(len(self.store.list_open_cases()), 1)

    def test_append_joins_case_while_started_moderator_effect_is_in_flight(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        first = self.store.append_message(self.message(40, created_at), ())
        operation = self.store.claim_moderator_action(
            first.case.case_id, "ban", 99, created_at
        )
        operation = self.store.claim_operation(operation.operation_id, created_at)
        self.assertTrue(
            self.store.start_operation_effect(
                operation.operation_id, operation.claim_token, created_at
            )
        )
        other_store = DetectionCaseStore(self.database_path)
        def append_during_effect():
            return other_store.append_message(
                self.message(41, created_at + timedelta(seconds=1)), ()
            )

        with ThreadPoolExecutor(max_workers=1) as executor:
            pending_append = executor.submit(append_during_effect)
            second = pending_append.result(timeout=1)
            completed = self.store.complete_moderator_action(
                operation.operation_id,
                operation.claim_token,
                created_at + timedelta(seconds=2),
                "banned",
            )

        self.assertTrue(completed)
        self.assertFalse(second.case_created)
        self.assertEqual(second.case.case_id, first.case.case_id)
        self.assertEqual(
            self.store.get_case(first.case.case_id).case.status,
            CaseStatus.RESOLVED,
        )
        self.assertEqual(
            [message.message_id for message in self.store.get_case(first.case.case_id).messages],
            [40, 41],
        )
        self.assertEqual(len(self.store.list_open_cases()), 0)

    def test_append_revokes_moderator_action_before_effect_starts(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        first = self.store.append_message(self.message(40, created_at), ())
        operation = self.store.claim_moderator_action(
            first.case.case_id, "kick", 99, created_at
        )
        operation = self.store.claim_operation(operation.operation_id, created_at)

        second = DetectionCaseStore(self.database_path).append_message(
            self.message(41, created_at + timedelta(seconds=1)), ()
        )

        self.assertEqual(second.case.case_id, first.case.case_id)
        self.assertEqual(second.case.status, CaseStatus.PENDING)
        self.assertFalse(
            self.store.start_operation_effect(
                operation.operation_id,
                operation.claim_token,
                created_at + timedelta(seconds=2),
            )
        )
        stored_operation = next(
            item
            for item in self.store.get_case(first.case.case_id).operations
            if item.operation_id == operation.operation_id
        )
        self.assertEqual(stored_operation.status, OperationStatus.ABANDONED)

    def test_abandoned_pre_effect_moderator_action_can_be_replaced(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        first = self.store.append_message(self.message(40, created_at), ())
        kick = self.store.claim_moderator_action(
            first.case.case_id, "kick", 98, created_at
        )
        running_kick = self.store.claim_operation(kick.operation_id, created_at)
        DetectionCaseStore(self.database_path).append_message(
            self.message(41, created_at + timedelta(seconds=1)), ()
        )

        ban = self.store.claim_moderator_action(
            first.case.case_id, "ban", 99, created_at + timedelta(seconds=2)
        )

        self.assertIsNotNone(ban)
        self.assertNotEqual(ban.operation_id, kick.operation_id)
        self.assertEqual(ban.operation_type, "moderator_ban")
        self.assertEqual(ban.actor_id, 99)
        self.assertEqual(ban.status, OperationStatus.PENDING)
        self.assertFalse(
            self.store.start_operation_effect(
                running_kick.operation_id,
                running_kick.claim_token,
                created_at + timedelta(seconds=3),
            )
        )

    def test_resolution_claim_reclaims_a_lease_at_the_stale_boundary(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        case_id = self.store.append_message(self.message(40, created_at), ()).case.case_id
        first_claim = created_at + timedelta(minutes=1)
        second_claim = created_at + timedelta(minutes=5)
        first_lease = self.store.claim_resolution(case_id, first_claim)

        self.assertFalse(self.store.claim_resolution(case_id, second_claim))
        self.assertFalse(
            self.store.claim_resolution(
                case_id, second_claim, stale_before=first_claim - timedelta(microseconds=1)
            )
        )
        second_lease = self.store.claim_resolution(case_id, second_claim, stale_before=first_claim)
        self.assertIsInstance(second_lease, ResolutionLease)
        self.assertNotEqual(first_lease.token, second_lease.token)
        self.assertEqual(self.store.get_case(case_id).case.resolving_since, second_claim)

    def test_release_resolution_returns_only_a_resolving_case_to_pending(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        case_id = self.store.append_message(self.message(40, created_at), ()).case.case_id
        self.assertFalse(self.store.release_resolution(ResolutionLease(case_id, "bad", created_at)))
        lease = self.store.claim_resolution(case_id, created_at)

        self.assertTrue(self.store.release_resolution(lease))

        released = self.store.get_case(case_id).case
        self.assertEqual(released.status, CaseStatus.PENDING)
        self.assertIsNone(released.resolving_since)

    def test_finish_resolution_records_terminal_result_and_cannot_repeat(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        case_id = self.store.append_message(self.message(40, created_at), ()).case.case_id
        resolved_at = created_at + timedelta(minutes=3)
        lease = self.store.claim_resolution(case_id, created_at)

        self.assertTrue(
            self.store.finish_resolution(
                lease, CaseStatus.RESOLVED, "banned", 99, resolved_at
            )
        )
        self.assertFalse(
            self.store.finish_resolution(
                lease, CaseStatus.EXPIRED, "expired", None, resolved_at
            )
        )
        terminal = self.store.get_case(case_id).case
        self.assertEqual(
            (terminal.status, terminal.resolution, terminal.moderator_id, terminal.resolved_at),
            (CaseStatus.RESOLVED, "banned", 99, resolved_at),
        )
        self.assertIsNone(terminal.resolving_since)
        self.assertFalse(self.store.release_resolution(lease))
        self.assertFalse(self.store.claim_resolution(case_id, resolved_at))

    def test_compact_terminal_case_keeps_only_deletion_index(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        appended = self.store.append_message(
            self.message(40, created_at),
            (DetectionSignal("spam", "duplicate", ActionIntent.REVIEW, True, {}),),
        )
        case_id = appended.case.case_id
        token = self.store.claim_publication(case_id, "primary", created_at)
        self.assertTrue(
            self.store.complete_primary_publication(case_id, token, 30, 50)
        )
        self.store.activate_projection_endpoint(
            case_id,
            parent_channel_id=30,
            summary_message_id=50,
            thread_id=60,
            projected_revision=1,
            verified_at=created_at,
        )
        lease = self.store.claim_resolution(case_id, created_at)
        self.assertTrue(
            self.store.finish_resolution(
                lease, CaseStatus.RESOLVED, "ignore", 99, created_at
            )
        )

        self.assertTrue(self.store.compact_terminal_case(case_id))

        compacted = self.store.get_case(case_id)
        self.assertEqual(compacted.case.status, CaseStatus.RESOLVED)
        self.assertEqual(compacted.messages, ())
        self.assertEqual(compacted.attachments, ())
        self.assertEqual(compacted.signals, ())
        self.assertEqual(compacted.operations, ())
        self.assertEqual(compacted.case.created_at, datetime.fromtimestamp(0, timezone.utc))
        self.assertEqual(compacted.case.expires_at, datetime.fromtimestamp(0, timezone.utc))
        self.assertIsNone(compacted.case.resolution)
        self.assertIsNone(compacted.case.moderator_id)
        self.assertIsNone(compacted.case.resolved_at)
        self.assertIsNone(compacted.case.review_channel_id)
        self.assertIsNone(compacted.case.review_message_id)
        self.assertFalse(compacted.case.needs_attention)
        self.assertIsNone(compacted.subject)
        planned = self.store.plan_user_case_deletion(20)
        self.assertEqual(planned, ((10, case_id),))
        deletion = self.store.get_case_deletion_job(case_id)
        self.assertEqual(
            (
                deletion.parent_channel_id,
                deletion.summary_message_id,
                deletion.thread_id,
            ),
            (30, 50, 60),
        )

    def test_finish_resolution_rejects_non_terminal_status(self):
        with self.assertRaises(ValueError):
            self.store.finish_resolution(
                ResolutionLease("missing", "bad", datetime(2026, 7, 13, tzinfo=timezone.utc)),
                CaseStatus.PENDING, "invalid", None,
                datetime(2026, 7, 13, tzinfo=timezone.utc),
            )

    def test_stale_resolution_worker_cannot_mutate_reclaimed_lease(self):
        now = datetime(2026, 7, 13, tzinfo=timezone.utc)
        case_id = self.store.append_message(self.message(40, now), ()).case.case_id
        old = self.store.claim_resolution(case_id, now)
        new = self.store.claim_resolution(case_id, now + timedelta(minutes=1), stale_before=now)

        self.assertFalse(self.store.release_resolution(old))
        self.assertFalse(self.store.finish_resolution(old, CaseStatus.RESOLVED, "old", 1, now))
        self.assertTrue(self.store.finish_resolution(new, CaseStatus.RESOLVED, "new", 2, now))

    def test_ensure_operation_is_idempotent(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        append = self.store.append_message(self.message(40, created_at), ())

        first = self.store.ensure_operation(
            append.case.case_id, "notify", "notify:case", append.message.sequence
        )
        duplicate = self.store.ensure_operation(
            append.case.case_id, "different-kind", "notify:case"
        )

        self.assertEqual(duplicate, first)
        self.assertEqual(first.operation_type, "notify")
        self.assertEqual(first.status, OperationStatus.PENDING)
        self.assertEqual(first.attempts, 0)
        self.assertEqual(first.created_at, first.updated_at)

    def test_operation_type_enum_roundtrips_through_store_restart(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        case_id = self.store.append_message(
            self.message(40, created_at), ()
        ).case.case_id

        self.store.ensure_operation(
            case_id,
            OperationType.ROLE_APPLY,
            f"role-apply:{case_id}:55",
        )
        reopened = DetectionCaseStore(self.database_path)
        reopened.initialize()
        operation = reopened.get_case(case_id).operations[0]

        self.assertIs(operation.operation_type, OperationType.ROLE_APPLY)

    def test_unknown_persisted_operation_type_warns_and_remains_available(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        case_id = self.store.append_message(
            self.message(40, created_at), ()
        ).case.case_id
        self.store.ensure_operation(case_id, "future_operation", "future:operation")
        reopened = DetectionCaseStore(self.database_path)
        reopened.initialize()

        with self.assertLogs(level="WARNING") as captured:
            operation = reopened.get_case(case_id).operations[0]

        self.assertEqual(operation.operation_type, "future_operation")
        self.assertIn("future_operation", "\n".join(captured.output))

    def test_known_operational_failure_source_returns_operation_type(self):
        occurred_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)

        self.store.record_operational_failure(
            guild_id=10,
            source=OperationType.ROLE_APPLY,
            summary="temporary",
            occurred_at=occurred_at,
        )
        reopened = DetectionCaseStore(self.database_path)
        reopened.initialize()
        failure = reopened.list_operational_failures(10)[0]

        self.assertIs(failure.source, OperationType.ROLE_APPLY)

    def test_publication_claim_renewal_prevents_stale_reclaim(self):
        now = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        case_id = self.store.append_message(self.message(40, now), ()).case.case_id
        token = self.store.claim_publication(case_id, "primary", now)

        self.assertTrue(
            self.store.renew_publication_claim(
                case_id, "primary", token, now + timedelta(minutes=6)
            )
        )
        self.assertIsNone(
            self.store.claim_publication(
                case_id, "primary", now + timedelta(minutes=10)
            )
        )
    def test_claim_due_operations_filters_schedules_orders_and_limits(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        case_id = self.store.append_message(self.message(40, created_at), ()).case.case_id
        operations = tuple(
            self.store.ensure_operation(case_id, "work", f"work:{index}")
            for index in range(4)
        )
        now = created_at + timedelta(minutes=10)
        first = self.store.claim_due_operations(now, limit=2)
        second = self.store.claim_due_operations(now, limit=5)

        self.assertEqual(
            tuple(operation.operation_id for operation in first),
            tuple(sorted(operation.operation_id for operation in operations)[:2]),
        )
        self.assertEqual(len(second), 2)
        self.assertTrue(all(operation.status is OperationStatus.RUNNING for operation in first + second))
        self.assertTrue(all(operation.attempts == 1 for operation in first + second))
        self.assertTrue(all(operation.updated_at == now for operation in first + second))
        self.assertEqual(self.store.claim_due_operations(now), ())

    def test_pending_operation_is_not_starved_by_a_full_failed_batch(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        case_id = self.store.append_message(self.message(40, created_at), ()).case.case_id
        module = sys.modules[DetectionCaseStore.__module__]
        generated_ids = []
        for index in range(50):
            generated_ids.extend(
                (
                    f"00000000-0000-0000-0000-{index:012d}",
                    f"aaaaaaaa-aaaa-aaaa-aaaa-{index:012d}",
                )
            )
        generated_ids.append("ffffffff-ffff-ffff-ffff-ffffffffffff")
        with mock.patch.object(module, "uuid4", side_effect=generated_ids):
            for index in range(50):
                operation = self.store.ensure_operation(
                    case_id, "work", f"failed:{index}"
                )
                running = self.store.claim_operation(operation.operation_id, created_at)
                self.assertTrue(
                    self.store.fail_operation(
                        running.operation_id,
                        running.claim_token,
                        "permanent",
                        created_at,
                        created_at,
                    )
                )
            pending = self.store.ensure_operation(case_id, "work", "new-pending")

        claimed = self.store.claim_due_operations(
            created_at + timedelta(seconds=1), limit=50
        )

        self.assertIn(pending.operation_id, {item.operation_id for item in claimed})

    def test_due_operations_wait_for_message_processing_dependencies(self):
        now = datetime.now(timezone.utc)
        self.store.append_message(
            self.message(91, now),
            (
                DetectionSignal(
                    "spam", "automatic ban", ActionIntent.BAN, True, {}
                ),
            ),
            (
                ("review_publish", "review:{case_id}:{sequence}"),
                ("message_process", "process:{case_id}:{sequence}"),
                ("moderation_action", "moderate:{case_id}:{sequence}"),
                ("role_apply", "role-apply:{case_id}:55"),
            ),
        )

        claimed = self.store.claim_due_operations(now)

        self.assertEqual(
            [operation.operation_type for operation in claimed],
            ["message_process"],
        )

    def test_evidence_cleanup_waits_for_terminal_review_update(self):
        now = datetime.now(timezone.utc)
        appended = self.store.append_message(self.message(91, now), ())
        lease = self.store.claim_resolution(appended.case.case_id, now)
        self.assertTrue(
            self.store.finish_resolution(
                lease,
                CaseStatus.RESOLVED,
                "ignore",
                99,
                now,
                final_operations=(
                    ("review_update", f"review-update:{appended.case.case_id}"),
                    ("evidence_cleanup", f"evidence-cleanup:{appended.case.case_id}"),
                ),
            )
        )

        first = self.store.claim_due_operations(now)

        self.assertEqual(
            [operation.operation_type for operation in first],
            ["review_update"],
        )
        self.assertTrue(
            self.store.complete_operation(
                first[0].operation_id,
                first[0].claim_token,
                now,
                "updated",
            )
        )
        second = self.store.claim_due_operations(now)
        self.assertEqual(
            [operation.operation_type for operation in second],
            ["evidence_cleanup"],
        )


    def test_failed_operation_is_only_claimed_when_retry_is_due(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        case_id = self.store.append_message(self.message(40, created_at), ()).case.case_id
        operation = self.store.ensure_operation(case_id, "work", "retry-work")
        claimed = self.store.claim_due_operations(created_at)[0]
        retry_at = created_at + timedelta(minutes=5)
        self.store.fail_operation(claimed.operation_id, claimed.claim_token, "temporary", created_at, retry_at)

        self.assertEqual(self.store.claim_due_operations(retry_at - timedelta(microseconds=1)), ())
        retried = self.store.claim_due_operations(retry_at)
        self.assertEqual(retried[0].operation_id, operation.operation_id)
        self.assertEqual(retried[0].attempts, 2)

    def test_concurrent_operation_claimers_receive_disjoint_rows(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        case_id = self.store.append_message(self.message(40, created_at), ()).case.case_id
        for index in range(6):
            self.store.ensure_operation(case_id, "work", f"concurrent:{index}")

        barrier = Barrier(2)
        def claim(_):
            barrier.wait()
            return self.store.claim_due_operations(created_at, 3)
        with ThreadPoolExecutor(max_workers=2) as executor:
            batches = tuple(executor.map(claim, range(2)))

        identifiers = [operation.operation_id for batch in batches for operation in batch]
        self.assertEqual(len(identifiers), 6)
        self.assertEqual(len(set(identifiers)), 6)

    def test_complete_fail_and_abandon_operations_preserve_attempt_history(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        case_id = self.store.append_message(self.message(40, created_at), ()).case.case_id
        for key in ("complete", "retry", "abandon"):
            self.store.ensure_operation(case_id, "work", key)
        running = {operation.idempotency_key: operation for operation in self.store.claim_due_operations(created_at)}

        self.assertTrue(self.store.complete_operation(running["complete"].operation_id, running["complete"].claim_token, created_at))
        self.assertFalse(self.store.complete_operation(running["complete"].operation_id, running["complete"].claim_token, created_at))
        retry_at = created_at + timedelta(minutes=1)
        self.assertTrue(self.store.fail_operation(running["retry"].operation_id, running["retry"].claim_token, "x" * 5000, created_at, retry_at))
        self.assertTrue(self.store.fail_operation(running["abandon"].operation_id, running["abandon"].claim_token, "fatal", created_at, None))

        states = {
            operation.idempotency_key: operation
            for operation in self.store.get_case(case_id).operations
        }
        self.assertEqual(states["complete"].status, OperationStatus.SUCCEEDED)
        self.assertIsNone(states["complete"].retry_at)
        self.assertIsNone(states["complete"].last_error)
        self.assertEqual(states["retry"].status, OperationStatus.FAILED)
        self.assertEqual(states["retry"].retry_at, retry_at)
        self.assertLessEqual(len(states["retry"].last_error), 1000)
        self.assertEqual(states["abandon"].status, OperationStatus.ABANDONED)
        self.assertEqual({state.attempts for state in states.values()}, {1})
        retried = self.store.claim_due_operations(retry_at)
        self.assertEqual(tuple(operation.idempotency_key for operation in retried), ("retry",))
        self.assertEqual(retried[0].attempts, 2)

    def test_operational_failures_remain_visible_until_acknowledged(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        case_id = self.store.append_message(self.message(40, created_at), ()).case.case_id

        first = self.store.record_operational_failure(
            guild_id=10,
            source="review_publish",
            summary="Could not create the case thread",
            occurred_at=created_at,
            case_id=case_id,
            operation_id="op-1",
        )
        repeated = self.store.record_operational_failure(
            guild_id=10,
            source="review_publish",
            summary="Could not create the case thread",
            occurred_at=created_at + timedelta(seconds=10),
            case_id=case_id,
            operation_id="op-1",
        )

        self.assertEqual(first.failure_id, repeated.failure_id)
        self.assertEqual(repeated.occurrences, 2)
        self.assertEqual(len(self.store.list_operational_failures(10)), 1)
        self.assertTrue(self.store.resolve_operational_failure("op-1", created_at))
        self.assertEqual(self.store.list_operational_failures(10), ())
        self.assertEqual(self.store.clear_operational_failures(10, created_at), 1)

        recurring = self.store.record_operational_failure(
            guild_id=10,
            source="review_publish",
            summary="Thread creation failed again",
            occurred_at=created_at + timedelta(minutes=1),
            case_id=case_id,
            operation_id="op-1",
        )
        self.assertEqual(recurring.occurrences, 1)
        self.assertEqual(len(self.store.list_operational_failures(10)), 1)

    def test_stale_operation_worker_cannot_complete_reclaimed_work(self):
        now = datetime(2026, 7, 13, tzinfo=timezone.utc)
        case_id = self.store.append_message(self.message(40, now), ()).case.case_id
        self.store.ensure_operation(case_id, "work", "crash")
        old = self.store.claim_due_operations(now)[0]

        self.assertEqual(self.store.claim_due_operations(now + timedelta(minutes=1)), ())
        new = self.store.claim_due_operations(
            now + timedelta(minutes=1), stale_before=now
        )[0]

        self.assertNotEqual(old.claim_token, new.claim_token)
        self.assertEqual(new.claimed_at, now + timedelta(minutes=1))
        self.assertEqual(new.attempts, 2)
        self.assertFalse(self.store.complete_operation(old.operation_id, old.claim_token, now))
        self.assertFalse(self.store.fail_operation(old.operation_id, old.claim_token, "old", now, None))
        self.assertTrue(self.store.complete_operation(new.operation_id, new.claim_token, now))

    def test_concurrent_appends_share_case_and_receive_distinct_sequences(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        messages = (
            self.message(40, created_at),
            self.message(41, created_at + timedelta(seconds=1)),
        )

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = tuple(executor.map(lambda message: self.store.append_message(message, ()), messages))

        active = self.store.list_open_cases()[0]
        self.assertEqual({result.case.case_id for result in results}, {active.case.case_id})
        self.assertEqual({message.sequence for message in active.messages}, {1, 2})

    def test_get_case_never_returns_children_from_different_database_versions(self):
        created_at = datetime(2026, 7, 13, 12, tzinfo=timezone.utc)
        first = self.store.append_message(self.message(40, created_at), ())
        reader_reached_children = Event()
        resume_reader = Event()

        class PausingConnection(sqlite3.Connection):
            def execute(self, sql, parameters=()):
                if "SELECT * FROM detection_attachments" in sql:
                    reader_reached_children.set()
                    self.assert_reader_resumed()
                return super().execute(sql, parameters)

            @staticmethod
            def assert_reader_resumed():
                if not resume_reader.wait(5):
                    raise AssertionError("reader was not resumed")

        def connect_paused_reader(database_path, *, timeout):
            connection = sqlite3.connect(
                database_path, timeout=timeout, factory=PausingConnection
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            connection.execute("PRAGMA journal_mode = WAL")
            return connection

        reader = DetectionCaseStore(
            self.database_path, connection_factory=connect_paused_reader
        )
        second_attachment = NewAttachment(
            0, "later.png", 100, "image/png", None, None, "https://cdn/later"
        )
        writer = DetectionCaseStore(self.database_path)

        with ThreadPoolExecutor(max_workers=1) as executor:
            snapshot_future = executor.submit(reader.get_case, first.case.case_id)
            self.assertTrue(reader_reached_children.wait(5))
            writer.append_message(
                self.message(
                    41,
                    created_at + timedelta(seconds=1),
                    attachments=(second_attachment,),
                ),
                (),
            )
            resume_reader.set()
            snapshot = snapshot_future.result(timeout=5)

        observed = (
            tuple(message.sequence for message in snapshot.messages),
            tuple(attachment.message_sequence for attachment in snapshot.attachments),
        )
        self.assertIn(observed, (((1,), ()), ((1, 2), (2,))))

    def test_concurrent_append_message_cannot_be_marked_idle_by_refresh(self):
        writer_entered = Event()
        allow_writer_commit = Event()
        original_factory = self.store.connection_factory

        class PausingWriterConnection(sqlite3.Connection):
            def execute(self, sql, *args, **kwargs):
                if "INSERT INTO detection_cases" in sql:
                    writer_entered.set()
                    if not allow_writer_commit.wait(5):
                        raise AssertionError("writer was not released")
                return super().execute(sql, *args, **kwargs)

        self.store.connection_factory = lambda path, **kwargs: sqlite3.connect(
            path, factory=PausingWriterConnection, **kwargs
        )
        created_at = datetime(2026, 7, 30, 8, 0, tzinfo=timezone.utc)
        try:
            with ThreadPoolExecutor(max_workers=1) as executor:
                write_future = executor.submit(
                    self.store.append_message,
                    self.message(91, created_at),
                    (),
                )
                self.assertTrue(writer_entered.wait(5))
                self.assertFalse(self.store.refresh_reconciliation_idle())
                allow_writer_commit.set()
                write_future.result(timeout=5)
        finally:
            self.store.connection_factory = original_factory

        self.assertTrue(self.store.should_run_reconciliation())
        due = self.store.list_due_cases(created_at + timedelta(days=30))
        self.assertEqual(len(due), 1)

    def test_terminal_failed_operation_with_null_retry_allows_idle_reconciliation(self):
        created_at = datetime(2026, 7, 30, 8, 0, tzinfo=timezone.utc)
        admitted = self.store.append_message(self.message(92, created_at), ())
        op = self.store.ensure_operation(
            admitted.case.case_id,
            OperationType.SOURCE_DELETE,
            idempotency_key="terminal-test",
        )
        claimed = self.store.claim_operation(op.operation_id, created_at)
        self.assertIsNotNone(claimed)
        self.assertTrue(
            self.store.fail_operation(
                op.operation_id,
                claimed.claim_token,
                "permanent error",
                created_at,
                retry_at=None,
                terminal_failure=True,
            )
        )
        lease = self.store.claim_resolution(
            admitted.case.case_id,
            created_at,
            created_at - timedelta(minutes=5),
        )
        self.assertIsNotNone(lease)
        self.store.finish_resolution(
            lease,
            CaseStatus.RESOLVED,
            "ignore",
            moderator_id=1,
            now=created_at,
        )

        self.assertTrue(self.store.refresh_reconciliation_idle())
        self.assertFalse(self.store.should_run_reconciliation())


if __name__ == "__main__":
    unittest.main()
