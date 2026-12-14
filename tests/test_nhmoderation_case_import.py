import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tests.harness import _isolated_honeypot_modules
from tests.storage_loader import load_shared_storage

load_shared_storage()

from NHCogs.nhmoderation.history import NHModerationHistory  # noqa: E402
from NHCogs.nhmoderation.models import BanChartQuery  # noqa: E402
from NHCogs.nhmoderation.store import ModerationStore  # noqa: E402

with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)):
    from NHCogs.nhmoderation.case_import import CONFIG_IDS, RedSnapshot


def case(number, action, **values):
    return {
        "guild": 10,
        "user": 42,
        "case_number": number,
        "action_type": action,
        "created_at": 1_700_000_000 + number,
        "moderator": 23,
        **values,
    }


class CaseImportTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "moderation.sqlite"
        self.store = ModerationStore(self.path)
        self.warnings = {}
        self.mutes = {}
        self.mod = {}

    def snapshot(self, *rows):
        records = {str(row["case_number"]): row for row in rows}
        source = {
            "ModLog": {
                "CASES": {"10": records},
                "GUILD": {"10": {"latest_case_number": 99, "mod_log": 51}},
            },
            "Warnings": {"MEMBER": {"10": self.warnings}},
            "Mutes": {"GUILD": {"10": {"muted_users": self.mutes}}},
            "Mod": self.mod,
        }
        for name, config in source.items():
            dest = self.root / name / "settings.json"
            dest.parent.mkdir(exist_ok=True)
            dest.write_text(json.dumps({CONFIG_IDS[name]: config}), encoding="utf-8")
        return RedSnapshot.load(self.root, 10, 123)

    def rows(self, query):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(query).fetchall()

    async def test_rebuild_and_replay_keep_numbers_events_and_local_changes(self):
        snapshot = self.snapshot(
            case(1, "ban", message=401), case(2, "unban", reason="lifted"), case(3, "kick")
        )
        self.assertTrue(self.store.import_red_cases(snapshot))
        history = NHModerationHistory(self.path)
        await history.rebuild(10)
        self.assertEqual((await history.get_ban_chart(BanChartQuery(10))).total_count, 1)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE moderation_cases SET deleted_at = 17 WHERE case_number = 3")
        self.assertFalse(ModerationStore(self.path).import_red_cases(snapshot))
        await history.rebuild(10)
        self.assertEqual(self.rows("SELECT last_number FROM moderation_case_imports"), [(99,)])
        self.assertEqual(
            self.rows("SELECT number,case_number FROM moderation_case_numbers ORDER BY number"),
            [(1, 1), (2, 1), (3, 3)],
        )
        self.assertEqual(
            self.rows("SELECT status,deleted_at FROM moderation_cases ORDER BY case_number"),
            [("lifted", None), ("completed", 17)],
        )
        self.assertEqual(
            self.rows("SELECT message_id,state FROM moderation_publications ORDER BY number"),
            [(401, "unverified"), (None, "missing"), (None, "missing")],
        )
        with self.assertRaisesRegex(ValueError, "different snapshot"):
            self.store.import_red_cases(self.snapshot(case(1, "ban")))
        self.assertEqual(self.rows("SELECT COUNT(*) FROM moderation_case_events"), [(3,)])
        await history.delete_guild_data(10)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM moderation_case_events"), [(0,)])

    def test_no_guesses_for_ambiguous_reversals_or_different_channel(self):
        self.store.import_red_cases(self.snapshot(
            case(1, "smute"), case(2, "smute"), case(3, "sunmute"),
            case(4, "cmute", channel=1), case(5, "cunmute", channel=2),
            case(6, "unban"), case(7, "ban", created_at=1_600_000_000),
        ))
        self.assertEqual(self.rows(
            "SELECT number FROM moderation_case_numbers WHERE case_number IS NULL ORDER BY number"
        ), [(3,), (5,), (6,)])
        self.assertEqual(self.rows("SELECT DISTINCT status FROM moderation_cases"), [("unknown",)])

    def test_transaction_rolls_back_after_writing_ledger(self):
        snapshot = self.snapshot(case(1, "ban"))
        with patch.object(ModerationStore, "_insert_observation", side_effect=RuntimeError("stop")):
            with self.assertRaisesRegex(RuntimeError, "stop"):
                self.store.import_red_cases(snapshot)
        for table in ("cases", "case_numbers", "case_imports", "case_events", "publications"):
            self.assertEqual(self.rows(f"SELECT COUNT(*) FROM moderation_{table}"), [(0,)])
        self.assertTrue(self.store.import_red_cases(snapshot))

    async def test_original_and_current_warning_text_and_names_are_preserved(self):
        msg = (1_700_000_002_000 - 1_420_070_400_000) << 22
        self.warnings = {"42": {"total_points": 3, "warnings": {
            "100": {"points": 1, "description": "one", "mod": 23},
            str(msg): {"points": 2, "description": "original", "mod": 23},
        }}}
        self.mod = {
            "USER": {"42": {"past_names": ["a", "b"]}},
            "MEMBER": {"10": {"42": {"past_nicks": [None, "c"]}}},
        }
        reason = "one\nPoints: 1\n\nUse `!unwarn 42 100` to remove this warning."
        self.store.import_red_cases(self.snapshot(
            case(1, "warning", reason=reason), case(2, "warning", reason="edited"),
            case(3, "unwarned"),
        ))
        self.assertEqual(self.rows(
            "SELECT reason,warning_description,points FROM moderation_cases ORDER BY case_number"
        ), [("one", "one", 1), ("edited", "original", 2)])
        self.assertEqual(self.rows("SELECT reason FROM moderation_case_events WHERE number=1"), [(reason,)])
        self.assertEqual(self.rows("SELECT case_number FROM moderation_case_numbers WHERE number=3"), [(None,)])
        self.assertEqual(self.rows(
            "SELECT guild_id,name FROM moderation_name_history ORDER BY guild_id,position"
        ), [(0, "a"), (0, "b"), (10, None), (10, "c")])
        history = NHModerationHistory(self.path)
        await history.delete_user_data(42, requester="user")
        self.assertFalse(self.rows("SELECT * FROM moderation_name_history"))
        await history.delete_user_data(42, requester="discord_deleted_user")
        self.assertEqual(self.rows(
            "SELECT DISTINCT target_id,reason,warning_description FROM moderation_cases"
        ), [(None, None, None)])

    def test_only_confirmed_restrictions_keep_exact_deadlines(self):
        self.mutes = {"42": {"member": 42, "until": 1_800_000_000.65, "author": 11}}
        self.mod = {
            "GUILD": {"10": {"current_tempbans": [84]}},
            "MEMBER": {"10": {"84": {"banned_until": 1_800_000_007}, "85": {"banned_until": 9}}},
        }
        self.store.import_red_cases(self.snapshot(
            case(1, "smute", moderator=None, until=1_800_000_000),
            case(2, "tempban", user=84, until=1_800_000_007),
            case(3, "tempban", user=85, until=9),
        ))
        self.assertEqual(self.rows(
            "SELECT case_number,expires_at,registry_actor_id FROM moderation_cases "
            "WHERE status='active' ORDER BY case_number"
        ), [(1, 1_800_000_000.65, 11), (2, 1_800_000_007, None)])

    def test_reject_foreign_guild_case_before_writing(self):
        with self.assertRaisesRegex(ValueError, "identity"):
            self.snapshot(case(1, "ban", guild=20))
        self.assertFalse(self.path.exists())
