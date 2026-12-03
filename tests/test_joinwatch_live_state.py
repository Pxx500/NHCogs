from __future__ import annotations

import asyncio
import copy
import importlib
import sqlite3
import threading
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from tests.harness import (
    _async_noop,
    _Bot,
    _isolated_honeypot_modules,
    _operational_support,
)
from tests.test_joinwatch_verification import _runtime


class _Map:
    def __init__(self, values):
        self.values = values

    def __await__(self):
        async def read():
            return copy.deepcopy(self.values)

        return read().__await__()

    async def __aenter__(self):
        return self.values

    async def __aexit__(self, *_args):
        return False

    async def set(self, values):
        self.values.clear()
        self.values.update(values)


class _GuildConfig:
    def __init__(self, values, config):
        self.values = values
        self.config = config

    async def all(self):
        return copy.deepcopy(self.values)

    async def clear_raw(self, key):
        if self.config.fail_clear:
            raise RuntimeError("disk")
        current = self.values.get(key)
        if isinstance(current, dict):
            current.clear()
            return
        self.values.pop(key, None)

    async def get_raw(self, *path, default=None):
        value = self.values
        for key in path:
            if not isinstance(value, dict) or key not in value:
                return copy.deepcopy(default)
            value = value[key]
        return copy.deepcopy(value)

    def __getattr__(self, name):
        current = self.values.get(name)
        if isinstance(current, dict):
            return lambda current=current: _Map(current)
        raise AttributeError(name)


class _Config:
    def __init__(self, guilds):
        self.guilds = guilds
        self.fail_clear = False

    def guild(self, guild):
        return self.guild_from_id(guild.id)

    def guild_from_id(self, guild_id):
        return _GuildConfig(self.guilds[int(guild_id)], self)

    async def all_guilds(self):
        return {
            guild_id: copy.deepcopy(values) for guild_id, values in self.guilds.items()
        }


def _challenge(answer):
    return {
        "target": "circles",
        "count": answer,
        "answer": answer,
        "tiles": [["circles"] * answer],
    }


def _entry(**updates):
    entry = {
        "incident_id": "incident",
        "role_id": 51,
        "stage": 1,
        "failures": 0,
        "challenge": [_challenge(2), _challenge(4)],
        "verification_state": "release_pending",
        "release_pending": True,
        "captcha_enabled": True,
        "expires_at": "2026-10-08T16:00:00+00:00",
        "session_id": "session",
    }
    entry.update(updates)
    return entry


def _maps(pending=None, verified=None, assignments=None):
    return {
        "joinwatch_verified_members": {} if verified is None else verified,
        "joinwatch_pending_roles": {} if pending is None else pending,
        "joinwatch_pending_role_assignments": {} if assignments is None else assignments,
    }


def _cog(honeypot, directory, values, guild_id=100):
    store = honeypot.DetectionCaseStore(Path(directory) / "detection_cases.sqlite")
    store.initialize()
    config = _Config({guild_id: values})
    cog = SimpleNamespace(
        _case_store=store,
        config=config,
        failures=[],
        bot=SimpleNamespace(guilds=[], get_cog=lambda _name: None, uptime=datetime.now(timezone.utc).replace(tzinfo=None)),
        _punitive_effect_allowed=mock.AsyncMock(return_value=True),
        _missing_role_assignment_permission=mock.Mock(return_value=None),
        _is_protected_member=mock.AsyncMock(return_value=False),
        _get_text_channel_or_thread=mock.Mock(return_value=None),
    )

    async def record(guild_id, source, summary, **_kwargs):
        cog.failures.append((guild_id, source, summary))

    cog._record_operational_failure = record
    return cog


