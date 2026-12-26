"""File and database consistency through the image-scan commands."""

import base64
import io
import json
import sqlite3
import unittest
import zipfile
from contextlib import ExitStack, closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from tests.harness import _Bot, _isolated_honeypot_modules, _operational_support, moderator_context

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
    "AAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class ImageScanFileTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.directory = Path(stack.enter_context(TemporaryDirectory()))
        self.honeypot = stack.enter_context(_isolated_honeypot_modules(self.directory))
        self.cog = self.honeypot.Honeypot(_Bot(), _operational_support())
        self.store = self.cog._imagescan_store
        await self.cog._init_imagescan_store()
        self.addAsyncCleanup(self.store.close)

    async def import_zip(self, guild_id, name="image.png"):
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w") as archive:
            archive.writestr(name, PNG)
        ctx = moderator_context(guild=SimpleNamespace(id=guild_id), send=mock.AsyncMock())
        ctx.message = SimpleNamespace(attachments=[SimpleNamespace(
            filename="images.zip", url="file.zip", read=mock.AsyncMock(return_value=stream.getvalue())
        )])
        await self.cog.imagescan_import_tp_zip(ctx)
        self.assertIn("Added 1", ctx.send.return_value.edit.await_args.kwargs["content"])
        return self.store.rows(guild_id)[0]

    async def test_same_zip_can_be_imported_in_two_guilds(self):
        first = await self.import_zip(10)
        second = await self.import_zip(11)
        self.assertNotEqual(first["sample_id"], second["sample_id"])
        self.assertNotEqual(first["file_path"], second["file_path"])

    async def test_retired_upload_does_not_block_reimport_or_lose_its_file(self):
        name = "a" * 250 + ".png"
        first = await self.import_zip(10, name)
        self.store.deactivate(10, first["sample_id"])
        path = Path(first["file_path"])
        equivalent = path.parent / ".." / path.parent.name / path.name
        self.store.update_file(10, first["sample_id"], str(equivalent), len(PNG))
        second = await self.import_zip(10, name)
        self.assertNotEqual(first["sample_id"], second["sample_id"])
        self.assertNotEqual(first["file_path"], second["file_path"])
        exported = await self.dump()
        rows = [json.loads(line) for line in exported["samples.jsonl"].splitlines()]
        self.assertEqual({row["active"] for row in rows}, {True, False})
        self.assertEqual(len({row["file"] for row in rows}), 2)
        for row in rows:
            self.assertEqual(exported[row["file"]], PNG)

    async def test_remove_reports_pending_file_cleanup_after_commit(self):
        sample = await self.import_zip(10)
        ctx = moderator_context(guild=SimpleNamespace(id=10), send=mock.AsyncMock())
        with mock.patch.object(Path, "unlink", side_effect=PermissionError):
            await self.cog.imagescan_remove(ctx, sample["sample_id"])
        self.assertEqual(self.store.rows(10), [])
        self.assertIn("Sample removed", ctx.send.await_args.args[0])
        self.assertIn("retry", ctx.send.await_args.args[0])
        self.assertIn("reload", ctx.send.await_args.args[0])
        exported = await self.dump()
        self.assertFalse(any(name.startswith("files/") for name in exported))

    async def test_retired_review_file_does_not_reject_the_next_review(self):
        source = self.directory / "image.png"
        source.write_bytes(PNG)
        for _ in range(2):
            async with self.honeypot.imagescan.SampleBatch(self.cog, 10, 99) as batch:
                await batch.add_file(source, "true_positive")
                self.assertEqual(await batch.publish(require_all=True), {"inserted": 1})
            self.store.deactivate(10, self.store.rows(10)[0]["sample_id"])
        files = {Path(row["file_path"]) for row in self.store.rows(10, include_inactive=True)}
        self.assertEqual(len(files), 2)
        self.assertTrue(all(path.read_bytes() == PNG for path in files))

    async def test_dump_includes_direct_guild_file_referenced_by_equivalent_path(self):
        guild = self.cog._imagescan_files_path / "10"
        guild.mkdir()
        (guild / "image.png").write_bytes(PNG)
        with closing(sqlite3.connect(self.store.database_path)) as db, db:
            db.execute("""
                INSERT INTO imagescan_events (
                    event_id, guild_id, user_id, channel_id, message_id,
                    message_jump_url, created_at, image_count
                ) VALUES ('1', '10', '1', '2', '3', 'url', 100, 1)
            """)
            db.execute("""
                INSERT INTO imagescan_files (event_id, file_index, filename, path, size, sha256)
                VALUES ('1', 0, 'image.png', ?, ?, 'abc')
            """, (str(guild / ".." / "10" / "image.png"), len(PNG)))
        exported = await self.dump()
        self.assertEqual(exported.get("files/10/image.png"), PNG)

    async def dump(self):
        ctx = moderator_context(
            guild=SimpleNamespace(id=10, default_role=object()),
            channel=SimpleNamespace(permissions_for=lambda _: SimpleNamespace(view_channel=False)),
            send=mock.AsyncMock(),
        )
        exported = {}

        def capture(path):
            with zipfile.ZipFile(path) as archive:
                exported.update({name: archive.read(name) for name in archive.namelist()})
            return mock.Mock()

        with mock.patch.object(self.honeypot.discord, "File", side_effect=capture):
            await self.cog.imagescan_dump(ctx)
        return exported
