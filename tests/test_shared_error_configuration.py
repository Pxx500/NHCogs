import importlib
import inspect
import sys
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from tests.harness import _isolated_honeypot_modules, _OverviewEmbed
from tests.test_forum_autopin import FakeConfigRoot


@contextmanager
def shared_reporting():
    with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)):
        names = ("NHCogs.operational_support", "NHCogs.operational_errors", "NHCogs.command_overview")
        previous = {name: sys.modules.pop(name, None) for name in names}
        try:
            module = importlib.import_module("NHCogs.operational_support")
            for command in vars(module.OperationalSupport).values():
                if getattr(command, "kind", None) in {"command", "group"}:
                    command.short_doc = ""
                    command.signature = ""
            with mock.patch.object(module.Config, "get_conf", side_effect=lambda *a, **kw: FakeConfigRoot()), mock.patch.object(module.discord, "Embed", _OverviewEmbed):
                yield module
        finally:
            for name in names:
                sys.modules.pop(name, None)
                if previous[name] is not None:
                    sys.modules[name] = previous[name]


def restore_command_help(module):
    for command in vars(module.OperationalSupport).values():
        if getattr(command, "kind", None) not in {"command", "group"}:
            continue
        doc = (command.callback.__doc__ or "").strip()
        command.short_doc = doc.splitlines()[0] if doc else ""
        pieces = []
        for param in list(inspect.signature(command.callback).parameters.values())[2:]:
            if param.default is inspect.Parameter.empty:
                pieces.append(f"<{param.name}>")
            else:
                pieces.append(f"[{param.name}]")
        command.signature = " ".join(pieces)


def rendered_messages(ctx):
    parts = []
    for call in ctx.send.await_args_list:
        embed = call.kwargs.get("embed")
        if embed is None:
            continue
        if embed.description:
            parts.append(embed.description)
        parts.extend(field.value for field in embed.fields)
    return "\n".join(parts)


def context(module, *, public=False):
    default_role = object()
    member = SimpleNamespace(id=30, display_name="Maintainer", mention="<@30>")
    guild = SimpleNamespace(id=10, name="Test Guild", default_role=default_role, me=object())
    channel = SimpleNamespace(
        id=20, name="maintainer-errors", mention="<#20>", guild=guild,
        permissions_for=lambda role: SimpleNamespace(
            view_channel=public if role is default_role else True,
            send_messages=True, attach_files=True, manage_messages=role is member,
        ),
        send=mock.AsyncMock(),
    )
    guild.get_channel = lambda channel_id: channel if channel_id == channel.id else None
    guild.unavailable = False
    guild.get_channel_or_thread = guild.get_channel
    guild.get_member = lambda user_id: member if user_id == member.id else None
    bot = SimpleNamespace(is_owner=mock.AsyncMock(return_value=True), get_guild=lambda _id: guild, get_channel=guild.get_channel)
    ctx = SimpleNamespace(
        guild=guild, bot=bot, channel=channel, send=mock.AsyncMock(), clean_prefix="!",
        author=SimpleNamespace(id=member.id, guild_permissions=SimpleNamespace(manage_messages=True)),
        command=module.OperationalSupport.errors,
    )
    return ctx, member


