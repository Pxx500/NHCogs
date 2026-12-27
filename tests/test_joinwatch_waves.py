"""Frozen historical waves delegate all punishment effects to JoinWatch."""

import asyncio
import copy
import importlib
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from tests.harness import SQLiteLiveMap, _isolated_honeypot_modules, _OverviewEmbed


class _Value:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self

    def __await__(self):
        async def read():
            return copy.deepcopy(self.value)
        return read().__await__()

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *_args):
        return False

    async def set(self, value):
        self.value = copy.deepcopy(value)


class _Lifecycle:
    def __init__(self):
        self.entries = {}
        self.prepared = set()
        self.releases = []

    async def check_configuration(self, guild):
        return None

    async def cancel_wave_preparation(self, guild, wave_id):
        # This fake prepares and activates immediately, so it has no abandoned queue.
        return 0

    async def eligibility(self, member):
        return SimpleNamespace(status="active" if member.id in self.entries else "eligible")

    async def eligibility_many(self, members):
        return {member.id: await self.eligibility(member) for member in members}

    async def prepare_enrollment(self, member, **kwargs):
        self.prepared.add(member.id)
        return SimpleNamespace(status="ready", incident_id=str(member.id))

    async def enroll_prepared(self, member, **kwargs):
        if member.id not in self.prepared:
            raise AssertionError("Restrictions must wait for both questions")
        self.entries[member.id] = {"incident_id": str(member.id), "wave_id": kwargs["wave_id"],
                                   "source": "wave", "ready": True, "role_id": 77}
        member.roles.append(SimpleNamespace(id=77))
        return SimpleNamespace(status="enrolled", incident_id=str(member.id))

    async def inspect(self, member):
        return self.entries.get(member.id)

    async def inspect_id(self, guild, user_id):
        return self.entries.get(user_id)

    async def release_id(self, guild, user_id, **kwargs):
        return await self.release(SimpleNamespace(id=user_id), **kwargs)

    async def release(self, member, *, incident_id, outcome):
        self.releases.append((member.id, incident_id, outcome))
        self.entries.pop(member.id, None)
        return SimpleNamespace(status="released")


class _AuxiliaryStore:
    def __init__(self, history):
        self.history = copy.deepcopy(history)
        self.waves = {}

    def get_joinwatch_history(self, guild_id):
        return copy.deepcopy(self.history)

    def save_joinwatch_history(self, guild_id, history):
        self.history = copy.deepcopy(history)

    def all_observations(self, guild_id):
        return copy.deepcopy(self.history)

    def get_joinwatch_waves(self, guild_id):
        return copy.deepcopy(self.waves)

    def save_joinwatch_wave(self, guild_id, record):
        self.waves[record["id"]] = copy.deepcopy(record)

    def delete_joinwatch_wave(self, guild_id, wave_id):
        self.waves.pop(wave_id, None)

    def clear_joinwatch_auxiliary(self, guild_id):
        self.history = {"version": 1, "revision": 0, "import_revision": 0,
                        "sources": [], "observations": {}}
        self.waves.clear()


def _fixture(groups, count=7):
    now = datetime(2026, 10, 3, tzinfo=timezone.utc)
    created = now - timedelta(days=60)
    base = (int(created.timestamp() * 1000) - 1420070400000) << 22
    ids = [base + offset for offset in range(count)]
    history = groups.empty_history()
    history["sources"] = [{
        "source": "test archive",
        "generated_at": "2026-10-02T00:00:00+00:00",
        "range_start": "2026-10-01T00:00:00+00:00",
        "range_end": "2026-10-02T00:00:00+00:00",
        "complete": True,
    }]
    history["observations"] = {str(uid): {"first_joined_at": (now - timedelta(days=1) + timedelta(minutes=i)).isoformat(),
                                         "imported": True} for i, uid in enumerate(ids)}
    sent = []

    async def send(content, **kwargs):
        sent.append((content, kwargs))
        return SimpleNamespace(id=999)

    cfg = SimpleNamespace(joinwatch_pending_roles=_Value({}))
    configuration = {"joinwatch_auto_role_id": 77, "captcha_channel": 88,
                     "captcha_panel_message_id": 99, "captcha_panel_channel_id": 88}

    async def all_config():
        return configuration

    async def get_raw(*keys, default=None):
        raw = configuration
        for key in keys:
            if not isinstance(raw, dict) or key not in raw:
                return default
            raw = raw[key]
        return raw

    cfg.all = all_config
    cfg.get_raw = get_raw
    guild = SimpleNamespace(id=123)
    members = {uid: SimpleNamespace(id=uid, guild=guild, bot=False, roles=[]) for uid in ids}
    guild.get_member = members.get
    guild.get_channel = lambda channel_id: SimpleNamespace(id=channel_id, send=send)
    lifecycle = _Lifecycle()
    cog = SimpleNamespace(bot=SimpleNamespace(), config=SimpleNamespace(guild=lambda _: cfg),
                          _joinwatch_verification=lifecycle, _case_store=_AuxiliaryStore(history))
    return cog, guild, cfg, lifecycle, ids, now, sent, configuration


def _wave_message(cog):
    channel = SimpleNamespace(id=50)
    message = SimpleNamespace(channel=channel, id=60, edit=AsyncMock())
    channel.get_partial_message = Mock(return_value=message)
    cog._get_text_channel_or_thread = lambda guild, channel_id: channel if channel_id == channel.id else None
    cog._channel_is_private = Mock(return_value=True)
    cog._wave_render_state = {}
    return message


def _click(guild, message):
    return SimpleNamespace(
        guild=guild, channel=message.channel, message=message, user=SimpleNamespace(id=42),
        permissions=SimpleNamespace(manage_messages=True), response=SimpleNamespace(defer=AsyncMock()),
        edit_original_response=AsyncMock(), followup=SimpleNamespace(send=AsyncMock()),
    )


def _button_ids(view):
    return [button.custom_id for button in view.children]


