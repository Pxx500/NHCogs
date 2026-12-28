import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests.harness import permission_context
from tests.test_chatchart import ALLOWED_MENTIONS_NONE, load_nhmisc_module

nhmisc = load_nhmisc_module()


class PrivacyCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_command_replies_once_in_a_server_and_during_dm_intake(self):
        command = nhmisc.NHMisc.privacy
        self.assertEqual(command.qualified_name, "privacy")
        self.assertFalse(getattr(command.callback, "guild_only", False))
        self.assertIn("privacy policy", command.short_doc)

        cog = object.__new__(nhmisc.NHMisc)
        intake = SimpleNamespace(receive=AsyncMock(return_value=True))
        moderation = SimpleNamespace(reports=SimpleNamespace(active=True, intake=intake))
        cog.bot = SimpleNamespace(
            get_cog={"NHModeration": moderation}.get,
            get_context=AsyncMock(),
        )
        for guild in (SimpleNamespace(id=1), None):
            with self.subTest(guild=guild):
                ctx = permission_context(manage_messages=False)
                ctx.author.bot = False
                ctx.author.id = 42
                ctx.bot = cog.bot
                ctx.guild = guild
                ctx.channel = SimpleNamespace(id=90, send=AsyncMock())
                ctx.send = ctx.channel.send
                ctx.command = command
                ctx.valid = True
                self.assertTrue(await command.can_run(ctx))
                if guild is None:
                    dm = SimpleNamespace(
                        guild=None,
                        author=ctx.author,
                        channel=ctx.channel,
                        webhook_id=None,
                        type=nhmisc.discord.MessageType.default,
                        content="??privacy",
                        reference=None,
                        attachments=(),
                    )
                    cog.bot.get_context.return_value = ctx
                    with patch.object(nhmisc.discord, "DMChannel", type(dm.channel), create=True):
                        await cog.on_message(dm)
                    cog.bot.get_context.assert_awaited_once_with(dm)
                    intake.receive.assert_not_awaited()
                    self.assertFalse(cog._dm_menu.entries)
                await cog.privacy(ctx)
                ctx.send.assert_awaited_once_with(
                    "[NHBot Privacy Policy](<https://github.com/Pxx500/NHCogs/blob/master/PRIVACY.md>)",
                    allowed_mentions=ALLOWED_MENTIONS_NONE,
                )