class JoinWatchLiveStateTests(unittest.IsolatedAsyncioTestCase):
    async def test_mismatch_keeps_residual_config_and_records_failure(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            pending = {"010": {"incident_id": "secret-incident", "role_id": 51, "challenge": _challenge(2)}}
            cog = _cog(honeypot, directory, _maps(pending=pending))
            failed = await honeypot.joinwatch_state.cutover_live_state(cog)
            self.assertEqual(failed, {100})
            self.assertEqual(cog._case_store.counts(100), {
                "verified": 0, "pending_role": 0, "pending_assignment": 0,
            })
            self.assertEqual(
                cog.config.guilds[100]["joinwatch_pending_roles"]["010"]["incident_id"],
                "secret-incident",
            )
            self.assertEqual(cog.failures[0][1], "joinwatch_live_cutover")
            self.assertNotIn("secret-incident", cog.failures[0][2])
            self.assertNotIn("010", cog.failures[0][2])

    async def test_empty_config_does_not_replace_sqlite_rows(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            cog = _cog(honeypot, directory, _maps())
            entry = _entry()
            cog._case_store.upsert(100, 20, "pending_role", entry)
            self.assertTrue(cog._case_store.import_from_config(100, {
                "verified": {}, "pending_role": {}, "pending_assignment": {},
            }))
            self.assertEqual(cog._case_store.get(100, 20, "pending_role"), entry)
            self.assertTrue(await honeypot.joinwatch_state.cutover_guild(cog, 100))
            self.assertEqual(cog._case_store.get(100, 20, "pending_role"), entry)

    async def test_clear_failure_keeps_the_imported_copy_and_retries_clear(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            entry = _entry()
            cog = _cog(honeypot, directory, _maps(pending={"20": entry}))
            cog.config.fail_clear = True
            failed = await honeypot.joinwatch_state.cutover_live_state(cog)
            self.assertEqual(failed, {100})
            self.assertEqual(cog._case_store.get(100, 20, "pending_role"), entry)
            self.assertEqual(cog.config.guilds[100]["joinwatch_pending_roles"]["20"], entry)
            self.assertIn("Config was not cleared", cog.failures[0][2])
            self.assertNotIn("secret", cog.failures[0][2])
            cog.config.fail_clear = False
            self.assertTrue(await honeypot.joinwatch_state.cutover_guild(cog, 100))
            self.assertEqual(cog.config.guilds[100]["joinwatch_pending_roles"], {})
            self.assertEqual(cog._case_store.get(100, 20, "pending_role"), entry)

    async def test_stale_incident_does_not_overwrite(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            entry = _entry()
            cog = _cog(honeypot, directory, _maps())
            cog._case_store.upsert(100, 20, "pending_role", entry)
            guild = SimpleNamespace(id=100)
            stale = copy.deepcopy(entry)
            stale["stage"] = 0
            stale["incident_id"] = "other"
            written = await honeypot.joinwatch_state.write_row(
                cog, guild, 20, "pending_role", stale,
                expected_incident_id="other", compare=True,
            )
            missing = await honeypot.joinwatch_state.write_row(
                cog, guild, 99, "pending_role", entry,
                expected_incident_id="incident", compare=True,
            )
            self.assertFalse(written)
            self.assertFalse(missing)
            self.assertEqual(cog._case_store.get(100, 20, "pending_role"), entry)
            self.assertIsNone(cog._case_store.get(100, 99, "pending_role"))

    async def test_release_pending_matches_after_restart_without_a_new_challenge(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            entry = _entry(completion_outcome="passed")
            active = _entry(
                incident_id="open", verification_state="active", release_pending=False
            )
            cog = _cog(honeypot, directory, _maps(pending={"20": entry, "21": active}))
            role = SimpleNamespace(id=51)
            members = {}
            guild = SimpleNamespace(
                id=100,
                get_role=lambda value: role if value == 51 else None,
                get_member=members.get,
            )
            for user_id in (20, 21):
                member = SimpleNamespace(
                    id=user_id,
                    guild=guild,
                    roles=[role],
                    bot=False,
                    display_name="Member",
                    display_avatar=None,
                    mention=f"<@{user_id}>",
                    created_at=datetime.now(timezone.utc),
                )
                member.remove_roles = mock.AsyncMock(
                    side_effect=lambda role, member=member, **_kwargs: member.roles.remove(role)
                )
                members[user_id] = member
            cog.bot.guilds = [guild]
            self.assertTrue(await honeypot.joinwatch_state.cutover_guild(cog, 100))
            self.assertEqual(cog._case_store.get(100, 20, "pending_role"), entry)
            self.assertEqual(cog._case_store.get(100, 21, "pending_role"), active)
            self.assertEqual(cog.config.guilds[100]["joinwatch_pending_roles"], {})
            module = importlib.import_module(f"{honeypot.__package__}.joinwatch_verification")
            owner = module.JoinwatchVerification(cog)
            try:
                with mock.patch.object(module, "generate_challenge", side_effect=AssertionError("new challenge")):
                    await owner.restore()
                self.assertIsNone(cog._case_store.get(100, 20, "pending_role"))
                self.assertEqual(
                    cog._case_store.get(100, 20, "verified")["incident_id"], "incident"
                )
                members[20].remove_roles.assert_awaited()
                requeued = cog._case_store.get(100, 21, "pending_role")
                self.assertEqual(requeued["challenge"], active["challenge"])
                self.assertEqual(requeued["stage"], 1)
            finally:
                await owner.close()

    async def test_reload_does_not_recopy_live_rows(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            bot = _Bot()
            cog = honeypot.Honeypot(bot, _operational_support())
            entry = _entry()
            await cog.config.guild_from_id(100).set_raw(
                "joinwatch_pending_roles", value={"20": copy.deepcopy(entry)}
            )
            loaded = []

            async def load(target):
                target._init_imagescan_store = _async_noop
                target._run_detection_reconciliation = _async_noop
                target._restore_detection_case_views = _async_noop
                await target.cog_load()
                loaded.append(target)
                await target._joinwatch_restore_task

            try:
                await load(cog)
                self.assertEqual(cog._case_store.get(100, 20, "pending_role"), entry)
                self.assertNotIn("joinwatch_pending_roles", cog.config._guilds[100])
                advanced = copy.deepcopy(entry)
                advanced["stage"] = 2
                cog._case_store.upsert(100, 20, "pending_role", advanced)
                await cog.config.guild_from_id(100).set_raw(
                    "joinwatch_pending_roles", value={"20": copy.deepcopy(entry)}
                )
                await cog.cog_unload()
                loaded.remove(cog)
                reloaded = honeypot.Honeypot(bot, _operational_support())
                reloaded.config = cog.config
                await load(reloaded)
                self.assertEqual(reloaded._case_store.get(100, 20, "pending_role")["stage"], 2)
                self.assertNotIn("joinwatch_pending_roles", cog.config._guilds[100])
            finally:
                for target in loaded:
                    await target.cog_unload()

    async def test_cog_load_preserves_legacy_joinwatch_keys_when_import_fails_while_pruning_other_unknowns(
        self,
    ):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            bot = _Bot()
            cog = honeypot.Honeypot(bot, _operational_support())
            entry = _entry()
            await cog.config.guild_from_id(100).set_raw(
                "joinwatch_pending_roles", value={"20": copy.deepcopy(entry)}
            )
            await cog.config.guild_from_id(100).set_raw(
                "obsolete_setting", value="drop-me"
            )
            cog._init_imagescan_store = _async_noop
            cog._run_detection_reconciliation = _async_noop
            cog._restore_detection_case_views = _async_noop
            with mock.patch.object(
                cog._case_store,
                "import_from_config",
                side_effect=RuntimeError("sqlite write failed"),
            ):
                await cog.cog_load()
                try:
                    await cog._joinwatch_restore_task
                    self.assertIn("joinwatch_pending_roles", cog.config._guilds[100])
                    self.assertEqual(
                        cog.config._guilds[100]["joinwatch_pending_roles"],
                        {"20": entry},
                    )
                    self.assertNotIn("obsolete_setting", cog.config._guilds[100])
                finally:
                    await cog.cog_unload()

    async def test_failed_residual_import_blocks_joinwatch_until_retry_succeeds(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            joinwatch = importlib.import_module(f"{honeypot.__package__}.joinwatch")
            joinwatch_state = importlib.import_module(f"{honeypot.__package__}.joinwatch_state")
            guild = SimpleNamespace(
                id=100,
                unavailable=False,
                get_member=lambda _uid: None,
                get_role=lambda _rid: None,
            )
            bot = _Bot()
            bot.guilds = [guild]
            cog = honeypot.Honeypot(bot, _operational_support())
            entry = _entry()
            await cog.config.guild_from_id(100).set_raw(
                "joinwatch_pending_roles",
                value={"010": copy.deepcopy(entry), "20": copy.deepcopy(entry)},
            )
            cog._init_imagescan_store = _async_noop
            cog._run_detection_reconciliation = _async_noop
            cog._restore_detection_case_views = _async_noop
            await cog.cog_load()
            try:
                await cog._joinwatch_restore_task
                self.assertTrue(joinwatch_state.is_guild_import_blocked(cog, 100))
                self.assertTrue(cog._joinwatch_verification.timers_blocked(guild))
                self.assertFalse(await cog._joinwatch_verification.prepare_timers(guild))
                self.assertIsNone(cog._case_store.get(100, 20, "pending_role"))
                with mock.patch.object(joinwatch, "read_guild_settings") as read_settings:
                    await joinwatch.joinwatch_auto_role_loop(cog)
                read_settings.assert_not_called()

                role = SimpleNamespace(id=51)
                guild.get_role = lambda rid: role if rid == 51 else None
                member = SimpleNamespace(
                    id=20,
                    bot=False,
                    guild=guild,
                    roles=[],
                    add_roles=mock.AsyncMock(),
                )
                await cog.config.guild_from_id(100).set_raw("joinwatch_auto_role_id", value=51)
                test_result = await cog._joinwatch_verification.enroll_test(member, moderator_id=99)
                self.assertEqual(test_result.status, "unavailable")
                member.add_roles.assert_not_awaited()
                start_result = await cog._joinwatch_verification.start(member)
                self.assertEqual(start_result.status, "unavailable")

                await cog.config.guild_from_id(100).set_raw(
                    "joinwatch_pending_roles",
                    value={"20": copy.deepcopy(entry)},
                )
                self.assertTrue(await cog._joinwatch_verification.prepare_timers(guild))
                self.assertFalse(joinwatch_state.is_guild_import_blocked(cog, 100))
                restored = cog._case_store.get(100, 20, "pending_role")
                self.assertIsNotNone(restored)
                self.assertEqual(restored["incident_id"], entry["incident_id"])
                self.assertEqual(restored["role_id"], entry["role_id"])
                self.assertNotIn("joinwatch_pending_roles", cog.config._guilds[100])
            finally:
                await cog.cog_unload()

    async def test_schema_9_upgrade_preserves_sqlite_cutover_guilds_without_resurrection(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            bot = _Bot()
            cog = honeypot.Honeypot(bot, _operational_support())
            cog._case_store.initialize()
            db_path = cog._detection_case_db_path
            cog._case_store.close()
            # Rewind schema 10 back to schema 9 with joinwatch_cutover entries
            with closing(sqlite3.connect(db_path)) as conn, conn:
                conn.execute("DROP TABLE joinwatch_config_imports")
                conn.execute(
                    """CREATE TABLE joinwatch_cutover (
                           guild_id INTEGER PRIMARY KEY,
                           source TEXT NOT NULL
                       )"""
                )
                conn.execute(
                    """CREATE TABLE joinwatch_live_backup (
                           guild_id INTEGER PRIMARY KEY,
                           written_at INTEGER NOT NULL,
                           payload TEXT NOT NULL
                       )"""
                )
                conn.execute(
                    "INSERT INTO joinwatch_cutover (guild_id, source) VALUES (100, 'sqlite'), (200, 'config')"
                )
                conn.execute("PRAGMA user_version = 9")

            entry = _entry()
            await cog.config.guild_from_id(100).set_raw(
                "joinwatch_pending_roles", value={"20": copy.deepcopy(entry)}
            )
            await cog.config.guild_from_id(200).set_raw(
                "joinwatch_pending_roles", value={"20": copy.deepcopy(entry)}
            )
            cog._init_imagescan_store = _async_noop
            cog._run_detection_reconciliation = _async_noop
            cog._restore_detection_case_views = _async_noop
            await cog.cog_load()
            try:
                await cog._joinwatch_restore_task
                # Guild 100 was already cut over to SQLite in schema 9, so residual Config
                # must NOT resurrect its deleted incident; only Config is cleared.
                self.assertTrue(cog._case_store.has_config_import(100))
                self.assertIsNone(cog._case_store.get(100, 20, "pending_role"))
                self.assertNotIn("joinwatch_pending_roles", cog.config._guilds[100])
                # Guild 200 was still on Config in schema 9, so its live row IS imported.
                self.assertTrue(cog._case_store.has_config_import(200))
                self.assertEqual(cog._case_store.get(200, 20, "pending_role"), entry)
                self.assertNotIn("joinwatch_pending_roles", cog.config._guilds[200])
            finally:
                await cog.cog_unload()

    async def test_failed_config_clear_does_not_resurrect_deleted_incident_on_reload(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            joinwatch_state = importlib.import_module(f"{honeypot.__package__}.joinwatch_state")
            bot = _Bot()
            cog = honeypot.Honeypot(bot, _operational_support())
            entry = _entry()
            await cog.config.guild_from_id(100).set_raw(
                "joinwatch_pending_roles", value={"20": copy.deepcopy(entry)}
            )
            cog._init_imagescan_store = _async_noop
            cog._run_detection_reconciliation = _async_noop
            cog._restore_detection_case_views = _async_noop
            with mock.patch.object(
                joinwatch_state,
                "_clear_config_maps",
                side_effect=RuntimeError("config save failed"),
            ):
                await cog.cog_load()
                try:
                    await cog._joinwatch_restore_task
                    self.assertFalse(joinwatch_state.is_guild_import_blocked(cog, 100))
                    self.assertTrue(cog._case_store.has_config_import(100))
                    self.assertEqual(cog._case_store.get(100, 20, "pending_role"), entry)
                    self.assertIn("joinwatch_pending_roles", cog.config._guilds[100])
                    await joinwatch_state.delete_row(cog, SimpleNamespace(id=100), 20, "pending_role")
                    self.assertIsNone(cog._case_store.get(100, 20, "pending_role"))
                finally:
                    await cog.cog_unload()

            reloaded = honeypot.Honeypot(bot, _operational_support())
            reloaded.config = cog.config
            reloaded._init_imagescan_store = _async_noop
            reloaded._run_detection_reconciliation = _async_noop
            reloaded._restore_detection_case_views = _async_noop
            await reloaded.cog_load()
            try:
                await reloaded._joinwatch_restore_task
                self.assertIsNone(reloaded._case_store.get(100, 20, "pending_role"))
                self.assertNotIn("joinwatch_pending_roles", cog.config._guilds[100])
            finally:
                await reloaded.cog_unload()

    async def test_user_data_redaction_and_deletion_scrub_residual_config_before_restart(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            bot = _Bot()
            cog = honeypot.Honeypot(bot, _operational_support())
            cog._case_store.initialize()
            target_entry = _entry()
            target_entry["history"] = {
                "profile": {"username": "SensitiveUser"},
                "activity": {"messages": 3},
            }
            other_entry = _entry()
            other_entry["enrollment_moderator"] = 20
            other_entry["completion_moderator"] = 20
            other_entry["completion_reason"] = "approved by moderator"
            await cog.config.guild_from_id(100).set_raw(
                "joinwatch_pending_roles",
                value={"20": copy.deepcopy(target_entry), "21": copy.deepcopy(other_entry)},
            )
            cog._case_store.upsert(100, 20, "pending_role", copy.deepcopy(target_entry))
            cog._case_store.upsert(100, 21, "pending_role", copy.deepcopy(other_entry))

            await cog._joinwatch_verification.redact_user_context(20)
            residual_after_redact = cog.config._guilds[100]["joinwatch_pending_roles"]["20"]
            self.assertIsNone(residual_after_redact["history"]["profile"])
            self.assertIsNone(residual_after_redact["history"]["activity"])
            sqlite_after_redact = cog._case_store.get(100, 20, "pending_role")
            self.assertIsNone(sqlite_after_redact["history"]["profile"])
            self.assertIsNone(sqlite_after_redact["history"]["activity"])

            await cog._joinwatch_verification.delete_user_data(20)
            residual_after_delete = cog.config._guilds[100]["joinwatch_pending_roles"]
            self.assertNotIn("20", residual_after_delete)
            self.assertIsNone(residual_after_delete["21"]["enrollment_moderator"])
            self.assertIsNone(residual_after_delete["21"]["completion_moderator"])
            self.assertIsNone(residual_after_delete["21"]["completion_reason"])
            self.assertIsNone(cog._case_store.get(100, 20, "pending_role"))

    async def test_test_pass_is_not_stored_as_verified(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime = _runtime(honeypot)
            entry = runtime.raw["joinwatch_pending_roles"]["20"]
            entry.update(test=True, completion_outcome="passed", verification_state="release_pending")
            try:
                result = await runtime.owner._release_locked(runtime.member, entry)
                self.assertEqual(result.status, "complete")
                self.assertEqual(runtime.raw["joinwatch_verified_members"], {})
                self.assertIsNone(runtime.cog._case_store.get(10, 20, "verified"))
            finally:
                await runtime.owner.close()


def _lock_held(cog, guild_id, member_id) -> bool:
    owners = getattr(cog, "_joinwatch_lock_owners", None) or {}
    return (guild_id, member_id) in owners


def _open_delete_window(store, cog, opened, release, held_box):
    real_delete = store.delete
    armed = {"done": False}
    loop = asyncio.get_running_loop()

    def delete(guild_id, user_id, kind, expected_incident_id=None, compare=False):
        result = real_delete(guild_id, user_id, kind, expected_incident_id, compare)
        if int(user_id) == 30 and not armed["done"]:
            armed["done"] = True
            held_box["held"] = _lock_held(cog, int(guild_id), int(user_id))
            loop.call_soon_threadsafe(opened.set)
            if not held_box["held"]:
                release.wait()
        return result

    store.delete = delete


async def _stale_privacy_writer(state, cog, guild, gate, payloads):
    await gate["opened"].wait()
    try:
        if gate["held"]["held"]:
            async with state.member_lock(cog, guild.id, 30):
                current = await state.read_row(cog, guild, 30, "pending_role")
                if current is not None:
                    current["stage"] = 4
                    await state.write_row(cog, guild, 30, "pending_role", current)
            return
        await state.write_row(cog, guild, 30, "pending_role", payloads["member"])
        await state.write_row(cog, guild, 20, "pending_role", payloads["other"])
    finally:
        gate["release"].set()


async def _advance_stage(state, cog, guild):
    async with state.member_lock(cog, guild.id, 20):
        row = await state.read_row(cog, guild, 20, "pending_role")
        row["stage"] = 2
        await state.write_row(cog, guild, 20, "pending_role", row)


class JoinWatchLiveRaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_reschedule_keeps_a_fresher_row_and_skips_a_deleted_one(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            state = honeypot.joinwatch_state
            kept = _entry(applied_at="2026-10-08T15:00:00+00:00", stage=1)
            removed = _entry(
                applied_at="2026-10-08T15:00:00+00:00",
                incident_id="removed",
                stage=1,
            )
            cog = _cog(honeypot, directory, _maps(pending={"20": kept, "21": removed}))
            self.assertTrue(await state.cutover_guild(cog, 100))
            guild = SimpleNamespace(id=100)
            snapshot = asyncio.Event()
            mutated = asyncio.Event()
            original = state.open_maps

            async def open_maps(target, target_guild):
                result = await original(target, target_guild)
                if not snapshot.is_set():
                    snapshot.set()
                    await mutated.wait()
                return result

            async def interfere():
                await snapshot.wait()
                fresh = cog._case_store.get(100, 20, "pending_role")
                fresh["stage"] = 2
                fresh["challenge"] = _challenge(9)
                cog._case_store.upsert(100, 20, "pending_role", fresh)
                cog._case_store.delete(100, 21, "pending_role")
                mutated.set()

            with mock.patch.object(state, "open_maps", open_maps):
                updates = await asyncio.gather(
                    state.reschedule_pending_roles(cog, guild, 60, 30),
                    interfere(),
                )
            saved = cog._case_store.get(100, 20, "pending_role")
            self.assertEqual(saved["stage"], 2)
            self.assertEqual(saved["challenge"], _challenge(9))
            self.assertEqual(saved["applied_at"], "2026-10-08T15:00:00+00:00")
            self.assertEqual(saved["expires_at"], "2026-10-08T15:30:00+00:00")
            self.assertIsNone(cog._case_store.get(100, 21, "pending_role"))
            published = updates[0]
            self.assertEqual([item[0]["incident_id"] for item in published], ["incident"])
            self.assertEqual(published[0][0]["stage"], 2)

    async def test_alert_updates_do_not_overwrite_a_concurrent_stage(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            state = honeypot.joinwatch_state
            entry = _entry(stage=1)
            cog = _cog(honeypot, directory, _maps(pending={"20": entry}))
            self.assertTrue(await state.cutover_guild(cog, 100))
            guild = SimpleNamespace(id=100)
            original = state.read_row

            async def advance(stage, phase):
                await phase["started"].wait()
                try:
                    async with state.member_lock(cog, guild.id, 20):
                        row = await state.read_row(cog, guild, 20, "pending_role")
                        row["stage"] = stage
                        await state.write_row(cog, guild, 20, "pending_role", row)
                finally:
                    phase["release"].set()

            async def run(operation, stage):
                phase = {
                    "arm": True,
                    "paused": False,
                    "started": asyncio.Event(),
                    "release": asyncio.Event(),
                }

                async def read_row(target, target_guild, user_id, kind):
                    row = await original(target, target_guild, user_id, kind)
                    if (
                        phase["arm"]
                        and user_id == 20
                        and row is not None
                        and not phase["paused"]
                    ):
                        phase["paused"] = True
                        phase["started"].set()
                        if not _lock_held(target, target_guild.id, user_id):
                            await phase["release"].wait()
                    return row

                with mock.patch.object(state, "read_row", read_row):
                    await asyncio.gather(operation(), advance(stage, phase))

            await run(
                lambda: state.store_alert_reference(cog, guild, 20, 7, 8),
                2,
            )
            saved = cog._case_store.get(100, 20, "pending_role")
            self.assertEqual(saved["stage"], 2)
            self.assertEqual(saved["alert_channel_id"], 7)
            self.assertEqual(saved["alert_message_id"], 8)
            incident = {"stage": 0}
            await run(
                lambda: state.disable_alert_updates(cog, guild, 20, incident=incident),
                3,
            )
            saved = cog._case_store.get(100, 20, "pending_role")
            self.assertEqual(saved["stage"], 3)
            self.assertTrue(saved["alert_updates_disabled"])
            self.assertEqual(saved["alert_channel_id"], 7)
            self.assertTrue(incident["alert_updates_disabled"])

    async def test_privacy_delete_does_not_restore_a_stale_write(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            state = honeypot.joinwatch_state
            kept = _entry(incident_id="kept", stage=1)
            kept.update(enrollment_moderator=30, completion_moderator=30, completion_reason="noted")
            removed = _entry(incident_id="removed", stage=1)
            cog = _cog(honeypot, directory, _maps(pending={"20": kept, "30": removed}))
            self.assertTrue(await state.cutover_guild(cog, 100))
            guild = SimpleNamespace(id=100)
            cog.bot.guilds = [guild]
            stale_member = copy.deepcopy(removed)
            stale_member["stage"] = 4
            stale_other = copy.deepcopy(kept)
            stale_other["stage"] = 2
            gate = {
                "opened": asyncio.Event(),
                "release": threading.Event(),
                "held": {"held": False},
            }
            _open_delete_window(cog._case_store, cog, gate["opened"], gate["release"], gate["held"])
            module = importlib.import_module(f"{honeypot.__package__}.joinwatch_verification")
            owner = module.JoinwatchVerification(cog)
            try:
                await asyncio.gather(
                    owner.delete_user_data(30),
                    _stale_privacy_writer(
                        state, cog, guild, gate, {"member": stale_member, "other": stale_other}
                    ),
                    _advance_stage(state, cog, guild),
                )
            finally:
                await owner.close()
            store = cog._case_store
            self.assertIsNone(store.get(100, 30, "pending_role"))
            self.assertIsNone(store.get(100, 30, "verified"))
            survivor = store.get(100, 20, "pending_role")
            self.assertEqual(survivor["stage"], 2)
            self.assertIsNone(survivor["enrollment_moderator"])
            self.assertIsNone(survivor["completion_moderator"])
            self.assertIsNone(survivor["completion_reason"])
            self.assertEqual(survivor["incident_id"], "kept")


def _arm_guild_list(config, opened, release):
    original = config.all_guilds
    armed = {"done": False}

    async def all_guilds():
        snapshot = await original()
        if not armed["done"]:
            armed["done"] = True
            opened.set()
            await release.wait()
        return snapshot

    config.all_guilds = all_guilds


def _arm_unloaded_listing(store, loop, started, advanced):
    real_list = store.list_open
    real_history = store.delete_verification_history
    listed = {"done": False}

    def list_open(guild_id):
        rows = real_list(guild_id)
        if int(guild_id) == 200 and not listed["done"]:
            listed["done"] = True
            loop.call_soon_threadsafe(started.set)
            advanced.wait()
        return rows

    def delete_verification_history(*args, **kwargs):
        result = real_history(*args, **kwargs)
        loop.call_soon_threadsafe(started.set)
        return result

    store.list_open = list_open
    store.delete_verification_history = delete_verification_history


async def _write_joined_member(state, cog, guild, opened, release):
    await opened.wait()
    await state.write_row(cog, guild, 21, "pending_role", _entry(incident_id="joined"))
    release.set()


async def _advance_unloaded_stage(state, cog, started, advanced):
    await started.wait()
    guild = SimpleNamespace(id=200)
    async with state.member_lock(cog, 200, 20):
        row = await state.read_row(cog, guild, 20, "pending_role")
        row["stage"] = 2
        await state.write_row(cog, guild, 20, "pending_role", row)
    advanced.set()


class JoinWatchMigrationRaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_cutover_keeps_a_join_written_after_the_guild_list(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            state = honeypot.joinwatch_state
            entry = _entry()
            cog = _cog(honeypot, directory, _maps(pending={"20": entry}))
            guild = SimpleNamespace(id=100)
            opened = asyncio.Event()
            release = asyncio.Event()
            _arm_guild_list(cog.config, opened, release)
            await asyncio.gather(
                state.cutover_live_state(cog),
                _write_joined_member(state, cog, guild, opened, release),
            )
            store = cog._case_store
            self.assertEqual(store.get(100, 20, "pending_role")["incident_id"], "incident")
            joined = store.get(100, 21, "pending_role")
            self.assertIsNotNone(joined)
            self.assertEqual(joined["incident_id"], "joined")
            self.assertEqual(cog.config.guilds[100]["joinwatch_pending_roles"], {})

    async def test_unloaded_guilds_scrub_moderators_from_a_fresh_read(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            state = honeypot.joinwatch_state
            kept = _entry(
                incident_id="kept",
                enrollment_moderator=30,
                completion_moderator=30,
                completion_reason="noted",
            )
            other = _entry(
                incident_id="other",
                enrollment_moderator=30,
                completion_moderator=30,
                completion_reason="noted",
            )
            cog = _cog(honeypot, directory, _maps())
            store = cog._case_store
            store.upsert(200, 30, "pending_role", _entry(incident_id="gone"))
            store.upsert(200, 20, "pending_role", kept)
            store.upsert(300, 40, "pending_role", other)
            store.upsert(400, 30, "verified", {"incident_id": "done"})
            cog.bot.guilds = [SimpleNamespace(id=100)]
            started = asyncio.Event()
            advanced = threading.Event()
            _arm_unloaded_listing(store, asyncio.get_running_loop(), started, advanced)
            module = importlib.import_module(f"{honeypot.__package__}.joinwatch_verification")
            owner = module.JoinwatchVerification(cog)
            try:
                await asyncio.gather(
                    owner.delete_user_data(30),
                    _advance_unloaded_stage(state, cog, started, advanced),
                )
            finally:
                await owner.close()
            self.assertIsNone(store.get(200, 30, "pending_role"))
            self.assertIsNone(store.get(400, 30, "verified"))
            survivor = store.get(200, 20, "pending_role")
            self.assertEqual(survivor["stage"], 2)
            self.assertIsNone(survivor["enrollment_moderator"])
            self.assertIsNone(survivor["completion_moderator"])
            self.assertIsNone(survivor["completion_reason"])
            self.assertEqual(survivor["incident_id"], "kept")
            untouched = store.get(300, 40, "pending_role")
            self.assertIsNone(untouched["enrollment_moderator"])
            self.assertIsNone(untouched["completion_moderator"])
            self.assertIsNone(untouched["completion_reason"])
            self.assertEqual(untouched["stage"], 1)
            self.assertEqual(untouched["incident_id"], "other")


class JoinWatchCutoverAlertTests(unittest.IsolatedAsyncioTestCase):
    async def test_cutover_alert_does_not_block_live_writes(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            state = honeypot.joinwatch_state
            values = _maps()
            values["joinwatch_pending_roles"] = ["broken"]
            cog = _cog(honeypot, directory, values)
            guild = SimpleNamespace(id=100)
            started = asyncio.Event()
            release = asyncio.Event()

            async def record(guild_id, source, summary, **_kwargs):
                cog.failures.append((guild_id, source, summary))
                started.set()
                await release.wait()

            async def write_during_alert():
                await started.wait()
                lock = getattr(cog, "_joinwatch_live_source_lock", None)
                if lock is not None and lock.locked():
                    release.set()
                    return
                await state.write_row(
                    cog, guild, 21, "verified", {"incident_id": "during-alert"}
                )
                release.set()

            cog._record_operational_failure = record
            await asyncio.gather(state.cutover_live_state(cog), write_during_alert())
            self.assertEqual(cog.failures[0][1], "joinwatch_live_cutover")
            self.assertEqual(
                cog._case_store.get(100, 21, "verified")["incident_id"],
                "during-alert",
            )
