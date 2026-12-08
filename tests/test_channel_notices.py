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
    ctx = SimpleNamespace(guild=guild, author=member, message=SimpleNamespace(reply=mock.AsyncMock()),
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
            channel.send.side_effect = [SimpleNamespace(id=100), SimpleNamespace(id=104)]
            channel.get_partial_message.return_value.delete = mock.AsyncMock()
            view = kwargs["view"]
            await view.approve(interaction, None)
            await view.approve(interaction, None)
            self.assertEqual(channel.send.await_count, 1)
            await asyncio.gather(*(cog.notices.refresh(channel, n) for n in (100, 101, 102, 103, 104)))
            self.assertEqual([call.args for call in channel.send.await_args_list], [(body,), (body,)])
            for call in channel.send.await_args_list:
                self.assertFalse(call.kwargs["allowed_mentions"].everyone or call.kwargs["allowed_mentions"].roles)
            channel.get_partial_message.assert_called_once_with(100)
            reloaded = module.ChannelNotices(cog.config)
            reloaded.load(await cog.config.all_guilds())
            self.assertEqual(reloaded.active[channel.id]["text"], body)
            await reloaded.clear(channel)
            channel.get_partial_message.assert_called_with(104)
            self.assertIsNone(await cog.config.guild(ctx.guild).get_raw("notices", str(channel.id), default=None))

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
