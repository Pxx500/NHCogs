import asyncio
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock
from zipfile import ZipFile

from tests.harness import _isolated_honeypot_modules
from tests.test_research_dump import BOT, LogChannel, message
from tests.test_settings_commands import _OverviewEmbed, _registered_command_tree


def context(*, public=False, source_permissions=True, attach_files=True):
    guild = SimpleNamespace(
        id=10, me=object(), default_role=object(), filesize_limit=100_000, roles=[]
    )
    ctx = SimpleNamespace(
        guild=guild,
        clean_prefix="??",
        channel=SimpleNamespace(
            id=40,
            permissions_for=lambda role: SimpleNamespace(
                view_channel=public if role is guild.default_role else True,
                attach_files=attach_files,
            ),
        ),
        send=mock.AsyncMock(return_value=SimpleNamespace(id=500, edit=mock.AsyncMock())),
    )
    moderation = LogChannel(20, [message(1, 5, {"title": "Case #7571 | Ban 🔨"})])
    members = LogChannel(30, [])
    for channel in (moderation, members):
        channel.guild = guild
        channel.permissions_for = lambda role: SimpleNamespace(
            view_channel=source_permissions,
            read_message_history=source_permissions,
        )
    guild.get_channel = {channel.id: channel for channel in (moderation, members)}.get
    return ctx, moderation, members


class ResearchDumpCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_flags_export_only_matching_messages_up_to_the_per_channel_limit(self):
        with (
            TemporaryDirectory() as directory,
            _isolated_honeypot_modules(Path(directory)) as honeypot,
            mock.patch.object(honeypot.discord, "TextChannel", LogChannel),
        ):
            cog = object.__new__(honeypot.Honeypot)
            cog.bot = SimpleNamespace(user=SimpleNamespace(id=BOT))
            cog._research_dump_jobs = {}
            ctx, source, _other = context()
            source.messages = [message(number, number, author_id=BOT if number % 2 else 42)
                               for number in range(1, 7)]
            delivered = []

            async def receive(*_args, **kwargs):
                if "file" in kwargs:
                    with ZipFile(kwargs["file"].fp) as archive:
                        delivered.extend(json.loads(line) for line in archive.read("channel-20.jsonl").splitlines())
                return SimpleNamespace(id=500, edit=mock.AsyncMock())

            ctx.send.side_effect = receive
            await honeypot.Honeypot.research_dump.callback(
                cog, ctx, arguments="20 --limit 2 --after 2026-09-01 --before 2026-09-02 --author 42"
            )
            self.assertEqual([record["message_id"] for record in delivered], ["6", "4"])

    async def test_forum_post_id_exports_starter_and_replies_even_when_archived(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            cog = object.__new__(honeypot.Honeypot)
            cog.bot = SimpleNamespace(user=SimpleNamespace(id=BOT), get_channel=lambda _id: None)
            cog._research_dump_jobs = {}
            for archived in (False, True):
                with self.subTest(archived=archived):
                    ctx, source, _ = context()
                    thread = LogChannel(50, [message(50, 1), message(51, 2)])
                    thread.guild = ctx.guild
                    thread.parent = honeypot.discord.ForumChannel()
                    thread.permissions_for = source.permissions_for
                    ctx.guild.get_thread = {}.get if archived else {50: thread}.get
                    ctx.guild.fetch_channel = mock.AsyncMock(return_value=thread)
                    delivered = []

                    async def receive(*args, delivered=delivered, status=ctx.send.return_value, **kwargs):
                        if "file" in kwargs:
                            with ZipFile(kwargs["file"].fp) as archive:
                                delivered.extend(json.loads(line)["message_id"]
                                                 for line in archive.read("channel-50.jsonl").splitlines())
                        return status

                    ctx.send.side_effect = receive
                    with (
                        mock.patch.object(honeypot.discord, "TextChannel", type("TextChannel", (), {})),
                        mock.patch.object(honeypot.discord, "Thread", LogChannel),
                    ):
                        await honeypot.Honeypot.research_dump.callback(cog, ctx, arguments="50")
                    self.assertEqual(delivered, ["50", "51"])

    async def test_unavailable_forum_post_rejects_the_whole_selection(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            cog = object.__new__(honeypot.Honeypot)
            cog.bot = SimpleNamespace(get_channel=lambda _id: None)
            for error in (honeypot.discord.InvalidData, honeypot.discord.Forbidden, honeypot.discord.NotFound):
                with self.subTest(error=error):
                    ctx, source, _ = context()
                    ctx.guild.fetch_channel = mock.AsyncMock(side_effect=error("unavailable"))
                    with mock.patch.object(honeypot.discord, "TextChannel", LogChannel):
                        await honeypot.Honeypot.research_dump.callback(cog, ctx, arguments="20 50")
                    self.assertFalse(source.history_calls)
                    self.assertTrue(ctx.send.await_args.args[0])
                    self.assertNotIn("file", ctx.send.await_args.kwargs)

    async def test_numeric_ids_export_one_or_many_channels(self):
        with (
            TemporaryDirectory() as directory,
            _isolated_honeypot_modules(Path(directory)) as honeypot,
            mock.patch.object(honeypot.discord, "TextChannel", LogChannel),
        ):
            cog = object.__new__(honeypot.Honeypot)
            cog.bot = SimpleNamespace(user=SimpleNamespace(id=BOT))
            cog._research_dump_jobs = {}
            for channel_ids in ([20], [20, 30, 40, 20]):
                with self.subTest(channel_ids=channel_ids):
                    ctx, first, second = context()
                    third = LogChannel(40, [message(3, 3)])
                    third.guild = ctx.guild
                    third.permissions_for = first.permissions_for
                    channels = {channel.id: channel for channel in (first, second, third)}
                    ctx.guild.get_channel = channels.get
                    await honeypot.Honeypot.research_dump.callback(
                        cog, ctx, arguments=" ".join(map(str, channel_ids))
                    )
                    self.assertEqual(
                        [channel_id for channel_id, channel in channels.items() if channel.history_calls],
                        list(dict.fromkeys(channel_ids)),
                    )
                    self.assertTrue(any("file" in call.kwargs for call in ctx.send.await_args_list))
                    self.assertIn("complete", ctx.send.return_value.edit.await_args.kwargs["content"])
                    self.assertEqual(cog._research_dump_jobs, {})

    async def test_progress_heartbeat_during_api_wait_and_cancel_stops_the_dump(self):
        with (
            TemporaryDirectory() as directory,
            _isolated_honeypot_modules(Path(directory)) as honeypot,
            mock.patch.object(honeypot.discord, "TextChannel", LogChannel),
        ):
            cog = object.__new__(honeypot.Honeypot)
            cog.bot = SimpleNamespace(user=SimpleNamespace(id=BOT))
            cog._research_dump_jobs = {}
            ctx, moderation, members = context()
            waiting = asyncio.Event()
            pulse = asyncio.Event()
            gate = asyncio.Event()

            async def history(**kwargs):
                waiting.set()
                await gate.wait()
                yield message(1, 1)

            async def observe_status(**kwargs):
                if "running" in kwargs["content"]:
                    pulse.set()

            moderation.history = history
            ctx.send.return_value.edit.side_effect = observe_status
            with mock.patch.object(honeypot, "RESEARCH_DUMP_PROGRESS_INTERVAL_SECONDS", 0):
                task = asyncio.create_task(
                    honeypot.Honeypot.research_dump.callback(cog, ctx, arguments="20 30")
                )
                try:
                    await asyncio.wait_for(waiting.wait(), 3)
                    try:
                        await asyncio.wait_for(pulse.wait(), 3)
                    except asyncio.TimeoutError:
                        pass
                    self.assertTrue(
                        pulse.is_set(),
                        "The progress message must update while a Discord read is waiting",
                    )
                finally:
                    cancel_ctx, _, _ = context()
                    await honeypot.Honeypot.research_cancel.callback(cog, cancel_ctx)
                    await asyncio.wait_for(task, 3)
            self.assertFalse(any("file" in call.kwargs for call in ctx.send.await_args_list))
            self.assertIn("cancelled", ctx.send.return_value.edit.await_args.kwargs["content"])
            self.assertEqual(os.listdir(directory), [])

    async def test_research_overview_uses_runtime_prefix_and_full_leaf_syntax(self):
        with (
            TemporaryDirectory() as directory,
            _isolated_honeypot_modules(Path(directory)) as honeypot,
        ):
            cog = object.__new__(honeypot.Honeypot)
            ctx, _, _ = context(public=True)
            ctx.command = _registered_command_tree(honeypot, honeypot.Honeypot.research)
            with mock.patch.object(honeypot.discord, "Embed", _OverviewEmbed):
                await honeypot.Honeypot.research.callback(cog, ctx)
            rendered = "\n".join(
                field.value
                for call in ctx.send.await_args_list
                for field in call.kwargs["embed"].fields
            )
            self.assertIn(
                "??honeypot research dump <channel_id> [channel_ids...]",
                rendered,
            )
            self.assertIn("??honeypot research cancel", rendered)
            self.assertEqual(honeypot.Honeypot.honeypot.has_permissions, {"manage_messages": True})
            self.assertIs(honeypot.Honeypot.research.parent, honeypot.Honeypot.honeypot)
            self.assertIs(honeypot.Honeypot.research_dump.parent, honeypot.Honeypot.research)

    async def test_bare_dump_shows_help_without_reading_history(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            cog = object.__new__(honeypot.Honeypot)
            ctx, source, _ = context()
            ctx.command = honeypot.Honeypot.research_dump
            ctx.send_help = mock.AsyncMock()
            await ctx.command.callback(cog, ctx)
            ctx.send_help.assert_awaited_once_with(ctx.command)
            ctx.send.assert_not_awaited()
            self.assertEqual(source.history_calls, [])

    async def test_unsafe_output_or_unavailable_sources_are_rejected_before_history(self):
        with (
            TemporaryDirectory() as directory,
            _isolated_honeypot_modules(Path(directory)) as honeypot,
            mock.patch.object(honeypot.discord, "TextChannel", LogChannel),
        ):
            cog = object.__new__(honeypot.Honeypot)
            cog.bot = SimpleNamespace(get_channel=lambda _id: None)
            cases = (
                {"public": True},
                {"source_permissions": False},
                {"attach_files": False},
                {"other_guild": True},
                {"missing_id": True},
            )
            for options in cases:
                with self.subTest(options=options):
                    other_guild = options.pop("other_guild", False)
                    missing_id = options.pop("missing_id", False)
                    ctx, moderation, members = context(**options)
                    if other_guild:
                        members.guild = SimpleNamespace(id=99)
                    channel_ids = [20, 9999 if missing_id else 30]
                    await honeypot.Honeypot.research_dump.callback(cog, ctx, arguments=" ".join(map(str, channel_ids)))
                    self.assertEqual(moderation.history_calls, [])
                    self.assertEqual(members.history_calls, [])
                    self.assertEqual(ctx.send.await_count, 1)
                    self.assertNotIn("file", ctx.send.await_args.kwargs)

    async def test_private_command_sends_archive_and_cleans_up_after_success(self):
        with (
            TemporaryDirectory() as directory,
            _isolated_honeypot_modules(Path(directory)) as honeypot,
            mock.patch.object(honeypot.discord, "TextChannel", LogChannel),
        ):
            cog = object.__new__(honeypot.Honeypot)
            cog.bot = SimpleNamespace(user=SimpleNamespace(id=BOT))
            cog._research_dump_jobs = {}
            ctx, moderation, members = context()
            files = []

            async def capture(*args, **kwargs):
                if "file" in kwargs:
                    files.append(Path(kwargs["file"].fp))
                    self.assertTrue(files[-1].is_file())
                return ctx.send.return_value

            ctx.send.side_effect = capture
            await honeypot.Honeypot.research_dump.callback(cog, ctx, arguments="20 30")
            self.assertEqual(len(files), 1)
            self.assertFalse(files[0].exists())
            self.assertEqual(cog._research_dump_jobs, {})
            self.assertIn("complete", ctx.send.return_value.edit.await_args.kwargs["content"])

    async def test_concurrent_run_is_rejected_and_failed_run_releases_its_slot(self):
        with (
            TemporaryDirectory() as directory,
            _isolated_honeypot_modules(Path(directory)) as honeypot,
            mock.patch.object(honeypot.discord, "TextChannel", LogChannel),
        ):
            cog = object.__new__(honeypot.Honeypot)
            cog.bot = SimpleNamespace(user=SimpleNamespace(id=BOT))
            cog._research_dump_jobs = {10: object()}
            ctx, moderation, members = context()
            await honeypot.Honeypot.research_dump.callback(cog, ctx, arguments="20 30")
            self.assertEqual(moderation.history_calls, [])

            cog._research_dump_jobs.clear()
            moderation.history = mock.Mock(side_effect=honeypot.discord.Forbidden("Denied"))
            with self.assertRaises(honeypot.discord.Forbidden):
                await honeypot.Honeypot.research_dump.callback(cog, ctx, arguments="20 30")
            self.assertEqual(cog._research_dump_jobs, {})
            self.assertFalse(any("file" in call.kwargs for call in ctx.send.await_args_list))
            self.assertEqual(os.listdir(directory), [])

    async def test_destination_becoming_public_during_scan_prevents_file_delivery(self):
        with (
            TemporaryDirectory() as directory,
            _isolated_honeypot_modules(Path(directory)) as honeypot,
            mock.patch.object(honeypot.discord, "TextChannel", LogChannel),
        ):
            cog = object.__new__(honeypot.Honeypot)
            cog.bot = SimpleNamespace(user=SimpleNamespace(id=BOT))
            cog._research_dump_jobs = {}
            ctx, moderation, members = context()
            history = moderation.history

            async def change_permissions(**kwargs):
                async for item in history(**kwargs):
                    ctx.channel.permissions_for = lambda role: SimpleNamespace(
                        view_channel=True, attach_files=True
                    )
                    yield item

            moderation.history = change_permissions
            await honeypot.Honeypot.research_dump.callback(cog, ctx, arguments="20 30")
            self.assertFalse(any("file" in call.kwargs for call in ctx.send.await_args_list))
            self.assertEqual(cog._research_dump_jobs, {})
