import asyncio
import types
import unittest
from unittest import mock

from tests.test_chatchart import load_nhmisc_module

nhmisc = load_nhmisc_module()


class FakeChannel:
    def __init__(self, channel_id):
        self.id = channel_id
        self.sent = []
        self._message_sent = asyncio.Event()

    async def send(self, content, **kwargs):
        self.sent.append((content, kwargs))
        self._message_sent.set()

    async def wait_until_sent(self, count):
        while len(self.sent) < count:
            self._message_sent.clear()
            if len(self.sent) < count:
                await self._message_sent.wait()


class FakeBot:
    def __init__(self):
        self.waiters = []
        self._waiter_added = asyncio.Event()

    def get_cog(self, name):
        return None

    async def wait_for(self, event, *, check, timeout):
        if event != "message":
            raise AssertionError(f"Unexpected event: {event}")
        future = asyncio.get_running_loop().create_future()
        waiter = (check, future, timeout)
        self.waiters.append(waiter)
        self._waiter_added.set()
        try:
            return await future
        finally:
            self.waiters.remove(waiter)

    async def wait_until_listening(self, count=1):
        while len(self.waiters) < count:
            self._waiter_added.clear()
            if len(self.waiters) < count:
                await self._waiter_added.wait()

    def dispatch_message(self, message):
        for check, future, _timeout in list(self.waiters):
            if not future.done() and check(message):
                future.set_result(message)


