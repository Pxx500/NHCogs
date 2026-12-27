import asyncio
import importlib
import importlib.util
import sqlite3
import sys
import tempfile
import threading
import time
import types
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.githubtickets_loader import isolated_githubtickets_modules
from tests.harness import _isolated_honeypot_modules
from tests.test_forum_autopin import FakeConfigRoot, FakeGuild, make_support
from tests.test_nhmoderation_cog import loaded_nhmoderation

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_settings_store_module():
    pkg_name = "_settings_store_test_pkg"
    if pkg_name not in sys.modules:
        pkg = types.ModuleType(pkg_name)
        pkg.__path__ = [str(_REPO_ROOT / "NHCogs")]
        sys.modules[pkg_name] = pkg
    for mod_name in ("storage", "settings_store"):
        full_name = f"{pkg_name}.{mod_name}"
        if full_name not in sys.modules:
            spec = importlib.util.spec_from_file_location(
                full_name, _REPO_ROOT / "NHCogs" / f"{mod_name}.py"
            )
            module = importlib.util.module_from_spec(spec)
            sys.modules[full_name] = module
            spec.loader.exec_module(module)
    return sys.modules[f"{pkg_name}.settings_store"]


_SETTINGS_STORE_MOD = _load_settings_store_module()
GallerySettings = _SETTINGS_STORE_MOD.GallerySettings
SettingsStore = _SETTINGS_STORE_MOD.SettingsStore
resolve_settings_store = _SETTINGS_STORE_MOD.resolve_settings_store


class _FakeLegacyConfig:
    def __init__(self, *, global_data=None, guilds=None) -> None:
        self.global_data = dict(global_data or {})
        self.guilds = {int(gid): dict(payload) for gid, payload in (guilds or {}).items()}
        self.all_calls = 0
        self.all_guilds_calls = 0

    async def all(self):
        self.all_calls += 1
        return dict(self.global_data)

    async def all_guilds(self):
        self.all_guilds_calls += 1
        return {gid: dict(payload) for gid, payload in self.guilds.items()}


class SettingsStoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name)

    async def test_upgrades_schema_v1_gallery_database_without_losing_rows(self) -> None:
        db_path = self.path / "settings.sqlite"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                """CREATE TABLE gallery (
                       guild_id INTEGER PRIMARY KEY,
                       channels TEXT NOT NULL,
                       role_id INTEGER,
                       delay INTEGER NOT NULL CHECK (delay BETWEEN 0 AND 3600)
                   )"""
            )
            conn.execute(
                "INSERT INTO gallery (guild_id, channels, role_id, delay) VALUES (?, ?, ?, ?)",
                (100, "[10, 20]", 55, 30),
            )
            conn.execute("PRAGMA user_version = 1")
            conn.commit()

        store = SettingsStore(self.path)
        await store.initialize()

        galleries = await store.load_galleries()
        self.assertEqual(
            galleries,
            {100: GallerySettings(channels=frozenset({10, 20}), role_id=55, delay=30)},
        )
        with closing(sqlite3.connect(db_path)) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, 6)
        with closing(sqlite3.connect(db_path)) as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        self.assertIn("reaction_presets", tables)

        ns = store.namespace("Demo", guild_defaults={"enabled": False})
        await ns.guild_from_id(100).enabled.set(True)
        self.assertTrue(await ns.guild_from_id(100).enabled())

    async def test_upgrades_schema_v2_without_losing_gallery_or_namespace_rows(self) -> None:
        db_path = self.path / "settings.sqlite"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.executescript(
                """
                CREATE TABLE gallery (
                    guild_id INTEGER PRIMARY KEY,
                    channels TEXT NOT NULL,
                    role_id INTEGER,
                    delay INTEGER NOT NULL CHECK (delay BETWEEN 0 AND 3600)
                );
                CREATE TABLE settings_namespaces (
                    namespace TEXT NOT NULL,
                    scope_id INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    PRIMARY KEY (namespace, scope_id)
                );
                CREATE TABLE settings_migrations (
                    namespace TEXT PRIMARY KEY,
                    migrated_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "INSERT INTO gallery (guild_id, channels, role_id, delay) VALUES (?, ?, ?, ?)",
                (7, "[4]", None, 0),
            )
            conn.execute(
                "INSERT INTO settings_namespaces (namespace, scope_id, payload) VALUES (?, ?, ?)",
                ("Demo", 7, '{"enabled": true}'),
            )
            conn.execute("PRAGMA user_version = 2")
            conn.commit()

        store = SettingsStore(self.path)
        await store.initialize()
        self.assertEqual(
            await store.load_galleries(),
            {7: GallerySettings(channels=frozenset({4}))},
        )
        self.assertEqual(await store.load_reaction_presets(), {})
        demo = store.namespace("Demo", guild_defaults={"enabled": False})
        self.assertTrue(await demo.guild_from_id(7).enabled())
        with closing(sqlite3.connect(db_path)) as conn:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(version, 6)

    async def test_v5_alerts_become_numeric_flags_and_keep_their_own_threshold(self) -> None:
        path = self.path / "settings.sqlite"
        with closing(sqlite3.connect(path)) as conn:
            _SETTINGS_STORE_MOD.apply_migrations(conn, _SETTINGS_STORE_MOD.MIGRATIONS[:5], label="test")
            conn.execute("INSERT INTO reaction_presets VALUES (10, 1, '[20]', '[]', 21, '🚩', 4)")
            conn.executemany("INSERT INTO reaction_alerts VALUES (?, ?)", [(10, 30), (11, 40)])
            conn.commit()
        store = SettingsStore(self.path)
        settings = (await store.load_reaction_presets())[10]
        self.assertEqual(settings, _SETTINGS_STORE_MOD.ReactionPresetSettings(
            True, frozenset({20}), (), 21, "🚩", 4, None, 10,
        ))
        self.assertFalse(await store.claim_reaction_alert(10, 30))
        self.assertTrue(await store.claim_reaction_alert(10, 30, repost=True))
        with closing(sqlite3.connect(path)) as conn:
            self.assertEqual(conn.execute(
                "SELECT guild_id, message_id, alert_type, typeof(alert_type) FROM reaction_alerts ORDER BY 1, 2, 3"
            ).fetchall(), [(10, 30, 0, "integer"), (10, 30, 1, "integer"), (11, 40, 0, "integer")])
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("INSERT INTO reaction_alerts VALUES (10, 30, 2)")

    async def test_pruning_removes_both_alert_types_across_guilds_and_reuses_the_connection(self) -> None:
        store = SettingsStore(self.path)
        store.open()
        self.addCleanup(store.close)
        await store.initialize()
        with store._db.connection() as conn:
            original = conn
        for gid in (10, 11):
            for message_id in (30, 31):
                for repost in (False, True):
                    await store.claim_reaction_alert(gid, message_id, repost=repost)
        await store.prune_reaction_alerts(31)
        await store.prune_reaction_alerts(31)
        for gid in (10, 11):
            for repost in (False, True):
                self.assertFalse(await store.has_reaction_alert(gid, 30, repost=repost))
                self.assertTrue(await store.has_reaction_alert(gid, 31, repost=repost))
        with store._db.connection() as conn:
            self.assertIs(conn, original)

    async def test_retrying_one_reaction_alert_keeps_the_other_type_claimed(self) -> None:
        store = SettingsStore(self.path)
        store.open()
        self.addCleanup(store.close)
        await store.initialize()
        self.assertTrue(await store.claim_reaction_alert(10, 30))
        self.assertTrue(await store.claim_reaction_alert(10, 30, repost=True))
        self.assertFalse(await store.claim_reaction_alert(10, 30, repost=True))
        await store.clear_reaction_alerts(10, 30, repost=True)
        self.assertTrue(await store.has_reaction_alert(10, 30))
        self.assertFalse(await store.has_reaction_alert(10, 30, repost=True))
        self.assertTrue(await store.claim_reaction_alert(10, 30, repost=True))
        await store.clear_reaction_alerts(10, 30)
        self.assertTrue(await store.has_reaction_alert(10, 30, repost=True))
        self.assertTrue(await store.claim_reaction_alert(11, 31, repost=True))
        await store.clear_reaction_alerts(10)
        self.assertFalse(await store.has_reaction_alert(10, 30, repost=True))
        self.assertTrue(await store.has_reaction_alert(11, 31, repost=True))

    async def test_crud_defaults_nested_keys_context_editing_and_persistence(self) -> None:
        store = SettingsStore(self.path)
        ns = store.namespace(
            "Sample",
            global_defaults={"until": 0.0},
            guild_defaults={
                "enabled": False,
                "items": [],
                "nested": {"a": 1, "b": 2},
            },
        )
        guild = SimpleNamespace(id=42)

        self.assertEqual(await ns.until(), 0.0)
        self.assertEqual(await ns.guild(guild).enabled(), False)
        self.assertEqual(await ns.all_guilds(), {})

        await ns.until.set(123.5)
        await ns.guild(guild).enabled.set(True)
        await ns.guild(guild).set_raw("nested", "a", value=9)
        self.assertEqual(await ns.guild(guild).nested(), {"a": 9, "b": 2})
        self.assertEqual(await ns.guild(guild).get_raw("nested", "b"), 2)
        self.assertEqual(await ns.guild(guild).get_raw("missing", default="fallback"), "fallback")

        # Returned copies must not mutate the in-memory cache
        snapshot = await ns.guild(guild).all()
        snapshot["items"].append("leak")
        snapshot["nested"]["a"] = 999
        self.assertEqual(await ns.guild(guild).items(), [])
        self.assertEqual(await ns.guild(guild).nested(), {"a": 9, "b": 2})

        async with ns.guild(guild).items() as items:
            items.append("alpha")
        self.assertEqual(await ns.guild(guild).items(), ["alpha"])

        with self.assertRaises(RuntimeError):
            async with ns.guild(guild).items() as items:
                items.append("rolled_back")
                raise RuntimeError("boom")
        self.assertEqual(await ns.guild(guild).items(), ["alpha"])

        # Reopening from disk preserves everything
        reopened = SettingsStore(self.path)
        reopened_ns = reopened.namespace(
            "Sample",
            global_defaults={"until": 0.0},
            guild_defaults={"enabled": False, "items": [], "nested": {"a": 1, "b": 2}},
        )
        self.assertEqual(await reopened_ns.until(), 123.5)
        self.assertEqual(await reopened_ns.guild(guild).enabled(), True)
        self.assertEqual(await reopened_ns.guild(guild).items(), ["alpha"])
        self.assertEqual(await reopened_ns.guild(guild).nested(), {"a": 9, "b": 2})

        await reopened_ns.guild(guild).clear_raw("nested", "a")
        self.assertEqual(await reopened_ns.guild(guild).nested(), {"a": 1, "b": 2})

        await reopened_ns.guild_from_id(43).enabled.set(True)
        self.assertEqual(set((await reopened_ns.all_guilds()).keys()), {42, 43})
        await reopened_ns.clear_all_guilds()
        self.assertEqual(await reopened_ns.all_guilds(), {})
        self.assertEqual(await reopened_ns.until(), 123.5)

    async def test_migrate_from_red_config_is_lossless_idempotent_and_preserves_existing_rows(
        self,
    ) -> None:
        store = SettingsStore(self.path)
        ns = store.namespace(
            "OperationalSupport",
            global_defaults={"loop_lag_until": 0.0},
            guild_defaults={"error_channel": None, "error_maintainer_id": None},
        )
        other_ns = store.namespace("Other", guild_defaults={"flag": False})
        await other_ns.guild_from_id(10).flag.set(True)

        # Pre-existing SQLite row for guild 10 must win over legacy snapshot
        await ns.guild_from_id(10).error_channel.set(999)

        legacy = _FakeLegacyConfig(
            global_data={"loop_lag_until": 420.0},
            guilds={
                10: {"error_channel": 111, "error_maintainer_id": 222},
                20: {"error_channel": 333, "error_maintainer_id": 444},
            },
        )
        migrated = await ns.migrate_from_red_config(legacy)
        self.assertTrue(migrated)
        self.assertEqual(await ns.loop_lag_until(), 420.0)
        self.assertEqual(await ns.guild_from_id(10).error_channel(), 999)
        self.assertEqual(await ns.guild_from_id(20).error_channel(), 333)
        self.assertEqual(await ns.guild_from_id(20).error_maintainer_id(), 444)
        # Legacy config stays untouched as a rollback snapshot
        self.assertEqual(legacy.guilds[20]["error_channel"], 333)
        # Unrelated namespace untouched
        self.assertTrue(await other_ns.guild_from_id(10).flag())

        # Modify SQLite, then reload store and call migrate again: must NOT re-read or overwrite
        await ns.guild_from_id(20).error_channel.set(555)
        reopened = SettingsStore(self.path)
        reopened_ns = reopened.namespace(
            "OperationalSupport",
            global_defaults={"loop_lag_until": 0.0},
            guild_defaults={"error_channel": None, "error_maintainer_id": None},
        )
        legacy_after = _FakeLegacyConfig(
            global_data={"loop_lag_until": 999.0},
            guilds={20: {"error_channel": 333, "error_maintainer_id": 444}},
        )
        self.assertFalse(await reopened_ns.migrate_from_red_config(legacy_after))
        self.assertEqual(legacy_after.all_calls, 0)
        self.assertEqual(legacy_after.all_guilds_calls, 0)
        self.assertEqual(await reopened_ns.guild_from_id(20).error_channel(), 555)
        self.assertEqual(await reopened_ns.loop_lag_until(), 420.0)

    def test_resolve_settings_store_ignores_non_store_mocks(self) -> None:
        shared = SettingsStore(self.path)
        self.assertIs(resolve_settings_store(SimpleNamespace(settings_store=shared), self.path), shared)
        resolved = resolve_settings_store(mock.Mock(), self.path)
        self.assertIsInstance(resolved, SettingsStore)
        self.assertEqual(resolved.path, self.path / "settings.sqlite")

    async def test_cancelled_write_keeps_cache_in_sync_with_committed_sqlite(self) -> None:
        store = SettingsStore(self.path)
        ns = store.namespace("CancelWrite", guild_defaults={"a": None, "b": None})
        await store.initialize()

        entered = threading.Event()
        release = threading.Event()
        original_write = store._write_scope_sync

        def slow_write(namespace, scope_id, payload, outcome):
            entered.set()
            release.wait(timeout=5)
            original_write(namespace, scope_id, payload, outcome)

        store._write_scope_sync = slow_write  # type: ignore[method-assign]
        task = asyncio.create_task(ns.guild_from_id(10).a.set(111))
        await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task

        # Subsequent write to another key must preserve the committed "a" value
        store._write_scope_sync = original_write  # type: ignore[method-assign]
        await ns.guild_from_id(10).b.set(222)
        self.assertEqual(await ns.guild_from_id(10).a(), 111)
        self.assertEqual(await ns.guild_from_id(10).b(), 222)

        reopened = SettingsStore(self.path)
        reopened_ns = reopened.namespace("CancelWrite", guild_defaults={"a": None, "b": None})
        self.assertEqual(await reopened_ns.guild_from_id(10).a(), 111)
        self.assertEqual(await reopened_ns.guild_from_id(10).b(), 222)

    async def test_cancelled_migration_and_already_migrated_db_hydrate_cache(self) -> None:
        store = SettingsStore(self.path)
        ns = store.namespace("CancelMig", guild_defaults={"x": None})
        await store.initialize()

        entered = threading.Event()
        release = threading.Event()
        original_commit = store._commit_migration_sync

        def slow_commit(namespace, scopes, outcome, merge_existing):
            entered.set()
            release.wait(timeout=5)
            original_commit(namespace, scopes, outcome, merge_existing)

        store._commit_migration_sync = slow_commit  # type: ignore[method-assign]
        legacy = _FakeLegacyConfig(guilds={10: {"x": 42}})
        task = asyncio.create_task(ns.migrate_from_red_config(legacy))
        await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertTrue(store.is_migrated("CancelMig"))
        self.assertEqual(await ns.guild_from_id(10).x(), 42)

        # Second store that initializes before migration commits must hydrate from SQLite
        store2 = SettingsStore(self.path)
        ns2 = store2.namespace("CancelMig", guild_defaults={"x": None})
        store2._initialized = True  # simulate pre-migration empty RAM snapshot
        self.assertFalse(await ns2.migrate_from_red_config(_FakeLegacyConfig()))
        self.assertEqual(await ns2.guild_from_id(10).x(), 42)

    async def test_cache_normalizes_json_keys_for_int_keyed_dicts(self) -> None:
        store = SettingsStore(self.path)
        ns = store.namespace("Norm", guild_defaults={"mapping": {}})
        await ns.guild_from_id(1).set_raw("mapping", value={1: "one", 2: "two"})
        await ns.guild_from_id(1).clear_raw("mapping", 1)
        self.assertEqual(await ns.guild_from_id(1).mapping(), {"2": "two"})
        await ns.guild_from_id(1).set_raw("mapping", 3, value="three")
        self.assertEqual(await ns.guild_from_id(1).mapping(), {"2": "two", "3": "three"})

    async def test_get_raw_fast_path_preserves_sentinels_defaults_and_isolation(self) -> None:
        store = SettingsStore(self.path)
        ns = store.namespace("FastRaw", guild_defaults={"nested": {"a": 1, "b": 2}, "items": []})
        scope = ns.guild_from_id(1)
        sentinel = object()

        self.assertIs(await scope.get_raw("unknown", default=sentinel), sentinel)
        self.assertIs(await scope.get_raw("nested", "missing", default=sentinel), sentinel)
        with self.assertRaises(KeyError):
            await scope.get_raw("unknown")
        with self.assertRaises(KeyError):
            await scope.get_raw("nested", "missing")

        await scope.set_raw("nested", "a", value=9)
        merged = await scope.get_raw("nested")
        self.assertEqual(merged, {"a": 9, "b": 2})
        merged["a"] = 999
        self.assertEqual(await scope.get_raw("nested", "a"), 9)

        # Stored non-mapping overrides dict default cleanly
        await scope.set_raw("nested", value="override")
        self.assertEqual(await scope.get_raw("nested"), "override")
        self.assertIs(await scope.get_raw("nested", "a", default=sentinel), sentinel)


class Stage3ACogMigrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name)

    async def test_operational_support_migrates_legacy_error_config_once_and_persists(self) -> None:
        guild = FakeGuild()
        bot = SimpleNamespace(
            get_channel=guild.channels.get,
            get_guild=lambda gid: guild if gid == guild.id else None,
        )
        future_until = time.time() + 3600.0
        legacy_error = FakeConfigRoot()
        legacy_error.store_for(guild).update(error_channel=500, error_maintainer_id=700)
        legacy_error.register_global(loop_lag_until=future_until)

        support = make_support(bot, FakeConfigRoot(), self.path, error_config=legacy_error)
        await support.cog_load()
        self.assertIsNone(await support.config.error_destination())
        self.assertIsNone(await support.config.error_maintainer_id())
        self.assertEqual(await support.config.guild(guild).error_channel(), 500)
        self.assertEqual(await support.config.guild(guild).error_maintainer_id(), 700)
        self.assertEqual(await support.config.loop_lag_until(), future_until)
        await support.cog_unload()

        # Reopen with an empty legacy config: settings survive from settings.sqlite
        reopened = make_support(bot, FakeConfigRoot(), self.path, error_config=FakeConfigRoot())
        await reopened.cog_load()
        self.assertEqual(await reopened.config.guild(guild).error_channel(), 500)
        self.assertEqual(await reopened.config.guild(guild).error_maintainer_id(), 700)
        self.assertEqual(await reopened.config.loop_lag_until(), future_until)
        await reopened.cog_unload()

        # User deletion clears error_maintainer_id from both SQLite and legacy Red Config copy
        await support.red_delete_data_for_user(requester="user", user_id=700)
        self.assertIsNone(await support.config.guild(guild).error_maintainer_id())
        self.assertIsNone(await legacy_error.guild(guild).error_maintainer_id())

    async def test_nhmoderation_and_message_triggers_share_settings_store_and_migrate_from_red_config(
        self,
    ) -> None:
        with loaded_nhmoderation() as module:
            discord_mod = sys.modules["discord"]
            redbot_core = sys.modules["redbot.core"]
            discord_mod.DiscordException = type("DiscordException", (Exception,), {})
            discord_mod.ui.select = lambda *args, **kwargs: (lambda fn: fn)
            discord_mod.ui.ChannelSelect = object
            discord_mod.ChannelType = SimpleNamespace(text="text", news="news")
            redbot_core.commands.parameter = lambda **kwargs: kwargs.get("default")
            redbot_core.commands.Range = type(
                "Range", (), {"__class_getitem__": classmethod(lambda cls, item: int)}
            )
            NHModeration = module.NHModeration
            IsolatedSettingsStore = importlib.import_module("NHCogs.settings_store").SettingsStore
            MessageTriggers = importlib.import_module("NHCogs.trigger.cog").MessageTriggers
            rules_mod = importlib.import_module("NHCogs.trigger.rules")
            Catalog, Rule = rules_mod.Catalog, rules_mod.Rule

            shared_store = IsolatedSettingsStore(self.path)
            support = SimpleNamespace(
                settings_store=shared_store,
                operational_errors=SimpleNamespace(delete_guild=mock.AsyncMock()),
                handle_command_error=mock.AsyncMock(),
                schedule_error=mock.Mock(),
            )
            bot = SimpleNamespace(user=SimpleNamespace(id=1), guilds=[])

            mod_legacy = FakeConfigRoot()
            mod_legacy.store_for(SimpleNamespace(id=10))["message_filter_groups"] = {
                "spam": {"phrases": ["badword"], "mode": "all", "channels": []}
            }
            seed_catalog = Catalog()
            seed_catalog.save(Rule(name="hi", phrase="hello", response="hey"))
            trig_legacy = FakeConfigRoot()
            trig_legacy.store_for(SimpleNamespace(id=10))["catalog"] = seed_catalog.data()

            with mock.patch.object(redbot_core.Config, "get_conf", return_value=mod_legacy):
                nhmod = NHModeration(bot, support)
            self.assertIs(nhmod._settings_store, shared_store)
            await nhmod._settings_store.initialize()
            await nhmod.config.migrate_from_red_config(nhmod._legacy_config)
            self.assertEqual(
                await nhmod.config.guild_from_id(10).message_filter_groups(),
                {"spam": {"phrases": ["badword"], "mode": "all", "channels": []}},
            )

            with mock.patch.object(redbot_core.Config, "get_conf", return_value=trig_legacy):
                triggers = MessageTriggers(bot, support)
            self.assertIs(triggers._settings_store, shared_store)
            await triggers.cog_load()
            self.assertEqual(triggers.catalogs[10].resolve("hi").response, "hey")
            await triggers.cog_unload()

            # Reload fresh store with empty legacy configs: both namespaces persist
            reopened_support = SimpleNamespace(
                settings_store=IsolatedSettingsStore(self.path),
                operational_errors=SimpleNamespace(delete_guild=mock.AsyncMock()),
                handle_command_error=mock.AsyncMock(),
                schedule_error=mock.Mock(),
            )
            with mock.patch.object(
                redbot_core.Config, "get_conf", return_value=FakeConfigRoot()
            ):
                nhmod_reopened = NHModeration(bot, reopened_support)
                triggers_reopened = MessageTriggers(bot, reopened_support)
            await triggers_reopened.cog_load()
            self.assertEqual(triggers_reopened.catalogs[10].resolve("hi").response, "hey")
            self.assertEqual(
                await nhmod_reopened.config.guild_from_id(10).message_filter_groups(),
                {"spam": {"phrases": ["badword"], "mode": "all", "channels": []}},
            )
            await triggers_reopened.cog_unload()

    async def test_githubtickets_migrates_legacy_settings_once_and_persists(self) -> None:
        with isolated_githubtickets_modules(self.path) as modules:
            IsolatedSettingsStore = importlib.import_module("NHCogs.settings_store").SettingsStore

            shared_store = IsolatedSettingsStore(self.path)
            support = SimpleNamespace(
                settings_store=shared_store,
                report_operational_error=mock.AsyncMock(),
                report_global_error=mock.AsyncMock(),
                handle_command_error=mock.AsyncMock(),
            )
            cog = modules.githubtickets.GitHubTickets(SimpleNamespace(), support)
            self.assertIs(cog._settings_store, shared_store)
            await cog._legacy_config.guild_from_id(42).set_raw("ticket_channel_id", value=100)
            await cog._legacy_config.guild_from_id(42).set_raw("participant_role_ids", value=[200])

            await cog._settings_store.initialize()
            await cog.config.migrate_from_red_config(cog._legacy_config)
            self.assertEqual(await cog.config.guild_from_id(42).ticket_channel_id(), 100)
            self.assertEqual(await cog.config.guild_from_id(42).participant_role_ids(), [200])

            reopened_support = SimpleNamespace(
                settings_store=IsolatedSettingsStore(self.path),
                report_operational_error=mock.AsyncMock(),
                report_global_error=mock.AsyncMock(),
                handle_command_error=mock.AsyncMock(),
            )
            reopened_cog = modules.githubtickets.GitHubTickets(SimpleNamespace(), reopened_support)
            await reopened_cog._settings_store.initialize()
            await reopened_cog.config.migrate_from_red_config(reopened_cog._legacy_config)
            self.assertEqual(await reopened_cog.config.guild_from_id(42).ticket_channel_id(), 100)
            self.assertEqual(await reopened_cog.config.guild_from_id(42).participant_role_ids(), [200])

    async def test_nhmisc_log_and_cog_settings_migrate_once_and_persist(self) -> None:
        guild = FakeGuild()
        bot = SimpleNamespace(
            get_channel=guild.channels.get,
            get_guild=lambda gid: guild if gid == guild.id else None,
            guilds=[],
        )
        legacy_nhmisc = FakeConfigRoot()
        legacy_nhmisc.store_for(guild).update(
            moderation_log_channel=42,
            alert_channel=43,
            bot_proxy_channel=44,
            bot_proxy_enabled=False,
            vcjumping_visit_count=7,
            forum_autopin_channel_ids=[101, 102],
        )

        support = make_support(bot, legacy_nhmisc, self.path, error_config=FakeConfigRoot())
        await support.cog_load()
        support.log_config.register_guild(
            bot_proxy_channel=None,
            bot_proxy_enabled=True,
            vcjumping_visit_count=4,
            forum_autopin_channel_ids=[],
        )
        self.assertEqual(await support.log_config.guild(guild).moderation_log_channel(), 42)
        self.assertEqual(await support.log_config.guild(guild).alert_channel(), 43)
        self.assertEqual(await support.log_config.guild(guild).bot_proxy_channel(), 44)
        self.assertIs(await support.log_config.guild(guild).bot_proxy_enabled(), False)
        self.assertEqual(await support.log_config.guild(guild).vcjumping_visit_count(), 7)
        self.assertEqual(await support.log_config.guild(guild).forum_autopin_channel_ids(), [101, 102])
        await support.cog_unload()

        # Reopen with an empty legacy NHMisc config: all settings survive from settings.sqlite
        reopened = make_support(bot, FakeConfigRoot(), self.path, error_config=FakeConfigRoot())
        await reopened.cog_load()
        reopened.log_config.register_guild(
            bot_proxy_channel=None,
            bot_proxy_enabled=True,
            vcjumping_visit_count=4,
            forum_autopin_channel_ids=[],
        )
        self.assertEqual(await reopened.log_config.guild(guild).moderation_log_channel(), 42)
        self.assertEqual(await reopened.log_config.guild(guild).bot_proxy_channel(), 44)
        self.assertIs(await reopened.log_config.guild(guild).bot_proxy_enabled(), False)
        self.assertEqual(await reopened.log_config.guild(guild).vcjumping_visit_count(), 7)
        self.assertEqual(
            await reopened.log_config.guild(guild).forum_autopin_channel_ids(), [101, 102]
        )
        await reopened.cog_unload()

    async def test_honeypot_migrates_legacy_settings_prunes_unknown_keys_and_persists(self) -> None:
        with _isolated_honeypot_modules(self.path) as honeypot_mod:
            redbot_core = sys.modules["redbot.core"]
            IsolatedSettingsStore = importlib.import_module("NHCogs.settings_store").SettingsStore

            shared_store = IsolatedSettingsStore(self.path)
            support = SimpleNamespace(
                settings_store=shared_store,
                operational_errors=SimpleNamespace(delete_guild=mock.AsyncMock()),
                handle_command_error=mock.AsyncMock(),
                report_operational_error=mock.AsyncMock(),
                report_global_error=mock.AsyncMock(),
                schedule_error=mock.Mock(),
            )
            bot = SimpleNamespace(user=SimpleNamespace(id=1), guilds=[])

            legacy_hp = FakeConfigRoot()
            legacy_hp.store_for(SimpleNamespace(id=10)).update(
                enabled=True,
                honeypot_channels=[400, 401],
                stats={"detections": 12},
                manual_punishment_roles={"500": {"role_id": 600}},
                retired_firstpost_flag=True,
            )

            with mock.patch.object(redbot_core.Config, "get_conf", return_value=legacy_hp):
                cog = honeypot_mod.Honeypot(bot, support)
            self.assertIs(cog._settings_store, shared_store)
            await cog._settings_store.initialize()
            await cog.config.migrate_from_red_config(cog._legacy_config)
            await cog._prune_unknown_guild_config()

            self.assertIs(await cog.config.guild_from_id(10).enabled(), True)
            self.assertEqual(await cog.config.guild_from_id(10).honeypot_channels(), [400, 401])
            stats = await cog.config.guild_from_id(10).stats()
            self.assertEqual(stats["detections"], 12)
            self.assertEqual(stats["banned"], 0)
            self.assertEqual(
                await cog.config.guild_from_id(10).manual_punishment_roles(),
                {"500": {"role_id": 600}},
            )
            self.assertNotIn("retired_firstpost_flag", await cog.config.guild_from_id(10).all())
            # Legacy Red Config stays untouched as a rollback snapshot
            self.assertTrue(legacy_hp.stores[10]["retired_firstpost_flag"])

            # Mutate nested stats via async with and verify persistence after reload
            async with cog.config.guild_from_id(10).stats() as live_stats:
                live_stats["detections"] += 3

            reopened_support = SimpleNamespace(
                settings_store=IsolatedSettingsStore(self.path),
                operational_errors=SimpleNamespace(delete_guild=mock.AsyncMock()),
                handle_command_error=mock.AsyncMock(),
                report_operational_error=mock.AsyncMock(),
                report_global_error=mock.AsyncMock(),
                schedule_error=mock.Mock(),
            )
            with mock.patch.object(
                redbot_core.Config, "get_conf", return_value=FakeConfigRoot()
            ):
                reopened = honeypot_mod.Honeypot(bot, reopened_support)
            await reopened._settings_store.initialize()
            await reopened.config.migrate_from_red_config(reopened._legacy_config)
            self.assertIs(await reopened.config.guild_from_id(10).enabled(), True)
            self.assertEqual(await reopened.config.guild_from_id(10).honeypot_channels(), [400, 401])
            self.assertEqual((await reopened.config.guild_from_id(10).stats())["detections"], 15)
