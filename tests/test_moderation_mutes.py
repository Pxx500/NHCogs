import importlib
import unittest
from types import SimpleNamespace
from unittest import mock

from tests.test_nhmoderation_cog import loaded_nhmoderation


class MuteRoleTests(unittest.IsolatedAsyncioTestCase):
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
