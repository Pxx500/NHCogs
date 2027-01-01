from __future__ import annotations

import copy
import importlib
import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from tests import detection_case_fixtures as cases
from tests.harness import SQLiteLiveMap, _isolated_honeypot_modules, moderator_context
from tests.honeypot_sanction_fakes import FakeSanctions
from tests.test_joinwatch_rejoin import _Embed
from tests.test_manual_punishment import _CommandTree, _source_message


class VerificationTimerTests(unittest.TestCase):
    def test_test_and_passed_entries_never_become_ban_work(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                now = datetime.now(timezone.utc)
                entry = {"role_id": 5, "expires_at": (now - timedelta(days=1)).isoformat()}
                selected = honeypot.joinwatch_state.select_due_joinwatch_assignments(
                    now=now,
                    assignments_enabled=True,
                    pending_assignments={},
                    pending_roles={
                        "1": {**entry, "test": True},
                        "2": {**entry, "verification_state": "release_pending"},
                        "3": entry,
                    },
                )
                self.assertEqual([action.member_id for action in selected.role_actions], [3])


class _Value:
    def __init__(self, values):
        self.values = values

    def __await__(self):
        async def read():
            return copy.deepcopy(self.values)

        return read().__await__()

    async def __aenter__(self):
        return self.values

    async def __aexit__(self, *_args):
        return False


def _runtime(honeypot):
    module = importlib.import_module(f"{honeypot.__package__}.joinwatch_verification")
    role = SimpleNamespace(id=51)
    guild = SimpleNamespace(id=10, get_role=lambda value: role if value == 51 else None)
    member = SimpleNamespace(
        id=20,
        guild=guild,
        roles=[role],
        bot=False,
        created_at=datetime.now(timezone.utc) - timedelta(days=10),
        joined_at=datetime.now(timezone.utc),
        display_name="Member",
        display_avatar=None,
        mention="<@20>",
    )
    member.add_roles = mock.AsyncMock(side_effect=lambda role, **_kw: member.roles.append(role))
    member.remove_roles = mock.AsyncMock(side_effect=lambda role, **_kw: member.roles.remove(role))
    guild.get_member = lambda value: member if value == 20 else None
    now = datetime.now(timezone.utc)
    challenge = {
        "target": "circles",
        "count": 2,
        "answer": 2,
        "tiles": [["circles"] * count for count in (0, 1, 2, 3, 4, 5)],
    }
    raw = {
        "joinwatch_auto_role_id": 51,
        "joinwatch_auto_role_timer_minutes": 60,
        "joinwatch_pending_role_assignments": {},
        "joinwatch_verified_members": {},
        "joinwatch_pending_roles": {
            "20": {
                "incident_id": "incident",
                "role_id": 51,
                "captcha_enabled": True,
                "expires_at": (now + timedelta(hours=1)).isoformat(),
                "verification_state": "active",
                "failures": 0,
                "stage": 0,
                "challenge": [challenge, copy.deepcopy(challenge)],
            }
        },
    }
    config = SimpleNamespace(all=mock.AsyncMock(side_effect=lambda: copy.deepcopy(raw)))

    async def get_raw(*path, default=...):
        if default is ...:
            default = copy.deepcopy(dict(honeypot.settings.DEFAULTS))
            for key in path:
                default = default.get(key) if isinstance(default, dict) else None
        value = raw
        for key in path:
            if not isinstance(value, dict) or key not in value:
                return copy.deepcopy(default)
            value = value[key]
        value = copy.deepcopy(value)
        if isinstance(default, dict) and isinstance(value, dict):
            # Red merges retrieved mappings into an explicitly supplied default.
            default.update(value)
            return default
        return value

    config.get_raw = get_raw
    for key in (
        "joinwatch_pending_roles",
        "joinwatch_pending_role_assignments",
        "joinwatch_verified_members",
    ):
        setattr(config, key, lambda key=key: _Value(raw[key]))
    global_settings = {}

    async def get_global(key, *, default=None):
        return global_settings.get(key, default)

    async def set_global(key, *, value):
        global_settings[key] = value

    cog = SimpleNamespace(
        config=SimpleNamespace(guild=lambda _guild: config),
        _support=SimpleNamespace(config=SimpleNamespace(get_raw=get_global, set_raw=set_global)),
        bot=SimpleNamespace(guilds=[guild], get_cog=lambda _name: None, uptime=now.replace(tzinfo=None)),
        sanctions=FakeSanctions(),
        _is_protected_member=mock.AsyncMock(return_value=False),
        _punitive_effect_allowed=mock.AsyncMock(return_value=True),
        _missing_role_assignment_permission=mock.Mock(return_value=None),
        _get_text_channel_or_thread=mock.Mock(return_value=None),
        _record_operational_failure=mock.AsyncMock(),
    )
    cog._case_store = honeypot.DetectionCaseStore(honeypot.cog_data_path() / "verification.sqlite")
    cog._case_store.initialize()
    raw["joinwatch_pending_roles"] = SQLiteLiveMap(
        cog._case_store, guild.id, "pending_role", raw["joinwatch_pending_roles"]
    )
    raw["joinwatch_pending_role_assignments"] = SQLiteLiveMap(
        cog._case_store, guild.id, "pending_assignment", raw["joinwatch_pending_role_assignments"]
    )
    raw["joinwatch_verified_members"] = SQLiteLiveMap(
        cog._case_store, guild.id, "verified", raw["joinwatch_verified_members"]
    )
    owner = module.JoinwatchVerification(cog)
    cog._joinwatch_verification = owner
    return SimpleNamespace(
        module=module,
        cog=cog,
        raw=raw,
        member=member,
        role=role,
        owner=owner,
        now=now,
    )


def _remove_role(member, role):
    member.roles.remove(role)
    return True


def _configured_group_runtime(honeypot):
    runtime = _runtime(honeypot)
    runtime.raw["joinwatch_pending_roles"].clear()
    runtime.member.roles.clear()
    runtime.role.mention = "<@&51>"
    panel = SimpleNamespace(components=[SimpleNamespace(children=[
        SimpleNamespace(custom_id="honeypot:captcha:verify")
    ])])
    channels = {
        88: SimpleNamespace(id=88, guild=runtime.member.guild, send=mock.AsyncMock(),
                            overwrites_for=lambda _: SimpleNamespace(view_channel=None, read_message_history=None),
                            fetch_message=mock.AsyncMock(return_value=panel),
                            permissions_for=lambda _role: SimpleNamespace(view_channel=True, read_message_history=True)),
        89: SimpleNamespace(id=89, send=mock.AsyncMock()),
    }
    runtime.raw.update(joinwatch_groups_enabled=True,
                       captcha_channel=88, captcha_log_channel=89,
                       captcha_panel_channel_id=88, captcha_panel_message_id=99,
                       joinwatch_auto_role_random_delay_enabled=True,
                       joinwatch_auto_role_random_delay_min_minutes=1,
                       joinwatch_auto_role_random_delay_max_minutes=1)
    runtime.cog._get_text_channel_or_thread = mock.Mock(side_effect=lambda _guild, channel_id: channels.get(channel_id))
    runtime.cog._channel_is_private = mock.Mock(side_effect=lambda _guild, channel: channel.id == 89)
    runtime.cog._missing_channel_permissions = mock.Mock(return_value=None)
    runtime.cog._get_member_or_fetch = mock.AsyncMock(side_effect=lambda _guild, user_id: runtime.member if user_id == 20 else None)
    runtime.cog._increment_stat = mock.AsyncMock()
    runtime.cog._record_daily_stat = mock.AsyncMock()
    return runtime, channels


def _test_alert_runtime(honeypot):
    runtime, channels = _configured_group_runtime(honeypot)
    channel = channels[89]
    alert = SimpleNamespace(id=123, channel=channel, edit=mock.AsyncMock())
    channel.send.return_value = alert
    channel.get_partial_message = mock.Mock(return_value=alert)
    return runtime, channel, alert


def _case_runtime(honeypot, directory):
    runtime = _runtime(honeypot)
    runtime.cog.bot.get_guild = lambda _guild_id: runtime.member.guild
    case = runtime.cog._case_store.append_message(
        honeypot.NewMessage(guild_id=10, user_id=20, channel_id=30, message_id=40,
                            content="evidence", created_at=runtime.now,
                            jump_url="https://discord.test/40", attachments=()), (),
    ).case
    operation = runtime.cog._case_store.ensure_operation(
        case.case_id, honeypot.OperationType.ROLE_APPLY, f"role-apply:{case.case_id}:51"
    )
    runtime.cog._remove_review_mute_role = mock.AsyncMock(
        side_effect=lambda member, role, reason: _remove_role(member, role)
    )
    return runtime, case, operation


async def _apply_case(honeypot, runtime, operation):
    store = runtime.cog._case_store
    claimed = store.claim_operation(operation.operation_id, runtime.now)
    context = cases.handler_context(honeypot, runtime.cog, claimed, runtime.now)
    handler = importlib.import_module(f"{honeypot.__package__}.operations.role_apply")
    outcome = await handler.role_apply_handler(runtime.cog, context)
    store.complete_operation(claimed.operation_id, claimed.claim_token, runtime.now, outcome.result)


async def _release_case(honeypot, runtime, case):
    store = runtime.cog._case_store
    cases.finish_case(honeypot, runtime.cog, case.case_id, runtime.now,
        final_operations=(("role_release", f"role-release:{case.case_id}:51"),))
    operation = next(item for item in store.get_case(case.case_id).operations
                     if item.operation_type == honeypot.OperationType.ROLE_RELEASE)
    claimed = store.claim_operation(operation.operation_id, runtime.now)
    context = cases.handler_context(honeypot, runtime.cog, claimed, runtime.now)
    handler = importlib.import_module(f"{honeypot.__package__}.operations.role_release")
    await handler.role_release_handler(runtime.cog, context)


async def _accept_manual_role(honeypot, runtime):
    module = importlib.import_module(f"{honeypot.__package__}.manual_punishment")
    runtime.role.name = "Containment"
    runtime.role.position = 5
    evidence = SimpleNamespace(id=900)
    runtime.member.guild.get_channel = lambda channel_id: evidence if channel_id == 900 else None
    runtime.raw.update(manual_evidence_channel=900,
                       manual_punishment_roles={"51": {"source_channel_ids": [100]}})
    runtime.cog.bot.tree = _CommandTree()
    runtime.cog._channel_is_private = mock.Mock(return_value=True)
    runtime.cog._missing_channel_permissions = mock.Mock(return_value=None)
    source = _source_message(guild=runtime.member.guild)
    interaction = SimpleNamespace(user=SimpleNamespace(id=99),
                                  permissions=SimpleNamespace(manage_messages=True),
                                  followup=SimpleNamespace(send=mock.AsyncMock()))
    with mock.patch.object(module.publication, "create_private_audit", mock.AsyncMock(
        return_value=SimpleNamespace(primary=SimpleNamespace(jump_url="https://discord.test/audit")))), \
        mock.patch.object(module.publication, "finalize_private_audit", mock.AsyncMock()), \
        mock.patch.object(module.publication, "publish_public_result", mock.AsyncMock(return_value=None)):
        await module.ManualPunishmentController(runtime.cog).execute(
            interaction, source, module.PunishmentSelection(role_ids=(51,)),
            reason="Keep this restriction", mute_duration_label=None, mute_duration_seconds=None,
        )
    source.delete.assert_awaited_once()


async def _question(runtime, *, now=None):
    result = await runtime.owner.start(runtime.member, now=now)
    if result.status == "preparing":
        await runtime.owner.preparation.wait()
        result = await runtime.owner.start(runtime.member, now=now)
    return result


class VerificationLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_context_redaction_preserves_active_restriction_and_challenge(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime = _runtime(honeypot)
            entry = runtime.raw["joinwatch_pending_roles"]["20"]
            entry["history"] = {
                "captured_at": runtime.now.isoformat(), "history_origin": "enrollment",
                "profile": {"username": "private"}, "activity": {"messages": 5},
                "first_join": {"first_joined_at": runtime.now.isoformat()},
            }
            runtime.owner._planned[(10, 20)] = copy.deepcopy(entry)
            runtime.owner.event(entry, "enrolled", now=runtime.now)
            before = copy.deepcopy(entry)
            try:
                await runtime.owner.persist_history(runtime.member.guild, 20, entry)
                await runtime.owner.redact_user_context(20)
                await runtime.owner.redact_user_context(20)
                current = runtime.raw["joinwatch_pending_roles"]["20"]
                for field in ("incident_id", "role_id", "expires_at", "failures", "stage",
                              "challenge", "verification_state"):
                    self.assertEqual(current[field], before[field])
                self.assertIsNone(current["history"]["profile"])
                self.assertIsNone(current["history"]["activity"])
                self.assertIsNone(runtime.owner._planned[(10, 20)]["history"]["profile"])
                self.assertIn(runtime.role, runtime.member.roles)
                history = await runtime.owner.export_history(10)
                self.assertEqual(len(history["events"]), 1)
                self.assertIsNone(history["incidents"][0]["profile"])
                self.assertIsNone(history["incidents"][0]["activity"])
                await runtime.owner.restore()
                restored = await runtime.owner.export_history(10)
                self.assertIsNone(restored["incidents"][0]["profile"])
                self.assertEqual((await _question(runtime)).status, "question")
                self.assertIn(runtime.role, runtime.member.roles)
            finally:
                await runtime.owner.close()

    async def test_cancelled_assignments_do_not_remain_pending_in_history(self):
        for wave in (False, True):
            with self.subTest(wave=wave), TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime = _runtime(honeypot)
                runtime.raw["joinwatch_pending_roles"].clear()
                entry = {"incident_id": "cancel-me", "source": "wave" if wave else "join", "wave_id": "wave"}
                try:
                    await honeypot.joinwatch_state.store_pending_assignment(
                        runtime.cog, runtime.member, 51, runtime.now, incident=entry
                    )
                    if wave:
                        await runtime.owner.cancel_wave_preparation(runtime.member.guild, "wave")
                    else:
                        await honeypot.joinwatch_state.clear_pending_assignments(runtime.cog, runtime.member.guild)
                    history = await runtime.owner.export_history(10)
                    self.assertEqual(history["incidents"][0]["outcome"], "cancelled")
                    self.assertEqual(runtime.raw["joinwatch_pending_role_assignments"], {})
                finally:
                    await runtime.owner.close()

    async def test_preparation_error_is_archived_without_using_an_answer_attempt(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime = _runtime(honeypot)
            try:
                captcha = importlib.import_module(f"{honeypot.__package__}.captcha")
                with mock.patch.object(captcha, "render_challenge", side_effect=OSError("render failed")) as failed:
                    self.assertEqual((await runtime.owner.start(runtime.member)).status, "preparing")
                    await runtime.owner.preparation.wait()
                with mock.patch.object(captcha, "render_challenge", wraps=captcha.render_challenge) as retry:
                    self.assertEqual((await runtime.owner.start(runtime.member)).status, "preparing")
                    await runtime.owner.preparation.wait()
                    self.assertEqual((await runtime.owner.start(runtime.member)).status, "question")
                self.assertEqual(retry.call_args_list[0], failed.call_args)
                history = await runtime.owner.export_history(10)
                self.assertEqual([event["kind"] for event in history["events"]].count("preparation_failed"), 1)
                self.assertEqual(history["incidents"][0]["failures"], 0)
            finally:
                await runtime.owner.close()

    async def test_moderator_privacy_deletion_is_not_undone_by_active_incident(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime = _runtime(honeypot)
            entry = runtime.raw["joinwatch_pending_roles"]["20"]
            entry["enrollment_moderator"] = 99
            try:
                await runtime.owner.persist_history(runtime.member.guild, 20, entry)
                await runtime.owner.delete_user_data(99)
                await runtime.owner.restore()
                history = await runtime.owner.export_history(10)
                self.assertIsNone(history["incidents"][0]["enrollment_moderator"])
            finally:
                await runtime.owner.close()

    async def test_history_outage_does_not_hold_solved_role_and_restore_settles_once(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime = _runtime(honeypot)
            try:
                await runtime.owner.restore()
                with mock.patch.object(runtime.cog._case_store, "save_verification_history", side_effect=OSError("disk unavailable")):
                    result = await runtime.owner.release(runtime.member, outcome="passed")
                self.assertEqual(result.status, "complete")
                self.assertNotIn(runtime.role, runtime.member.roles)
                self.assertEqual(runtime.raw["joinwatch_pending_roles"]["20"]["history_terminal"], "passed")
                await runtime.owner.restore()
                await runtime.owner.restore()
                self.assertNotIn("20", runtime.raw["joinwatch_pending_roles"])
                history = await runtime.owner.export_history(10)
                self.assertEqual(history["incidents"][0]["outcome"], "passed")
                self.assertEqual([event["kind"] for event in history["events"]], ["completed"])
                runtime.member.remove_roles.assert_awaited_once()
            finally:
                await runtime.owner.close()

    async def test_restore_adopts_absent_old_timer_and_preserves_its_history(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime = _runtime(honeypot)
            entry = runtime.raw["joinwatch_pending_roles"]["20"]
            entry.pop("incident_id")
            entry["captcha_enabled"] = False
            entry["failures"] = 1
            original = copy.deepcopy(entry)
            runtime.member.guild.get_member = lambda _value: None
            try:
                await runtime.owner.restore()
                adopted = runtime.raw["joinwatch_pending_roles"]["20"]
                for key, value in original.items():
                    self.assertEqual(adopted[key], value)
                identity = adopted["incident_id"]
                await runtime.owner.restore()
                history = await runtime.owner.export_history(10)
                self.assertEqual(len(history["incidents"]), 1)
                self.assertEqual(history["incidents"][0]["incident_id"], identity)
                self.assertEqual(history["incidents"][0]["history_origin"], "adopted_active_state")
            finally:
                await runtime.owner.close()

    async def test_batch_captcha_deduplicates_mixed_targets_and_uses_short_confirmations(self):
        with (TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot,
              mock.patch.object(honeypot.captcha_commands, "expire_message") as expire):
            runtime, channels = _configured_group_runtime(honeypot)
            cog, guild = runtime.cog, runtime.member.guild
            second = copy.copy(runtime.member)
            second.id, second.roles = 21, []
            second.add_roles = mock.AsyncMock(side_effect=lambda role, **kw: second.roles.append(role))
            cog._get_member_or_fetch.side_effect = lambda _guild, uid: {20: runtime.member, 21: second}.get(uid)
            cog.config.guild(guild).captcha_channel = mock.AsyncMock(return_value=88)
            cog._missing_action_permission = mock.Mock(return_value=None)
            channels[88].send = mock.AsyncMock()
            channels[88].overwrites_for = mock.Mock(return_value=SimpleNamespace(view_channel=None, read_message_history=None))
            ctx = moderator_context(guild=guild, channel=channels[89], author=SimpleNamespace(id=99), send=mock.AsyncMock())
            try:
                with mock.patch.object(runtime.owner, "_audit", mock.AsyncMock()):
                    await honeypot.Honeypot.captcha_member(cog, ctx, 20, 404, 21, 20)
                self.assertEqual(channels[88].send.await_count, 2)
                self.assertEqual(expire.call_args_list, [mock.call(cog.bot, channels[88].send.return_value, 25)] * 2)
                self.assertEqual(ctx.send.await_args.args[0].splitlines(), [
                    "<@20> Captcha is active, ping sent", "<@404> Couldn't find that member on this server",
                    "<@21> Captcha is active, ping sent"])
                channels[88].fetch_message.assert_awaited_once()
            finally:
                await runtime.owner.close()

    async def test_raid_worker_enrolls_and_invites_queued_member_once(self):
        with (TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot,
              mock.patch.object(honeypot.captcha_commands, "expire_message") as expire):
            runtime, channels = _configured_group_runtime(honeypot)
            cog, guild = runtime.cog, runtime.member.guild
            groups = honeypot.JoinwatchGroups(cog)
            cog.bot.cog_disabled_in_guild = mock.AsyncMock(return_value=False)
            cog.config.guild(guild).captcha_channel = mock.AsyncMock(return_value=88)
            cog._missing_action_permission = mock.Mock(return_value=None)
            channels[88].send = mock.AsyncMock()
            channels[88].overwrites_for = mock.Mock(return_value=SimpleNamespace(view_channel=None, read_message_history=None))
            await groups.set_raid(guild, True)
            cog._case_store.observe_raid_join(guild.id, runtime.member.id, observed=1000, earliest=400, backfill_from=400, extend_until=1900, group_matches=())
            try:
                captcha = importlib.import_module(f"{honeypot.__package__}.captcha")
                with mock.patch.object(runtime.owner, "_audit", mock.AsyncMock()):
                    with mock.patch.object(captcha, "render_challenge", side_effect=OSError("render failed")) as failed:
                        await groups.drain_raid(guild)
                    self.assertEqual(cog._case_store.raid_queue(guild.id), (runtime.member.id,))
                    runtime.member.add_roles.assert_not_awaited()
                    with mock.patch.object(captcha, "render_challenge", wraps=captcha.render_challenge) as retry:
                        await groups.drain_raid(guild)
                        self.assertEqual(retry.call_args_list[0], failed.call_args)
                    await groups.drain_raid(guild)
                self.assertEqual(runtime.raw["joinwatch_pending_roles"]["20"]["source"], "raid")
                self.assertIn(runtime.role, runtime.member.roles)
                self.assertEqual(cog._case_store.raid_queue(guild.id), ())
                self.assertEqual(channels[88].send.await_count, 1)
                expire.assert_called_once_with(cog.bot, channels[88].send.return_value, 25)
            finally:
                await runtime.owner.close()

    async def test_manual_captcha_command_invites_once_and_bans_only_after_expiry(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime, channels = _configured_group_runtime(honeypot)
            cog, guild = runtime.cog, runtime.member.guild
            runtime.raw.update(joinwatch_auto_role_enabled=False, joinwatch_auto_role_action="kick")
            guild.me = SimpleNamespace(id=9)
            guild.ban = mock.AsyncMock()
            alert = SimpleNamespace(id=77, channel=channels[89], edit=mock.AsyncMock())
            channels[89].send.return_value = alert
            channels[89].get_partial_message = lambda _id: alert
            channels[88].send = mock.AsyncMock()
            cog.config.guild(guild).captcha_channel = mock.AsyncMock(return_value=88)
            cog._missing_action_permission = mock.Mock(return_value=None)
            cog._schedule_post_ban_sweep = mock.Mock()
            ctx = SimpleNamespace(bot=SimpleNamespace(), guild=guild, channel=SimpleNamespace(id=100), author=SimpleNamespace(id=99), send=mock.AsyncMock())
            command = honeypot.Honeypot.captcha_member
            self.assertEqual(command.qualified_name, "captcha")
            self.assertEqual(command.callback.has_permissions, {"manage_messages": True})
            try:
                with mock.patch.object(honeypot.discord, "Embed", _Embed), mock.patch.object(
                    honeypot.discord, "Color", SimpleNamespace(orange=lambda: 1)
                ):
                    cog._missing_action_permission.return_value = "missing internal permission"
                    await command(cog, ctx, 20)
                    self.assertEqual(ctx.send.await_args.args, ("Verification is unavailable",))
                    runtime.member.add_roles.assert_not_awaited()
                    cog._missing_action_permission.return_value = None
                    channels[88].overwrites_for = mock.Mock(return_value=SimpleNamespace(view_channel=None, read_message_history=None))
                    await command(cog, ctx, 20)
                    self.assertEqual(ctx.send.await_args.args, ("Captcha is active, ping sent",))
                    entry = runtime.raw["joinwatch_pending_roles"]["20"]
                    self.assertFalse(entry["test"])
                    self.assertEqual(entry["source"], "manual")
                    self.assertEqual(entry["enrollment_moderator"], 99)
                    deadline = entry["expires_at"]
                    await command(cog, ctx, 20)
                    self.assertEqual(ctx.send.await_args.args, ("No new verification was started",))
                    self.assertEqual(runtime.raw["joinwatch_pending_roles"]["20"]["expires_at"], deadline)
                    channels[88].send.assert_awaited_once()
                    self.assertEqual(channels[88].send.await_args.kwargs["allowed_mentions"].users, [runtime.member])
                    await honeypot.joinwatch.joinwatch_auto_role_loop(cog)
                    guild.ban.assert_not_awaited()
                    entry["expires_at"] = (runtime.now - timedelta(seconds=1)).isoformat()
                    await honeypot.joinwatch.joinwatch_auto_role_loop(cog)
                    await honeypot.joinwatch.joinwatch_auto_role_loop(cog)
                    guild.ban.assert_awaited_once()
                    self.assertEqual(guild.ban.await_args.args, (runtime.member,))
                    self.assertEqual(guild.ban.await_args.kwargs["reason"], "CAPTCHA verification deadline expired")
                    self.assertNotIn("20", runtime.raw["joinwatch_pending_roles"])
            finally:
                await runtime.owner.close()

    async def test_manual_captcha_rejects_member_denied_view_or_history(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime, channels = _configured_group_runtime(honeypot)
            cog, guild = runtime.cog, runtime.member.guild
            cog.config.guild(guild).captcha_channel = mock.AsyncMock(return_value=88)
            cog._missing_action_permission = mock.Mock(return_value=None)
            ctx = SimpleNamespace(bot=SimpleNamespace(), guild=guild, channel=channels[89], author=SimpleNamespace(id=99), send=mock.AsyncMock())
            try:
                for permission in ("view_channel", "read_message_history"):
                    with self.subTest(permission=permission):
                        overwrite = SimpleNamespace(view_channel=None, read_message_history=None)
                        setattr(overwrite, permission, False)
                        channels[88].overwrites_for = mock.Mock(return_value=overwrite)
                        with self.assertRaisesRegex(honeypot.commands.UserFeedbackCheckFailure, "denied access"):
                            await honeypot.Honeypot.captcha_member(cog, ctx, 20)
                        runtime.member.add_roles.assert_not_awaited()
                        self.assertNotIn("20", runtime.raw["joinwatch_pending_roles"])
                other_role = SimpleNamespace(id=425)
                runtime.member.roles.append(other_role)
                neutral = SimpleNamespace(view_channel=None, read_message_history=None)
                grants = SimpleNamespace(view_channel=True, read_message_history=True)
                denies = SimpleNamespace(view_channel=False, read_message_history=False)
                overwrites = {other_role.id: denies}
                channels[88].overwrites_for = lambda target: overwrites.get(target.id, neutral)
                with self.assertRaisesRegex(honeypot.commands.UserFeedbackCheckFailure, "denied access"):
                    await honeypot.Honeypot.captcha_member(cog, ctx, 20)
                runtime.member.add_roles.assert_not_awaited()
                overwrites[runtime.role.id] = grants
                self.assertTrue(honeypot.captcha_commands.can_read_panel_after_assignment(channels[88], runtime.member, runtime.role))
            finally:
                await runtime.owner.close()

    async def test_manual_captcha_can_retry_after_rejected_or_interrupted_role_assignment(self):
        for status in (403, 503):
            with self.subTest(status=status), TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime = _runtime(honeypot)
                runtime.raw["joinwatch_pending_roles"].clear()
                runtime.member.roles.clear()
                member, owner = runtime.member, runtime.owner
                error = honeypot.discord.HTTPException("role request failed")
                error.status = status
                apply_role = member.add_roles.side_effect
                member.add_roles.side_effect = error
                try:
                    first = await owner.enroll_member(member, source="manual", moderator_id=99)
                    self.assertEqual(first.status, "error")
                    if status == 503:
                        self.assertEqual((await owner.inspect(member, include_interrupted=True))["verification_state"], "enrolling")
                        member.guild.fetch_member = mock.AsyncMock(return_value=member)
                        member.roles.append(runtime.role)
                        blocked = await owner.release(member, outcome="manual", moderator_id=99, reason="reviewed")
                        self.assertEqual(blocked.status, "role_review")
                        member.remove_roles.assert_not_awaited()
                        member.roles.clear()
                        resolved = await owner.release(member, outcome="manual", moderator_id=99, reason="reviewed")
                        self.assertEqual(resolved.status, "complete")
                    member.add_roles.side_effect = apply_role
                    retry_time = datetime.now(timezone.utc)
                    result = await owner.enroll_member(member, source="manual", moderator_id=99)
                    self.assertEqual(result.status, "enrolled")
                    self.assertNotEqual(first.incident_id, result.incident_id)
                    self.assertGreaterEqual(result.deadline, retry_time + timedelta(minutes=60))
                finally:
                    await owner.close()

    async def test_manual_captcha_pass_cancels_ban_and_existing_test_is_never_promoted(self):
        for source in ("test", "manual"):
            with self.subTest(source=source), TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime = _runtime(honeypot)
                runtime.raw["joinwatch_pending_roles"].clear()
                runtime.member.roles.clear()
                try:
                    self.assertEqual((await runtime.owner.enroll_member(runtime.member, source=source, moderator_id=99)).status, "enrolled")
                    self.assertEqual((await runtime.owner.enroll_member(runtime.member, source="manual", moderator_id=99)).status, "active")
                    entry = runtime.raw["joinwatch_pending_roles"]["20"]
                    self.assertEqual(entry["test"], source == "test")
                    question = await _question(runtime)
                    answers = [row["answer"] for row in entry["challenge"]]
                    await runtime.owner.submit(runtime.member, question.session_id, 0, answers[0])
                    result = await runtime.owner.submit(runtime.member, question.session_id, 1, answers[1])
                    self.assertEqual(result.status, "complete")
                    self.assertNotIn("20", runtime.raw["joinwatch_pending_roles"])
                    self.assertNotIn(runtime.role, runtime.member.roles)
                finally:
                    await runtime.owner.close()

    async def test_successful_timer_ban_is_not_repeated_during_archive_outage(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime = _runtime(honeypot)
            guild = runtime.member.guild
            guild.me = SimpleNamespace(id=9)
            guild.ban = mock.AsyncMock()
            runtime.raw.update(joinwatch_auto_role_enabled=True, joinwatch_auto_role_action="ban")
            runtime.raw["joinwatch_pending_roles"]["20"]["expires_at"] = (runtime.now - timedelta(minutes=1)).isoformat()
            runtime.cog._get_member_or_fetch = mock.AsyncMock(return_value=runtime.member)
            runtime.cog._missing_action_permission = mock.Mock(return_value=None)
            runtime.cog._schedule_post_ban_sweep = mock.Mock()
            runtime.cog._record_daily_stat = mock.AsyncMock()
            runtime.cog._increment_stat = mock.AsyncMock()
            runtime.member.name = "name_before_ban"
            entry = runtime.raw["joinwatch_pending_roles"]["20"]
            await runtime.owner.capture_enrollment(runtime.member, entry)
            runtime.member.name = "changed_before_ban"
            runtime.cog.sanctions.case_number = 77
            try:
                with mock.patch.object(runtime.cog._case_store, "save_verification_history", side_effect=OSError("disk unavailable")):
                    await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)
                    await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)
                guild.ban.assert_awaited_once()
                self.assertEqual(runtime.raw["joinwatch_pending_roles"]["20"]["history_terminal"], "timer_banned")
                await runtime.owner.restore()
                history = await runtime.owner.export_history(10)
                self.assertEqual(history["incidents"][0]["outcome"], "timer_banned")
                self.assertEqual(history["incidents"][0]["modlog_case_number"], 77)
                self.assertEqual(history["incidents"][0]["profile"]["username"], "name_before_ban")
                self.assertEqual(history["incidents"][0]["pre_action"]["profile"]["username"], "changed_before_ban")
                self.assertNotIn("20", runtime.raw["joinwatch_pending_roles"])
            finally:
                await runtime.owner.close()

    async def test_kick_avoidance_warning_recovers_by_case_number_after_member_rejoins(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime = _runtime(honeypot)
            member, cog = runtime.member, runtime.cog
            guild = member.guild
            guild.me = SimpleNamespace(id=9)
            cog._create_kick_fail_warning = lambda *args, **kwargs: honeypot.Honeypot._create_kick_fail_warning(
                cog, *args, **kwargs,
            )
            settings = honeypot.GuildSettings.from_mapping({
                "joinwatch_auto_role_action": "kick", "automated_kick_fail_warning": True,
            })
            run = honeypot.joinwatch._execute_joinwatch_action
            try:
                with mock.patch.object(runtime.owner, "finish", side_effect=OSError("archive unavailable")):
                    with self.assertRaisesRegex(OSError, "archive unavailable"):
                        await run(cog, guild, None, member.id, settings, reason="suspicious account",
                                  incident=runtime.raw["joinwatch_pending_roles"]["20"])
                entry = runtime.raw["joinwatch_pending_roles"]["20"]
                self.assertEqual(entry["pre_action"]["action"], "warning")
                cog.sanctions.enabled.return_value = False
                await runtime.owner.settle_history(guild, adopt=True)
                self.assertIn("20", runtime.raw["joinwatch_pending_roles"])
                cog.sanctions.completed_case.assert_not_awaited()
                selection = honeypot.joinwatch_state.select_due_joinwatch_assignments(
                    now=runtime.now + timedelta(days=1), assignments_enabled=True,
                    pending_assignments={}, pending_roles={"20": entry},
                )
                self.assertFalse(selection.role_actions)
                cog.sanctions.enabled.return_value = True
                guild.get_member = mock.Mock(return_value=member)
                await runtime.owner.settle_history(guild, adopt=True)
                guild.get_member.assert_not_called()
                cog.sanctions.execute.assert_awaited_once()
                call = cog.sanctions.execute.await_args.kwargs
                self.assertEqual((call["action"], call["points"]), ("warning", 0))
                history = await runtime.owner.export_history(guild.id)
                self.assertEqual(history["incidents"][0]["outcome"], "member_absent")
                self.assertEqual(history["incidents"][0]["modlog_case_number"], 1)
            finally:
                await runtime.owner.close()

    async def test_pass_survives_timer_removal_without_captcha_secrets(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime = _runtime(honeypot)
            try:
                runtime.raw["joinwatch_pending_roles"].clear()
                runtime.member.roles.clear()
                await runtime.owner.enroll_test(runtime.member, moderator_id=99)
                question = await _question(runtime)
                answers = [row["answer"] for row in runtime.raw["joinwatch_pending_roles"]["20"]["challenge"]]
                await runtime.owner.submit(runtime.member, question.session_id, 0, answers[0])
                result = await runtime.owner.submit(runtime.member, question.session_id, 1, answers[1])
                self.assertEqual(result.status, "complete")
                history = await runtime.owner.export_history(10)
                incident = history["incidents"][0]
                self.assertEqual(incident["outcome"], "passed")
                self.assertTrue(incident["test"])
                self.assertEqual(incident["enrollment_moderator"], "99")
                self.assertEqual([row["kind"] for row in sorted(history["events"], key=lambda row: row["occurred_at"])],
                                 ["enrolled", "started", "stage_passed", "passed", "completed"])
                self.assertNotIn("20", runtime.raw["joinwatch_pending_roles"])
                exported = json.dumps(history)
                for secret in ("challenge", "session_id", "answer", "avatar"):
                    self.assertNotIn(secret, exported)
            finally:
                await runtime.owner.close()

    async def test_completion_updates_existing_joinwatch_alert_instead_of_sending_a_captcha_log(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime = _runtime(honeypot)
            # Discord acknowledges the removal before the member cache updates.
            runtime.member.remove_roles = mock.AsyncMock()
            message = SimpleNamespace(edit=mock.AsyncMock())
            alerts = SimpleNamespace(id=89, get_partial_message=mock.Mock(return_value=message), send=mock.AsyncMock())
            captcha_logs = SimpleNamespace(id=90, send=mock.AsyncMock())
            runtime.raw["captcha_log_channel"] = captcha_logs.id
            runtime.raw["joinwatch_pending_roles"]["20"].update(alert_channel_id=89, alert_message_id=123)
            runtime.cog._get_text_channel_or_thread.side_effect = lambda guild, channel_id: {89: alerts, 90: captcha_logs}.get(channel_id)
            runtime.cog._channel_is_private = lambda *args: True
            try:
                with mock.patch.object(honeypot.discord, "Embed", _Embed), mock.patch.object(honeypot.discord, "Color", SimpleNamespace(orange=lambda: 1)):
                    result = await runtime.owner.release(runtime.member, moderator_id=99, reason="Manual verification")
                self.assertEqual(result.status, "complete")
                alerts.send.assert_not_awaited()
                captcha_logs.send.assert_not_awaited()
                alerts.get_partial_message.assert_called_once_with(123)
                fields = {field.name: field.value for field in message.edit.await_args.kwargs["embed"].fields}
                self.assertEqual(fields["Auto-role:"], "Removed")
                self.assertIn("Completed", fields["CAPTCHA:"])
                self.assertEqual(fields["Resolved by"], "<@99>")
            finally:
                await runtime.owner.close()

    async def test_test_deadline_is_one_day_and_does_not_follow_the_ban_timer(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt = _runtime(hp)
            self.addAsyncCleanup(rt.owner.close)
            active = rt.raw["joinwatch_pending_roles"]
            active.clear()
            rt.member.roles.clear()
            await rt.owner.enroll_test(rt.member, count=3)
            deadline = datetime.fromisoformat(active["20"]["applied_at"]) + timedelta(days=1)
            self.assertEqual(active["20"]["expires_at"], deadline.isoformat())
            await hp.joinwatch_state.reschedule_pending_roles(rt.cog, rt.member.guild, 60, 10)
            await rt.owner.enroll_test(rt.member)
            self.assertEqual(active["20"]["expires_at"], deadline.isoformat())
            question = await _question(rt, now=deadline - timedelta(seconds=1))
            self.assertEqual(question.status, "question")
            answer = active["20"]["challenge"][0]["answer"]
            result = await rt.owner.submit(rt.member, question.session_id, 0, answer, now=deadline)
            self.assertEqual(result.status, "test_expired")
            self.assertEqual((await rt.owner.start(rt.member, now=deadline)).status, "test_expired")
            self.assertEqual(active["20"]["stage"], 0)

    async def test_expired_test_releases_role_without_punishment_and_updates_log(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt, channel, alert = _test_alert_runtime(hp)
            self.addAsyncCleanup(rt.owner.close)
            rt.member.guild.ban = mock.AsyncMock()
            rt.member.kick = mock.AsyncMock()
            active = rt.raw["joinwatch_pending_roles"]
            with mock.patch.object(hp.discord, "Embed", _Embed), mock.patch.object(
                hp.discord, "Color", SimpleNamespace(orange=lambda: 1)
            ):
                await rt.owner.enroll_test(rt.member, count=3)
                active["20"].update(
                    applied_at=(rt.now - timedelta(days=1)).isoformat(), expires_at=rt.now.isoformat()
                )
                await hp.joinwatch.joinwatch_auto_role_loop(rt.cog)
                await hp.joinwatch.joinwatch_auto_role_loop(rt.cog)
            self.assertNotIn("20", active)
            self.assertNotIn("20", rt.raw["joinwatch_verified_members"])
            rt.member.remove_roles.assert_awaited_once()
            rt.member.guild.ban.assert_not_awaited()
            rt.member.kick.assert_not_awaited()
            channel.send.assert_awaited_once()
            alert.edit.assert_awaited_once()
            fields = {f.name: f.value for f in alert.edit.await_args.kwargs["embed"].fields}
            self.assertIn("expired", fields["CAPTCHA:"].lower())
            history = await rt.owner.export_history(10)
            self.assertEqual(history["incidents"][0]["outcome"], "expired")

    async def test_expired_test_retries_removal_and_never_grants_verification(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt = _runtime(hp)
            self.addAsyncCleanup(rt.owner.close)
            active = rt.raw["joinwatch_pending_roles"]
            active["20"].update(test=True, applied_at=(rt.now - timedelta(days=2)).isoformat())
            rt.cog._missing_role_assignment_permission.return_value = "missing"
            await rt.owner.restore()
            self.assertEqual(active["20"]["completion_outcome"], "expired")
            self.assertEqual((await rt.owner.start(rt.member)).status, "test_expired")
            rt.cog._missing_role_assignment_permission.return_value = None
            await hp.joinwatch.joinwatch_auto_role_loop(rt.cog)
            rt.member.remove_roles.assert_awaited_once()
            self.assertNotIn("20", active)
            self.assertFalse(rt.raw["joinwatch_verified_members"])

    async def test_interrupted_test_expires_whether_or_not_discord_applied_the_role(self):
        for role_state in ("absent", "applied", "manual"):
            with self.subTest(role_state=role_state), TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
                rt = _runtime(hp)
                self.addAsyncCleanup(rt.owner.close)
                rt.raw["joinwatch_pending_roles"].clear()
                rt.member.roles.clear()
                apply = rt.member.add_roles.side_effect
                error = hp.discord.HTTPException("uncertain role assignment")
                error.status = 503
                rt.member.add_roles.side_effect = error
                first = await rt.owner.enroll_test(rt.member)
                self.assertEqual(first.status, "error")
                pending = rt.raw["joinwatch_pending_role_assignments"]
                if role_state != "absent":
                    rt.member.roles.append(rt.role)
                if role_state == "manual":
                    await hp.joinwatch_state.mark_manual_role_reason(rt.cog, rt.member, {rt.role.id})
                await rt.owner.restore()
                self.assertEqual((await rt.owner.eligibility(rt.member)).status, "pending")
                pending["20"]["expires_at"] = rt.now.isoformat()
                await hp.joinwatch.joinwatch_auto_role_loop(rt.cog)
                self.assertFalse(pending)
                self.assertFalse(rt.raw["joinwatch_pending_roles"])
                self.assertFalse(rt.raw["joinwatch_verified_members"])
                self.assertEqual(rt.member.remove_roles.await_count, int(role_state == "applied"))
                if role_state != "manual":
                    rt.member.add_roles.side_effect = apply
                    retry = await rt.owner.enroll_test(rt.member)
                    self.assertEqual(retry.status, "enrolled")
                    self.assertNotEqual(first.incident_id, retry.incident_id)

    async def test_startup_retries_interrupted_test_cleanup_after_role_error(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt = _runtime(hp)
            self.addAsyncCleanup(rt.owner.close)
            active = rt.raw["joinwatch_pending_roles"]
            pending = rt.raw["joinwatch_pending_role_assignments"]
            pending["20"] = dict(active["20"], test=True, source="test", verification_state="enrolling",
                                 history={"enrolled_at": (rt.now - timedelta(days=2)).isoformat()})
            active.clear()
            rt.cog._missing_role_assignment_permission.return_value = "missing"
            await rt.owner.restore()
            self.assertFalse(pending)
            self.assertEqual(active["20"]["completion_outcome"], "expired")
            rt.cog._missing_role_assignment_permission.return_value = None
            await hp.joinwatch.joinwatch_auto_role_loop(rt.cog)
            rt.member.remove_roles.assert_awaited_once()
            self.assertFalse(active)

    async def test_interrupted_test_never_overwrites_a_newer_real_check(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt = _runtime(hp)
            self.addAsyncCleanup(rt.owner.close)
            pending = rt.raw["joinwatch_pending_role_assignments"]
            pending["20"] = dict(rt.raw["joinwatch_pending_roles"]["20"], test=True, source="test",
                                 incident_id="old", verification_state="enrolling",
                                 history={"enrolled_at": (rt.now - timedelta(days=2)).isoformat()})
            await rt.owner.restore()
            self.assertFalse(pending)
            self.assertEqual(rt.raw["joinwatch_pending_roles"]["20"]["incident_id"], "incident")
            rt.member.remove_roles.assert_not_awaited()

    async def test_expired_test_dry_run_does_not_count_every_tick(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt = _runtime(hp)
            self.addAsyncCleanup(rt.owner.close)
            active = rt.raw["joinwatch_pending_roles"]
            active["20"].update(test=True, expires_at=rt.now.isoformat())
            rt.raw["dry_run"] = True
            rt.cog._punitive_effect_allowed.return_value = False
            for _ in range(3):
                await rt.owner.settle_history(rt.member.guild)
            rt.cog._punitive_effect_allowed.assert_not_awaited()
            rt.member.remove_roles.assert_not_awaited()
            rt.raw["dry_run"] = False
            rt.cog._punitive_effect_allowed.return_value = True
            await rt.owner.settle_history(rt.member.guild)
            rt.member.remove_roles.assert_awaited_once()
            self.assertFalse(active)

    async def test_old_test_without_start_gets_one_day_only_once(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt = _runtime(hp)
            self.addAsyncCleanup(rt.owner.close)
            active = rt.raw["joinwatch_pending_roles"]
            active["20"].update(test=True, expires_at=(rt.now - timedelta(days=2)).isoformat())
            await rt.owner.restore()
            start = datetime.fromisoformat(active["20"]["applied_at"])
            self.assertGreaterEqual(start, rt.now)
            self.assertLessEqual(start, datetime.now(timezone.utc))
            await rt.owner.restore()
            self.assertEqual(active["20"]["applied_at"], start.isoformat())
            self.assertEqual(active["20"]["expires_at"], (start + timedelta(days=1)).isoformat())

    async def test_startup_expires_old_test_without_lifting_manual_role(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt = _runtime(hp)
            self.addAsyncCleanup(rt.owner.close)
            active = rt.raw["joinwatch_pending_roles"]
            active["20"].update(test=True, applied_at=(rt.now - timedelta(days=2)).isoformat(),
                                manual_role_reasons=[rt.role.id])
            await rt.owner.restore()
            self.assertNotIn("20", active)
            rt.member.remove_roles.assert_not_awaited()
            self.assertIn(rt.role, rt.member.roles)

    async def test_exhausted_test_releases_only_test_role_and_edits_original_alert(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt, channel, alert = _test_alert_runtime(hp)
            self.addAsyncCleanup(rt.owner.close)
            with mock.patch.object(hp.discord, "Embed", _Embed), mock.patch.object(
                hp.discord, "Color", SimpleNamespace(orange=lambda: 1)
            ):
                await rt.owner.enroll_test(rt.member, moderator_id=99, count=3)
                current = await _question(rt)
                active = rt.raw["joinwatch_pending_roles"]
                for item in active["20"]["challenge"]:
                    current = await rt.owner.submit(rt.member, current.session_id, current.stage, item["answer"])
                self.assertEqual(current.test_round, 2)
                for attempt in range(2):
                    wrong = (active["20"]["challenge"][0]["answer"] + 1) % 6
                    result = await rt.owner.submit(rt.member, current.session_id, 0, wrong)
                    if attempt == 0:
                        self.assertEqual(result.status, "incorrect")
                        rt.member.remove_roles.assert_not_awaited()
                        alert.edit.assert_not_awaited()
                        current = await _question(rt)
            self.assertTrue(result.test_failed)
            rt.member.remove_roles.assert_awaited_once()
            self.assertNotIn("20", active)
            self.assertNotIn("20", rt.raw["joinwatch_verified_members"])
            channel.send.assert_awaited_once()
            channel.get_partial_message.assert_called_once_with(123)
            alert.edit.assert_awaited_once()
            fields = {f.name: f.value for f in alert.edit.await_args.kwargs["embed"].fields}
            self.assertIn("Failed", fields["CAPTCHA:"])
            self.assertIn("2/3", fields["CAPTCHA:"])
            self.assertEqual(fields["Auto-role:"], "Removed")
            self.assertEqual(fields["Started by"], "<@99>")
            history = await rt.owner.export_history(10)
            self.assertEqual(history["incidents"][0]["outcome"], "failed")
            self.assertEqual(history["incidents"][0]["failures"], 2)

    async def test_failed_test_log_keeps_result_when_role_removal_retries_after_restart(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt, channel, alert = _test_alert_runtime(hp)
            self.addAsyncCleanup(rt.owner.close)
            with mock.patch.object(hp.discord, "Embed", _Embed), mock.patch.object(
                hp.discord, "Color", SimpleNamespace(orange=lambda: 1)
            ):
                await rt.owner.enroll_test(rt.member, moderator_id=99)
                remove = rt.member.remove_roles.side_effect
                rt.member.remove_roles.side_effect = OSError("connection lost")
                for _ in range(2):
                    current = await _question(rt)
                    wrong = (rt.raw["joinwatch_pending_roles"]["20"]["challenge"][0]["answer"] + 1) % 6
                    result = await rt.owner.submit(rt.member, current.session_id, 0, wrong)
                self.assertEqual(result.status, "release_pending")
                before = {f.name: f.value for f in alert.edit.await_args.kwargs["embed"].fields}
                self.assertIn("Failed", before["CAPTCHA:"])
                self.assertIn("failed", before["Auto-role:"])
                await rt.owner.close()
                rt.owner = rt.module.JoinwatchVerification(rt.cog)
                self.addAsyncCleanup(rt.owner.close)
                rt.member.remove_roles.side_effect = remove
                await rt.owner.restore()
            after = {f.name: f.value for f in alert.edit.await_args.kwargs["embed"].fields}
            self.assertEqual(after["CAPTCHA:"], before["CAPTCHA:"])
            self.assertEqual(after["Auto-role:"], "Removed")
            channel.send.assert_awaited_once()
            self.assertEqual(alert.edit.await_count, 2)
            self.assertNotIn("20", rt.raw["joinwatch_verified_members"])

    async def test_failed_test_without_round_fields_does_not_block_timer_startup(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt, channel, alert = _test_alert_runtime(hp)
            self.addAsyncCleanup(rt.owner.close)
            with mock.patch.object(hp.discord, "Embed", _Embed), mock.patch.object(
                hp.discord, "Color", SimpleNamespace(orange=lambda: 1)
            ):
                await rt.owner.enroll_test(rt.member, moderator_id=99)
                active = rt.raw["joinwatch_pending_roles"]
                entry = dict(active["20"])
                del entry["test_round"], entry["test_count"]
                active["20"] = entry
                rt.cog._missing_role_assignment_permission.return_value = "missing"
                for _ in range(2):
                    question = await _question(rt)
                    wrong = (active["20"]["challenge"][0]["answer"] + 1) % 6
                    result = await rt.owner.submit(rt.member, question.session_id, 0, wrong)
                self.assertEqual(result.status, "release_pending")
                await rt.owner.close()
                rt.owner = rt.module.JoinwatchVerification(rt.cog)
                self.addAsyncCleanup(rt.owner.close)
                alert.edit.reset_mock()
                await rt.owner.restore()
            self.assertFalse(rt.owner.timers_blocked(rt.member.guild))
            channel.send.assert_awaited_once()
            alert.edit.assert_awaited_once()
            fields = {f.name: f.value for f in alert.edit.await_args.kwargs["embed"].fields}
            self.assertIn("Failed", fields["CAPTCHA:"])
            self.assertIn("Round 1/1", fields["CAPTCHA:"])
            self.assertIn("failed", fields["Auto-role:"])

    async def test_audit_updates_one_embed_through_completion_after_reload(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime = _runtime(honeypot)
            runtime.raw["joinwatch_pending_roles"].clear()
            runtime.member.roles.clear()
            message = SimpleNamespace(id=123, edit=mock.AsyncMock())
            channel = SimpleNamespace(id=89, send=mock.AsyncMock(return_value=message), get_partial_message=mock.Mock(return_value=message))
            message.channel = channel
            runtime.raw["captcha_log_channel"] = channel.id
            runtime.cog._get_text_channel_or_thread.return_value = channel
            runtime.cog._channel_is_private = lambda *args: True
            try:
                with mock.patch.object(honeypot.discord, "Embed", _Embed), mock.patch.object(honeypot.discord, "Color", SimpleNamespace(orange=lambda: 1)):
                    self.assertEqual((await runtime.owner.enroll_test(runtime.member, moderator_id=99)).status, "enrolled")
                    channel.send.assert_awaited_once()
                    started = channel.send.await_args.kwargs["embed"]
                    self.assertIn("test", started.title.lower())
                    expires = runtime.raw["joinwatch_pending_roles"]["20"]["expires_at"]
                    timestamp = int(datetime.fromisoformat(expires).timestamp())
                    self.assertTrue(any(f"until <t:{timestamp}:R>" in field.value for field in started.fields))
                    self.assertIn("<@99>", [field.value for field in started.fields])
                    await runtime.owner.close()
                    runtime.owner = runtime.module.JoinwatchVerification(runtime.cog)
                    question = await _question(runtime)
                    answers = [item["answer"] for item in runtime.raw["joinwatch_pending_roles"]["20"]["challenge"]]
                    await runtime.owner.submit(runtime.member, question.session_id, 0, answers[0])
                    result = await runtime.owner.submit(runtime.member, question.session_id, 1, answers[1])
                    self.assertEqual(result.status, "complete")
                    channel.send.assert_awaited_once()
                    channel.get_partial_message.assert_called_with(message.id)
                    completed = message.edit.await_args.kwargs["embed"]
                    self.assertTrue(any("passed" in field.value.lower() for field in completed.fields))
                    self.assertIn("<@99>", [field.value for field in completed.fields])
                    self.assertIsNone(await runtime.owner.inspect(runtime.member))
                    self.assertNotIn(runtime.role, runtime.member.roles)
            finally:
                await runtime.owner.close()

    async def test_group_enables_captcha_once_on_an_active_age_restriction(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime, channels = _configured_group_runtime(honeypot)
            member, owner = runtime.member, runtime.owner
            member.roles.append(runtime.role)
            deadline = runtime.now + timedelta(hours=1)
            await honeypot.joinwatch_state.store_pending_role(
                runtime.cog, member, runtime.role.id, deadline, incident={"source": "join", "captcha_enabled": False},
            )
            with mock.patch.object(owner.preparation, "request"):
                await owner.schedule_group(member)
                await owner.schedule_group(member)
            member.add_roles.assert_not_awaited()
            channels[88].send.assert_awaited_once()
            self.assertIn(f"<t:{int(deadline.timestamp())}:R>", channels[88].send.await_args.args[0])
            self.assertNotIn("ban", channels[88].send.await_args.args[0])

    async def test_group_and_raid_share_one_invitation_after_successful_assignment(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime, channels = _configured_group_runtime(honeypot)
            member, cog = runtime.member, runtime.cog
            runtime.raw.update(joinwatch_auto_role_random_delay_enabled=False, joinwatch_auto_role_action="kick")
            with (
                mock.patch.object(runtime.owner.preparation, "request"),
                mock.patch.object(honeypot.discord.utils, "format_dt", lambda value, style: value.isoformat(), create=True),
                mock.patch.object(honeypot.joinwatch.joinwatch_publication, "publish_joinwatch_incident"),
            ):
                await runtime.owner.schedule_group(member)
                groups = honeypot.JoinwatchGroups(cog)
                await groups._admit_raid_member(member.guild, member.id, channels[88], runtime.role, 1)
                channels[88].send.assert_not_awaited()
                apply_role = member.add_roles.side_effect
                member.add_roles.side_effect = honeypot.discord.HTTPException("unavailable")
                await honeypot.joinwatch.joinwatch_auto_role_loop(cog)
                channels[88].send.assert_not_awaited()
                member.add_roles.side_effect = apply_role
                runtime.raw["joinwatch_pending_role_assignments"]["20"]["apply_at"] = runtime.now.isoformat()
                await honeypot.joinwatch.joinwatch_auto_role_loop(cog)
                self.assertEqual(member.add_roles.await_count, 2)
                await groups._admit_raid_member(member.guild, member.id, channels[88], runtime.role, 1)
                channels[88].send.assert_awaited_once()
                self.assertNotIn("ban", channels[88].send.await_args.args[0])

    async def test_group_admission_refuses_missing_panel_configuration_or_deleted_channel(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            for loss in ("panel", "channel"):
                with self.subTest(loss=loss):
                    runtime, channels = _configured_group_runtime(honeypot)
                    try:
                        await runtime.owner.check_configuration(runtime.member.guild)
                        if loss == "panel":
                            runtime.raw["captcha_panel_message_id"] = None
                        else:
                            channels.pop(88)
                        result = await runtime.owner.schedule_group(runtime.member)
                        self.assertEqual(result.status, "unavailable")
                        self.assertEqual(runtime.raw["joinwatch_pending_role_assignments"], {})
                        runtime.member.add_roles.assert_not_awaited()
                        runtime.cog._record_operational_failure.assert_awaited()
                    finally:
                        await runtime.owner.close()

    async def test_delayed_first_group_role_is_cancelled_if_configured_channel_disappears(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime, channels = _configured_group_runtime(honeypot)
            runtime.cog._joinwatch_verification = runtime.owner
            try:
                self.assertEqual((await runtime.owner.schedule_group(runtime.member)).status, "scheduled")
                channels.pop(88)
                runtime.raw["joinwatch_pending_role_assignments"]["20"]["apply_at"] = (runtime.now - timedelta(minutes=1)).isoformat()
                with mock.patch.object(honeypot.joinwatch.joinwatch_publication, "publish_joinwatch_incident", mock.AsyncMock()), mock.patch.object(honeypot.discord.utils, "format_dt", lambda value, style: value.isoformat(), create=True):
                    await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)
                runtime.member.add_roles.assert_not_awaited()
                self.assertEqual(runtime.raw["joinwatch_pending_roles"], {})
                self.assertEqual(runtime.raw["joinwatch_pending_role_assignments"], {})
                runtime.cog._record_daily_stat.assert_not_awaited()
                runtime.cog._record_operational_failure.assert_awaited()
            finally:
                await runtime.owner.close()

    async def test_repeat_test_refuses_a_manual_role_on_previously_verified_member(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime = _runtime(honeypot)
            runtime.raw["joinwatch_pending_roles"].clear()
            runtime.raw["joinwatch_verified_members"]["20"] = {"incident_id": "completed"}
            try:
                result = await runtime.owner.enroll_test(runtime.member)
                self.assertEqual(result.status, "ambiguous")
                self.assertEqual(runtime.raw["joinwatch_pending_roles"], {})
                runtime.member.add_roles.assert_not_awaited()
                runtime.member.remove_roles.assert_not_awaited()
                self.assertIn(runtime.role, runtime.member.roles)
            finally:
                await runtime.owner.close()

    async def test_queued_case_receives_joinwatch_role_ownership_before_captcha_settlement(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime, case, operation = _case_runtime(honeypot, directory)
            try:
                question = await _question(runtime)
                second = await runtime.owner.submit(runtime.member, question.session_id, 0, 2)
                passed = await runtime.owner.submit(runtime.member, second.session_id, 1, 2)
                self.assertEqual(passed.status, "complete_restricted")
                await _apply_case(honeypot, runtime, operation)
                self.assertEqual(runtime.cog._case_store.owned_role_ids(case.case_id), (51,))
                await _release_case(honeypot, runtime, case)
                self.assertEqual(runtime.member.roles, [])
            finally:
                await runtime.owner.close()

    async def test_accepted_manual_hold_survives_captcha_and_real_case_release(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime, case, operation = _case_runtime(honeypot, directory)
            try:
                await _apply_case(honeypot, runtime, operation)
                await _accept_manual_role(honeypot, runtime)
                question = await _question(runtime)
                second = await runtime.owner.submit(runtime.member, question.session_id, 0, 2)
                passed = await runtime.owner.submit(runtime.member, second.session_id, 1, 2)
                self.assertEqual(passed.status, "complete_restricted")
                await _release_case(honeypot, runtime, case)
                self.assertIn(runtime.role, runtime.member.roles)
                self.assertEqual(runtime.cog._case_store.owned_role_ids(case.case_id), ())
            finally:
                await runtime.owner.close()

    async def test_manual_hold_blocks_queued_and_future_case_ownership(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime, case, operation = _case_runtime(honeypot, directory)
            try:
                await _accept_manual_role(honeypot, runtime)
                await _apply_case(honeypot, runtime, operation)
                self.assertEqual(runtime.cog._case_store.owned_role_ids(case.case_id), ())
                question = await _question(runtime)
                second = await runtime.owner.submit(runtime.member, question.session_id, 0, 2)
                passed = await runtime.owner.submit(runtime.member, second.session_id, 1, 2)
                self.assertEqual(passed.status, "complete_restricted")
                await _release_case(honeypot, runtime, case)
                store = runtime.cog._case_store
                future = store.append_message(honeypot.NewMessage(
                    guild_id=10, user_id=20, channel_id=30, message_id=41, content="new evidence",
                    created_at=runtime.now + timedelta(seconds=1), jump_url="https://discord.test/41",
                    attachments=()), ()).case
                future_apply = store.ensure_operation(future.case_id, honeypot.OperationType.ROLE_APPLY,
                                                      f"role-apply:{future.case_id}:51")
                await _apply_case(honeypot, runtime, future_apply)
                self.assertEqual(store.owned_role_ids(future.case_id), ())
                await _release_case(honeypot, runtime, future)
                self.assertIn(runtime.role, runtime.member.roles)
            finally:
                await runtime.owner.close()

    async def test_failed_manual_role_add_preserves_valid_case_ownership(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime, case, operation = _case_runtime(honeypot, directory)
            try:
                await _apply_case(honeypot, runtime, operation)
                runtime.member.roles.clear()
                error = honeypot.discord.HTTPException("forbidden")
                error.status = 403
                runtime.member.add_roles.side_effect = error
                await _accept_manual_role(honeypot, runtime)
                self.assertEqual(runtime.cog._case_store.owned_role_ids(case.case_id), (51,))
                self.assertEqual(runtime.raw["joinwatch_pending_roles"]["20"].get("manual_role_reasons"), [])
            finally:
                await runtime.owner.close()

    async def test_explicit_enable_adopts_existing_timer_but_startup_does_not_enable_captcha(self):
        with (
            TemporaryDirectory() as directory,
            _isolated_honeypot_modules(Path(directory)) as honeypot,
        ):
            runtime = _runtime(honeypot)
            deadline = runtime.now + timedelta(hours=1)
            runtime.raw["joinwatch_pending_roles"]["20"] = {
                "role_id": 51, "applied_at": (runtime.now - timedelta(hours=1)).isoformat(),
                "expires_at": deadline.isoformat(),
            }
            captcha = importlib.import_module(f"{honeypot.__package__}.captcha")
            random_source = SimpleNamespace(
                choice=lambda choices: choices[0], randint=lambda low, high: low,
                randrange=lambda stop: 2, shuffle=lambda items: None,
            )
            try:
                await runtime.owner.restore()
                self.assertEqual((await runtime.owner.start(runtime.member)).status, "unavailable")
                restored = await honeypot.joinwatch_state.read_row(
                    runtime.cog, runtime.member.guild, runtime.member.id, "pending_role"
                )
                self.assertEqual(datetime.fromisoformat(restored["expires_at"]), deadline)
                with mock.patch.object(captcha.random, "SystemRandom", return_value=random_source):
                    self.assertEqual(await runtime.owner.enable_existing(runtime.member.guild), 1)
                    question = await _question(runtime)
                    incorrect = await runtime.owner.submit(runtime.member, question.session_id, 0, 0)
                    self.assertEqual(incorrect.status, "incorrect")
                    question = await _question(runtime)
                    second = await runtime.owner.submit(runtime.member, question.session_id, 0, 2)
                    self.assertEqual(await runtime.owner.enable_existing(runtime.member.guild), 1)
                question = await _question(runtime)
                self.assertEqual(question.stage, 1)
                self.assertEqual(question.attempts_remaining, 1)
                self.assertEqual(question.question, second.question)
                self.assertEqual(question.deadline, deadline)
                passed = await runtime.owner.submit(runtime.member, question.session_id, 1, 2)
                self.assertEqual(passed.status, "complete")
                self.assertNotIn(runtime.role, runtime.member.roles)
                self.assertIsNone(await runtime.owner.inspect(runtime.member))
                runtime.member.add_roles.assert_not_awaited()
            finally:
                await runtime.owner.close()

    async def test_group_admission_ignores_retired_limits_after_restart(self):
        with (
            TemporaryDirectory() as directory,
            _isolated_honeypot_modules(Path(directory)) as honeypot,
        ):
            runtime, _ = _configured_group_runtime(honeypot)
            runtime.raw["joinwatch_pending_roles"].clear()
            runtime.member.roles.clear()
            runtime.raw.update(
                joinwatch_groups_enabled=True,
                joinwatch_groups_max_active=1,
                joinwatch_groups_per_minute=1,
                joinwatch_group_admission_times=[],
            )
            try:
                self.assertEqual(
                    (await runtime.owner.schedule_group(runtime.member)).status, "scheduled"
                )
                assignment = runtime.raw["joinwatch_pending_role_assignments"]["20"]
                self.assertEqual(assignment["source"], "group")
                self.assertTrue(assignment["captcha_enabled"])
                runtime.raw["joinwatch_pending_role_assignments"].clear()
                await runtime.owner.close()
                runtime.owner = runtime.module.JoinwatchVerification(runtime.cog)
                self.assertEqual(
                    (await runtime.owner.schedule_group(runtime.member)).status, "scheduled"
                )
                self.assertIn("20", runtime.raw["joinwatch_pending_role_assignments"])
                runtime.member.add_roles.assert_not_awaited()
            finally:
                await runtime.owner.close()

    async def test_dryrun_answer_cannot_queue_later_role_release(self):
        with (
            TemporaryDirectory() as directory,
            _isolated_honeypot_modules(Path(directory)) as honeypot,
        ):
            runtime = _runtime(honeypot)
            try:
                question = await _question(runtime)
                runtime.cog._punitive_effect_allowed.return_value = False
                result = await runtime.owner.submit(runtime.member, question.session_id, 0, 2)
                self.assertEqual(result.status, "dry_run")
                self.assertEqual(
                    runtime.raw["joinwatch_pending_roles"]["20"]["verification_state"], "active"
                )
                self.assertEqual(runtime.raw["joinwatch_verified_members"], {})
                runtime.member.remove_roles.assert_not_awaited()
            finally:
                await runtime.owner.close()

    async def test_pending_case_inherits_joinwatch_role_and_both_release_orders_are_safe(self):

        with (
            TemporaryDirectory() as directory,
            _isolated_honeypot_modules(Path(directory)) as honeypot,
        ):
            runtime = _runtime(honeypot)
            runtime.cog.bot.get_guild = lambda _guild_id: runtime.member.guild
            store = runtime.cog._case_store
            appended = store.append_message(
                honeypot.NewMessage(
                    guild_id=10,
                    user_id=20,
                    channel_id=30,
                    message_id=40,
                    content="evidence",
                    created_at=runtime.now,
                    jump_url="https://discord.test/40",
                    attachments=(),
                ),
                (),
            )
            operation = store.ensure_operation(
                appended.case.case_id,
                honeypot.OperationType.ROLE_APPLY,
                f"role-apply:{appended.case.case_id}:51",
            )
            claimed = store.claim_operation(operation.operation_id, runtime.now)
            context = cases.handler_context(
                honeypot, runtime.cog, claimed, runtime.now
            )
            handler = importlib.import_module(f"{honeypot.__package__}.operations.role_apply")
            try:
                await handler.role_apply_handler(runtime.cog, context)
                store.complete_operation(claimed.operation_id, claimed.claim_token, runtime.now)
                self.assertTrue(store.role_required_by_case(10, 20, 51))
                self.assertEqual(store.owned_role_ids(appended.case.case_id), (51,))
                question = await _question(runtime)
                second = await runtime.owner.submit(runtime.member, question.session_id, 0, 2)
                result = await runtime.owner.submit(runtime.member, second.session_id, 1, 2)
                self.assertEqual(result.status, "complete_restricted")
                self.assertIn(runtime.role, runtime.member.roles)
                self.assertNotIn("20", runtime.raw["joinwatch_pending_roles"])

                # A later case release is now responsible for the last shared reason.
                release = store.ensure_operation(
                    appended.case.case_id,
                    honeypot.OperationType.ROLE_RELEASE,
                    f"role-release:{appended.case.case_id}:51",
                )
                claimed = store.claim_operation(release.operation_id, runtime.now)
                context = cases.handler_context(
                    honeypot, runtime.cog, claimed, runtime.now
                )
                release_handler = importlib.import_module(
                    f"{honeypot.__package__}.operations.role_release"
                )
                runtime.cog._remove_review_mute_role = mock.AsyncMock(
                    side_effect=lambda member, role, reason: _remove_role(member, role)
                )
                await release_handler.role_release_handler(runtime.cog, context)
                self.assertEqual(runtime.member.roles, [])
            finally:
                await runtime.owner.close()

    async def test_case_release_retains_active_joinwatch_role(self):

        with (
            TemporaryDirectory() as directory,
            _isolated_honeypot_modules(Path(directory)) as honeypot,
        ):
            runtime = _runtime(honeypot)
            runtime.cog.bot.get_guild = lambda _guild_id: runtime.member.guild
            store = runtime.cog._case_store
            appended = store.append_message(
                honeypot.NewMessage(
                    guild_id=10,
                    user_id=20,
                    channel_id=30,
                    message_id=40,
                    content="evidence",
                    created_at=runtime.now,
                    jump_url="https://discord.test/40",
                    attachments=(),
                ),
                (),
            )
            cases.record_role_ownership(
                honeypot, runtime.cog, appended.case.case_id, runtime.now, role_id=51
            )
            release = store.ensure_operation(
                appended.case.case_id,
                honeypot.OperationType.ROLE_RELEASE,
                f"role-release:{appended.case.case_id}:51",
            )
            claimed = store.claim_operation(release.operation_id, runtime.now)
            context = cases.handler_context(
                honeypot, runtime.cog, claimed, runtime.now
            )
            handler = importlib.import_module(f"{honeypot.__package__}.operations.role_release")
            try:
                await handler.role_release_handler(runtime.cog, context)
                self.assertIn(runtime.role, runtime.member.roles)
                self.assertIn("20", runtime.raw["joinwatch_pending_roles"])
                self.assertEqual(store.owned_role_ids(appended.case.case_id), ())
            finally:
                await runtime.owner.close()

    async def test_two_errors_lock_same_incident_across_restart_without_resetting_deadline(self):
        with (
            TemporaryDirectory() as directory,
            _isolated_honeypot_modules(Path(directory)) as honeypot,
        ):
            runtime = _runtime(honeypot)
            try:
                deadline = runtime.raw["joinwatch_pending_roles"]["20"]["expires_at"]
                question = await _question(runtime)
                failed = await runtime.owner.submit(runtime.member, question.session_id, 0, 1)
                self.assertEqual(failed.status, "incorrect")
                await runtime.owner.close()
                runtime.owner = runtime.module.JoinwatchVerification(runtime.cog)
                await runtime.owner.restore()
                question = await _question(runtime)
                descriptor = runtime.raw["joinwatch_pending_roles"]["20"]["challenge"][0]
                wrong = (descriptor["answer"] + 1) % 6
                alert = SimpleNamespace(edit=mock.AsyncMock())
                channel = SimpleNamespace(id=89, send=mock.AsyncMock(), get_partial_message=mock.Mock(return_value=alert))
                runtime.cog._get_text_channel_or_thread.return_value = channel
                runtime.cog._channel_is_private = lambda *_: True
                active = runtime.raw["joinwatch_pending_roles"]
                active["20"].update(alert_channel_id=89, alert_message_id=123)
                with mock.patch.object(honeypot.discord, "Embed", _Embed), mock.patch.object(
                    honeypot.discord, "Color", SimpleNamespace(orange=lambda: 1)
                ):
                    failed = await runtime.owner.submit(runtime.member, question.session_id, 0, wrong)
                channel.send.assert_not_awaited()
                channel.get_partial_message.assert_called_once_with(123)
                alert.edit.assert_awaited_once()
                self.assertIn("Failed", active["20"]["captcha_status"])
                self.assertEqual(failed.status, "locked")
                self.assertEqual((await runtime.owner.start(runtime.member)).status, "locked")
                self.assertEqual(
                    runtime.raw["joinwatch_pending_roles"]["20"]["expires_at"], deadline
                )
                runtime.member.remove_roles.assert_not_awaited()
            finally:
                await runtime.owner.close()

    async def test_restore_retries_release_after_member_becomes_protected(self):
        with (
            TemporaryDirectory() as directory,
            _isolated_honeypot_modules(Path(directory)) as honeypot,
        ):
            runtime = _runtime(honeypot)
            try:
                question = await _question(runtime)
                second = await runtime.owner.submit(runtime.member, question.session_id, 0, 2)
                self.assertEqual(second.stage, 1)
                duplicate = await runtime.owner.submit(runtime.member, question.session_id, 0, 2)
                self.assertEqual(duplicate.status, "stale")
                runtime.member.remove_roles.side_effect = honeypot.discord.HTTPException(
                    "temporary failure"
                )
                passed = await runtime.owner.submit(runtime.member, second.session_id, 1, 2)
                self.assertEqual(passed.status, "release_pending")
                runtime.member.remove_roles.side_effect = lambda role, **_kw: (
                    runtime.member.roles.remove(role)
                )
                staff_role = SimpleNamespace(id=99)
                runtime.member.roles.append(staff_role)
                runtime.cog._is_protected_member.return_value = True

                await runtime.owner.restore()

                self.assertNotIn("20", runtime.raw["joinwatch_pending_roles"])
                self.assertIn("20", runtime.raw["joinwatch_verified_members"])
                self.assertEqual(runtime.member.roles, [staff_role])
            finally:
                await runtime.owner.close()

    async def test_second_question_gets_its_own_window_without_extending_the_restriction(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            rt = _runtime(hp)
            self.addAsyncCleanup(rt.owner.close)
            deadline = rt.now + timedelta(minutes=25)
            rt.raw["joinwatch_pending_roles"]["20"]["expires_at"] = deadline.isoformat()
            first = await _question(rt, now=rt.now)
            second = await rt.owner.submit(
                rt.member, first.session_id, 0, 2, now=rt.now + timedelta(minutes=19)
            )
            self.assertEqual(second.stage, 1)
            self.assertEqual(second.deadline, deadline)
            late = await rt.owner.submit(rt.member, second.session_id, 1, 2, now=deadline)
            self.assertEqual(late.status, "stale")
            rt.member.remove_roles.assert_not_awaited()

    async def test_timeout_and_restart_keep_second_stage_and_questions(self):
        with (
            TemporaryDirectory() as directory,
            _isolated_honeypot_modules(Path(directory)) as honeypot,
        ):
            runtime = _runtime(honeypot)
            try:
                question = await _question(runtime, now=runtime.now)
                second = await runtime.owner.submit(
                    runtime.member, question.session_id, 0, 2, now=runtime.now
                )
                await runtime.owner.close()
                runtime.owner = runtime.module.JoinwatchVerification(runtime.cog)
                await runtime.owner.restore()
                reopened = await _question(runtime, now=runtime.now + timedelta(minutes=20))
                self.assertEqual(reopened.stage, 1)
                self.assertEqual(reopened.question, second.question)
                self.assertNotEqual(reopened.session_id, second.session_id)
                self.assertEqual(
                    (await runtime.owner.submit(runtime.member, second.session_id, 1, 2)).status,
                    "stale",
                )
            finally:
                await runtime.owner.close()

    async def test_manual_reason_retains_shared_role_but_settles_joinwatch_timer(self):
        with (
            TemporaryDirectory() as directory,
            _isolated_honeypot_modules(Path(directory)) as honeypot,
        ):
            runtime = _runtime(honeypot)
            runtime.raw["joinwatch_pending_roles"]["20"]["manual_role_reasons"] = [51]
            try:
                question = await _question(runtime)
                second = await runtime.owner.submit(runtime.member, question.session_id, 0, 2)
                self.assertEqual(
                    (await runtime.owner.submit(runtime.member, second.session_id, 1, 2)).status,
                    "complete_restricted",
                )
                self.assertIn(runtime.role, runtime.member.roles)
                self.assertNotIn("20", runtime.raw["joinwatch_pending_roles"])
            finally:
                await runtime.owner.close()

    async def test_role_without_timer_and_pending_assignment_never_authorize_a_challenge(self):
        with (
            TemporaryDirectory() as directory,
            _isolated_honeypot_modules(Path(directory)) as honeypot,
        ):
            runtime = _runtime(honeypot)
            runtime.role.mention = "<@&51>"
            runtime.raw["joinwatch_pending_roles"].clear()
            runtime.member.roles.clear()
            runtime.raw["joinwatch_auto_role_enabled"] = True
            runtime.cog._joinwatch_verification = runtime.owner
            runtime.cog._get_member_or_fetch = mock.AsyncMock(return_value=runtime.member)
            runtime.cog._increment_stat = mock.AsyncMock()
            runtime.cog._record_daily_stat = mock.AsyncMock()
            try:
                incident = honeypot.joinwatch_state.build_incident(
                    runtime.member, now=runtime.now, expires_at=runtime.now + timedelta(hours=1),
                    account_age_hours=240,
                )
                await runtime.owner.prepare_assignment(runtime.member, incident)
                await honeypot.joinwatch_state.store_pending_assignment(
                    runtime.cog, runtime.member, 51, runtime.now - timedelta(minutes=1),
                    expires_at=runtime.now + timedelta(hours=1), incident=incident,
                )
                await _accept_manual_role(honeypot, runtime)
                self.assertEqual((await runtime.owner.start(runtime.member)).status, "unavailable")
                with mock.patch.object(honeypot.joinwatch.joinwatch_publication, "publish_joinwatch_incident", mock.AsyncMock()), mock.patch.object(honeypot.discord.utils, "format_dt", lambda value, style: value.isoformat(), create=True):
                    await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)
                self.assertEqual((await runtime.owner.start(runtime.member)).status, "unavailable")
                self.assertIsNone(await runtime.owner.inspect(runtime.member))
                self.assertIn(runtime.role, runtime.member.roles)
                self.assertEqual(runtime.member.add_roles.await_count, 1)
                runtime.member.remove_roles.assert_not_awaited()
            finally:
                await runtime.owner.close()

    async def test_replaced_incident_rejects_old_session(self):
        with (
            TemporaryDirectory() as directory,
            _isolated_honeypot_modules(Path(directory)) as honeypot,
        ):
            runtime = _runtime(honeypot)
            try:
                question = await _question(runtime)
                runtime.raw["joinwatch_pending_roles"]["20"] = {
                    "incident_id": "replacement",
                    "role_id": 51,
                    "expires_at": (runtime.now + timedelta(days=1)).isoformat(),
                }
                self.assertEqual(
                    (await runtime.owner.submit(runtime.member, question.session_id, 0, 2)).status,
                    "stale",
                )
                runtime.member.remove_roles.assert_not_awaited()
            finally:
                await runtime.owner.close()

    async def test_successful_test_can_be_repeated_without_restoring_finished_incident(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime = _runtime(honeypot)
            runtime.raw["joinwatch_pending_roles"].clear()
            runtime.member.roles.clear()
            captcha = importlib.import_module(f"{honeypot.__package__}.captcha")
            random_source = SimpleNamespace(
                choice=lambda choices: choices[0], randint=lambda low, high: low,
                randrange=lambda stop: 2, shuffle=lambda items: None,
            )
            try:
                with mock.patch.object(captcha.random, "SystemRandom", return_value=random_source):
                    for _attempt in range(2):
                        self.assertEqual((await runtime.owner.enroll_test(runtime.member)).status, "enrolled")
                        self.assertIn(runtime.role, runtime.member.roles)
                        self.assertIsNotNone(await runtime.owner.inspect(runtime.member))
                        question = await _question(runtime)
                        second = await runtime.owner.submit(runtime.member, question.session_id, 0, 2)
                        completed = await runtime.owner.submit(runtime.member, second.session_id, 1, 2)
                        self.assertEqual(completed.status, "complete")
                        self.assertNotIn(runtime.role, runtime.member.roles)
                        self.assertIsNone(await runtime.owner.inspect(runtime.member))
            finally:
                await runtime.owner.close()

    async def test_explicit_test_restarts_after_lockout_without_touching_real_timer(self):
        with (
            TemporaryDirectory() as directory,
            _isolated_honeypot_modules(Path(directory)) as honeypot,
        ):
            runtime = _runtime(honeypot)
            entry = runtime.raw["joinwatch_pending_roles"]["20"]
            entry.update({"test": True, "failures": 2})
            try:
                result = await runtime.owner.enroll_test(runtime.member)
                self.assertEqual(result.status, "enrolled")
                fresh = runtime.raw["joinwatch_pending_roles"]["20"]
                self.assertEqual(fresh["failures"], 0)
                self.assertTrue(fresh["test"])
                self.assertNotEqual(fresh["incident_id"], "incident")
            finally:
                await runtime.owner.close()


class DepartedTestMemberTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext_(TemporaryDirectory())
        self.hp = self.enterContext_(_isolated_honeypot_modules(Path(directory)))
        self.runtime = _runtime(self.hp)
        self.guild = self.runtime.member.guild
        self.runtime.cog.bot.get_guild = {10: self.guild}.get
        self.pending = self.runtime.raw["joinwatch_pending_roles"]
        self.addAsyncCleanup(self.runtime.owner.close)

    def enterContext_(self, manager):
        value = manager.__enter__()
        self.addCleanup(manager.__exit__, None, None, None)
        return value

    def depart(self, *, code=10007):
        error = self.hp.discord.NotFound() if code else self.hp.discord.HTTPException()
        error.code = code
        self.guild.get_member = lambda _user_id: None
        self.guild.fetch_member = mock.AsyncMock(side_effect=error)

    async def leave(self):
        await self.hp.Honeypot.on_raw_member_remove(
            self.runtime.cog, SimpleNamespace(guild_id=10, user=SimpleNamespace(id=20))
        )

    async def test_leaving_ends_a_test_but_keeps_a_real_check(self):
        self.depart()
        await self.leave()
        self.assertIn("20", self.pending)
        self.pending["20"].update(test=True)
        with mock.patch.object(self.runtime.module.joinwatch_publication, "publish_joinwatch_incident") as publish:
            await self.leave()
        self.assertEqual(publish.await_args.args[2]["captcha_status"], "Completed (left)")
        self.assertNotIn("20", self.pending)
        history = await self.runtime.owner.export_history(10)
        self.assertEqual(history["incidents"][0]["outcome"], "left")

    async def test_a_returned_or_unconfirmed_member_keeps_the_test(self):
        self.pending["20"].update(test=True)
        await self.leave()
        self.assertIn("20", self.pending)
        self.depart(code=None)
        await self.leave()
        self.assertIn("20", self.pending)

    async def test_startup_ends_tests_left_behind_by_departed_members(self):
        self.pending["20"].update(test=True)
        self.pending["21"] = {**self.pending["20"], "incident_id": "real", "test": False}
        self.depart()
        await self.runtime.owner._restore_guild(self.guild)
        self.assertEqual(set(self.pending), {"21"})

    async def test_resolve_accepts_a_departed_member(self):
        self.runtime.cog._channel_is_private = lambda _guild, _channel: True
        ctx = moderator_context(
            guild=self.guild, author=SimpleNamespace(id=99), send=mock.AsyncMock(),
            channel=SimpleNamespace(permissions_for=lambda _role: SimpleNamespace(view_channel=False)),
        )
        self.depart(code=None)
        await self.hp.Honeypot.captcha_resolve(self.runtime.cog, ctx, 20, reason="Old test")
        self.assertIn("20", self.pending)
        self.assertIn("couldn't be resolved", ctx.send.await_args.args[0])
        self.depart()
        await self.hp.Honeypot.captcha_resolve(self.runtime.cog, ctx, 20, reason="Old test")
        self.assertNotIn("20", self.pending)
        self.assertIn("check is resolved", ctx.send.await_args.args[0])
        incident = (await self.runtime.owner.export_history(10))["incidents"][0]
        self.assertEqual((incident["outcome"], incident["completion_moderator"], incident["completion_reason"]),
                         ("manual", "99", "Old test"))
