"""Hot listeners read the settings they use and leave JoinWatch member maps alone."""

import asyncio
import copy
import importlib
import logging
import threading
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from tests.harness import (
    DetectionPipelineTestCase,
    _Bot,
    _isolated_honeypot_modules,
    _operational_support,
)


def _red_nested_update(current, defaults):
    """Red's Group.nested_update writes the stored value into the passed default."""
    for key, value in current.items():
        if isinstance(value, Mapping):
            defaults[key] = _red_nested_update(value, defaults.get(key, {}))
        else:
            defaults[key] = copy.deepcopy(value)
    return defaults


_MEMBER_MAPS = (
    "joinwatch_pending_role_assignments",
    "joinwatch_pending_roles",
    "joinwatch_verified_members",
)


class _Store:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *_args):
        return False


class _RecordingGroup:
    def __init__(self, values):
        self.values = values
        self.reads = []
        self.defaults = []
        self.all_calls = 0

    async def all(self):
        self.all_calls += 1
        return self.values

    async def get_raw(self, *keys, default=None):
        """Match Red: a dict default is merged in place, and a non-dict stored value errors."""
        self.reads.append(keys)
        self.defaults.append(default)
        raw = self.values
        for key in keys:
            if not isinstance(raw, dict) or key not in raw:
                return default
            raw = raw[key]
        if isinstance(default, dict):
            return _red_nested_update(raw, default)
        return raw

    def joinwatch_pending_roles(self):
        return _Store(self.values.setdefault("joinwatch_pending_roles", {}))

    def stats(self):
        return _Store(self.values.setdefault("stats", {}))

    def full_map_reads(self):
        return [read for read in self.reads if len(read) == 1 and read[0] in _MEMBER_MAPS]


def _filled_maps():
    return {
        "joinwatch_pending_role_assignments": {"1": {"role_id": 1}},
        "joinwatch_pending_roles": {"2": {"role_id": 2}},
        "joinwatch_verified_members": {"3": {"passed": True}},
    }