class StickyRolePromptTests(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_prompts_apply_different_decisions_only_to_their_target_roles(self):
        bot = FakeBot()
        channel = FakeChannel(44)
        guild = types.SimpleNamespace(id=55)
        requester = types.SimpleNamespace(id=66)
        sticky_roles = types.SimpleNamespace(
            remove_sticky_role=mock.AsyncMock(return_value=(True, 3)),
            unconfigure_sticky_role=mock.AsyncMock(return_value=True),
        )
        cog = object.__new__(nhmisc.NHMisc)
        cog.bot = bot
        cog._sticky_roles = sticky_roles

        async def prompt(role_id):
            await cog._prompt_sticky_role_db_action(
                guild=guild,
                channel=channel,
                role_id=role_id,
                role_name=f"Role {role_id}",
                config_exists=True,
                saved_rows=3,
                reason="Discord role deletion event",
                requester=requester,
            )

        first = asyncio.create_task(prompt(101))
        second = asyncio.create_task(prompt(202))
        try:
            await bot.wait_until_listening(2)

            prompt_text = "\n".join(content for content, _kwargs in channel.sent)
            self.assertIn("`remove 101`", prompt_text)
            self.assertIn("`keep 202`", prompt_text)
            self.assertIn("`change 101 <role mention or ID>`", prompt_text)

            author = types.SimpleNamespace(id=requester.id, bot=False)
            bot.dispatch_message(
                types.SimpleNamespace(channel=channel, author=author, content="remove 101")
            )
            await asyncio.sleep(0)
            await asyncio.sleep(0)

            self.assertTrue(first.done(), "the targeted prompt should complete")
            self.assertFalse(second.done(), "the other prompt must remain pending")
            sticky_roles.remove_sticky_role.assert_awaited_once_with(guild.id, 101)
            sticky_roles.unconfigure_sticky_role.assert_not_awaited()

            bot.dispatch_message(
                types.SimpleNamespace(channel=channel, author=author, content="keep 202")
            )
            await asyncio.sleep(0)
            await asyncio.sleep(0)

            self.assertTrue(second.done(), "the second targeted prompt should complete")
            sticky_roles.unconfigure_sticky_role.assert_awaited_once_with(guild.id, 202)
        finally:
            first.cancel()
            second.cancel()
            await asyncio.gather(first, second, return_exceptions=True)

    async def test_change_command_routes_old_and_replacement_role_ids(self):
        class FakeRole:
            def __init__(self, role_id):
                self.id = role_id
                self.mention = f"<@&{role_id}>"
                self.managed = False

            def is_default(self):
                return False

            def __lt__(self, _other):
                return True

        bot = FakeBot()
        channel = FakeChannel(44)
        requester = types.SimpleNamespace(id=66)
        replacement = FakeRole(404)
        guild = types.SimpleNamespace(
            id=55,
            owner_id=66,
            get_role=lambda role_id: replacement if role_id == replacement.id else None,
            me=types.SimpleNamespace(
                guild_permissions=types.SimpleNamespace(manage_roles=True),
                top_role=object(),
            ),
        )
        sticky_roles = types.SimpleNamespace(
            replace_sticky_role=mock.AsyncMock(return_value=(True, 3, 3))
        )
        cog = object.__new__(nhmisc.NHMisc)
        cog.bot = bot
        cog._sticky_roles = sticky_roles
        task = asyncio.create_task(
            cog._prompt_sticky_role_db_action(
                guild=guild,
                channel=channel,
                role_id=303,
                role_name="Deleted role",
                config_exists=True,
                saved_rows=3,
                reason="Discord role deletion event",
                requester=requester,
            )
        )
        try:
            await bot.wait_until_listening()
            author = types.SimpleNamespace(id=requester.id, bot=False, guild=guild)
            bot.dispatch_message(
                types.SimpleNamespace(
                    channel=channel,
                    author=author,
                    content="change 303 <@&404>",
                )
            )
            await task

            sticky_roles.replace_sticky_role.assert_awaited_once_with(guild.id, 303, 404)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_prompt_ignores_untargeted_input_and_recovers_after_a_malformed_reply(self):
        bot = FakeBot()
        channel = FakeChannel(44)
        guild = types.SimpleNamespace(id=55)
        requester = types.SimpleNamespace(id=66)
        sticky_roles = types.SimpleNamespace(
            remove_sticky_role=mock.AsyncMock(return_value=(True, 0))
        )
        cog = object.__new__(nhmisc.NHMisc)
        cog.bot = bot
        cog._sticky_roles = sticky_roles
        task = asyncio.create_task(
            cog._prompt_sticky_role_db_action(
                guild=guild,
                channel=channel,
                role_id=606,
                role_name="Deleted role",
                config_exists=True,
                saved_rows=0,
                reason="Discord role deletion event",
                requester=requester,
            )
        )
        try:
            await bot.wait_until_listening()
            author = types.SimpleNamespace(id=requester.id, bot=False)
            bot.dispatch_message(
                types.SimpleNamespace(channel=channel, author=author, content="remove")
            )
            await asyncio.sleep(0)

            self.assertFalse(task.done())
            sticky_roles.remove_sticky_role.assert_not_awaited()

            bot.dispatch_message(
                types.SimpleNamespace(channel=channel, author=author, content="remove 606 extra")
            )
            await channel.wait_until_sent(2)

            errors = [content for content, _kwargs in channel.sent if "Invalid response" in content]
            self.assertEqual(
                errors,
                [
                    "Invalid response. Use `remove 606`, `keep 606`, or "
                    "`change 606 <role mention or ID>`"
                ],
            )
            sticky_roles.remove_sticky_role.assert_not_awaited()

            await bot.wait_until_listening()
            bot.dispatch_message(
                types.SimpleNamespace(channel=channel, author=author, content="remove 606")
            )
            await task
            sticky_roles.remove_sticky_role.assert_awaited_once_with(guild.id, 606)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_deleted_role_prompt_pings_error_channel_and_accepts_the_reply_there(self):
        bot = FakeBot()
        channel = FakeChannel(44)

        class Member:
            pass

        nhmisc.discord.Member = Member
        author = Member()
        author.id = 66
        author.bot = False
        author.guild_permissions = types.SimpleNamespace(manage_guild=True)
        guild = types.SimpleNamespace(id=55, get_member=lambda user_id: author)
        sticky_roles = types.SimpleNamespace(
            remove_sticky_role=mock.AsyncMock(return_value=(True, 2)),
        )
        cog = object.__new__(nhmisc.NHMisc)
        cog.bot = bot
        cog._sticky_roles = sticky_roles
        notices = []

        async def send_error_notice(notice_guild, content, *, ping=False, channel=None, **_kwargs):
            notices.append((notice_guild, content, ping, channel))
            return types.SimpleNamespace(id=1)

        cog._send_error_notice = send_error_notice
        bot.get_guild = {guild.id: guild}.get
        cog._support = types.SimpleNamespace(private_error_channel=mock.AsyncMock(return_value=channel))
        task = asyncio.create_task(
            cog._prompt_sticky_role_db_action(
                guild=guild,
                channel=channel,
                role_id=101,
                role_name="Gone",
                config_exists=True,
                saved_rows=2,
                reason="Discord role deletion event",
                requester=None,
                ping=True,
            )
        )
        try:
            await bot.wait_until_listening()
            self.assertEqual(channel.sent, [])
            self.assertEqual(notices[0][0], guild)
            self.assertTrue(notices[0][2])
            self.assertIs(notices[0][3], channel)
            self.assertIn("`remove 101`", notices[0][1])
            self.assertIn("`keep 101`", notices[0][1])
            self.assertIn("`change 101 <role mention or ID>`", notices[0][1])
            bot.dispatch_message(
                types.SimpleNamespace(channel=channel, author=author, content="remove 101")
            )
            await task
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

        sticky_roles.remove_sticky_role.assert_awaited_once_with(guild.id, 101)
        self.assertIn("removed", notices[1][1])
        self.assertFalse(notices[1][2])
        self.assertIs(notices[1][3], channel)

    async def test_local_prompt_accepts_message_member_missing_from_the_cache(self):
        bot = FakeBot()
        guild = types.SimpleNamespace(id=55, get_member=lambda _: None)
        bot.get_guild = {guild.id: guild}.get
        channel = FakeChannel(44)
        cog = object.__new__(nhmisc.NHMisc)
        cog.bot = bot
        cog._support = types.SimpleNamespace(private_error_channel=mock.AsyncMock(return_value=channel))
        with mock.patch.object(nhmisc.discord, "Member", types.SimpleNamespace, create=True):
            author = types.SimpleNamespace(
                id=66, guild=guild, guild_permissions=types.SimpleNamespace(manage_guild=True)
            )
            message = types.SimpleNamespace(channel=channel, author=author)
            self.assertIs(await cog._sticky_prompt_moderator(message, guild, None), author)
            author.guild = types.SimpleNamespace(id=77)
            self.assertIsNone(await cog._sticky_prompt_moderator(message, guild, None))

    async def test_forwarded_prompt_checks_authority_and_replacement_in_the_source_guild(self):
        class Member:
            pass

        nhmisc.discord.Member = Member
        bot = FakeBot()
        bot.is_admin = mock.AsyncMock(return_value=False)
        channel = FakeChannel(44)
        guild = types.SimpleNamespace(id=55)
        foreign = Member()
        foreign.id, foreign.bot = 66, False
        foreign.guild = types.SimpleNamespace(id=77)
        foreign.guild_permissions = types.SimpleNamespace(manage_guild=True)
        local = types.SimpleNamespace(
            id=66, guild=guild, guild_permissions=types.SimpleNamespace(manage_guild=False),
        )
        guild.get_member = {66: local}.get
        bot.get_guild = {guild.id: guild}.get
        cog = object.__new__(nhmisc.NHMisc)
        cog.bot = bot
        cog._support = types.SimpleNamespace(private_error_channel=mock.AsyncMock(return_value=channel))
        cog._send_error_notice = mock.AsyncMock(return_value=object())
        cog._sticky_roles = types.SimpleNamespace(remove_sticky_role=mock.AsyncMock(return_value=(True, 2)))
        cog._sticky_role_db_change = mock.AsyncMock()
        task = asyncio.create_task(cog._prompt_sticky_role_db_action(
            guild=guild, channel=channel, role_id=101, role_name="Gone",
            config_exists=True, saved_rows=2, reason="Deleted", requester=None, ping=True,
        ))
        try:
            await bot.wait_until_listening()
            bot.dispatch_message(types.SimpleNamespace(channel=channel, author=foreign, content="remove 101"))
            await asyncio.sleep(0)
            cog._sticky_roles.remove_sticky_role.assert_not_awaited()
            bot.is_admin.assert_awaited_once_with(local)
            local.guild_permissions.manage_guild = True
            await bot.wait_until_listening()
            bot.dispatch_message(types.SimpleNamespace(channel=channel, author=foreign, content="change 101 202"))
            await asyncio.wait_for(task, 1)
            cog._sticky_role_db_change.assert_awaited_once_with(local, 101, "202")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_deleted_role_prompt_does_not_listen_when_the_ping_is_not_delivered(self):
        bot = FakeBot()
        channel = FakeChannel(44)
        cog = object.__new__(nhmisc.NHMisc)
        cog.bot = bot
        cog._send_error_notice = mock.AsyncMock(return_value=None)

        with mock.patch.object(nhmisc.log, "warning") as warning:
            await cog._prompt_sticky_role_db_action(
                guild=types.SimpleNamespace(id=55),
                channel=channel,
                role_id=101,
                role_name="Gone",
                config_exists=True,
                saved_rows=2,
                reason="Discord role deletion event",
                requester=None,
                ping=True,
            )
        warning.assert_called_once()
        self.assertIn("not delivered", warning.call_args.args[0])

        self.assertEqual(channel.sent, [])
        self.assertEqual(bot.waiters, [])
        cog._send_error_notice.assert_awaited_once()
        self.assertTrue(cog._send_error_notice.await_args.kwargs["ping"])
        self.assertIs(cog._send_error_notice.await_args.kwargs["channel"], channel)


if __name__ == "__main__":
    unittest.main()
