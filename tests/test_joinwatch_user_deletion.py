import importlib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from tests.harness import _isolated_honeypot_modules
from tests.test_joinwatch_live_state import _cog, _entry, _maps


class JoinWatchUserDeletionTests(unittest.IsolatedAsyncioTestCase):
    async def test_context_redaction_preserves_sqlite_restrictions_across_guilds(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            entry = _entry(history={
                "profile": {"username": "private"}, "activity": {"messages": 5},
            })
            cog = _cog(hp, directory, _maps())
            guild = SimpleNamespace(id=100)
            cog.bot.guilds = [guild]
            advanced = {**entry, "stage": 2}
            cog._case_store.upsert(guild.id, 30, "pending_role", advanced)
            cog._case_store.upsert(200, 30, "pending_role", advanced)
            verification = importlib.import_module(f"{hp.__package__}.joinwatch_verification")
            owner = verification.JoinwatchVerification(cog)
            try:
                await owner.redact_user_context(30)
                await owner.redact_user_context(30)
            finally:
                await owner.close()
            for guild_id in (guild.id, 200):
                row = cog._case_store.get(guild_id, 30, "pending_role")
                self.assertIsNone(row["history"]["profile"])
                self.assertIsNone(row["history"]["activity"])
                for field in ("incident_id", "role_id", "challenge", "verification_state"):
                    self.assertEqual(row[field], entry[field])
                self.assertEqual(row["stage"], 2)

    async def test_deletion_erases_sqlite_rows_and_moderator_references_for_loaded_guild(self):
        await self._assert_sqlite_deletion(loaded=True)

    async def test_deletion_erases_sqlite_rows_and_moderator_references_for_unloaded_guild(self):
        await self._assert_sqlite_deletion(loaded=False)

    async def _assert_sqlite_deletion(self, *, loaded: bool):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            kept = _entry(
                incident_id="kept", enrollment_moderator=30,
                completion_moderator="30", completion_reason="noted",
            )
            cog = _cog(hp, directory, _maps())
            guild = SimpleNamespace(id=100)
            cog.bot.guilds = [guild] if loaded else []
            store = cog._case_store
            for kind in ("pending_role", "pending_assignment"):
                store.upsert(guild.id, 20, kind, {**kept, "stage": 2})
                store.upsert(guild.id, 30, kind, _entry(incident_id=f"removed-{kind}"))
            store.upsert(guild.id, 30, "verified", {"incident_id": "verified"})
            verification = importlib.import_module(f"{hp.__package__}.joinwatch_verification")
            owner = verification.JoinwatchVerification(cog)
            try:
                await owner.delete_user_data(30)
            finally:
                await owner.close()
            self.assertEqual(store.rows_for_member(guild.id, 30), {})
            for kind in ("pending_role", "pending_assignment"):
                survivor = store.get(guild.id, 20, kind)
                self._assert_moderator_erased(survivor)
                self.assertEqual(survivor["stage"], 2)

    def _assert_moderator_erased(self, row):
        self.assertEqual(row["incident_id"], "kept")
        self.assertIsNone(row["enrollment_moderator"])
        self.assertIsNone(row["completion_moderator"])
        self.assertIsNone(row["completion_reason"])

    async def test_empty_config_import_preserves_live_sqlite_rows(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            cog = _cog(hp, directory, _maps())
            entry = _entry()
            cog._case_store.upsert(100, 30, "pending_role", entry)
            self.assertTrue(await hp.joinwatch_state.cutover_guild(cog, 100))
            self.assertEqual(cog._case_store.get(100, 30, "pending_role"), entry)
