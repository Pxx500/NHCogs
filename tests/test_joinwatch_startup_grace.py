from __future__ import annotations

import copy
import importlib
import sqlite3
import unittest
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from tests.harness import _isolated_honeypot_modules
from tests.honeypot_sanction_fakes import unknown_member
from tests.test_joinwatch_verification import _configured_group_runtime

NOW = datetime(2026, 10, 19, 12, tzinfo=timezone.utc)


class _Clock(datetime):
    current = NOW

    @classmethod
    def now(cls, tz=None):
        return cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)


async def _saved_runtime(honeypot, *, expires_at=NOW - timedelta(days=7), downtime=timedelta(days=1)):
    runtime, channels = _configured_group_runtime(honeypot)
    member, cog = runtime.member, runtime.cog
    cog.bot.uptime = NOW.replace(tzinfo=None)
    if downtime is not None:
        await cog._support.config.set_raw("bot_activity", value={"last_online": (NOW - downtime).isoformat()})
    member.roles.append(runtime.role)
    member.guild.me = SimpleNamespace(id=999)
    member.guild.ban = mock.AsyncMock()
    runtime.raw.update(
        dry_run=False,
        joinwatch_auto_role_enabled=True,
        joinwatch_auto_role_action="ban",
        joinwatch_auto_role_timer_minutes=30,
    )
    cog._missing_action_permission = mock.Mock(return_value=None)
    cog._schedule_post_ban_sweep = mock.Mock()
    runtime.owner.preparation = SimpleNamespace(
        get=mock.Mock(return_value=(SimpleNamespace(), SimpleNamespace())),
        request=mock.Mock(),
        close=mock.AsyncMock(),
    )
    await honeypot.joinwatch_state.store_pending_role(
        cog, member, runtime.role.id, expires_at,
        applied_at=NOW - timedelta(days=8),
        incident={
            "incident_id": "saved-incident",
            "history": {"enrolled_at": (NOW - timedelta(days=8)).isoformat()},
            "member_id": member.id,
            "captcha_enabled": True,
            "verification_state": "active",
            "stage": 1,
            "failures": 1,
        },
    )
    cog._case_store = honeypot.DetectionCaseStore(honeypot.cog_data_path() / "verification.sqlite")
    cog._case_store.initialize()
    return runtime, channels


@contextmanager
def _running(honeypot, runtime):
    publication = importlib.import_module(f"{honeypot.__package__}.joinwatch_publication")
    _Clock.current = NOW
    with ExitStack() as stack:
        stack.enter_context(mock.patch.object(runtime.module, "datetime", _Clock))
        stack.enter_context(mock.patch.object(runtime.module.bot_activity, "datetime", _Clock))
        stack.enter_context(mock.patch.object(honeypot.joinwatch, "datetime", _Clock))
        stack.enter_context(mock.patch.object(publication, "publish_joinwatch_incident", new=mock.AsyncMock()))
        stack.enter_context(mock.patch.object(honeypot.discord.utils, "format_dt", side_effect=lambda value, **_kw: value.isoformat(), create=True))
        yield


class JoinwatchStartupGraceTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_downtime_strictly_over_twelve_hours_extends_and_announces(self):
        for seconds in (None, 0, 60, 43199, 43200, 43201):
            with self.subTest(seconds=seconds), TemporaryDirectory() as directory:
                with _isolated_honeypot_modules(Path(directory)) as honeypot:
                    original = NOW + timedelta(hours=2)
                    runtime, channels = await _saved_runtime(
                        honeypot, expires_at=original,
                        downtime=None if seconds is None else timedelta(seconds=seconds),
                    )
                    with _running(honeypot, runtime):
                        await runtime.owner.restore()
                        saved = await honeypot.joinwatch_state.read_row(
                            runtime.cog, runtime.member.guild, runtime.member.id, "pending_role"
                        )
                        extended = seconds == 43201
                        self.assertEqual(saved["expires_at"], (NOW + timedelta(days=1) if extended else original).isoformat())
                        self.assertEqual("startup_grace_until" in saved, extended)
                        self.assertEqual(channels[89].send.await_count, int(extended))
                        channels[88].fetch_message.assert_awaited_once()
                        await runtime.owner.close()

    async def test_short_red_restart_does_not_forfeit_grace_while_panel_is_missing(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime, channels = await _saved_runtime(honeypot)
            cog, guild = runtime.cog, runtime.member.guild
            panel = channels[88].fetch_message.return_value
            channels[88].fetch_message.return_value = SimpleNamespace(components=[])
            with _running(honeypot, runtime):
                await runtime.owner.restore()
                self.assertTrue(runtime.owner.timers_blocked(guild))
                await runtime.module.bot_activity.record(cog.bot, cog._support.config)
                await runtime.owner.close()
                _Clock.current += timedelta(minutes=2)
                cog.bot.uptime = _Clock.current.replace(tzinfo=None)
                channels[88].fetch_message.return_value = panel
                restarted = runtime.module.JoinwatchVerification(cog)
                cog._joinwatch_verification = restarted
                await restarted.restore()
                await honeypot.joinwatch.joinwatch_auto_role_loop(cog)
                guild.ban.assert_not_awaited()
                saved = await honeypot.joinwatch_state.read_row(cog, guild, runtime.member.id, "pending_role")
                self.assertEqual(saved["expires_at"], (_Clock.current + timedelta(days=1)).isoformat())
                channels[89].send.assert_awaited_once()
                await restarted.close()

    async def test_short_restart_keeps_overdue_enforcement_blocked_only_until_panel_returns(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime, channels = await _saved_runtime(honeypot, downtime=timedelta(minutes=1))
            panel = channels[88].fetch_message.return_value
            channels[88].fetch_message.return_value = SimpleNamespace(components=[])
            with _running(honeypot, runtime):
                await runtime.owner.restore()
                self.assertTrue(runtime.owner.timers_blocked(runtime.member.guild))
                runtime.member.guild.ban.assert_not_awaited()
                _Clock.current += timedelta(hours=13)
                channels[88].fetch_message.return_value = panel
                await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)
                runtime.member.guild.ban.assert_awaited_once()
                channels[89].send.assert_not_awaited()
                await runtime.owner.close()

    async def test_cog_update_and_short_red_restart_keep_deadlines(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime, channels = await _saved_runtime(honeypot)
            cog, guild = runtime.cog, runtime.member.guild
            with _running(honeypot, runtime):
                await runtime.owner.restore()
                _Clock.current += timedelta(hours=2)
                newcomer = copy.copy(runtime.member)
                newcomer.id += 1
                normal_deadline = _Clock.current + timedelta(minutes=30)
                await honeypot.joinwatch_state.store_pending_role(cog, newcomer, runtime.role.id, normal_deadline)
                await runtime.owner.close()
                reloaded = runtime.module.JoinwatchVerification(cog)
                cog._joinwatch_verification = reloaded
                self.addAsyncCleanup(reloaded.close)
                await reloaded.restore()
                for member, expected in ((runtime.member, NOW + timedelta(days=1)), (newcomer, normal_deadline)):
                    entry = await honeypot.joinwatch_state.read_row(cog, guild, member.id, "pending_role")
                    self.assertEqual(datetime.fromisoformat(entry["expires_at"]), expected)
                channels[89].send.assert_awaited_once()

                await runtime.module.bot_activity.record(cog.bot, cog._support.config)
                _Clock.current += timedelta(minutes=10)
                cog.bot.uptime = _Clock.current.replace(tzinfo=None)
                await reloaded.restore()
                for member, expected in ((runtime.member, NOW + timedelta(days=1)), (newcomer, normal_deadline)):
                    entry = await honeypot.joinwatch_state.read_row(cog, guild, member.id, "pending_role")
                    self.assertEqual(datetime.fromisoformat(entry["expires_at"]), expected)
                channels[89].send.assert_awaited_once()

    async def test_late_role_application_starts_a_full_normal_timer_and_keeps_grace(self):
        for minutes in (30, 1440):
            with self.subTest(minutes=minutes), TemporaryDirectory() as directory:
                with _isolated_honeypot_modules(Path(directory)) as honeypot:
                    runtime, channels = await _saved_runtime(honeypot)
                    guild = runtime.member.guild
                    await honeypot.joinwatch_state.delete_row(runtime.cog, guild, runtime.member.id, "pending_role")
                    runtime.member.roles.clear()
                    runtime.raw["joinwatch_auto_role_timer_minutes"] = minutes
                    await honeypot.joinwatch_state.store_pending_assignment(
                        runtime.cog, runtime.member, runtime.role.id, NOW - timedelta(days=7),
                        expires_at=NOW - timedelta(days=6),
                        incident={"incident_id": "delayed-incident",
                                  "history": {"enrolled_at": (NOW - timedelta(days=7)).isoformat()}, "captcha_enabled": True,
                                  "member_id": runtime.member.id, "source": "join"},
                    )
                    with _running(honeypot, runtime):
                        await runtime.owner.restore()
                        _Clock.current = NOW + timedelta(hours=1)
                        await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)
                    saved = await honeypot.joinwatch_state.read_row(runtime.cog, guild, runtime.member.id, "pending_role")
                    expected = max(_Clock.current + timedelta(minutes=minutes), NOW + timedelta(hours=24))
                    self.assertEqual(datetime.fromisoformat(saved["expires_at"]), expected)
                    channels[88].send.assert_awaited_once()
                    self.assertIn(f"<t:{int(expected.timestamp())}:R>", channels[88].send.await_args.args[0])
                    self.assertIn(runtime.role, runtime.member.roles)
                    guild.ban.assert_not_awaited()
                    await runtime.owner.close()

    async def test_absent_member_with_due_assignment_waits_for_protected_deadline(self):
        for existing in (None, NOW + timedelta(days=3)):
            with self.subTest(existing=existing), TemporaryDirectory() as directory:
                with _isolated_honeypot_modules(Path(directory)) as honeypot:
                    runtime, _ = await _saved_runtime(honeypot)
                    member, cog = runtime.member, runtime.cog
                    await honeypot.joinwatch_state.delete_row(cog, member.guild, member.id, "pending_role")
                    assignment = {"role_id": runtime.role.id, "apply_at": (NOW - timedelta(days=7)).isoformat()}
                    if existing:
                        assignment["expires_at"] = existing.isoformat()
                    await honeypot.joinwatch_state.write_row(cog, member.guild, member.id, "pending_assignment", assignment)
                    member.guild.get_member = lambda _: None
                    member.guild.fetch_member = mock.AsyncMock(side_effect=unknown_member(honeypot.discord))
                    with _running(honeypot, runtime):
                        await runtime.owner.restore()
                        deadline = existing or NOW + timedelta(days=1)
                        _Clock.current = deadline - timedelta(seconds=1)
                        await honeypot.joinwatch.joinwatch_auto_role_loop(cog)
                        member.guild.ban.assert_not_awaited()
                        _Clock.current = deadline
                        await honeypot.joinwatch.joinwatch_auto_role_loop(cog)
                        await honeypot.joinwatch.joinwatch_auto_role_loop(cog)
                        member.guild.ban.assert_awaited_once()
                    await runtime.owner.close()

    async def test_unreadable_panel_for_original_role_blocks_timers_and_new_cases_keep_normal_deadlines(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime, channels = await _saved_runtime(honeypot)
                self.addAsyncCleanup(runtime.owner.close)
                member, cog = runtime.member, runtime.cog
                new_role = SimpleNamespace(id=52)
                member.guild.get_role = {51: runtime.role, 52: new_role}.get
                runtime.raw["joinwatch_auto_role_id"] = new_role.id
                channels[88].permissions_for = lambda role: SimpleNamespace(view_channel=True, read_message_history=role == new_role)
                with _running(honeypot, runtime):
                    await runtime.owner.restore()
                    await honeypot.joinwatch.joinwatch_auto_role_loop(cog)
                    member.guild.ban.assert_not_awaited()
                    _Clock.current += timedelta(hours=3)
                    newcomer = copy.copy(member)
                    newcomer.id += 1
                    normal_deadline = _Clock.current + timedelta(minutes=30)
                    await honeypot.joinwatch_state.store_pending_role(cog, newcomer, new_role.id, normal_deadline)
                    channels[88].permissions_for = lambda role: SimpleNamespace(view_channel=True, read_message_history=True)
                    self.assertTrue(await runtime.owner.prepare_timers(member.guild))
                    old = await honeypot.joinwatch_state.read_row(cog, member.guild, member.id, "pending_role")
                    new = await honeypot.joinwatch_state.read_row(cog, member.guild, newcomer.id, "pending_role")
                    self.assertEqual(datetime.fromisoformat(old["expires_at"]), _Clock.current + timedelta(days=1))
                    self.assertEqual(datetime.fromisoformat(new["expires_at"]), normal_deadline)

    async def test_deleted_role_settles_only_its_own_case_after_guild_is_available(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime, _ = await _saved_runtime(honeypot)
                self.addAsyncCleanup(runtime.owner.close)
                cog, member = runtime.cog, runtime.member
                guild = member.guild
                state = honeypot.joinwatch_state
                entry = await state.read_row(cog, guild, member.id, "pending_role")
                await state.write_row(cog, guild, 99, "pending_role", {
                    **entry, "incident_id": "deleted-role", "role_id": 999,
                })
                with _running(honeypot, runtime):
                    guild.unavailable = True
                    await runtime.owner.restore()
                    self.assertIsNotNone(await state.read_row(cog, guild, 99, "pending_role"))
                    guild.unavailable = False
                    self.assertTrue(await runtime.owner.prepare_timers(guild))
                    self.assertIsNone(await state.read_row(cog, guild, 99, "pending_role"))
                    active = await state.read_row(cog, guild, member.id, "pending_role")
                    self.assertEqual(datetime.fromisoformat(active["expires_at"]), NOW + timedelta(days=1))
                    guild.ban.assert_not_awaited()

    async def test_initial_read_failure_is_retried_per_guild(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime, _ = await _saved_runtime(honeypot)
                self.addAsyncCleanup(runtime.owner.close)
                guild = runtime.member.guild
                other = SimpleNamespace(id=11, get_member=lambda _: None)
                runtime.cog.bot.guilds.append(other)
                settle = runtime.owner.settle_history
                first = True

                async def fail_once(target, **kwargs):
                    nonlocal first
                    if target is guild and first:
                        first = False
                        raise sqlite3.OperationalError("database is locked")
                    await settle(target, **kwargs)

                with _running(honeypot, runtime), mock.patch.object(runtime.owner, "settle_history", side_effect=fail_once):
                    await runtime.owner.restore()
                    self.assertTrue(runtime.owner.timers_blocked(guild))
                    self.assertFalse(runtime.owner.timers_blocked(other))
                    _Clock.current += timedelta(hours=4)
                    self.assertTrue(await runtime.owner.prepare_timers(guild))
                    saved = await honeypot.joinwatch_state.read_row(runtime.cog, guild, runtime.member.id, "pending_role")
                    self.assertEqual(datetime.fromisoformat(saved["expires_at"]), _Clock.current + timedelta(days=1))

    async def test_incident_moved_while_checking_panel_gets_protected_in_current_row(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime, channels = await _saved_runtime(honeypot)
                self.addAsyncCleanup(runtime.owner.close)
                cog, member = runtime.cog, runtime.member
                state = honeypot.joinwatch_state
                entry = await state.read_row(cog, member.guild, member.id, "pending_role")
                await state.delete_row(cog, member.guild, member.id, "pending_role")
                await state.write_row(cog, member.guild, member.id, "pending_assignment", entry)
                panel = channels[88].fetch_message.return_value

                async def rejoin(_message_id):
                    await state.write_row(cog, member.guild, member.id, "pending_role", entry)
                    await state.delete_row(cog, member.guild, member.id, "pending_assignment")
                    return panel

                channels[88].fetch_message.side_effect = rejoin
                with _running(honeypot, runtime):
                    await runtime.owner.restore()
                    await honeypot.joinwatch.joinwatch_auto_role_loop(cog)
                member.guild.ban.assert_not_awaited()
                saved = await state.read_row(cog, member.guild, member.id, "pending_role")
                self.assertEqual(datetime.fromisoformat(saved["expires_at"]), NOW + timedelta(days=1))

    async def test_future_deadlines_get_at_least_24_hours_without_shortening_later_ones(self):
        for remaining in (timedelta(hours=1), timedelta(days=3)):
            with self.subTest(remaining=remaining), TemporaryDirectory() as directory:
                with _isolated_honeypot_modules(Path(directory)) as honeypot:
                    runtime, _channels = await _saved_runtime(honeypot, expires_at=NOW + remaining)
                    with _running(honeypot, runtime):
                        await runtime.owner.restore()
                        await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)
                    saved = await honeypot.joinwatch_state.read_row(
                        runtime.cog, runtime.member.guild, runtime.member.id, "pending_role"
                    )
                    self.assertEqual(datetime.fromisoformat(saved["expires_at"]), NOW + max(remaining, timedelta(hours=24)))
                    runtime.member.guild.ban.assert_not_awaited()
                    await runtime.owner.close()

    async def test_missing_panel_blocks_timers_until_recovery_then_starts_the_24_hours(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime, channels = await _saved_runtime(honeypot)
                panel = channels[88].fetch_message.return_value
                channels[88].fetch_message.return_value = SimpleNamespace(components=[])
                with _running(honeypot, runtime):
                    await runtime.owner.restore()
                    await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)
                    runtime.member.guild.ban.assert_not_awaited()
                    runtime.cog._record_operational_failure.assert_awaited_once()
                    await runtime.owner.close()
                    reloaded = runtime.module.JoinwatchVerification(runtime.cog)
                    reloaded.preparation = runtime.owner.preparation
                    runtime.cog._joinwatch_verification = runtime.owner = reloaded
                    self.addAsyncCleanup(reloaded.close)
                    await reloaded.restore()
                    self.assertTrue(reloaded.timers_blocked(runtime.member.guild))
                    _Clock.current = NOW + timedelta(days=3)
                    channels[88].fetch_message.return_value = panel
                    await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)
                    result = await runtime.owner.start(runtime.member, now=_Clock.current)
                    self.assertEqual(result.status, "question")
                    saved = await honeypot.joinwatch_state.read_row(
                        runtime.cog, runtime.member.guild, runtime.member.id, "pending_role"
                    )
                    self.assertEqual(datetime.fromisoformat(saved["expires_at"]), NOW + timedelta(days=4))
                    _Clock.current += timedelta(hours=1)
                    await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)
                    unchanged = await honeypot.joinwatch_state.read_row(
                        runtime.cog, runtime.member.guild, runtime.member.id, "pending_role"
                    )
                    self.assertEqual(unchanged["expires_at"], saved["expires_at"])
                    runtime.member.guild.ban.assert_not_awaited()
                    channels[89].send.assert_awaited_once()

    async def test_failed_deadline_write_keeps_enforcement_blocked_and_retryable(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime, _channels = await _saved_runtime(honeypot)
                self.addAsyncCleanup(runtime.owner.close)
                original = runtime.cog._case_store.upsert

                def fail_grace_write(guild_id, user_id, kind, payload, **kwargs):
                    if payload.get("startup_grace_until"):
                        raise sqlite3.OperationalError("database is locked")
                    return original(guild_id, user_id, kind, payload, **kwargs)

                with _running(honeypot, runtime):
                    with mock.patch.object(runtime.cog._case_store, "upsert", side_effect=fail_grace_write):
                        await runtime.owner.restore()
                        await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)
                    runtime.member.guild.ban.assert_not_awaited()
                    _Clock.current = NOW + timedelta(hours=2)
                    await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)
                    saved = await honeypot.joinwatch_state.read_row(
                        runtime.cog, runtime.member.guild, runtime.member.id, "pending_role"
                    )
                    self.assertEqual(datetime.fromisoformat(saved["expires_at"]), _Clock.current + timedelta(hours=24))
                    runtime.member.guild.ban.assert_not_awaited()

    async def test_normal_enforcement_resumes_after_the_saved_grace_deadline(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime, _channels = await _saved_runtime(honeypot)
                self.addAsyncCleanup(runtime.owner.close)
                with _running(honeypot, runtime):
                    await runtime.owner.restore()
                    _Clock.current = NOW + timedelta(hours=23)
                    await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)
                    runtime.member.guild.ban.assert_not_awaited()
                    _Clock.current = NOW + timedelta(hours=24, seconds=1)
                    await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)
                    await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)
                runtime.member.guild.ban.assert_awaited_once()

    async def test_timer_change_cannot_shorten_the_restart_minimum(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime, _channels = await _saved_runtime(honeypot)
                self.addAsyncCleanup(runtime.owner.close)
                _Clock.current = NOW
                with mock.patch.object(runtime.module, "datetime", _Clock):
                    await runtime.owner.restore()
                    await honeypot.joinwatch_state.reschedule_pending_roles(
                        runtime.cog, runtime.member.guild, 30, 1
                    )
                saved = await honeypot.joinwatch_state.read_row(
                    runtime.cog, runtime.member.guild, runtime.member.id, "pending_role"
                )
                self.assertEqual(datetime.fromisoformat(saved["expires_at"]), NOW + timedelta(hours=24))

    async def test_restart_restores_captcha_before_any_overdue_ban(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime, _channels = await _saved_runtime(honeypot)
                self.addAsyncCleanup(runtime.owner.close)
                with _running(honeypot, runtime):
                    await runtime.owner.restore()
                    await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)

                    runtime.member.guild.ban.assert_not_awaited()
                    result = await runtime.owner.start(runtime.member, now=NOW)
                    self.assertEqual(result.status, "question")
                    saved = (await honeypot.joinwatch_state.open_maps(
                        runtime.cog, runtime.member.guild
                    ))["pending_role"][str(runtime.member.id)]
                    self.assertEqual(datetime.fromisoformat(saved["expires_at"]), NOW + timedelta(hours=24))
                    self.assertEqual(saved["applied_at"], (NOW - timedelta(days=8)).isoformat())
                    self.assertEqual((saved["stage"], saved["failures"]), (1, 1))
