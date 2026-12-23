import importlib
import unittest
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
