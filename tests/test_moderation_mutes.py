import importlib
import unittest
from contextlib import ExitStack
from types import SimpleNamespace
from unittest import mock

from tests.harness import _operational_support, moderator_context
from tests.test_nhmoderation_cog import loaded_nhmoderation


class MuteRoleTests(unittest.IsolatedAsyncioTestCase):
    async def test_voicesync_denies_only_connect_and_speak_on_voice_channels(self):
        with loaded_nhmoderation() as module:
            role = SimpleNamespace(id=42, managed=False, is_default=lambda: False)

            def voice(channel_id, name, *, manage=True):
                overwrite = SimpleNamespace(connect=True, speak=None, send_messages=True)
                overwrite.update = overwrite.__dict__.update
                return SimpleNamespace(
                    id=channel_id, name=name, permissions_synced=True,
                    permissions_for=lambda _: SimpleNamespace(manage_roles=manage),
                    overwrites_for=mock.Mock(return_value=overwrite), set_permissions=mock.AsyncMock(),
                )

            locked = voice(1, "locked", manage=False)
            rejected = voice(2, "rejected")
            rejected.set_permissions.side_effect = module.discord.HTTPException("forbidden")
            lounge = voice(3, "lounge")
            other = mock.Mock()
            guild = SimpleNamespace(
                id=10, default_role=object(), me=object(), get_role={role.id: role}.get,
                voice_channels=[locked, rejected, lounge], channels=[other, locked, rejected, lounge],
                categories=[other], stage_channels=[other],
            )
            command = module.NHModeration.nhmod_mute_voicesync
            self.assertEqual(command.qualified_name, "nhmod mute voicesync")
            ctx = moderator_context(
                guild=guild, command=command, clean_prefix="!", send=mock.AsyncMock(),
                channel=SimpleNamespace(permissions_for=lambda _: SimpleNamespace(view_channel=False)),
            )
            cog = module.NHModeration(ctx.bot, _operational_support())
            config = cog.config.guild(guild)
            await config.set_raw("mute_role_id", value=99)
            with self.assertRaisesRegex(module.commands.UserFeedbackCheckFailure, "!nhmod mute voicerole"):
                await command.callback(cog, ctx)
            await config.set_raw("voice_role_id", value=role.id)
            await command.callback(cog, ctx)
            other.overwrites_for.assert_not_called()
            locked.set_permissions.assert_not_awaited()
            lounge.overwrites_for.assert_called_once_with(role)
            lounge.set_permissions.assert_awaited_once()
            sent = lounge.set_permissions.await_args
            self.assertEqual(sent.args, (role,))
            overwrite = sent.kwargs["overwrite"]
            self.assertIs(overwrite.connect, False)
            self.assertIs(overwrite.speak, False)
            self.assertIs(overwrite.send_messages, True)
            reply = ctx.send.await_args.args[0]
            self.assertIn("Voice ban permissions updated in 1 channel · Failed 2", reply)
            self.assertIn("#locked", reply)
            self.assertIn("#rejected", reply)
            guild.voice_channels = [lounge]
            await command.callback(cog, ctx)
            lounge.set_permissions.assert_awaited_once()
            self.assertEqual("No voice ban permissions changed", ctx.send.await_args.args[0])

    async def test_voicesync_rejects_public_invocations_and_invalid_roles(self):
        with loaded_nhmoderation() as module:
            role = SimpleNamespace(id=42, managed=False, is_default=lambda: True)
            guild = SimpleNamespace(id=10, default_role=object(), get_role={role.id: role}.get)
            channel = SimpleNamespace(permissions_for=lambda _: SimpleNamespace(view_channel=True))
            ctx = moderator_context(guild=guild, channel=channel, clean_prefix="!")
            cog = module.NHModeration(ctx.bot, _operational_support())
            config = cog.config.guild(guild)
            await config.set_raw("voice_role_id", value=role.id)
            with self.assertRaisesRegex(module.commands.UserFeedbackCheckFailure, "channel hidden"):
                await cog.nhmod_mute_voicesync(ctx)
            channel.permissions_for = lambda _: SimpleNamespace(view_channel=False)
            for managed in (False, True):
                role.managed = managed
                role.is_default = lambda: not role.managed
                with self.assertRaisesRegex(module.commands.UserFeedbackCheckFailure, "bot can manage"):
                    await cog.nhmod_mute_voicesync(ctx)

    async def test_sync_applies_only_missing_denies_and_reports_uneditable_channel(self):
        with loaded_nhmoderation():
            mute_roles = importlib.import_module("NHCogs.nhmoderation.mute_roles")

            role = object()

            class Overwrite:
                def __init__(self, values):
                    self.values = values.copy()

                def __getattr__(self, name):
                    return self.values.get(name)

                def update(self, **values):
                    self.values.update(values)

            class Channel:
                def __init__(self, channel_id, name, *, category=None, synced=False, manage=True):
                    self.id = channel_id
                    self.name = name
                    self.category_id = category.id if category else None
                    self.permissions_synced = synced
                    self._category = category
                    self._manage = manage
                    self._values = {"manage_messages": True, "speak": True}
                    self.set_permissions = mock.AsyncMock(side_effect=self.write)

                def permissions_for(self, _member):
                    return SimpleNamespace(manage_roles=self._manage)

                def overwrites_for(self, _role):
                    if self.permissions_synced:
                        return self._category.overwrites_for(_role)
                    return Overwrite(self._values)

                async def write(self, selected_role, *, overwrite, reason):
                    self._values = overwrite.values.copy()

            category = Channel(1, "moderation")
            child = Channel(2, "synced", category=category, synced=True)
            new = Channel(3, "new")
            restricted = Channel(4, "locked", manage=False)
            guild = SimpleNamespace(
                categories=[category], channels=[new, child, category, restricted], me=object(),
            )
            gate = mock.Mock()

            async def submit(_priority, _scope, operation, *args, **kwargs):
                return await operation(*args, **kwargs)

            gate.run_scoped = mock.AsyncMock(side_effect=submit)
            with mock.patch.object(mute_roles, "for_bot", return_value=gate):
                self.assertEqual(
                    await mute_roles.sync_mute_overwrites(object(), guild, role, reason="test"),
                    (2, ["#locked"]),
                )
                expected = {
                    "manage_messages": True,
                    "send_messages": False,
                    "send_messages_in_threads": False,
                    "create_public_threads": False,
                    "create_private_threads": False,
                    "use_application_commands": False,
                    "add_reactions": False,
                    "speak": False,
                }
                self.assertEqual(category.overwrites_for(role).values, expected)
                self.assertEqual(child.overwrites_for(role).values, expected)
                self.assertEqual(new.overwrites_for(role).values, expected)
                child.set_permissions.assert_not_awaited()
                restricted.set_permissions.assert_not_awaited()
                self.assertEqual(
                    [call.args[:2] for call in gate.run_scoped.await_args_list],
                    [
                        (mute_roles.Priority.BACKGROUND, ("channel-permissions", category.id)),
                        (mute_roles.Priority.BACKGROUND, ("channel-permissions", new.id)),
                    ],
                )
                gate.run_scoped.reset_mock()
                self.assertEqual(
                    await mute_roles.sync_mute_overwrites(object(), guild, role, reason="retry"),
                    (0, ["#locked"]),
                )
                gate.run_scoped.assert_not_called()

    def test_list_renders_timed_before_indefinite_also_for_absent_users(self):
        with loaded_nhmoderation():
            mute_commands = importlib.import_module("NHCogs.nhmoderation.mute_commands")

            ctx = SimpleNamespace(
                bot=SimpleNamespace(get_user=lambda _: None),
                guild=SimpleNamespace(get_member=lambda _: None),
            )
            rows = [
                {"case_number": 1, "expires_at": None, "target_id": 101, "reason": "one\ntwo"},
                {"case_number": 2, "expires_at": 200, "target_id": 102, "reason": None},
                {
                    "case_number": 3, "expires_at": 100, "target_id": 103,
                    "reason": "spam", "last_known_username": "previous-name",
                },
            ]
            self.assertEqual(
                list(mute_commands.mute_lines(ctx, rows)),
                [
                    "Active server role mutes (3)",
                    "`#3` · <t:100:f> · previous-name (103) · spam",
                    "`#2` · <t:200:f> · 102 · No reason provided",
                    "`#1` · Indefinite · 101 · one two",
                ],
            )
            self.assertEqual(list(mute_commands.mute_lines(ctx, [])), ["Active server role mutes (0)"])


