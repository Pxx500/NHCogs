"""Cohort matching uses first observed joins, not current membership."""

import copy
import importlib
import random
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

from tests.harness import _isolated_honeypot_modules, moderator_context


class _Value:
    def __init__(self, value):
        self.value = value

    async def __call__(self):
        return copy.deepcopy(self.value)

    async def set(self, value):
        self.value = copy.deepcopy(value)


def _history_store(directory):
    cases = importlib.import_module("NHCogs.honeypot.detection_cases")
    store = cases.DetectionCaseStore(Path(directory) / "history.sqlite")
    store.initialize()
    return store


class JoinwatchGroupTests(unittest.TestCase):
    def test_history_replay_matches_each_distinct_first_join_without_transitive_expansion(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)):
                groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
                joined = datetime(2026, 10, 1, tzinfo=timezone.utc)
                randomizer = random.Random(42)
                history = groups.empty_history()
                for offset in range(80):
                    created = joined - timedelta(days=2, hours=randomizer.randrange(20))
                    uid = ((int(created.timestamp() * 1000) - 1420070400000) << 22) + offset
                    history["observations"][str(uid)] = {"first_joined_at": (joined + timedelta(minutes=randomizer.randrange(60))).isoformat(), "imported": True}
                criteria = groups.GroupCriteria(3, 15, 6)
                rows = groups.history_observations(history)
                expected = set()
                for index, trigger in enumerate(rows):
                    expected.update(groups.match_cohort(rows[:index + 1], trigger, criteria))
                self.assertEqual(set(groups.historical_matches(history, criteria)), expected)

    def test_threshold_includes_departed_peer_and_does_not_chain_creation_dates(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)):
                groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
                joined = datetime(2026, 10, 1, tzinfo=timezone.utc)
                created = joined - timedelta(days=5)
                rows = [
                    groups.JoinObservation(1, joined, created),
                    groups.JoinObservation(2, joined + timedelta(minutes=3), created + timedelta(hours=5)),
                    groups.JoinObservation(3, joined + timedelta(minutes=5), created + timedelta(hours=10)),
                ]
                criteria = groups.GroupCriteria(3, 15, 6)
                self.assertEqual(groups.match_cohort(rows, rows[-1], criteria), ())
                closer = groups.JoinObservation(3, rows[-1].first_joined_at, created + timedelta(hours=6))
                self.assertEqual(groups.match_cohort(rows[:-1] + [closer], closer, criteria), (1, 2, 3))

    def test_rejoin_is_not_a_new_trigger_or_distinct_account(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)):
                groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
                joined = datetime(2026, 10, 1, tzinfo=timezone.utc)
                created = joined - timedelta(days=60)
                first = groups.JoinObservation(1, joined, created)
                second = groups.JoinObservation(2, joined + timedelta(minutes=1), created)
                rejoin = groups.JoinObservation(1, joined + timedelta(minutes=2), created)
                self.assertEqual(groups.match_cohort([first, second, rejoin], rejoin, groups.GroupCriteria(3, 15, 6)), ())
                third = groups.JoinObservation(3, joined + timedelta(minutes=15), created)
                self.assertEqual(groups.match_cohort([first, second, rejoin, third], third, groups.GroupCriteria(3, 15, 6)), (1, 2, 3))

    def test_import_validates_metadata_derives_creation_and_merges_earliest(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)):
                groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
                created = datetime(2026, 9, 1, tzinfo=timezone.utc)
                uid = (int(created.timestamp() * 1000) - 1420070400000) << 22
                payload = {
                    "version": 1, "guild_id": "123", "source": "moderator export",
                    "generated_at": "2026-10-03T00:00:00Z",
                    "range_start": "2026-10-01T00:00:00Z", "range_end": "2026-10-02T00:00:00Z",
                    "complete": False,
                    "observations": [
                        {"user_id": str(uid), "first_joined_at": "2026-10-01T00:03:00Z"},
                        {"user_id": str(uid), "first_joined_at": "2026-10-01T00:01:00Z"},
                    ],
                }
                normalized = groups.normalize_history(payload, guild_id=123)
                row = groups.history_observations(normalized)[0]
                self.assertEqual(row.created_at, created)
                self.assertEqual(row.first_joined_at.minute, 1)
                merged = groups.merge_history(groups.empty_history(), normalized)
                self.assertEqual(groups.merge_history(merged, normalized), merged)
                self.assertEqual(len(merged["sources"]), 1)
                with self.assertRaises(ValueError):
                    groups.normalize_history(payload, guild_id=456)
                payload["observations"][0]["first_joined_at"] = "2026-10-01T00:03:00"
                with self.assertRaises(ValueError):
                    groups.normalize_history(payload, guild_id=123)


class JoinwatchHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_rebuild_keeps_recorded_joins_and_only_adds_missing_current_members_once(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)):
            groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
            now = datetime.now(timezone.utc).replace(microsecond=0)
            earlier = now - timedelta(days=65)
            store = _history_store(directory)
            store.record_first_join(123, 1, earlier)
            store.record_first_join(123, 5, earlier)
            owner = groups.JoinwatchGroups(SimpleNamespace(_case_store=store))
            guild = SimpleNamespace(id=123)
            members = [SimpleNamespace(id=uid, joined_at=date, bot=bot) for uid, date, bot in (
                (1, now, False), (2, earlier, False), (3, None, False), (4, now, True)
            )]
            self.assertEqual(await owner.rebuild_history(guild, members), (1, 1, 1))
            history = store.all_observations(123)
            self.assertEqual(set(history["observations"]), {"1", "2", "5"})
            for uid in ("1", "2"):
                self.assertEqual(groups.utc_timestamp(history["observations"][uid]["first_joined_at"]), earlier)
            self.assertFalse(history["sources"][0]["complete"])
            self.assertEqual(await owner.rebuild_history(guild, members), (0, 2, 1))
            self.assertEqual(store.all_observations(123), history)

    async def test_rebuild_command_fetches_all_members_before_saving(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)):
            command = importlib.import_module("NHCogs.honeypot.joinwatch_commands")
            member = SimpleNamespace(id=1)
            guild = SimpleNamespace(id=10, unavailable=False, chunked=False, members=[], member_count=1)
            cog = SimpleNamespace(_channel_is_private=lambda *_: True,
                                  _joinwatch_groups=SimpleNamespace(rebuild_history=AsyncMock(return_value=(1, 0, 0))))
            ctx = moderator_context(guild=guild, send=AsyncMock())
            ctx.bot.intents = SimpleNamespace(members=True)
            ctx.bot._nhcogs_gateway_grants = {"members": True}
            guild.chunk = AsyncMock()
            with self.assertRaisesRegex(command.commands.UserFeedbackCheckFailure, "incomplete"):
                await command.history_rebuild(cog, ctx)
            cog._joinwatch_groups.rebuild_history.assert_not_awaited()

            async def fill(*, cache):
                self.assertTrue(cache)
                guild.members = [member]
                guild.chunked = True

            guild.chunk.side_effect = fill
            await command.history_rebuild(cog, ctx)
            cog._joinwatch_groups.rebuild_history.assert_awaited_once_with(guild, (member,))
            self.assertIn("1 added", ctx.send.await_args.args[0])

            drifted_members = [SimpleNamespace(id=idx) for idx in range(1, 11)]
            drifted_guild = SimpleNamespace(
                id=11,
                unavailable=False,
                chunked=False,
                members=[],
                member_count=11,
                chunk=AsyncMock(return_value=drifted_members),
            )
            drifted_ctx = moderator_context(guild=drifted_guild, send=AsyncMock())
            drifted_ctx.bot.intents = ctx.bot.intents
            drifted_ctx.bot._nhcogs_gateway_grants = ctx.bot._nhcogs_gateway_grants
            cog._joinwatch_groups.rebuild_history.reset_mock()
            await command.history_rebuild(cog, drifted_ctx)
            cog._joinwatch_groups.rebuild_history.assert_awaited_once_with(
                drifted_guild, tuple(drifted_members)
            )

    async def test_retention_keeps_imported_support_and_live_window_and_privacy_deletes_explicitly(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)):
                groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
                now = datetime(2026, 10, 3, tzinfo=timezone.utc)
                store = _history_store(directory)
                store.import_observations(123, {
                    "sources": [{
                        "source": "kept",
                        "generated_at": now.isoformat(),
                        "range_start": (now - timedelta(days=120)).isoformat(),
                        "range_end": now.isoformat(),
                        "complete": True,
                    }],
                    "observations": {
                        "1": {"first_joined_at": (now - timedelta(days=91)).isoformat(), "imported": True},
                    },
                })
                store.record_first_join(123, 2, now - timedelta(days=91))
                store.record_first_join(123, 3, now - timedelta(hours=23))
                guild = SimpleNamespace(id=123)
                cog = SimpleNamespace(config=SimpleNamespace(guild=lambda _: SimpleNamespace()), _case_store=store)
                owner = groups.JoinwatchGroups(cog)
                before = store.all_observations(123)["import_revision"]
                self.assertEqual(await owner.prune(guild, now=now), 1)
                self.assertEqual(set(store.all_observations(123)["observations"]), {"1", "3"})
                await owner.delete_user(guild, 1)
                document = store.all_observations(123)
                self.assertEqual(set(document["observations"]), {"3"})
                self.assertEqual(document["import_revision"], before + 1)

    async def test_raid_threshold_backfills_from_first_peer_and_extends_on_another_group(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)):
            groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
            now = datetime(2026, 12, 4, tzinfo=timezone.utc)
            base = (int(now.timestamp() * 1000) - 1420070400000) << 22
            day = 86400000 << 22
            cfg = SimpleNamespace(joinwatch_groups_enabled=_Value(True), joinwatch_groups_minimum_accounts=_Value(3),
                                  joinwatch_groups_join_window_minutes=_Value(30), joinwatch_groups_creation_distance_hours=_Value(1),
                                  joinwatch_raid_threshold=_Value(5), joinwatch_raid_join_window_minutes=_Value(120), captcha_log_channel=_Value(55))
            store = _history_store(directory)
            guild = SimpleNamespace(id=123)
            channel = SimpleNamespace(id=55, send=AsyncMock())
            bot = SimpleNamespace(get_guild=lambda _: guild, cog_disabled_in_guild=AsyncMock(return_value=False))
            cog = SimpleNamespace(config=SimpleNamespace(guild=lambda _: cfg), _case_store=store, bot=bot,
                                  _get_text_channel_or_thread=lambda _, cid: channel if cid == 55 else None,
                                  _channel_is_private=lambda *_: True)
            owner = groups.JoinwatchGroups(cog)
            await owner.set_raid(guild, True)

            async def join(uid, minute):
                return await owner.observe(SimpleNamespace(id=uid, guild=guild), now=now + timedelta(minutes=minute))

            await join(base - 50 * day, -11)
            await join(base - 40 * day, -10)
            await join(base, 0)
            await join(base + 1, 2)
            self.assertEqual(await join(base + 2, 4), ((base, base + 1, base + 2), False))
            await join(base + 3, 6)
            self.assertEqual(store.raid_until(guild.id), 0)
            channel.send.assert_not_awaited()
            await owner.prune(guild, now=now + timedelta(minutes=7))
            await join(base + 4, 8)
            await owner.publish_raid_notices()
            self.assertEqual(set(store.raid_queue(guild.id)), {base - 40 * day, *range(base, base + 5)})
            self.assertEqual(store.raid_until(guild.id), int(now.timestamp()) + 23 * 60)
            channel.send.assert_awaited_once()
            owner = groups.JoinwatchGroups(cog)
            other = base - 9 * day
            await join(other, 16)
            await join(other + 1, 17)
            self.assertEqual(store.raid_until(guild.id), int(now.timestamp()) + 23 * 60)
            await join(other + 2, 18)
            await join(other + 2, 19)
            await join(base - 20 * day, 32)
            self.assertEqual(store.raid_until(guild.id), int(now.timestamp()) + 33 * 60)
            self.assertEqual(await join(base - 21 * day, 33), ((), False))
            current_deadline = int(now.timestamp()) + 33 * 60
            self.assertEqual(store.expired_raids(int(now.timestamp()) + 23 * 60), set())
            await owner.end_expired_raid(guild, int(now.timestamp()) + 23 * 60)
            channel.send.assert_awaited_once()
            self.assertEqual(store.expired_raids(current_deadline), {guild.id})
            await owner.end_expired_raid(guild, current_deadline)
            await owner.end_expired_raid(guild, current_deadline)
            await owner.set_raid(guild, False)
            await owner.publish_raid_notices()
            self.assertEqual([call.args[0] for call in channel.send.await_args_list],
                             ["# JoinWatch Raid Detected", "# JoinWatch Raid Ended"])
            self.assertEqual(store.raid_queue(guild.id), ())
            self.assertIsNone(store.raid_until(guild.id))

    async def test_raid_uses_its_own_join_window_for_start_backfill_and_extension(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)):
            groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
            now = datetime(2026, 12, 4, tzinfo=timezone.utc)
            base = (int(now.timestamp() * 1000) - 1420070400000) << 22
            guild = SimpleNamespace(id=123)
            cfg = SimpleNamespace(joinwatch_groups_enabled=_Value(True), joinwatch_groups_minimum_accounts=_Value(3),
                                  joinwatch_groups_join_window_minutes=_Value(1440), joinwatch_groups_creation_distance_hours=_Value(1),
                                  joinwatch_raid_threshold=_Value(5), joinwatch_raid_join_window_minutes=_Value(120))
            store = _history_store(directory)
            owner = groups.JoinwatchGroups(SimpleNamespace(config=SimpleNamespace(guild=lambda _: cfg), _case_store=store))
            await owner.set_raid(guild, True)

            async def join(uid, minute):
                return await owner.observe(SimpleNamespace(id=uid, guild=guild), now=now + timedelta(minutes=minute))

            other = base - (86400000 << 22)
            for uid, minute in ((other, -50), (other + 1, -30)):
                await join(uid, minute)
            for index, minute in enumerate((0, 300, 600, 900, 1200)):
                peers, active = await join(base + index, minute)
            self.assertEqual(peers, tuple(range(base, base + 5)))
            self.assertFalse(active)
            self.assertEqual(store.raid_until(guild.id), 0)

            for index, minute in enumerate((1210, 1220, 1230, 1320), start=5):
                await join(base + index, minute)
            self.assertEqual(set(store.raid_queue(guild.id)), set(range(base + 4, base + 9)))
            deadline = int((now + timedelta(minutes=1335)).timestamp())
            self.assertEqual(store.raid_until(guild.id), deadline)
            await join(other + 2, 1333)
            self.assertEqual(store.raid_until(guild.id), deadline)
            await join(base + 9, 1334)
            self.assertEqual(store.raid_until(guild.id), deadline + 14 * 60)

    async def test_disarming_an_active_raid_logs_the_end_once(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)):
            groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
            store = _history_store(directory)
            guild = SimpleNamespace(id=123)
            channel = SimpleNamespace(id=55, send=AsyncMock())
            cfg = SimpleNamespace(captcha_log_channel=_Value(55))
            bot = SimpleNamespace(get_guild=lambda _: guild, cog_disabled_in_guild=AsyncMock(return_value=False))
            cog = SimpleNamespace(bot=bot, config=SimpleNamespace(guild=lambda _: cfg), _case_store=store,
                                  _get_text_channel_or_thread=lambda *_: channel, _channel_is_private=lambda *_: True)
            owner = groups.JoinwatchGroups(cog)
            await owner.set_raid(guild, True)
            store.observe_raid_join(guild.id, 5, observed=1000, earliest=400, backfill_from=400,
                                    extend_until=1900, group_matches=())
            await owner.set_raid(guild, False)
            await owner.set_raid(guild, False)
            channel.send.assert_not_awaited()
            channel.send.side_effect = OSError("delivery interrupted")
            with self.assertLogs(groups.__name__, level="ERROR"):
                await owner.publish_raid_notices()
            channel.send.side_effect = None
            cog._case_store = _history_store(directory)
            await groups.JoinwatchGroups(cog).publish_raid_notices()
            await owner.publish_raid_notices()
            self.assertEqual([call.args[0] for call in channel.send.await_args_list],
                             ["# JoinWatch Raid Detected", "# JoinWatch Raid Detected", "# JoinWatch Raid Ended"])
            self.assertEqual(cog._case_store.pending_raid_notices(), ())

    async def test_observed_joins_survive_owner_restart_and_rejoin_never_inflates_cohort(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)):
                groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
                now = datetime(2026, 10, 3, tzinfo=timezone.utc)
                created = now - timedelta(days=60)
                base = (int(created.timestamp() * 1000) - 1420070400000) << 22
                cfg = SimpleNamespace(joinwatch_groups_enabled=_Value(True),
                                      joinwatch_groups_minimum_accounts=_Value(3),
                                      joinwatch_groups_join_window_minutes=_Value(15),
                                      joinwatch_groups_creation_distance_hours=_Value(6))
                guild = SimpleNamespace(id=123)
                store = _history_store(directory)
                store.record_first_join(guild.id, base + 9, now - timedelta(days=2))
                cog = SimpleNamespace(config=SimpleNamespace(guild=lambda _: cfg), _case_store=store)
                owner = groups.JoinwatchGroups(cog)
                first = SimpleNamespace(id=base, guild=guild)
                second = SimpleNamespace(id=base + 1, guild=guild)
                third = SimpleNamespace(id=base + 2, guild=guild)
                self.assertEqual(await owner.observe(first, now=now), ((), False))
                self.assertEqual(await owner.observe(second, now=now + timedelta(minutes=3)), ((), False))
                restarted = groups.JoinwatchGroups(cog)
                self.assertEqual(await restarted.observe(first, now=now + timedelta(minutes=4)), ((), False))
                matched, _ = await restarted.observe(third, now=now + timedelta(minutes=5))
                self.assertEqual(matched, (base, base + 1, base + 2))
                self.assertNotIn(base + 9, matched)
                self.assertEqual(
                    store.observations_since(guild.id, now - timedelta(minutes=15)),
                    (
                        (base, now.isoformat()),
                        (base + 1, (now + timedelta(minutes=3)).isoformat()),
                        (base + 2, (now + timedelta(minutes=5)).isoformat()),
                    ),
                )
                self.assertEqual(store.get_joinwatch_observation(guild.id, base)["first_joined_at"], now.isoformat())
                self.assertEqual((await restarted.read_history(guild))["import_revision"], 0)

    async def test_observed_join_matches_when_the_clock_has_microseconds(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)):
                groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
                now = datetime(2026, 10, 3, 12, 0, 7, 654321, tzinfo=timezone.utc)
                stored = now.replace(microsecond=0)
                created = stored - timedelta(days=60)
                base = (int(created.timestamp() * 1000) - 1420070400000) << 22
                cfg = SimpleNamespace(joinwatch_groups_enabled=_Value(True),
                                      joinwatch_groups_minimum_accounts=_Value(3),
                                      joinwatch_groups_join_window_minutes=_Value(15),
                                      joinwatch_groups_creation_distance_hours=_Value(6))
                guild = SimpleNamespace(id=123)
                store = _history_store(directory)
                store.record_first_join(guild.id, base, stored)
                store.record_first_join(guild.id, base + 1, stored + timedelta(minutes=3))
                cog = SimpleNamespace(config=SimpleNamespace(guild=lambda _: cfg), _case_store=store)
                owner = groups.JoinwatchGroups(cog)
                trigger = SimpleNamespace(id=base + 2, guild=guild)
                matched, _ = await owner.observe(
                    trigger, now=stored + timedelta(minutes=5, microseconds=80)
                )
                self.assertEqual(matched, (base, base + 1, base + 2))
                self.assertEqual(
                    store.get_joinwatch_observation(guild.id, base + 2)["first_joined_at"],
                    (stored + timedelta(minutes=5)).isoformat(),
                )
