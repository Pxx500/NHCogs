import asyncio
import importlib
import sys
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from tests.harness import _Bot, _isolated_honeypot_modules


class UserInputError(Exception):
    pass


class UserFeedbackCheckFailure(Exception):
    pass


class MissingRequiredArgument(UserInputError):
    pass


@contextmanager
def isolated_traffic(path):
    history = mock.Mock(
        health="capturing",
        start=mock.AsyncMock(),
        export=mock.AsyncMock(return_value=[]),
        close=mock.AsyncMock(),
        forget_guild=mock.AsyncMock(),
    )
    observer = mock.Mock(coverage="traced")
    with _isolated_honeypot_modules(path):
        commands = sys.modules["redbot.core"].commands
        commands.UserInputError = UserInputError
        commands.BadArgument = UserInputError
        commands.UserFeedbackCheckFailure = UserFeedbackCheckFailure
        commands.max_concurrency = mock.Mock(side_effect=lambda *a, **k: lambda function: function)
        commands.BucketType = SimpleNamespace(guild=object())
        with mock.patch.dict(
            sys.modules,
            {
                "NHCogs.traffic.history": SimpleNamespace(
                    TrafficHistory=mock.Mock(return_value=history), RETENTION_DAYS=14
                ),
                "NHCogs.traffic.transport": SimpleNamespace(
                    TrafficObserver=mock.Mock(return_value=observer)
                ),
            },
        ):
            traffic = importlib.import_module("NHCogs.traffic.cog")
            traffic.discord.TextChannel = TextChannel
            traffic.discord.File = File
            traffic.discord.Embed = Embed
            yield traffic, traffic.DiscordTraffic(_Bot()), history, observer


class TrafficCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_prefix_replies_to_a_limited_channel_leave_capacity_for_other_channels(self):
        with TemporaryDirectory() as directory:
            with isolated_traffic(Path(directory)) as (traffic, _, _, _):
                blocked = context(traffic.DiscordTraffic.traffic_export)
                free = context(traffic.DiscordTraffic.traffic_export)
                free.channel.id = blocked.channel.id + 1
                free.bot = blocked.bot
                route = f"POST /channels/{{channel_id}}/messages:{blocked.channel.id}"
                bucket = SimpleNamespace(remaining=0, expires=asyncio.get_running_loop().time() + 10)
                blocked.bot.http = SimpleNamespace(_bucket_hashes={}, _buckets={route: bucket})
                release = asyncio.Event()

                async def wait_for_discord(*_args, **_kwargs):
                    await release.wait()

                blocked.send.side_effect = wait_for_discord
                tasks = [
                    asyncio.create_task(traffic.send_command_feedback(blocked, "Busy"))
                    for _ in range(5)
                ]
                try:
                    await asyncio.sleep(0)
                    await asyncio.wait_for(traffic.send_command_feedback(free, "Ready"), timeout=1)
                    free.send.assert_awaited_once()
                    blocked.send.assert_not_awaited()
                finally:
                    release.set()
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)

    async def test_missing_export_argument_displays_all_forms_with_active_prefix(self):
        with TemporaryDirectory() as directory:
            with isolated_traffic(Path(directory)) as (traffic, cog, history, _):
                ctx = SimpleNamespace(
                    bot=SimpleNamespace(),
                    command=traffic.DiscordTraffic.traffic_export,
                    clean_prefix="?",
                    send=mock.AsyncMock(),
                )

                await cog.cog_command_error(ctx, MissingRequiredArgument())

                ctx.send.assert_awaited_once()
                response = ctx.send.await_args.args[0]
                self.assertIn("`?traffic export <hours>`", response)
                self.assertIn("`?traffic export <start_date> <start_time> <end_time>`", response)
                self.assertIn(
                    "`?traffic export <start_date> <start_time> <end_date> <end_time>`", response
                )
                self.assertIn("whole hours", response)
                self.assertIn("UTC", response)
                history.export.assert_not_awaited()


class File:
    def __init__(self, path):
        self.path = path
        self.fp = path.open("rb")

    def close(self):
        self.fp.close()


class TextChannel:
    def __init__(self, permissions):
        self.permissions = permissions

    def permissions_for(self, target):
        return self.permissions[target]


class Embed:
    def __init__(self, **options):
        self.fields = []
        self.description = options["description"]

    def add_field(self, *, name, value, inline):
        self.fields.append((name, value))