class Overwrite(SimpleNamespace):
    def __getattr__(self, _name):
        return None

    def update(self, **changes):
        self.__dict__.update(changes)

    def is_empty(self):
        return not any(value is not None for value in vars(self).values())


class Channel:
    def __init__(self, guild, channel_id):
        self.guild = guild
        self.id = channel_id
        self.name = f"room-{channel_id}"
        self.category_id = None
        self.permissions_synced = False
        self.values = {}
        self.overwrites = {}
        self.set_permissions = mock.AsyncMock(side_effect=self.write)
        self.permissions_for = mock.Mock(return_value=SimpleNamespace(view_channel=True, manage_roles=True))

    def overwrites_for(self, role):
        return Overwrite(**self.values.get(role.id, {}))

    async def write(self, role, *, overwrite, reason):
        self.values[role.id] = vars(overwrite) if overwrite else {}


class Voice(Channel):
    pass


class ManagedRoleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.module = stack.enter_context(loaded_nhmoderation())
        stack.enter_context(mock.patch.object(self.module.discord, "Member", type("Member", (), {}), create=True))
        stack.enter_context(mock.patch.object(self.module.discord, "Role", type("Role", (), {}), create=True))
        stack.enter_context(mock.patch.object(self.module.discord, "VoiceChannel", Voice, create=True))
        stack.enter_context(mock.patch.object(self.module.discord, "CategoryChannel", type("Category", (), {}), create=True))
        self.roles = {
            i: SimpleNamespace(id=i, name=f"role-{i}", managed=False, is_default=lambda: False, is_assignable=lambda: True)
            for i in range(1, 5)
        }
        self.guild = SimpleNamespace(
            id=10, unavailable=False, me=SimpleNamespace(guild_permissions=SimpleNamespace(manage_roles=True)),
            default_role=object(), get_role=self.roles.get, categories=[], channels=[], voice_channels=[],
        )
        self.guild.get_channel = lambda cid: next((c for c in self.guild.channels if c.id == cid), None)
        self.ctx = moderator_context(
            guild=self.guild, clean_prefix="?", send=mock.AsyncMock(),
            channel=SimpleNamespace(permissions_for=lambda _: SimpleNamespace(view_channel=False)),
        )
        hp = SimpleNamespace(joinwatch_auto_role_id=mock.AsyncMock(return_value=4), captcha_channel=mock.AsyncMock(return_value=400))
        self.ctx.bot.get_cog = {"Honeypot": SimpleNamespace(config=SimpleNamespace(guild=lambda _: hp))}.get
        self.ctx.bot.cog_disabled_in_guild = mock.AsyncMock(return_value=False)
        self.cog = self.module.NHModeration(self.ctx.bot, _operational_support())
        self.cog._report_background_error = mock.AsyncMock()
        self.config = self.cog.config.guild(self.guild)
        for key, role_id in (("mute_role_id", 1), ("voice_role_id", 2), ("voice_mute_role_id", 3)):
            await self.config.set_raw(key, value=role_id)

    async def test_voice_creation_applies_each_policy_once_and_preserves_unrelated_flags(self):
        voice = Voice(self.guild, 111)
        voice.values = {3: {"send_messages": True, "connect": True}, 4: {"view_channel": True}}
        await self.cog.protect_new_channel(voice)
        await self.cog.protect_new_channel(voice)
        self.cog._report_background_error.assert_not_awaited()
        self.assertEqual(voice.set_permissions.await_count, 4)
        self.assertEqual(voice.set_permissions.await_args_list[0].args[0].id, 4)
        self.assertFalse(voice.values[1]["send_messages"])
        self.assertFalse(voice.values[1]["use_application_commands"])
        self.assertEqual(voice.values[2], {"speak": False, "connect": False})
        self.assertEqual(voice.values[3], {"send_messages": True, "connect": True, "speak": False})
        self.assertEqual(voice.values[4], {"view_channel": False})
        self.assertFalse(self.guild.channels)

    async def test_shadow_exception_is_by_id_and_keeps_captcha_available(self):
        first = Channel(self.guild, 401)
        clone = Channel(self.guild, 402)
        captcha = Channel(self.guild, 400)
        captcha.values[4] = {"view_channel": True, "read_message_history": True}
        self.guild.channels = [first, clone, captcha]
        await self.cog.nhmod_shadowban_sync(self.ctx)
        self.assertEqual(first.values[4], {"view_channel": False})
        captcha.set_permissions.assert_not_awaited()
        await self.cog.nhmod_shadowban_exceptions_add(self.ctx, first)
        self.assertEqual(await self.config.shadowban_exceptions(), [401])
        self.assertEqual(first.values[4], {})
        clone.values[4] = {"view_channel": True}
        await self.cog.protect_new_channel(clone)
        self.assertEqual(clone.values[4], {"view_channel": False})
        self.assertEqual(set(clone.values), {1, 4})
        await self.cog.refresh_shadowban(self.guild)
        self.assertEqual(first.values[4], {})
        await self.cog.nhmod_shadowban_exceptions_remove(self.ctx, first)
        self.assertEqual(first.values[4], {"view_channel": False})
        self.assertEqual(await self.config.shadowban_exceptions(), [])
        self.assertEqual(captcha.values[4], {"view_channel": True, "read_message_history": True})

    async def test_existing_channels_wait_for_sync_and_exception_restores_only_the_saved_allow(self):
        rules = Channel(self.guild, 401)
        rules.values[4] = {"view_channel": True, "send_messages": False}
        self.guild.channels = [rules]
        await self.cog._maintain_roles(self.guild)
        await self.cog.refresh_shadowban(self.guild)
        self.assertTrue(rules.values[4]["view_channel"])
        await self.cog.nhmod_shadowban_sync(self.ctx)
        self.assertFalse(rules.values[4]["view_channel"])
        rules.set_permissions.side_effect = OSError("offline")
        await self.cog.nhmod_shadowban_exceptions_add(self.ctx, rules)
        self.assertFalse(rules.values[4]["view_channel"])
        rules.set_permissions.side_effect = rules.write
        await self.cog.refresh_shadowban(self.guild)
        self.assertEqual(rules.values[4], {"view_channel": True, "send_messages": False})
        self.assertEqual(await self.config.shadowban_view_allows(), {})

    async def test_captcha_moves_restore_the_previous_allow_even_for_a_synced_child(self):
        category, first, second = [Channel(self.guild, i) for i in (99, 400, 401)]
        self.guild.categories = [category]
        self.guild.channels = [category, first, second]
        second.category_id, second.permissions_synced = category.id, True
        for channel in self.guild.channels:
            channel.values[4] = {"view_channel": True}
        await self.cog.nhmod_shadowban_sync(self.ctx)
        second.set_permissions.assert_not_awaited()
        second.values[4] = category.values[4].copy()
        self.assertFalse(second.values[4]["view_channel"])
        hp = self.ctx.bot.get_cog("Honeypot").config.guild(self.guild)
        hp.captcha_channel.return_value = second.id
        await self.cog.refresh_shadowban(self.guild)
        self.assertTrue(second.values[4]["view_channel"])
        self.assertFalse(first.values[4]["view_channel"])
        hp.captcha_channel.return_value = first.id
        await self.cog.refresh_shadowban(self.guild)
        self.assertTrue(first.values[4]["view_channel"])
        self.cog._report_background_error.assert_not_awaited()

    async def test_synced_captcha_exempts_only_itself_and_failures_are_reported(self):
        category, captcha, sibling, locked = [Channel(self.guild, i) for i in (99, 400, 401, 402)]
        self.guild.categories = [category]
        self.guild.channels = [category, captcha, sibling, locked]
        captcha.category_id = sibling.category_id = category.id
        captcha.permissions_synced = sibling.permissions_synced = True
        locked.permissions_for.return_value.manage_roles = False
        await self.config.shadowban_sync_role_id.set(4)
        await self.cog.refresh_shadowban(self.guild)
        category.set_permissions.assert_not_awaited()
        captcha.set_permissions.assert_not_awaited()
        self.assertEqual(sibling.values[4], {"view_channel": False})
        locked.set_permissions.assert_not_awaited()
        self.cog._report_background_error.assert_awaited_once()
        self.assertIn("room-402", str(self.cog._report_background_error.await_args.args[-1]))

    async def test_an_explicit_allow_is_reported_without_rewriting_another_role(self):
        channel = Channel(self.guild, 111)
        other = mock.Mock(spec=self.module.discord.Role, id=90)
        channel.overwrites = {other: Overwrite(view_channel=True)}
        self.guild.members = [SimpleNamespace(get_role=self.roles.get, roles=[other, self.roles[4]])]
        await self.cog.protect_new_channel(channel)
        self.assertEqual(channel.values[4], {"view_channel": False})
        self.assertNotIn(90, channel.values)
        self.cog._report_background_error.assert_awaited_once()
        self.assertIn("another permission grants access", str(self.cog._report_background_error.await_args.args[-1]))

    async def test_setup_creates_only_missing_roles_and_reuses_the_configured_ids(self):
        await self.config.set_raw("voice_mute_role_id", value=None)
        self.guild.create_role = mock.AsyncMock(return_value=self.roles[3])
        voice = Voice(self.guild, 112)
        self.guild.channels = self.guild.voice_channels = [voice]
        with mock.patch.object(self.module.discord, "Permissions", create=True):
            await self.cog.nhmod_mute_setup(self.ctx)
            await self.cog.nhmod_mute_setup(self.ctx)
        self.guild.create_role.assert_awaited_once()
        self.assertEqual(self.guild.create_role.await_args.kwargs["name"], "Voice Mute")
        self.assertEqual(await self.config.voice_mute_role_id(), 3)
        self.assertEqual(voice.values[3], {"speak": False})
        self.assertEqual(voice.set_permissions.await_count, 3)

    async def test_role_conflicts_and_public_settings_are_rejected(self):
        self.guild.owner_id = self.ctx.author.id
        for role_id in (1, 2, 4):
            with self.assertRaisesRegex(self.module.commands.UserFeedbackCheckFailure, "different roles"):
                await self.cog.nhmod_mute_voicemuterole(self.ctx, self.roles[role_id])
        self.assertEqual(await self.config.voice_mute_role_id(), 3)
        self.ctx.channel.permissions_for = lambda _: SimpleNamespace(view_channel=True)
        for command in (self.cog.nhmod_mute_setup, self.cog.nhmod_shadowban_sync, self.cog.nhmod_shadowban_exceptions):
            with self.assertRaisesRegex(self.module.commands.UserFeedbackCheckFailure, "channel hidden"):
                await command(self.ctx)
