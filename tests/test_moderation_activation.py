import importlib
import json
import sqlite3
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from tests.harness import _isolated_honeypot_modules

GUILD = 10
BOT = 123
SOURCE_LAST_NUMBER = 90


class ModerationActivationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = self.root / "moderation.sqlite"
        self.settings = self.root / "settings"
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(_isolated_honeypot_modules(self.root))
        self.module = importlib.reload(importlib.import_module("tools.import_moderation"))

    def source(self, *, role=75, duration=3600.0, days=2):
        data = {
            "ModLog": {
                "CASES": {str(GUILD): {"1": {
                    "guild": GUILD, "user": 42, "case_number": 1, "action_type": "smute",
                    "created_at": 1_700_000_000, "until": 1_800_000_000, "moderator": 23,
                }}},
                "GUILD": {str(GUILD): {"latest_case_number": SOURCE_LAST_NUMBER, "mod_log": 51}},
            },
            "Warnings": {},
            "Mutes": {"GUILD": {str(GUILD): {
                "muted_users": {"42": {"member": 42, "until": 1_800_000_000, "author": 23}},
                "mute_role": role, "default_time": duration, "dm": False, "show_mod": False,
            }}},
            "Mod": {"GUILD": {str(GUILD): {"default_days": days}}},
        }
        directory = self.root / "source"
        for name, config in data.items():
            dest = directory / name / "settings.json"
            dest.parent.mkdir(parents=True, exist_ok=True)
            identifiers = importlib.import_module("NHCogs.nhmoderation.case_import").CONFIG_IDS
            dest.write_text(json.dumps({identifiers[name]: config}), encoding="utf-8")
        return directory

    async def scope(self):
        module = importlib.import_module("NHCogs.settings_store")
        namespace = module.SettingsStore(self.settings).namespace("NHModeration")
        await namespace.migrate_from_red_config(SimpleNamespace())
        return namespace.guild_from_id(GUILD)

    def case(self):
        ledger = importlib.import_module("NHCogs.nhmoderation.case_ledger")
        cases = ledger.CaseLedger(ledger.SQLiteConnectionManager(self.database), lambda *args: None)
        decision = ledger.Decision(
            guild_id=GUILD, request_id="offline-command", target_id=34,
            actor_id=88, action="warning", started_at=1_900_000_000, points=1,
        )
        return cases.apply(decision, None, BOT)

    def rows(self, sql):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute(sql).fetchall()

    async def test_fresh_guild_starts_at_one_and_replay_preserves_live_case(self):
        self.assertTrue(await self.module.activate_fresh_guild(self.database, GUILD))
        self.assertEqual(self.rows("SELECT last_number FROM moderation_case_imports"), [(0,)])
        self.assertEqual(self.case(), 1)
        self.assertFalse(await self.module.activate_fresh_guild(self.database, GUILD))
        self.assertEqual(self.rows("SELECT case_number FROM moderation_cases"), [(1,)])
        with self.assertRaisesRegex(ValueError, "different snapshot"):
            await self.module.import_snapshot(self.source(), self.database, GUILD, BOT)

    async def test_no_fresh_or_historical_activation_over_unmarked_case_data(self):
        await self.module.activate_fresh_guild(self.database, GUILD)
        self.case()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DELETE FROM moderation_case_imports")
        with self.assertRaisesRegex(ValueError, "already has case ledger data"):
            await self.module.activate_fresh_guild(self.database, GUILD)
        with self.assertRaisesRegex(ValueError, "already has case ledger data"):
            await self.module.import_snapshot(self.source(), self.database, GUILD, BOT)
        self.assertEqual(self.rows("SELECT case_number FROM moderation_cases"), [(1,)])

    async def test_live_settings_use_verified_destination_and_replay_preserves_changes(self):
        source = self.source()
        scope = await self.scope()
        await scope.set_raw("audit_ignored_channels", value=[9])
        await scope.set_raw("transparency_channel_id", value=None)
        with self.assertRaisesRegex(ValueError, "does not match"):
            await self.module.import_snapshot(
                source, self.database, GUILD, BOT, settings_directory=self.settings, verified_channel=999,
            )
        self.assertFalse(self.database.exists())

        options = {"settings_directory": self.settings, "verified_channel": 51}
        summary = await self.module.import_snapshot(source, self.database, GUILD, BOT, **options)
        self.assertTrue(summary["settings_imported"])
        scope = await self.scope()
        self.assertEqual(await scope.get_raw("mute_role_id"), 75)
        self.assertEqual(await scope.get_raw("mute_duration_seconds"), 3600)
        self.assertEqual(await scope.get_raw("ban_days"), 2)
        self.assertTrue(await scope.get_raw("dm_enabled"))
        self.assertTrue(await scope.get_raw("dm_showmoderator"))
        self.assertEqual(await scope.get_raw("transparency_channel_id"), 51)
        self.assertEqual(await scope.get_raw("audit_ignored_channels"), [9])
        self.assertEqual(self.rows("SELECT case_number,role_id FROM moderation_cases"), [(1, 75)])

        await scope.set_raw("mute_role_id", value=1000)
        await scope.set_raw("dm_enabled", value=False)
        await scope.clear_raw("transparency_channel_id")
        self.assertEqual(self.case(), SOURCE_LAST_NUMBER + 1)
        again = await self.module.import_snapshot(source, self.database, GUILD, BOT, **options)
        self.assertFalse(again["imported"])
        self.assertFalse(again["settings_imported"])
        self.assertEqual(again["numbers"], {"original": 1})
        scope = await self.scope()
        self.assertEqual(await scope.get_raw("mute_role_id"), 1000)
        self.assertFalse(await scope.get_raw("dm_enabled"))
        self.assertIsNone(await scope.get_raw("transparency_channel_id", default=None))
        self.assertEqual(self.rows("SELECT case_number,role_id FROM moderation_cases ORDER BY 1"),
                         [(1, 75), (SOURCE_LAST_NUMBER + 1, None)])

    async def test_settings_cutover_can_resume_after_ledger_commit(self):
        source = self.source(duration=None)
        await self.scope()
        await self.module.import_snapshot(source, self.database, GUILD, BOT)
        result = await self.module.import_snapshot(
            source, self.database, GUILD, BOT, settings_directory=self.settings,
        )
        self.assertFalse(result["imported"])
        self.assertTrue(result["settings_imported"])
        scope = await self.scope()
        self.assertIsNone(await scope.get_raw("transparency_channel_id", default=None))
        self.assertIsNone(await scope.get_raw("mute_duration_seconds", default=None))

    async def test_cutover_before_red_config_migration_preserves_both_stores(self):
        await self.module.import_snapshot(
            self.source(), self.database, GUILD, BOT, settings_directory=self.settings,
        )
        store = importlib.import_module("NHCogs.settings_store").SettingsStore(self.settings)
        namespace = store.namespace("NHModeration")
        scope = namespace.guild_from_id(GUILD)
        await scope.set_raw("message_filter_groups", value=None)
        legacy = SimpleNamespace(all_guilds=mock.AsyncMock(return_value={
            GUILD: {"message_filter_phrases": ["old phrase"], "message_filter_groups": {"obsolete": {}}},
        }))
        self.assertTrue(await namespace.migrate_from_red_config(legacy, merge_existing=True))
        self.assertEqual(await scope.get_raw("message_filter_phrases"), ["old phrase"])
        self.assertIsNone(await scope.get_raw("message_filter_groups"))
        self.assertEqual(await scope.get_raw("mute_duration_seconds"), 3600)
        scope_reloaded = store.__class__(self.settings).namespace("NHModeration").guild_from_id(GUILD)
        self.assertEqual(await scope_reloaded.all(), await scope.all())

    async def test_cutover_rejects_conflicting_roles_and_current_channel(self):
        source = self.source()
        scope = await self.scope()
        await scope.set_raw("voice_role_id", value=75)
        with self.assertRaisesRegex(ValueError, "roles must be different"):
            await self.module.import_snapshot(
                source, self.database, GUILD, BOT, settings_directory=self.settings,
            )
        await scope.set_raw("voice_role_id", value=76)
        await scope.set_raw("transparency_channel_id", value=52)
        with self.assertRaisesRegex(ValueError, "current NHModeration transparency channel"):
            await self.module.import_snapshot(
                source, self.database, GUILD, BOT, settings_directory=self.settings, verified_channel=51,
            )
        self.assertFalse(self.database.exists())

    def test_conflicting_cli_options_are_rejected(self):
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit) as failure:
            self.module.main([
                "--activate-fresh-guild", "--database", str(self.database), "--guild", str(GUILD),
                "--verified-transparency-channel", "51",
            ])
        self.assertEqual(failure.exception.code, 2)
        self.assertFalse(self.database.exists())