def _real_lifecycle_fixture(honeypot, groups, directory, *, count=3):
    verification = importlib.import_module("NHCogs.honeypot.joinwatch_verification")
    cog, guild, cfg, _, ids, now, sent, configuration = _fixture(groups, count=count)
    cfg.joinwatch_pending_role_assignments = _Value({})
    cfg.joinwatch_verified_members = _Value({})
    configuration["joinwatch_auto_role_timer_minutes"] = 60

    async def all_config():
        return {**configuration, "joinwatch_pending_roles": cfg.joinwatch_pending_roles.value,
                "joinwatch_pending_role_assignments": cfg.joinwatch_pending_role_assignments.value,
                "joinwatch_verified_members": cfg.joinwatch_verified_members.value}

    async def get_raw(*keys, default=None):
        raw = await cfg.all()
        for key in keys:
            if not isinstance(raw, dict) or key not in raw:
                return copy.deepcopy(default)
            raw = raw[key]
        return copy.deepcopy(raw)

    cfg.all = all_config
    cfg.get_raw = get_raw
    role = SimpleNamespace(id=77)
    guild.get_role = lambda value: role if value == 77 else None
    members = {uid: guild.get_member(uid) for uid in ids}
    for member in members.values():
        member.add_roles = AsyncMock(side_effect=lambda role, member=member, **_kwargs: member.roles.append(role))
        member.remove_roles = AsyncMock(side_effect=lambda role, member=member, **_kwargs: member.roles.remove(role))
    cog._support = SimpleNamespace(config=SimpleNamespace(get_raw=AsyncMock(return_value={})))
    cog.bot = SimpleNamespace(guilds=[guild], get_cog=lambda _name: None, uptime=now.replace(tzinfo=None))
    cog._is_protected_member = AsyncMock(return_value=False)
    cog._punitive_effect_allowed = AsyncMock(return_value=True)
    cog._missing_role_assignment_permission = Mock(return_value=None)
    cog._get_text_channel_or_thread = Mock(return_value=None)
    cog._get_member_or_fetch = AsyncMock(side_effect=lambda guild, uid: guild.get_member(uid))
    history = cog._case_store.all_observations(guild.id)
    cog._case_store = honeypot.DetectionCaseStore(Path(directory) / "wave.sqlite")
    cog._case_store.initialize()
    cfg.joinwatch_pending_roles = _Value(SQLiteLiveMap(cog._case_store, guild.id, "pending_role"))
    cfg.joinwatch_pending_role_assignments = _Value(
        SQLiteLiveMap(cog._case_store, guild.id, "pending_assignment")
    )
    cfg.joinwatch_verified_members = _Value(SQLiteLiveMap(cog._case_store, guild.id, "verified"))
    if history["observations"]:
        cog._case_store.import_observations(guild.id, history)
    lifecycle = verification.JoinwatchVerification(cog)
    # Fake only the Discord readiness check. Enrollment and release use the real owner.
    lifecycle.check_configuration = AsyncMock()
    cog._joinwatch_verification = lifecycle
    return cog, guild, cfg, lifecycle, ids, now, sent, members, role