class SharedErrorConfigurationTests(unittest.IsolatedAsyncioTestCase):
    async def test_set_commands_store_values_and_bare_groups_show_them(self):
        with shared_reporting() as module:
            ctx, member = context(module)
            support = module.OperationalSupport(ctx.bot)
            await module.OperationalSupport.error_channel_set.callback(support, ctx, ctx.channel)
            await module.OperationalSupport.error_maintainer_set.callback(support, ctx, "<@30>")
            self.assertEqual(await support.config.error_destination(), {"guild_id": 10, "channel_id": 20})
            self.assertEqual(await support.config.error_maintainer_id(), 30)
            ctx.clean_prefix = ">>"
            for command, value, usage in (
                (support.error_channel, "Test Guild / #maintainer-errors", "channel [channel|clear]"),
                (support.error_maintainer, "Maintainer", "maintainer [member|clear]"),
            ):
                with self.subTest(command=command.name):
                    ctx.send.reset_mock()
                    ctx.command = command
                    await command.callback(support, ctx)
                    ctx.send.assert_awaited_once()
                    reply = ctx.send.await_args.kwargs
                    self.assertEqual(
                        [field.value for field in reply["embed"].fields],
                        [value, f"`>>nhcogs errors {usage}`"],
                    )
                    self.assertFalse(any(vars(reply["allowed_mentions"]).values()))

    async def test_errors_overview_lists_nullable_commands_and_clear_updates_settings(self):
        with shared_reporting() as module:
            restore_command_help(module)
            ctx, member = context(module)
            support = module.OperationalSupport(ctx.bot)
            await module.OperationalSupport.errors.callback(support, ctx)
            rendered = rendered_messages(ctx)
            self.assertIn(
                "`!nhcogs errors channel [channel|clear]` - Show, set, or clear the shared private error channel",
                rendered,
            )
            self.assertIn(
                "`!nhcogs errors maintainer [member|clear]` - Show, set, or clear the error maintainer",
                rendered,
            )

            ctx.send.reset_mock()
            ctx.command = module.OperationalSupport.error_channel
            await module.OperationalSupport.error_channel.callback(support, ctx, "clear")
            self.assertIsNone(await support.config.error_destination())
            self.assertEqual(ctx.send.await_args.args[0], "Error channel cleared")

            with self.assertRaisesRegex(
                module.commands.UserFeedbackCheckFailure,
                "Provide a user mention or user ID",
            ):
                await module.OperationalSupport.error_maintainer.callback(
                    support, ctx, "nope"
                )

            await module.OperationalSupport.error_maintainer.callback(support, ctx, "clear")
            self.assertIsNone(await support.config.error_maintainer_id())
            self.assertEqual(member.display_name, "Maintainer")

    async def test_maintainer_accepts_mention_or_digits_and_rejects_letters(self):
        with shared_reporting() as module:
            ctx, _member = context(module)
            support = module.OperationalSupport(ctx.bot)
            for token in ("set", "Maintainer", "12a", "<@set>"):
                with self.subTest(token=token):
                    with self.assertRaisesRegex(
                        module.commands.UserFeedbackCheckFailure,
                        "Provide a user mention or user ID",
                    ):
                        await module.OperationalSupport.error_maintainer.callback(
                            support, ctx, token
                        )
                    self.assertIsNone(await support.config.error_maintainer_id())

            await module.OperationalSupport.error_maintainer.callback(support, ctx, "30")
            self.assertEqual(await support.config.error_maintainer_id(), 30)
            ctx.send.reset_mock()
            await module.OperationalSupport.error_maintainer.callback(support, ctx, "99")
            ctx.send.reset_mock()
            await module.OperationalSupport.error_maintainer.callback(support, ctx)
            self.assertEqual(ctx.send.await_args.kwargs["embed"].fields[0].value, "<@99>")
            await module.OperationalSupport.error_maintainer.callback(support, ctx, "clear")
            ctx.send.reset_mock()
            await module.OperationalSupport.error_maintainer.callback(support, ctx)
            self.assertEqual(
                ctx.send.await_args.kwargs["embed"].fields[0].value, "Not configured"
            )
            await module.OperationalSupport.error_maintainer.callback(support, ctx, "30")
            self.assertEqual(await support.config.error_maintainer_id(), 30)
            await module.OperationalSupport.error_maintainer.callback(support, ctx, "<@!30>")
            self.assertEqual(await support.config.error_maintainer_id(), 30)
            await module.OperationalSupport.error_maintainer_set.callback(
                support, ctx, "<@30>"
            )
            self.assertEqual(await support.config.error_maintainer_id(), 30)
            with self.assertRaisesRegex(
                module.commands.UserFeedbackCheckFailure,
                "Provide a user mention or user ID",
            ):
                await module.OperationalSupport.error_maintainer_set.callback(
                    support, ctx, "set"
                )
            self.assertEqual(await support.config.error_maintainer_id(), 30)
            await module.OperationalSupport.error_maintainer_set.callback(support, ctx, "clear")
            self.assertIsNone(await support.config.error_maintainer_id())

    async def test_public_overview_does_not_read_settings_and_cannot_change_them(self):
        with shared_reporting() as module:
            ctx, _member = context(module, public=True)
            support = module.OperationalSupport(ctx.bot)
            support.config = SimpleNamespace(guild=mock.Mock(side_effect=AssertionError("private read")))
            await module.OperationalSupport.errors.callback(support, ctx)
            support.config.guild.assert_not_called()
            with self.assertRaisesRegex(
                module.commands.UserFeedbackCheckFailure,
                "Run this command in a private moderator channel",
            ):
                await module.OperationalSupport.error_maintainer_set.callback(
                    support, ctx, "<@30>"
                )
            await module.OperationalSupport.error_channel.callback(support, ctx)
            support.config.guild.assert_not_called()
            self.assertEqual(
                ctx.send.await_args.args[0],
                "Run this command in a private moderator channel",
            )

    async def test_diagnostics_and_settings_require_the_bot_owner(self):
        with shared_reporting() as module:
            ctx, _ = context(module)
            for owner in (False, True):
                ctx.bot.is_owner.return_value = owner
                ctx.author.guild_permissions.manage_messages = not owner
                for command in (
                    module.OperationalSupport.nhcogs,
                    module.OperationalSupport.lag,
                    module.OperationalSupport.errors,
                    module.OperationalSupport.error_channel,
                    module.OperationalSupport.error_channel_set,
                    module.OperationalSupport.error_maintainer,
                    module.OperationalSupport.error_maintainer_set,
                ):
                    with self.subTest(owner=owner, command=command.qualified_name):
                        self.assertEqual(await command.can_run(ctx), owner)

    async def test_owner_selects_current_ticket_server_without_changing_other_settings(self):
        with shared_reporting() as module:
            ctx, _ = context(module)
            support = module.OperationalSupport(ctx.bot)
            ctx.command = module.OperationalSupport.githubtickets_server
            ctx.bot.is_owner.return_value = False
            self.assertFalse(await ctx.command.can_run(ctx))
            ctx.bot.is_owner.return_value = True
            self.assertTrue(await ctx.command.can_run(ctx))
            self.assertIsNone(await support.config.githubtickets_guild_id())
            ctx.clean_prefix = ">>"
            await ctx.command.callback(support, ctx)
            self.assertIn("Not configured", ctx.send.await_args.args[0])
            self.assertIn(">>nhcogs githubtickets here", ctx.send.await_args.args[0])
            await support.config.error_maintainer_id.set(73)
            await ctx.command.callback(support, ctx, "here")
            self.assertEqual(await support.config.githubtickets_guild_id(), ctx.guild.id)
            self.assertIn(ctx.guild.name, ctx.send.await_args.args[0])
            self.assertIn(">>reload NHCogs", ctx.send.await_args.args[0])
            with self.assertRaises(module.commands.UserFeedbackCheckFailure):
                await ctx.command.callback(support, ctx, "1234")
            await ctx.command.callback(support, ctx, "clear")
            self.assertIsNone(await support.config.githubtickets_guild_id())
            self.assertEqual(await support.config.error_maintainer_id(), 73)

    async def test_private_settings_recheck_owner_after_queueing(self):
        with shared_reporting() as module:
            ctx, _ = context(module)
            support = module.OperationalSupport(ctx.bot)
            ctx.command = module.OperationalSupport.githubtickets_server
            self.assertTrue(await ctx.command.can_run(ctx))
            ctx.bot.is_owner.return_value = False
            with self.assertRaises(module.commands.UserFeedbackCheckFailure):
                await ctx.command.callback(support, ctx)
            ctx.send.assert_not_awaited()

    async def test_server_selection_requires_a_private_channel(self):
        with shared_reporting() as module:
            ctx, _ = context(module, public=True)
            support = module.OperationalSupport(ctx.bot)
            with self.assertRaises(module.commands.UserFeedbackCheckFailure):
                await module.OperationalSupport.githubtickets_server.callback(support, ctx, "here")
            self.assertIsNone(await support.config.githubtickets_guild_id())

    async def test_global_destination_uses_its_own_permissions_and_maintainer(self):
        with shared_reporting() as module:
            ctx, maintainer = context(module)
            support = module.OperationalSupport(ctx.bot)
            other = SimpleNamespace(id=11, name="Other", default_role=object())
            ctx.bot.get_guild = {10: ctx.guild, 11: other}.get
            await support.error_channel_set(ctx, ctx.channel)
            await support.error_maintainer_set(ctx, "30")
            await support.send_technical_alert(other.id, "From another guild")
            ctx.channel.send.assert_awaited_once()
            self.assertEqual(ctx.channel.send.await_args.kwargs["allowed_mentions"].users, [maintainer])
            self.assertIn("Server: `Other` (`11`)", ctx.channel.send.await_args.args[0])
            ctx.channel.permissions_for = lambda role: SimpleNamespace(view_channel=role is ctx.guild.default_role)
            await support.send_technical_alert(other.id, "Now public")
            ctx.channel.send.assert_awaited_once()

    async def test_technical_alerts_share_private_destination_and_only_ping_maintainer(self):
        with shared_reporting() as module:
            ctx, member = context(module)
            support = module.OperationalSupport(ctx.bot)
            await module.OperationalSupport.error_channel_set.callback(support, ctx, ctx.channel)
            await module.OperationalSupport.error_maintainer_set.callback(support, ctx, "30")
            await support.send_technical_alert(ctx.guild.id, "Honeypot operation failed")
            self.assertEqual(ctx.channel.send.await_count, 1)
            sent = ctx.channel.send.await_args
            self.assertIn("Honeypot operation failed", sent.args[0])
            self.assertEqual(sent.kwargs["allowed_mentions"].users, [member])
            self.assertFalse(sent.kwargs["allowed_mentions"].everyone)
            self.assertFalse(sent.kwargs["allowed_mentions"].roles)
            ctx.channel.permissions_for = lambda _role: SimpleNamespace(view_channel=True)
            await support.send_technical_alert(ctx.guild.id, "Must remain private")
            self.assertEqual(ctx.channel.send.await_count, 1)
