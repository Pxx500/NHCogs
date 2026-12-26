"""Check custom command syntax against Red's parser and help formatter."""

import sys
import unittest
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

if "redbot" in sys.modules and sys.modules["redbot"].__spec__ is None:
    raise unittest.SkipTest("These interaction tests require the real Red-DiscordBot module")
if find_spec("redbot") is None:
    raise unittest.SkipTest("These interaction tests require Red-DiscordBot")

import discord
from discord.ext.commands import Bot
from discord.ext.commands.view import StringView
from redbot.core import commands

from NHCogs.custom_commands import CustomCommands


class CustomCommandInteractionTests(unittest.IsolatedAsyncioTestCase):
    async def test_cooldown_read_help_and_missing_name_share_the_write_syntax(self):
        async with Bot(command_prefix="??", intents=discord.Intents.none()) as bot:
            subject = object.__new__(CustomCommands)
            subject.bot = bot
            subject.catalog = Mock(get=AsyncMock(), edit=AsyncMock())
            command = subject.cc_cooldown
            command.cog = subject
            message = Mock(spec=discord.Message)
            message.attachments = []
            message.guild.id = 1
            message.channel.id = 2
            ctx = commands.Context(
                message=message, bot=bot, prefix="??", command=command, view=StringView("")
            )
            ctx.send = AsyncMock()
            usage = "`??customcom cooldown <name> <seconds> [member|channel|guild]`"
            help_text = command.format_help_for_context(ctx)
            self.assertIn("`??customcom cooldown <name>`", help_text)
            self.assertIn(usage, help_text)
            with self.assertRaises(commands.MissingRequiredArgument) as missing:
                await command._parse_arguments(ctx)
            await subject.cog_command_error(ctx, missing.exception)
            self.assertEqual(ctx.send.await_args.args[0], help_text)

            for cooldowns, label in (({}, "none"), ({"channel": 15}, "channel: 15s")):
                ctx.send.reset_mock()
                subject.catalog.get.return_value = SimpleNamespace(name="map", cooldowns=cooldowns)
                ctx.view = StringView("map")
                await command._parse_arguments(ctx)
                await command.callback(*ctx.args, **ctx.kwargs)
                ctx.send.assert_awaited_once()
                reply = ctx.send.await_args
                self.assertEqual(reply.args[0], f"Cooldowns: {label}\n{usage.replace('<name>', 'map')}")
                self.assertEqual(
                    reply.kwargs["allowed_mentions"].to_dict(), discord.AllowedMentions.none().to_dict()
                )
            subject.catalog.edit.assert_not_awaited()
