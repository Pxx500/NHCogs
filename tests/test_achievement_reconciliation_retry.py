import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from tests.test_gatecount import nhmisc


class ErrorChannel:
    def __init__(self):
        self.id = 20
        self.public = False
        self.messages = []
        self.pings = []
        self.edited = asyncio.Event()
        self.sent = asyncio.Event()

    def permissions_for(self, _member):
        return SimpleNamespace(view_channel=self.public)

    async def send(self, content, **kwargs):
        message = SimpleNamespace(content=content, channel=self, guild=self.guild, id=len(self.messages) + 30)

        async def edit(*, content, **kwargs):
            message.content = content
            self.edited.set()
            return message

        message.edit = edit
        self.messages.append(message)
        self.sent.set()
        return message


class AchievementReconciliationRetryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.before_tasks = asyncio.all_tasks()
        self.release = asyncio.Event()
        self.sleeping = asyncio.Event()
        self.delays = []

        async def sleep(delay):
            self.delays.append(delay)
            self.sleeping.set()
            await self.release.wait()

        self.channel = ErrorChannel()
        role = SimpleNamespace(id=nhmisc.GATE_TIER_ROLE_IDS[0], managed=False, position=1)
        self.member = SimpleNamespace(
            id=10, roles=[], top_role=SimpleNamespace(position=1), add_roles=mock.AsyncMock(),
        )
        self.guild = SimpleNamespace(
            id=1, name="Workshop", default_role=SimpleNamespace(id=1),
            me=SimpleNamespace(top_role=SimpleNamespace(position=100),
                               guild_permissions=SimpleNamespace(manage_roles=True)),
            get_role=lambda _: role, get_channel=lambda _: self.channel,
            fetch_member=mock.AsyncMock(side_effect=[nhmisc.discord.HTTPException(), self.member]),
        )
        self.channel.guild = self.guild
        self.cog = object.__new__(nhmisc.NHMisc)
        self.cog.bot = SimpleNamespace(
            guilds=[self.guild], get_guild={1: self.guild}.get, intents=SimpleNamespace(members=True),
            application_flags=SimpleNamespace(
                gateway_guild_members=True, gateway_guild_members_limited=False,
            ),
        )
        self.cog._authorized_gate_role_edits = {}
        self.cog._achievement_reconciliations = {}
        self.cog._achievement_reconciliation_runs = set()
        self.cog._achievement_reconciliation_closing = False
        self.cog._achievement_store = SimpleNamespace(
            is_bootstrapped=mock.AsyncMock(return_value=True),
            list_definitions=mock.AsyncMock(return_value=()),
            list_gate_projections=mock.AsyncMock(return_value={10: 1}),
        )
        self.cog._role_analytics = SimpleNamespace(reconcile_enabled_guilds=mock.AsyncMock())
        async def ready_role_roster(_guild_id, role_ids):
            return {self.member.id}, {role_id: set() for role_id in role_ids}

        self.cog._role_analytics_store = SimpleNamespace(ready_role_roster=ready_role_roster)
        support = object.__new__(nhmisc.OperationalSupport)
        support.operational_errors = SimpleNamespace(report=mock.AsyncMock())

        async def send_error_notice(_guild_id, content, *, ping=False, **_kwargs):
            message = await self.channel.send(content)
            message.ping = ping
            self.channel.pings.append(ping)
            return message

        support.private_error_channel = mock.AsyncMock(return_value=self.channel)
        support.send_error_notice = send_error_notice
        support.report_operational_error = nhmisc.OperationalSupport.report_operational_error.__get__(
            support, nhmisc.OperationalSupport
        )
        self.cog._support = support
        self.patches = (
            mock.patch.object(nhmisc, "asyncio", SimpleNamespace(**(vars(asyncio) | {"sleep": sleep}))),
            mock.patch.object(nhmisc.time, "time", return_value=1_800_000_000),
            mock.patch.object(nhmisc.log, "exception"),
        )
        for patch in self.patches:
            patch.start()

    async def asyncTearDown(self):
        tasks = asyncio.all_tasks() - self.before_tasks - {asyncio.current_task()}
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for patch in reversed(self.patches):
            patch.stop()

    async def test_failed_member_is_retried_in_one_hour_and_same_message_is_updated(self):
        await self.cog.on_resumed()
        self.assertEqual(len(self.channel.messages), 1)
        self.assertFalse(self.channel.pings[0])
        self.assertIn("10 Gate:", self.channel.messages[0].content)
        self.assertIn("Retrying <t:1800003600:R>", self.channel.messages[0].content)
        await asyncio.wait_for(self.sleeping.wait(), 1)
        self.assertEqual(self.delays, [3600])
        self.release.set()
        await asyncio.wait_for(self.channel.edited.wait(), 1)
        self.assertEqual(len(self.channel.messages), 1)
        self.assertEqual(self.channel.pings, [False])
        self.assertIn("Server: `Workshop` (`1`)", self.channel.messages[0].content)
        self.assertIn("Members corrected: 1", self.channel.messages[0].content)
        self.assertTrue(self.channel.messages[0].content.endswith("Retry completed"))
        self.member.add_roles.assert_awaited_once()

    async def test_member_capability_loss_preserves_retry_until_restored(self):
        self.cog.bot.intents = SimpleNamespace(members=False)
        await self.cog._reconcile_achievement_roles_for_guild(self.guild)
        await asyncio.wait_for(self.sleeping.wait(), 1)
        state = self.cog._achievement_reconciliations[self.guild.id]
        pending = state.task
        self.assertIsNotNone(pending)
        self.guild.fetch_member.assert_not_awaited()
        await self.cog._reconcile_achievement_roles_for_guild(self.guild, retry=True)
        self.assertIs(state.task, pending)
        self.assertFalse(pending.done())
        self.assertIn("paused", self.channel.messages[0].content)
        self.assertEqual(self.delays, [30])
        self.cog.bot.intents.members = True
        self.guild.fetch_member.side_effect = None
        self.guild.fetch_member.return_value = self.member
        self.release.set()
        await asyncio.wait_for(pending, 1)
        self.assertIsNone(state.task)
        self.member.add_roles.assert_awaited_once()

    async def test_leaving_source_cancels_pending_retry_in_shared_channel(self):
        self.channel.guild = SimpleNamespace(id=2)
        self.cog._role_analytics.invalidate_verified_member_cache = mock.Mock()
        await self.cog.on_resumed()
        await asyncio.wait_for(self.sleeping.wait(), 1)
        pending = self.cog._achievement_reconciliations[self.guild.id].task
        self.cog.bot.get_guild = {2: self.channel.guild}.get
        await self.cog.on_role_analytics_guild_remove(self.guild)
        self.release.set()
        await asyncio.gather(pending, return_exceptions=True)
        self.assertNotIn(self.guild.id, self.cog._achievement_reconciliations)
        self.assertEqual(self.guild.fetch_member.await_count, 1)
        self.assertFalse(self.channel.edited.is_set())

    async def test_retry_rechecks_original_membership_after_channel_lookup(self):
        self.channel.guild = SimpleNamespace(id=2)
        await self.cog.on_resumed()
        await asyncio.wait_for(self.sleeping.wait(), 1)
        pending = self.cog._achievement_reconciliations[self.guild.id].task

        async def rejoin():
            self.cog.bot.get_guild = {1: SimpleNamespace(id=1), 2: self.channel.guild}.get
            return self.channel

        self.cog._support.private_error_channel.side_effect = rejoin
        self.release.set()
        await asyncio.wait_for(pending, 1)
        self.cog._support.private_error_channel.assert_awaited_once()
        self.assertFalse(self.channel.edited.is_set())

    async def test_departure_during_failed_retry_prevents_background_edit_after_rejoin(self):
        self.channel.guild = SimpleNamespace(id=2)
        self.cog._role_analytics.invalidate_verified_member_cache = mock.Mock()
        self.guild.fetch_member.side_effect = nhmisc.discord.HTTPException()
        await self.cog.on_resumed()
        await asyncio.wait_for(self.sleeping.wait(), 1)

        async def change_membership():
            await self.cog.on_role_analytics_guild_remove(self.guild)
            return self.channel

        self.cog._support.private_error_channel.side_effect = change_membership
        await self.cog._reconcile_achievement_roles_for_guild(self.guild, retry=True)
        self.cog._support.private_error_channel.assert_awaited_once()
        self.assertEqual(self.channel.pings, [False, True])
        self.assertFalse(self.channel.edited.is_set())

    async def test_retry_leaves_old_notice_untouched_when_owner_changes_channel(self):
        await self.cog.on_resumed()
        await asyncio.wait_for(self.sleeping.wait(), 1)
        old_content = self.channel.messages[0].content
        pending = self.cog._achievement_reconciliations[self.guild.id].task
        self.cog._support.private_error_channel.return_value = SimpleNamespace(id=123)
        self.release.set()
        await asyncio.wait_for(pending, 1)
        self.assertEqual(self.channel.messages[0].content, old_content)
        self.assertFalse(self.channel.edited.is_set())

    async def test_failed_retry_pings_a_new_message_without_scheduling_another(self):
        self.guild.fetch_member.side_effect = nhmisc.discord.HTTPException()
        await self.cog.on_resumed()
        self.assertFalse(self.channel.pings[0])
        self.assertIn("10 Gate: _HTTPException", self.channel.messages[0].content)
        await asyncio.wait_for(self.sleeping.wait(), 1)
        self.channel.sent.clear()
        self.release.set()
        await asyncio.wait_for(self.channel.sent.wait(), 1)
        self.assertEqual(len(self.channel.messages), 2)
        self.assertTrue(self.channel.pings[1])
        self.assertFalse(self.channel.pings[0])
        self.assertTrue(self.channel.messages[1].content.endswith("Retry failed"))
        await asyncio.wait_for(self.channel.edited.wait(), 1)
        self.assertTrue(self.channel.messages[0].content.endswith("Retry failed"))
        self.assertIn("10 Gate: _HTTPException", self.channel.messages[1].content)
        self.assertTrue(self.channel.edited.is_set())
        self.assertEqual(self.delays, [3600])
        self.assertEqual(self.guild.fetch_member.await_count, 2)

    async def test_role_hierarchy_failure_is_counted_as_skipped(self):
        unavailable_role = SimpleNamespace(
            id=nhmisc.GATE_TIER_ROLE_IDS[0], managed=False, position=100,
        )
        self.guild.get_role = lambda _: unavailable_role
        self.guild.fetch_member.side_effect = None
        self.guild.fetch_member.return_value = self.member
        await self.cog.on_resumed()
        self.assertEqual(len(self.channel.messages), 1)
        self.assertFalse(self.channel.pings[0])
        self.assertIn("Members skipped: 1", self.channel.messages[0].content)
        self.assertIn(
            "10 Gate: _UserFeedbackCheckFailure: Gate roles are configured incorrectly",
            self.channel.messages[0].content,
        )
        self.assertIn("Retrying <t:", self.channel.messages[0].content)
        self.member.add_roles.assert_not_awaited()

    async def test_queued_reconciliation_preserves_concurrent_moderation_changes(self):
        # The REST snapshot is detached from the member roles on Discord.
        roles = {55}
        fetched = asyncio.Event()
        resumed = asyncio.Event()
        resumed.set()
        self.cog.bot.http = SimpleNamespace(_global_over=resumed)
        self.member.roles = [SimpleNamespace(id=55)]

        async def fetch(user_id):
            resumed.clear()
            fetched.set()
            return self.member

        async def replace_roles(*, roles, reason):
            self.fail("Reconciliation must not replace the full role list")

        async def add(role, *, reason):
            self.assertEqual(roles, {99})
            roles.add(role.id)

        async def moderate():
            roles.remove(55)
            roles.add(99)

        self.guild.fetch_member.side_effect = fetch
        self.member.edit = replace_roles
        self.member.add_roles = add
        gate = nhmisc.for_bot(self.cog.bot)
        reconcile = asyncio.create_task(self.cog._reconcile_achievement_roles_once(self.guild))
        await asyncio.wait_for(fetched.wait(), 1)
        action = asyncio.create_task(gate.run(nhmisc.Priority.ENFORCEMENT, moderate))
        await asyncio.sleep(0)
        resumed.set()
        await asyncio.wait_for(action, 1)
        self.assertEqual(await asyncio.wait_for(reconcile, 1), (1, ()))
        self.assertEqual(roles, {99, nhmisc.GATE_TIER_ROLE_IDS[0]})

    async def test_reconciliation_restores_gate_below_bot_for_higher_ranked_member(self):
        staff_role = SimpleNamespace(id=500, managed=False, position=101)
        roles = {
            role_id: SimpleNamespace(id=role_id, managed=False, position=position)
            for position, role_id in enumerate(nhmisc.GATE_TIER_ROLE_IDS, start=1)
        }
        roles[staff_role.id] = staff_role
        self.member.roles = [staff_role]
        self.member.top_role = staff_role
        self.guild.get_role = roles.get
        self.guild.fetch_member.side_effect = None
        self.guild.fetch_member.return_value = self.member

        await self.cog.on_resumed()

        self.member.add_roles.assert_awaited_once()
        self.assertEqual(
            self.member.add_roles.await_args.args,
            (roles[nhmisc.GATE_TIER_ROLE_IDS[0]],),
        )
        self.assertIn("Members corrected: 1", self.channel.messages[0].content)
        self.assertIn("Members skipped: 0", self.channel.messages[0].content)
        self.assertNotIn("Retrying", self.channel.messages[0].content)

    async def test_aborted_pass_is_reported_and_retried(self):
        self.cog._achievement_store.list_definitions.side_effect = [OSError("database unavailable"), ()]
        self.guild.fetch_member.side_effect = None
        self.guild.fetch_member.return_value = self.member
        await self.cog.on_resumed()
        self.assertTrue(self.channel.messages[0].content.startswith("Achievement role reconciliation failed"))
        self.assertFalse(self.channel.pings[0])
        self.assertIn("Members skipped: unknown", self.channel.messages[0].content)
        self.assertIn("Retrying <t:", self.channel.messages[0].content)
        support_report = self.cog._support.operational_errors.report
        support_report.assert_awaited()
        await asyncio.wait_for(self.sleeping.wait(), 1)
        self.release.set()
        await asyncio.wait_for(self.channel.edited.wait(), 1)
        self.assertTrue(self.channel.messages[0].content.endswith("Retry completed"))

    async def test_aborted_retry_keeps_the_summary_quiet(self):
        self.cog._achievement_store.list_definitions.side_effect = OSError("database unavailable")
        await self.cog.on_resumed()
        await asyncio.wait_for(self.sleeping.wait(), 1)
        self.channel.edited.clear()
        self.release.set()
        await asyncio.wait_for(self.channel.edited.wait(), 1)
        self.assertEqual(self.channel.pings, [False])
        self.assertEqual(len(self.channel.messages), 1)
        await asyncio.wait_for(self.channel.edited.wait(), 1)
        self.assertTrue(self.channel.messages[0].content.endswith("Retry failed"))
        self.assertEqual(self.cog._support.operational_errors.report.await_count, 2)

    async def test_solo_gater_skip_names_the_user_and_exception(self):
        definition = type(nhmisc.SOLO_GATER_DEFINITION)(
            key="solo_gater", display_name="Solo Gater",
            kind=nhmisc.SOLO_GATER_DEFINITION.kind, role_id=123,
        )
        self.cog._achievement_store.list_definitions.return_value = (definition,)
        self.cog._achievement_store.list_gate_projections.return_value = {}
        self.cog._achievement_store.projected_users_for_boolean = mock.AsyncMock(return_value=(10,))
        self.guild.fetch_member.side_effect = None
        self.guild.fetch_member.return_value = self.member
        self.member.add_roles.side_effect = nhmisc.discord.Forbidden()

        await self.cog.on_resumed()

        self.assertFalse(self.channel.pings[0])
        self.assertIn("10 Solo Gater: _Forbidden", self.channel.messages[0].content)

    async def test_members_leaving_after_the_roster_read_do_not_schedule_retry(self):
        definition = type(nhmisc.SOLO_GATER_DEFINITION)(
            key="solo_gater", display_name="Solo Gater",
            kind=nhmisc.SOLO_GATER_DEFINITION.kind, role_id=123,
        )
        self.cog._achievement_store.list_definitions.return_value = (definition,)
        self.cog._achievement_store.projected_users_for_boolean = mock.AsyncMock(return_value=(10,))
        self.guild.fetch_member.side_effect = nhmisc.discord.NotFound()
        await self.cog.on_resumed()
        self.assertEqual(self.channel.messages, [])
        self.assertEqual(self.delays, [])
        self.assertEqual(self.guild.fetch_member.await_count, 2)

    async def test_departed_award_holder_is_skipped_until_they_return(self):
        await self.use_real_stores()
        self.guild.fetch_member.side_effect = nhmisc.discord.NotFound()

        await self.cog.on_resumed()

        self.guild.fetch_member.assert_not_awaited()
        self.assertEqual(self.channel.messages, [])
        self.assertEqual(self.delays, [])

        await self.cog.on_role_analytics_member_join(self.member)

        self.guild.fetch_member.side_effect = None
        self.guild.fetch_member.return_value = self.member

        async def add(role, *, reason):
            self.member.roles.append(role)

        self.member.add_roles.side_effect = add
        await self.cog.on_resumed()

        self.assertEqual(
            {role.id for role in self.member.roles},
            {nhmisc.GATE_TIER_ROLE_IDS[0], 123},
        )

    async def test_old_servable_roster_cannot_drive_edits_during_role_sync(self):
        roster = await self.use_real_stores()
        await self.cog.on_role_analytics_member_join(self.member)
        guild_id = self.guild.id
        generation = await roster.next_generation(guild_id)
        self.assertEqual(await roster.matching_user_ids(guild_id, "1", ()), (self.member.id,))
        self.guild.fetch_member.side_effect = None
        self.guild.fetch_member.return_value = self.member

        await self.cog.on_resumed()

        self.guild.fetch_member.assert_not_awaited()
        self.assertIn("paused", self.channel.messages[0].content)
        await asyncio.wait_for(self.sleeping.wait(), 1)
        self.assertEqual(self.delays, [30])

        await roster.activate_generation(guild_id, generation, 0)
        self.release.set()
        await asyncio.wait_for(self.channel.edited.wait(), 1)

        self.guild.fetch_member.assert_not_awaited()
        self.assertTrue(self.channel.messages[0].content.endswith("Retry completed"))

    async def test_present_member_with_unearned_gate_and_boolean_roles_loses_both(self):
        await self.use_real_stores()
        roles = self.guild.get_role
        gate_role_id = nhmisc.GATE_TIER_ROLE_IDS[0]
        member = SimpleNamespace(
            id=11, bot=False, guild=self.guild, roles=[roles(gate_role_id), roles(123)],
        )

        async def remove(role, *, reason):
            member.roles.remove(role)

        member.remove_roles = mock.AsyncMock(side_effect=remove)
        await self.cog.on_role_analytics_member_join(member)
        self.guild.fetch_member.side_effect = None
        self.guild.fetch_member.return_value = member

        await self.cog.on_resumed()

        self.assertEqual(member.roles, [])
        self.assertEqual(self.guild.fetch_member.await_args_list, [mock.call(11), mock.call(11)])

    async def use_real_stores(self):
        temp_dir = TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        root = Path(temp_dir.name)
        guild_id = self.guild.id
        roles = {
            role_id: SimpleNamespace(id=role_id, managed=False, position=position)
            for position, role_id in enumerate((*nhmisc.GATE_TIER_ROLE_IDS, 123), start=1)
        }
        self.guild.get_role = roles.get
        definition = nhmisc.AchievementDefinition(
            key="solo_gater", display_name="Solo Gater",
            kind=nhmisc.SOLO_GATER_DEFINITION.kind, role_id=123,
        )
        achievements = nhmisc.AchievementStore(root / "achievements.sqlite")
        await achievements.initialize()
        await achievements.bootstrap_guild(
            guild_id,
            gate_tiers={self.member.id: 1},
            boolean_definitions=(definition,),
            boolean_users={definition.key: (self.member.id,)},
        )
        self.cog._achievement_store = achievements
        roster = nhmisc.RoleAnalyticsStore(root / "role_analytics.sqlite")
        await roster.initialize()
        generation = await roster.next_generation(guild_id)
        await roster.activate_generation(guild_id, generation, 0)
        self.cog._role_analytics_store = roster
        self.member.guild = self.guild
        self.member.bot = False
        service = nhmisc.RoleAnalyticsService(self.cog.bot, roster)
        self.cog._role_analytics.member_joined = service.member_joined
        return roster

    async def test_repeated_sync_keeps_one_retry_and_original_deadline(self):
        self.guild.fetch_member.side_effect = nhmisc.discord.HTTPException()
        await self.cog.on_resumed()
        await asyncio.wait_for(self.sleeping.wait(), 1)
        await self.cog.on_resumed()
        self.assertEqual(self.delays, [3600])
        self.assertEqual(len(self.channel.messages), 1)
        self.assertIn("Retrying <t:1800003600:R>", self.channel.messages[0].content)
        self.channel.sent.clear()
        self.release.set()
        await asyncio.wait_for(self.channel.sent.wait(), 1)
        self.assertEqual(len(self.channel.messages), 2)
        self.assertTrue(self.channel.pings[1])
        self.assertTrue(self.channel.messages[1].content.endswith("Retry failed"))

    async def test_successful_manual_sync_cancels_pending_retry(self):
        await self.cog.on_resumed()
        await asyncio.wait_for(self.sleeping.wait(), 1)
        self.cog._role_analytics.sync_guild = mock.AsyncMock(return_value=SimpleNamespace(
            member_count=1, membership_count=1, elapsed_seconds=0.1,
        ))
        self.cog._role_analytics.is_syncing = lambda _: False
        await self.cog.rolesync(SimpleNamespace(bot=SimpleNamespace(), guild=self.guild, send=mock.AsyncMock()))
        self.assertTrue(self.channel.messages[0].content.endswith("Retry completed"))
        self.release.set()
        await asyncio.sleep(0)
        self.assertEqual(self.guild.fetch_member.await_count, 2)

    def prepare_unload(self):
        self.cog._audit_log_tasks = set()
        self.cog._activity_task = None
        self.cog._role_analytics_startup_task = None
        self.cog._role_analytics_daily_task = None
        self.cog._gate_increment_recovery_task = None
        self.cog._reminder_task = None
        self.cog._achievement_commands_registered = False
        self.cog._role_analytics.shutdown = mock.AsyncMock()

    async def test_unload_cancels_retry_and_removes_countdown(self):
        self.prepare_unload()
        self.channel.guild = SimpleNamespace(id=2)
        await self.cog.on_resumed()
        await asyncio.wait_for(self.sleeping.wait(), 1)
        await self.cog.cog_unload()
        self.assertEqual(self.channel.messages[0].content.count("Server: `Workshop` (`1`)"), 1)
        self.assertTrue(self.channel.messages[0].content.endswith("Retry cancelled"))
        self.release.set()
        await asyncio.sleep(0)
        self.assertEqual(self.guild.fetch_member.await_count, 1)

    async def test_unload_stops_inflight_sync_before_it_can_schedule_retry(self):
        self.prepare_unload()
        fetching = asyncio.Event()
        finish_fetch = asyncio.Event()

        async def fetch(_user_id):
            fetching.set()
            await finish_fetch.wait()
            raise nhmisc.discord.HTTPException()

        self.guild.fetch_member.side_effect = fetch
        running = asyncio.create_task(self.cog.on_resumed())
        await asyncio.wait_for(fetching.wait(), 1)
        await self.cog.cog_unload()
        finish_fetch.set()
        await asyncio.gather(running, return_exceptions=True)
        await asyncio.sleep(0)
        self.assertEqual(self.channel.messages, [])
        self.assertEqual(self.delays, [])
