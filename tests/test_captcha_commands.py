"""CAPTCHA configuration and moderator command contracts."""

import copy
import importlib
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from tests.harness import (
    _Bot,
    _isolated_honeypot_modules,
    _operational_support,
    _OverviewEmbed,
    moderator_context,
)
from tests.test_captcha_views import interaction
from tests.test_daily_stats import _Embed
from tests.test_joinwatch_verification import _question, _runtime
from tests.test_joinwatch_waves import _fixture, _wave_message
from tests.test_settings_commands import _ScalarSetting


class CaptchaCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_shadowban_practice_leaves_live_verification_untouched(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt = _runtime(hp)
            self.addAsyncCleanup(rt.owner.close)
            ctx = moderator_context(guild=rt.member.guild, send=mock.AsyncMock())
            before = copy.deepcopy(rt.raw)
            with mock.patch.object(rt.owner, "enroll_test") as enroll:
                await hp.Honeypot.captcha_test(rt.cog, ctx, rt.member, "--no-shadowban")
                self.assertEqual(ctx.send.await_args.kwargs["view"].test_count, 1)
                await hp.Honeypot.captcha_test(rt.cog, ctx, rt.member, "2", "--no-shadowban")
                invitation = ctx.send.await_args.kwargs["view"]
                self.assertIn("practice", ctx.send.await_args.args[0].lower())
                self.assertNotIn("protected", ctx.send.await_args.args[0].lower())
                stranger = interaction(user_id=21)
                await invitation.children[0].callback(stranger)
                self.assertNotIn("attachments", stranger.edit_original_response.await_args.kwargs)
                click = interaction()
                await invitation.children[0].callback(click)
                for index in range(4):
                    board = click.edit_original_response.await_args.kwargs["view"]
                    self.assertEqual((board.test_round, board.stage), (index // 2 + 1, index % 2))
                    click = interaction()
                    await board.children[board.question[0]["answer"]].callback(click)
                self.assertIn("passed", click.edit_original_response.await_args.kwargs["content"])
                enroll.assert_not_awaited()
            self.assertEqual(rt.raw, before)
            rt.member.add_roles.assert_not_awaited()
            rt.member.remove_roles.assert_not_awaited()

    async def test_invalid_practice_flags_never_start_a_restricted_test(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt = _runtime(hp)
            self.addAsyncCleanup(rt.owner.close)
            ctx = moderator_context(guild=rt.member.guild, send=mock.AsyncMock(), clean_prefix="?")
            flag = "--no-shadowban"
            with mock.patch.object(rt.owner, "enroll_test") as enroll:
                for args in ((flag, flag), ("2", "--no-shadowba"), ("2", flag, "extra"), (flag, "2"), ("0", flag)):
                    with self.subTest(args=args), self.assertRaises(hp.commands.UserFeedbackCheckFailure):
                        await hp.Honeypot.captcha_test(rt.cog, ctx, rt.member, *args)
                enroll.assert_not_awaited()
            ctx.send.assert_not_awaited()

    async def test_round_count_and_manual_role_removal_cancel_the_whole_test(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            runtime = _runtime(hp)
            cog, member = runtime.cog, runtime.member
            cog.bot.cog_disabled_in_guild = mock.AsyncMock(return_value=False)
            cog._increment_stat = mock.AsyncMock()
            ctx = moderator_context(guild=member.guild, send=mock.AsyncMock())
            runtime.raw["joinwatch_pending_roles"].clear()
            member.roles.clear()
            try:
                for count in (0, -1):
                    with self.assertRaises(hp.commands.UserFeedbackCheckFailure):
                        await hp.Honeypot.captcha_test(cog, ctx, member, count)
                member.add_roles.assert_not_awaited()
                await hp.Honeypot.captcha_test(cog, ctx, member, 999)
                self.assertIn("999", ctx.send.await_args.args[0])
                await hp.Honeypot.captcha_test(cog, ctx, member)
                question = await _question(runtime)
                self.assertEqual(question.test_count, 999)
                self.assertIsNone(question.deadline)
                entry = runtime.raw["joinwatch_pending_roles"]["20"]
                self.assertEqual(len(entry["challenge"]), 2)
                self.assertEqual(len(runtime.owner.preparation._ready), 1)
                before = copy.copy(member)
                member.roles = []
                with mock.patch.object(hp.joinwatch.joinwatch_publication, "publish_joinwatch_incident"):
                    await hp.Honeypot.on_member_update(cog, before, member)
                self.assertIsNone(await runtime.owner.inspect(member))
                self.assertEqual((await runtime.owner.submit(member, question.session_id, 0, 0)).status, "stale")
                self.assertEqual((await runtime.owner.start(member)).status, "unavailable")
                self.assertEqual((await runtime.owner.export_history(10))["incidents"][0]["outcome"], "manual")
                await hp.Honeypot.captcha_test(cog, ctx, member)
                self.assertEqual((await _question(runtime)).test_count, 1)
            finally:
                await runtime.owner.close()

    async def test_two_rounds_resume_after_restart_and_release_only_after_the_last_answer(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            runtime = _runtime(hp)
            cog, member = runtime.cog, runtime.member
            ctx = moderator_context(guild=member.guild, send=mock.AsyncMock())
            active = runtime.raw["joinwatch_pending_roles"]
            active.clear()
            member.roles.clear()
            try:
                await hp.Honeypot.captcha_test(cog, ctx, member, 2)
                first = await _question(runtime)
                wrong = (active["20"]["challenge"][0]["answer"] + 1) % 6
                self.assertEqual((await runtime.owner.submit(member, first.session_id, 0, wrong)).status, "incorrect")
                retry = await _question(runtime)
                self.assertEqual(retry.attempts_remaining, 1)
                for stage, item in enumerate(active["20"]["challenge"]):
                    second = await runtime.owner.submit(member, retry.session_id, stage, item["answer"])
                self.assertEqual((second.status, second.test_round, second.stage), ("question", 2, 0))
                self.assertEqual(second.attempts_remaining, 2)
                self.assertNotEqual(second.session_id, retry.session_id)
                self.assertEqual((await runtime.owner.submit(member, retry.session_id, 1, 0)).status, "stale")
                member.remove_roles.assert_not_awaited()
                self.assertIn(runtime.role, member.roles)
                await runtime.owner.close()
                runtime.owner = cog._joinwatch_verification = runtime.module.JoinwatchVerification(cog)
                resumed = await _question(runtime)
                self.assertEqual((resumed.test_round, resumed.test_count), (2, 2))
                views = importlib.import_module("NHCogs.honeypot.captcha_views")
                click = interaction(cog=cog)
                await views.show_result(cog, click, resumed)
                self.assertIn("CAPTCHA 2 of 2", click.edit_original_response.await_args.kwargs["content"])
                for item in active["20"]["challenge"]:
                    view = click.edit_original_response.await_args.kwargs["view"]
                    click = interaction(cog=cog)
                    click.user = member
                    await view.children[item["answer"]].callback(click)
                click.delete_original_response.assert_awaited_once()
                member.remove_roles.assert_awaited_once()
                self.assertNotIn("20", active)
                self.assertNotIn("20", runtime.raw["joinwatch_verified_members"])
            finally:
                await runtime.owner.close()

    async def test_wave_controls_toggle_and_finish_without_releasing_accounts(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            groups = importlib.import_module("NHCogs.honeypot.joinwatch_groups")
            waves = importlib.import_module("NHCogs.honeypot.joinwatch_waves")
            cog, guild, _, lifecycle, _, now, _, _ = _fixture(groups, count=3)
            owner = waves.JoinwatchWaves(cog)
            cog._joinwatch_waves = owner
            message = _wave_message(cog)
            record = await owner.preview(guild, groups.GroupCriteria(3, 15, 6), 42, now=now)
            record = await owner.confirm(guild, record["id"], 42, True, now=now)
            view = honeypot.joinwatch_commands.WaveControlView(cog, record)
            self.assertEqual([button.label for button in view.children], ["Pause", "Rollback"])
            click = SimpleNamespace(user=SimpleNamespace(id=42), guild=guild, channel=message.channel,
                                    permissions=SimpleNamespace(manage_messages=True),
                                    response=SimpleNamespace(defer=mock.AsyncMock()),
                                    edit_original_response=mock.AsyncMock(), message=message)
            with mock.patch.object(honeypot.discord, "Embed", _OverviewEmbed):
                with self.assertRaises(ValueError):
                    await owner.finish(guild, record["id"], 42, True)
                await view.children[0].callback(click)
                paused = click.message.edit.await_args.kwargs["view"]
                self.assertEqual([button.label for button in paused.children], ["Resume", "Rollback"])
                await paused.children[0].callback(click)
                self.assertEqual([button.label for button in click.message.edit.await_args.kwargs["view"].children], ["Pause", "Rollback"])
                await owner.tick(guild, now=now)
                record = await owner.status(guild, record["id"])
                completed = honeypot.joinwatch_commands.WaveControlView(cog, record)
                self.assertEqual([button.label for button in completed.children], ["Rollback", "Mark finished"])
                rollback = await owner.rollback_preview(guild, record["id"], 42, True)
                entries = copy.deepcopy(lifecycle.entries)
                await completed.children[1].callback(click)
                self.assertEqual(click.message.edit.await_args.kwargs["view"].children, [])
                restored = await waves.JoinwatchWaves(cog).restore(guild)
                self.assertEqual(restored[0]["status"], "finished")
                self.assertEqual(honeypot.joinwatch_commands.WaveControlView(cog, restored[0]).children, [])
                with self.assertRaises(ValueError):
                    await owner.rollback_preview(guild, record["id"], 42, True)
                with self.assertRaises(ValueError):
                    await owner.rollback(guild, record["id"], 42, True, rollback["confirmation_token"])
                self.assertEqual(lifecycle.entries, entries)
                self.assertEqual(lifecycle.releases, [])
                click.edit_original_response.assert_not_awaited()
                for call in click.response.defer.await_args_list:
                    self.assertFalse(call.kwargs.get("thinking", False))

    async def test_protected_member_can_practice_twice_without_changing_existing_restrictions(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime = _runtime(honeypot)
            runtime.cog._is_protected_member.return_value = True
            runtime.cog._channel_is_private = lambda *args: False
            runtime.cog._joinwatch_verification = runtime.owner
            original = copy.deepcopy(runtime.raw)
            ctx = SimpleNamespace(bot=SimpleNamespace(), guild=runtime.member.guild, channel=object(), author=SimpleNamespace(id=99), send=mock.AsyncMock())
            captcha = importlib.import_module("NHCogs.honeypot.captcha")
            rng = SimpleNamespace(choice=lambda choices: choices[0], randint=lambda low, high: low, randrange=lambda stop: 2, shuffle=lambda items: None)
            try:
                with mock.patch.object(captcha.random, "SystemRandom", return_value=rng):
                    for count in (1, 2):
                        await honeypot.Honeypot.captcha_test(runtime.cog, ctx, runtime.member, count)
                        payload = ctx.send.await_args.kwargs
                        self.assertIn("view", payload, "Protected members should get a practice invitation")
                        invitation = payload["view"]
                        self.assertIn("protected", ctx.send.await_args.args[0].lower())
                        stranger = interaction(user_id=21)
                        await invitation.children[0].callback(stranger)
                        self.assertNotIn("attachments", stranger.edit_original_response.await_args.kwargs)
                        click = interaction()
                        await invitation.children[0].callback(click)
                        click.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
                        for index in range(count * 2):
                            question = click.edit_original_response.await_args.kwargs
                            self.assertIn("1 triangle?", question["content"])
                            if count > 1:
                                self.assertIn(f"CAPTCHA {index // 2 + 1} of {count}", question["content"])
                            self.assertIn(f"{index % 2 + 1} of 2", question["content"])
                            self.assertEqual(len(question["view"].children), 6)
                            self.assertTrue(question["attachments"])
                            click = interaction()
                            await question["view"].children[2].callback(click)
                        result = click.edit_original_response.await_args.kwargs
                        self.assertIn("passed", result["content"].lower())
                        self.assertIsNone(result["view"])
                        self.assertEqual(runtime.raw, original)
                        runtime.member.add_roles.assert_not_awaited()
                        runtime.member.remove_roles.assert_not_awaited()
            finally:
                await runtime.owner.close()

    async def test_explicit_enable_admits_existing_timers_instead_of_startup_restoration(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                configured = _ScalarSetting(False)
                guild = SimpleNamespace(id=10)
                owner = SimpleNamespace(check_configuration=mock.AsyncMock(), enable_existing=mock.AsyncMock(return_value=40), restore=mock.AsyncMock())
                cog = SimpleNamespace(_joinwatch_verification=owner, _channel_is_private=lambda *args: True, config=SimpleNamespace(guild=lambda target: SimpleNamespace(joinwatch_captcha_enabled=configured)))
                ctx = moderator_context(guild=guild, send=mock.AsyncMock())
                await honeypot.joinwatch_commands.captcha_toggle(cog, ctx, True)
                self.assertIs(configured.value, True)
                owner.enable_existing.assert_awaited_once_with(guild)
                owner.restore.assert_not_awaited()
                self.assertIn("40", ctx.send.await_args.args[0])

    async def test_moderator_can_arm_inspect_and_disarm_raid_mode(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            cog = honeypot.Honeypot(_Bot(), _operational_support())
            guild = SimpleNamespace(id=123)
            ctx = moderator_context(guild=guild, command=cog.joinwatch_raid, clean_prefix="!", send=mock.AsyncMock())
            cog._channel_is_private = mock.Mock(return_value=True)
            cog._missing_action_permission = mock.Mock(return_value=None)
            cog._joinwatch_verification.check_configuration = mock.AsyncMock()
            cog._case_store.initialize()
            await cog.joinwatch_raid(ctx)
            self.assertEqual(ctx.send.await_args.args, ("Raid verification is off\n`!honeypot joinwatch raid [true|false]`",))
            await cog.joinwatch_raid(ctx, True)
            self.assertEqual(cog._case_store.raid_until(123), 0)
            cog._joinwatch_verification.check_configuration.assert_awaited_once_with(guild)
            await cog.joinwatch_raid(ctx, False)
            self.assertIsNone(cog._case_store.raid_until(123))

    async def test_raid_settings_require_privacy_and_validate_before_saving(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            cog = hp.Honeypot(_Bot(), _operational_support())
            threshold, window = _ScalarSetting(5), _ScalarSetting(120)
            cog.config = SimpleNamespace(guild=lambda _: SimpleNamespace(
                joinwatch_raid_threshold=threshold, joinwatch_raid_join_window_minutes=window,
            ))
            for command, setting, valid, invalid, expected, usage in (
                (cog.joinwatch_raid_threshold, threshold, 7, (1,), "7 matching accounts", "raidthreshold [accounts]"),
                (cog.joinwatch_raid_window, window, 30, (0, 1441), "30 minutes", "raidwindow [minutes]"),
            ):
                with self.subTest(command=usage):
                    ctx = moderator_context(guild=SimpleNamespace(id=10), command=command,
                                            clean_prefix="?", send=mock.AsyncMock())
                    original = setting.value
                    cog._channel_is_private = mock.Mock(return_value=False)
                    await command(ctx, valid)
                    self.assertEqual(setting.value, original)
                    cog._channel_is_private.return_value = True
                    for value in invalid:
                        with self.assertRaises(hp.commands.UserFeedbackCheckFailure):
                            await command(ctx, value)
                        self.assertEqual(setting.value, original)
                    await command(ctx, valid)
                    self.assertEqual(setting.value, valid)
                    ctx.send.reset_mock()
                    await command(ctx)
                    reply = ctx.send.await_args.args[0]
                    self.assertIn(expected, reply)
                    self.assertIn(f"?honeypot joinwatch {usage}", reply)

    async def test_doctor_denies_public_channel_before_reading_configuration(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog._channel_is_private = mock.Mock(return_value=False)
                cog.config = SimpleNamespace(guild=mock.Mock(side_effect=AssertionError("Protected config read")))
                ctx = SimpleNamespace(bot=SimpleNamespace(), guild=SimpleNamespace(id=1), channel=object(), send=mock.AsyncMock())
                await cog.honeypot_doctor(ctx)
                cog.config.guild.assert_not_called()
                self.assertIn("private", ctx.send.await_args.args[0].lower())

    async def test_status_refuses_public_channel_before_reading_state(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)):
                commands = importlib.import_module("NHCogs.honeypot.captcha_commands")
                owner = SimpleNamespace(inspect=mock.AsyncMock())
                cog = SimpleNamespace(_joinwatch_verification=owner, _channel_is_private=lambda *args: False)
                ctx = SimpleNamespace(bot=SimpleNamespace(), guild=SimpleNamespace(id=1), channel=object(), send=mock.AsyncMock())
                await commands.status(cog, ctx, SimpleNamespace(id=2))
                owner.inspect.assert_not_awaited()
                self.assertIn("private", ctx.send.await_args.args[0].lower())

    async def test_stats_preview_uses_current_guild_day_and_shows_zero_fields_without_publishing(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog.config = SimpleNamespace(guild=mock.Mock(side_effect=AssertionError("Protected config read")))
                cog._case_store.initialize()
                now = datetime(2026, 10, 4, 12, tzinfo=timezone.utc)
                cog._case_store.record_daily_stat(10, now, "detections")
                for _ in range(3):
                    cog._case_store.record_daily_stat(10, now - timedelta(days=1), "detections")
                    cog._case_store.record_daily_stat(99, now, "detections")
                before = cog._case_store.get_daily_stats(10, now.date())
                ctx = SimpleNamespace(bot=SimpleNamespace(), guild=SimpleNamespace(id=10), send=mock.AsyncMock())
                with mock.patch.object(honeypot.daily_stats, "datetime", SimpleNamespace(now=lambda tz: now)), mock.patch.object(honeypot.discord, "Embed", _Embed), mock.patch.object(honeypot.discord, "Color", SimpleNamespace(blue=lambda: 1)):
                    await cog.honeypot_stats_preview(ctx)
                    embed = ctx.send.await_args.kwargs['embed']
                    self.assertEqual(embed.title, "Daily summary preview - 2026-10-04 UTC")
                    self.assertIn("Detections: 1\n", embed.fields[0].value)
                    self.assertIn("Extra party guests", embed.fields[1].value)
                    self.assertTrue(embed.fields[1].value.endswith(": 0"))
                    self.assertEqual(cog._case_store.get_daily_stats(10, now.date()), before)
                    cog._case_store.record_wave_enrollment(10, now, "actual-wave-entry")
                    before = cog._case_store.get_daily_stats(10, now.date())
                    await cog.honeypot_stats_preview(ctx)
                embed = ctx.send.await_args.kwargs['embed']
                self.assertTrue(embed.fields[1].value.endswith(": 1"))
                self.assertEqual(cog._case_store.get_daily_stats(10, now.date()), before)
                self.assertFalse(ctx.send.await_args.kwargs['allowed_mentions'].users)

    async def test_criteria_confirmation_checks_owner_and_current_permissions(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                owner = SimpleNamespace(confirm_criteria=mock.AsyncMock())
                cog = SimpleNamespace(bot=SimpleNamespace(), _joinwatch_groups=owner, _channel_is_private=lambda *args: True)
                criteria = {"minimum_accounts": 3, "join_window_minutes": 15, "creation_distance_hours": 6}
                preview = {"criteria": criteria, "previous": criteria}
                view = honeypot.joinwatch_commands.CriteriaConfirmationView(cog, preview, 20)
                click = SimpleNamespace(user=SimpleNamespace(id=21, guild_permissions=SimpleNamespace(manage_messages=True)), permissions=SimpleNamespace(manage_messages=True), guild=SimpleNamespace(id=10), channel=object(), response=SimpleNamespace(defer=mock.AsyncMock()), edit_original_response=mock.AsyncMock(), followup=SimpleNamespace(send=mock.AsyncMock()), message=SimpleNamespace(edit=mock.AsyncMock()))
                await view.children[0].callback(click)
                owner.confirm_criteria.assert_not_awaited()
                click.user.id = 20
                click.permissions.manage_messages = False
                await view.children[0].callback(click)
                owner.confirm_criteria.assert_not_awaited()
                click.permissions.manage_messages = True
                with mock.patch.object(honeypot.discord, "Embed", _OverviewEmbed):
                    await view.children[0].callback(click)
                    self.assertIn("State: confirmed", click.message.edit.await_args.kwargs["embed"].description)
                    cancel = honeypot.joinwatch_commands.CriteriaConfirmationView(cog, preview, 20)
                    await cancel.children[1].callback(click)
                self.assertIn("State: cancelled", click.message.edit.await_args.kwargs["embed"].description)
                self.assertIsNone(click.message.edit.await_args.kwargs["view"])
                click.edit_original_response.assert_not_awaited()
                self.assertEqual(click.followup.send.await_count, 2)
                self.assertTrue(all(not call.kwargs.get("thinking") for call in click.response.defer.await_args_list))
                owner.confirm_criteria.assert_awaited_once_with(click.guild, preview, 20, True)

    async def test_wave_controls_follow_channel_grants_and_denials_not_guild_permissions(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                for guild_allowed, channel_allowed in ((False, True), (True, False)):
                    with self.subTest(guild_allowed=guild_allowed, channel_allowed=channel_allowed):
                        record = {"id": "wave", "moderator_id": 20, "status": "running", "criteria": {"minimum_accounts": 5, "join_window_minutes": 15, "creation_distance_hours": 6}}
                        owner = SimpleNamespace(pause=mock.AsyncMock(return_value=record), status=mock.AsyncMock(return_value=record))
                        cog = SimpleNamespace(bot=SimpleNamespace(), _joinwatch_waves=owner)
                        message = _wave_message(cog)
                        view = honeypot.joinwatch_commands.WaveControlView(cog, record)
                        click = SimpleNamespace(
                            user=SimpleNamespace(id=20, guild_permissions=SimpleNamespace(manage_messages=guild_allowed)),
                            permissions=SimpleNamespace(manage_messages=channel_allowed),
                            guild=SimpleNamespace(id=10), channel=message.channel,
                            response=SimpleNamespace(defer=mock.AsyncMock()),
                            followup=SimpleNamespace(send=mock.AsyncMock()),
                            edit_original_response=mock.AsyncMock(),
                            message=message,
                        )
                        with mock.patch.object(honeypot.discord, "Embed", _OverviewEmbed):
                            await view.children[0].callback(click)
                        if channel_allowed:
                            owner.pause.assert_awaited_once_with(click.guild, "wave", 20, True)
                            click.message.edit.assert_awaited_once()
                        else:
                            owner.pause.assert_not_awaited()
                            click.message.edit.assert_not_awaited()
                            self.assertTrue(click.followup.send.await_args.kwargs["ephemeral"])

    async def test_verify_restoration_registers_shared_persistent_handler_without_publication(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                old_panel = SimpleNamespace(
                    children=[SimpleNamespace(custom_id="honeypot:captcha:verify")],
                    stop=mock.Mock(),
                )
                other_panel = SimpleNamespace(
                    children=[SimpleNamespace(custom_id="another:feature")],
                    stop=mock.Mock(),
                )
                cog.bot.persistent_views = [old_panel, other_panel]
                await honeypot.captcha_commands.restore_panels(cog)
                old_panel.stop.assert_called_once_with()
                other_panel.stop.assert_not_called()
                restored, message_id = cog.bot.restored_views[0]
                self.assertIsNone(restored.timeout)
                self.assertIsNone(message_id)
                self.assertEqual(restored.children[0].custom_id, "honeypot:captcha:verify")
                self.assertIsNone(cog.config._guild_defaults["captcha_panel_message_id"])
