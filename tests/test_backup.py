import hashlib
import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.test_forum_autopin import (
    FakeConfigRoot,
    FakeGuild,
    FakeTextChannel,
    UserFeedbackCheckFailure,
    make_support,
)

BACKUP_PATH = Path(__file__).parents[1] / "NHCogs" / "backup.py"


def _load_backup_module():
    spec = importlib.util.spec_from_file_location("test_nhcogs_backup_subject", BACKUP_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


backup = _load_backup_module()


class _FakeGuildScope:
    def __init__(self, guilds: dict[int, dict], guild_id: int) -> None:
        self._guilds = guilds
        self._guild_id = guild_id

    async def set_raw(self, key: str, *, value) -> None:
        self._guilds.setdefault(self._guild_id, {})[key] = value

    async def clear(self) -> None:
        self._guilds.pop(self._guild_id, None)


class _FakeConfig:
    def __init__(self, *, global_data: dict | None = None, guilds: dict[int, dict] | None = None):
        self.global_data = dict(global_data or {})
        self.guilds: dict[int, dict] = {int(gid): dict(vals) for gid, vals in (guilds or {}).items()}

    async def all(self) -> dict:
        return dict(self.global_data)

    async def all_guilds(self) -> dict[int, dict]:
        return {gid: dict(vals) for gid, vals in self.guilds.items()}

    def guild_from_id(self, guild_id: int) -> _FakeGuildScope:
        return _FakeGuildScope(self.guilds, int(guild_id))

    async def clear_all_guilds(self) -> None:
        self.guilds.clear()

    async def clear_all_globals(self) -> None:
        self.global_data.clear()

    async def set_raw(self, key: str, *, value) -> None:
        self.global_data[key] = value


class BackupCoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.data_root = self.root / "data"
        self.backups_dir = self.data_root / "NHCogs" / "backups"
        self.configs: dict[str, _FakeConfig] = {
            spec.cog: _FakeConfig() for spec in backup.CONFIG_NAMESPACES
        }

    def _data_dir(self, cog_name: str) -> Path:
        return self.data_root / cog_name

    def _config_for(self, cog_name: str, _identifier: int) -> _FakeConfig:
        return self.configs[cog_name]

    def _seed_sqlite(self, cog_name: str, filename: str, rows: list[tuple[int, str]], *, wal: bool = False) -> Path:
        path = self._data_dir(cog_name) / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as conn:
            if wal:
                conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY, label TEXT)")
            conn.execute("DELETE FROM items")
            conn.executemany("INSERT INTO items (id, label) VALUES (?, ?)", rows)
            conn.commit()
        return path

    def _read_sqlite(self, cog_name: str, filename: str) -> list[tuple[int, str]]:
        path = self._data_dir(cog_name) / filename
        with closing(sqlite3.connect(path)) as conn:
            return list(conn.execute("SELECT id, label FROM items ORDER BY id").fetchall())

    async def test_create_list_inspect_and_restore_round_trip_with_wal_and_configs(self):
        self._seed_sqlite("NHCogs", "settings.sqlite", [(1, "gallery-a")], wal=True)
        self._seed_sqlite("NHMisc", "operational_errors.sqlite", [(1, "err-a")])
        self._seed_sqlite("Honeypot", "detection_cases.sqlite", [(1, "case-a")], wal=True)
        # Image folders on disk must never enter the SQLite + Config backup archive.
        images = self._data_dir("Honeypot") / "imagescan_files"
        images.mkdir(parents=True, exist_ok=True)
        (images / "ref.png").write_bytes(b"png-bytes")

        self.configs["OperationalSupport"].global_data = {"loop_lag_until": 12345}
        self.configs["OperationalSupport"].guilds = {100: {"error_channel": 55, "error_maintainer_id": 77}}
        self.configs["Honeypot"].guilds = {100: {"enabled": True, "dry_run": False}}

        created = await backup.create_backup(
            self._data_dir,
            self._config_for,
            self.backups_dir,
            now=datetime(2026, 12, 3, 14, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(created.backup_id, "20261203-140000")
        self.assertEqual(created.database_count, 3)
        self.assertEqual(created.config_count, len(backup.CONFIG_NAMESPACES))
        with zipfile.ZipFile(created.archive_path, "r") as archive:
            names = set(archive.namelist())
            self.assertIn("manifest.json", names)
            self.assertIn("sqlite/NHCogs/settings.sqlite", names)
            self.assertIn("sqlite/Honeypot/detection_cases.sqlite", names)
            self.assertIn("config/OperationalSupport.json", names)
            self.assertFalse(any("imagescan_files" in name for name in names))

        listed = await backup.list_backups(self.backups_dir)
        self.assertEqual([item.backup_id for item in listed], ["20261203-140000"])

        # Mutate both SQLite databases and Red Config after taking the backup.
        self._seed_sqlite("NHCogs", "settings.sqlite", [(1, "mutated"), (2, "extra")], wal=True)
        self._seed_sqlite("NHMisc", "operational_errors.sqlite", [(9, "new-err")])
        self._seed_sqlite("Honeypot", "detection_cases.sqlite", [(1, "mutated-case")], wal=True)
        self.configs["OperationalSupport"].global_data = {"loop_lag_until": 99999}
        self.configs["OperationalSupport"].guilds = {100: {"error_channel": 999}, 200: {"error_channel": 888}}
        self.configs["Honeypot"].guilds = {100: {"enabled": False}}

        events: list[str] = []

        async def unload():
            events.append("unload")

        async def load():
            events.append("load")

        restored = await backup.restore_backup(
            self.backups_dir,
            created.backup_id,
            self._data_dir,
            self._config_for,
            unload_subcogs=unload,
            load_subcogs=load,
            now=datetime(2026, 12, 3, 14, 5, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(events, ["unload", "load"])
        self.assertEqual(restored.pre_restore_backup_id, "pre-restore-20261203-140500")
        self.assertEqual(self._read_sqlite("NHCogs", "settings.sqlite"), [(1, "gallery-a")])
        self.assertEqual(self._read_sqlite("NHMisc", "operational_errors.sqlite"), [(1, "err-a")])
        self.assertEqual(self._read_sqlite("Honeypot", "detection_cases.sqlite"), [(1, "case-a")])
        self.assertEqual(self.configs["OperationalSupport"].global_data, {"loop_lag_until": 12345})
        self.assertEqual(
            self.configs["OperationalSupport"].guilds,
            {100: {"error_channel": 55, "error_maintainer_id": 77}},
        )
        self.assertEqual(self.configs["Honeypot"].guilds, {100: {"enabled": True, "dry_run": False}})

        # Restoring the automatic pre-restore safety snapshot reverts back to mutated state.
        await backup.restore_backup(
            self.backups_dir,
            restored.pre_restore_backup_id,
            self._data_dir,
            self._config_for,
            unload_subcogs=unload,
            load_subcogs=load,
            now=datetime(2026, 12, 3, 14, 6, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            self._read_sqlite("NHCogs", "settings.sqlite"), [(1, "mutated"), (2, "extra")]
        )
        self.assertEqual(self.configs["Honeypot"].guilds, {100: {"enabled": False}})

    async def test_retention_keeps_newest_manual_backups_separately_from_pre_restore(self):
        self._seed_sqlite("NHCogs", "settings.sqlite", [(1, "v1")])
        base = datetime(2026, 12, 3, 14, 0, 0, tzinfo=timezone.utc)
        for index in range(3):
            await backup.create_backup(
                self._data_dir,
                self._config_for,
                self.backups_dir,
                retain=2,
                now=base + timedelta(minutes=index),
            )
        await backup.create_backup(
            self._data_dir,
            self._config_for,
            self.backups_dir,
            prefix=backup.PRE_RESTORE_PREFIX,
            retain=2,
            now=base + timedelta(minutes=5),
        )
        listed = await backup.list_backups(self.backups_dir)
        manual_ids = [item.backup_id for item in listed if item.kind == "manual"]
        pre_ids = [item.backup_id for item in listed if item.kind == "pre-restore"]
        self.assertEqual(manual_ids, ["20261203-140200", "20261203-140100"])
        self.assertEqual(pre_ids, ["pre-restore-20261203-140500"])

    async def test_validation_rejects_traversal_tampered_checksum_and_corrupt_sqlite(self):
        self._seed_sqlite("NHCogs", "settings.sqlite", [(1, "ok")])
        created = await backup.create_backup(
            self._data_dir,
            self._config_for,
            self.backups_dir,
            now=datetime(2026, 12, 3, 14, 0, 0, tzinfo=timezone.utc),
        )
        for bad_id in ("../secret", "a/b", "bad..id", ""):
            with self.assertRaises(backup.BackupValidationError):
                await backup.inspect_backup(self.backups_dir, bad_id)
        with self.assertRaises(backup.BackupNotFoundError):
            await backup.inspect_backup(self.backups_dir, "20990101-000000")

        # Tamper with SQLite file inside archive without updating manifest checksum.
        tampered_path = self.backups_dir / "tampered.zip"
        with zipfile.ZipFile(created.archive_path, "r") as src, zipfile.ZipFile(
            tampered_path, "w"
        ) as dst:
            for name in src.namelist():
                data = src.read(name)
                if name == "sqlite/NHCogs/settings.sqlite":
                    data = b"not a sqlite file"
                dst.writestr(name, data)
        with self.assertRaisesRegex(backup.BackupValidationError, "Checksum mismatch"):
            await backup.inspect_backup(self.backups_dir, "tampered")

        # Update manifest checksum to match corrupt bytes -> fails SQLite integrity check.
        corrupt_path = self.backups_dir / "corrupt-sqlite.zip"
        with zipfile.ZipFile(created.archive_path, "r") as src, zipfile.ZipFile(
            corrupt_path, "w"
        ) as dst:
            manifest = json.loads(src.read("manifest.json").decode("utf-8"))
            bad_bytes = b"not a sqlite file"

            for entry in manifest["databases"]:
                if entry["filename"] == "settings.sqlite":
                    entry["sha256"] = hashlib.sha256(bad_bytes).hexdigest()
            dst.writestr("manifest.json", json.dumps(manifest).encode("utf-8"))
            for name in src.namelist():
                if name == "manifest.json":
                    continue
                dst.writestr(
                    name,
                    bad_bytes if name == "sqlite/NHCogs/settings.sqlite" else src.read(name),
                )
        with self.assertRaisesRegex(backup.BackupValidationError, "unreadable|integrity"):
            await backup.inspect_backup(self.backups_dir, "corrupt-sqlite")


class OperationalSupportBackupCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name)
        self.guild = FakeGuild()
        self.guild.filesize_limit = 8 * 1024 * 1024
        self.private_channel = FakeTextChannel(channel_id=10, public=False)
        self.private_channel.permissions_for = lambda role: SimpleNamespace(
            view_channel=role is not self.guild.default_role,
            send_messages=True,
            attach_files=True,
        )
        self.public_channel = FakeTextChannel(channel_id=11, public=True)
        self.public_channel.permissions_for = lambda _role: SimpleNamespace(
            view_channel=True,
            send_messages=True,
            attach_files=True,
        )
        self.guild.channels[self.private_channel.id] = self.private_channel
        self.guild.channels[self.public_channel.id] = self.public_channel
        self.bot = SimpleNamespace(
            get_channel=self.guild.channels.get,
            get_guild=lambda guild_id: self.guild if guild_id == self.guild.id else None,
            is_owner=mock.AsyncMock(return_value=False),
        )
        self.config = FakeConfigRoot()
        self.error_config = FakeConfigRoot()
        self.support = make_support(self.bot, self.config, self.path, error_config=self.error_config)
        self.support_module = sys.modules[self.support.__class__.__module__]

    def _ctx(self, *, author_id: int, channel=None):
        return SimpleNamespace(
            guild=self.guild,
            channel=channel or self.private_channel,
            author=SimpleNamespace(id=author_id),
            clean_prefix="!",
            send=mock.AsyncMock(),
        )

    async def test_access_allows_owner_or_configured_maintainer_and_rejects_others(self):
        self.error_config.store_for(self.guild)["error_maintainer_id"] = 777
        # Stranger rejected
        with self.assertRaisesRegex(UserFeedbackCheckFailure, "bot owner or the configured error maintainer"):
            await self.support.backup_list.callback(self.support, self._ctx(author_id=999))
        # Public channel rejected for maintainer
        with self.assertRaisesRegex(UserFeedbackCheckFailure, "private moderator channel"):
            await self.support.backup_list.callback(
                self.support, self._ctx(author_id=777, channel=self.public_channel)
            )
        # Maintainer allowed in private channel
        with mock.patch.object(self.support_module, "cog_data_path", side_effect=lambda raw_name: self.path / raw_name):
            ctx = self._ctx(author_id=777)
            await self.support.backup_list.callback(self.support, ctx)
            self.assertIn("No NHCogs backups", ctx.send.await_args.args[0])
        # Owner allowed even when not error_maintainer_id
        self.bot.is_owner = mock.AsyncMock(return_value=True)
        with mock.patch.object(self.support_module, "cog_data_path", side_effect=lambda raw_name: self.path / raw_name):
            ctx = self._ctx(author_id=1)
            await self.support.backup_list.callback(self.support, ctx)
            self.assertIn("No NHCogs backups", ctx.send.await_args.args[0])

    async def test_create_upload_size_guard_and_confirmed_restore(self):
        self.error_config.store_for(self.guild)["error_maintainer_id"] = 777
        fake_configs = {
            spec.cog: _FakeConfig(guilds={100: {"flag": True}})
            for spec in self.support_module.backup.CONFIG_NAMESPACES
        }
        settings_db = self.path / "NHCogs" / "settings.sqlite"
        settings_db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(settings_db)) as conn:
            conn.execute("CREATE TABLE demo (id INTEGER PRIMARY KEY, val TEXT)")
            conn.execute("INSERT INTO demo VALUES (1, 'before')")
            conn.commit()

        unload_mock = mock.AsyncMock()
        load_mock = mock.AsyncMock()
        with (
            mock.patch.object(
                self.support_module.discord,
                "File",
                side_effect=lambda fp, *, filename: SimpleNamespace(fp=fp, filename=filename),
            ),
            mock.patch.object(self.support_module, "cog_data_path", side_effect=lambda raw_name: self.path / raw_name),
            mock.patch.object(
                self.support,
                "_resolve_backup_config",
                side_effect=lambda cog_name, _ident: fake_configs[cog_name],
            ),
            mock.patch.object(self.support, "_unload_suite_subcogs", unload_mock),
            mock.patch.object(self.support, "_load_suite_subcogs", load_mock),
            mock.patch.object(self.support_module.loop_lag, "resume", mock.AsyncMock()),
        ):
            # Create attaches ZIP when under guild filesize limit
            create_ctx = self._ctx(author_id=777)
            await self.support.backup_create.callback(self.support, create_ctx)
            self.assertIsNotNone(create_ctx.send.await_args.kwargs.get("file"))

            backups = await self.support_module.backup.list_backups(self.path / "NHCogs" / "backups")
            self.assertEqual(len(backups), 1)
            backup_id = backups[0].backup_id

            # Oversized backup skips Discord upload cleanly while remaining saved on disk
            self.guild.filesize_limit = 1
            dl_ctx = self._ctx(author_id=777)
            await self.support.backup_download.callback(self.support, dl_ctx, backup_id)
            self.assertIsNone(dl_ctx.send.await_args.kwargs.get("file"))
            self.assertIn("exceeds this server's", dl_ctx.send.await_args.args[0])

            # Mutate SQLite before restore
            with closing(sqlite3.connect(settings_db)) as conn:
                conn.execute("UPDATE demo SET val = 'after' WHERE id = 1")
                conn.commit()

            # Restore without confirm only previews
            preview_ctx = self._ctx(author_id=777)
            await self.support.backup_restore.callback(self.support, preview_ctx, backup_id, None)
            self.assertIn(f"!nhcogs backup restore {backup_id} confirm", preview_ctx.send.await_args.args[0])
            unload_mock.assert_not_awaited()

            # Restore with confirm unloads, restores, and reloads
            confirm_ctx = self._ctx(author_id=777)
            await self.support.backup_restore.callback(self.support, confirm_ctx, backup_id, "confirm")
            unload_mock.assert_awaited_once()
            load_mock.assert_awaited_once()
            self.assertIn("pre-restore-", confirm_ctx.send.await_args.args[0])

        with closing(sqlite3.connect(settings_db)) as conn:
            self.assertEqual(conn.execute("SELECT val FROM demo WHERE id = 1").fetchone()[0], "before")


if __name__ == "__main__":
    unittest.main()