class JoinwatchWaveTests(unittest.IsolatedAsyncioTestCase):
    async def test_restore_updates_visible_controls_and_continues_after_an_edit_failure(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
            waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
            cog, guild, _, lifecycle, _, now, _, _ = _fixture(groups)
            owner = cog._joinwatch_waves = waves.JoinwatchWaves(cog)
            message = _wave_message(cog)
            cog.bot.guilds = [guild]
            cog.bot.wait_until_red_ready = AsyncMock()
            cog.bot.add_view = Mock()
            cog._joinwatch_wave_edits = set()
            cog._support = SimpleNamespace(schedule_error=Mock())
            lifecycle.restore = AsyncMock()
            criteria = groups.GroupCriteria(3, 15, 6)
            first = await owner.preview(guild, criteria, 42, now=now)
            wave_id = first["id"]
            await owner.confirm(guild, wave_id, 42, True, now=now)
            await owner.attach_message(guild, wave_id, message.channel.id, message.id)
            other = await owner.preview(guild, criteria, 42, now=now)
            await owner.attach_message(guild, other["id"], message.channel.id, 61)

            approved = importlib.import_module("NHCogs.approved_guilds")
            with (
                patch.object(approved, "APPROVED_GUILD_IDS", {guild.id}),
                patch.object(hp.discord, "Embed", _OverviewEmbed),
                patch.object(hp.joinwatch_commands, "WAVE_RESTORE_RETRY_DELAYS", (0, 0)),
            ):
                message.edit.side_effect = [ConnectionError("edit failed"), None]
                await hp.Honeypot._restore_joinwatch(cog)
                self.assertEqual([call.kwargs["message_id"] for call in cog.bot.add_view.call_args_list], [60, 61])
                self.assertEqual(len(cog._joinwatch_wave_edits), 1)
                await asyncio.gather(*cog._joinwatch_wave_edits)
                self.assertFalse(cog._joinwatch_wave_edits)
                cog._support.schedule_error.assert_called_once()
                self.assertEqual(message.edit.await_count, 2)
                self.assertEqual((await owner.status(guild, wave_id))["status"], "paused")
                message.edit.side_effect = None
                message.channel.get_partial_message.assert_called_with(message.id)
                edit = message.edit.await_args.kwargs
                self.assertIn("State: paused", edit["embed"].description)
                self.assertFalse(edit["allowed_mentions"].users)
                ids = [f"honeypot:wave:{wave_id}:{action}" for action in ("resume", "rollback")]
                self.assertEqual(_button_ids(edit["view"]), ids)
                self.assertIs(edit["view"], cog.bot.add_view.call_args_list[-2].args[0])
                self.assertFalse(await edit["view"].interaction_check(SimpleNamespace(guild_id=999)))
                await edit["view"].children[0].callback(_click(guild, message))
                self.assertEqual((await owner.status(guild, wave_id))["status"], "running")
                self.assertEqual(_button_ids(message.edit.await_args.kwargs["view"])[0], f"honeypot:wave:{wave_id}:pause")

    async def test_wave_error_refreshes_paused_controls_without_repeating_actions(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
            waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
            approved = importlib.import_module("NHCogs.approved_guilds")
            for failure in ("check_configuration", "prepare_enrollment"):
                with self.subTest(failure=failure):
                    cog, guild, _, lifecycle, _, now, sent, _ = _fixture(groups, count=3)
                    owner = cog._joinwatch_waves = waves.JoinwatchWaves(cog)
                    message = _wave_message(cog)
                    cog.bot.guilds = [guild]
                    cog._joinwatch_wave_edits = set()
                    cog._joinwatch_last_prune = {guild.id: datetime.now(timezone.utc)}
                    cog._support = SimpleNamespace(report_operational_error=AsyncMock())
                    preview = await owner.preview(guild, groups.GroupCriteria(3, 15, 6), 42, now=now)
                    wave_id = preview["id"]
                    await owner.confirm(guild, wave_id, 42, True, now=now)
                    await owner.attach_message(guild, wave_id, message.channel.id, message.id)
                    with (
                        patch.object(approved, "APPROVED_GUILD_IDS", {guild.id}),
                        patch.object(hp.discord, "Embed", _OverviewEmbed),
                        patch.object(lifecycle, failure, side_effect=ConnectionError("offline")) as action,
                    ):
                        await hp.Honeypot.joinwatch_wave_loop.function(cog)
                        await asyncio.gather(*cog._joinwatch_wave_edits)
                        await hp.Honeypot.joinwatch_wave_loop.function(cog)
                    action.assert_awaited_once()
                    cog._support.report_operational_error.assert_awaited_once()
                    self.assertEqual(sent, [])
                    message.edit.assert_awaited_once()
                    edit = message.edit.await_args.kwargs
                    self.assertIn("State: paused", edit["embed"].description)
                    self.assertEqual(_button_ids(edit["view"])[0], f"honeypot:wave:{wave_id}:resume")

    async def test_completed_wave_refreshes_controls_after_failed_edit_and_restart(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
            waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
            cog, guild, _, lifecycle, _, now, sent, _ = _fixture(groups, count=3)
            owner = cog._joinwatch_waves = waves.JoinwatchWaves(cog)
            message = _wave_message(cog)
            cog.bot.guilds = [guild]
            cog.bot.wait_until_red_ready = AsyncMock()
            cog.bot.add_view = Mock()
            cog._joinwatch_wave_edits = set()
            cog._joinwatch_last_prune = {guild.id: datetime.now(timezone.utc)}
            cog._support = SimpleNamespace(schedule_error=Mock(), report_operational_error=AsyncMock())
            lifecycle.restore = AsyncMock()
            preview = await owner.preview(guild, groups.GroupCriteria(3, 15, 6), 42, now=now)
            wave_id = preview["id"]
            await owner.confirm(guild, wave_id, 42, True, now=now)
            await owner.attach_message(guild, wave_id, message.channel.id, message.id)
            approved = importlib.import_module("NHCogs.approved_guilds")
            with (
                patch.object(approved, "APPROVED_GUILD_IDS", {guild.id}),
                patch.object(hp.discord, "Embed", _OverviewEmbed),
                patch.object(hp.joinwatch_commands, "WAVE_RESTORE_RETRY_DELAYS", (0,)),
            ):
                for restoring in (False, True):
                    with self.subTest(restoring=restoring):
                        message.edit.reset_mock()
                        message.edit.side_effect = [ConnectionError("edit failed"), None]
                        if restoring:
                            await hp.Honeypot._restore_joinwatch(cog)
                        else:
                            await hp.Honeypot.joinwatch_wave_loop.function(cog)
                        await asyncio.gather(*cog._joinwatch_wave_edits)
                        self.assertEqual((await owner.status(guild, wave_id))["status"], "completed")
                        self.assertEqual(len(sent), 1)
                        self.assertEqual(message.edit.await_count, 2)
                        edit = message.edit.await_args.kwargs
                        self.assertIn("State: completed", edit["embed"].description)
                        self.assertEqual(_button_ids(edit["view"]), [
                            f"honeypot:wave:{wave_id}:rollback", f"honeypot:wave:{wave_id}:finish"
                        ])
                        self.assertFalse(await edit["view"].interaction_check(SimpleNamespace(guild_id=999)))

    async def test_missing_wave_panel_is_forgotten_across_restarts_without_losing_the_wave(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
            waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
            cog, guild, _, lifecycle, _, now, _, _, _ = _real_lifecycle_fixture(hp, groups, directory)
            owner = cog._joinwatch_waves = waves.JoinwatchWaves(cog)
            message = _wave_message(cog)
            cog.bot.wait_until_red_ready = AsyncMock()
            cog.bot.add_view = Mock()
            cog._joinwatch_wave_edits = set()
            cog._support = SimpleNamespace(schedule_error=Mock())
            lifecycle.restore = AsyncMock()
            preview = await owner.preview(guild, groups.GroupCriteria(3, 15, 6), 42, now=now)
            wave_id = preview["id"]
            await owner.confirm(guild, wave_id, 42, True, now=now)
            guild.get_member = Mock(return_value=None)  # Candidates left before the wave ran
            completed = await owner.tick(guild, now=now)
            self.assertEqual(completed["status"], "completed")
            await owner.attach_message(guild, wave_id, message.channel.id, message.id)
            missing = hp.discord.NotFound()
            missing.code = 10008
            message.edit.side_effect = missing
            approved = importlib.import_module("NHCogs.approved_guilds")
            with (
                patch.object(approved, "APPROVED_GUILD_IDS", {guild.id}),
                patch.object(hp.discord, "Embed", _OverviewEmbed),
                patch.object(hp.joinwatch_commands, "WAVE_RESTORE_RETRY_DELAYS", (0,)),
            ):
                await hp.Honeypot._restore_joinwatch(cog)
                await asyncio.gather(*cog._joinwatch_wave_edits)
                cog._case_store.close()
                cog._case_store = hp.DetectionCaseStore(Path(directory) / "wave.sqlite")
                cog._case_store.initialize()
                cog._joinwatch_waves = waves.JoinwatchWaves(cog)
                await hp.Honeypot._restore_joinwatch(cog)
                await asyncio.gather(*cog._joinwatch_wave_edits)
                saved = await cog._joinwatch_waves.status(guild, wave_id)
                cog._case_store.close()
            message.edit.assert_awaited_once()
            cog._support.schedule_error.assert_not_called()
            cog.bot.add_view.assert_called_once()
            self.assertTrue(cog.bot.add_view.call_args.args[0].is_finished())
            self.assertEqual(saved, completed)

    async def test_missing_wave_panel_does_not_detach_a_replacement_or_hide_other_errors(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
            waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
            cog, guild, _, _, _, now, _, _, _ = _real_lifecycle_fixture(hp, groups, directory)
            owner = cog._joinwatch_waves = waves.JoinwatchWaves(cog)
            message = _wave_message(cog)
            preview = await owner.preview(guild, groups.GroupCriteria(3, 15, 6), 42, now=now)
            wave_id = preview["id"]
            await owner.confirm(guild, wave_id, 42, True, now=now)
            await owner.attach_message(guild, wave_id, message.channel.id, message.id)
            running = await owner.status(guild, wave_id)
            unknown_channel = hp.discord.NotFound()
            unknown_channel.code = 10003

            async def replace_during_edit(**kwargs):
                await owner.attach_message(guild, wave_id, message.channel.id, 61)
                missing = hp.discord.NotFound()
                missing.code = 10008
                raise missing

            with patch.object(hp.discord, "Embed", _OverviewEmbed):
                message.edit.side_effect = unknown_channel
                with self.assertRaises(hp.discord.NotFound):
                    await hp.joinwatch_commands.update_wave_message(cog, guild, running)
                self.assertEqual(await owner.status(guild, wave_id), running)
                message.edit.side_effect = replace_during_edit
                await hp.joinwatch_commands.update_wave_message(cog, guild, running)
                self.assertEqual(await owner.status(guild, wave_id), {**running, "message_id": 61})
                await hp.joinwatch_commands.update_wave_message(cog, guild, running)
                self.assertEqual(message.edit.await_count, 2)
            cog._case_store.close()

    async def test_restore_retries_channel_cache_misses_before_and_at_admission(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
            waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
            cog, guild, _, _, _, now, _, _ = _fixture(groups)
            owner = cog._joinwatch_waves = waves.JoinwatchWaves(cog)
            message = _wave_message(cog)
            channel = message.channel
            cog.bot.guilds = [guild]
            cog._support = SimpleNamespace(schedule_error=Mock())
            preview = await owner.preview(guild, groups.GroupCriteria(3, 15, 6), 42, now=now)
            await owner.confirm(guild, preview["id"], 42, True, now=now)
            await owner.attach_message(guild, preview["id"], channel.id, message.id)
            (paused,) = await owner.restore(guild)
            self.assertIsNone(await owner.tick(guild, now=now))
            view = hp.joinwatch_commands.WaveControlView(cog, paused)
            approved = importlib.import_module("NHCogs.approved_guilds")
            with (
                patch.object(approved, "APPROVED_GUILD_IDS", {guild.id}),
                patch.object(hp.discord, "Embed", _OverviewEmbed),
                patch.object(hp.joinwatch_commands, "WAVE_RESTORE_RETRY_DELAYS", (0, 0)),
            ):
                for stage, lookups in (
                    ("before scheduling", [None, channel, channel]),
                    ("at admission", [channel, None, channel, channel]),
                ):
                    with self.subTest(stage=stage):
                        message.edit.reset_mock()
                        cog._get_text_channel_or_thread = Mock(side_effect=lookups)
                        await hp.joinwatch_commands.restore_wave_message(cog, guild.id, paused, view)
                        message.edit.assert_awaited_once()
                        self.assertIs(message.edit.await_args.kwargs["view"], view)
                        self.assertEqual(cog._get_text_channel_or_thread.call_count, len(lookups))

                message.edit.reset_mock()
                cog._get_text_channel_or_thread = Mock(return_value=None)
                cog._support.schedule_error.reset_mock()
                await hp.joinwatch_commands.restore_wave_message(cog, guild.id, paused, view)
                self.assertEqual(cog._get_text_channel_or_thread.call_count, 3)
                self.assertEqual(cog._support.schedule_error.call_count, 2)
                message.edit.assert_not_awaited()

    async def test_restore_retries_recheck_wave_controls_and_private_message_at_admission(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
            waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
            cog, guild, _, _, _, now, _, _ = _fixture(groups)
            owner = cog._joinwatch_waves = waves.JoinwatchWaves(cog)
            message = _wave_message(cog)
            cog.bot.guilds = [guild]
            cog._support = SimpleNamespace(schedule_error=Mock())
            preview = await owner.preview(guild, groups.GroupCriteria(3, 15, 6), 42, now=now)
            wave_id = preview["id"]
            await owner.confirm(guild, wave_id, 42, True, now=now)
            await owner.attach_message(guild, wave_id, message.channel.id, message.id)
            paused = await owner.pause(guild, wave_id, 42, True)
            view = hp.joinwatch_commands.WaveControlView(cog, paused)
            approved = importlib.import_module("NHCogs.approved_guilds")

            async def fail_then_resume(**kwargs):
                if message.edit.await_count == 1:
                    await owner.resume(guild, wave_id, 42, True)
                    raise ConnectionError("edit failed")

            with (
                patch.object(approved, "APPROVED_GUILD_IDS", {guild.id}),
                patch.object(hp.discord, "Embed", _OverviewEmbed),
                patch.object(hp.joinwatch_commands, "WAVE_RESTORE_RETRY_DELAYS", (0, 0)),
            ):
                message.edit.side_effect = fail_then_resume
                await hp.joinwatch_commands.restore_wave_message(cog, guild.id, paused, view)
                self.assertEqual(message.edit.await_count, 2)
                edit = message.edit.await_args.kwargs
                self.assertIn("State: running", edit["embed"].description)
                self.assertEqual(_button_ids(edit["view"])[0], f"honeypot:wave:{wave_id}:pause")
                self.assertFalse(await edit["view"].interaction_check(SimpleNamespace(guild_id=999)))

                await owner.pause(guild, wave_id, 42, True)
                message.edit.reset_mock()
                message.edit.side_effect = ConnectionError("edit failed")
                await hp.joinwatch_commands.restore_wave_message(cog, guild.id, paused, view)
                self.assertEqual(message.edit.await_count, 3)

                message.edit.reset_mock()
                cog._channel_is_private.reset_mock()
                cog._channel_is_private.side_effect = [True, True, True, False]
                await hp.joinwatch_commands.restore_wave_message(cog, guild.id, paused, view)
                message.edit.assert_awaited_once()
                self.assertEqual(cog._channel_is_private.call_count, 4)

                message.edit.reset_mock()
                cog._channel_is_private.side_effect = None
                await owner.attach_message(guild, wave_id, message.channel.id, 61)
                await hp.joinwatch_commands.restore_wave_message(cog, guild.id, paused, view)
                message.edit.assert_not_awaited()

    async def test_resume_invalidates_rollback_before_the_next_batch(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
            waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
            cog, guild, _, lifecycle, ids, now, _, _ = _fixture(groups)
            owner = cog._joinwatch_waves = waves.JoinwatchWaves(cog)
            message = _wave_message(cog)
            preview = await owner.preview(guild, groups.GroupCriteria(3, 15, 6), 42, now=now)
            wave_id = preview["id"]
            await owner.confirm(guild, wave_id, 42, True, now=now)
            running = await owner.tick(guild, now=now)
            click = _click(guild, message)
            with patch.object(hp.discord, "Embed", _OverviewEmbed):
                await hp.joinwatch_commands.WaveControlView(cog, running).children[1].callback(click)
                prompt = click.edit_original_response.await_args.kwargs
                self.assertIn("5 accounts", prompt["content"])
                paused = message.edit.await_args.kwargs["view"]
                self.assertEqual(_button_ids(paused)[0], f"honeypot:wave:{wave_id}:resume")
                await paused.children[0].callback(click)
                self.assertNotIn("rollback", await owner.status(guild, wave_id))
                completed = await owner.tick(guild, now=now + timedelta(seconds=10))
                self.assertEqual(completed["status"], "completed")
                ephemeral = _click(guild, SimpleNamespace(channel=message.channel, edit=AsyncMock()))
                await prompt["view"].children[0].callback(ephemeral)
                response = ephemeral.edit_original_response.await_args.kwargs
                self.assertIn("expired or changed", response["content"])
                self.assertIsNone(response["view"])
                self.assertEqual(set(lifecycle.entries), set(ids))
                self.assertEqual(lifecycle.releases, [])
                self.assertEqual((await owner.status(guild, wave_id))["status"], "completed")

    async def test_rollback_cancel_and_confirmation_only_consume_the_current_prompt(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
            waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
            cog, guild, _, lifecycle, _, now, _, _ = _fixture(groups)
            owner = cog._joinwatch_waves = waves.JoinwatchWaves(cog)
            message = _wave_message(cog)
            preview = await owner.preview(guild, groups.GroupCriteria(3, 15, 6), 42, now=now)
            wave_id = preview["id"]
            await owner.confirm(guild, wave_id, 42, True, now=now)
            running = await owner.tick(guild, now=now)
            click = _click(guild, message)
            ephemeral = _click(guild, SimpleNamespace(channel=message.channel, edit=AsyncMock()))

            async def open_prompt(view):
                await view.children[1].callback(click)
                return click.edit_original_response.await_args.kwargs["view"]

            with patch.object(hp.discord, "Embed", _OverviewEmbed):
                first = await open_prompt(hp.joinwatch_commands.WaveControlView(cog, running))
                second = await open_prompt(message.edit.await_args.kwargs["view"])
                await first.children[1].callback(ephemeral)
                self.assertIn("expired or changed", ephemeral.edit_original_response.await_args.kwargs["content"])
                message.edit.reset_mock()
                await second.children[1].callback(ephemeral)
                self.assertEqual(ephemeral.edit_original_response.await_args.kwargs["content"], "Rollback cancelled")
                message.edit.assert_awaited_once()
                paused = message.edit.await_args.kwargs["view"]
                self.assertEqual(_button_ids(paused)[0], f"honeypot:wave:{wave_id}:resume")
                await second.children[0].callback(ephemeral)
                self.assertIn("expired or changed", ephemeral.edit_original_response.await_args.kwargs["content"])
                self.assertEqual(lifecycle.releases, [])
                final = await open_prompt(paused)
                await final.children[0].callback(ephemeral)
                self.assertIsNone(ephemeral.edit_original_response.await_args.kwargs["view"])
                ephemeral.message.edit.assert_not_awaited()
                self.assertEqual(len(lifecycle.releases), 5)
                self.assertEqual(_button_ids(message.edit.await_args.kwargs["view"]), [])
                embed = message.edit.await_args.kwargs["embed"]
                self.assertIn("State: rolled_back", embed.description)
                self.assertIn("Invitations sent: 5", embed.fields[-1].value)
                self.assertIn("Pending: 0", embed.fields[-1].value)
                with self.assertRaises(ValueError):
                    await owner.rollback_preview(guild, wave_id, 42, True)

    async def test_failed_rollback_prompt_still_refreshes_the_private_progress_message(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
            waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
            cog, guild, _, _, _, now, _, _ = _fixture(groups)
            owner = cog._joinwatch_waves = waves.JoinwatchWaves(cog)
            message = _wave_message(cog)
            preview = await owner.preview(guild, groups.GroupCriteria(3, 15, 6), 42, now=now)
            running = await owner.confirm(guild, preview["id"], 42, True, now=now)
            click = _click(guild, message)
            click.edit_original_response.side_effect = ConnectionError("interaction lost")
            with patch.object(hp.discord, "Embed", _OverviewEmbed):
                with self.assertRaises(ConnectionError):
                    await hp.joinwatch_commands.WaveControlView(cog, running).children[1].callback(click)
                self.assertIn("State: paused", message.edit.await_args.kwargs["embed"].description)
                message.edit.reset_mock()
                await owner.attach_message(guild, running["id"], message.channel.id, message.id)
                stale = {**running, "channel_id": message.channel.id, "message_id": message.id}
                cog._channel_is_private.side_effect = [True, False]
                await hp.joinwatch_commands.update_wave_message(cog, guild, stale)
                message.edit.assert_not_awaited()

    async def test_resume_reconciles_saved_failed_enrollment_without_replaying_the_role(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
            waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
            cog, guild, _, lifecycle, ids, now, _, members, role = _real_lifecycle_fixture(
                honeypot, groups, directory, count=3
            )
            owner = waves.JoinwatchWaves(cog)
            record = await owner.preview(guild, groups.GroupCriteria(3, 15, 6), 42, now=now)
            record = await owner.confirm(guild, record["id"], 42, True, now=now)
            uid = ids[1]
            record.update(status="paused", error="Restriction outcome needs moderator reconciliation")
            record["entries"][str(ids[0])].update(status="notified", notification_message_id=1234)
            record["entries"][str(uid)].update(status="uncertain", reason="error", incident_id="attempt")
            await owner._save(guild, record)
            await owner.restore(guild)
            guild.fetch_member = AsyncMock(return_value=members[uid])
            members[uid].roles.append(role)
            try:
                with self.assertRaisesRegex(ValueError, str(uid)):
                    await owner.resume(guild, record["id"], 42, True)
                guild.fetch_member.side_effect = waves.discord.HTTPException("lookup failed")
                with self.assertRaisesRegex(ValueError, str(uid)):
                    await owner.resume(guild, record["id"], 42, True)
                guild.fetch_member.side_effect = None
                state = importlib.import_module("NHCogs.honeypot.joinwatch_state")
                assignment = {"source": "wave", "wave_id": record["id"], "incident_id": "other", "role_id": role.id}
                await state.write_row(cog, guild, uid, "pending_assignment", assignment)
                members[uid].roles.clear()
                with self.assertRaisesRegex(ValueError, str(uid)):
                    await owner.resume(guild, record["id"], 42, True)
                self.assertEqual(await state.read_row(cog, guild, uid, "pending_assignment"), assignment)
                assignment["incident_id"] = "attempt"
                await state.write_row(cog, guild, uid, "pending_assignment", assignment)
                resumed = await owner.resume(guild, record["id"], 42, True)
                self.assertEqual(resumed["status"], "running")
                self.assertIsNone(await state.read_row(cog, guild, uid, "pending_assignment"))
                self.assertEqual(resumed["entries"][str(uid)]["status"], "skipped")
                self.assertEqual(resumed["entries"][str(ids[0])], record["entries"][str(ids[0])])
                self.assertEqual(resumed["entries"][str(ids[2])]["status"], "queued")
                # Replay the saved pause with a confirmed active role instead.
                await state.write_row(cog, guild, uid, "pending_role", {**assignment, "verification_state": "active"})
                members[uid].roles.append(role)
                await owner._save(guild, record)
                enrolled = await owner.resume(guild, record["id"], 42, True)
                self.assertEqual(enrolled["entries"][str(uid)]["status"], "enrolled")
                members[uid].add_roles.assert_not_awaited()
                members[uid].remove_roles.assert_not_awaited()
            finally:
                await lifecycle.close()

    async def test_notification_failure_keeps_batch_cooldown_after_resume(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
            waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
            cog, guild, cfg, lifecycle, _, now, sent, _, _ = _real_lifecycle_fixture(
                honeypot, groups, directory, count=10
            )
            owner = waves.JoinwatchWaves(cog)
            channel = guild.get_channel(88)
            send = channel.send
            channel.send = AsyncMock(side_effect=ConnectionError("Invitation outcome unknown"))
            guild.get_channel = lambda _: channel
            try:
                record = await owner.preview(guild, groups.GroupCriteria(3, 15, 6), 42, now=now)
                await owner.confirm(guild, record["id"], 42, True, now=now)
                await owner.tick(guild, now=now)
                await lifecycle.preparation.wait()
                with self.assertRaises(ConnectionError):
                    await owner.tick(guild, now=now + timedelta(seconds=5))
                self.assertEqual(len(await cfg.joinwatch_pending_roles()), 5)
                await owner.resume(guild, record["id"], 42, True)
                channel.send = send
                await owner.tick(guild, now=now + timedelta(seconds=10))
                await lifecycle.preparation.wait()
                await owner.tick(guild, now=now + timedelta(seconds=14))
                self.assertEqual(len(await cfg.joinwatch_pending_roles()), 5)
                self.assertEqual(sent, [])
                await owner.tick(guild, now=now + timedelta(seconds=20))
                self.assertEqual(len(await cfg.joinwatch_pending_roles()), 10)
                self.assertEqual(len(sent), 1)
            finally:
                await lifecycle.close()

    async def test_real_preparation_does_not_add_a_second_batch_cooldown(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
            waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
            expiry = patch.object(waves, "expire_message")
            expire = expiry.start()
            self.addCleanup(expiry.stop)
            cog, guild, cfg, lifecycle, ids, now, sent, _, _ = _real_lifecycle_fixture(
                honeypot, groups, directory, count=12
            )
            owner = waves.JoinwatchWaves(cog)
            deliveries = []
            try:
                record = await owner.preview(guild, groups.GroupCriteria(3, 15, 6), 42, now=now)
                await owner.confirm(guild, record["id"], 42, True, now=now)
                for second in range(0, 36, 5):
                    before = len(sent)
                    await owner.tick(guild, now=now + timedelta(seconds=second))
                    await lifecycle.preparation.wait()
                    if len(sent) > before:
                        deliveries.append(second)
                    expected = 0 if second < 5 else 5 if second < 15 else 10 if second < 25 else 12
                    self.assertEqual(len(await cfg.joinwatch_pending_roles()), expected, second)
                self.assertEqual(deliveries, [5, 15, 25])
                self.assertEqual(
                    [user.id for _, kwargs in sent for user in kwargs["allowed_mentions"].users], ids
                )
                self.assertEqual([call.args[2] for call in expire.call_args_list], [25, 25, 25])
                self.assertEqual((await owner.status(guild, record["id"]))["status"], "completed")
            finally:
                await lifecycle.close()

    async def test_interrupted_wave_role_application_is_not_an_active_timer_or_auto_punishment(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
            waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
            cog, guild, cfg, lifecycle, ids, now, _, members, role = _real_lifecycle_fixture(honeypot, groups, directory)
            configuration = await cfg.all()
            configuration.update(joinwatch_auto_role_action="ban", joinwatch_auto_role_enabled=True)
            cfg.all = AsyncMock(side_effect=lambda: {
                **configuration, "joinwatch_pending_roles": cfg.joinwatch_pending_roles.value,
                "joinwatch_pending_role_assignments": cfg.joinwatch_pending_role_assignments.value,
            })
            entered = asyncio.Event()
            reply = asyncio.Event()
            member = members[ids[0]]

            async def lost_role_response(added_role, **kwargs):
                member.roles.append(added_role)
                entered.set()
                await reply.wait()
                raise honeypot.discord.HTTPException("role response unavailable")

            member.add_roles = AsyncMock(side_effect=lost_role_response)
            guild.ban = AsyncMock()
            cog._record_operational_failure = AsyncMock()
            tick = None
            try:
                owner = waves.JoinwatchWaves(cog)
                preview = await owner.preview(guild, groups.GroupCriteria(3, 15, 6), 42, now=now)
                await owner.confirm(guild, preview["id"], 42, True, now=now)
                await owner.tick(guild, now=now)
                await lifecycle.preparation.wait()
                tick = asyncio.create_task(owner.tick(guild, now=now + timedelta(seconds=15)))
                await asyncio.wait_for(entered.wait(), timeout=5)
                self.assertIsNone(await lifecycle.inspect(member))
                reply.set()
                await asyncio.wait_for(tick, timeout=5)
                self.assertEqual((await lifecycle.start(member)).status, "unavailable")
                await lifecycle.close()
                lifecycle = importlib.import_module("NHCogs.honeypot.joinwatch_verification").JoinwatchVerification(cog)
                cog._joinwatch_verification = lifecycle
                await lifecycle.restore()
                future = datetime.now(timezone.utc) + timedelta(hours=2)
                joinwatch = importlib.import_module("NHCogs.honeypot.joinwatch")
                with patch.object(joinwatch, "datetime", SimpleNamespace(now=lambda tz: future)):
                    await joinwatch.joinwatch_auto_role_loop(cog)
                self.assertIsNone(await lifecycle.inspect(member))
                guild.ban.assert_not_awaited()
                self.assertEqual(cog._case_store.get_daily_stats(guild.id, datetime.now(timezone.utc).date()).wave_guests, 0)
            finally:
                reply.set()
                if tick is not None:
                    await asyncio.wait_for(tick, timeout=5)
                await lifecycle.close()

    async def test_rollback_allows_same_candidates_in_new_wave(self):
        for completed in (False, True):
            with self.subTest(completed=completed), TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
                groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
                waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
                cog, guild, cfg, lifecycle, ids, now, _, _, _ = _real_lifecycle_fixture(honeypot, groups, directory)
                try:
                    owner = waves.JoinwatchWaves(cog)
                    criteria = groups.GroupCriteria(3, 15, 6)
                    old = await owner.preview(guild, criteria, 42, now=now)
                    await owner.confirm(guild, old["id"], 42, True, now=now)
                    await owner.tick(guild, now=now)
                    if completed:
                        await lifecycle.preparation.wait()
                        await owner.tick(guild, now=now + timedelta(seconds=15))
                        self.assertEqual((await owner.status(guild, old["id"]))["status"], "completed")
                        self.assertEqual(set(await cfg.joinwatch_pending_roles()), {str(uid) for uid in ids})
                        report_dates = {datetime.fromisoformat(entry["effect_at"]).date()
                                        for entry in (await cfg.joinwatch_pending_roles()).values()}
                        self.assertEqual(sum(cog._case_store.get_daily_stats(guild.id, day).wave_guests
                                             for day in report_dates), len(ids))
                    else:
                        self.assertEqual(await cfg.joinwatch_pending_roles(), {})
                    rollback = await owner.rollback_preview(guild, old["id"], 42, True, now=now)
                    await owner.rollback(guild, old["id"], 42, True, rollback["confirmation_token"], now=now)
                    self.assertEqual(await cfg.joinwatch_pending_roles(), {})
                    self.assertEqual(await cfg.joinwatch_verified_members(), {})
                    if completed:
                        self.assertEqual(sum(cog._case_store.get_daily_stats(guild.id, day).wave_guests
                                             for day in report_dates), 0)
                    new = await owner.preview(guild, criteria, 42, now=now)
                    await owner.confirm(guild, new["id"], 42, True, now=now)
                    await owner.tick(guild, now=now)
                    await lifecycle.preparation.wait()
                    await owner.tick(guild, now=now + timedelta(seconds=15))
                    active = await cfg.joinwatch_pending_roles()
                    self.assertEqual(set(active), {str(uid) for uid in ids})
                    self.assertTrue(all(entry["wave_id"] == new["id"] for entry in active.values()))
                finally:
                    await lifecycle.close()

    async def test_live_criteria_preview_without_history_changes_only_confirmed_future_settings(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)):
                groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
                waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
                cog, guild, cfg, lifecycle, _, now, sent, _ = _fixture(groups)
                cog._case_store.save_joinwatch_history(guild.id, groups.empty_history())
                cfg.joinwatch_groups_minimum_accounts = _Value(5)
                cfg.joinwatch_groups_join_window_minutes = _Value(15)
                cfg.joinwatch_groups_creation_distance_hours = _Value(6)
                owner = groups.JoinwatchGroups(cog)
                cog._joinwatch_waves = waves.JoinwatchWaves(cog)
                preview = await owner.criteria_preview(guild, groups.GroupCriteria(3, 30, 24), 42, now=now)
                self.assertEqual(preview["new"], 0)
                self.assertFalse(preview["complete"])
                self.assertEqual((await owner.criteria(guild)).minimum_accounts, 5)
                with self.assertRaises(PermissionError):
                    await owner.confirm_criteria(guild, preview, 42, False, now=now)
                result = await owner.confirm_criteria(guild, preview, 42, True, now=now)
                self.assertEqual(result["historical_enrollments"], 0)
                self.assertEqual((await owner.criteria(guild)).minimum_accounts, 3)
                self.assertEqual(lifecycle.entries, {})
                self.assertEqual(sent, [])
                self.assertEqual(cog._case_store.get_joinwatch_waves(guild.id), {})

    async def test_real_lifecycle_creates_one_timer_after_ready_and_rolls_back_departed_account(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
                waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
                cog, guild, cfg, lifecycle, ids, now, _, members, role = _real_lifecycle_fixture(honeypot, groups, directory)
                try:
                    owner = waves.JoinwatchWaves(cog)
                    preview = await owner.preview(guild, groups.GroupCriteria(3, 15, 6), 42, now=now)
                    await owner.confirm(guild, preview["id"], 42, True, now=now)
                    await owner.tick(guild, now=now)
                    self.assertEqual(await cfg.joinwatch_pending_roles(), {})
                    await lifecycle.preparation.wait()
                    await owner.tick(guild, now=now + timedelta(seconds=15))
                    self.assertEqual(len(await cfg.joinwatch_pending_roles()), 3)
                    self.assertTrue(all(role in member.roles for member in members.values()))
                    for member in members.values():
                        self.assertIsNotNone(await lifecycle.inspect(member))
                    # Later independent moderation retains the shared role after wave rollback.
                    cfg.joinwatch_pending_roles.value[str(ids[1])]["manual_role_reasons"] = [77]
                    # A departed participant still owns a timer. Rollback must cancel it.
                    del members[ids[0]]
                    guild.get_member = members.get
                    unknown_member = honeypot.discord.NotFound()
                    unknown_member.code = 10007
                    guild.fetch_member = AsyncMock(side_effect=unknown_member)
                    rollback = await owner.rollback_preview(guild, preview["id"], 42, True, now=now)
                    self.assertEqual(rollback["rollback_count"], 3)
                    with patch.object(honeypot.joinwatch.joinwatch_publication, "publish_joinwatch_incident"):
                        result = await owner.rollback(guild, preview["id"], 42, True, rollback["confirmation_token"], now=now)
                    self.assertEqual(result["status"], "rolled_back")
                    self.assertEqual(await cfg.joinwatch_pending_roles(), {})
                    self.assertIn(role, members[ids[1]].roles)
                    self.assertEqual(members[ids[2]].roles, [])
                finally:
                    await lifecycle.close()

    async def test_pause_while_questions_prepare_prevents_restriction_and_notification(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)):
                groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
                waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
                cog, guild, _, lifecycle, _, now, sent, _ = _fixture(groups)
                preparing = asyncio.Event()
                proceed = asyncio.Event()
                original = lifecycle.prepare_enrollment

                async def delayed_prepare(member, **kwargs):
                    preparing.set()
                    await proceed.wait()
                    return await original(member, **kwargs)

                lifecycle.prepare_enrollment = delayed_prepare
                owner = waves.JoinwatchWaves(cog)
                preview = await owner.preview(guild, groups.GroupCriteria(3, 15, 6), 42, now=now)
                await owner.confirm(guild, preview["id"], 42, True, now=now)
                execution = asyncio.create_task(owner.tick(guild, now=now))
                await preparing.wait()
                await owner.pause(guild, preview["id"], 42, True)
                proceed.set()
                await execution
                self.assertEqual(lifecycle.entries, {})
                self.assertEqual(sent, [])

    async def test_restart_pauses_and_rollback_releases_only_exact_owned_incidents(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)):
                groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
                waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
                cog, guild, _, lifecycle, ids, now, sent, _ = _fixture(groups)
                owner = waves.JoinwatchWaves(cog)
                preview = await owner.preview(guild, groups.GroupCriteria(3, 15, 6), 42, now=now)
                await owner.confirm(guild, preview["id"], 42, True, now=now)
                await owner.tick(guild, now=now)
                recovered = waves.JoinwatchWaves(cog)
                await recovered.restore(guild)
                self.assertIsNone(await recovered.tick(guild, now=now + timedelta(minutes=1)))
                self.assertEqual(len(lifecycle.entries), 5)
                # Later moderation replaced an incident. Rollback must leave it alone.
                lifecycle.entries[ids[0]]["incident_id"] = "replacement"
                rollback = await recovered.rollback_preview(guild, preview["id"], 42, True, now=now)
                self.assertEqual(rollback["rollback_count"], 4)
                await recovered.rollback(guild, preview["id"], 42, True, rollback["confirmation_token"], now=now)
                self.assertEqual(set(lifecycle.entries), {ids[0]})
                self.assertEqual(len(lifecycle.releases), 4)
                self.assertEqual(len(sent), 1)

    async def test_stale_preview_and_single_queue_do_not_enroll_additional_accounts(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)):
                groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
                waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
                cog, guild, cfg, lifecycle, _, now, _, configuration = _fixture(groups)
                owner = waves.JoinwatchWaves(cog)
                preview = await owner.preview(guild, groups.GroupCriteria(3, 15, 6), 42, now=now)
                configuration["joinwatch_auto_role_id"] = 78
                with self.assertRaises(ValueError):
                    await owner.confirm(guild, preview["id"], 42, True, now=now)
                configuration["joinwatch_auto_role_id"] = 77
                # Routine observations do not stale a frozen preview or grow its list.
                history = cog._case_store.get_joinwatch_history(guild.id)
                history["revision"] += 1
                cog._case_store.save_joinwatch_history(guild.id, history)
                await owner.confirm(guild, preview["id"], 42, True, now=now)
                another = await owner.preview(guild, groups.GroupCriteria(3, 15, 24), 42, now=now)
                self.assertEqual(another["already"], 7)
                with self.assertRaises(ValueError):
                    await owner.confirm(guild, another["id"], 42, True, now=now)
                await owner.pause(guild, preview["id"], 42, True)
                self.assertIsNone(await owner.tick(guild, now=now))
                self.assertEqual(lifecycle.entries, {})

    async def test_failed_notification_is_not_retried_after_restart(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)):
                groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
                waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
                cog, guild, _, lifecycle, _, now, _, _ = _fixture(groups)
                calls = []

                async def unknown_send(*args, **kwargs):
                    calls.append(args)
                    if len(calls) == 1:
                        raise ConnectionError("reply lost")
                    return SimpleNamespace(id=1000)

                guild.get_channel = lambda channel_id: SimpleNamespace(id=channel_id, send=unknown_send)
                owner = waves.JoinwatchWaves(cog)
                preview = await owner.preview(guild, groups.GroupCriteria(3, 15, 6), 42, now=now)
                await owner.confirm(guild, preview["id"], 42, True, now=now)
                with self.assertRaises(ConnectionError):
                    await owner.tick(guild, now=now)
                restarted = waves.JoinwatchWaves(cog)
                await restarted.restore(guild)
                self.assertIsNone(await restarted.tick(guild, now=now + timedelta(minutes=1)))
                resumed = await restarted.resume(guild, preview["id"], 42, True, now=now)
                self.assertEqual(sum(entry["status"] == "notification_unknown" for entry in resumed["entries"].values()), 5)
                await restarted.tick(guild, now=now + timedelta(seconds=15))
                # The two remaining frozen accounts can proceed. No previous ping is retried.
                self.assertEqual(len(calls), 2)
                self.assertEqual(len(lifecycle.entries), 7)
                self.assertNotIn(str(next(iter(lifecycle.entries))), calls[1][0])

    async def test_preview_has_no_effect_and_confirm_freezes_a_rate_limited_queue(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)):
                groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
                waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
                expiry = patch.object(waves, "expire_message")
                expire = expiry.start()
                self.addCleanup(expiry.stop)
                cog, guild, cfg, lifecycle, ids, now, sent, _ = _fixture(groups)
                owner = waves.JoinwatchWaves(cog)
                preview = await owner.preview(guild, groups.GroupCriteria(3, 15, 6), 42, now=now)
                self.assertEqual(preview["new"], 7)
                self.assertEqual(lifecycle.entries, {})
                with self.assertRaises(PermissionError):
                    await owner.confirm(guild, preview["id"], 43, True, now=now)
                await owner.confirm(guild, preview["id"], 42, True, now=now)
                await owner.confirm(guild, preview["id"], 42, True, now=now)
                await owner.tick(guild, now=now)
                self.assertEqual(len(lifecycle.entries), 5)
                await owner.tick(guild, now=now + timedelta(seconds=9))
                self.assertEqual(len(lifecycle.entries), 5)
                await owner.tick(guild, now=now + timedelta(seconds=10))
                self.assertEqual(set(lifecycle.entries), set(ids))
                self.assertEqual(len(sent), 2)
                self.assertEqual([call.args[2] for call in expire.call_args_list], [25, 25])
                for content, kwargs in sent:
                    self.assertEqual(content.splitlines()[1], "Please complete the verification below")
                    self.assertEqual(kwargs["view"].children[0].custom_id, "honeypot:captcha:verify")
                self.assertEqual(sent[0][1]["allowed_mentions"].everyone, False)
                self.assertEqual(sent[0][1]["allowed_mentions"].roles, False)
                self.assertEqual([user.id for user in sent[0][1]["allowed_mentions"].users], ids[:5])
                record = await owner.status(guild, preview["id"])
                self.assertEqual(record["targets"], [str(uid) for uid in ids])
                self.assertEqual(record["status"], "completed")
