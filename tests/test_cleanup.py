import importlib.util
import sys
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from tests.harness import _Bot, _isolated_honeypot_modules, _operational_support
from tests.test_nhmoderation_cog import loaded_nhmoderation

CLEANUP_PATH = Path(__file__).parents[1] / "NHCogs" / "nhmoderation" / "cleanup.py"


@contextmanager
def loaded_cleanup(data_path):
    with _isolated_honeypot_modules(data_path) as honeypot:
        name = "cleanup_test_subject"
        spec = importlib.util.spec_from_file_location(name, CLEANUP_PATH)
        assert spec is not None
        assert spec.loader is not None
        cleanup = importlib.util.module_from_spec(spec)
        sys.modules[name] = cleanup
        try:
            spec.loader.exec_module(cleanup)
            yield honeypot, cleanup
        finally:
            sys.modules.pop(name)


class CleanupOrchestrationTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def record(honeypot, message_id, *, channel_id=20, pinned=False):
        return honeypot.MessageRecord(
            message_id=message_id,
            guild_id=10,
            channel_id=channel_id,
            author_id=30,
            created_at=datetime.now(timezone.utc),
            pinned=pinned,
            author_kind="member",
        )

    @staticmethod
    def context(channel):
        invocation = SimpleNamespace(id=999, delete=mock.AsyncMock())
        guild = SimpleNamespace(id=10, me=object())
        if not hasattr(channel, "id"):
            channel.id = 20
        channel.guild = guild
        channel.permissions_for = lambda member: SimpleNamespace(
            view_channel=True,
            manage_messages=True,
        )
        return SimpleNamespace(guild=guild, channel=channel, message=invocation, bot=_Bot())

    async def test_channel_cleanup_uses_registry_and_bulk_delete_without_history_fetch(self):
        with TemporaryDirectory() as directory:
            with loaded_cleanup(Path(directory)) as (honeypot, cleanup):
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                records = (self.record(honeypot, 101), self.record(honeypot, 102))
                cog._message_registry.recent_in_channel = mock.AsyncMock(return_value=records)
                cog._message_registry.forget_many = mock.AsyncMock()
                cog._message_registry.forget = mock.AsyncMock()
                partials = {
                    record.message_id: SimpleNamespace(id=record.message_id) for record in records
                }
                channel = SimpleNamespace(
                    get_partial_message=lambda message_id: partials[message_id],
                    delete_messages=mock.AsyncMock(),
                    history=mock.Mock(side_effect=AssertionError("history fetch forbidden")),
                )
                ctx = self.context(channel)

                result = await cleanup.cleanup_channel(cog.message_registry, ctx, 2)

                cog._message_registry.recent_in_channel.assert_awaited_once_with(
                    10,
                    20,
                    limit=2,
                    before_message_id=999,
                    since_utc=mock.ANY,
                )
                channel.delete_messages.assert_awaited_once_with(
                    tuple(partials.values()),
                    reason="Channel cleanup",
                )
                cog._message_registry.forget_many.assert_awaited_once_with((101, 102))
                ctx.message.delete.assert_awaited_once()
                deletions = cleanup.for_bot(ctx.bot).deletions
                self.assertEqual(await deletions.reason(frozenset({101, 102})), "Channel cleanup")
                self.assertEqual(await deletions.reason(999), "Channel cleanup")
                self.assertIsNone(await deletions.reason(101))
                self.assertEqual((result.requested, result.selected), (2, 2))
                self.assertEqual((result.deleted, result.failed), (2, 0))
                self.assertEqual(
                    result.public_message,
                    "Deleted 2 messages",
                )

    async def test_channel_cleanup_with_no_candidates_only_removes_invocation(self):
        with TemporaryDirectory() as directory:
            with loaded_cleanup(Path(directory)) as (honeypot, cleanup):
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog._message_registry.recent_in_channel = mock.AsyncMock(return_value=())
                cog._message_registry.forget = mock.AsyncMock()
                channel = SimpleNamespace(
                    delete_messages=mock.AsyncMock(),
                    get_partial_message=mock.Mock(),
                )
                ctx = self.context(channel)

                result = await cleanup.cleanup_channel(cog.message_registry, ctx, 10)

                channel.delete_messages.assert_not_awaited()
                ctx.message.delete.assert_awaited_once()
                self.assertEqual((result.requested, result.selected), (10, 0))
                self.assertEqual(
                    result.public_message,
                    "No messages deleted",
                )

    async def test_permission_failure_retains_candidates_and_reports_aggregate(self):
        with TemporaryDirectory() as directory:
            with loaded_cleanup(Path(directory)) as (honeypot, cleanup):
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                records = (self.record(honeypot, 101), self.record(honeypot, 102))
                cog._message_registry.recent_in_channel = mock.AsyncMock(return_value=records)
                cog._message_registry.forget = mock.AsyncMock()
                cog._message_registry.forget_many = mock.AsyncMock()
                channel = SimpleNamespace(
                    id=20,
                    delete_messages=mock.AsyncMock(),
                    get_partial_message=mock.Mock(),
                )
                ctx = self.context(channel)
                channel.permissions_for = lambda member: SimpleNamespace(
                    view_channel=True,
                    manage_messages=False,
                )

                result = await cleanup.cleanup_channel(cog.message_registry, ctx, 2)

                channel.delete_messages.assert_not_awaited()
                cog._message_registry.forget_many.assert_not_awaited()
                self.assertEqual((result.deleted, result.failed), (0, 2))

    async def test_stale_bulk_batch_falls_back_to_individual_outcomes(self):
        with TemporaryDirectory() as directory:
            with loaded_cleanup(Path(directory)) as (honeypot, cleanup):
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                records = (self.record(honeypot, 101), self.record(honeypot, 102))
                cog._message_registry.recent_in_channel = mock.AsyncMock(return_value=records)
                cog._message_registry.forget_many = mock.AsyncMock()
                cog._message_registry.forget = mock.AsyncMock()
                stale = honeypot.discord.HTTPException("stale batch")
                stale.status = 400
                missing = honeypot.discord.NotFound("already gone")
                partials = {
                    101: SimpleNamespace(id=101, delete=mock.AsyncMock()),
                    102: SimpleNamespace(id=102, delete=mock.AsyncMock(side_effect=missing)),
                }
                channel = SimpleNamespace(
                    get_partial_message=lambda message_id: partials[message_id],
                    delete_messages=mock.AsyncMock(side_effect=stale),
                )
                ctx = self.context(channel)

                result = await cleanup.cleanup_channel(cog.message_registry, ctx, 2)

                partials[101].delete.assert_awaited_once()
                partials[102].delete.assert_awaited_once()
                self.assertEqual(
                    (result.deleted, result.already_missing, result.failed),
                    (1, 1, 0),
                )
                self.assertEqual(
                    {call.args[0] for call in cog._message_registry.forget.await_args_list},
                    {101, 102, 999},
                )

    async def test_bulk_not_found_is_terminal_without_individual_retry(self):
        with TemporaryDirectory() as directory:
            with loaded_cleanup(Path(directory)) as (honeypot, cleanup):
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                records = (self.record(honeypot, 101), self.record(honeypot, 102))
                cog._message_registry.recent_in_channel = mock.AsyncMock(return_value=records)
                cog._message_registry.forget_many = mock.AsyncMock()
                cog._message_registry.forget = mock.AsyncMock()
                partials = {
                    record.message_id: SimpleNamespace(
                        id=record.message_id,
                        delete=mock.AsyncMock(),
                    )
                    for record in records
                }
                channel = SimpleNamespace(
                    get_partial_message=lambda message_id: partials[message_id],
                    delete_messages=mock.AsyncMock(
                        side_effect=honeypot.discord.NotFound("already gone")
                    ),
                )
                ctx = self.context(channel)

                result = await cleanup.cleanup_channel(cog.message_registry, ctx, 2)

                for partial in partials.values():
                    partial.delete.assert_not_awaited()
                cog._message_registry.forget_many.assert_awaited_once_with((101, 102))
                self.assertEqual(
                    (result.deleted, result.already_missing, result.failed),
                    (0, 2, 0),
                )

    def user_context(self):
        channels = {
            channel_id: SimpleNamespace(
                id=channel_id, is_private=lambda: False,
                get_partial_message=lambda message_id: SimpleNamespace(id=message_id),
                delete_messages=mock.AsyncMock(),
            )
            for channel_id in (20, 21, 22)
        }
        ctx = self.context(channels[20])
        ctx.author = SimpleNamespace(id=42)
        ctx.guild.default_role = object()
        ctx.guild.channels = list(channels.values())
        ctx.guild.threads = []
        ctx.guild.get_member = lambda member_id: ctx.author
        ctx.guild.get_channel_or_thread = channels.get
        for channel in channels.values():
            channel.guild = ctx.guild
            channel.permissions_for = lambda member, channel_id=channel.id: SimpleNamespace(
                view_channel=member is not ctx.guild.default_role or channel_id != 21,
                manage_messages=member is not ctx.author or channel_id != 22,
            )
        return ctx, channels

    async def test_user_cleanup_filters_private_and_unauthorized_channels_before_count(self):
        with TemporaryDirectory() as directory:
            with loaded_cleanup(Path(directory)) as (honeypot, cleanup):
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                registry = cog.message_registry
                await registry.initialize()
                for message_id, channel_id in ((100, 20), (200, 21), (300, 22)):
                    await registry.observe(self.record(honeypot, message_id, channel_id=channel_id))
                await registry.flush()
                ctx, channels = self.user_context()
                result = await cleanup.cleanup_user(registry, ctx, 30, 1)
                self.assertEqual((result.selected, result.deleted, result.failed), (1, 1, 0))
                self.assertEqual(channels[20].delete_messages.await_args.args[0][0].id, 100)
                channels[21].delete_messages.assert_not_awaited()
                channels[22].delete_messages.assert_not_awaited()
                self.assertEqual(
                    tuple(record.message_id for record in await registry.recent_by_author(10, 30)),
                    (300, 200),
                )
                self.assertEqual(await registry.recent_by_author(10, 30, channel_ids=()), ())

    async def test_user_cleanup_rechecks_access_at_discord_admission(self):
        with TemporaryDirectory() as directory:
            with loaded_cleanup(Path(directory)) as (honeypot, cleanup):
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                registry = cog.message_registry
                await registry.initialize()
                await registry.observe(self.record(honeypot, 100))
                await registry.flush()
                ctx, channels = self.user_context()
                gate = cleanup.for_bot(ctx.bot)

                async def revoke_and_run(priority, scope, request, *args, **kwargs):
                    channels[20].permissions_for = lambda member: SimpleNamespace(
                        view_channel=True, manage_messages=member is not ctx.author,
                    )
                    return await request(*args, **kwargs)

                with mock.patch.object(gate, "run_scoped", side_effect=revoke_and_run):
                    result = await cleanup.cleanup_user(registry, ctx, 30, 1)
                self.assertEqual((result.selected, result.deleted, result.failed), (0, 0, 0))
                channels[20].delete_messages.assert_not_awaited()

    async def test_after_cleanup_validates_boundary_and_uses_registry_range(self):
        with TemporaryDirectory() as directory:
            with loaded_cleanup(Path(directory)) as (honeypot, cleanup):
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                boundary = self.record(honeypot, 100)
                records = (self.record(honeypot, 200), self.record(honeypot, 300))
                cog._message_registry.get_in_channel = mock.AsyncMock(return_value=boundary)
                cog._message_registry.recent_in_channel = mock.AsyncMock(return_value=records)
                cog._message_registry.forget_many = mock.AsyncMock()
                cog._message_registry.forget = mock.AsyncMock()
                partials = {
                    record.message_id: SimpleNamespace(id=record.message_id) for record in records
                }
                channel = SimpleNamespace(
                    get_partial_message=lambda message_id: partials[message_id],
                    delete_messages=mock.AsyncMock(),
                    history=mock.Mock(side_effect=AssertionError("history fetch forbidden")),
                    fetch_message=mock.Mock(side_effect=AssertionError("fetch forbidden")),
                )
                ctx = self.context(channel)

                result = await cleanup.cleanup_after(cog.message_registry, ctx, 100)

                cog._message_registry.get_in_channel.assert_awaited_once_with(
                    10,
                    20,
                    100,
                    since_utc=mock.ANY,
                )
                cog._message_registry.recent_in_channel.assert_awaited_once_with(
                    10,
                    20,
                    limit=1001,
                    before_message_id=999,
                    after_message_id=100,
                    since_utc=mock.ANY,
                    exclude_pinned=True,
                )
                channel.delete_messages.assert_awaited_once()
                self.assertEqual((result.requested, result.selected), (2, 2))

    async def test_range_over_one_thousand_is_rejected_before_deletion(self):
        with TemporaryDirectory() as directory:
            with loaded_cleanup(Path(directory)) as (honeypot, cleanup):
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog._message_registry.get_in_channel = mock.AsyncMock(
                    return_value=self.record(honeypot, 100)
                )
                cog._message_registry.recent_in_channel = mock.AsyncMock(
                    return_value=tuple(
                        self.record(honeypot, message_id) for message_id in range(101, 1102)
                    )
                )
                channel = SimpleNamespace(
                    get_partial_message=mock.Mock(),
                    delete_messages=mock.AsyncMock(),
                )
                ctx = self.context(channel)

                with self.assertRaisesRegex(ValueError, "more than 1000"):
                    await cleanup.cleanup_after(cog.message_registry, ctx, 100)

                channel.delete_messages.assert_not_awaited()
                ctx.message.delete.assert_not_awaited()

    async def test_before_cleanup_uses_exclusive_boundary_and_can_include_pins(self):
        with TemporaryDirectory() as directory:
            with loaded_cleanup(Path(directory)) as (honeypot, cleanup):
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog._message_registry.get_in_channel = mock.AsyncMock(
                    return_value=self.record(honeypot, 500)
                )
                records = (
                    self.record(honeypot, 300),
                    self.record(honeypot, 400, pinned=True),
                )
                cog._message_registry.recent_in_channel = mock.AsyncMock(return_value=records)
                cog._message_registry.forget_many = mock.AsyncMock()
                cog._message_registry.forget = mock.AsyncMock()
                channel = SimpleNamespace(
                    get_partial_message=lambda message_id: SimpleNamespace(id=message_id),
                    delete_messages=mock.AsyncMock(),
                )
                ctx = self.context(channel)

                result = await cleanup.cleanup_before(
                    cog.message_registry,
                    ctx,
                    500,
                    2,
                    delete_pinned=True,
                )

                cog._message_registry.recent_in_channel.assert_awaited_once_with(
                    10,
                    20,
                    limit=2,
                    before_message_id=500,
                    since_utc=mock.ANY,
                    exclude_pinned=False,
                )
                self.assertEqual((result.requested, result.selected), (2, 2))

    async def test_between_cleanup_rejects_reversed_boundaries_without_deleting(self):
        with TemporaryDirectory() as directory:
            with loaded_cleanup(Path(directory)) as (honeypot, cleanup):
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog._message_registry.get_in_channel = mock.AsyncMock()
                cog._message_registry.recent_in_channel = mock.AsyncMock()
                channel = SimpleNamespace(
                    get_partial_message=mock.Mock(),
                    delete_messages=mock.AsyncMock(),
                )
                ctx = self.context(channel)

                with self.assertRaisesRegex(ValueError, "older boundary must precede"):
                    await cleanup.cleanup_between(cog.message_registry, ctx, 500, 400)

                cog._message_registry.get_in_channel.assert_not_awaited()
                cog._message_registry.recent_in_channel.assert_not_awaited()
                channel.delete_messages.assert_not_awaited()

    async def test_missing_or_cross_channel_boundary_is_rejected_before_selection(self):
        with TemporaryDirectory() as directory:
            with loaded_cleanup(Path(directory)) as (honeypot, cleanup):
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog._message_registry.get_in_channel = mock.AsyncMock(return_value=None)
                cog._message_registry.recent_in_channel = mock.AsyncMock()
                ctx = self.context(SimpleNamespace())

                with self.assertRaisesRegex(ValueError, "not retained in this channel"):
                    await cleanup.cleanup_after(cog.message_registry, ctx, 500)

                cog._message_registry.recent_in_channel.assert_not_awaited()
                ctx.message.delete.assert_not_awaited()

    async def test_exactly_one_thousand_records_use_ten_bulk_batches(self):
        with TemporaryDirectory() as directory:
            with loaded_cleanup(Path(directory)) as (honeypot, cleanup):
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog._message_registry.get_in_channel = mock.AsyncMock(
                    return_value=self.record(honeypot, 100)
                )
                records = tuple(
                    self.record(honeypot, message_id) for message_id in range(101, 1101)
                )
                cog._message_registry.recent_in_channel = mock.AsyncMock(return_value=records)
                cog._message_registry.forget_many = mock.AsyncMock()
                cog._message_registry.forget = mock.AsyncMock()
                channel = SimpleNamespace(
                    get_partial_message=lambda message_id: SimpleNamespace(id=message_id),
                    delete_messages=mock.AsyncMock(),
                )
                ctx = self.context(channel)

                result = await cleanup.cleanup_after(cog.message_registry, ctx, 100)

                self.assertEqual(channel.delete_messages.await_count, 10)
                self.assertTrue(
                    all(
                        len(call.args[0]) == 100 for call in channel.delete_messages.await_args_list
                    )
                )
                self.assertEqual((result.selected, result.deleted), (1000, 1000))


