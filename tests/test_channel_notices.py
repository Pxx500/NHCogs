import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

from tests.harness import _operational_support
from tests.test_nhmoderation_cog import loaded_nhmoderation


def world(module):
    member = SimpleNamespace(id=40)
    guild = SimpleNamespace(id=10, me=object())
    channel = SimpleNamespace(id=20, name="memes", guild=guild, mention="<#20>", send=mock.AsyncMock(),
                              get_partial_message=mock.Mock())
    guild.get_channel = lambda channel_id: channel if channel_id == channel.id else None
    channel.permissions_for = lambda _: SimpleNamespace(manage_messages=True, view_channel=True,
                                                         send_messages=True, read_message_history=True)
    ctx = SimpleNamespace(bot=SimpleNamespace(), guild=guild, author=member, message=SimpleNamespace(channel=channel, reply=mock.AsyncMock()),
                          send=mock.AsyncMock())
    subject = module.NHModeration(SimpleNamespace(user=SimpleNamespace(id=50)), _operational_support())
    interaction = SimpleNamespace(user=member, response=SimpleNamespace(defer=mock.AsyncMock(),
                                                                        send_message=mock.AsyncMock()))
    return subject, ctx, channel, interaction


class ChannelNoticeTests(unittest.IsolatedAsyncioTestCase):
    async def test_preview_and_every_post_preserve_the_same_text(self):
        with loaded_nhmoderation() as module:
            cog, ctx, channel, interaction = world(module)
            body = "  # Header\n> **bold** ||spoiler||\n```py\n    x = 'a'\n```\n\\* @everyone <:wave:987> 👩‍💻  \n"
            await cog.nhmod_notice_set.callback(cog, ctx, channel, message="\r\n" + body)
            args, kwargs = ctx.message.reply.await_args
            self.assertEqual(args, (body,))
            self.assertFalse(kwargs["allowed_mentions"].everyone or kwargs["allowed_mentions"].users)
            self.assertFalse(kwargs["mention_author"])
            channel.send.assert_not_awaited()
            channel.send.side_effect = [SimpleNamespace(id=100), SimpleNamespace(id=106)]
            channel.get_partial_message.return_value.delete = mock.AsyncMock()
            view = kwargs["view"]
            await view.approve(interaction, None)
            await view.approve(interaction, None)
            self.assertEqual(channel.send.await_count, 1)
            waiting = asyncio.create_task(cog.notices.refresh(channel, 101))
            await asyncio.sleep(0)
            for n in (100, 101, 102, 103, 104):
                await cog.notices.refresh(channel, n)
            self.assertEqual(channel.send.await_count, 1)
            await cog.notices.refresh(channel, 105)
            await asyncio.wait_for(waiting, 1)
            await cog.notices.refresh(channel, 106)
            self.assertEqual([call.args for call in channel.send.await_args_list], [(body,), (body,)])
            for call in channel.send.await_args_list:
                self.assertFalse(call.kwargs["allowed_mentions"].everyone or call.kwargs["allowed_mentions"].roles)
            channel.get_partial_message.assert_called_once_with(100)
            reloaded = module.ChannelNotices(cog.bot, cog.config)
            reloaded.load(await cog.config.all_guilds())
            self.assertEqual(reloaded.active[channel.id]["text"], body)
            await reloaded.clear(channel)
            channel.get_partial_message.assert_called_with(106)
            self.assertIsNone(await cog.config.guild(ctx.guild).get_raw("notices", str(channel.id), default=None))

    async def test_first_message_deadline_survives_more_messages(self):
        with loaded_nhmoderation() as module:
            cog, _, channel, _ = world(module)
            channel.send.side_effect = [SimpleNamespace(id=100), SimpleNamespace(id=105)]
            channel.get_partial_message.return_value.delete = mock.AsyncMock()
            await cog.notices.approve(channel, "notice")
            first = asyncio.create_task(cog.notices.refresh(channel, 101))
            with mock.patch("NHCogs.nhmoderation.notices.DEFAULT_REFRESH_DELAY_SECONDS", 0):
                await asyncio.sleep(0)
                await cog.notices.refresh(channel, 102)
                await first
            self.assertEqual(channel.send.await_count, 2)
            channel.get_partial_message.assert_called_once_with(100)
            self.assertFalse(cog.notices.pending)

    async def test_per_channel_limits_survive_reload_and_apply_on_the_next_batch(self):
        with loaded_nhmoderation() as module:
            cog, ctx, channel, _ = world(module)
            other = SimpleNamespace(id=21, guild=ctx.guild)
            ctx.clean_prefix = "!"
            ctx.command = module.NHModeration.nhmod_notice_refresh
            update = ctx.command.callback
            await update(cog, ctx, channel)
            self.assertIn("30 s or 5 messages", ctx.send.await_args.args[0])
            self.assertIn("!nhmod notice refresh <channel> <seconds> <messages>", ctx.send.await_args.args[0])
            await update(cog, ctx, channel, 1, 2)
            for args in ((1,), (0, 3), (3, 0)):
                with self.assertRaises(module.commands.UserFeedbackCheckFailure):
                    await update(cog, ctx, channel, *args)
            reloaded = module.ChannelNotices(cog.bot, cog.config)
            self.assertEqual(await reloaded.refresh_settings(other), (30, 5))
            self.assertEqual(await reloaded.refresh_settings(channel), (1, 2))
            channel.send.side_effect = [SimpleNamespace(id=n) for n in (100, 110, 120, 130)]
            channel.get_partial_message.return_value.delete = mock.AsyncMock()
            await cog.notices.approve(channel, "notice")
            await asyncio.wait_for(cog.notices.refresh(channel, 101), 3)
            self.assertEqual(channel.send.await_count, 2)
            await update(cog, ctx, channel, 60, 2)
            pending = asyncio.create_task(cog.notices.refresh(channel, 111))
            await asyncio.sleep(0)
            await update(cog, ctx, channel, 60, 1)
            self.assertEqual(channel.send.await_count, 2)
            await cog.notices.refresh(channel, 112)
            await asyncio.wait_for(pending, 1)
            await asyncio.wait_for(cog.notices.refresh(channel, 121), 1)
            self.assertEqual(channel.send.await_count, 4)
            await cog.notices.clear(channel, deleted=True)
            self.assertEqual(await cog.notices.refresh_settings(channel), (30, 5))

    async def test_pending_refresh_cannot_repost_cleared_or_replaced_notice(self):
        with loaded_nhmoderation() as module:
            cog, _, channel, _ = world(module)
            channel.send.side_effect = [SimpleNamespace(id=100), SimpleNamespace(id=110)]
            channel.get_partial_message.return_value.delete = mock.AsyncMock()
            await cog.notices.approve(channel, "first")
            pending = asyncio.create_task(cog.notices.refresh(channel, 101))
            await asyncio.sleep(0)
            await cog.notices.approve(channel, "second")
            await asyncio.wait_for(pending, 1)
            pending = asyncio.create_task(cog.notices.refresh(channel, 111))
            await asyncio.sleep(0)
            await cog.notices.clear(channel)
            await asyncio.wait_for(pending, 1)
            self.assertEqual(channel.send.await_count, 2)

    async def test_reject_timeout_and_lost_permissions_keep_previous_notice(self):
        with loaded_nhmoderation() as module:
            cog, ctx, channel, interaction = world(module)
            channel.send.return_value = SimpleNamespace(id=10)
            await cog.notices.approve(channel, "old")
            for action in ("reject", "timeout", "lost"):
                await cog.nhmod_notice_set.callback(cog, ctx, channel, message=" new")
                view = ctx.message.reply.await_args.kwargs["view"]
                outsider = SimpleNamespace(user=SimpleNamespace(id=77), response=interaction.response)
                self.assertFalse(await view.interaction_check(outsider))
                if action == "reject":
                    await view.reject(interaction, None)
                elif action == "timeout":
                    await view.on_timeout()
                else:
                    channel.permissions_for = lambda _: SimpleNamespace(manage_messages=False)
                    await view.approve(interaction, None)
                    with self.assertRaises(module.commands.UserFeedbackCheckFailure):
                        await cog.nhmod_notice_clear.callback(cog, ctx, channel)
                    with self.assertRaises(module.commands.UserFeedbackCheckFailure):
                        await cog.nhmod_notice_set.callback(cog, ctx, channel, message=" x")
                self.assertEqual(cog.notices.active[channel.id]["text"], "old")
            channel.send.assert_awaited_once()
