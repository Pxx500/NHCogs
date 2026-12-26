"""Detection diagnostics: the doctor report, the review dump and the
imagescan sample bookkeeping they read.
"""

import asyncio
import base64
import io
import json
import shutil
import sqlite3
import unittest
import zipfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, get_ident
from types import SimpleNamespace
from unittest import mock

from tests.detection_case_fixtures import capture_attachment
from tests.harness import _Bot, _isolated_honeypot_modules, _operational_support, moderator_context
from tests.test_chatchart import load_nhmisc_module


class DetectionDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _seed_imagescan_export_guild(cog, connection, guild_id, marker):
        sample_file = cog._imagescan_files_path / str(guild_id) / "sample.png"
        sample_file.parent.mkdir(parents=True)
        sample_file.write_bytes(marker.encode())
        connection.execute(
            """INSERT INTO imagescan_samples (
                sample_id, guild_id, decision, sha256, phash, dhash, ahash,
                file_path, created_at, moderator_id
            ) VALUES (?, ?, 'true_positive', ?, '1', '2', '3', ?, 100, ?)""",
            (marker, str(guild_id), marker, str(sample_file), f"moderator-{marker}"),
        )
        connection.execute(
            """INSERT INTO imagescan_events (
                event_id, guild_id, user_id, channel_id, message_id, message_jump_url,
                created_at, image_count, content, moderator_id
            ) VALUES (?, ?, ?, '30', ?, 'url', 100, 1, ?, ?)""",
            (marker, str(guild_id), f"user-{marker}", marker, marker, f"moderator-{marker}"),
        )
        connection.execute(
            """INSERT INTO imagescan_files (
                event_id, file_index, filename, path, size, sha256
            ) VALUES (?, 0, 'sample.png', ?, 10, ?)""",
            (marker, str(sample_file), marker),
        )
        connection.execute(
            "INSERT INTO imagescan_model_state (guild_id) VALUES (?)", (str(guild_id),)
        )
        connection.execute(
            "INSERT INTO imagescan_profile (guild_id) VALUES (?)", (str(guild_id),)
        )

    async def test_imagescan_dump_checks_privacy_before_export_and_each_upload(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            export = mock.AsyncMock()
            ctx = moderator_context(
                guild=SimpleNamespace(id=10, default_role=object()),
                channel=SimpleNamespace(permissions_for=lambda _: SimpleNamespace(view_channel=True)),
                send=mock.AsyncMock(),
            )
            callback = honeypot.Honeypot.imagescan_dump.callback
            with mock.patch.object(honeypot.imagescan, "_imagescan_create_dump_archives", export):
                with self.assertRaises(honeypot.commands.UserFeedbackCheckFailure):
                    await callback(object(), ctx)
                export.assert_not_awaited()

                ctx.channel.permissions_for = lambda _: SimpleNamespace(view_channel=False)
                live = ctx.bot.get_guild(ctx.guild.id)
                folder = Path(directory) / "export"
                await asyncio.to_thread(folder.mkdir)
                export.return_value = (folder, [folder / "example.zip"])
                attachment = mock.Mock()

                async def revoke_after_summary(*_args):
                    live.get_member = lambda _: None

                ctx.send.side_effect = revoke_after_summary
                with mock.patch.object(honeypot.discord, "File", return_value=attachment):
                    with self.assertRaises(honeypot.commands.UserFeedbackCheckFailure):
                        await callback(object(), ctx)
                ctx.send.assert_awaited_once()
                attachment.close.assert_called_once()
                self.assertFalse(await asyncio.to_thread(folder.exists))

    async def test_imagescan_dump_waits_for_cancelled_zip_then_cleans_up(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            cog = honeypot.Honeypot(_Bot(), _operational_support())
            cog._imagescan_store.initialize()
            loop = asyncio.get_running_loop()
            started = loop.create_future()
            release = Event()
            loop_thread = get_ident()

            def pack(data_root, zip_root, limit):
                self.assertNotEqual(get_ident(), loop_thread)
                loop.call_soon_threadsafe(started.set_result, data_root.parent)
                self.assertTrue(release.wait(timeout=5))
                self.assertTrue(data_root.exists())
                return []

            with mock.patch.object(honeypot.imagescan, "_imagescan_zip_chunks", pack):
                task = asyncio.create_task(honeypot.imagescan._imagescan_create_dump_archives(cog, 10))
                root = await asyncio.wait_for(started, timeout=5)
                try:
                    task.cancel()
                    await asyncio.sleep(0)
                    self.assertFalse(task.done())
                    self.assertTrue(root.exists())
                finally:
                    release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertFalse(root.exists())

    async def test_imagescan_dump_isolates_guild_and_includes_uncheckpointed_wal_rows(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog._imagescan_store.initialize()
                foreign_marker = "FOREIGN_GUILD_PRIVATE_SECRET"
                with closing(sqlite3.connect(cog._imagescan_db_path)) as live:
                    live.execute("PRAGMA journal_mode = WAL")
                    live.execute("PRAGMA wal_autocheckpoint = 0")
                    self._seed_imagescan_export_guild(cog, live, 10, "requested-guild")
                    self._seed_imagescan_export_guild(cog, live, 11, foreign_marker)
                    live.commit()
                    temp_root, archives = await honeypot.imagescan._imagescan_create_dump_archives(
                        cog, 10
                    )
                    try:
                        with zipfile.ZipFile(archives[0]) as archive:
                            names = archive.namelist()
                            self.assertIn("imagescan.sqlite", names)
                            self.assertIn("files/10/sample.png", names)
                            self.assertFalse(any(name.startswith("files/11/") for name in names))
                            for name in names:
                                self.assertNotIn(foreign_marker.encode(), archive.read(name))
                            archive.extract("imagescan.sqlite", temp_root / "isolated")
                        with closing(sqlite3.connect(temp_root / "isolated/imagescan.sqlite")) as db:
                            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
                            for table in (
                                "imagescan_events", "imagescan_samples",
                                "imagescan_model_state", "imagescan_profile",
                            ):
                                self.assertEqual(
                                    db.execute(f"SELECT guild_id FROM {table}").fetchall(), [("10",)]
                                )
                            self.assertEqual(
                                db.execute("SELECT event_id FROM imagescan_files").fetchall(),
                                [("requested-guild",)],
                            )
                            self.assertEqual(
                                db.execute("SELECT moderator_id FROM imagescan_events").fetchone()[0],
                                "moderator-requested-guild",
                            )
                        self.assertEqual(live.execute("SELECT COUNT(*) FROM imagescan_samples").fetchone()[0], 2)
                    finally:
                        shutil.rmtree(temp_root, ignore_errors=True)

    async def test_imagescan_dump_excludes_pending_and_unreferenced_samples(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            cog = honeypot.Honeypot(_Bot(), _operational_support())
            await cog._init_imagescan_store()
            guild = cog._imagescan_files_path / "10"
            event = guild / "111" / "001.png"
            event.parent.mkdir(parents=True)
            event.write_bytes(b"event")
            data = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
                "AAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
            )
            async with honeypot.imagescan.SampleBatch(cog, 10, 99) as batch:
                self.assertTrue(await batch.add_upload(data, "pending.png", "sample.zip"))
                uploads = guild / "samples" / "uploads"
                self.assertEqual(len(list(uploads.glob(".sample-*.tmp"))), 1)
                (uploads / "uncommitted.png").write_bytes(b"uncommitted")
                (uploads / ".remove-abc.tmp").write_bytes(b"deleted")
                (event.parent / ".remove-def.tmp").write_bytes(b"deleted")
                root, archives = await honeypot.imagescan._imagescan_create_dump_archives(cog, 10)
                try:
                    with zipfile.ZipFile(archives[0]) as archive:
                        names = [name for name in archive.namelist() if name.startswith("files/")]
                        self.assertEqual(names, ["files/10/111/001.png"])
                        self.assertEqual(archive.read("samples.jsonl"), b"")
                finally:
                    shutil.rmtree(root)
            self.assertFalse(list(uploads.glob(".sample-*.tmp")))

    async def test_imagescan_dump_tolerates_removal_after_the_snapshot(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            cog = honeypot.Honeypot(_Bot(), _operational_support())
            await cog._init_imagescan_store()
            with cog._imagescan_store._db.transaction() as connection:
                self._seed_imagescan_export_guild(cog, connection, 10, "sample")
                connection.execute("DELETE FROM imagescan_files")
            copy = shutil.copyfile

            def remove_before_copy(source, destination):
                source.unlink()
                return copy(source, destination)

            with mock.patch.object(shutil, "copyfile", side_effect=remove_before_copy) as copying:
                root, archives = await honeypot.imagescan._imagescan_create_dump_archives(cog, 10)
            try:
                copying.assert_called_once()
                with zipfile.ZipFile(archives[0]) as archive:
                    self.assertNotIn("files/10/sample.png", archive.namelist())
                    self.assertIsNone(json.loads(archive.read("samples.jsonl"))["file"])
            finally:
                shutil.rmtree(root)

    async def test_doctor_reports_every_missing_gif_detector_decoder(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)):
                diagnostics = __import__(
                    "NHCogs.honeypot.diagnostics", fromlist=["_doctor_gif_detector_checks"]
                )
                configured = diagnostics.GuildSettings.from_mapping(
                    self._doctor_config(gif_detector_enabled=True)
                )

                with mock.patch.object(
                    diagnostics,
                    "media_decoder_support",
                    return_value={
                        "GIF": False,
                        "PNG/APNG": False,
                        "WebP": False,
                        "AVIF": False,
                    },
                ):
                    results = diagnostics._doctor_gif_detector_checks(
                        mock.Mock(), mock.Mock(), mock.Mock(), configured
                    )

                failed = {
                    result.name for result in results if result.status == "failed"
                }
                self.assertEqual(
                    failed,
                    {
                        "GIF decoder is unavailable",
                        "PNG/APNG decoder is unavailable",
                        "WebP decoder is unavailable",
                        "AVIF decoder is unavailable",
                    },
                )

    async def test_imagescan_dump_exports_dated_samples_and_archive_paths(self):
        with TemporaryDirectory() as directory:
            data_path = Path(directory)
            with _isolated_honeypot_modules(data_path) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog._imagescan_store.initialize()
                sample_file = (
                    cog._imagescan_files_path
                    / "10"
                    / "samples"
                    / "imports"
                    / "sample.png"
                )
                sample_file.parent.mkdir(parents=True)
                sample_file.write_bytes(b"sample")
                sample = {
                    "sample_id": "sample-1",
                    "guild_id": "10",
                    "decision": "true_positive",
                    "sha256": "a" * 64,
                    "phash": "1" * 16,
                    "dhash": "2" * 16,
                    "ahash": "3" * 16,
                    "source_message_id": "20",
                    "source_channel_id": "30",
                    "source_jump_url": None,
                    "file_path": str(sample_file),
                    "file_size_bytes": 6,
                    "created_at": 1786554102,
                    "moderator_id": "40",
                }
                cog._imagescan_store.insert(sample)
                missing = dict(sample)
                missing.update(
                    sample_id="sample-2",
                    sha256="b" * 64,
                    file_path=str(sample_file.with_name("missing.png")),
                )
                cog._imagescan_store.insert(missing)
                cog._imagescan_store.deactivate(10, "sample-2")

                temp_root, archives = await honeypot.imagescan._imagescan_create_dump_archives(
                    cog, 10
                )
                try:
                    with zipfile.ZipFile(archives[0]) as archive:
                        rows = [
                            json.loads(line)
                            for line in archive.read("samples.jsonl")
                            .decode("utf-8")
                            .splitlines()
                        ]
                        self.assertIn(
                            "files/10/samples/imports/sample.png",
                            archive.namelist(),
                        )
                finally:
                    shutil.rmtree(temp_root, ignore_errors=True)

                self.assertEqual(len(rows), 2)
                self.assertEqual(rows[0]["created_at_iso"], "2026-08-12T17:01:42Z")
                self.assertEqual(
                    rows[0]["file"], "files/10/samples/imports/sample.png"
                )
                self.assertTrue(rows[0]["active"])
                self.assertIsNone(rows[1]["file"])
                self.assertFalse(rows[1]["active"])

    @staticmethod
    def _append_case(
        honeypot,
        cog,
        *,
        guild_id=10,
        user_id=20,
        message_id=40,
        attachments=(),
        created_at=None,
    ):
        cog._case_store.initialize()
        return cog._case_store.append_message(
            honeypot.NewMessage(
                guild_id=guild_id,
                user_id=user_id,
                channel_id=30,
                message_id=message_id,
                content="evidence",
                created_at=created_at or datetime.now(timezone.utc),
                jump_url=f"https://discord.test/messages/{message_id}",
                attachments=attachments,
            ),
            (),
        )

    @staticmethod
    def _doctor_context(*, role_ids=()):
        permissions = SimpleNamespace(
            kick_members=True,
            ban_members=True,
            manage_roles=True,
        )
        top_role = mock.MagicMock()
        top_role.__gt__.return_value = True
        member = SimpleNamespace(guild_permissions=permissions, top_role=top_role)
        roles = {role_id: SimpleNamespace(id=role_id) for role_id in role_ids}
        guild = SimpleNamespace(
            id=10,
            me=member,
            channels=[],
            threads=[],
            get_channel=lambda channel_id: None,
            get_thread=lambda channel_id: None,
            get_role=roles.get,
            default_role=object(),
        )
        return moderator_context(guild=guild, channel=SimpleNamespace(permissions_for=lambda role: SimpleNamespace(view_channel=False)), send=mock.AsyncMock())

    @staticmethod
    def _doctor_config(**overrides):
        config = {
            "enabled": False,
            "action": "none",
            "fallback_action": "none",
            "whitelist_mode": "bypass",
        }
        config.update(overrides)
        return config

    async def test_nhmisc_exposes_configured_sticky_roles_as_a_read_only_snapshot(self):
        with TemporaryDirectory() as directory:
            nhmisc = load_nhmisc_module()
            sticky_roles = nhmisc.StickyRoleStore(Path(directory) / "sticky_roles.sqlite")
            await sticky_roles.initialize()
            await sticky_roles.add_sticky_role(10, 41)
            await sticky_roles.add_sticky_role(10, 42)
            cog = object.__new__(nhmisc.NHMisc)
            cog._sticky_roles = sticky_roles

            role_ids = await cog.configured_sticky_role_ids(10)

            self.assertEqual(role_ids, frozenset({41, 42}))

    async def test_doctor_warns_when_bait_role_is_the_mute_role(self):
        role_id = 41
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog.config = SimpleNamespace(
                    guild=lambda guild: SimpleNamespace(
                        all=mock.AsyncMock(
                            return_value=self._doctor_config(
                                baitrole_id=role_id,
                                mute_role=role_id,
                            )
                        )
                    )
                )
                ctx = self._doctor_context(role_ids=(role_id,))

                await cog.honeypot_doctor(ctx)

                report = "\n".join(call.args[0] for call in ctx.send.await_args_list)
                collision_line = next(
                    line
                    for line in report.splitlines()
                    if "bait role" in line.lower() and "mute role" in line.lower()
                )
                self.assertIn("bait role", report.lower())
                self.assertIn("mute role", report.lower())
                self.assertNotIn("❌", collision_line)

    async def test_doctor_reports_missing_role_nt_role_and_channel(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog.config = SimpleNamespace(
                    guild=lambda guild: SimpleNamespace(
                        all=mock.AsyncMock(
                            return_value=self._doctor_config(
                                manual_punishment_roles={
                                    "500": {
                                        "source_channel_ids": [100],
                                        "notification_channel_id": 101,
                                    }
                                }
                            )
                        )
                    )
                )
                ctx = self._doctor_context()

                await cog.honeypot_doctor(ctx)

                report = "\n".join(call.args[0] for call in ctx.send.await_args_list)
                self.assertIn("Role n’t role is missing", report)
                self.assertIn("Role n’t source channel is missing", report)
                self.assertIn("Role n’t notification channel is missing", report)

    async def test_doctor_warns_when_bait_role_is_the_joinwatch_auto_role(self):
        role_id = 42
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog.config = SimpleNamespace(
                    guild=lambda guild: SimpleNamespace(
                        all=mock.AsyncMock(
                            return_value=self._doctor_config(
                                baitrole_id=role_id,
                                joinwatch_auto_role_enabled=True,
                                joinwatch_auto_role_id=role_id,
                            )
                        )
                    )
                )
                ctx = self._doctor_context(role_ids=(role_id,))

                await cog.honeypot_doctor(ctx)

                report = "\n".join(call.args[0] for call in ctx.send.await_args_list)
                collision_line = next(
                    line
                    for line in report.splitlines()
                    if "bait role" in line.lower()
                    and "joinwatch auto-role" in line.lower()
                )
                self.assertIn("bait role", report.lower())
                self.assertIn("joinwatch auto-role", report.lower())
                self.assertNotIn("❌", collision_line)

    async def test_doctor_warns_when_bait_role_is_an_nhmisc_sticky_role(self):
        role_id = 43
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                bot = _Bot()
                bot.get_cog = mock.Mock(
                    return_value=SimpleNamespace(
                        configured_sticky_role_ids=mock.AsyncMock(
                            return_value=frozenset({role_id})
                        )
                    )
                )
                cog = honeypot.Honeypot(bot, _operational_support())
                cog.config = SimpleNamespace(
                    guild=lambda guild: SimpleNamespace(
                        all=mock.AsyncMock(
                            return_value=self._doctor_config(baitrole_id=role_id)
                        )
                    )
                )
                ctx = self._doctor_context(role_ids=(role_id,))

                await cog.honeypot_doctor(ctx)

                report = "\n".join(call.args[0] for call in ctx.send.await_args_list)
                collision_line = next(
                    line
                    for line in report.splitlines()
                    if "bait role" in line.lower() and "sticky role" in line.lower()
                )
                self.assertIn("bait role", report.lower())
                self.assertIn("sticky role", report.lower())
                self.assertNotIn("❌", collision_line)

    async def test_doctor_treats_unloaded_nhmisc_as_an_unavailable_optional_check(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                bot = _Bot()
                bot.get_cog = mock.Mock(return_value=None)
                cog = honeypot.Honeypot(bot, _operational_support())
                cog.config = SimpleNamespace(
                    guild=lambda guild: SimpleNamespace(
                        all=mock.AsyncMock(
                            return_value=self._doctor_config(baitrole_id=43)
                        )
                    )
                )
                ctx = self._doctor_context(role_ids=(43,))

                await cog.honeypot_doctor(ctx)

                report = "\n".join(call.args[0] for call in ctx.send.await_args_list)
                sticky_role_lines = [
                    line for line in report.splitlines() if "sticky role" in line.lower()
                ]
                self.assertTrue(
                    all("❌" not in line for line in sticky_role_lines),
                    report,
                )

    async def test_doctor_identifies_broken_settings_and_their_repair_commands(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog.config = SimpleNamespace(
                    guild=lambda guild: SimpleNamespace(
                        all=mock.AsyncMock(
                            return_value={
                                "enabled": False,
                                "action": "invalid",
                                "fallback_action": "review",
                                "whitelist_mode": "bypass",
                            }
                        )
                    )
                )
                ctx = self._doctor_context()

                await cog.honeypot_doctor(ctx)

                actual = "".join(call.args[0] for call in ctx.send.await_args_list)
                self.assertIn("❌ Honeypot action is invalid", actual)
                self.assertIn("`honeypot honeypot action`", actual)
                self.assertIn("❌ Review channel is missing", actual)
                self.assertIn("`honeypot channels review`", actual)
                self.assertIn("⚠️ Honeypot is disabled", actual)

    async def test_review_destination_rejects_threads(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                text_channel_type = type("TextChannel", (), {})
                thread_type = type("Thread", (), {})
                honeypot.discord.TextChannel = text_channel_type
                honeypot.discord.Thread = thread_type
                target = thread_type()
                target.id = 55
                target.mention = "#thread"
                target.permissions_for = lambda member: SimpleNamespace(
                    view_channel=True,
                    send_messages=True,
                )
                review_setting = SimpleNamespace(set=mock.AsyncMock())
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog.config = SimpleNamespace(
                    guild=lambda guild: SimpleNamespace(review_channel=review_setting)
                )
                ctx = SimpleNamespace(
                    bot=SimpleNamespace(),
                    guild=SimpleNamespace(id=10, me=SimpleNamespace()),
                    send=mock.AsyncMock(),
                )

                with self.assertRaises(honeypot.commands.UserFeedbackCheckFailure):
                    await honeypot.channel_routing.configure_single(
                        cog, ctx, "review", target
                    )

                review_setting.set.assert_not_awaited()

    async def test_doctor_reports_thread_review_destination_as_invalid(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                text_channel_type = type("TextChannel", (), {})
                thread_type = type("Thread", (), {})
                honeypot.discord.TextChannel = text_channel_type
                honeypot.discord.Thread = thread_type
                permissions = SimpleNamespace(
                    view_channel=True,
                    send_messages=True,
                )
                target = thread_type()
                target.id = 55
                target.mention = "#thread"
                target.permissions_for = lambda member: permissions
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog.config = SimpleNamespace(
                    guild=lambda guild: SimpleNamespace(
                        all=mock.AsyncMock(
                            return_value={
                                "enabled": False,
                                "action": "none",
                                "fallback_action": "review",
                                "whitelist_mode": "bypass",
                                "review_channel": target.id,
                            }
                        )
                    )
                )
                ctx = self._doctor_context()
                ctx.guild.get_thread = lambda channel_id: target
                ctx.guild.threads = [target]

                await cog.honeypot_doctor(ctx)

                report = "\n".join(call.args[0] for call in ctx.send.await_args_list)
                self.assertIn("Review must be a normal text channel", report)

    async def test_doctor_checks_review_destination_thread_permissions(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                text_channel_type = type("TextChannel", (), {})
                honeypot.discord.TextChannel = text_channel_type
                permissions = SimpleNamespace(
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True,
                    create_public_threads=False,
                    send_messages_in_threads=True,
                    embed_links=True,
                    attach_files=True,
                    manage_threads=True,
                )
                target = text_channel_type()
                target.id = 55
                target.mention = "#logs"
                target.permissions_for = lambda member: permissions
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog.config = SimpleNamespace(
                    guild=lambda guild: SimpleNamespace(
                        all=mock.AsyncMock(
                            return_value={
                                "enabled": False,
                                "action": "none",
                                "fallback_action": "review",
                                "whitelist_mode": "bypass",
                                "review_channel": target.id,
                            }
                        )
                    )
                )
                ctx = self._doctor_context()
                ctx.guild.get_channel = lambda channel_id: target
                ctx.guild.channels = [target]

                await cog.honeypot_doctor(ctx)

                report = "\n".join(call.args[0] for call in ctx.send.await_args_list)
                self.assertIn("Review channel permissions", report)
                self.assertIn("Create Public Threads", report)

    async def test_case_database_healthcheck_rejects_read_only_main_database(self):
        with TemporaryDirectory() as directory:
            data_path = Path(directory)
            with _isolated_honeypot_modules(data_path) as honeypot:
                database_path = data_path / "health.sqlite"
                writable_store = honeypot.DetectionCaseStore(database_path)
                writable_store.initialize()
                writable_store.verify_read_write()

                def read_only_connection(_database_path, **kwargs):
                    return sqlite3.connect(
                        f"file:{database_path.as_posix()}?mode=ro",
                        uri=True,
                        **kwargs,
                    )

                read_only_store = honeypot.DetectionCaseStore(
                    database_path, connection_factory=read_only_connection
                )

                with self.assertRaises(sqlite3.OperationalError):
                    read_only_store.verify_read_write()

                with closing(sqlite3.connect(database_path)) as connection:
                    persistent_probes = connection.execute(
                        """SELECT case_id FROM detection_cases
                           WHERE case_id LIKE 'healthcheck:%'"""
                    ).fetchall()
                self.assertEqual(persistent_probes, [])

    async def test_multiple_conflicts_can_be_repaired_one_sample_at_a_time(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            cog = honeypot.Honeypot(_Bot(), _operational_support())
            await cog._init_imagescan_store()
            ctx = moderator_context(guild=SimpleNamespace(id=10), send=mock.AsyncMock())
            store = cog._imagescan_store
            with store._db.transaction() as connection:
                for index, value in enumerate(("0", "ff", "0", "ff")):
                    store._insert_row(connection, {
                        "sample_id": f"sample-{index}", "guild_id": "10",
                        "decision": "true_positive" if index < 2 else "false_positive",
                        "sha256": f"digest-{index}", "phash": value, "ahash": "0", "dhash": "0", "created_at": 1,
                    })
            self.assertFalse(store.verify(10, 20)["valid"])
            await cog.imagescan_remove(ctx, "sample-2")
            self.assertIn("Image matching remains paused", ctx.send.await_args.args[0])
            self.assertFalse(store.verify(10, 20)["valid"])
            await cog.imagescan_remove(ctx, "sample-3")
            self.assertIn("Effective threshold", ctx.send.await_args.args[0])
            repaired = store.verify(10, 20)
            self.assertTrue(repaired["valid"])
            self.assertEqual(repaired["sample_count_tp"], 2)

    async def test_sample_commands_reject_overlapping_batches_and_refresh_after_removal(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            cog = honeypot.Honeypot(_Bot(), _operational_support())
            await cog._init_imagescan_store()
            ctx = moderator_context(guild=SimpleNamespace(id=10), send=mock.AsyncMock())
            store = cog._imagescan_store
            store.insert({
                "sample_id": "negative", "guild_id": "10", "decision": "false_positive",
                "sha256": "negative", "phash": "0", "ahash": "0", "dhash": "0", "created_at": 1,
            })
            before = await cog._imagescan_model_state(10, 20)
            images = (b"distinct", b"overlap")
            target = SimpleNamespace(
                id=44, channel=ctx.channel, jump_url="https://discord.test/messages/44",
                attachments=[
                    SimpleNamespace(filename=f"{index}.png", content_type="image/png", read=mock.AsyncMock(return_value=data))
                    for index, data in enumerate(images)
                ],
            )
            ctx.message = SimpleNamespace(reference=SimpleNamespace(message_id=target.id, resolved=target))

            def hashes(data):
                return {"sha256": data.decode(), "phash": "f" if data == b"distinct" else "0", "ahash": "0", "dhash": "0"}

            rejection = "Rejected: TP/FP overlap.\nModel unchanged"
            with mock.patch.object(honeypot.imagescan, "image_hashes_from_bytes", side_effect=hashes):
                await cog.imagescan_add(ctx)
                self.assertEqual(ctx.send.await_args.args[0], rejection)
                archive = io.BytesIO()
                with zipfile.ZipFile(archive, "w") as zipped:
                    for index, data in enumerate(images):
                        zipped.writestr(f"{index}.png", data)
                ctx.message.attachments = [
                    SimpleNamespace(filename="test.zip", url="file.zip", read=mock.AsyncMock(return_value=archive.getvalue()))
                ]
                await cog.imagescan_import_tp_zip(ctx)
                ctx.send.return_value.edit.assert_awaited_with(content=rejection)
                self.assertEqual(await cog._imagescan_model_state(10, 20), before)
                self.assertEqual(len(store.rows(10, include_inactive=True)), 1)
                self.assertFalse(any(path.is_file() for path in cog._imagescan_files_path.rglob("*")))
                target.attachments.pop()
                await cog.imagescan_add(ctx)
                self.assertEqual((await cog._imagescan_model_state(10, 20))["effective_threshold"], 3)
                await cog.imagescan_detector_threshold(ctx, 2)
                await cog.imagescan_model_rebuild(ctx)
                self.assertEqual(ctx.send.await_args.args[0], "Model rebuilt. Effective threshold: 2")
                await cog.imagescan_remove(ctx, "distinct")
                self.assertEqual((await cog._imagescan_model_state(10, 2))["sample_count_tp"], 0)

    async def test_deflate_checksum_failure_spends_the_reserved_bytes(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            cog = hp.Honeypot(_Bot(), _operational_support())
            await cog._init_imagescan_store()
            ctx = moderator_context(guild=SimpleNamespace(id=10), send=mock.AsyncMock())
            image = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
                "AAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
            )
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("first.png", image)
                archive.writestr("next.png", image)
                archive.getinfo("first.png").CRC ^= 1
            ctx.message = SimpleNamespace(attachments=[SimpleNamespace(
                filename="test.zip", url="file.zip", read=mock.AsyncMock(return_value=stream.getvalue())
            )])
            with mock.patch.object(hp.imagescan, "IMAGE_SCAN_ZIP_MAX_BYTES", len(image)):
                await cog.imagescan_import_tp_zip(ctx)
            result = ctx.send.return_value.edit.await_args.kwargs["content"]
            self.assertIn("Failed 1", result)
            self.assertIn("Over ZIP limits 1", result)
            self.assertEqual(cog._imagescan_store.rows(10), [])

    async def test_failed_zip_read_spends_its_reservation_before_the_next_image(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            cog = honeypot.Honeypot(_Bot(), _operational_support())
            await cog._init_imagescan_store()
            ctx = moderator_context(guild=SimpleNamespace(id=10), send=mock.AsyncMock())
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zipped:
                zipped.writestr("first.png", b"abcd")
                zipped.writestr("next.png", b"ef")
            ctx.message = SimpleNamespace(attachments=[SimpleNamespace(
                filename="test.zip", url="file.zip", read=mock.AsyncMock(return_value=archive.getvalue())
            )])
            with (
                mock.patch.object(honeypot.imagescan, "IMAGE_SCAN_ZIP_MAX_BYTES", 5),
                mock.patch.object(zipfile.ZipFile, "open", side_effect=EOFError) as read,
            ):
                await cog.imagescan_import_tp_zip(ctx)
            read.assert_called_once()
            result = ctx.send.return_value.edit.await_args.kwargs["content"]
            self.assertIn("Failed 1", result)
            self.assertIn("Over ZIP limits 1", result)
            self.assertEqual(cog._imagescan_store.rows(10), [])

    async def test_zip_limits_span_attachments_and_duplicates_use_one_file(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            cog = honeypot.Honeypot(_Bot(), _operational_support())
            await cog._init_imagescan_store()
            ctx = moderator_context(guild=SimpleNamespace(id=10), send=mock.AsyncMock())
            ctx.message = SimpleNamespace(attachments=[])
            for entries in ((b"abc",), (b"abc", b"large", b"xy", b"z")):
                archive = io.BytesIO()
                with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zipped:
                    for index, data in enumerate(entries):
                        zipped.writestr(f"{index}.png", data)
                ctx.message.attachments.append(SimpleNamespace(
                    filename="test.zip", url="file.zip", read=mock.AsyncMock(return_value=archive.getvalue())
                ))

            def hashes(data):
                return {"sha256": sha256(data).hexdigest(), "phash": "0", "ahash": "0", "dhash": "0"}

            imagescan = honeypot.imagescan
            with (
                mock.patch.object(imagescan, "IMAGE_SCAN_ZIP_MAX_IMAGES", 4),
                mock.patch.object(imagescan, "IMAGE_SCAN_ZIP_MAX_BYTES", 9),
                mock.patch.object(imagescan, "image_hashes_from_bytes", side_effect=hashes),
                mock.patch.object(imagescan, "_read_zip_member", wraps=imagescan._read_zip_member) as read,
                mock.patch.object(Path, "write_bytes", autospec=True, side_effect=Path.write_bytes) as write,
            ):
                await cog.imagescan_import_tp_zip(ctx)
            self.assertEqual(read.call_count, 3)
            self.assertEqual([call.args[1] for call in write.call_args_list], [b"abc", b"xy"])
            edits = ctx.send.return_value.edit.await_args_list
            self.assertEqual(edits[0].kwargs["content"], "Checked 1 image(s)...")
            self.assertIn("Added 2 · Already known 1 · Over ZIP limits 2", edits[-1].kwargs["content"])
            rows = cog._imagescan_store.rows(10)
            self.assertEqual({Path(row["file_path"]).read_bytes() for row in rows}, {b"abc", b"xy"})

    async def test_duplicate_decisions_still_reject_a_whole_review(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            cog = honeypot.Honeypot(_Bot(), _operational_support())
            await cog._init_imagescan_store()
            source = Path(directory) / "sample.png"
            data = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
                "AAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
            )
            source.write_bytes(data)
            async with honeypot.imagescan.SampleBatch(cog, 10, 99) as batch:
                for decision in ("true_positive", "true_positive", "false_positive"):
                    await batch.add_file(source, decision)
                self.assertEqual(len(list(cog._imagescan_files_path.rglob("*.tmp"))), 1)
                source.write_bytes(data + b"other")
                await batch.add_file(source, "true_positive")
                self.assertEqual(await batch.publish(require_all=True), {"duplicate": 1, "conflict": 1})
            self.assertEqual(cog._imagescan_store.rows(10), [])
            self.assertFalse(any(path.is_file() for path in cog._imagescan_files_path.rglob("*")))

    async def test_cancelled_upload_waits_for_staging_and_discards_the_file(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            cog = honeypot.Honeypot(_Bot(), _operational_support())
            await cog._init_imagescan_store()
            loop = asyncio.get_running_loop()
            started = loop.create_future()
            release = Event()
            write = Path.write_bytes

            def blocked_write(path, data):
                loop.call_soon_threadsafe(started.set_result, path)
                self.assertTrue(release.wait(timeout=5))
                return write(path, data)

            async def upload():
                async with honeypot.imagescan.SampleBatch(cog, 10, 99) as batch:
                    await batch.add_upload(b"abc", "image.png", "sample.zip")
                    await batch.publish()

            with (
                mock.patch.object(Path, "write_bytes", blocked_write),
                mock.patch.object(honeypot.imagescan, "image_hashes_from_bytes", return_value={"sha256": "abc"}),
            ):
                task = asyncio.create_task(upload())
                path = await asyncio.wait_for(started, timeout=5)
                try:
                    task.cancel()
                    await asyncio.sleep(0)
                    self.assertFalse(task.done())
                finally:
                    release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertFalse(path.exists())
            self.assertEqual(cog._imagescan_store.rows(10), [])

    async def test_repeated_zip_upload_preserves_the_original_sample_file(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            cog = honeypot.Honeypot(_Bot(), _operational_support())
            cog._imagescan_store.initialize()
            data = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
                "AAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
            )
            for expected in ("inserted", "duplicate"):
                async with honeypot.imagescan.SampleBatch(cog, 10, 99) as batch:
                    self.assertTrue(await batch.add_upload(data, "same.png", "sample.zip#same.png"))
                    self.assertEqual(await batch.publish(), {expected: 1})
                sample = cog._imagescan_store.rows(10)[0]
                self.assertEqual(Path(sample["file_path"]).read_bytes(), data)
            async with honeypot.imagescan.SampleBatch(cog, 10, 99) as batch:
                await batch.add_file(Path(sample["file_path"]), "false_positive")
                await batch.add_file(Path(sample["file_path"]), "false_positive")
                self.assertEqual(await batch.publish(), {"conflict": 2})
            self.assertEqual(Path(sample["file_path"]).read_bytes(), data)

    async def test_oversized_review_file_is_rejected_before_staging(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            cog = honeypot.Honeypot(_Bot(), _operational_support())
            await cog._init_imagescan_store()
            source = Path(directory) / "sample.png"
            source.write_bytes(base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
                "AAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
            ))
            imagescan = honeypot.imagescan
            with mock.patch.object(imagescan, "DETECTION_IMAGE_READ_MAX_BYTES", source.stat().st_size - 1):
                async with imagescan.SampleBatch(cog, 10, 99) as batch:
                    with self.assertRaises(imagescan.ImageSkippedError):
                        await batch.add_file(source, "true_positive")
                    self.assertEqual(await batch.publish(require_all=True), {})
            self.assertTrue(source.is_file())
            self.assertFalse(any(path.is_file() for path in cog._imagescan_files_path.rglob("*")))
            with mock.patch.object(imagescan, "DETECTION_IMAGE_READ_MAX_BYTES", source.stat().st_size):
                async with imagescan.SampleBatch(cog, 10, 99) as batch:
                    await batch.add_file(source, "true_positive")
                    self.assertEqual(await batch.publish(require_all=True), {"inserted": 1})

    async def test_reviewed_evidence_is_independent_across_guilds(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            cog = honeypot.Honeypot(_Bot(), _operational_support())
            await cog._init_imagescan_store()
            source = Path(directory) / "sample.png"
            source.write_bytes(base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
                "AAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
            ))
            for guild_id in (10, 11):
                for outcome in ("inserted", "duplicate"):
                    async with honeypot.imagescan.SampleBatch(cog, guild_id, 99) as batch:
                        await batch.add_file(source, "true_positive")
                        self.assertEqual(await batch.publish(require_all=True), {outcome: 1})
                self.assertEqual(len(cog._imagescan_store.rows(guild_id)), 1)

    async def test_duplicate_file_sample_keeps_existing_record_and_canonical_file(self):
        with TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            data_path = Path(directory)
            with _isolated_honeypot_modules(data_path) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                await cog._init_imagescan_store()
                source = data_path / "source.png"
                source.write_bytes(
                    base64.b64decode(
                        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
                        "AAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
                    )
                )

                async with honeypot.imagescan.SampleBatch(cog, 10, 99) as batch:
                    await batch.add_file(source, "true_positive")
                    self.assertEqual(await batch.publish(require_all=True), {"inserted": 1})
                canonical = Path(cog._imagescan_store.rows(10)[0]["file_path"])
                canonical_bytes = canonical.read_bytes()
                async with honeypot.imagescan.SampleBatch(cog, 10, 99) as batch:
                    await batch.add_file(source, "true_positive")
                    self.assertEqual(await batch.publish(require_all=True), {"duplicate": 1})
                with closing(sqlite3.connect(cog._imagescan_db_path)) as connection:
                    row_count = connection.execute(
                        """SELECT COUNT(*) FROM imagescan_samples
                           WHERE guild_id = '10' AND active = 1"""
                    ).fetchone()[0]

                self.assertEqual(row_count, 1)
                self.assertTrue(canonical.exists())
                self.assertEqual(canonical.read_bytes(), canonical_bytes)

    async def test_file_sample_commit_failure_removes_new_canonical_file(self):
        with TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            data_path = Path(directory)
            with _isolated_honeypot_modules(data_path) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                await cog._init_imagescan_store()
                source = data_path / "source.png"
                source.write_bytes(
                    base64.b64decode(
                        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
                        "AAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
                    )
                )
                real_connect = honeypot.imagescan.sqlite3.connect
                canonical_was_published = []

                class CommitFailingConnection:
                    def __init__(self, connection):
                        object.__setattr__(self, "_connection", connection)

                    def __getattr__(self, name):
                        return getattr(self._connection, name)

                    def __setattr__(self, name, value):
                        setattr(self._connection, name, value)

                    def __enter__(self):
                        return self

                    def commit(self):
                        imports = cog._imagescan_files_path / "10" / "samples" / "imports"
                        canonical_was_published.append(
                            any(
                                path.is_file() and not path.name.startswith(".sample-")
                                for path in imports.glob("*")
                            )
                        )
                        self._connection.rollback()
                        raise sqlite3.OperationalError("injected commit failure")

                    def __exit__(self, exc_type, exc, traceback):
                        if exc_type is not None:
                            return self._connection.__exit__(exc_type, exc, traceback)
                        self.commit()

                    def close(self):
                        self._connection.close()

                def commit_failing_connect(*args, **kwargs):
                    return CommitFailingConnection(real_connect(*args, **kwargs))

                cog._imagescan_store._db.connection_factory = commit_failing_connect
                async with honeypot.imagescan.SampleBatch(cog, 10, 99) as batch:
                    await batch.add_file(source, "true_positive")
                    with self.assertRaisesRegex(sqlite3.OperationalError, "injected commit failure"):
                        await batch.publish(require_all=True)
                with closing(real_connect(cog._imagescan_db_path)) as connection:
                    row_count = connection.execute(
                        "SELECT COUNT(*) FROM imagescan_samples WHERE guild_id = '10'"
                    ).fetchone()[0]
                imports = cog._imagescan_files_path / "10" / "samples" / "imports"
                canonical_files = [path for path in imports.glob("*") if path.is_file()]

                self.assertEqual(canonical_was_published, [True])
                self.assertEqual(row_count, 0)
                self.assertEqual(canonical_files, [])

    async def test_file_sample_does_not_overwrite_untracked_canonical_file(self):
        with TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            data_path = Path(directory)
            with _isolated_honeypot_modules(data_path) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                await cog._init_imagescan_store()
                payload = base64.b64decode(
                    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
                    "AAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
                )
                source = data_path / "source.png"
                source.write_bytes(payload)
                imports = cog._imagescan_files_path / "10" / "samples" / "imports"
                imports.mkdir(parents=True)
                canonical = imports / f"{sha256(payload).hexdigest()[:12]}-source.png"
                canonical.write_bytes(b"pre-existing canonical")

                async with honeypot.imagescan.SampleBatch(cog, 10, 99) as batch:
                    await batch.add_file(source, "true_positive")
                    await batch.add_file(source, "true_positive")
                    self.assertEqual(await batch.publish(), {"conflict": 2})

                with closing(sqlite3.connect(cog._imagescan_db_path)) as connection:
                    row_count = connection.execute(
                        "SELECT COUNT(*) FROM imagescan_samples WHERE guild_id = '10'"
                    ).fetchone()[0]
                self.assertEqual(row_count, 0)
                self.assertEqual(canonical.read_bytes(), b"pre-existing canonical")

    async def test_doctor_hides_healthy_operational_details(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog.config = SimpleNamespace(
                    guild=lambda guild: SimpleNamespace(
                        all=mock.AsyncMock(
                            return_value={
                                "enabled": False,
                                "action": "none",
                                "fallback_action": "none",
                                "whitelist_mode": "bypass",
                            }
                        )
                    )
                )
                ctx = self._doctor_context()

                await cog.honeypot_doctor(ctx)

                report = ctx.send.await_args.args[0]
                self.assertIn("⚠️ Honeypot is disabled", report)
                self.assertNotIn("Active detection cases", report)
                self.assertNotIn("Due detection cases: 0", report)
                self.assertNotIn("Stale resolving cases: 0", report)
                self.assertNotIn("Failed containment cases: 0", report)
                self.assertNotIn("Outstanding durable operations", report)

    async def test_doctor_checks_shared_moderation_and_mute_role_without_red_mutes(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                settings = SimpleNamespace(gif_detector_enabled=True, enabled=False, spam_enabled=False,
                                           imagescan_detector_enabled=False, joinwatch_auto_role_enabled=False,
                                           joinwatch_captcha_enabled=False, baitrole_enabled=False)
                guild = SimpleNamespace(id=10, get_role=mock.Mock(return_value=None))
                cog.bot.get_cog = mock.Mock(return_value=None)
                check = honeypot.diagnostics._doctor_sanction_checks
                self.assertEqual(len(await check(cog, guild, settings)), 1)
                cog.bot.get_cog.assert_called_once_with("NHModeration")
                moderation = mock.Mock()
                moderation.sanctions.enabled.return_value = True
                moderation.config.guild.return_value.get_raw = mock.AsyncMock(return_value=52)
                cog.bot.get_cog.return_value = moderation
                self.assertEqual(len(await check(cog, guild, settings)), 1)
                guild.get_role.assert_called_once_with(52)
                guild.get_role.return_value = SimpleNamespace(is_assignable=lambda: True)
                self.assertEqual(await check(cog, guild, settings), ())

    async def test_doctor_checks_evidence_directory_off_event_loop_thread(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog.config = SimpleNamespace(
                    guild=lambda guild: SimpleNamespace(
                        all=mock.AsyncMock(
                            return_value={
                                "enabled": False,
                                "action": "none",
                                "fallback_action": "none",
                                "whitelist_mode": "bypass",
                            }
                        )
                    )
                )
                ctx = self._doctor_context()
                event_loop_thread = get_ident()
                probe_threads = []
                named_temporary_file = honeypot.diagnostics.tempfile.NamedTemporaryFile

                def record_probe_thread(*args, **kwargs):
                    probe_threads.append(get_ident())
                    return named_temporary_file(*args, **kwargs)

                with mock.patch.object(
                    honeypot.diagnostics.tempfile,
                    "NamedTemporaryFile",
                    side_effect=record_probe_thread,
                ):
                    await cog.honeypot_doctor(ctx)

                self.assertEqual(len(probe_threads), 1)
                self.assertNotEqual(probe_threads[0], event_loop_thread)

    async def test_doctor_cleans_probe_after_evidence_directory_read_failure(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog.config = SimpleNamespace(
                    guild=lambda guild: SimpleNamespace(
                        all=mock.AsyncMock(
                            return_value={
                                "enabled": False,
                                "action": "none",
                                "fallback_action": "none",
                                "whitelist_mode": "bypass",
                            }
                        )
                    )
                )
                ctx = self._doctor_context()

                with mock.patch.object(
                    Path,
                    "read_bytes",
                    side_effect=OSError("injected probe read failure"),
                ):
                    await cog.honeypot_doctor(ctx)

                report = "\n".join(call.args[0] for call in ctx.send.await_args_list)
                self.assertIn("❌ Detection case evidence directory", report)
                self.assertEqual(
                    list(cog._detection_case_files_path.glob(".doctor-*")),
                    [],
                )

    async def test_doctor_paginates_every_visible_channel_permission_failure(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog.config = SimpleNamespace(
                    guild=lambda guild: SimpleNamespace(
                        all=mock.AsyncMock(
                            return_value={
                                "enabled": False,
                                "action": "none",
                                "fallback_action": "none",
                                "whitelist_mode": "bypass",
                            }
                        )
                    )
                )
                ctx = self._doctor_context()
                channels = []
                for index in range(80):
                    permissions = SimpleNamespace(
                        view_channel=True,
                        read_message_history=True,
                        manage_messages=False,
                    )
                    channels.append(
                        SimpleNamespace(
                            mention=f"<#channel-{index:03d}-{'x' * 30}>",
                            purge=lambda: None,
                            permissions_for=lambda member, value=permissions: value,
                        )
                    )
                ctx.guild.channels = channels

                await cog.honeypot_doctor(ctx)

                pages = [call.args[0] for call in ctx.send.await_args_list]
                self.assertGreater(len(pages), 1)
                self.assertTrue(all(len(page) <= 2000 for page in pages))
                report = "\n".join(pages)
                positions = [report.index(channel.mention) for channel in channels]
                self.assertEqual(positions, sorted(positions))

    async def test_status_counts_open_cases_from_sqlite(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                self._append_case(honeypot, cog)
                cog.config = SimpleNamespace(
                    guild=lambda guild: SimpleNamespace(
                        all=mock.AsyncMock(
                            return_value={
                                "stats": {},
                                "joinwatch_pending_role_assignments": {},
                                "joinwatch_pending_roles": {},
                            }
                        )
                    )
                )
                ctx = moderator_context(guild=SimpleNamespace(id=10), send=mock.AsyncMock())

                await cog.config_stats(ctx)

                report = ctx.send.await_args.args[0]
                self.assertIn("Active detection cases: 1", report)

    async def test_review_config_reports_fixed_case_lifetime_not_stale_timeout(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog.config = SimpleNamespace(
                    guild=lambda guild: SimpleNamespace(
                        all=mock.AsyncMock(
                            return_value={
                                "review_enabled": True,
                                "review_channel": None,
                                "review_timeout_minutes": 5,
                                "review_kick_fail_warning": "false",
                            }
                        )
                    )
                )
                cog._send_config_dump = mock.AsyncMock()
                ctx = SimpleNamespace(
                    guild=SimpleNamespace(id=10, get_channel=lambda channel_id: None)
                )

                await cog.config_review(ctx)

                settings = cog._send_config_dump.await_args.args[2]
                labels = [label for label, _value in settings]
                values = dict(settings)
                self.assertNotIn("Timeout", labels)
                self.assertEqual(values["Case lifetime"], "24 hours (fixed)")

    async def test_status_reports_due_stale_and_outstanding_durable_work(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                now = datetime.now(timezone.utc)
                due = self._append_case(
                    honeypot,
                    cog,
                    user_id=20,
                    message_id=40,
                    created_at=now - timedelta(hours=25),
                )
                stale = self._append_case(
                    honeypot, cog, user_id=21, message_id=41, created_at=now
                )
                cog._case_store.claim_resolution(
                    stale.case.case_id, now - timedelta(minutes=10)
                )
                cog._case_store.ensure_operation(
                    due.case.case_id,
                    "review_publish",
                    f"review-publish:{due.case.case_id}",
                )
                cog.config = SimpleNamespace(
                    guild=lambda guild: SimpleNamespace(
                        all=mock.AsyncMock(
                            return_value={
                                "stats": {},
                                "joinwatch_pending_role_assignments": {},
                                "joinwatch_pending_roles": {},
                            }
                        )
                    )
                )
                ctx = moderator_context(guild=SimpleNamespace(id=10), send=mock.AsyncMock())

                await cog.config_stats(ctx)

                report = ctx.send.await_args.args[0]
                self.assertIn("Due detection cases: 1", report)
                self.assertIn("Stale resolving cases: 1", report)
                self.assertIn("Outstanding durable operations: 1", report)

    async def test_forbidden_delete_is_visible_in_stats(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                appended = self._append_case(honeypot, cog)
                cog._case_store.update_message_delete(
                    appended.case.case_id,
                    appended.message.sequence,
                    honeypot.DeleteStatus.FORBIDDEN,
                    "manage messages denied",
                    True,
                )
                guild_config = SimpleNamespace(
                    stats=mock.AsyncMock(return_value={}),
                    joinwatch_pending_role_assignments=mock.AsyncMock(return_value={}),
                    joinwatch_pending_roles=mock.AsyncMock(return_value={}),
                )
                cog.config = SimpleNamespace(guild=lambda guild: guild_config)
                ctx = SimpleNamespace(bot=SimpleNamespace(), guild=SimpleNamespace(id=10), send=mock.AsyncMock())

                await cog.honeypot_mod_stats(ctx)

                report = ctx.send.await_args.args[0]
                self.assertIn("Forbidden message deletes: 1", report)

    async def test_terminal_case_is_not_current_failed_containment(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                appended = self._append_case(
                    honeypot, cog, created_at=datetime.now(timezone.utc) - timedelta(days=2)
                )
                cog._case_store.update_message_delete(
                    appended.case.case_id,
                    appended.message.sequence,
                    honeypot.DeleteStatus.FORBIDDEN,
                    "manage messages denied",
                    True,
                )
                cog._case_review_rerender = mock.AsyncMock()
                await cog.resolve_detection_case(
                    appended.case.case_id, "expired"
                )
                guild_config = SimpleNamespace(
                    stats=mock.AsyncMock(return_value={}),
                    joinwatch_pending_role_assignments=mock.AsyncMock(return_value={}),
                    joinwatch_pending_roles=mock.AsyncMock(return_value={}),
                )
                cog.config = SimpleNamespace(guild=lambda guild: guild_config)
                ctx = SimpleNamespace(bot=SimpleNamespace(), guild=SimpleNamespace(id=10), send=mock.AsyncMock())

                await cog.honeypot_mod_stats(ctx)

                report = ctx.send.await_args.args[0]
                self.assertIn("Failed containment cases: 0", report)
                self.assertIn("Forbidden message deletes: 0", report)

    async def test_resolved_case_copies_samples_before_evidence_cleanup(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                attachments = tuple(
                    honeypot.NewAttachment(
                        position,
                        filename,
                        5,
                        "image/png",
                        None,
                        None,
                        f"https://cdn.test/{filename}",
                    )
                    for position, filename in enumerate(("tp.png", "fp.png"))
                )
                appended = self._append_case(
                    honeypot, cog, attachments=attachments
                )
                case_directory = (
                    cog._detection_case_files_path
                    / str(appended.case.guild_id)
                    / appended.case.case_id
                    / str(appended.message.sequence)
                )
                case_directory.mkdir(parents=True)
                evidence_paths = []
                for position, filename in enumerate(("tp.png", "fp.png")):
                    evidence = case_directory / filename
                    evidence.write_bytes(filename.encode())
                    evidence_paths.append(evidence)
                    capture_attachment(
                        cog._case_store,
                        appended.case.case_id,
                        appended.message.sequence,
                        position,
                        evidence,
                    )
                snapshot = cog._case_store.get_case(appended.case.case_id)
                tp = next(item for item in snapshot.attachments if item.position == 0)
                fp = next(item for item in snapshot.attachments if item.position == 1)
                cog._case_store.apply_attachment_decisions(
                    appended.case.case_id,
                    {tp.key: "true_positive", fp.key: "false_positive"},
                    99,
                    datetime.now(timezone.utc),
                )
                copied = []

                async def copy_sample(batch, source_path, decision):
                    self.assertTrue(source_path.exists())
                    copied.append((source_path.read_bytes(), decision, batch.moderator_id))

                honeypot.imagescan.SampleBatch.add_file = copy_sample
                cog._case_review_rerender = mock.AsyncMock()

                await cog.resolve_detection_case(
                    appended.case.case_id, "ban", moderator_id=99
                )

                self.assertCountEqual(
                    copied,
                    [
                        (b"tp.png", "true_positive", 99),
                        (b"fp.png", "false_positive", 99),
                    ],
                )
                self.assertTrue(all(not path.exists() for path in evidence_paths))
                compacted = cog._case_store.get_case(appended.case.case_id)
                self.assertEqual(compacted.messages, ())
                self.assertEqual(compacted.attachments, ())
                self.assertEqual(compacted.operations, ())

    async def test_red_requester_scope_preserves_ordinary_user_case_and_evidence(self):
        for requester in ("user", "user_strict", "owner", "discord_deleted_user"):
            with self.subTest(requester=requester), TemporaryDirectory() as directory:
                with _isolated_honeypot_modules(Path(directory)) as honeypot:
                    cog = honeypot.Honeypot(_Bot(), _operational_support())
                    await cog._message_registry.initialize()
                    target = self._append_case(honeypot, cog, user_id=20, message_id=40)
                    evidence_root = (cog._detection_case_files_path
                                     / str(target.case.guild_id) / target.case.case_id)
                    evidence_root.mkdir(parents=True)
                    evidence = evidence_root / "retained.png"
                    evidence.write_bytes(b"operational evidence")
                    before = cog._case_store.get_case(target.case.case_id)
                    cog._joinwatch_verification.redact_user_context = mock.AsyncMock()
                    cog._joinwatch_verification.delete_user_data = mock.AsyncMock()
                    forget = mock.patch.object(cog._message_registry, "forget_user",
                                               wraps=cog._message_registry.forget_user)
                    with forget as forget_user:
                        await cog.red_delete_data_for_user(requester=requester, user_id=20)
                    if requester in {"user", "user_strict"}:
                        current = cog._case_store.get_case(target.case.case_id)
                        self.assertEqual(current.case, before.case)
                        self.assertEqual(current.messages, before.messages)
                        self.assertEqual(current.operations, before.operations)
                        self.assertEqual(evidence.read_bytes(), b"operational evidence")
                        forget_user.assert_not_awaited()
                        cog._joinwatch_verification.redact_user_context.assert_awaited_once_with(20)
                        cog._joinwatch_verification.delete_user_data.assert_not_awaited()
                        self.assertIsNone(cog._case_store.get_case_deletion_job(target.case.case_id))
                    else:
                        self.assertIsNone(cog._case_store.get_case(target.case.case_id))
                        self.assertFalse(evidence_root.exists())
                        forget_user.assert_awaited_once_with(20)
                        cog._joinwatch_verification.delete_user_data.assert_awaited_once_with(20)
                        cog._joinwatch_verification.redact_user_context.assert_not_awaited()

    async def test_unknown_data_requester_does_not_erase_operational_case(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            cog = honeypot.Honeypot(_Bot(), _operational_support())
            target = self._append_case(honeypot, cog, user_id=20, message_id=40)
            before = cog._case_store.get_case(target.case.case_id)
            with self.assertRaisesRegex(ValueError, "Unsupported"):
                await cog.red_delete_data_for_user(requester="unexpected", user_id=20)
            self.assertEqual(cog._case_store.get_case(target.case.case_id), before)

    async def test_user_data_deletion_removes_cases_and_case_files(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                await cog._message_registry.initialize()
                target = self._append_case(honeypot, cog, user_id=20, message_id=40)
                retained = self._append_case(honeypot, cog, user_id=21, message_id=41)
                target_directory = (
                    cog._detection_case_files_path
                    / str(target.case.guild_id)
                    / target.case.case_id
                )
                retained_directory = (
                    cog._detection_case_files_path
                    / str(retained.case.guild_id)
                    / retained.case.case_id
                )
                target_directory.mkdir(parents=True)
                retained_directory.mkdir(parents=True)
                (target_directory / "target.png").write_bytes(b"target")
                retained_evidence = retained_directory / "retained.png"
                retained_evidence.write_bytes(b"retained")

                delete_user_data = getattr(cog, "red_delete_data_for_user", None)
                if delete_user_data is None:
                    self.fail("Red user-data deletion hook is missing")
                await delete_user_data(
                    requester="discord_deleted_user", user_id=20
                )

                self.assertIsNone(cog._case_store.get_case(target.case.case_id))
                self.assertIsNotNone(cog._case_store.get_case(retained.case.case_id))
                self.assertFalse(target_directory.exists())
                self.assertTrue(retained_evidence.exists())

    async def test_user_data_deletion_removes_the_remote_case_workspace(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                bot = _Bot()
                cog = honeypot.Honeypot(bot, _operational_support())
                await cog._message_registry.initialize()
                target = self._append_case(honeypot, cog, user_id=20, message_id=40)
                cog._case_store.activate_projection_endpoint(
                    target.case.case_id,
                    parent_channel_id=50,
                    summary_message_id=60,
                    thread_id=60,
                    projected_revision=1,
                    verified_at=datetime.now(timezone.utc),
                )
                thread = SimpleNamespace(delete=mock.AsyncMock())
                summary = SimpleNamespace(
                    id=60,
                    fetch_thread=mock.AsyncMock(return_value=thread),
                    delete=mock.AsyncMock(),
                )
                parent = SimpleNamespace(
                    fetch_message=mock.AsyncMock(return_value=summary)
                )
                guild = SimpleNamespace(
                    get_channel=lambda channel_id: parent if channel_id == 50 else None,
                    get_thread=lambda _channel_id: None,
                )
                bot.get_guild = lambda guild_id: guild if guild_id == 10 else None

                await cog.red_delete_data_for_user(
                    requester="discord_deleted_user", user_id=20
                )

                thread.delete.assert_awaited_once()
                summary.delete.assert_awaited_once()
                self.assertIsNone(cog._case_store.get_case(target.case.case_id))

    async def test_remote_deletion_failure_keeps_only_a_minimal_retry_job(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                bot = _Bot()
                cog = honeypot.Honeypot(bot, _operational_support())
                await cog._message_registry.initialize()
                target = self._append_case(honeypot, cog, user_id=20, message_id=40)
                cog._case_store.activate_projection_endpoint(
                    target.case.case_id,
                    parent_channel_id=50,
                    summary_message_id=60,
                    thread_id=60,
                    projected_revision=1,
                    verified_at=datetime.now(timezone.utc),
                )
                thread = SimpleNamespace(
                    delete=mock.AsyncMock(
                        side_effect=[honeypot.discord.Forbidden(), None]
                    )
                )
                summary = SimpleNamespace(
                    id=60,
                    fetch_thread=mock.AsyncMock(return_value=thread),
                    delete=mock.AsyncMock(),
                )
                parent = SimpleNamespace(
                    fetch_message=mock.AsyncMock(return_value=summary)
                )
                guild = SimpleNamespace(
                    get_channel=lambda channel_id: parent if channel_id == 50 else None,
                    get_thread=lambda _channel_id: None,
                )
                bot.get_guild = lambda guild_id: guild if guild_id == 10 else None

                with self.assertRaises(honeypot.discord.Forbidden):
                    await cog.red_delete_data_for_user(
                        requester="discord_deleted_user", user_id=20
                    )

                self.assertIsNone(cog._case_store.get_case(target.case.case_id))
                job = cog._case_store.get_case_deletion_job(target.case.case_id)
                self.assertIsNotNone(job)
                self.assertFalse(job.remote_deleted)
                self.assertTrue(job.local_deleted)
                self.assertTrue(job.rows_deleted)
                self.assertFalse(hasattr(job, "user_id"))
                counts = cog._case_store.operational_counts(
                    10,
                    datetime.now(timezone.utc),
                    datetime.now(timezone.utc) - timedelta(minutes=5),
                )
                self.assertEqual(counts["privacy_deletion_jobs"], 1)

                await honeypot.review_publication._retry_detection_case_deletions(cog)

                self.assertEqual(thread.delete.await_count, 2)
                summary.delete.assert_awaited_once()
                self.assertIsNone(
                    cog._case_store.get_case_deletion_job(target.case.case_id)
                )
                counts = cog._case_store.operational_counts(
                    10,
                    datetime.now(timezone.utc),
                    datetime.now(timezone.utc) - timedelta(minutes=5),
                )
                self.assertEqual(counts["privacy_deletion_jobs"], 0)

    async def test_user_data_deletion_retries_filesystem_before_removing_personal_rows(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                await cog._message_registry.initialize()
                target = self._append_case(honeypot, cog, user_id=20, message_id=40)
                target_directory = (
                    cog._detection_case_files_path
                    / str(target.case.guild_id)
                    / target.case.case_id
                )
                target_directory.mkdir(parents=True)
                evidence = target_directory / "target.png"
                evidence.write_bytes(b"target")

                with mock.patch.object(
                    honeypot.review_publication.shutil, "rmtree", side_effect=OSError("busy")
                ):
                    with self.assertRaises(OSError):
                        await cog.red_delete_data_for_user(
                            requester="discord_deleted_user", user_id=20
                        )

                self.assertIsNotNone(cog._case_store.get_case(target.case.case_id))
                job = cog._case_store.get_case_deletion_job(target.case.case_id)
                self.assertIsNotNone(job)
                self.assertFalse(job.local_deleted)
                self.assertFalse(job.rows_deleted)
                self.assertTrue(evidence.exists())

                await cog.red_delete_data_for_user(
                    requester="discord_deleted_user", user_id=20
                )

                self.assertIsNone(cog._case_store.get_case(target.case.case_id))
                self.assertFalse(target_directory.exists())
                self.assertIsNone(
                    cog._case_store.get_case_deletion_job(target.case.case_id)
                )

    async def test_guild_data_deletion_removes_only_that_guilds_cases_and_files(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                await cog._message_registry.initialize()
                target = self._append_case(
                    honeypot, cog, guild_id=10, user_id=20, message_id=40
                )
                retained = self._append_case(
                    honeypot, cog, guild_id=11, user_id=20, message_id=41
                )
                target_directory = (
                    cog._detection_case_files_path
                    / str(target.case.guild_id)
                    / target.case.case_id
                )
                retained_directory = (
                    cog._detection_case_files_path
                    / str(retained.case.guild_id)
                    / retained.case.case_id
                )
                target_directory.mkdir(parents=True)
                retained_directory.mkdir(parents=True)
                (target_directory / "target.png").write_bytes(b"target")
                retained_evidence = retained_directory / "retained.png"
                retained_evidence.write_bytes(b"retained")

                guild_remove_listener = getattr(cog, "on_guild_remove", None)
                if guild_remove_listener is None:
                    self.fail("Guild removal listener is missing")
                self.assertTrue(
                    getattr(type(cog).on_guild_remove, "__cog_listener__", False)
                )
                await guild_remove_listener(SimpleNamespace(id=10))

                self.assertIsNone(cog._case_store.get_case(target.case.case_id))
                self.assertIsNotNone(cog._case_store.get_case(retained.case.case_id))
                self.assertFalse(target_directory.exists())
                self.assertTrue(retained_evidence.exists())