class CleanupCommandAdapterTests(unittest.IsolatedAsyncioTestCase):
    async def test_cleanup_commands_reject_members_without_manage_messages(self):
        def moderator_context(manage_messages):
            return SimpleNamespace(
                is_red_mod=False,
                is_red_admin=False,
                author=SimpleNamespace(guild_permissions=SimpleNamespace(
                    manage_messages=manage_messages, administrator=False,
                )),
            )

        with loaded_nhmoderation() as module:
            root = module.NHModeration.cleanup
            for command in (root, *root.commands):
                self.assertFalse(await command.can_run(moderator_context(False)))
                self.assertTrue(await command.can_run(moderator_context(True)))
            before = next(command for command in root.commands if command.name == "before")
            self.assertEqual(before.usage, "[message_id] <count> [delete_pinned]")

    async def test_cleanup_commands_use_the_honeypot_registry(self):
        with loaded_nhmoderation() as module:
            registry = object()
            bot = SimpleNamespace(get_cog=lambda name: SimpleNamespace(message_registry=registry))
            cog = module.NHModeration(bot, _operational_support())
            ctx = SimpleNamespace(
                bot=bot, send=mock.AsyncMock(),
                message=SimpleNamespace(reference=SimpleNamespace(message_id=12345678901234567)),
            )
            result = SimpleNamespace(public_message="sanitized result")
            with (mock.patch.object(module.cleanup_operations, "cleanup_user", return_value=result) as operation,
                  mock.patch.object(module, "expire_message") as expire):
                await module.NHModeration.cleanup_user.callback(cog, ctx, 123456, 10)
                operation.assert_awaited_once_with(registry, ctx, 123456, 10)
            self.assertEqual(ctx.send.await_args.args, ("sanitized result",))
            expire.assert_called_once_with(bot, ctx.send.return_value, 10)

            with mock.patch.object(module.cleanup_operations, "cleanup_after", return_value=result) as operation:
                await module.NHModeration.cleanup_after.callback(cog, ctx)
                operation.assert_awaited_once_with(registry, ctx, 12345678901234567, delete_pinned=False)
            with mock.patch.object(module.cleanup_operations, "cleanup_before", return_value=result) as operation:
                await module.NHModeration.cleanup_before.callback(cog, ctx, arguments="25")
                operation.assert_awaited_once_with(registry, ctx, 12345678901234567, 25, delete_pinned=False)

    def test_after_without_a_boundary_shows_both_invocations(self):
        with loaded_nhmoderation() as module:
            ctx = SimpleNamespace(clean_prefix="!!", message=SimpleNamespace(reference=None))
            with self.assertRaises(module.commands.UserFeedbackCheckFailure) as raised:
                module.parse_after_arguments(ctx, "")
            self.assertIn("!!cleanup after <message_id> [delete_pinned]", str(raised.exception))
            self.assertIn("!!cleanup after [true|false]", str(raised.exception))

    def test_reply_boundaries_do_not_turn_numeric_tokens_into_pin_flags(self):
        with loaded_nhmoderation() as module:
            ctx = SimpleNamespace(
                message=SimpleNamespace(reference=SimpleNamespace(message_id=12345678901234567)),
                clean_prefix="!",
            )
            explicit = 23456789012345678
            self.assertEqual(module.parse_before_arguments(ctx, f"{explicit} 1"), (explicit, 1, False))
            self.assertEqual(module.parse_after_arguments(ctx, "true"),
                             (12345678901234567, True))
            self.assertEqual(module.parse_after_arguments(ctx, f"{explicit} 1"), (explicit, True))
            with self.assertRaisesRegex(module.commands.UserFeedbackCheckFailure, "valid message ID"):
                module.parse_after_arguments(ctx, "1")

    async def test_cleanup_rejects_out_of_range_count(self):
        with TemporaryDirectory() as directory:
            with loaded_cleanup(Path(directory)) as (honeypot, cleanup):
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                with self.assertRaisesRegex(ValueError, "between 1 and 1000"):
                    await cleanup.cleanup_channel(cog.message_registry, SimpleNamespace(), 1001)
