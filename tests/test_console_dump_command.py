"""The `consoledump` command surface: argument handling, the log dump
attachment and the owner-visible errors it reports.
"""

import asyncio
import importlib
import logging
import threading
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from tests.harness import _Bot, _isolated_honeypot_modules, _operational_support


@contextmanager
def _isolated_console_dump_modules(data_path: Path):
    with _isolated_honeypot_modules(data_path):
        yield importlib.import_module("NHCogs.consoledump.consoledump")


class ConsoleDumpCommandTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _context(
        console_dump,
        *,
        public=False,
        owner=True,
        text_channel=True,
        bot_can_upload=True,
    ):
        class TextChannel:
            id = 5
            mention = "#private-logs"

            def permissions_for(self, target):
                if target is author:
                    return SimpleNamespace(manage_messages=False, view_channel=True)
                if target is default_role:
                    return SimpleNamespace(view_channel=public)
                if target is bot_member:
                    return SimpleNamespace(
                        view_channel=bot_can_upload,
                        send_messages=bot_can_upload,
                        attach_files=bot_can_upload,
                    )
                raise AssertionError("unexpected permission target")

        class ThreadChannel:
            pass

        console_dump.discord.TextChannel = TextChannel
        console_dump.discord.Thread = ThreadChannel
        author = SimpleNamespace(id=12)
        default_role = object()
        bot_member = object()
        channel = TextChannel() if text_channel else ThreadChannel()
        guild = SimpleNamespace(
            default_role=default_role,
            get_channel=lambda _: channel,
            get_member=lambda _: author,
            me=bot_member,
            filesize_limit=50 * 1024 * 1024,
        )
        return SimpleNamespace(
            bot=SimpleNamespace(is_owner=mock.AsyncMock(return_value=owner)),
            author=author,
            clean_prefix="!!",
            channel=channel,
            guild=guild,
            send=mock.AsyncMock(),
        )

    async def test_missing_or_invalid_arguments_show_usage_without_reading_logs(self):
        with TemporaryDirectory() as directory, _isolated_console_dump_modules(Path(directory)) as console_dump:
            cog = console_dump.ConsoleDump(_Bot(), _operational_support())
            cog._console_log_buffer = SimpleNamespace(
                snapshot=mock.Mock(side_effect=AssertionError("Read logs before validating arguments"))
            )
            for args in ((), ("other", "1"), ("bot", "0"), ("honeypot", "25"), ("bot", "one"), ("bot", "1", "verbose")):
                with self.subTest(args=args):
                    ctx = self._context(console_dump)
                    await cog.console_dump(ctx, *args)
                    ctx.send.assert_awaited_once()
                    usage = ctx.send.await_args.args[0]
                    self.assertIn("!!consoledump <bot|honeypot> <hours 1-24>", usage)
                    self.assertIn("!!consoledump bot 2", usage)
                    self.assertIn("Level", usage)

    async def test_console_dump_requires_bot_ownership_even_for_moderators(self):
        with TemporaryDirectory() as directory, _isolated_console_dump_modules(Path(directory)) as module:
            ctx = self._context(module, owner=False)
            ctx.author.guild_permissions = SimpleNamespace(manage_messages=True)
            self.assertFalse(await module.ConsoleDump.console_dump.can_run(ctx))
            ctx.bot.is_owner.return_value = True
            ctx.author.guild_permissions.manage_messages = False
            self.assertTrue(await module.ConsoleDump.console_dump.can_run(ctx))

    async def test_console_dump_rechecks_ownership_before_upload(self):
        with TemporaryDirectory() as directory, _isolated_console_dump_modules(Path(directory)) as module:
            ctx = self._context(module)
            cog = module.ConsoleDump(ctx.bot, _operational_support())
            self.assertTrue(await module.ConsoleDump.console_dump.can_run(ctx))
            ctx.bot.is_owner.return_value = False
            await cog.console_dump(ctx, "bot", "1")
            ctx.send.assert_awaited_once()
            self.assertNotIn("file", ctx.send.await_args.kwargs)

    async def test_command_rejects_unauthorized_public_and_non_text_destinations(self):
        cases = (
            ({"public": True}, "visible to `@everyone`"),
            ({"text_channel": False}, "private text channel"),
        )
        with TemporaryDirectory() as directory:
            with _isolated_console_dump_modules(Path(directory)) as console_dump:
                cog = console_dump.ConsoleDump(_Bot(), _operational_support())
                cog._console_log_buffer = SimpleNamespace(snapshot=mock.Mock())
                for options, expected in cases:
                    with self.subTest(options=options):
                        ctx = self._context(console_dump, **options)
                        await cog.console_dump(ctx, "bot", "1")
                        self.assertIn(expected, ctx.send.await_args.args[0])
                cog._console_log_buffer.snapshot.assert_not_called()

    async def test_channel_becoming_public_while_upload_waits_suppresses_the_file(self):
        with TemporaryDirectory() as directory:
            with _isolated_console_dump_modules(Path(directory)) as console_dump:
                ctx = self._context(console_dump)
                cog = console_dump.ConsoleDump(_Bot(), _operational_support())
                started, release = asyncio.Event(), asyncio.Event()

                async def hold_channel():
                    started.set()
                    await release.wait()

                gate = console_dump.for_bot(ctx.bot)
                blocker = asyncio.create_task(gate.run_scoped(
                    console_dump.Priority.REPLY, ("messages", ctx.channel.id), hold_channel,
                ))
                await started.wait()
                upload = asyncio.create_task(cog.console_dump(ctx, "bot", "1"))
                try:
                    await asyncio.sleep(0)
                    ctx.send.assert_not_awaited()
                    ctx.guild.get_channel = lambda _: SimpleNamespace(
                        permissions_for=lambda _: SimpleNamespace(view_channel=True),
                    )
                finally:
                    release.set()
                    await blocker
                await upload
                ctx.send.assert_awaited_once()
                self.assertNotIn("file", ctx.send.await_args.kwargs)

    async def test_channel_deleted_before_upload_skips_the_send(self):
        with TemporaryDirectory() as directory:
            with _isolated_console_dump_modules(Path(directory)) as console_dump:
                ctx = self._context(console_dump)
                cog = console_dump.ConsoleDump(_Bot(), _operational_support())
                ctx.guild.get_channel = lambda _: None

                await cog.console_dump(ctx, "bot", "1")

                ctx.send.assert_not_awaited()

    async def test_valid_command_sends_one_sanitized_file_using_guild_limit(self):
        with TemporaryDirectory() as directory:
            with _isolated_console_dump_modules(Path(directory)) as console_dump:
                cog = console_dump.ConsoleDump(_Bot(), _operational_support())
                created_at = datetime.now(timezone.utc)
                cog._console_log_buffer.emit(
                    logging.LogRecord(
                        "red.test",
                        logging.INFO,
                        "/srv/info.py",
                        1,
                        "excluded-info",
                        (),
                        None,
                    )
                )
                error_record = logging.LogRecord(
                    "red.test",
                    logging.ERROR,
                    "/srv/error.py",
                    2,
                    "included-error Authorization: Bearer secret-value",
                    (),
                    None,
                )
                error_record.created = created_at.timestamp()
                cog._console_log_buffer.emit(error_record)
                ctx = self._context(console_dump)
                no_mentions = object()

                class File:
                    def __init__(self, stream, *, filename):
                        self.stream = stream
                        self.filename = filename

                console_dump.discord.File = File
                console_dump.discord.AllowedMentions = SimpleNamespace(
                    none=lambda: no_mentions
                )

                loop_thread = threading.get_ident()
                build = console_dump.build_log_dump

                def checked_build(*args, **kwargs):
                    self.assertNotEqual(threading.get_ident(), loop_thread)
                    return build(*args, **kwargs)

                with mock.patch.object(console_dump, "build_log_dump", checked_build):
                    await cog.console_dump(ctx, "BOT", "2", "ERROR")

                ctx.send.assert_awaited_once()
                sent = ctx.send.await_args.kwargs
                content = sent["file"].stream.getvalue().decode("utf-8")
                self.assertIn("included-error", content)
                self.assertIn("[REDACTED]", content)
                self.assertNotIn("secret-value", content)
                self.assertNotIn("excluded-info", content)
                self.assertTrue(sent["file"].filename.startswith("console-bot-2h-"))
                self.assertIs(sent["allowed_mentions"], no_mentions)

    async def test_cog_owns_root_log_handler_for_its_lifetime(self):
        with TemporaryDirectory() as directory:
            with _isolated_console_dump_modules(Path(directory)) as console_dump:
                cog = console_dump.ConsoleDump(_Bot(), _operational_support())
                root_logger = logging.getLogger()

                await cog.cog_load()
                await cog.cog_load()
                self.assertEqual(root_logger.handlers.count(cog._console_log_buffer), 1)

                await cog.cog_unload()
                self.assertNotIn(cog._console_log_buffer, root_logger.handlers)
