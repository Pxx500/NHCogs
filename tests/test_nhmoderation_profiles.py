import importlib
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from tests.test_nhmoderation_cog import loaded_nhmoderation


class ProfileStoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_oldest_first_distinct_and_bounded_after_restart(self):
        with loaded_nhmoderation() as cog, TemporaryDirectory() as directory:
            store = importlib.import_module("NHCogs.nhmoderation.profile_store")
            database = Path(directory) / "moderation.sqlite"
            history = cog.NHModerationHistory(database)
            await history.initialize()
            profile = store.ProfileStore(store.SQLiteConnectionManager(database))
            after = SimpleNamespace(id=42, name="Current user", global_name="Current display")
            for number in range(1, 23):
                before = SimpleNamespace(name=f"user-{number}", global_name=f"display-{number}")
                await profile.record_user_update(before, after)
            await profile.record_user_update(
                SimpleNamespace(name="user-3", global_name="display-3"), after
            )
            first = SimpleNamespace(id=42, guild=SimpleNamespace(id=10), nick="new nick")
            second = SimpleNamespace(id=42, guild=SimpleNamespace(id=20), nick=None)
            await profile.record_member_update(SimpleNamespace(nick="prior nick"), first)
            await profile.record_member_update(SimpleNamespace(nick="other guild"), second)
            await profile.record_member_update(SimpleNamespace(nick=None), first)

            reopened = store.ProfileStore(store.SQLiteConnectionManager(database))
            histories = await reopened.histories(10, 42)
            self.assertEqual(histories[store.USERNAME], [f"user-{n}" for n in range(4, 23)] + ["user-3"])
            self.assertEqual(
                histories[store.DISPLAY_NAME], [f"display-{n}" for n in range(4, 23)] + ["display-3"]
            )
            self.assertEqual(histories[store.NICKNAME], ["prior nick"])
            self.assertEqual((await reopened.histories(20, 42))[store.NICKNAME], ["other guild"])
            await history.delete_user_data(42, requester="user")
            self.assertFalse(any((await reopened.histories(10, 42)).values()))
            self.assertFalse(any((await reopened.histories(20, 42)).values()))

    async def test_username_fallback_does_not_create_global_name_history(self):
        with loaded_nhmoderation() as cog, TemporaryDirectory() as directory:
            store = importlib.import_module("NHCogs.nhmoderation.profile_store")
            database = Path(directory) / "moderation.sqlite"
            await cog.NHModerationHistory(database).initialize()
            profile = store.ProfileStore(store.SQLiteConnectionManager(database))
            await profile.record_user_update(
                SimpleNamespace(name="old", global_name=None, display_name="old"),
                SimpleNamespace(id=42, name="new", global_name=None, display_name="new"),
            )
            await profile.record_user_update(
                SimpleNamespace(name="new", global_name=None, display_name="new"),
                SimpleNamespace(id=42, name="new", global_name="first", display_name="first"),
            )
            self.assertEqual(await profile.histories(10, 42), {
                store.USERNAME: ["old"], store.DISPLAY_NAME: [], store.NICKNAME: [],
            })

    async def test_snapshot_flags_respect_global_and_per_guild_tracking(self):
        with loaded_nhmoderation() as cog, TemporaryDirectory() as directory:
            store = importlib.import_module("NHCogs.nhmoderation.profile_store")
            database = Path(directory) / "moderation.sqlite"
            await cog.NHModerationHistory(database).initialize()
            profile = store.ProfileStore(store.SQLiteConnectionManager(database))
            with closing(sqlite3.connect(database)) as connection, connection:
                store.import_tracking_settings(connection, 10, {"GLOBAL": {"track_all_names": False}})
            after = SimpleNamespace(id=42, name="new", global_name="new", nick="new", guild=SimpleNamespace(id=10))
            previous = SimpleNamespace(name="old", global_name="old", nick="old")
            await profile.record_user_update(previous, after)
            await profile.record_member_update(previous, after)
            self.assertFalse(any((await profile.histories(10, 42)).values()))

            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute("UPDATE moderation_name_tracking SET enabled = 1 WHERE guild_id = 0")
                store.import_tracking_settings(
                    connection, 20, {"GLOBAL": {"track_all_names": False}, "GUILD": {"20": {"track_nicknames": False}}}
                )
            await profile.record_user_update(previous, after)
            await profile.record_member_update(previous, after)
            await profile.record_member_update(
                previous, SimpleNamespace(id=42, nick="new", guild=SimpleNamespace(id=20))
            )
            self.assertEqual((await profile.histories(10, 42))[store.NICKNAME], ["old"])
            self.assertEqual((await profile.histories(20, 42))[store.NICKNAME], [])
            self.assertEqual((await profile.histories(20, 42))[store.USERNAME], ["old"])


class ProfilePrivacyTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def context():
        dm = SimpleNamespace(id=123, send=mock.AsyncMock())
        actor = SimpleNamespace(id=42, create_dm=mock.AsyncMock(return_value=dm))
        permissions = SimpleNamespace(manage_messages=True)
        channel = SimpleNamespace(id=10, permissions_for=lambda member: permissions)
        guild = SimpleNamespace(
            id=5, unavailable=False, get_member=lambda user_id: actor,
            get_channel_or_thread=lambda channel_id: channel,
        )
        bot = SimpleNamespace(get_guild=lambda guild_id: guild)
        ctx = SimpleNamespace(author=actor, bot=bot, guild=guild, channel=channel, send=mock.AsyncMock())
        return ctx, dm, permissions

    async def test_names_are_sent_to_the_requester_without_a_public_result(self):
        with loaded_nhmoderation():
            profile = importlib.import_module("NHCogs.nhmoderation.profiles")
            ctx, dm, _permissions = self.context()
            await profile.deliver_names(ctx, {
                "past_names": ["past username"], "past_display_names": ["past display"], "past_nicks": ["past nick"],
            })
            passed = dm.send.await_args.args[0]
            self.assertIn("past username", passed)
            self.assertIn("past display", passed)
            self.assertIn("past nick", passed)
            ctx.send.assert_not_awaited()

    async def test_revoked_permission_while_opening_dm_prevents_any_disclosure(self):
        with loaded_nhmoderation():
            profile = importlib.import_module("NHCogs.nhmoderation.profiles")
            ctx, dm, permissions = self.context()

            async def open_and_revoke():
                permissions.manage_messages = False
                return dm

            ctx.author.create_dm.side_effect = open_and_revoke
            with self.assertRaisesRegex(profile.commands.UserFeedbackCheckFailure, "permission"):
                await profile.deliver_names(ctx, {"past_names": [], "past_display_names": [], "past_nicks": []})
            dm.send.assert_not_awaited()
            ctx.send.assert_not_awaited()
