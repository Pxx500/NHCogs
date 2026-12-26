import importlib.util
import sys
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from tests.storage_loader import load_shared_storage

load_shared_storage()

PACKAGE_NAME = "nhmisc_role_analytics_service_test_package"
PACKAGE_PATH = Path(__file__).parents[1] / "NHCogs" / "nhmisc"
package = types.ModuleType(PACKAGE_NAME)
package.__path__ = [str(PACKAGE_PATH)]
sys.modules[PACKAGE_NAME] = package


def load_module(name):
    qualified_name = f"{PACKAGE_NAME}.{name}"
    spec = importlib.util.spec_from_file_location(
        qualified_name, PACKAGE_PATH / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[qualified_name] = module
    spec.loader.exec_module(module)
    return module


role_analytics_store = load_module("role_analytics_store")
role_expression = load_module("role_expression")
role_analytics_service = load_module("role_analytics_service")


class FakeRole:
    def __init__(self, role_id):
        self.id = role_id


class FakeMember:
    def __init__(self, user_id, role_ids, *, bot=False):
        self.id = user_id
        self.bot = bot
        self.roles = [FakeRole(role_id) for role_id in role_ids]


class FakeGuild:
    def __init__(self, members, *, chunked=True):
        self.id = 123
        self.default_role = FakeRole(123)
        self.members = members
        self.chunked = chunked
        self.chunk_calls = 0

    async def chunk(self, *, cache):
        self.chunk_calls += 1
        self.chunked = True


class FakeBot:
    def __init__(self, *, members_intent=True):
        self.intents = types.SimpleNamespace(members=members_intent)
        self.application_flags = types.SimpleNamespace(
            gateway_guild_members=True, gateway_guild_members_limited=False,
        )


class GatedStore:
    def __init__(self, store):
        self._store = store
        self.write_started = __import__("asyncio").Event()
        self.allow_write = __import__("asyncio").Event()

    def __getattr__(self, name):
        return getattr(self._store, name)

    async def write_generation(self, guild_id, generation, members):
        self.write_started.set()
        await self.allow_write.wait()
        await self._store.write_generation(guild_id, generation, members)


class StateBarrierStore:
    def __init__(self, store):
        self._store = store
        self.read_started = __import__("asyncio").Event()
        self.allow_read = __import__("asyncio").Event()

    def __getattr__(self, name):
        return getattr(self._store, name)

    async def get_state(self, guild_id):
        self.read_started.set()
        await self.allow_read.wait()
        return await self._store.get_state(guild_id)


class FailingOnceGuild(FakeGuild):
    async def chunk(self, *, cache):
        self.chunk_calls += 1
        if self.chunk_calls == 1:
            raise ConnectionError("gateway disconnected")
        self.chunked = True


class FakeClock:
    def __init__(self):
        self.value = 0.0

    def monotonic(self):
        return self.value

    async def sleep(self, delay):
        self.value += delay


class RoleAnalyticsServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp_dir = TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.store = role_analytics_store.RoleAnalyticsStore(
            Path(self.temp_dir.name) / "role_analytics.sqlite"
        )
        await self.store.initialize()

    async def test_manual_sync_reuses_complete_cache_without_chunk_request(self):
        guild = FakeGuild(
            [FakeMember(1, (123, 10)), FakeMember(2, (123, 20))],
            chunked=True,
        )
        service = role_analytics_service.RoleAnalyticsService(
            FakeBot(), self.store
        )

        result = await service.sync_guild(guild, manual=True)

        self.assertEqual(guild.chunk_calls, 0)
        self.assertEqual(result.member_count, 2)
        self.assertEqual(result.membership_count, 2)
        state = await self.store.get_state(guild.id)
        self.assertEqual(state.status, role_analytics_store.SyncStatus.READY)

    async def test_forced_sync_requests_fresh_members_despite_complete_cache(self):
        guild = FakeGuild(
            [FakeMember(1, (123, 10)), FakeMember(2, (123, 20))],
            chunked=True,
        )
        service = role_analytics_service.RoleAnalyticsService(FakeBot(), self.store)

        result = await service.sync_guild(guild, manual=True, force_fresh=True)

        self.assertEqual(guild.chunk_calls, 1)
        self.assertEqual(result.source, "gateway-chunk")
        self.assertEqual(result.member_count, 2)

    async def test_partial_cache_preserves_last_complete_generation(self):
        guild = FakeGuild([FakeMember(1, (123, 10)), FakeMember(2, (123, 20))])
        service = role_analytics_service.RoleAnalyticsService(FakeBot(), self.store)
        initial = await service.sync_guild(guild, manual=True)
        guild.member_count = 2
        guild.members = guild.members[:1]
        with self.assertRaises(role_analytics_service.MemberCacheUnavailableError):
            await service.sync_guild(guild, manual=True)
        state = await self.store.get_state(guild.id)
        self.assertEqual(state.active_generation, initial.generation)
        self.assertEqual(state.status, role_analytics_store.SyncStatus.RETRYING)
        self.assertEqual(await self.store.count_matching(guild.id, "1 = 1", ()), 2)

    async def test_pruning_failure_keeps_newly_activated_members_queryable(self):
        guild = FakeGuild([FakeMember(1, (123, 10))])
        service = role_analytics_service.RoleAnalyticsService(FakeBot(), self.store)
        initial = await service.sync_guild(guild, manual=True)
        guild.members = [FakeMember(2, (123, 20)), FakeMember(3, (123, 20))]

        with mock.patch.object(
            self.store, "delete_inactive_generations", side_effect=RuntimeError("prune failed")
        ), mock.patch.object(
            self.store, "discard_generation", wraps=self.store.discard_generation
        ) as discard:
            with self.assertRaisesRegex(RuntimeError, "prune failed"):
                await service.sync_guild(guild, manual=True)

        state = await self.store.get_state(guild.id)
        self.assertGreater(state.active_generation, initial.generation)
        self.assertEqual(state.status, role_analytics_store.SyncStatus.FAILED)
        predicate, parameters = role_expression.compile_role_expression(
            role_expression.parse_role_expression("20")
        )
        self.assertEqual(await self.store.matching_user_ids(guild.id, predicate, parameters), (2, 3))
        discard.assert_not_awaited()

    async def test_intent_loss_during_sync_preserves_old_generation_and_recovers(self):
        guild = FakeGuild([FakeMember(1, (123, 10))])
        bot = FakeBot()
        initial_service = role_analytics_service.RoleAnalyticsService(bot, self.store)
        initial = await initial_service.sync_guild(guild, manual=True)
        gated = GatedStore(self.store)
        service = role_analytics_service.RoleAnalyticsService(bot, gated)
        task = __import__("asyncio").create_task(service.sync_guild(guild, manual=True))
        await gated.write_started.wait()
        bot.intents.members = False
        gated.allow_write.set()
        with self.assertRaises(role_analytics_service.MemberIntentRequiredError):
            await task
        self.assertEqual((await self.store.get_state(guild.id)).active_generation, initial.generation)
        bot.intents.members = True
        restored = await service.sync_guild(guild, manual=True)
        self.assertGreater(restored.generation, initial.generation)

    async def test_missing_intent_retry_remains_scheduled_until_restored(self):
        guild = FakeGuild([FakeMember(1, (123, 10))])
        bot = FakeBot()
        service = role_analytics_service.RoleAnalyticsService(bot, self.store)
        await service.sync_guild(guild, manual=True)
        bot.intents.members = False
        delays = []

        async def sleep(delay):
            delays.append(delay)
            if len(delays) == 2:
                bot.intents.members = True

        with mock.patch.object(role_analytics_service.asyncio, "sleep", new=sleep):
            await service.reconcile_enabled_guilds([guild])
            await __import__("asyncio").gather(*tuple(service._tasks))
        self.assertEqual(delays, [30.0, 30.0])
        self.assertEqual((await self.store.get_state(guild.id)).status, role_analytics_store.SyncStatus.READY)

    async def test_member_event_during_snapshot_is_replayed_before_activation(self):
        guild = FakeGuild([FakeMember(1, (123, 10))], chunked=True)
        gated_store = GatedStore(self.store)
        service = role_analytics_service.RoleAnalyticsService(
            FakeBot(), gated_store
        )
        sync_task = __import__("asyncio").create_task(
            service.sync_guild(guild, manual=True)
        )
        await gated_store.write_started.wait()

        await service.member_joined(
            guild.id,
            FakeMember(1, (123, 20)),
            guild.default_role.id,
        )
        gated_store.allow_write.set()
        await sync_task

        sql, parameters = role_expression.compile_role_expression(
            role_expression.parse_role_expression("20")
        )
        self.assertEqual(
            await self.store.count_matching(guild.id, sql, parameters), 1
        )

    async def test_full_member_request_is_not_repeated_inside_thirty_seconds(self):
        guild = FakeGuild([FakeMember(1, (123, 10))], chunked=False)
        service = role_analytics_service.RoleAnalyticsService(
            FakeBot(), self.store, monotonic=lambda: 100.0
        )
        await service.sync_guild(guild, manual=True)
        guild.chunked = False

        with self.assertRaises(
            role_analytics_service.FullMemberRequestCooldownError
        ) as raised:
            await service.sync_guild(guild, manual=True)

        self.assertEqual(guild.chunk_calls, 1)
        self.assertEqual(raised.exception.retry_after, 30.0)

    async def test_concurrent_sync_is_refused_instead_of_waiting_and_running_again(self):
        guild = FakeGuild([FakeMember(1, (123, 10))])
        barrier_store = StateBarrierStore(self.store)
        service = role_analytics_service.RoleAnalyticsService(
            FakeBot(), barrier_store
        )

        first = __import__("asyncio").create_task(
            service.sync_guild(guild, manual=True)
        )
        await barrier_store.read_started.wait()
        second = __import__("asyncio").create_task(
            service.sync_guild(guild, manual=True)
        )
        await __import__("asyncio").sleep(0)
        barrier_store.allow_read.set()
        outcomes = await __import__("asyncio").gather(
            first, second, return_exceptions=True
        )

        self.assertEqual(
            sum(isinstance(item, role_analytics_service.SyncResult) for item in outcomes),
            1,
        )
        self.assertEqual(
            sum(
                isinstance(item, role_analytics_service.SyncAlreadyRunningError)
                for item in outcomes
            ),
            1,
        )

    async def test_cold_start_reconciles_enabled_guild_but_ignores_disabled_guild(self):
        enabled_guild = FakeGuild([FakeMember(1, (123, 10))])
        first_service = role_analytics_service.RoleAnalyticsService(
            FakeBot(), self.store
        )
        first_result = await first_service.sync_guild(enabled_guild, manual=True)
        disabled_guild = FakeGuild([FakeMember(2, (123, 20))])
        disabled_guild.id = 456
        restarted_service = role_analytics_service.RoleAnalyticsService(
            FakeBot(), self.store
        )

        results = await restarted_service.reconcile_enabled_guilds(
            [enabled_guild, disabled_guild]
        )

        self.assertEqual(len(results), 1)
        self.assertGreater(results[0].generation, first_result.generation)
        self.assertEqual(
            (await self.store.get_state(enabled_guild.id)).status,
            role_analytics_store.SyncStatus.READY,
        )
        self.assertEqual(
            (await self.store.get_state(disabled_guild.id)).status,
            role_analytics_store.SyncStatus.DISABLED,
        )

    async def test_shutdown_awaits_tracked_tasks(self):
        guild = FakeGuild([FakeMember(1, (123, 10))])
        service = role_analytics_service.RoleAnalyticsService(FakeBot(), self.store)
        await service.sync_guild(guild, manual=True)
        task = service.schedule_guild_retry(guild, 60)

        await service.shutdown()

        self.assertTrue(task.done())
        self.assertTrue(task.cancelled())

    async def test_transient_reconciliation_failure_retries_until_ready(self):
        initial_guild = FakeGuild([FakeMember(1, (123, 10))])
        initial_service = role_analytics_service.RoleAnalyticsService(
            FakeBot(), self.store
        )
        await initial_service.sync_guild(initial_guild, manual=True)
        guild = FailingOnceGuild(initial_guild.members, chunked=False)
        clock = FakeClock()
        service = role_analytics_service.RoleAnalyticsService(
            FakeBot(), self.store, monotonic=clock.monotonic
        )

        with mock.patch.object(
            role_analytics_service.asyncio, "sleep", new=clock.sleep
        ):
            await service.reconcile_enabled_guilds([guild])
            await __import__("asyncio").gather(*tuple(service._tasks))

        self.assertEqual(guild.chunk_calls, 2)
        self.assertGreaterEqual(clock.value, 30.0)
        self.assertEqual(
            (await self.store.get_state(guild.id)).status,
            role_analytics_store.SyncStatus.READY,
        )

    async def test_reconciliation_does_not_schedule_retry_over_manual_sync(self):
        guild = FakeGuild([FakeMember(1, (123, 10))])
        initial_service = role_analytics_service.RoleAnalyticsService(
            FakeBot(), self.store
        )
        await initial_service.sync_guild(guild, manual=True)
        gated_store = GatedStore(self.store)
        service = role_analytics_service.RoleAnalyticsService(
            FakeBot(), gated_store
        )
        manual_task = __import__("asyncio").create_task(
            service.sync_guild(guild, manual=True)
        )
        await gated_store.write_started.wait()

        await service.reconcile_enabled_guilds([guild])

        self.assertFalse(service._tasks)
        gated_store.allow_write.set()
        await manual_task
        self.assertEqual(
            (await self.store.get_state(guild.id)).status,
            role_analytics_store.SyncStatus.READY,
        )

    async def test_disable_waits_for_sync_then_clears_guild(self):
        guild = FakeGuild([FakeMember(1, (123, 10))])
        gated_store = GatedStore(self.store)
        service = role_analytics_service.RoleAnalyticsService(FakeBot(), gated_store)
        sync_task = __import__("asyncio").create_task(
            service.sync_guild(guild, manual=True)
        )
        await gated_store.write_started.wait()

        disable_task = __import__("asyncio").create_task(
            service.disable_guild(guild.id)
        )
        await __import__("asyncio").sleep(0)
        self.assertFalse(disable_task.done())

        gated_store.allow_write.set()
        await sync_task
        await disable_task

        state = await self.store.get_state(guild.id)
        self.assertEqual(state.status, role_analytics_store.SyncStatus.DISABLED)
        self.assertFalse(state.enabled)

    async def test_role_events_still_apply_while_a_retry_is_pending(self):
        guild = FakeGuild([FakeMember(1, (123, 10))])
        service = role_analytics_service.RoleAnalyticsService(FakeBot(), self.store)
        await service.sync_guild(guild, manual=True)
        await self.store.set_status(
            guild.id,
            role_analytics_store.SyncStatus.RETRYING,
            "sync_retry_scheduled",
        )

        await service.member_roles_changed(guild.id, FakeMember(1, (123, 20)), 123)

        role_20_sql, role_20_parameters = role_expression.compile_role_expression(
            role_expression.parse_role_expression("20")
        )
        self.assertEqual(
            await self.store.count_matching(guild.id, role_20_sql, role_20_parameters),
            1,
        )

    async def test_role_events_are_dropped_for_a_guild_that_never_activated(self):
        service = role_analytics_service.RoleAnalyticsService(FakeBot(), self.store)

        await service.member_roles_changed(123, FakeMember(1, (123, 20)), 123)

        with self.assertRaises(role_analytics_store.AnalyticsUnavailableError):
            await self.store.count_matching(123, "1", ())

    async def test_sync_accepts_completed_chunk_when_member_count_drifts(self):
        fresh_members = [FakeMember(idx, (123, 10)) for idx in range(1, 11)]
        stale_member = FakeMember(999, (123, 20))

        class DriftedGuild(FakeGuild):
            def __init__(self):
                super().__init__([*fresh_members, stale_member], chunked=False)
                self.member_count = 11

            async def chunk(self, *, cache):
                self.chunk_calls += 1
                return list(fresh_members)

        guild = DriftedGuild()
        logger = mock.Mock()
        service = role_analytics_service.RoleAnalyticsService(
            FakeBot(), self.store, logger=logger
        )

        self.assertFalse(service.has_verified_member_cache(guild))
        result = await service.sync_guild(guild, manual=True)

        self.assertEqual(guild.chunk_calls, 1)
        self.assertEqual(result.member_count, 10)
        self.assertEqual(result.source, "gateway-chunk")
        self.assertTrue(service.has_verified_member_cache(guild))
        self.assertEqual(
            (await self.store.get_state(guild.id)).status,
            role_analytics_store.SyncStatus.READY,
        )
        stale_sql, stale_params = role_expression.compile_role_expression(
            role_expression.parse_role_expression("20")
        )
        self.assertEqual(
            await self.store.count_matching(guild.id, stale_sql, stale_params), 0
        )
        info_messages = [
            call.args[0] % call.args[1:] for call in logger.info.call_args_list
        ]
        self.assertTrue(
            any("returned 10 members while Discord reported 11" in msg for msg in info_messages)
        )
        self.assertTrue(
            any("Role analytics sync complete for guild 123" in msg for msg in info_messages)
        )

    async def test_sync_tracks_live_stage_progress_and_clears_after_completion(self):
        guild = FakeGuild([FakeMember(1, (123, 10)), FakeMember(2, (123, 20))])
        gated = GatedStore(self.store)
        clock = FakeClock()
        service = role_analytics_service.RoleAnalyticsService(
            FakeBot(), gated, monotonic=clock.monotonic
        )

        task = __import__("asyncio").create_task(service.sync_guild(guild, manual=True))
        await gated.write_started.wait()
        clock.value += 4.2

        progress = service.sync_progress(guild.id)
        self.assertIsNotNone(progress)
        self.assertEqual(progress.stage, "writing_database")
        formatted = service.format_sync_progress(guild.id)
        self.assertIn("writing database", formatted)
        self.assertIn("2 members", formatted)
        self.assertIn("2 memberships", formatted)
        self.assertIn("4.2s", formatted)

        gated.allow_write.set()
        await task
        self.assertIsNone(service.sync_progress(guild.id))
        self.assertIsNone(service.format_sync_progress(guild.id))

    async def test_verified_cache_is_invalidated_by_outage_reconnect_and_wiped_members(self):
        members = [FakeMember(idx, (123, 10)) for idx in range(1, 11)]

        class DriftedGuild(FakeGuild):
            def __init__(self):
                super().__init__(list(members), chunked=False)
                self.member_count = 11

            async def chunk(self, *, cache):
                self.chunk_calls += 1
                return list(members)

        guild = DriftedGuild()
        clock = FakeClock()
        service = role_analytics_service.RoleAnalyticsService(
            FakeBot(), self.store, monotonic=clock.monotonic
        )
        await service.sync_guild(guild, manual=True)
        self.assertTrue(service.has_verified_member_cache(guild))

        # Guild going unavailable invalidates live check.
        guild.unavailable = True
        self.assertFalse(service.has_verified_member_cache(guild))
        guild.unavailable = False

        # Wiping guild.members below drift tolerance fails live floor check.
        guild.members = members[:2]
        self.assertFalse(service.has_verified_member_cache(guild))
        guild.members = list(members)
        self.assertTrue(service.has_verified_member_cache(guild))

        # Fresh Guild instance (e.g. re-IDENTIFY) does not inherit verification.
        fresh_instance = DriftedGuild()
        self.assertFalse(service.has_verified_member_cache(fresh_instance))

        # Explicit per-guild and global invalidation clear verification.
        service.invalidate_verified_member_cache(guild.id)
        self.assertFalse(service.has_verified_member_cache(guild))
        clock.value += 31.0
        await service.sync_guild(guild, manual=True, force_fresh=False)
        self.assertTrue(service.has_verified_member_cache(guild))
        service.invalidate_all_verified_member_caches()
        self.assertFalse(service.has_verified_member_cache(guild))

    async def test_mid_sync_invalidation_and_chunk_timeout_preserve_previous_generation(self):
        guild = FakeGuild([FakeMember(1, (123, 10))])
        initial_service = role_analytics_service.RoleAnalyticsService(
            FakeBot(), self.store
        )
        initial = await initial_service.sync_guild(guild, manual=True)

        gated = GatedStore(self.store)
        service = role_analytics_service.RoleAnalyticsService(FakeBot(), gated)
        task = __import__("asyncio").create_task(service.sync_guild(guild, manual=True))
        await gated.write_started.wait()
        service.invalidate_verified_member_cache(guild.id)
        gated.allow_write.set()
        with self.assertRaises(role_analytics_service.MemberCacheUnavailableError):
            await task
        state = await self.store.get_state(guild.id)
        self.assertEqual(state.active_generation, initial.generation)
        self.assertEqual(state.last_error_code, "member_cache_incomplete")

        class HangingGuild(FakeGuild):
            async def chunk(self, *, cache):
                await __import__("asyncio").Event().wait()

        hanging = HangingGuild([FakeMember(1, (123, 10))], chunked=False)
        with mock.patch.object(role_analytics_service, "CHUNK_TIMEOUT_SECONDS", 0.01):
            with self.assertRaisesRegex(
                role_analytics_service.MemberCacheUnavailableError, "timed out"
            ):
                await service.sync_guild(hanging, manual=True)
        self.assertEqual(
            (await self.store.get_state(guild.id)).last_error_code,
            "member_cache_incomplete",
        )

    async def test_disable_guild_cleans_up_cancelled_retry_sync_state(self):
        guild = FakeGuild([FakeMember(1, (123, 10))])
        initial_service = role_analytics_service.RoleAnalyticsService(
            FakeBot(), self.store
        )
        await initial_service.sync_guild(guild, manual=True)
        gated = GatedStore(self.store)
        service = role_analytics_service.RoleAnalyticsService(FakeBot(), gated)
        retry_task = service.schedule_guild_retry(guild, 0)
        await gated.write_started.wait()

        await service.disable_guild(guild.id)
        await __import__("asyncio").gather(retry_task, return_exceptions=True)

        self.assertNotIn(guild.id, service._sync_generations)
        await service.member_joined(guild.id, FakeMember(2, (123, 20)), 123)
        self.assertFalse(service._event_queues.get(guild.id))

    async def test_incomplete_cache_retries_back_off_and_do_not_claim_missing_intent(self):
        initial_guild = FakeGuild([FakeMember(1, (123, 10))])
        initial_service = role_analytics_service.RoleAnalyticsService(
            FakeBot(), self.store
        )
        await initial_service.sync_guild(initial_guild, manual=True)

        class BrokenChunkGuild(FakeGuild):
            def __init__(self):
                super().__init__([FakeMember(1, (123, 10))], chunked=False)
                self.member_count = 10

            async def chunk(self, *, cache):
                self.chunk_calls += 1
                return [FakeMember(1, (123, 10))]

        guild = BrokenChunkGuild()
        clock = FakeClock()
        delays = []
        logger = mock.Mock()
        service = role_analytics_service.RoleAnalyticsService(
            FakeBot(), self.store, logger=logger, monotonic=clock.monotonic
        )
        self.assertFalse(
            issubclass(
                role_analytics_service.MemberCacheUnavailableError,
                role_analytics_service.MemberIntentRequiredError,
            )
        )

        async def sleep(delay):
            delays.append(delay)
            await clock.sleep(delay)
            if len(delays) == 2:
                self.assertEqual(
                    (await self.store.get_state(guild.id)).last_error_code,
                    "member_cache_incomplete",
                )
            if len(delays) == 3:
                guild.members = [FakeMember(idx, (123, 10)) for idx in range(1, 11)]
                guild.chunked = True

        with mock.patch.object(role_analytics_service.asyncio, "sleep", new=sleep):
            await service.reconcile_enabled_guilds([guild])
            await __import__("asyncio").gather(*tuple(service._tasks))

        self.assertEqual(delays, [30.0, 30.0, 60.0])
        logger.error.assert_not_called()
        self.assertGreaterEqual(logger.warning.call_count, 2)
        self.assertEqual(
            (await self.store.get_state(guild.id)).status,
            role_analytics_store.SyncStatus.READY,
        )

    async def test_scheduled_retry_defers_quietly_while_sync_runs_and_stops_on_success(self):
        guild = FakeGuild([FakeMember(1, (123, 10))])
        initial_service = role_analytics_service.RoleAnalyticsService(
            FakeBot(), self.store
        )
        await initial_service.sync_guild(guild, manual=True)
        gated_store = GatedStore(self.store)
        logger = mock.Mock()
        service = role_analytics_service.RoleAnalyticsService(
            FakeBot(), gated_store, logger=logger
        )
        active_sync = __import__("asyncio").create_task(
            service.sync_guild(guild, manual=True)
        )
        await gated_store.write_started.wait()

        retry_task = service.schedule_guild_retry(guild, 0)
        await __import__("asyncio").sleep(0)
        await __import__("asyncio").sleep(0)

        gated_store.allow_write.set()
        await active_sync
        await __import__("asyncio").gather(retry_task, return_exceptions=True)

        self.assertTrue(retry_task.cancelled())
        logger.exception.assert_not_called()
        self.assertEqual(
            (await self.store.get_state(guild.id)).status,
            role_analytics_store.SyncStatus.READY,
        )

    async def test_clear_stale_chunk_request_evicts_orphaned_and_preserves_active_waiters(
        self,
    ):
        loop = __import__("asyncio").get_running_loop()
        cancelled_future = loop.create_future()
        cancelled_future.cancel()
        pending_future = loop.create_future()

        guild = FakeGuild([FakeMember(1, (123, 10))], chunked=False)
        guild._state = types.SimpleNamespace(
            _chunk_requests={guild.id: types.SimpleNamespace(waiters=[])}
        )
        # Pre-chunking leaves empty waiters untouched so a concurrent chunker() is safe.
        self.assertFalse(
            role_analytics_service.RoleAnalyticsService._clear_stale_chunk_request(
                guild, allow_empty_waiters=False
            )
        )
        self.assertIn(guild.id, guild._state._chunk_requests)
        # Post-timeout eviction clears empty waiters cleanly.
        self.assertTrue(
            role_analytics_service.RoleAnalyticsService._clear_stale_chunk_request(
                guild, allow_empty_waiters=True
            )
        )
        self.assertNotIn(guild.id, guild._state._chunk_requests)

        guild._state._chunk_requests[guild.id] = types.SimpleNamespace(
            waiters=[cancelled_future]
        )
        self.assertTrue(
            role_analytics_service.RoleAnalyticsService._clear_stale_chunk_request(
                guild, allow_empty_waiters=False
            )
        )
        self.assertNotIn(guild.id, guild._state._chunk_requests)

        guild._state._chunk_requests[guild.id] = types.SimpleNamespace(
            waiters=[cancelled_future, pending_future]
        )
        self.assertFalse(
            role_analytics_service.RoleAnalyticsService._clear_stale_chunk_request(
                guild, allow_empty_waiters=True
            )
        )
        self.assertIn(guild.id, guild._state._chunk_requests)
        pending_future.cancel()

    async def test_chunk_timeout_clears_stale_request_falls_back_to_rest_and_notifies(
        self,
    ):
        fresh_members = [FakeMember(1, (123, 10)), FakeMember(2, (123, 30))]

        class HangingRestGuild(FakeGuild):
            def __init__(self, cached_members, reported_count):
                super().__init__(cached_members, chunked=False)
                self.member_count = reported_count
                self._state = types.SimpleNamespace(_chunk_requests={})

            async def chunk(self, *, cache):
                self.chunk_calls += 1
                self._state._chunk_requests[self.id] = types.SimpleNamespace(waiters=[])
                await __import__("asyncio").Event().wait()

            async def fetch_members(self, *, limit, after):
                self.fetch_limit = limit
                page = [member for member in fresh_members if after is None or member.id > after.id][:limit]
                for member in reversed(page):
                    yield member

        guild = HangingRestGuild(
            [FakeMember(1, (123, 10)), FakeMember(2, (123, 20))],
            reported_count=2,
        )
        notifier = mock.AsyncMock()
        service = role_analytics_service.RoleAnalyticsService(
            FakeBot(),
            self.store,
            chunk_failure_notifier=notifier,
        )

        with mock.patch.object(role_analytics_service, "CHUNK_TIMEOUT_SECONDS", 0.01):
            result = await service.sync_guild(guild, manual=True)

        self.assertEqual(result.source, "rest-fetch")
        self.assertEqual(result.member_count, 2)
        self.assertEqual(guild.fetch_limit, 1000)
        self.assertNotIn(guild.id, guild._state._chunk_requests)
        self.assertTrue(service.has_verified_member_cache(guild))
        role_30_sql, role_30_params = role_expression.compile_role_expression(
            role_expression.parse_role_expression("30")
        )
        self.assertEqual(
            await self.store.count_matching(guild.id, role_30_sql, role_30_params), 1
        )
        notifier.assert_awaited_once()
        notice_guild, notice_detail = notifier.await_args.args
        self.assertIs(notice_guild, guild)
        self.assertIn("cleared stale discord.py chunk request", notice_detail)
        self.assertIn("REST fallback", notice_detail)

        # discord.py returns each REST page in reverse order. Resume after its largest ID.
        fresh_members.extend(FakeMember(index, (123, 10)) for index in range(3, 1002))
        large_guild = HangingRestGuild(fresh_members, reported_count=len(fresh_members))
        large_guild.id = 789
        with mock.patch.object(role_analytics_service, "CHUNK_TIMEOUT_SECONDS", 0.01):
            large_result = await service.sync_guild(large_guild, manual=True)
        self.assertEqual(large_result.member_count, 1001)
        del fresh_members[2:]

        # Same count but mismatched user IDs must NOT verify RAM cache.
        mismatched_ram_guild = HangingRestGuild(
            [FakeMember(1, (123, 10)), FakeMember(999, (123, 20))],
            reported_count=2,
        )
        mismatched_ram_guild.id = 456
        mismatched_ram_guild.default_role = FakeRole(456)
        with mock.patch.object(role_analytics_service, "CHUNK_TIMEOUT_SECONDS", 0.01):
            mismatched_result = await service.sync_guild(
                mismatched_ram_guild, manual=True
            )
        self.assertEqual(mismatched_result.source, "rest-fetch")
        self.assertFalse(service.has_verified_member_cache(mismatched_ram_guild))

    async def test_chunk_timeout_rest_fallback_failure_preserves_generation_and_notifies(
        self,
    ):
        seed_guild = FakeGuild([FakeMember(1, (123, 10)), FakeMember(2, (123, 20))])
        seed_service = role_analytics_service.RoleAnalyticsService(
            FakeBot(), self.store
        )
        initial = await seed_service.sync_guild(seed_guild, manual=True)

        class BrokenRestGuild(FakeGuild):
            def __init__(self, error_to_raise):
                super().__init__([FakeMember(1, (123, 10))], chunked=False)
                self.member_count = 2
                self._error = error_to_raise
                self._state = types.SimpleNamespace(_chunk_requests={})

            async def chunk(self, *, cache):
                self._state._chunk_requests[self.id] = types.SimpleNamespace(waiters=[])
                await __import__("asyncio").Event().wait()

            async def fetch_members(self, *, limit, after):
                if self._error is not None:
                    raise self._error
                yield FakeMember(1, (123, 10))

        clock = FakeClock()
        notifier = mock.AsyncMock()
        service = role_analytics_service.RoleAnalyticsService(
            FakeBot(),
            self.store,
            monotonic=clock.monotonic,
            chunk_failure_notifier=notifier,
        )

        # Oversized / whitespace-heavy error is normalized and capped.
        huge_error = RuntimeError("   502\n" + ("x" * 600))
        broken = BrokenRestGuild(huge_error)
        with mock.patch.object(role_analytics_service, "CHUNK_TIMEOUT_SECONDS", 0.01):
            with self.assertRaisesRegex(
                role_analytics_service.MemberCacheUnavailableError,
                r"REST fallback failed: 502 x+\.\.\.",
            ):
                await service.sync_guild(broken, manual=True)

        state = await self.store.get_state(broken.id)
        self.assertEqual(state.active_generation, initial.generation)
        self.assertEqual(state.last_error_code, "member_cache_incomplete")
        notifier.assert_awaited_once()
        detail = notifier.await_args.args[1]
        self.assertIn("cleared stale discord.py chunk request", detail)
        self.assertLess(len(detail), 600)

        # Truncated REST fetch reports REST source label (not "Discord chunk").
        clock.value += role_analytics_service.CHUNK_FAILURE_ALERT_COOLDOWN_SECONDS
        truncated = BrokenRestGuild(None)
        with mock.patch.object(role_analytics_service, "CHUNK_TIMEOUT_SECONDS", 0.01):
            with self.assertRaisesRegex(
                role_analytics_service.MemberCacheUnavailableError,
                r"REST member fetch returned 1 members while reporting 2",
            ):
                await service.sync_guild(truncated, manual=True)
        self.assertEqual(notifier.await_count, 2)
        self.assertIn(
            "REST member fetch returned 1 members while reporting 2",
            notifier.await_args.args[1],
        )

    async def test_rest_fallback_intent_revocation_and_invalidation_and_cooldown(self):
        members = [FakeMember(1, (123, 10)), FakeMember(2, (123, 20))]

        class ControlledRestGuild(FakeGuild):
            def __init__(self, *, on_fetch=None):
                super().__init__(list(members), chunked=False)
                self.member_count = 2
                self._on_fetch = on_fetch

            async def chunk(self, *, cache):
                await __import__("asyncio").Event().wait()

            async def fetch_members(self, *, limit, after):
                if self._on_fetch is not None:
                    self._on_fetch()
                for member in members:
                    yield member

        # Intent revocation during REST fetch raises MemberIntentRequiredError without chunk alert.
        bot = FakeBot()
        notifier = mock.AsyncMock()
        clock = FakeClock()
        service = role_analytics_service.RoleAnalyticsService(
            bot,
            self.store,
            monotonic=clock.monotonic,
            chunk_failure_notifier=notifier,
        )
        guild_intent_lost = ControlledRestGuild(
            on_fetch=lambda: setattr(bot.intents, "members", False)
        )
        with mock.patch.object(role_analytics_service, "CHUNK_TIMEOUT_SECONDS", 0.01):
            with self.assertRaises(role_analytics_service.MemberIntentRequiredError):
                await service.sync_guild(guild_intent_lost, manual=True)
        notifier.assert_not_awaited()
        bot.intents.members = True

        # Cooldown refreshes AFTER REST finishes so immediate repeat sync is rejected.
        clock.value += 60.0

        def advance_during_fetch():
            clock.value += 45.0

        guild_slow = ControlledRestGuild(on_fetch=advance_during_fetch)
        with mock.patch.object(role_analytics_service, "CHUNK_TIMEOUT_SECONDS", 0.01):
            await service.sync_guild(guild_slow, manual=True)
        with self.assertRaises(role_analytics_service.FullMemberRequestCooldownError):
            await service.sync_guild(guild_slow, manual=True)

        # Mid-sync cache invalidation during DB write does NOT send bogus completion ping.
        clock.value += role_analytics_service.CHUNK_FAILURE_ALERT_COOLDOWN_SECONDS
        gated = GatedStore(self.store)
        notifier2 = mock.AsyncMock()
        gated_service = role_analytics_service.RoleAnalyticsService(
            bot,
            gated,
            monotonic=clock.monotonic,
            chunk_failure_notifier=notifier2,
        )
        guild_inv = ControlledRestGuild()
        with mock.patch.object(role_analytics_service, "CHUNK_TIMEOUT_SECONDS", 0.01):
            task = __import__("asyncio").create_task(
                gated_service.sync_guild(guild_inv, manual=True)
            )
            await gated.write_started.wait()
            notifier2.assert_not_awaited()
            gated_service.invalidate_verified_member_cache(guild_inv.id)
            gated.allow_write.set()
            with self.assertRaises(role_analytics_service.MemberCacheUnavailableError):
                await task
        notifier2.assert_awaited_once()
        self.assertIn("could not activate sync", notifier2.await_args.args[1])

    async def test_rest_fallback_progress_preserves_stage_timer_and_cancellation_propagates(
        self,
    ):
        batch = [FakeMember(idx, (123, 10)) for idx in range(1, 1002)]
        clock = FakeClock()
        seen_progress = []

        class LargeRestGuild(FakeGuild):
            def __init__(self, svc):
                super().__init__(list(batch), chunked=False)
                self.member_count = len(batch)
                self._svc = svc

            async def chunk(self, *, cache):
                clock.value += 30.0
                await __import__("asyncio").Event().wait()

            async def fetch_members(self, *, limit, after):
                if after is None:
                    clock.value += 5.0
                    page = batch[:limit]
                else:
                    clock.value += 2.0
                    seen_progress.append(self._svc.format_sync_progress(self.id))
                    page = [member for member in batch if member.id > after.id][:limit]
                for member in reversed(page):
                    yield member

        service = role_analytics_service.RoleAnalyticsService(
            FakeBot(), self.store, monotonic=clock.monotonic
        )
        guild = LargeRestGuild(service)
        with mock.patch.object(role_analytics_service, "CHUNK_TIMEOUT_SECONDS", 0.01):
            await service.sync_guild(guild, manual=True)

        self.assertEqual(len(seen_progress), 1)
        self.assertIn("fetching members via REST", seen_progress[0])
        self.assertIn("1,000 members", seen_progress[0])
        self.assertIn("stage 7.0s", seen_progress[0])

        # CancelledError during fetch_members propagates without triggering failure alert.
        cancel_notifier = mock.AsyncMock()
        cancel_service = role_analytics_service.RoleAnalyticsService(
            FakeBot(),
            self.store,
            monotonic=clock.monotonic,
            chunk_failure_notifier=cancel_notifier,
        )
        fetch_entered = __import__("asyncio").Event()

        class CancellableRestGuild(FakeGuild):
            async def chunk(self, *, cache):
                await __import__("asyncio").Event().wait()

            async def fetch_members(self, *, limit, after):
                fetch_entered.set()
                await __import__("asyncio").Event().wait()
                yield  # pragma: no cover

        clock.value += 60.0
        with mock.patch.object(role_analytics_service, "CHUNK_TIMEOUT_SECONDS", 0.01):
            task = __import__("asyncio").create_task(
                cancel_service.sync_guild(
                    CancellableRestGuild([], chunked=False), manual=True
                )
            )
            await fetch_entered.wait()
            task.cancel()
            with self.assertRaises(__import__("asyncio").CancelledError):
                await task
        cancel_notifier.assert_not_awaited()

    async def test_chunk_failure_alert_cooldown_escalation_notifier_error_and_reset(
        self,
    ):
        members = [FakeMember(1, (123, 10)), FakeMember(2, (123, 20))]

        class FlakyChunkGuild(FakeGuild):
            def __init__(self):
                super().__init__(list(members), chunked=False)
                self.member_count = 2
                self.mode = "rest_ok"

            async def chunk(self, *, cache):
                self.chunk_calls += 1
                if self.mode in ("rest_ok", "rest_fail"):
                    await __import__("asyncio").Event().wait()
                if self.mode == "gateway_truncated":
                    return members[:1]
                return list(members)

            async def fetch_members(self, *, limit, after):
                if self.mode == "rest_fail":
                    raise RuntimeError("http 503")
                for member in members:
                    yield member

        guild = FlakyChunkGuild()
        clock = FakeClock()
        notifier_calls = []

        async def flaky_notifier(target_guild, detail):
            notifier_calls.append(detail)
            if len(notifier_calls) == 1:
                raise RuntimeError("discord unavailable")

        service = role_analytics_service.RoleAnalyticsService(
            FakeBot(),
            self.store,
            monotonic=clock.monotonic,
            chunk_failure_notifier=flaky_notifier,
        )

        with mock.patch.object(role_analytics_service, "CHUNK_TIMEOUT_SECONDS", 0.01):
            # First notifier failure does not break sync and does not burn cooldown.
            await service.sync_guild(guild, manual=True)
            self.assertEqual(len(notifier_calls), 1)

            clock.value += 60.0
            await service.sync_guild(guild, manual=True)
            self.assertEqual(len(notifier_calls), 2)

            # Second REST-recovered sync within 1h is throttled.
            clock.value += 60.0
            await service.sync_guild(guild, manual=True)
            self.assertEqual(len(notifier_calls), 2)

            # Escalation to hard REST failure bypasses the recovered-warning cooldown.
            guild.mode = "rest_fail"
            clock.value += 60.0
            with self.assertRaises(role_analytics_service.MemberCacheUnavailableError):
                await service.sync_guild(guild, manual=True)
            self.assertEqual(len(notifier_calls), 3)

            # Repeated hard REST failure within 1h is throttled.
            clock.value += 60.0
            with self.assertRaises(role_analytics_service.MemberCacheUnavailableError):
                await service.sync_guild(guild, manual=True)
            self.assertEqual(len(notifier_calls), 3)

            # Truncated Gateway chunk does NOT reset the alert cooldown.
            guild.mode = "gateway_truncated"
            clock.value += 60.0
            with self.assertRaises(role_analytics_service.MemberCacheUnavailableError):
                await service.sync_guild(guild, manual=True)
            guild.mode = "rest_fail"
            clock.value += 60.0
            with self.assertRaises(role_analytics_service.MemberCacheUnavailableError):
                await service.sync_guild(guild, manual=True)
            self.assertEqual(len(notifier_calls), 3)

            # Full Gateway chunk success resets the alert cooldown.
            guild.mode = "gateway_ok"
            clock.value += 60.0
            gateway_result = await service.sync_guild(guild, manual=True)
            self.assertEqual(gateway_result.source, "gateway-chunk")

            guild.mode = "rest_ok"
            clock.value += 60.0
            await service.sync_guild(guild, manual=True)
            self.assertEqual(len(notifier_calls), 4)

            # disable_guild also clears alert state.
            await service.disable_guild(guild.id)
            self.assertNotIn(guild.id, service._last_chunk_failure_alert)


if __name__ == "__main__":
    unittest.main()