class HotConfigReadTests(DetectionPipelineTestCase):
    async def test_disabled_message_returns_before_detection_settings(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog, message, group = self._message_cog(honeypot, {"enabled": False, **_filled_maps()})
                cog._collect_detection_signals = mock.AsyncMock(return_value=())

                await cog.on_message(message)

                cog._collect_detection_signals.assert_not_awaited()
                self.assertEqual(group.reads, [("enabled",)])
                self.assertEqual(group.all_calls, 0)
                self.assertEqual(group.full_map_reads(), [])

    async def test_enabled_message_sees_detection_settings_without_member_maps(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                values = {
                    "enabled": True,
                    "spam_enabled": True,
                    "spam_window_seconds": 7,
                    "honeypot_channels": [400],
                    **_filled_maps(),
                }
                cog, message, group = self._message_cog(honeypot, values)
                seen = {}

                async def collect(_message, guild_settings):
                    seen["settings"] = guild_settings
                    return ()

                cog._collect_detection_signals = collect
                cog._is_protected_member = mock.AsyncMock(return_value=False)

                await cog.on_message(message)

                settings = seen["settings"]
                self.assertTrue(settings.enabled)
                self.assertTrue(settings.spam_enabled)
                self.assertEqual(settings.spam_window_seconds, 7)
                self.assertEqual(settings.honeypot_channels, [400])
                self.assertFalse(hasattr(settings, "joinwatch_verified_members"))
                self.assertFalse(hasattr(settings, "joinwatch_pending_roles"))
                self.assertFalse(hasattr(settings, "joinwatch_pending_role_assignments"))
                self.assertEqual(group.all_calls, 0)
                self.assertEqual(group.full_map_reads(), [])
                self.assertIn(("enabled",), group.reads)
                self.assertIn(("spam_enabled",), group.reads)
                self.assertNotIn(("stats",), group.reads)
                self.assertNotIn(("joinwatch_enabled",), group.reads)
                self.assertNotIn(("gif_detector_enabled",), group.reads)

    async def test_gif_detector_disabled_reads_only_toggle_without_all(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                gif_detector = importlib.import_module("NHCogs.honeypot.gif_detector")
                cog, message, group = self._message_cog(
                    honeypot, {"gif_detector_enabled": False, **_filled_maps()}
                )

                result = await gif_detector._eligible_settings(cog, message)

                self.assertIsNone(result)
                self.assertEqual(group.reads, [("gif_detector_enabled",)])
                self.assertEqual(group.all_calls, 0)
                self.assertEqual(group.full_map_reads(), [])

    async def test_honeypot_on_message_preserves_joinwatch_second_strike_escalation(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                values = {
                    "enabled": True,
                    "action": "review",
                    "fallback_action": "review",
                    "honeypot_channels": [400],
                    "joinwatch_auto_role_id": 77,
                    **_filled_maps(),
                }
                cog, message, group = self._message_cog(honeypot, values)
                message.channel.id = 400
                message.author.roles = [SimpleNamespace(id=77)]
                cog._is_protected_member = mock.AsyncMock(return_value=False)
                captured = {}

                async def process(_message, _guild_settings, signals, **_kwargs):
                    captured["signals"] = signals

                cog._process_detected_message = process

                await cog.on_message(message)

                self.assertEqual(len(captured["signals"]), 1)
                signal = captured["signals"][0]
                self.assertEqual(signal.action, honeypot.ActionIntent.BAN)
                self.assertTrue(signal.metadata["second_strike"])
                self.assertIn(("joinwatch_auto_role_id",), group.reads)
                self.assertEqual(group.all_calls, 0)
                self.assertEqual(group.full_map_reads(), [])

    async def test_gif_detector_enabled_reads_only_gif_keys(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                gif_detector = importlib.import_module("NHCogs.honeypot.gif_detector")
                cog, message, group = self._message_cog(
                    honeypot,
                    {
                        "gif_detector_enabled": True,
                        "gif_detector_channels": [400],
                        **_filled_maps(),
                    },
                )
                message.channel.id = 400
                cog._is_protected_member = mock.AsyncMock(return_value=False)

                result = await gif_detector._eligible_settings(cog, message)

                self.assertIsNotNone(result)
                self.assertEqual(group.all_calls, 0)
                self.assertEqual(group.full_map_reads(), [])
                self.assertNotIn(("stats",), group.reads)
                self.assertNotIn(("joinwatch_enabled",), group.reads)

    async def test_joinwatch_timer_and_member_join_read_only_joinwatch_keys(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                joinwatch = importlib.import_module("NHCogs.honeypot.joinwatch")
                settings_mod = importlib.import_module("NHCogs.honeypot.settings")

                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog.bot.cog_disabled_in_guild = mock.AsyncMock(return_value=False)
                await asyncio.to_thread(cog._case_store.initialize)
                cog._case_store.cutover_source = lambda _gid: "sqlite"
                guild = SimpleNamespace(
                    id=100,
                    get_role=lambda _role_id: None,
                    get_channel=lambda _channel_id: None,
                    get_thread=lambda _thread_id: None,
                )
                cog.bot.guilds = [guild]
                group = _RecordingGroup(
                    {
                        "joinwatch_enabled": True,
                        "joinwatch_captcha_enabled": True,
                        "joinwatch_min_age_hours": 24,
                        **_filled_maps(),
                    }
                )
                cog.config = SimpleNamespace(guild=lambda _guild: group)
                cog._joinwatch_verification = None

                await joinwatch.joinwatch_auto_role_loop(cog)

                loop_keys = {read[0] for read in group.reads}
                self.assertEqual(group.all_calls, 0)
                self.assertEqual(group.full_map_reads(), [])
                self.assertTrue(loop_keys.issubset(settings_mod.JOINWATCH_SETTING_KEYS))

                group.reads.clear()
                member = SimpleNamespace(
                    id=200,
                    guild=guild,
                    bot=False,
                    roles=[],
                    name="Newbie",
                    display_name="Newbie",
                    mention="<@200>",
                    display_avatar=None,
                    created_at=datetime.now(timezone.utc),
                    joined_at=None,
                )
                published = {}

                async def capture_publish(_cog, _guild, incident, *_args, **_kwargs):
                    published["incident"] = incident

                with mock.patch.object(
                    joinwatch.joinwatch_publication,
                    "publish_joinwatch_incident",
                    capture_publish,
                ):
                    await joinwatch._on_member_join_locked(cog, member)

                join_keys = {read[0] for read in group.reads}
                self.assertEqual(group.all_calls, 0)
                self.assertEqual(group.full_map_reads(), [])
                self.assertTrue(join_keys.issubset(settings_mod.JOINWATCH_SETTING_KEYS))
                self.assertTrue(published["incident"]["captcha_enabled"])

    async def test_intent_backlog_queue_reads_only_detector_toggles_without_all(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                intent_backlog = importlib.import_module("NHCogs.honeypot.intent_backlog")
                cog, message, group = self._message_cog(
                    honeypot,
                    {"enabled": False, "gif_detector_enabled": False, **_filled_maps()},
                )
                with mock.patch.object(intent_backlog, "available", return_value=False):
                    queued = await intent_backlog.queue_if_unavailable(cog, message)

                self.assertTrue(queued)
                self.assertEqual(
                    group.reads,
                    [("enabled",), ("gif_detector_enabled",)],
                )
                self.assertEqual(group.all_calls, 0)
                self.assertEqual(group.full_map_reads(), [])

    async def test_member_update_without_a_role_change_reads_no_config(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog, group, before, after = self._member_update(
                    honeypot,
                    _filled_maps(),
                    before_roles=[SimpleNamespace(id=77)],
                    after_roles=[SimpleNamespace(id=77)],
                )
                after.display_name = "renamed"

                await cog.on_member_update(before, after)

                self.assertEqual(group.reads, [])
                self.assertEqual(group.all_calls, 0)

    async def test_removed_restriction_still_clears_that_member(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                values = _filled_maps()
                values["baitrole_enabled"] = False
                cog, group, before, after = self._member_update(
                    honeypot,
                    values,
                    before_roles=[SimpleNamespace(id=77)],
                    after_roles=[],
                )
                await asyncio.to_thread(cog._case_store.initialize)
                await asyncio.to_thread(
                    cog._case_store.upsert,
                    after.guild.id,
                    after.id,
                    "pending_role",
                    {"role_id": 77},
                )

                await cog.on_member_update(before, after)

                self.assertIsNone(
                    await asyncio.to_thread(
                        cog._case_store.get, after.guild.id, after.id, "pending_role"
                    )
                )
                self.assertEqual(group.values["stats"]["joinwatch_auto_roles_cleared"], 1)
                self.assertNotIn(("joinwatch_pending_roles", "200"), group.reads)
                self.assertEqual(group.full_map_reads(), [])
                self.assertEqual(group.all_calls, 0)
                self.assertEqual(
                    group.values["joinwatch_verified_members"],
                    {"3": {"passed": True}},
                )

    async def test_removed_restriction_and_bait_role_both_run(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                bait = SimpleNamespace(id=88)
                values = _filled_maps()
                values.update(
                    baitrole_enabled=True,
                    baitrole_id=bait.id,
                    baitrole_action="ban",
                )
                cog, group, before, after = self._member_update(
                    honeypot,
                    values,
                    before_roles=[SimpleNamespace(id=77)],
                    after_roles=[bait],
                )
                after.guild.me = SimpleNamespace(id=1)
                cog.bot.get_guild = lambda guild_id: after.guild
                after.guild.get_role = lambda role_id: bait if role_id == bait.id else None
                effect = honeypot.ModerationEffectResult(
                    "banned",
                    None,
                    honeypot.detection.EffectStatus.SUCCEEDED,
                )
                cog._execute_action = mock.AsyncMock(return_value=effect)
                cog._is_protected_member = mock.AsyncMock(return_value=False)
                await asyncio.to_thread(cog._case_store.initialize)
                await asyncio.to_thread(
                    cog._case_store.upsert,
                    after.guild.id,
                    after.id,
                    "pending_role",
                    {"role_id": 77},
                )

                await cog.on_member_update(before, after)

                self.assertIsNone(
                    await asyncio.to_thread(
                        cog._case_store.get, after.guild.id, after.id, "pending_role"
                    )
                )
                cog._execute_action.assert_awaited_once()
                self.assertEqual(cog._execute_action.await_args.kwargs["action"], "ban")
                self.assertEqual(group.full_map_reads(), [])
                self.assertEqual(group.all_calls, 0)

    async def test_wave_poll_reads_critical_keys_without_member_maps(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)):
                waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
                group = _RecordingGroup(
                    {"joinwatch_auto_role_id": 77, **_filled_maps()}
                )
                cog = SimpleNamespace(config=SimpleNamespace(guild=lambda _guild: group))
                owner = waves.JoinwatchWaves(cog)
                guild = SimpleNamespace(id=100)

                first = await owner._configuration(guild)
                self.assertEqual(first["joinwatch_auto_role_id"], 77)
                self.assertIs(first["joinwatch_auto_role_enabled"], False)
                self.assertIs(first["dry_run"], False)
                self.assertEqual(
                    [read[0] for read in group.reads],
                    list(waves.CRITICAL_CONFIGURATION),
                )
                self.assertEqual(group.full_map_reads(), [])
                self.assertEqual(group.all_calls, 0)

                group.values["joinwatch_auto_role_id"] = 78
                second = await owner._configuration(guild)

                self.assertNotEqual(first, second)
                self.assertEqual(second["joinwatch_auto_role_id"], 78)
                self.assertEqual(group.all_calls, 0)
                self.assertEqual(group.full_map_reads(), [])

    async def test_guild_settings_do_not_leak_between_guilds(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)):
                settings = importlib.import_module("NHCogs.honeypot.settings")
                stats_default = settings.DEFAULTS["stats"]
                roles_default = settings.DEFAULTS["manual_punishment_roles"]
                stats_before = copy.deepcopy(stats_default)
                roles_before = copy.deepcopy(roles_default)
                first_group = _RecordingGroup(
                    {
                        "stats": {"detections": 4, "leaked": 1},
                        "manual_punishment_roles": {
                            "15": {
                                "role_id": 15,
                                "source_channel_ids": [4],
                                "notification_channel_id": 5,
                            }
                        },
                    }
                )
                first = await settings.read_guild_settings(first_group)
                self.assertEqual(first.stats["detections"], 4)
                self.assertEqual(first.stats["leaked"], 1)
                self.assertEqual(first.manual_punishment_roles[15].role_id, 15)

                second_group = _RecordingGroup({})
                second = await settings.read_guild_settings(second_group)

                self.assertNotIn("leaked", second.stats)
                self.assertEqual(second.stats["detections"], 0)
                self.assertEqual(second.manual_punishment_roles, {})
                self.assertIs(settings.DEFAULTS["stats"], stats_default)
                self.assertEqual(settings.DEFAULTS["stats"], stats_before)
                self.assertIs(settings.DEFAULTS["manual_punishment_roles"], roles_default)
                self.assertEqual(settings.DEFAULTS["manual_punishment_roles"], roles_before)
                self.assertTrue(
                    all(not isinstance(default, (dict, list)) for default in second_group.defaults)
                )

    async def test_stored_null_or_list_mapping_falls_back(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)):
                settings = importlib.import_module("NHCogs.honeypot.settings")
                stats_before = copy.deepcopy(settings.DEFAULTS["stats"])
                for stored in (None, [1, 2]):
                    with self.subTest(stored=stored):
                        group = _RecordingGroup(
                            {"stats": stored, "manual_punishment_roles": stored}
                        )
                        with self.assertLogs("red.Honeypot", level=logging.WARNING) as captured:
                            parsed = await settings.read_guild_settings(group)
                        self.assertEqual(parsed.stats, stats_before)
                        self.assertEqual(parsed.manual_punishment_roles, {})
                        self.assertTrue(any("stats" in message for message in captured.output))
                        self.assertEqual(settings.DEFAULTS["stats"], stats_before)
                        self.assertEqual(settings.DEFAULTS["manual_punishment_roles"], {})

    def _message_cog(self, honeypot, values):
        cog = honeypot.Honeypot(_Bot(), _operational_support())
        cog.bot.cog_disabled_in_guild = mock.AsyncMock(return_value=False)
        cog._message_registry._initialize_sync()
        group = _RecordingGroup(values)
        cog.config = SimpleNamespace(guild=lambda _guild: group)
        message = self._message(honeypot, attachment_count=0)
        return cog, message, group

    def _member_update(self, honeypot, values, *, before_roles, after_roles):
        cog = honeypot.Honeypot(_Bot(), _operational_support())
        cog.bot.cog_disabled_in_guild = mock.AsyncMock(return_value=False)
        guild = SimpleNamespace(id=100, get_role=lambda _role_id: None)
        shared = {
            "id": 200,
            "guild": guild,
            "bot": False,
            "mention": "<@200>",
            "display_name": "User",
            "display_avatar": None,
        }
        before = SimpleNamespace(**shared, roles=before_roles)
        after = SimpleNamespace(**shared, roles=after_roles)
        group = _RecordingGroup(values)
        cog.config = SimpleNamespace(guild=lambda _guild: group)
        return cog, group, before, after

    async def test_hot_settings_cache_skips_repeat_reads_and_invalidates_on_command(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                values = {"enabled": True, "honeypot_channels": [400], **_filled_maps()}
                cog, message, group = self._message_cog(honeypot, values)
                cog._settings_cache_enabled = True
                cog._collect_detection_signals = mock.AsyncMock(return_value=())
                cog._is_protected_member = mock.AsyncMock(return_value=False)

                await cog.on_message(message)
                reads_after_first = len(group.reads)
                self.assertGreater(reads_after_first, 0)

                await cog.on_message(message)
                self.assertEqual(len(group.reads), reads_after_first)

                cog.invalidate_settings_cache(message.guild.id)
                await cog.on_message(message)
                self.assertGreater(len(group.reads), reads_after_first)

    async def test_idle_detection_reconciliation_skips_polling_until_database_changes(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                await asyncio.to_thread(cog._case_store.initialize)

                self.assertTrue(cog._case_store.should_run_reconciliation())
                await cog._run_detection_reconciliation()
                self.assertFalse(cog._case_store.should_run_reconciliation())

                with mock.patch.object(
                    cog, "_run_detection_reconciliation", new=mock.AsyncMock()
                ) as run_reconcile:
                    await cog.detection_reconciliation_loop.function(cog)
                    run_reconcile.assert_not_awaited()

                cog._case_store.record_daily_stat(
                    100, datetime.now(timezone.utc), "detections"
                )
                self.assertTrue(cog._case_store.should_run_reconciliation())

    async def test_joinwatch_wave_tick_skips_sqlite_once_guild_is_idle(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                await asyncio.to_thread(cog._case_store.initialize)
                guild = SimpleNamespace(id=100)

                self.assertIsNone(await cog._joinwatch_waves.tick(guild))
                with mock.patch.object(
                    cog._case_store,
                    "get_joinwatch_waves",
                    side_effect=AssertionError("idle guild should not query SQLite"),
                ):
                    self.assertIsNone(await cog._joinwatch_waves.tick(guild))

    async def test_intent_backlog_skips_sqlite_when_empty_and_wakes_on_enqueue(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                await cog._intent_backlog.initialize()

                with mock.patch.object(
                    cog._intent_backlog,
                    "_due_sync",
                    side_effect=AssertionError("empty backlog should not query SQLite"),
                ):
                    self.assertEqual(await cog._intent_backlog.due(), ())

                await cog._intent_backlog.enqueue(100, 200, 300, now=10)
                items = await cog._intent_backlog.due(now=10)
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0].message_id, 300)

    async def test_inflight_settings_read_cannot_repopulate_cache_after_invalidation(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                values = {"enabled": True, "honeypot_channels": [400], **_filled_maps()}
                cog, message, group = self._message_cog(honeypot, values)
                cog._settings_cache_enabled = True
                started = asyncio.Event()
                resume = asyncio.Event()

                async def slow_loader():
                    started.set()
                    await resume.wait()
                    return True

                first_task = asyncio.create_task(
                    cog._read_cached_hot_settings(message.guild, "enabled_flag", slow_loader)
                )
                await started.wait()
                cog.invalidate_settings_cache(message.guild.id)
                resume.set()
                self.assertIs(await first_task, True)

                fresh_loader = mock.AsyncMock(return_value=False)
                self.assertIs(
                    await cog._read_cached_hot_settings(
                        message.guild, "enabled_flag", fresh_loader
                    ),
                    False,
                )
                fresh_loader.assert_awaited_once()

    async def test_cancelled_enqueue_before_commit_does_not_let_due_go_idle(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                await cog._intent_backlog.initialize()

                entered = threading.Event()
                proceed = threading.Event()
                real_enqueue = cog._intent_backlog._enqueue_sync

                def slow_enqueue(*args):
                    entered.set()
                    proceed.wait(5)
                    return real_enqueue(*args)

                cog._intent_backlog._enqueue_sync = slow_enqueue
                enqueue_task = asyncio.create_task(
                    cog._intent_backlog.enqueue(100, 200, 301, now=10)
                )
                await asyncio.to_thread(entered.wait, 5)
                enqueue_task.cancel()
                await asyncio.sleep(0)
                due_task = asyncio.create_task(cog._intent_backlog.due(now=10))
                await asyncio.sleep(0)
                self.assertFalse(due_task.done())
                proceed.set()
                with self.assertRaises(asyncio.CancelledError):
                    await enqueue_task
                items = await due_task
                self.assertEqual([item.message_id for item in items], [301])

    async def test_cancelled_wave_save_before_commit_does_not_let_tick_go_idle(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                await asyncio.to_thread(cog._case_store.initialize)

                guild = SimpleNamespace(id=100)
                self.assertIsNone(await cog._joinwatch_waves.tick(guild))
                self.assertIn(100, cog._joinwatch_waves._idle_guilds)
                wave_entered = threading.Event()
                wave_proceed = threading.Event()
                real_save = cog._case_store.save_joinwatch_wave

                def slow_save(guild_id, record):
                    wave_entered.set()
                    wave_proceed.wait(5)
                    return real_save(guild_id, record)

                cog._case_store.save_joinwatch_wave = slow_save

                async def save_under_lock():
                    async with cog._joinwatch_waves._lock(guild):
                        await cog._joinwatch_waves._save(
                            guild,
                            {
                                "id": "w1",
                                "status": "running",
                                "configuration": {},
                                "entries": {},
                            },
                        )

                save_task = asyncio.create_task(save_under_lock())
                await asyncio.to_thread(wave_entered.wait, 5)
                save_task.cancel()
                await asyncio.sleep(0)
                tick_task = asyncio.create_task(cog._joinwatch_waves.tick(guild))
                await asyncio.sleep(0)
                self.assertFalse(tick_task.done())
                wave_proceed.set()
                with self.assertRaises(asyncio.CancelledError):
                    await save_task
                await tick_task
                self.assertNotIn(100, cog._joinwatch_waves._idle_guilds)

    async def test_honeypot_unload_closes_all_stores_and_super_even_when_registry_fails(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog._message_registry.close = mock.AsyncMock(
                    side_effect=RuntimeError("flush failed")
                )
                cog._intent_backlog.close = mock.Mock()
                cog._case_store.close = mock.Mock()

                with self.assertRaisesRegex(RuntimeError, "flush failed"):
                    await cog.cog_unload()

                cog._intent_backlog.close.assert_called_once()
                cog._case_store.close.assert_called_once()
                self.assertTrue(cog.base_unloaded)

    async def test_cancelled_honeypot_unload_still_closes_all_stores_and_super(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog._message_registry.open(flush_interval=60.0)
                await cog._message_registry.initialize()
                cog._intent_backlog.open()
                await cog._intent_backlog.initialize()
                cog._case_store.open()
                await asyncio.to_thread(cog._case_store.initialize)

                async with cog._message_registry._lock:
                    unload_task = asyncio.create_task(cog.cog_unload())
                    await asyncio.sleep(0)
                    unload_task.cancel()
                    await asyncio.sleep(0)
                with self.assertRaises(asyncio.CancelledError):
                    await unload_task

                self.assertIsNone(cog._message_registry._db._connection)
                self.assertIsNone(cog._intent_backlog._db._connection)
                self.assertIsNone(cog._case_store._db._connection)
                self.assertTrue(cog.base_unloaded)

    async def test_failed_or_aborted_before_invoke_does_not_disable_settings_cache(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog._settings_cache_enabled = True
                guild = SimpleNamespace(id=100)
                ctx = SimpleNamespace(guild=guild, command=None, command_failed=False)

                # Simulate cog_before_invoke succeeding while Red's global before_invoke fails
                # (so cog_after_invoke is never called).
                await cog.cog_before_invoke(ctx)

                loader = mock.AsyncMock(return_value=True)
                self.assertIs(
                    await cog._read_cached_hot_settings(guild, "enabled_flag", loader),
                    True,
                )
                self.assertIs(
                    await cog._read_cached_hot_settings(guild, "enabled_flag", loader),
                    True,
                )
                loader.assert_awaited_once()

    async def test_reloaded_honeypot_wakes_when_old_instance_writes_late(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                old_cog = honeypot.Honeypot(_Bot(), _operational_support())
                await old_cog._intent_backlog.initialize()
                await asyncio.to_thread(old_cog._case_store.initialize)

                new_cog = honeypot.Honeypot(_Bot(), _operational_support())
                await new_cog._intent_backlog.initialize()
                await asyncio.to_thread(new_cog._case_store.initialize)

                guild = SimpleNamespace(id=100)
                self.assertEqual(await new_cog._intent_backlog.due(now=10), ())
                self.assertIsNone(await new_cog._joinwatch_waves.tick(guild))
                self.assertTrue(new_cog._case_store.refresh_reconciliation_idle())
                self.assertFalse(new_cog._case_store.should_run_reconciliation())

                # Late writes through the old cog instance still wake the reloaded instance
                await old_cog._intent_backlog.enqueue(100, 200, 305, now=10)
                await old_cog._joinwatch_waves._save(
                    guild,
                    {"id": "w-reload", "status": "running", "configuration": {}, "entries": {}},
                )

                items = await new_cog._intent_backlog.due(now=10)
                self.assertEqual([item.message_id for item in items], [305])
                self.assertTrue(new_cog._case_store.should_run_reconciliation())
                with mock.patch.object(
                    new_cog._joinwatch_waves,
                    "_records",
                    wraps=new_cog._joinwatch_waves._records,
                ) as records_spy:
                    new_cog._joinwatch_waves._configuration = mock.AsyncMock(return_value={})
                    new_cog._joinwatch_verification.check_configuration = mock.AsyncMock()
                    await new_cog._joinwatch_waves.tick(guild)
                    records_spy.assert_awaited()

    async def test_cancelled_honeypot_unload_stops_post_ban_sweep_tasks(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                dump_cancelled = asyncio.Event()
                sweep_cancelled = asyncio.Event()

                async def slow_dump():
                    try:
                        await asyncio.sleep(60)
                    except asyncio.CancelledError:
                        dump_cancelled.set()
                        await asyncio.sleep(0.02)
                        raise

                async def slow_sweep():
                    try:
                        await asyncio.sleep(60)
                    except asyncio.CancelledError:
                        sweep_cancelled.set()
                        raise

                dump_task = asyncio.create_task(slow_dump())
                sweep_task = asyncio.create_task(slow_sweep())
                cog._research_dump_jobs[100] = SimpleNamespace(
                    task=dump_task, cancel=dump_task.cancel
                )
                cog._post_ban_sweep_tasks.add(sweep_task)

                unload_task = asyncio.create_task(cog.cog_unload())
                await dump_cancelled.wait()
                unload_task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await unload_task

                self.assertTrue(sweep_cancelled.is_set())
                self.assertTrue(sweep_task.done())
                self.assertTrue(dump_task.done())
                self.assertTrue(cog.base_unloaded)

    async def test_config_write_invalidates_settings_cache_before_command_finishes(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                values = {"enabled": True, "honeypot_channels": [400], **_filled_maps()}
                cog, message, group = self._message_cog(honeypot, values)
                cog._settings_cache_enabled = True

                async def set_enabled(new_value):
                    values["enabled"] = new_value

                group.enabled = SimpleNamespace(set=set_enabled)
                loader = mock.AsyncMock(side_effect=lambda: values["enabled"])

                self.assertIs(
                    await cog._read_cached_hot_settings(message.guild, "enabled_flag", loader),
                    True,
                )
                self.assertEqual(loader.await_count, 1)

                class _StatsContext:
                    async def __aenter__(self):
                        return {}

                    async def __aexit__(self, exc_type, exc, tb):
                        return False

                group.stats = _StatsContext
                async with cog.config.guild(message.guild).stats():
                    pass
                # Updating stats counter does not invalidate cached detection settings
                self.assertIs(
                    await cog._read_cached_hot_settings(message.guild, "enabled_flag", loader),
                    True,
                )
                self.assertEqual(loader.await_count, 1)

                # Writing through cog.config invalidates immediately, before cog_after_invoke
                await cog.config.guild(message.guild).enabled.set(False)
                self.assertIs(
                    await cog._read_cached_hot_settings(message.guild, "enabled_flag", loader),
                    False,
                )
                self.assertEqual(loader.await_count, 2)

    async def test_unloading_cog_ignores_new_post_ban_sweep_tasks(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog._unloading = True
                cog._schedule_post_ban_sweep(SimpleNamespace(id=100), 42)
                self.assertEqual(cog._post_ban_sweep_tasks, set())

    async def test_non_wave_activity_on_one_guild_does_not_wake_other_idle_guilds(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                await asyncio.to_thread(cog._case_store.initialize)
                guild_active = SimpleNamespace(id=100)
                guild_idle = SimpleNamespace(id=200)

                self.assertIsNone(await cog._joinwatch_waves.tick(guild_active))
                self.assertIsNone(await cog._joinwatch_waves.tick(guild_idle))

                # Non-wave write and wave write on guild 100 must not wake guild 200
                await asyncio.to_thread(
                    cog._case_store.record_daily_stat,
                    100,
                    datetime(2026, 11, 29, tzinfo=timezone.utc),
                    "detections",
                )
                await cog._joinwatch_waves._save(
                    guild_active,
                    {"id": "w-100", "status": "running", "configuration": {}, "entries": {}},
                )

                with mock.patch.object(
                    cog._joinwatch_waves,
                    "_records",
                    side_effect=AssertionError("idle guild 200 should not query SQLite"),
                ):
                    self.assertIsNone(await cog._joinwatch_waves.tick(guild_idle))

    async def test_unload_does_not_recancel_already_cancelled_research_dump(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cleanup_started = asyncio.Event()
                allow_cleanup = asyncio.Event()
                finished_cleanly = False

                async def dump_cleaning_up():
                    nonlocal finished_cleanly
                    cleanup_started.set()
                    await allow_cleanup.wait()
                    finished_cleanly = True

                dump_task = asyncio.create_task(dump_cleaning_up())
                await cleanup_started.wait()
                cancel_spy = mock.Mock(wraps=dump_task.cancel)
                dump_task.cancel = cancel_spy
                run = honeypot._ResearchDumpRun(
                    task=dump_task,
                    progress=SimpleNamespace(),
                    cancellation_requested=True,
                )
                cog._research_dump_jobs[100] = run

                unload_task = asyncio.create_task(cog.cog_unload())
                await asyncio.sleep(0)
                allow_cleanup.set()
                await unload_task

                cancel_spy.assert_not_called()
                self.assertTrue(finished_cleanly)

    async def test_unload_preserves_external_cancellation_when_child_finishes_cancelled(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())

                async def child():
                    await asyncio.sleep(60)

                child_task = asyncio.create_task(child())
                cog._daily_stats_task = child_task
                unload_task = asyncio.create_task(cog.cog_unload())
                child_task.add_done_callback(lambda _t: unload_task.cancel())

                with self.assertRaises(asyncio.CancelledError):
                    await unload_task
                self.assertTrue(cog.base_unloaded)

    async def test_closed_captcha_preparation_pool_does_not_spin_fill_worker(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                await cog._joinwatch_verification.preparation.close()
                entries = [((100, 1, "inc-1", 0), [])]
                cog._joinwatch_verification._start_fill(entries)
                self.assertEqual(cog._joinwatch_verification._fill_tasks, set())
                await asyncio.wait_for(
                    cog._joinwatch_verification._fill_preparation(entries),
                    timeout=0.5,
                )

    async def test_cross_reload_config_write_and_all_context_invalidate_new_honeypot_cache(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                values = {"enabled": True, "honeypot_channels": [400], **_filled_maps()}

                class _AllCtx:
                    async def __aenter__(self):
                        return values

                    async def __aexit__(self, exc_type, exc, tb):
                        return False

                async def set_enabled(new_value):
                    values["enabled"] = new_value

                enabled_attr = SimpleNamespace(set=set_enabled)
                group = SimpleNamespace(
                    all=_AllCtx,
                    enabled=enabled_attr,
                    get_attr=lambda name: enabled_attr if name == "enabled" else None,
                )
                shared_config = SimpleNamespace(guild=lambda guild: group)

                old_cog = honeypot.Honeypot(_Bot(), _operational_support())
                new_cog = honeypot.Honeypot(_Bot(), _operational_support())
                old_cog.config = shared_config
                new_cog.config = shared_config
                new_cog._settings_cache_enabled = True
                guild = SimpleNamespace(id=100)
                loader = mock.AsyncMock(side_effect=lambda: values["enabled"])

                self.assertIs(
                    await new_cog._read_cached_hot_settings(guild, "enabled_flag", loader),
                    True,
                )
                # Keyword guild= call on old instance invalidates new instance cache
                await old_cog.config.guild(guild=guild).enabled.set(False)
                self.assertIs(
                    await new_cog._read_cached_hot_settings(guild, "enabled_flag", loader),
                    False,
                )
                # async with group.all() invalidates cache too
                async with old_cog.config.guild(guild).all() as raw:
                    raw["enabled"] = True
                self.assertIs(
                    await new_cog._read_cached_hot_settings(guild, "enabled_flag", loader),
                    True,
                )
                # group.get_attr("enabled").set(...) invalidates cache too
                await old_cog.config.guild(guild).get_attr("enabled").set(False)
                self.assertIs(
                    await new_cog._read_cached_hot_settings(guild, "enabled_flag", loader),
                    False,
                )
                self.assertEqual(loader.await_count, 4)

    async def test_unloading_honeypot_skips_research_dump_and_image_scan(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog._unloading = True
                ctx = SimpleNamespace(
                    guild=SimpleNamespace(id=100, filesize_limit=1024),
                    channel=SimpleNamespace(id=200),
                    send=mock.AsyncMock(),
                )
                await cog._run_research_dump(ctx, [], SimpleNamespace())
                ctx.send.assert_not_awaited()
                self.assertEqual(cog._research_dump_jobs, {})

                imagescan = importlib.import_module("NHCogs.honeypot.imagescan")
                scans = await imagescan._scan_image_attachments(
                    cog,
                    SimpleNamespace(
                        id=1,
                        guild=SimpleNamespace(id=100),
                        attachments=[
                            SimpleNamespace(filename="a.png", content_type="image/png")
                        ],
                    ),
                    (),
                    10,
                    stop_after_match=True,
                )
                self.assertEqual(scans, ())
                self.assertEqual(cog._initial_image_scan_tasks, set())

    async def test_first_unload_cancel_during_dump_cleanup_waits_for_cleanup_and_updates_status(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog.bot.user = SimpleNamespace(id=999)
                cog._channel_is_private = mock.Mock(return_value=True)
                status_updates: list[str] = []

                async def record_status(_ctx, _msg, _prog, _started, status):
                    status_updates.append(status)

                cog._research_dump_update_status = record_status
                cleanup_entered = threading.Event()
                allow_cleanup = threading.Event()
                cleanup_finished = threading.Event()

                class _PausingTempDir:
                    def __init__(self, **_kwargs):
                        self.name = directory

                    def cleanup(self):
                        cleanup_entered.set()
                        allow_cleanup.wait(5)
                        cleanup_finished.set()

                ctx = SimpleNamespace(
                    guild=SimpleNamespace(id=100, filesize_limit=1024),
                    channel=SimpleNamespace(id=200),
                    send=mock.AsyncMock(return_value=SimpleNamespace(edit=mock.AsyncMock())),
                )
                fake_result = SimpleNamespace(archives=(), complete=True, failures=())
                with (
                    mock.patch.object(honeypot, "TemporaryDirectory", _PausingTempDir),
                    mock.patch.object(
                        honeypot.research_export,
                        "dump_channels",
                        new=mock.AsyncMock(return_value=fake_result),
                    ),
                ):
                    dump_task = asyncio.create_task(
                        cog._run_research_dump(ctx, [], SimpleNamespace())
                    )
                    await asyncio.to_thread(cleanup_entered.wait, 5)
                    unload_task = asyncio.create_task(cog.cog_unload())
                    await asyncio.sleep(0.02)
                    self.assertFalse(unload_task.done())
                    allow_cleanup.set()
                    await unload_task
                    await dump_task

                self.assertTrue(cleanup_finished.is_set())
                self.assertEqual(status_updates, ["complete"])