def context(command, *, public=False, moderator=True, text=True, attach=True):
    class Caller:
        id = 100

    author, default_role, bot_member = Caller(), object(), object()
    guild = SimpleNamespace(
        id=42,
        unavailable=False,
        default_role=default_role,
        me=bot_member,
        filesize_limit=512 * 1024,
    )
    perms = {
        author: SimpleNamespace(manage_messages=moderator),
        default_role: SimpleNamespace(view_channel=public),
        bot_member: SimpleNamespace(
            view_channel=True,
            send_messages=True,
            attach_files=attach,
            embed_links=True,
        ),
    }
    channel = TextChannel(perms) if text else SimpleNamespace(permissions_for=perms.__getitem__)
    channel.id = 200
    guild.get_channel_or_thread = {channel.id: channel}.get
    guild.get_member = {author.id: author}.get
    return SimpleNamespace(
        bot=SimpleNamespace(get_guild={guild.id: guild}.get),
        author=author,
        channel=channel,
        guild=guild,
        command=command,
        clean_prefix="?",
        send=mock.AsyncMock(),
    )


async def invoke(cog, ctx, *args):
    try:
        if await cog.cog_check(ctx):
            await ctx.command.callback(cog, ctx, *args)
    except (UserInputError, UserFeedbackCheckFailure) as error:
        await cog.cog_command_error(ctx, error)


class TrafficCommandBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def test_overview_exposes_all_export_forms_without_status_in_public(self):
        with TemporaryDirectory() as directory:
            with isolated_traffic(Path(directory)) as (traffic, cog, history, _):
                ctx = context(traffic.DiscordTraffic.traffic, public=True)

                await invoke(cog, ctx)

                ctx.send.assert_awaited_once()
                reply = ctx.send.await_args.kwargs
                ((_, commands),) = reply["embed"].fields
                self.assertIn("`?traffic status`", commands)
                self.assertIn(
                    "`?traffic export <hours> | <start_date> <start_time> <end_time> "
                    "| <start_date> <start_time> <end_date> <end_time>`",
                    commands,
                )
                self.assertFalse(reply["allowed_mentions"].everyone)
                history.export.assert_not_awaited()

    async def test_status_and_export_respect_private_channel_and_moderator_checks(self):
        with TemporaryDirectory() as directory:
            with isolated_traffic(Path(directory)) as (traffic, cog, history, _):
                for command in (
                    traffic.DiscordTraffic.traffic_status,
                    traffic.DiscordTraffic.traffic_export,
                ):
                    args = ("6h",) if command.name == "export" else ()
                    checks = (
                        ({"public": True}, "private server text channel"),
                        ({"text": False}, "private server text channel"),
                        ({"moderator": False}, "Manage Messages"),
                    )
                    for options, notice in checks:
                        with self.subTest(command=command.name, options=options):
                            ctx = context(command, **options)
                            await invoke(cog, ctx, *args)
                            ctx.send.assert_awaited_once()
                            self.assertIn(notice, ctx.send.await_args.args[0])
                history.export.assert_not_awaited()

    async def test_private_status_describes_capture_and_retention(self):
        with TemporaryDirectory() as directory:
            with isolated_traffic(Path(directory)) as (traffic, cog, _, observer):
                observer.coverage = "logical_only"
                await cog.cog_load()
                ctx = context(traffic.DiscordTraffic.traffic_status, attach=False)

                await invoke(cog, ctx)

                ctx.send.assert_awaited_once()
                content = ctx.send.await_args.args[0]
                self.assertIn("REST operations only", content)
                self.assertIn("Up to 14 days", content)
                self.assertIn("Gateway, webhook sends, interaction responses", content)
                self.assertFalse(ctx.send.await_args.kwargs["allowed_mentions"].users)

    async def test_export_needs_attach_files_before_reading_history(self):
        with TemporaryDirectory() as directory:
            with isolated_traffic(Path(directory)) as (traffic, cog, history, _):
                ctx = context(traffic.DiscordTraffic.traffic_export, attach=False)

                await invoke(cog, ctx, "6h")

                ctx.send.assert_awaited_once()
                self.assertIn("Attach Files", ctx.send.await_args.args[0])
                history.export.assert_not_awaited()

    async def test_export_normalizes_bounds_and_uploads_bounded_guild_files(self):
        with TemporaryDirectory() as directory:
            with isolated_traffic(Path(directory)) as (traffic, cog, history, _):
                ctx = context(traffic.DiscordTraffic.traffic_export)
                uploaded = []

                async def export(guild_id, start, end, folder, *limits):
                    self.assertEqual(guild_id, ctx.guild.id)
                    self.assertEqual(start, datetime(2024, 1, 1, 12, tzinfo=timezone.utc))
                    self.assertEqual(end, start + timedelta(hours=1))
                    self.assertEqual(limits, (ctx.guild.filesize_limit - 64 * 1024, 3))
                    part = folder / "history.csv"
                    part.write_bytes(b"test,csv\n")  # noqa: ASYNC240
                    return [part]

                async def send(*, files, allowed_mentions):
                    self.assertEqual(len(files), 1)
                    self.assertEqual(files[0].fp.read(), b"test,csv\n")
                    self.assertFalse(allowed_mentions.users)
                    uploaded.extend(files)

                history.export.side_effect = export
                ctx.send.side_effect = send

                await invoke(cog, ctx, "2024-01-01", "12:00", "13:00")

                ctx.send.assert_awaited_once()
                self.assertTrue(uploaded[0].fp.closed)
                self.assertFalse(uploaded[0].path.parent.exists())  # noqa: ASYNC240

    async def test_export_uses_explicit_end_date_for_a_window_crossing_midnight(self):
        with TemporaryDirectory() as directory:
            with isolated_traffic(Path(directory)) as (traffic, cog, history, _):
                ctx = context(traffic.DiscordTraffic.traffic_export)

                await invoke(cog, ctx, "2024-01-01", "23:50", "2024-01-02", "00:10")

                history.export.assert_awaited_once()
                _, start, end, *_ = history.export.await_args.args
                self.assertEqual(start, datetime(2024, 1, 1, 23, 50, tzinfo=timezone.utc))
                self.assertEqual(end, datetime(2024, 1, 2, 0, 10, tzinfo=timezone.utc))

    async def test_export_rejects_bad_windows_and_keeps_failures_private(self):
        with TemporaryDirectory() as directory:
            with isolated_traffic(Path(directory)) as (traffic, cog, history, _):
                command = traffic.DiscordTraffic.traffic_export
                invalid = (
                    ("0h",),
                    ("337h",),
                    ("2024-01-01", "00:00"),
                    ("2024-01-01T00:00:00Z", "2024-01-01T01:00:00Z"),
                    ("2024-01-01", "23:50", "00:10"),
                    ("2024-01-01", "00:60", "02:00"),
                    ("2024-02-30", "00:00", "02:00"),
                    ("2024-01-01", "00:00", "2024-01-16", "00:00"),
                )
                for args in invalid:
                    with self.subTest(args=args):
                        ctx = context(command)
                        await invoke(cog, ctx, *args)
                        self.assertIn("`?traffic export <hours>`", ctx.send.await_args.args[0])
                history.export.assert_not_awaited()
                for error, notice in (
                    (ValueError("private diagnostic detail"), "3-file export limit"),
                    (RuntimeError("private diagnostic detail"), "could not be exported"),
                    (asyncio.TimeoutError(), "could not be exported"),
                    (None, "No traffic history"),
                ):
                    with self.subTest(error=error):
                        history.export.side_effect = error
                        ctx = context(command)
                        await invoke(cog, ctx, "6h")
                        ctx.send.assert_awaited_once()
                        response = ctx.send.await_args.args[0]
                        self.assertIn(notice, response)
                        self.assertNotIn("private diagnostic detail", response)
                _, start, end, *_ = history.export.await_args.args
                self.assertEqual(end - start, timedelta(hours=6))

    async def test_export_rechecks_channel_visibility_after_reading(self):
        with TemporaryDirectory() as directory:
            with isolated_traffic(Path(directory)) as (traffic, cog, history, _):
                ctx = context(traffic.DiscordTraffic.traffic_export)

                async def export(*args):
                    ctx.channel.permissions[ctx.guild.default_role].view_channel = True
                    return [Path("would-have-been-disclosed.csv")]

                history.export.side_effect = export
                await invoke(cog, ctx, "6h")

                ctx.send.assert_awaited_once()
                self.assertIn("private server text channel", ctx.send.await_args.args[0])

    async def test_observer_install_failure_closes_both_resources_once(self):
        with TemporaryDirectory() as directory:
            with isolated_traffic(Path(directory)) as (_, cog, history, observer):
                observer.install.side_effect = RuntimeError("installation failed")

                with self.assertRaises(RuntimeError):
                    await cog.cog_load()
                await cog.cog_unload()

                history.start.assert_awaited_once()
                observer.close.assert_called_once()
                history.close.assert_awaited_once()

    async def test_guild_departure_and_rejoin_apply_to_that_guild_only(self):
        with TemporaryDirectory() as directory:
            with isolated_traffic(Path(directory)) as (_, cog, history, _):
                await cog.on_guild_remove(SimpleNamespace(id=42))

                history.forget_guild.assert_awaited_once_with(42)

                await cog.on_guild_join(SimpleNamespace(id=42))

                history.allow_guild.assert_called_once_with(42)
