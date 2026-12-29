"""Sanction ledger, enforcement and delivery through the public service."""

import asyncio
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace as NS
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from tests.storage_loader import load_nhmisc_module
from tests.test_nhmoderation_case_import import RedSnapshot
from tests.test_nhmoderation_case_import import case as red_case
from tests.test_nhmoderation_cog import loaded_nhmoderation


class SanctionTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        modules = loaded_nhmoderation()
        self.module = modules.__enter__()
        self.addCleanup(modules.__exit__, None, None, None)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "moderation.sqlite"
        self.history = self.module.NHModerationHistory(self.path)
        self.history._store.import_red_cases(RedSnapshot(
            guild_id=10, bot_id=99, digest="first", imported_at=self.history.utc_now(),
            cases={}, log_settings={"mod_log": 51, "latest_case_number": 9438},
            warnings={}, mutes={}, mod={},
        ))
        self.history.database.open()
        self.addCleanup(self.history.database.close)
        await self.history.initialize()
        self.actor = NS(id=21, top_role=5)
        self.target = NS(id=42, top_role=3, voice=None, roles=[], add_roles=AsyncMock(), remove_roles=AsyncMock())
        self.me = NS(id=99, top_role=10, guild_permissions=NS(ban_members=True, view_audit_log=True))
        self.role = NS(id=52, is_assignable=lambda: True)
        self.guild = NS(
            id=10, unavailable=False, me=self.me, owner_id=20,
            fetch_ban=AsyncMock(), fetch_member=AsyncMock(return_value=self.target),
            get_member={21: self.actor, 42: self.target, 99: self.me}.get,
            get_role={52: self.role}.get, ban=AsyncMock(), unban=AsyncMock(), kick=AsyncMock(),
        )
        self.target.guild = self.guild
        self.target.joined_at = None
        self.target.get_role = lambda role_id: next((role for role in self.target.roles if role.id == role_id), None)
        self.bot = NS(is_owner=AsyncMock(return_value=False), get_guild={10: self.guild}.get, get_user=lambda uid: None)
        self.bot.cog_disabled_in_guild = AsyncMock(return_value=False)
        self.cog = object.__new__(self.module.NHModeration)
        self.cog.bot = self.bot
        self.cog.history = self.history
        self.cog.cases_active = True
        self.cog.transparency_channel_id = AsyncMock(return_value=51)
        self.cog.config = NS(guild=lambda guild: NS(get_raw=AsyncMock(return_value=52)))
        self.cog.case_publications = self.module.CasePublications(self.cog)
        self.cog._report_background_error = AsyncMock()
        self.service = self.cog.sanctions = self.module.Sanctions(self.cog)
        self.ctx = NS(author=self.actor, guild=self.guild, message=NS(id=55), clean_prefix="!")

    async def execute(self, action, key, **options):
        return await self.service.execute(
            guild=self.guild, target=self.target, actor=self.actor, action=action, request_id=key, **options,
        )

    async def test_warm_case_commands_share_the_ledger_and_ignore_unrestricted_joins(self):
        statements = []
        with self.history.database.connection() as connection:
            connection.set_trace_callback(statements.append)
        for _ in range(3):
            await self.service.presence(self.target, joined=True)
        self.assertFalse(any(query.startswith("BEGIN") for query in statements))
        self.assertFalse(self.cog.case_publications._wake.is_set())
        number = await self.execute("warning", "test")
        for _ in range(3):
            self.assertEqual(len(await self.history.member_cases(10, 42, None)), 1)
            self.assertIsNotNone(await self.history.case_detail(10, number))
        self.assertEqual(statements.count("COMMIT"), 1)
        self.assertEqual(sum("FROM moderation_cases" in query for query in statements), 6)
        self.assertEqual(sum("LEFT JOIN moderation_cases" in query for query in statements), 3)
        with self.history.database.connection() as reused:
            self.assertIs(connection, reused)
        self.history.database.close()
        with self.assertRaises(sqlite3.ProgrammingError):
            connection.execute("SELECT 1")
        self.history.database.open()
        self.assertIsNotNone(await self.history.case_detail(10, number))

    async def test_warnflags_confirms_only_reviewed_flags_once(self):
        second = NS(id=43, top_role=3, bot=False)
        third = NS(id=44, top_role=3, bot=False)
        newcomers = NS(id=45, top_role=3, bot=False)
        self.target.bot = self.actor.bot = False
        self.me.bot = True
        normal = [self.target, second, third, self.actor, self.me]
        burst = [self.target]

        async def users(*, type, limit):
            for member in normal if type == "normal" else burst:
                yield member

        reaction = NS(emoji="<:renamed:123>", normal_count=5, burst_count=1, users=users)
        url = "https://discord.com/channels/10/22/23"
        post = NS(id=23, jump_url=url, reactions=[NS(emoji="other"), reaction])
        source = NS(id=22, fetch_message=AsyncMock(return_value=post))
        self.guild.default_role = object()
        perms = NS(manage_messages=True, view_channel=True)
        staff = NS(id=24, permissions_for=lambda member: perms if member is self.actor else NS(view_channel=False))
        self.guild.get_channel = {22: source, 24: staff}.get
        self.guild.get_channel_or_thread = self.guild.get_channel
        self.guild.get_member = {member.id: member for member in [*normal, newcomers]}.get
        self.bot.get_cog = lambda name: self.cog
        self.ctx.bot = self.bot
        self.ctx.channel = staff
        self.ctx.send = AsyncMock()
        self.cog._reaction_reviews = {}
        self.cog._reaction_presets = {10: self.module.ReactionPresetSettings(
            enabled=True, channels=frozenset({22}), alert_channel=25, alert_emoji="<:flag:123>",
        )}
        self.cog._settings_store = self.module.resolve_settings_store(NS(), self.path.parent)
        await self.cog._settings_store.initialize()
        await self.cog._settings_store.claim_reaction_alert(10, 23)
        click = NS(id=123, client=self.bot, guild_id=10, channel_id=24, user=self.actor,
                   response=AsyncMock(), edit_original_response=AsyncMock())

        async def preview():
            await self.cog.warnflags.callback(self.cog, self.ctx, arguments=url + " False flag")
            return self.ctx.send.await_args.kwargs["view"]

        with patch.object(self.module.discord, "ReactionType", NS(normal="normal", burst="burst"), create=True):
            view = await preview()
            self.assertFalse(self.service.ledger.active(10, "warning"))
            self.assertFalse(self.ctx.send.await_args.kwargs["allowed_mentions"].users)
            perms.manage_messages = False
            await view.children[0].callback(click)
            self.assertFalse(self.service.ledger.active(10, "warning"))
            perms.manage_messages = True
            first, other = await preview(), await preview()
            normal.remove(third)
            normal.append(newcomers)
            await asyncio.gather(first.children[0].callback(click), other.children[0].callback(click))
            rows = self.service.ledger.active(10, "warning")
            self.assertEqual(sorted(row["target_id"] for row in rows), [42, 43])
            self.assertTrue(all(row["points"] == 0 and row["reason"] == "False flag" for row in rows))
            self.assertEqual({row["case_number"] for row in rows}, {9439})
            self.assertEqual(len(await self.history.pending_publications()), 1)

    async def test_group_warning_has_one_number_and_a_separate_lift_per_decision(self):
        members = [self.target, NS(id=43, top_role=1), NS(id=44, top_role=2)]
        self.guild.get_member = {member.id: member for member in [self.actor, *members]}.get
        keys = {member.id: f"test:{member.id}" for member in members}
        number, count = await self.service.warn_group(self.guild, self.actor, keys, "test", "Spam", points=2)
        self.assertEqual((number, count), (9439, 3))
        original, = await self.history.pending_publications()
        self.assertTrue(self.service.ledger.claim_post(original, "receipt"))
        await self.cog.case_publications.receipt(10, 51, "receipt", 101)
        self.assertEqual(await self.service.warn_group(self.guild, self.actor, keys, "test", "Spam", points=2), (None, 0))
        await self.service.unwarn_group(self.ctx, number, [42], "Appeal accepted")
        state = await self.history.case_detail(10, number)
        self.assertEqual(state["status"], "active")
        self.assertFalse(await self.history.delete_case(state, 21, "early"))
        self.assertEqual((await self.history.member_cases(10, 42, "warn"))[0]["status"], "lifted")
        self.assertEqual((await self.history.member_cases(10, 43, "warn"))[0]["status"], "active")
        self.assertFalse(self.service.ledger.active(10, "warning", 42))
        self.assertEqual(self.service.ledger.active(10, "warning", 43)[0]["points"], 2)
        self.ctx.message.id += 1
        await self.service.unwarn_group(self.ctx, number, [43, 44], "Reviewed")
        detail = await self.history.case_detail(10, number)
        self.assertEqual(detail["status"], "lifted")
        self.assertEqual([p["state"] for p in detail["publications"]], ["updated", "creating", "creating"])
        self.assertEqual([p["number"] for p in detail["publications"]], [number] * 3)
        self.assertFalse(self.service.ledger.active(10, "warning"))
        self.assertEqual(await self.execute("warning", "next"), 9440)
        self.assertTrue(await self.history.delete_case(detail, 21, "Test"))
        self.assertFalse(await self.history.member_cases(10, 43, "warn"))
        await self.history.delete_user_data(42, requester="discord_deleted_user")
        deleted = await self.history.case_detail(10, number, deleted=True)
        self.assertEqual(deleted["events"][-1]["event_type"], "deleted")
        self.assertIsNone(deleted["events"][-1]["reason"])

    async def test_massban_recovers_in_one_case_with_independent_unbans_and_statistics(self):
        group = "massban:100"
        first = await self.execute("ban", "first", group_key=group)
        other = NS(id=43, top_role=1)
        self.guild.ban.side_effect = OSError()
        with self.assertRaises(self.service.Unconfirmed):
            await self.service.execute(guild=self.guild, actor=self.actor, target=other, action="ban",
                                       request_id="second", group_key=group)
        reopened = self.module.NHModerationHistory(self.path)
        await reopened.initialize()
        self.service.ledger = reopened.ledger
        pending, = reopened.ledger.pending_operations(10)
        await self.service._settle_pending(self.guild, pending)
        self.assertEqual(await self.service.completed_case(10, "second", 43), first)
        self.assertEqual(len(await reopened.pending_publications()), 1)
        self.assertEqual(await self.execute("unban", "lift"), first)
        self.assertFalse(await self.service.active_case(10, 42, "ban"))
        self.assertEqual((await self.service.active_case(10, 43, "ban"))["case_number"], first)
        self.assertEqual((await reopened.case_detail(10, first))["status"], "active")
        await self.service.observe(self.guild, target_id=43, action="unban", request_id="manual", occurred_at=time())
        detail = await reopened.case_detail(10, first)
        self.assertEqual(detail["status"], "lifted")
        self.assertEqual([p["kind"] for p in detail["publications"]], ["original", "unban", "unban"])
        query = self.module.BanChartQuery(10, include_automation=True)
        self.assertEqual((await reopened.get_ban_chart(query)).total_count, 2)
        self.assertTrue(await reopened.delete_case(detail, 21, "test"))
        self.assertEqual((await reopened.get_ban_chart(query)).total_count, 0)

    async def test_late_massban_success_and_group_reason_append_without_changing_original(self):
        group = "massban:100"
        number = await self.execute("ban", "first", group_key=group, reason="Spam")
        original, = await self.history.pending_publications()
        ledger = self.service.ledger
        self.assertTrue(ledger.claim_post(original, "receipt"))
        await self.cog.case_publications.receipt(10, 51, "receipt", 101)
        other = NS(id=43, top_role=1)
        self.guild.ban.side_effect = OSError()
        with self.assertRaises(self.service.Unconfirmed):
            await self.service.execute(guild=self.guild, actor=self.actor, target=other, action="ban",
                                       request_id="second", group_key=group, reason="Spam")
        pending, = ledger.pending_operations(10)
        await self.service._settle_pending(self.guild, pending)
        await self.service._settle_pending(self.guild, pending)
        detail = await self.history.case_detail(10, number)
        self.assertTrue(await self.history.correct_reason(detail, 21, "Raid"))
        detail = await self.history.case_detail(10, number)
        self.assertEqual([p["kind"] for p in detail["publications"]], ["original", "ban", "reason"])
        self.assertEqual(detail["publications"][0]["state"], "updated")
        self.assertEqual([m["original_event_id"] for m in detail["members"]],
                         [p["event_id"] for p in detail["publications"][:2]])
        self.assertEqual(detail["events"][0]["reason"], "Spam")
        self.assertEqual(detail["reason"], "Raid")
        await self.history.delete_user_data(42, requester="discord_deleted_user")
        self.assertFalse(await self.history.member_cases(10, 42, "ban"))
        self.assertEqual((await self.service.active_case(10, 43, "ban"))["case_number"], number)
        await self.history.delete_guild_data(10)
        with self.history.database.connection() as db:
            self.assertFalse(db.execute("SELECT * FROM moderation_case_members").fetchall())
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    async def test_group_warning_rollback_and_independent_retry(self):
        keys = {42: "test:42", 43: "test:43"}
        self.guild.get_member = {21: self.actor, 42: self.target, 43: NS(id=43, top_role=1)}.get
        with self.history.database.connection() as db:
            db.execute("""CREATE TEMP TRIGGER fail_second BEFORE INSERT ON moderation_case_members
                          WHEN NEW.target_id = 43 BEGIN SELECT RAISE(ABORT, 'fail second'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "fail second"):
            await self.service.warn_group(self.guild, self.actor, keys, "group", "Spam")
        self.assertFalse(await self.history.pending_publications())
        self.assertFalse(self.service.ledger.active(10, "warning"))
        self.assertIsNone(self.service.ledger.operation(10, "test:42"))
        with self.history.database.connection() as db:
            db.execute("DROP TRIGGER fail_second")
        self.assertEqual(await self.service.warn_group(self.guild, self.actor, keys, "group", "Spam"), (9439, 2))

    async def test_warnings_reserve_numbers_and_lift_once(self):
        first, retry, second = await asyncio.gather(
            self.execute("warning", "a", points=3), self.execute("warning", "a", points=3),
            self.execute("warning", "b", reason="No points"),
        )
        self.assertEqual((first, retry, second), (9439, 9439, 9440))
        self.assertEqual(sum(r["points"] for r in self.service.ledger.active(10, "warning", 42)), 3)
        await self.service.amend(self.ctx, first, "unwarned", "Mistake")
        with self.assertRaisesRegex(Exception, "No matching active"):
            await self.service.amend(self.ctx, first, "unwarned", "Again")
        rows = self.service.ledger.active(10, "warning", 42)
        self.assertEqual([r["points"] for r in rows], [0])
        self.assertEqual(len(await self.history.member_cases(10, 42, "warn")), 2)
        case = await self.history.case_detail(10, first)
        self.assertEqual(case["events"][-1]["reason"], "Mistake")
        self.assertEqual(case["status"], "lifted")
        self.assertFalse(self.service.ledger.active(11, "warning", 42))

    async def test_role_changes_are_idempotent_and_leave_timeouts_alone(self):
        self.target.timed_out_until = time() + 60
        previous = self.target.timed_out_until
        number = await self.execute("smute", "a", expires_at=time() + 30)
        self.target.add_roles.assert_awaited_once()
        self.target.roles.append(self.role)
        await self.service.observe(
            self.guild, target_id=42, action="smute", request_id="discord", occurred_at=time(), role_id=52,
        )
        self.assertEqual(len(await self.service.active_mutes(10)), 1)
        self.assertEqual(await self.execute("sunmute", "b"), number)
        self.assertEqual(self.target.timed_out_until, previous)
        self.target.remove_roles.assert_awaited_once()
        with self.assertRaisesRegex(Exception, "No matching active"):
            await self.execute("sunmute", "c")
        self.assertEqual(len(await self.history.member_cases(10, 42, "mute")), 1)

    async def test_sticky_transfer_is_announced_only_when_the_role_moves(self):
        misc = NS(release_sticky_role=AsyncMock(side_effect=[True, False]))
        self.bot.get_cog = {"NHMisc": misc}.get
        self.cog._mute_role_locks = {}
        self.cog._require_private_channel = Mock()
        self.guild.owner_id = self.actor.id
        config = NS(get_raw=AsyncMock(return_value=None), set_raw=AsyncMock())
        self.cog.config = NS(guild=lambda guild: config)
        self.ctx.command = NS(qualified_name="nhmod mute role", usage="<role>")
        self.role.name = "Muted"
        with patch.object(self.module, "send_private_reply", new_callable=AsyncMock) as reply:
            for _ in range(2):
                await self.cog.nhmod_mute_role.callback(self.cog, self.ctx, self.role)
        config.set_raw.assert_awaited_with("mute_role_id", value=52)
        misc.release_sticky_role.assert_awaited_with(10, 52)
        first, second = reply.await_args_list
        self.assertIn("Moved Muted from NHMisc Sticky Roles to NHModeration", first.args[1])
        self.assertNotIn("Moved", second.args[1])

    async def test_imported_roles_move_once_and_keep_snapshots(self):
        store = load_nhmisc_module("sticky_roles").StickyRoleStore(self.path.with_name("sticky.sqlite"))
        await store.initialize()
        await store.add_sticky_role(10, 52)
        await store.add_sticky_role(10, 53)
        await store.replace_member_roles(10, 42, {52, 53})
        misc = NS(configured_sticky_role_ids=store.get_sticky_roles, release_sticky_role=store.unconfigure_sticky_role)
        self.bot.get_cog = {"NHMisc": misc}.get
        self.cog._mute_role_locks = {}
        self.cog._support = NS(send_error_notice=AsyncMock())
        self.role.name = "Muted"
        await self.cog._claim_sticky_roles(self.guild)
        await self.cog._claim_sticky_roles(self.guild)
        self.assertEqual(await store.get_sticky_roles(10), {53})
        self.assertEqual(await store.get_member_roles(10, 42), {52, 53})
        self.cog._support.send_error_notice.assert_awaited_once_with(
            10, "Moved Muted from NHMisc Sticky Roles to NHModeration",
        )

    async def test_sticky_rejoin_cancels_the_old_deadline(self):
        number = await self.execute("smute", "a", expires_at=time() + 30)
        original = await self.history.case_detail(10, number)
        await self.service.presence(self.target, joined=False)
        self.assertEqual(self.service.ledger.due(time() + 60), [])
        await self.service.presence(self.target, joined=True)
        restored = await self.history.case_detail(10, number)
        self.assertIsNone(restored["expires_at"])
        self.assertEqual(restored["pre_rejoin_expiry"], original["expires_at"])
        self.assertEqual(restored["events"], original["events"])
        self.assertEqual(restored["moderator_id"], self.actor.id)
        self.assertEqual(len(await self.history.member_cases(10, 42, "mute")), 1)
        await self.service.expire(self.guild, original)
        self.target.remove_roles.assert_not_awaited()

    async def test_hierarchy_both_owner_exemptions_and_bot_limit(self):
        self.target.top_role = self.actor.top_role
        with self.assertRaisesRegex(Exception, "outrank"):
            await self.execute("kick", "equal")
        self.target.top_role += 1
        with self.assertRaisesRegex(Exception, "outrank"):
            await self.execute("kick", "higher")
        self.bot.is_owner.return_value = True
        await self.execute("kick", "bot-owner")
        self.bot.is_owner.return_value = False
        self.guild.owner_id = self.actor.id
        await self.execute("kick", "guild-owner")
        self.target.top_role = self.me.top_role
        with self.assertRaisesRegex(Exception, "outrank"):
            await self.execute("kick", "bot-limit")
        with self.assertRaises(self.service.Rejected) as refused:
            await self.service.execute(guild=self.guild, target=self.actor, actor=self.actor,
                                       action="kick", request_id="self")
        self.assertIn(str(refused.exception), self.self_target_replies())
        self.assertEqual(self.guild.kick.await_count, 2)

    def self_target_replies(self):
        return tuple(self.module.case_messages.text(f"self_target.{index}") for index in range(1, 6))

    async def test_self_target_refusals_use_random_replies_without_recording_a_case(self):
        replies = self.self_target_replies()
        self.assertEqual(replies, (
            "I cannot let you do that, self-harm is bad 😔",
            "You can't ban yourself, believe me, I checked",
            "Self-ban denied, please stay, the server needs you... probably",
            "Nope, if you want out you'll have to leave the old-fashioned way",
            "Banning yourself is against the rules, ironically",
        ))
        sanctions = sys.modules["NHCogs.nhmoderation.sanctions"]
        owner = NS(id=20, top_role=20)
        self.guild.get_member = {21: self.actor, 42: self.target, 99: self.me, 20: owner}.get
        self.guild.owner_id = 20
        protected = self.module.case_messages.text("protected")
        with patch.object(sanctions.random, "choice", side_effect=lambda choices: choices[2]) as choose:
            for action in ("ban", "kick", "warning", "smute", "voicemute", "voiceban", "tempban"):
                with self.subTest(action=action):
                    with self.assertRaises(self.service.Rejected) as refused:
                        await self.service.execute(
                            guild=self.guild, target=self.actor, actor=self.actor,
                            action=action, request_id=f"self:{action}",
                        )
                    self.assertEqual(str(refused.exception), replies[2])
                    choose.assert_called_with(sanctions.SELF_TARGET_KEYS)
        self.guild.ban.assert_not_awaited()
        self.guild.kick.assert_not_awaited()
        self.target.add_roles.assert_not_awaited()
        self.assertFalse(await self.history.member_cases(10, 21, None))
        self.assertFalse(self.service.ledger.pending_operations(10, 21))

        self.guild.owner_id = self.actor.id
        with self.assertRaises(self.service.Rejected) as refused:
            await self.service.execute(
                guild=self.guild, target=self.actor, actor=self.actor, action="ban", request_id="self-owner",
            )
        self.assertIn(str(refused.exception), replies)
        self.guild.owner_id = 20

        for target, request_id in ((owner, "owner"), (self.me, "bot")):
            with self.subTest(target=request_id):
                with self.assertRaises(self.service.Rejected) as refused:
                    await self.service.execute(
                        guild=self.guild, target=target, actor=self.actor, action="ban", request_id=request_id,
                    )
                self.assertEqual(str(refused.exception), protected)

        with self.assertRaises(self.service.Rejected) as refused:
            await self.service.execute(
                guild=self.guild, target=self.me, actor=self.me, action="ban", request_id="bot-self",
            )
        self.assertEqual(str(refused.exception), protected)

        for action in ("unban", "sunmute", "voiceunmute", "voiceunban"):
            with self.subTest(action=action):
                with self.assertRaises(self.service.Rejected) as refused:
                    await self.service.execute(
                        guild=self.guild, target=self.actor, actor=self.actor,
                        action=action, request_id=f"lift:{action}",
                    )
                self.assertEqual(str(refused.exception), protected)

        keys = {self.actor.id: "masswarn-self", self.target.id: "masswarn-other"}
        number, count = await self.service.warn_group(self.guild, self.actor, keys, "masswarn", "Spam")
        self.assertEqual(count, 1)
        self.assertIsNone((await self.history.case_detail(10, number))["target_id"])
        self.assertEqual(
            [row["target_id"] for row in self.service.ledger.active(10, "warning")],
            [self.target.id],
        )

        moderator = NS(id=22, top_role=8)
        self.guild.get_member = {21: self.actor, 22: moderator, 42: self.target, 99: self.me, 20: owner}.get
        own_warning = await self.service.execute(
            guild=self.guild, target=self.actor, actor=moderator, action="warning", request_id="warn-self",
        )
        with self.assertRaises(self.service.Rejected) as refused:
            await self.service.amend(self.ctx, own_warning, "unwarned", None)
        self.assertEqual(str(refused.exception), protected)
        self.assertEqual((await self.history.case_detail(10, own_warning))["status"], "active")

    async def test_self_target_command_replies_follow_the_shared_check(self):
        replies = self.self_target_replies()
        protected = self.module.case_messages.text("protected")
        actor_id, owner_id, bot_id = 125000000000000021, 125000000000000020, 125000000000000099
        self.actor.id = actor_id
        self.me.id = bot_id
        owner = NS(id=owner_id, top_role=20)
        self.guild.owner_id = owner_id
        self.guild.me = self.me
        members = {actor_id: self.actor, 42: self.target, bot_id: self.me, owner_id: owner}
        self.guild.get_member = members.get
        self.bot.get_user = members.get
        defaults = {"ban_days": 0, "ban_replies": [], "voiceban_replies": []}
        self.cog.config = NS(guild=lambda guild: NS(
            get_raw=AsyncMock(side_effect=lambda key, default=None: defaults.get(key, default if default is not None else 52)),
        ))
        self.ctx.bot = self.bot
        self.ctx.channel = NS(id=22)
        self.ctx.send = AsyncMock()
        sanctions = sys.modules["NHCogs.nhmoderation.sanctions"]
        send_reply = sys.modules["NHCogs.command_reply"].send_reply

        async def invoke(name, *arguments):
            self.ctx.send.reset_mock()
            with self.assertRaises(self.service.Rejected) as refused:
                await getattr(self.module.NHModeration, name).callback(self.cog, self.ctx, *arguments)
            await send_reply(self.ctx, str(refused.exception))
            return self.ctx.send.await_args.args[0]

        with patch.object(sanctions.random, "choice", side_effect=lambda choices: choices[0]):
            self.assertEqual(await invoke("ban", str(actor_id)), replies[0])
            self.assertEqual(await invoke("kick", str(actor_id)), replies[0])
            self.assertEqual(await invoke("warn", str(actor_id)), replies[0])
        self.assertEqual(await invoke("ban", str(owner_id)), protected)
        self.assertEqual(await invoke("ban", str(bot_id)), protected)
        self.assertEqual(await invoke("unban", str(actor_id)), protected)
        self.guild.ban.assert_not_awaited()
        self.guild.kick.assert_not_awaited()
        self.assertFalse(await self.history.member_cases(10, actor_id, None))

    async def test_rejected_then_retried_and_uncertain_bans(self):
        rejected = self.module.discord.HTTPException()
        rejected.status = 403
        self.guild.ban.side_effect = rejected
        with self.assertRaisesRegex(Exception, "rejected"):
            await self.execute("tempban", "retry", expires_at=time() + 90)
        self.assertFalse(await self.history.member_cases(10, 42, None))
        self.guild.ban.side_effect = None
        number = await self.execute("tempban", "retry", expires_at=time() + 90, days=3)
        self.assertEqual(self.guild.ban.await_args.kwargs["delete_message_seconds"], 259200)
        self.assertEqual(await self.execute("ban", "upgrade"), number)
        self.assertIsNone((await self.history.case_detail(10, number))["expires_at"])
        self.assertEqual(self.guild.ban.await_count, 2)
        self.assertEqual(await self.execute("unban", "unban"), number)
        self.guild.ban.side_effect = OSError("network")
        for _ in range(2):
            with self.assertRaises(self.module.Sanctions.Unconfirmed):
                await self.execute("ban", "uncertain")
        self.assertEqual(self.guild.ban.await_count, 3)
        self.assertFalse(self.service.ledger.due(time() + 180))
        self.cog._report_background_error.assert_not_awaited()

    async def test_delayed_attribution_and_timeout_changes(self):
        values = {"target_id": 42, "action": "timeout", "occurred_at": time(), "expires_at": time() + 900}
        await self.service.observe(self.guild, request_id="one", **values)
        await self.service.observe(self.guild, request_id="one", actor_id=21, reason="Flood", **values)
        values["expires_at"] += 180
        await self.service.observe(self.guild, request_id="two", actor_id=21, **values)
        case = await self.history.case_detail(10, 9439)
        self.assertEqual((case["moderator_id"], case["reason"]), (21, "Flood"))
        self.assertEqual(case["events"][-1]["event_type"], "duration")
        self.assertEqual(case["expires_at"], values["expires_at"])
        self.assertFalse(await self.service.active_mutes(10))
        self.assertEqual(len(await self.history.member_cases(10, 42, "mute")), 1)

    async def test_late_post_receipt_after_edit_then_delete(self):
        number = await self.execute("kick", "first")
        ledger = self.service.ledger
        post, = await self.history.pending_publications()
        self.assertTrue(ledger.claim_post(post, "nhc-1"))
        self.assertFalse(ledger.claim_post(post, "nhc-2"))
        self.assertTrue(await self.history.correct_reason(await self.history.case_detail(10, number), 21, "Edit"))
        self.assertTrue(await self.history.delete_case(await self.history.case_detail(10, number), 21, None))
        self.assertFalse(ledger.post_result(11, 51, "nhc-1", 100))
        self.assertTrue(ledger.post_result(10, 51, "nhc-1", 100))
        self.assertFalse(ledger.post_result(10, 51, "nhc-1", 101))
        removal, = await self.history.pending_publications()
        self.assertEqual((removal["state"], removal["message_id"]), ("removing", 100))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())

    async def test_transparency_posts_lift_without_editing_original(self):
        channel = NS(
            guild=self.guild, id=51, send=AsyncMock(return_value=NS(id=999)),
            permissions_for=lambda me: NS(view_channel=True, send_messages=True, embed_links=True),
            get_partial_message=Mock(return_value=NS(edit=AsyncMock())),
        )
        self.guild.get_channel = {51: channel}.get
        number = await self.execute("warning", "a", points=1, reason="@everyone")
        worker = self.cog.case_publications
        post, = await self.history.pending_publications()
        with patch.object(self.module.discord, "Embed", create=True, new=MagicMock()):
            await worker.deliver(post)
            await worker.deliver(post)
            channel.send.assert_awaited_once()
            self.assertFalse(channel.send.await_args.kwargs["allowed_mentions"].everyone)
            self.assertFalse(await self.history.pending_publications())
            await self.service.amend(self.ctx, number, "unwarned", "Mistaken identity")
            lift, = await self.history.pending_publications()
            self.assertEqual((lift["number"], lift["kind"]), (number, "unwarned"))
            channel.get_partial_message.assert_not_called()
            channel.send.return_value = NS(id=1000)
            await worker.deliver(lift)
            await worker.deliver(lift)
            self.assertEqual(channel.send.await_count, 2)
            self.assertEqual(channel.send.await_args.kwargs["embed"].url, "https://discord.com/channels/10/51/999")
            self.assertFalse(channel.send.await_args.kwargs["allowed_mentions"].everyone)
        case = await self.history.case_detail(10, number)
        self.assertEqual([p["message_id"] for p in case["publications"]], [999, 1000])
        self.assertTrue(await self.history.correct_reason(case, 21, "Revised"))
        correction, = await self.history.pending_publications()
        self.assertEqual(correction["message_id"], 999)
        self.assertTrue(await self.history.delete_case(await self.history.case_detail(10, number), 21, None))
        self.assertEqual({p["message_id"] for p in await self.history.pending_publications()}, {999, 1000})

    async def test_missing_original_does_not_block_unban_or_invent_a_link(self):
        number = await self.execute("ban", "ban", reason="Original reason")
        original, = await self.history.pending_publications()
        await self.history.finish_publication(original, "post_failed")
        self.assertEqual(await self.execute("unban", "lift", reason="Appeal accepted"), number)
        lift, = await self.history.pending_publications()
        case = await self.history.case_detail(10, number)
        with patch.object(self.module.discord, "Embed", create=True) as embed:
            self.module.case_messages.transparency_payload(self.bot, self.guild, case, lift)
            self.assertEqual(embed.call_args.kwargs["title"], f"Case #{number} | Unban \U0001f54a\ufe0f")
            self.assertEqual(embed.call_args.kwargs["description"], "**Reason:** Appeal accepted")
            self.assertIsNone(embed.return_value.url)

    async def test_unban_delivery_survives_restart_and_late_attribution(self):
        number = await self.execute("ban", "ban", reason="Spam")
        await self.service.observe(
            self.guild, target_id=42, action="unban", request_id="manual", occurred_at=time(),
        )
        original, lift = await self.history.pending_publications()
        self.assertEqual((original["number"], lift["number"]), (number, number))
        ledger = self.service.ledger
        self.assertTrue(ledger.claim_post(original, "nhc-ban"))
        self.assertTrue(ledger.claim_post(lift, "nhc-unban"))
        self.assertTrue(ledger.post_result(10, 51, "nhc-ban", 111))
        ledger.recover_posts()
        await self.service.observe(
            self.guild, target_id=42, action="unban", request_id="manual", occurred_at=time(),
            actor_id=21, reason="Appeal accepted",
        )
        self.assertFalse(await self.history.pending_publications())
        self.assertTrue(ledger.post_result(10, 51, "nhc-unban", 222))
        edit, = await self.history.pending_publications()
        self.assertEqual((edit["kind"], edit["message_id"], edit["state"]), ("unban", 222, "editing"))
        self.assertFalse(ledger.post_result(10, 51, "nhc-unban", 333))
        self.assertEqual(len(await self.history.member_cases(10, 42, "ban")), 1)

    async def test_imported_mute_without_role_links_the_first_confirmed_restoration(self):
        history = self.module.NHModerationHistory(self.path.with_name("import.sqlite"))
        history._store.import_red_cases(RedSnapshot(
            guild_id=10, bot_id=99, digest="import", imported_at=history.utc_now(),
            cases={1: red_case(1, "smute", until=1800000000)}, log_settings={"mod_log": 51, "latest_case_number": 1},
            warnings={}, mutes={"42": {"member": 42, "until": 1800000000, "author": 21}}, mod={},
        ))
        history.database.open()
        self.addCleanup(history.database.close)
        await history.initialize()
        self.cog.history = history
        service = self.module.Sanctions(self.cog)
        await service.presence(self.target, joined=False)
        await service.presence(self.target, joined=True, restored_role_id=53)
        self.assertTrue((await history.case_detail(10, 1))["restore_pending"])
        await service.presence(self.target, joined=True, restored_role_id=52)
        self.target.roles = [self.role]
        await service.presence(self.target, joined=True)
        case = await history.case_detail(10, 1)
        self.assertFalse(case["restore_pending"])
        self.assertEqual(case["role_id"], 52)
        self.assertEqual(case["pre_rejoin_expiry"], 1800000000)
        self.assertEqual([p["kind"] for p in case["publications"]].count("rejoined"), 1)

    async def test_repeated_returns_and_duration_changes_keep_one_case_and_original_terms(self):
        started = time()
        with patch(self.service.__module__ + ".time", return_value=started):
            number = await self.execute("smute", "first", expires_at=started + 3600)
        for i in (2, 4):
            self.ctx.message.id += 1
            with patch.object(self.module.commands, "parse_timedelta", create=True, return_value=timedelta(hours=i)):
                await self.service.amend(self.ctx, number, "duration", None, f"{i}h")
            scheduled = await self.history.case_detail(10, number)
            await self.service.presence(self.target, joined=False)
            await self.service.presence(self.target, joined=True)
            self.assertTrue((await self.history.case_detail(10, number))["restore_pending"])
            for _ in range(2):
                await self.service.presence(self.target, joined=True, restored_role_id=self.role.id)
        reopened = self.module.NHModerationHistory(self.path)
        await reopened.initialize()
        case = await reopened.case_detail(10, number)
        self.assertEqual(case["pre_rejoin_expiry"], scheduled["expires_at"])
        self.assertIsNone(case["expires_at"])
        self.assertFalse(reopened.ledger.due(time() + 99999))
        self.assertEqual(len(await reopened.member_cases(10, 42, "mute")), 1)
        self.assertEqual(await self.execute("warning", "next"), number + 1)
        posts = case["publications"]
        self.assertEqual([p["kind"] for p in posts], ["original", "duration", "rejoined", "duration", "rejoined"])
        self.assertEqual(len({p["event_id"] for p in posts}), 5)
        self.ctx.bot = self.bot
        messages = self.module.case_messages
        with patch.object(self.module.discord, "Embed", create=True) as embed:
            list(messages.case_embeds(self.ctx, case))
            fields = {c.kwargs["name"]: c.kwargs["value"] for c in embed.return_value.add_field.call_args_list}
            self.assertEqual(fields["Previous deadline"], f"<t:{int(scheduled['expires_at'])}:f>")
            self.assertEqual(fields["Previous duration"], "4h")
            self.assertEqual(fields["After rejoining"], "Indefinite")
        expected = [("Duration", "1h"), ("New deadline", f"<t:{int(started + 7200)}:f>"),
                    ("Duration", "Indefinite"), ("New deadline", f"<t:{int(started + 14400)}:f>"),
                    ("Duration", "Indefinite")]
        for post, (label, value) in zip(posts, expected, strict=True):
            with patch.object(self.module.discord, "Embed", create=True) as embed:
                messages.transparency_payload(self.bot, self.guild, case, post)
                fields = {c.kwargs["name"]: c.kwargs["value"] for c in embed.return_value.add_field.call_args_list}
                self.assertEqual(fields[label], value)
                self.assertNotIn("After rejoining", fields)
            nonce = f"receipt-{post['event_id']}"
            self.assertTrue(reopened.ledger.claim_post(post, nonce))
            self.assertTrue(reopened.ledger.post_result(10, 51, nonce, 100 + post["event_id"]))
        self.assertFalse([p for p in await reopened.pending_publications() if p["number"] == number])
        self.assertTrue(await reopened.correct_reason(case, 21, "Correction"))
        update, = [p for p in await reopened.pending_publications() if p["number"] == number]
        self.assertEqual(update["event_id"], posts[0]["event_id"])

    async def test_old_deadline_cannot_lift_a_replacement_ban_after_restart(self):
        number = await self.execute("tempban", "first", expires_at=time() - 1)
        original, = self.service.ledger.due()
        await self.service.observe(
            self.guild, target_id=42, action="unban", request_id="manual", occurred_at=time(), actor_id=21,
        )
        self.assertNotEqual(await self.execute("ban", "second"), number)
        await self.history.initialize()
        await self.module.Sanctions(self.cog).expire(self.guild, original)
        self.guild.unban.assert_not_awaited()
        self.assertFalse(self.service.ledger.due())

    async def test_expiry_reports_missing_audit_access_and_retries_without_lifting_early(self):
        await self.execute("tempban", "first", expires_at=time() - 1)
        row, = self.service.ledger.due()
        self.me.guild_permissions.view_audit_log = False
        self.bot.wait_until_red_ready = AsyncMock()
        self.service._recover_guild = AsyncMock()
        self.service._wake.wait = AsyncMock(side_effect=asyncio.CancelledError)
        with self.assertRaises(asyncio.CancelledError):
            await self.service.run()
        self.cog._report_background_error.assert_awaited_once()
        guild, action, error = self.cog._report_background_error.await_args.args
        self.assertEqual((guild, action), (self.guild, "expire moderation case"))
        self.assertIn("View Audit Log", str(error))
        self.assertEqual(self.service.ledger.due(), [row])
        self.guild.unban.assert_not_awaited()

        self.me.guild_permissions.view_audit_log = True
        denied = True

        async def audits(**kwargs):
            if denied:
                raise self.module.discord.Forbidden()
            yield NS(target=NS(id=43))

        self.guild.audit_logs = audits
        with patch.object(self.module.discord, "AuditLogAction", create=True, new=NS(unban=1)):
            with self.assertRaisesRegex(self.service.Unconfirmed, "View Audit Log"):
                await self.service.expire(self.guild, row)
            self.guild.unban.assert_not_awaited()
            self.assertEqual(self.service.ledger.due(), [row])
            denied = False
            await self.service.expire(self.guild, row)
            await self.service.expire(self.guild, row)
        self.guild.unban.assert_awaited_once()
        self.assertFalse(self.service.ledger.due())

    async def test_absent_ban_can_expire_without_audit_access(self):
        await self.execute("tempban", "first", expires_at=time() - 1)
        row, = self.service.ledger.due()
        self.me.guild_permissions.view_audit_log = False
        missing = self.module.discord.NotFound()
        missing.code = 10026
        self.guild.fetch_ban.side_effect = missing
        await self.service.expire(self.guild, row)
        self.guild.unban.assert_not_awaited()
        self.assertFalse(self.service.ledger.due())

    async def test_unban_during_disconnect_blocks_automatic_unban(self):
        await self.execute("tempban", "first", expires_at=time() - 1)
        row, = self.service.ledger.due()
        self.guild.fetch_ban = AsyncMock()
        entries = [NS(target=self.target)]

        async def audits(**kwargs):
            for entry in entries:
                yield entry

        self.guild.audit_logs = audits
        with patch.object(self.module.discord, "AuditLogAction", create=True, new=NS(unban=1)):
            with self.assertRaises(self.module.Sanctions.Unconfirmed):
                await self.service.expire(self.guild, row)
            self.guild.unban.assert_not_awaited()
            entries.clear()
            await self.service.expire(self.guild, row)
            await self.service.expire(self.guild, row)
        self.guild.unban.assert_awaited_once()
        self.assertFalse(self.service.ledger.due())

    async def test_duration_forms_and_revision_guard_on_old_indefinite_sanctions(self):
        parser = patch.object(
            self.module.commands, "parse_timedelta", create=True, new=lambda value: timedelta(days=int(value[:-1])),
        )
        parser.start()
        self.addCleanup(parser.stop)
        day = 86400
        now = time()
        for index, action in enumerate(("ban", "smute")):
            self.me.guild_permissions.view_audit_log = action == "ban"
            await self.service.observe(
                self.guild, target_id=42, action=action, request_id=action, occurred_at=now - 8 * day,
            )
            number = 9439 + index
            with patch(self.service.__module__ + ".time", return_value=now):
                for i, duration in enumerate(("7d", "8d", "-7d", "permanent", "+7d", "-7d", "9d", "+2d", "-1d", "permanent")):
                    self.ctx.message.id += 1
                    if i in (0, 1, 2, 3, 5):
                        with self.assertRaises(self.module.commands.BadArgument):
                            await self.service.amend(self.ctx, number, "duration", None, duration)
                        continue
                    await self.service.amend(self.ctx, number, "duration", None, duration)
                    case = await self.history.case_detail(10, number)
                    expected = {4: 7, 6: 1, 7: 3, 8: 2}.get(i)
                    self.assertEqual(case["expires_at"], now + expected * day if expected else None)
                    if i == 4:
                        await self.history.initialize()
                        stale, = self.service.ledger.due(now + 8 * day)
            with patch(self.service.__module__ + ".time", return_value=now + 9 * day):
                await self.module.Sanctions(self.cog).expire(self.guild, stale)
            self.assertFalse(self.service.ledger.due(now + 10 * day))
        self.guild.unban.assert_not_awaited()
        self.target.remove_roles.assert_not_awaited()

    async def test_expiry_detects_a_rejoin_missed_during_downtime(self):
        number = await self.execute("smute", "mute", expires_at=time() - 1)
        row, = self.service.ledger.due()
        self.target.joined_at = datetime.now(timezone.utc)
        self.target.roles.append(self.role)
        self.guild.fetch_member = AsyncMock(return_value=self.target)
        await self.service.expire(self.guild, row)
        self.assertIsNone((await self.history.case_detail(10, number))["expires_at"])
        self.target.remove_roles.assert_not_awaited()

    async def test_lost_kick_confirmation_needs_unique_evidence_and_never_resends(self):
        self.guild.kick.side_effect = OSError("disconnected")
        self.me.guild_permissions = NS(ban_members=False)
        with self.assertRaises(self.module.Sanctions.Unconfirmed):
            await self.execute("kick", "lost", reason="Spam")

        async def audits(**kwargs):
            yield NS(target=self.target, reason="Spam")

        self.guild.audit_logs = audits
        with patch.object(self.module.discord, "AuditLogAction", create=True, new=NS(kick=1)):
            await self.service._recover_guild(self.guild)
            self.assertIsNone(await self.service.completed_case(10, "lost", 42))
            restart = self.module.Sanctions(self.cog)
            await restart._recover_guild(self.guild)
            await restart._recover_guild(self.guild)
        self.assertEqual(await restart.completed_case(10, "lost", 42), 9439)
        self.guild.kick.assert_awaited_once()
        self.cog._report_background_error.assert_not_awaited()

    async def test_unavailable_source_guild_defers_publication_and_recovers_after_restart(self):
        number = await self.execute("warning", "absent")
        post, = await self.history.pending_publications()
        self.bot.get_guild = lambda _: None
        self.assertIsNone(await self.cog.case_publications.deliver(post))
        reopened = self.module.NHModerationHistory(self.path)
        await reopened.initialize()
        pending, = await reopened.pending_publications()
        self.assertEqual((pending["state"], pending["number"]), ("creating", number))
        self.assertTrue(reopened.ledger.claim_post(pending, "nhc-lost"))
        self.assertFalse(await reopened.delete_case(await reopened.case_detail(10, number), 21, "test"))
        self.assertTrue(reopened.ledger.post_result(10, 51, "nhc-lost", 123))
        self.assertFalse(await reopened.pending_publications())

    async def test_missed_return_and_failed_voice_restore_retry_without_extending_the_mute(self):
        deadline = time() + 1800
        number = await self.execute("voicemute", "voice", expires_at=deadline)
        self.target.add_roles.reset_mock()
        await self.service.recover_returns(self.guild, "voicemute")
        self.target.add_roles.assert_not_awaited()
        self.target.joined_at = datetime.now(timezone.utc) + timedelta(seconds=1)
        self.target.add_roles.side_effect = [OSError("offline"), None]
        await self.service.recover_returns(self.guild, "voicemute")
        self.cog._report_background_error.assert_awaited_once()
        await self.service._retry_voice_restores()
        self.target.add_roles.assert_awaited_once()
        with patch(self.service.__module__ + ".time", return_value=time() + 60):
            await self.service._retry_voice_restores()
            await self.service._retry_voice_restores()
        self.target.roles.append(self.role)
        await self.service.recover_returns(self.guild, "voicemute")
        self.assertEqual(self.target.add_roles.await_count, 2)
        self.assertEqual((await self.history.case_detail(10, number))["expires_at"], deadline)

    async def test_failed_restore_does_not_reapply_a_lifted_or_expired_voice_mute(self):
        for lift in (True, False):
            with self.subTest(lift=lift):
                deadline = time() + 1800
                await self.execute("voicemute", f"voice-{lift}", expires_at=deadline)
                self.target.add_roles.side_effect = OSError("offline")
                with self.assertRaises(OSError):
                    await self.service.presence(self.target, joined=True)
                self.target.add_roles.reset_mock(side_effect=True)
                if lift:
                    await self.execute("voiceunmute", "lift")
                with patch(self.service.__module__ + ".time", return_value=time() + 60 if lift else deadline + 1):
                    await self.service._retry_voice_restores()
                self.target.add_roles.assert_not_awaited()

    async def test_voice_mute_keeps_deadline_on_return_and_posts_expiry_after_restart(self):
        self.target.voice = None
        deadline = time() + 1800
        number = await self.execute("voicemute", "voice", expires_at=deadline, reason="Noise")
        self.target.add_roles.assert_awaited_once_with(self.role, reason="Noise")
        await self.service.presence(self.target, joined=False)
        self.target.joined_at = datetime.now(timezone.utc) + timedelta(seconds=1)
        await self.service.presence(self.target, joined=True)
        self.assertEqual(self.target.add_roles.await_count, 2)
        self.assertEqual((await self.history.case_detail(10, number))["expires_at"], deadline)
        self.target.roles.append(self.role)
        self.history.database.close()
        self.history.database.open()
        service = self.module.Sanctions(self.cog)
        self.assertEqual(service.ledger.due(), [])
        row, = service.ledger.due(deadline + 1)
        with patch("NHCogs.nhmoderation.sanctions.time", return_value=deadline + 1):
            await service.expire(self.guild, row)
            await service.expire(self.guild, row)
        self.target.remove_roles.assert_awaited_once()
        self.assertEqual(self.target.remove_roles.await_args.args, (self.role,))
        self.guild.unban.assert_not_awaited()
        case = await self.history.case_detail(10, number)
        self.assertEqual(case["status"], "lifted")
        self.assertEqual(len(await self.history.member_cases(10, 42, "mute")), 1)
        self.assertEqual([e["event_type"] for e in case["events"]], ["voicemute", "voiceunmute"])
        self.assertEqual([(p["channel_id"], p["kind"]) for p in case["publications"]],
                         [(51, "original"), (51, "voiceunmute")])
        for post, title in zip(case["publications"], ("Voice Mute", "Voice Unmute"), strict=True):
            with patch.object(self.module.discord, "Embed", create=True) as embed:
                self.module.case_messages.transparency_payload(self.bot, self.guild, case, post)
                self.assertIn(f"Case #{number} | {title}", embed.call_args.kwargs["title"])
                if post["kind"] == "original":
                    fields = {c.kwargs["name"]: c.kwargs["value"] for c in embed.return_value.add_field.call_args_list}
                    self.assertEqual(fields["Duration"], "30m")

    def connect_voice(self, *, muted=False):
        voice = patch.object(self.module.discord, "VoiceChannel", NS, create=True)
        voice.start()
        self.addCleanup(voice.stop)
        self.target.voice = NS(channel=NS(), mute=muted)
        self.target.edit = AsyncMock()
        self.target.move_to = AsyncMock()
        self.guild.audit_logs = Mock(side_effect=AssertionError("Voice commands need no audit lookup"))

    async def test_voice_ban_blocks_return_before_disconnect(self):
        self.connect_voice()
        calls = Mock()
        calls.attach_mock(self.target.add_roles, "role")
        calls.attach_mock(self.target.move_to, "move")
        await self.execute("voiceban", "ban")
        self.assertEqual([call[0] for call in calls.mock_calls], ["role", "move"])
        self.assertIsNone(self.target.move_to.await_args.args[0])
        self.target.edit.assert_not_awaited()

    async def test_voice_mute_uses_server_mute_and_expiry_clears_it(self):
        self.connect_voice()
        deadline = time() + 1800
        await self.execute("voicemute", "noisy", expires_at=deadline)
        self.target.move_to.assert_not_awaited()
        self.assertTrue(self.target.edit.await_args.kwargs["mute"])
        self.target.roles.append(self.role)
        self.target.voice.mute = True
        row, = self.service.ledger.due(deadline + 1)
        with patch(self.service.__module__ + ".time", return_value=deadline + 1):
            await self.service.expire(self.guild, row)
        self.assertEqual([call.kwargs["mute"] for call in self.target.edit.await_args_list], [True, False])
        self.target.remove_roles.assert_awaited_once()

    async def test_voice_unmute_clears_a_manual_mute_and_ignores_an_absent_mute(self):
        self.connect_voice(muted=True)
        for muted in (True, False):
            await self.execute("voicemute", f"noisy-{muted}", expires_at=time() + 1800)
            self.target.roles.append(self.role)
            self.target.voice.mute = muted
            await self.execute("voiceunmute", f"quiet-{muted}")
            self.target.roles.clear()
        self.target.edit.assert_awaited_once()
        self.assertFalse(self.target.edit.await_args.kwargs["mute"])

    async def test_unmute_clears_server_mute_after_moving_to_stage_without_changing_speaker_status(self):
        self.connect_voice()
        await self.execute("voicemute", "mute", expires_at=time() + 60)
        self.target.voice = NS(channel=object(), mute=True, suppress=True)
        self.target.roles.append(self.role)
        self.target.edit.reset_mock()
        await self.execute("voiceunmute", "lift")
        self.target.edit.assert_awaited_once()
        self.assertEqual(self.target.edit.await_args.kwargs, {"mute": False, "reason": "Release server mute"})
        self.assertEqual(self.service.ledger.pending_voice_releases(10), {})

    async def test_disconnected_release_survives_restart_and_runs_only_once(self):
        await self.execute("voicemute", "mute", expires_at=time() + 60)
        self.target.roles.append(self.role)
        await self.execute("voiceunmute", "lift")
        self.target.roles.clear()
        self.me.guild_permissions.ban_members = False
        self.service = self.cog.sanctions = self.module.Sanctions(self.cog)
        await self.service._recover_guild(self.guild)
        self.connect_voice(muted=True)
        for _ in range(2):
            await self.cog.on_voice_release(self.target, NS(channel=None), self.target.voice)
        self.target.edit.assert_awaited_once()
        self.assertFalse(self.target.edit.await_args.kwargs["mute"])
        self.assertEqual(self.service.ledger.pending_voice_releases(10), {})

    async def test_new_voice_mute_supersedes_a_deferred_release(self):
        await self.execute("voicemute", "mute", expires_at=time() + 60)
        await self.execute("voiceunmute", "lift")
        await self.execute("voicemute", "new", expires_at=time() + 60)
        self.connect_voice(muted=True)
        await self.cog.on_voice_release(self.target, NS(channel=None), self.target.voice)
        self.target.edit.assert_not_awaited()
        self.assertEqual(self.service.ledger.pending_voice_releases(10), {})

    async def test_failed_release_retries_just_server_mute(self):
        self.connect_voice(muted=True)
        number = await self.execute("voicemute", "mute", expires_at=time() + 60)
        self.target.roles.append(self.role)
        self.target.edit.side_effect = [OSError("lost"), None]
        with self.assertRaises(self.module.VoiceActionIncomplete):
            await self.execute("voiceunmute", "lift")
        self.assertEqual(self.service.ledger.pending_voice_releases(10), {42: number})
        with patch(self.service.__module__ + ".time", return_value=time() + 600):
            await self.service._retry_voice_releases()
            await self.service._retry_voice_releases()
        self.assertEqual(self.target.edit.await_count, 2)
        self.target.remove_roles.assert_awaited_once()
        self.assertEqual(self.service.ledger.pending_voice_releases(10), {})
        self.assertEqual(len((await self.history.case_detail(10, number))["events"]), 2)

    async def test_disconnect_during_unmute_defers_until_rejoin(self):
        self.connect_voice(muted=True)
        number = await self.execute("voicemute", "mute", expires_at=time() + 60)
        gone = self.module.discord.HTTPException()
        gone.code = 40032
        self.target.edit.side_effect = [gone, None]
        await self.execute("voiceunmute", "lift")
        self.assertEqual(self.service.ledger.pending_voice_releases(10), {42: number})
        await self.cog.on_voice_release(self.target, NS(channel=None), self.target.voice)
        self.assertEqual(self.target.edit.await_count, 2)
        self.assertEqual(self.service.ledger.pending_voice_releases(10), {})
        self.cog._report_background_error.assert_not_awaited()

    async def test_voice_ban_disconnect_failure_preserves_ban(self):
        self.connect_voice()
        self.target.move_to.side_effect = OSError("lost")
        with self.assertRaisesRegex(self.module.VoiceActionIncomplete, "disconnect"):
            await self.execute("voiceban", "ban")
        self.assertIsNotNone(await self.service.active_case(10, 42, "voiceban"))
        self.target.remove_roles.assert_not_awaited()

    async def test_live_voice_failure_warns_without_undoing_the_case(self):
        self.connect_voice()
        self.target.edit.side_effect = OSError("lost")
        with self.assertRaisesRegex(self.module.VoiceActionIncomplete, "may still be able to speak"):
            await self.execute("voicemute", "noisy", expires_at=time() + 1800)
        self.cog._report_background_error.assert_awaited_once()
        self.assertEqual(len(self.service.ledger.due(time() + 1900)), 1)

    async def test_expired_voice_mute_is_never_reapplied_to_an_absent_member(self):
        number = await self.execute("voicemute", "voice", expires_at=time() - 10)
        await self.service.presence(self.target, joined=False)
        row, = self.service.ledger.due()
        error = self.module.discord.NotFound()
        error.code = 10007
        self.guild.fetch_member.side_effect = error
        await self.service.expire(self.guild, row)
        await self.service.presence(self.target, joined=True)
        self.target.add_roles.assert_awaited_once()
        self.assertEqual((await self.history.case_detail(10, number))["status"], "lifted")

    async def test_voice_unmute_leaves_voice_ban_and_server_mute_alone(self):
        roles = {key: NS(id=index, is_assignable=lambda: True) for index, key in enumerate(
            ("mute_role_id", "voice_role_id", "voice_mute_role_id"), 52,
        )}
        self.guild.get_role = {role.id: role for role in roles.values()}.get
        roles_by_key = {key: role.id for key, role in roles.items()}
        self.cog.config.guild = lambda _: NS(get_raw=AsyncMock(side_effect=lambda key, **kw: roles_by_key[key]))
        for action in ("smute", "voiceban", "voicemute"):
            number = await self.execute(action, action, expires_at=time() + 120 if action == "voicemute" else None)
            self.target.roles.append(self.target.add_roles.await_args.args[0])
        self.assertEqual(await self.service.active_role_ids(10, 42), {"smute": 52, "voiceban": 53, "voicemute": 54})
        self.assertEqual(await self.cog.sticky_role_ids(self.guild, for_restore=True), {52, 53})
        self.assertEqual(await self.cog.sticky_role_ids(self.guild), {52, 53, 54})
        roles_by_key["voice_mute_role_id"] = 56
        self.assertEqual(await self.execute("voiceunmute", "lift"), number)
        self.target.remove_roles.assert_awaited_once_with(roles["voice_mute_role_id"], reason=None)
        self.assertEqual(await self.service.active_role_ids(10, 42), {"smute": 52, "voiceban": 53})

    async def test_voice_role_changes_without_voice_connection_use_one_case(self):
        self.target.voice = None
        unrelated = NS(id=53)
        self.target.roles.append(unrelated)
        number = await self.execute("voiceban", "voice")
        self.target.add_roles.assert_awaited_once_with(self.role, reason=None)
        self.target.roles.append(self.role)
        with self.assertRaises(self.module.commands.UserFeedbackCheckFailure):
            await self.execute("voiceban", "again")
        with self.assertRaises(self.module.commands.UserFeedbackCheckFailure):
            await self.service.amend(self.ctx, number, "duration", None, "1d")
        await self.service.observe(
            self.guild, target_id=42, action="voiceunban", request_id="manual", occurred_at=time(),
            actor_id=21, role_id=52,
        )
        self.assertEqual((await self.history.case_detail(10, number))["status"], "lifted")
        self.assertEqual(len(await self.history.member_cases(10, 42, "mute")), 1)
        self.target.remove_roles.assert_not_awaited()

    async def test_rejected_role_change_has_no_case_or_post(self):
        denied = self.module.discord.HTTPException()
        denied.status = 403
        self.target.add_roles.side_effect = denied
        with self.assertRaises(self.module.commands.UserFeedbackCheckFailure):
            await self.execute("smute", "forbidden")
        self.assertFalse(await self.history.member_cases(10, 42, "mute"))
        self.assertFalse(await self.history.pending_publications())

    async def test_owner_deletion_redacts_subject_in_operation_keys(self):
        for key in ("command:123:42", "honeypot:bait:42:123:date:warning"):
            await self.execute("warning", key, reason="Private details")
        await self.history.delete_user_data(42, requester="user")
        self.assertEqual(await self.service.completed_case(10, "command:123:42", 42), 9439)
        await self.history.delete_user_data(42, requester="owner")
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT request_id, target_id, reason FROM moderation_operations").fetchall()
        self.assertEqual(len(rows), 2)
        for key, target_id, reason in rows:
            self.assertTrue(key.startswith("deleted:"))
            self.assertIsNone(target_id)
            self.assertIsNone(reason)

    async def test_unconfirmed_expiry_checks_the_original_role_before_retrying(self):
        await self.execute("smute", "muted", expires_at=time() - 3)
        self.target.roles.append(self.role)
        self.cog.config.guild = lambda _: NS(get_raw=AsyncMock(return_value=999))
        self.target.remove_roles.side_effect = [OSError("lost response"), None]
        row, = self.service.ledger.due()
        with self.assertRaises(self.module.Sanctions.Unconfirmed):
            await self.service.expire(self.guild, row)
        await self.module.Sanctions(self.cog).expire(self.guild, row)
        self.assertEqual(self.target.remove_roles.await_count, 2)
        self.assertEqual(self.target.remove_roles.await_args.args, (self.role,))
        self.assertFalse(self.service.ledger.due())

    async def test_lost_expiry_confirmation_with_missing_role_only_settles_the_ledger(self):
        number = await self.execute("smute", "muted", expires_at=time() - 1)
        self.target.roles.append(self.role)
        self.target.remove_roles.side_effect = OSError("lost response")
        row, = self.service.ledger.due()
        with self.assertRaises(self.module.Sanctions.Unconfirmed):
            await self.service.expire(self.guild, row)
        self.target.roles.clear()
        await self.service.expire(self.guild, row)
        self.target.remove_roles.assert_awaited_once()
        self.assertEqual((await self.history.case_detail(10, number))["status"], "lifted")
        self.assertFalse(self.service.ledger.pending_operations(10))

    async def test_explicit_lift_of_an_absent_role_checks_discord_once(self):
        number = await self.execute("voiceban", "voice")
        self.assertEqual(await self.execute("voiceunban", "lift"), number)
        self.guild.fetch_member.assert_awaited_once_with(42)
        self.target.remove_roles.assert_not_awaited()
        self.assertFalse(await self.service.active_case(10, 42, "voiceban"))

    async def test_new_deadline_after_rejoin_expires_once(self):
        number = await self.execute("smute", "mute", expires_at=time() + 60)
        self.target.roles.append(self.role)
        await self.service.presence(self.target, joined=False)
        self.target.joined_at = datetime.now(timezone.utc) + timedelta(seconds=2)
        self.me.guild_permissions = NS(ban_members=False)
        await self.service._recover_guild(self.guild)
        self.assertIsNone((await self.history.case_detail(10, number))["expires_at"])
        with patch.object(self.module.commands, "parse_timedelta", create=True, return_value=timedelta(days=1)):
            await self.service.amend(self.ctx, number, "duration", None, "+1d")
        future = time() + 90000
        row, = self.service.ledger.due(future)
        with patch(self.service.__module__ + ".time", return_value=future):
            await self.service.expire(self.guild, row)
        self.target.remove_roles.assert_awaited_once()
        expired = await self.history.case_detail(10, number)
        self.assertEqual([p["kind"] for p in expired["publications"]], ["original", "rejoined", "duration", "sunmute"])
        self.assertEqual(expired["events"][-1]["reason"], "Expired")

    async def test_gateway_does_not_replace_an_unconfirmed_tempban(self):
        self.guild.ban.side_effect = OSError("lost response")
        expiry = time() + 120
        with self.assertRaises(self.module.Sanctions.Unconfirmed):
            await self.execute("tempban", "lost", expires_at=expiry, reason="Spam")
        await self.service.observe(
            self.guild, target_id=42, action="ban", request_id="discord", occurred_at=time(),
        )
        self.assertFalse(await self.service.active_case(10, 42, "ban"))
        entry = NS(created_at=datetime.now(timezone.utc), reason="Spam")
        await self.service.confirm_bot_event(self.guild, 42, "ban", entry, None)
        case = await self.service.active_case(10, 42, "ban")
        self.assertEqual((case["moderator_id"], case["expires_at"], case["reason"]), (21, expiry, "Spam"))
        self.assertEqual(await self.service.operation_state(10, "lost", 42), "done")
        self.assertIsNone(await self.service.operation_state(10, "lost", 43))
        self.guild.ban.assert_awaited_once()

    async def test_stale_ban_is_replaced_and_active_honeypot_ban_is_satisfied(self):
        first = await self.execute("tempban", "old", expires_at=time() + 60)
        missing = self.module.discord.NotFound()
        missing.code = 10026
        self.guild.fetch_ban.side_effect = [missing, NS(user=self.target)]
        second = await self.execute("ban", "new", days=3)
        self.assertNotEqual(first, second)
        self.assertEqual((await self.history.case_detail(10, first))["status"], "lifted")
        self.assertEqual(await self.execute("ban", "honeypot:detected"), second)
        self.assertEqual(await self.service.completed_case(10, "honeypot:detected", 42), second)
        await self.execute("unban", "lift")
        self.assertEqual(await self.execute("ban", "honeypot:detected"), second)
        self.assertEqual(self.guild.ban.await_count, 2)
        self.assertFalse(await self.service.active_case(10, 42, "ban"))

    async def test_amending_a_sanction_requires_an_active_ledger_and_hierarchy(self):
        number = await self.execute("warning", "warn")
        self.cog.cases_active = False
        with self.assertRaises(self.module.commands.UserFeedbackCheckFailure):
            await self.service.amend(self.ctx, number, "unwarned", None)
        self.cog.cases_active = True
        self.target.top_role = self.actor.top_role
        with self.assertRaises(self.service.Rejected):
            await self.service.amend(self.ctx, number, "unwarned", None)
        self.assertEqual((await self.history.case_detail(10, number))["status"], "active")

    async def test_publication_pause_rate_limit_and_restart_keep_late_receipt(self):
        channel = NS(
            guild=self.guild, id=51, send=AsyncMock(side_effect=self.module.discord.RateLimited()),
            permissions_for=lambda me: NS(view_channel=True, send_messages=True, embed_links=True),
        )
        self.guild.get_channel = {51: channel}.get
        number = await self.execute("warning", "warn", reason="spam " * 860)
        post, = await self.history.pending_publications()
        worker = self.cog.case_publications
        self.cog.transparency_channel_id.return_value = None
        with patch.object(self.service.ledger, "claim_post", wraps=self.service.ledger.claim_post) as claim:
            self.assertEqual(await worker.deliver(post), "paused")
            claim.assert_not_called()
        self.cog.transparency_channel_id.return_value = 51
        with patch.object(self.module.discord, "Embed", create=True, new=MagicMock()):
            self.assertIsNone(await worker.deliver(post))
        self.assertEqual(len(channel.send.await_args.kwargs["embeds"]), 2)
        retry, = await self.history.pending_publications()
        self.assertTrue(self.service.ledger.claim_post(retry, "lost"))
        self.service.ledger.recover_posts()
        detail = await self.history.case_detail(10, number)
        self.assertEqual(detail["publications"][0]["state"], "uncertain")
        self.assertFalse(await self.history.pending_publications())
        await worker.receipt(10, 51, "lost", 987)
        detail = await self.history.case_detail(10, number)
        self.assertEqual(detail["publications"][0]["message_id"], 987)

    async def test_confirmed_snapshot_keeps_pending_publication_current(self):
        number = await self.execute("ban", "ban")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE moderation_cases SET status='unknown' WHERE case_number=?", (number,))
        self.service.ledger.confirm_bans(10, {42})
        post, = await self.history.pending_publications()
        case = await self.history.case_detail(10, number)
        self.assertEqual(case["status"], "active")
        self.assertEqual(post["desired_revision"], case["revision"])

    async def test_anonymizing_deleted_ban_keeps_gateway_evidence_out_of_chart(self):
        now = self.history.utc_now()
        await self.history.observe(self.module.ModerationObservation(
            guild_id=10, source_kind="discord_gateway", source_key=None, action_hint="ban",
            target_user_id=42, observed_at=now, occurred_at=now,
        ))
        number = await self.execute("tempban", "ban", expires_at=time() + 60)
        await self.execute("unban", "unban")
        query = self.module.BanChartQuery(10, include_automation=True)
        self.assertEqual((await self.history.get_ban_chart(query)).total_count, 1)
        self.assertTrue(await self.history.delete_case(await self.history.case_detail(10, number), 21, "test"))
        await self.history.delete_user_data(42, requester="discord_deleted_user")
        await self.history.rebuild(10)
        self.assertEqual((await self.history.get_ban_chart(query)).total_count, 0)
