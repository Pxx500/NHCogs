from __future__ import annotations

import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from tests.harness import (
    SQLiteLiveMap,
    _Bot,
    _isolated_honeypot_modules,
    _operational_support,
)


class _Store:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class _RawGuildConfig(SimpleNamespace):
    async def get_raw(self, *path, default=None):
        value = await self.all()
        for key in path:
            if not isinstance(value, dict) or key not in value:
                return default
            value = value[key]
        return value


class _Ranked:
    def __init__(self, position: int):
        self.position = position

    def __ge__(self, other):
        return self.position >= other.position


class _Embed:
    def __init__(self, *, title=None, description=None, color=None, timestamp=None):
        self.title = title
        self.description = description
        self.color = color
        self.timestamp = timestamp
        self.fields = []
        self.author = None
        self.thumbnail = None

    def set_author(self, **kwargs):
        self.author = kwargs

    def set_thumbnail(self, **kwargs):
        self.thumbnail = kwargs

    def add_field(self, *, name, value, inline=False):
        self.fields.append(SimpleNamespace(name=name, value=value, inline=inline))


def _make_runtime(honeypot, *, random_delay: bool):
    role = _Ranked(5)
    role.id = 501
    role.mention = "<@&501>"
    partial_message = SimpleNamespace(edit=mock.AsyncMock())
    alert_channel = SimpleNamespace(
        id=601,
        send=mock.AsyncMock(),
        get_partial_message=mock.Mock(return_value=partial_message),
        fetch_message=mock.AsyncMock(return_value=SimpleNamespace(embeds=[])),
    )
    alert_channel.send.return_value = SimpleNamespace(
        id=701,
        channel=alert_channel,
    )
    guild = SimpleNamespace(
        id=100,
        me=SimpleNamespace(
            guild_permissions=SimpleNamespace(manage_roles=True),
            top_role=_Ranked(10),
        ),
        get_role=lambda role_id: role if role_id == role.id else None,
        get_channel=lambda channel_id: alert_channel if channel_id == alert_channel.id else None,
        get_thread=lambda _channel_id: None,
    )
    member = SimpleNamespace(
        id=200,
        guild=guild,
        bot=False,
        created_at=datetime.now(timezone.utc) - timedelta(hours=1),
        joined_at=datetime.now(timezone.utc),
        display_name="Rejoiner",
        display_avatar=None,
        mention="<@200>",
        roles=[],
        guild_permissions=SimpleNamespace(manage_guild=False),
        top_role=_Ranked(1),
    )

    async def apply_role(assigned_role, **_kwargs):
        member.roles.append(assigned_role)

    member.add_roles = mock.AsyncMock(side_effect=apply_role)
    guild.get_member = lambda member_id: member if member_id == member.id else None
    pending_assignments = {}
    pending_roles = {}
    stats = {}
    raw_config = {
        "dry_run": False,
        "joinwatch_enabled": True,
        "joinwatch_alert_enabled": True,
        "joinwatch_channel": alert_channel.id,
        "joinwatch_min_age_hours": 24,
        "joinwatch_auto_role_enabled": True,
        "joinwatch_auto_role_id": role.id,
        "joinwatch_auto_role_timer_minutes": 4320,
        "joinwatch_auto_role_random_delay_enabled": random_delay,
        "joinwatch_auto_role_random_delay_min_minutes": 1,
        "joinwatch_auto_role_random_delay_max_minutes": 15,
        "joinwatch_pending_role_assignments": pending_assignments,
        "joinwatch_pending_roles": pending_roles,
    }
    guild_config = SimpleNamespace(
        all=mock.AsyncMock(return_value=raw_config),
        joinwatch_pending_role_assignments=lambda: _Store(pending_assignments),
        joinwatch_pending_roles=lambda: _Store(pending_roles),
        stats=lambda: _Store(stats),
    )
    bot = _Bot()
    bot.get_cog = lambda _name: None
    bot.owner_ids = ()
    bot.cog_disabled_in_guild = mock.AsyncMock(return_value=False)
    bot.is_mod = mock.AsyncMock(return_value=False)
    bot.is_admin = mock.AsyncMock(return_value=False)
    cog = honeypot.Honeypot(bot, _operational_support())
    cog._case_store.initialize()
    pending_assignments = SQLiteLiveMap(cog._case_store, guild.id, "pending_assignment")
    pending_roles = SQLiteLiveMap(cog._case_store, guild.id, "pending_role")
    raw_config["joinwatch_pending_role_assignments"] = pending_assignments
    raw_config["joinwatch_pending_roles"] = pending_roles
    guild_config.joinwatch_pending_role_assignments = lambda: _Store(pending_assignments)
    guild_config.joinwatch_pending_roles = lambda: _Store(pending_roles)
    async def get_raw(*path, default=None):
        value = raw_config
        for key in path:
            if not isinstance(value, dict) or key not in value:
                return default
            value = value[key]
        return value
    guild_config.get_raw = get_raw
    cog.config = SimpleNamespace(guild=lambda _guild: guild_config)
    cog._joinwatch_groups = None
    cog._record_daily_stat = mock.AsyncMock()
    return SimpleNamespace(
        role=role,
        partial_message=partial_message,
        alert_channel=alert_channel,
        guild=guild,
        member=member,
        pending_assignments=pending_assignments,
        pending_roles=pending_roles,
        cog=cog,
    )


def _captcha_channel(runtime):
    channel = SimpleNamespace(
        guild=runtime.guild, id=602, send=mock.AsyncMock(),
        overwrites_for=lambda _: SimpleNamespace(view_channel=None, read_message_history=None),
    )
    runtime.guild.get_channel = {601: runtime.alert_channel, 602: channel}.get
    runtime.cog.config.guild(runtime.guild).all.return_value.update(
        captcha_channel=602, captcha_panel_channel_id=602, captcha_panel_message_id=702,
    )
    return channel


@contextmanager
def _without_captcha_rendering_or_staff_alerts(honeypot, cog):
    with (
        mock.patch.object(cog._joinwatch_verification.preparation, "request"),
        mock.patch.object(honeypot.discord.utils, "format_dt", lambda value, style: value.isoformat(), create=True),
        mock.patch.object(honeypot.joinwatch.joinwatch_publication, "publish_joinwatch_incident"),
    ):
        yield


class JoinwatchRejoinTests(unittest.IsolatedAsyncioTestCase):
    async def test_captcha_invites_on_immediate_application_and_rejoin_with_the_same_deadline(self):
        with (TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot,
              mock.patch.object(honeypot.captcha_commands, "expire_message") as expire):
            runtime = _make_runtime(honeypot, random_delay=False)
            channel = _captcha_channel(runtime)
            cog = runtime.cog
            config = cog.config.guild(runtime.guild).all.return_value
            config.update(joinwatch_captcha_enabled=True, joinwatch_alert_enabled=False, joinwatch_auto_role_action="ban")
            with _without_captcha_rendering_or_staff_alerts(honeypot, cog):
                await cog.on_member_join(runtime.member)
                channel.send.assert_awaited_once()
                deadline = datetime.fromisoformat(runtime.pending_roles["200"]["expires_at"])
                self.assertEqual(runtime.pending_assignments, {})
                await cog.on_member_join(runtime.member)
                channel.send.assert_awaited_once()
                runtime.member.roles.clear()
                await cog.on_member_join(runtime.member)
            self.assertEqual(channel.send.await_count, 2)
            self.assertEqual(runtime.member.add_roles.await_count, 2)
            self.assertEqual(expire.call_args_list, [mock.call(cog.bot, channel.send.return_value, 25)] * 2)
            for call in channel.send.await_args_list:
                self.assertEqual(call.args[0], f"<@200>, please use Verify in this channel before the deadline "
                                 f"(<t:{int(deadline.timestamp())}:R>) to avoid a ban")
                mentions = call.kwargs["allowed_mentions"]
                self.assertEqual(mentions.users, [runtime.member])
                self.assertFalse(mentions.roles or mentions.everyone or mentions.replied_user)

    async def test_raid_worker_and_immediate_restore_send_one_rejoin_invitation(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime = _make_runtime(honeypot, random_delay=False)
            channel = _captcha_channel(runtime)
            cog, member = runtime.cog, runtime.member
            groups = honeypot.JoinwatchGroups(cog)
            runtime.pending_roles["200"] = {
                "role_id": runtime.role.id, "incident_id": "raid-check", "source": "raid",
                "expires_at": (member.joined_at + timedelta(hours=1)).isoformat(),
                "applied_at": (member.joined_at - timedelta(hours=1)).isoformat(),
                "verification_state": "active", "captcha_enabled": True,
            }
            with _without_captcha_rendering_or_staff_alerts(honeypot, cog):
                await groups._admit_raid_member(runtime.guild, member.id, channel, runtime.role, 1)
                channel.send.assert_not_awaited()
                await cog.on_member_join(member)
                await groups._admit_raid_member(runtime.guild, member.id, channel, runtime.role, 1)
            member.add_roles.assert_awaited_once()
            channel.send.assert_awaited_once()
            self.assertIn("to avoid a ban", channel.send.await_args.args[0])

    async def test_group_and_raid_upgrades_wait_for_the_pending_rejoin_role(self):
        for trigger in ("group", "raid"):
            with self.subTest(trigger=trigger), TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime = _make_runtime(honeypot, random_delay=False)
                channel = _captcha_channel(runtime)
                cog, member = runtime.cog, runtime.member
                cog.bot.guilds = [runtime.guild]
                config = cog.config.guild(runtime.guild).all.return_value
                config.update(joinwatch_captcha_enabled=False, joinwatch_alert_enabled=False, joinwatch_groups_enabled=True)
                with _without_captcha_rendering_or_staff_alerts(honeypot, cog):
                    await cog.on_member_join(member)
                    original = runtime.pending_roles["200"]
                    self.assertFalse(original["captcha_enabled"])
                    member.roles.clear()
                    member.joined_at = datetime.now(timezone.utc)
                    config["joinwatch_auto_role_random_delay_enabled"] = True
                    await cog.on_member_join(member)
                    assignment = runtime.pending_assignments["200"]
                    self.assertTrue(assignment["restore_incident"])
                    due = (member.joined_at - timedelta(minutes=1)).isoformat()
                    if trigger == "group":
                        assignment["apply_at"] = due
                        cog._record_operational_failure = mock.AsyncMock()
                        with mock.patch.object(member, "add_roles", side_effect=honeypot.discord.HTTPException("unavailable")):
                            await honeypot.joinwatch.joinwatch_auto_role_loop(cog)
                        self.assertEqual(runtime.pending_assignments["200"]["retry_count"], 1)
                    groups = honeypot.JoinwatchGroups(cog)
                    if trigger == "group":
                        await cog._joinwatch_verification.schedule_group(member)
                    else:
                        await groups._admit_raid_member(runtime.guild, member.id, channel, runtime.role, 1)
                    channel.send.assert_not_awaited()
                    upgraded = runtime.pending_roles["200"]
                    self.assertTrue(upgraded["captcha_enabled"])
                    runtime.pending_assignments["200"]["apply_at"] = due
                    await honeypot.joinwatch.joinwatch_auto_role_loop(cog)
                    restored = runtime.pending_roles["200"]
                    self.assertTrue(restored["captcha_enabled"])
                    self.assertEqual(restored["challenge"], upgraded["challenge"])
                    self.assertEqual(restored["incident_id"], original["incident_id"])
                    self.assertEqual(restored["expires_at"], original["expires_at"])
                    self.assertEqual(restored["join_count"], 2)
                    self.assertEqual(restored["last_joined_at"], member.joined_at.isoformat())
                    if trigger == "group":
                        self.assertIn("group", restored["reasons"])
                    self.assertEqual(runtime.pending_assignments, {})
                    self.assertIn(runtime.role, member.roles)
                    channel.send.assert_awaited_once()
                    await groups._admit_raid_member(runtime.guild, member.id, channel, runtime.role, 1)
                    channel.send.assert_awaited_once()

    async def test_solved_rejoin_does_not_restore_timer_punishment(self):
        for random_delay in (False, True):
            with self.subTest(random_delay=random_delay), TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime = _make_runtime(honeypot, random_delay=random_delay)
                runtime.cog.bot.guilds = [runtime.guild]
                config = await runtime.cog.config.guild(runtime.guild).all()
                config.update(joinwatch_captcha_enabled=True, joinwatch_auto_role_action="ban")
                deadline = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
                runtime.pending_roles["200"] = {
                    "role_id": runtime.role.id, "incident_id": "solved", "source": "join",
                    "verification_state": "release_pending", "completion_outcome": "passed",
                    "expires_at": deadline, "applied_at": deadline, "captcha_enabled": True,
                }
                runtime.guild.ban = mock.AsyncMock()
                try:
                    with (
                        mock.patch.object(honeypot.joinwatch.joinwatch_publication, "publish_joinwatch_incident", mock.AsyncMock()),
                        mock.patch.object(honeypot.discord.utils, "format_dt", lambda value, style: value.isoformat(), create=True),
                        mock.patch.object(runtime.cog._joinwatch_verification.preparation, "request"),
                    ):
                        await runtime.cog.on_member_join(runtime.member)
                        if random_delay:
                            runtime.pending_assignments["200"]["apply_at"] = deadline
                        await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)
                    self.assertEqual(runtime.pending_roles["200"]["verification_state"], "release_pending")
                    selected = honeypot.joinwatch_state.select_due_joinwatch_assignments(
                        now=datetime.now(timezone.utc), assignments_enabled=True,
                        pending_assignments=runtime.pending_assignments, pending_roles=runtime.pending_roles,
                    )
                    self.assertEqual(selected.role_actions, ())
                    runtime.guild.ban.assert_not_awaited()
                finally:
                    await runtime.cog._joinwatch_verification.close()

    async def test_verified_member_is_not_restricted_again(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime = _make_runtime(honeypot, random_delay=False)
            verified = {"incident_id": "done", "completed_at": "2026-10-01T00:00:00+00:00"}
            runtime.cog._case_store.upsert(100, 200, "verified", verified)
            runtime.cog._increment_stat = mock.AsyncMock()
            runtime.guild.ban = mock.AsyncMock()
            owner = runtime.cog._joinwatch_verification
            try:
                await runtime.cog.on_member_join(runtime.member)
                self.assertEqual(runtime.pending_roles, {})
                self.assertEqual(runtime.pending_assignments, {})
                runtime.member.add_roles.assert_not_awaited()
                runtime.cog._increment_stat.assert_not_awaited()
                runtime.guild.ban.assert_not_awaited()
                self.assertEqual((await owner.eligibility(runtime.member)).status, "verified")
                wave = await owner.prepare_enrollment(
                    runtime.member, source="wave", wave_id="wave"
                )
                self.assertEqual(wave.status, "verified")
                self.assertEqual(runtime.pending_roles, {})
                self.assertEqual(runtime.pending_assignments, {})
            finally:
                await owner.close()

    async def test_join_alert_does_not_offer_captcha_without_enrollment(self):
        for reason in ("autorole_disabled", "protected", "missing_permission", "dry_run"):
            with self.subTest(reason=reason), TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime = _make_runtime(honeypot, random_delay=False)
                config = await runtime.cog.config.guild(runtime.guild).all()
                channel = _captcha_channel(runtime)
                config["dry_run"] = reason == "dry_run"
                config["joinwatch_captcha_enabled"] = True
                config["joinwatch_auto_role_enabled"] = reason != "autorole_disabled"
                runtime.cog._is_protected_member = mock.AsyncMock(return_value=reason == "protected")
                runtime.cog._missing_role_assignment_permission = mock.Mock(
                    return_value="Missing role permission" if reason == "missing_permission" else None
                )
                runtime.cog._record_operational_failure = mock.AsyncMock()
                with (
                    mock.patch.object(honeypot.discord, "Embed", _Embed),
                    mock.patch.object(honeypot.discord, "Color", SimpleNamespace(orange=lambda: None)),
                    mock.patch.object(runtime.cog._joinwatch_verification.preparation, "request"),
                ):
                    await runtime.cog.on_member_join(runtime.member)
                channel.send.assert_not_awaited()
                self.assertEqual(runtime.pending_assignments, {})
                self.assertEqual(runtime.pending_roles, {})
                runtime.member.add_roles.assert_not_awaited()
                fields = runtime.alert_channel.send.await_args.kwargs["embed"].fields
                self.assertNotIn("CAPTCHA:", [field.name for field in fields])

    async def test_join_alert_keeps_captcha_status_when_scheduled_role_is_applied(self):
        for captcha_enabled in (False, True):
            with self.subTest(captcha_enabled=captcha_enabled), TemporaryDirectory() as directory:
                with _isolated_honeypot_modules(Path(directory)) as honeypot:
                    runtime = _make_runtime(honeypot, random_delay=True)
                    runtime.cog.bot.guilds = [runtime.guild]
                    config = await runtime.cog.config.guild(runtime.guild).all()
                    config["joinwatch_captcha_enabled"] = captcha_enabled
                    channel = _captcha_channel(runtime)
                    with (
                        mock.patch.object(honeypot.discord, "Embed", _Embed),
                        mock.patch.object(
                            honeypot.discord, "Color",
                            SimpleNamespace(orange=mock.Mock(return_value=None)),
                        ),
                        mock.patch.object(
                            honeypot.discord.utils, "format_dt",
                            lambda value, style: value.isoformat(), create=True,
                        ),
                        mock.patch.object(runtime.cog._joinwatch_verification.preparation, "request"),
                    ):
                        await runtime.cog.on_member_join(runtime.member)
                        channel.send.assert_not_awaited()
                        runtime.pending_assignments["200"]["apply_at"] = (
                            datetime.now(timezone.utc) - timedelta(minutes=1)
                        ).isoformat()
                        await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)
                        await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)

                    self.assertEqual(channel.send.await_count, int(captcha_enabled))
                    if captcha_enabled:
                        self.assertNotIn("ban", channel.send.await_args.args[0])
                    self.assertIn(runtime.role, runtime.member.roles)
                    self.assertIn("200", runtime.pending_roles)
                    runtime.alert_channel.send.assert_awaited_once()
                    runtime.partial_message.edit.assert_awaited_once()
                    for message_call in (
                        runtime.alert_channel.send.await_args,
                        runtime.partial_message.edit.await_args,
                    ):
                        fields = message_call.kwargs["embed"].fields
                        self.assertEqual(
                            [field.value for field in fields if field.name == "CAPTCHA:"],
                            ["Awaiting verification"] if captcha_enabled else [],
                        )

    async def test_invitation_failure_does_not_reschedule_a_successful_restriction(self):
        for failure in ("forbidden", "inaccessible", "moved"):
            with self.subTest(failure=failure), TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime = _make_runtime(honeypot, random_delay=False)
                channel = _captcha_channel(runtime)
                cog = runtime.cog
                cog._record_operational_failure = mock.AsyncMock()
                config = cog.config.guild(runtime.guild).all.return_value
                config["joinwatch_captcha_enabled"] = True
                if failure == "forbidden":
                    channel.send.side_effect = honeypot.discord.HTTPException("denied")
                elif failure == "inaccessible":
                    channel.overwrites_for = lambda _: SimpleNamespace(view_channel=False, read_message_history=None)
                else:
                    config["captcha_panel_channel_id"] = 603
                with _without_captcha_rendering_or_staff_alerts(honeypot, cog):
                    await cog.on_member_join(runtime.member)
                self.assertEqual(channel.send.await_count, int(failure == "forbidden"))
                self.assertEqual(runtime.pending_assignments, {})
                self.assertTrue(runtime.pending_roles["200"]["captcha_enabled"])
                runtime.member.add_roles.assert_awaited_once()
                cog._record_operational_failure.assert_awaited_once()
                self.assertEqual(cog._record_operational_failure.await_args.args[1], "joinwatch_invitation")

    async def test_delayed_first_application_counts_once_after_early_rejoin_then_restore(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime = _make_runtime(honeypot, random_delay=True)
            runtime.cog.bot.guilds = [runtime.guild]
            runtime.cog._increment_stat = mock.AsyncMock(wraps=runtime.cog._increment_stat)
            with mock.patch.object(honeypot.joinwatch.joinwatch_publication, "publish_joinwatch_incident", mock.AsyncMock()), mock.patch.object(honeypot.discord.utils, "format_dt", lambda value, style: value.isoformat(), create=True):
                await runtime.cog.on_member_join(runtime.member)
                await runtime.cog.on_member_join(runtime.member)
                runtime.pending_assignments["200"]["apply_at"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
                await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)
                self.assertIn(runtime.role, runtime.member.roles)
                runtime.cog._record_daily_stat.assert_awaited_once_with(runtime.guild, mock.ANY, "shadowbans")
                runtime.member.roles.clear()
                await runtime.cog.on_member_join(runtime.member)
                runtime.pending_assignments["200"]["apply_at"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
                await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)
            self.assertIn(runtime.role, runtime.member.roles)
            self.assertEqual(runtime.member.add_roles.await_count, 2)
            runtime.cog._record_daily_stat.assert_awaited_once_with(runtime.guild, mock.ANY, "shadowbans")
            application_counts = [call for call in runtime.cog._increment_stat.await_args_list
                                  if call.args[1] == "joinwatch_auto_roles"]
            self.assertEqual(len(application_counts), 1)

    async def test_departed_rejoin_assignment_never_punishes_test_or_manual_member(self):
        for source in ("test", "manual"):
            with self.subTest(source=source), TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime = _make_runtime(honeypot, random_delay=True)
                config = runtime.cog.config.guild(runtime.guild).all.return_value
                config["joinwatch_auto_role_action"] = "ban"
                runtime.pending_roles["200"] = {
                    "role_id": 501, "incident_id": "incident", "test": source == "test",
                    "source": source,
                    "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                }
                runtime.guild.ban = mock.AsyncMock()
                runtime.cog._missing_action_permission = mock.Mock(return_value=None)
                runtime.cog._get_user_or_object = mock.AsyncMock(return_value=SimpleNamespace(id=200))
                runtime.cog._schedule_post_ban_sweep = mock.Mock()
                runtime.cog._increment_stat = mock.AsyncMock()
                runtime.cog.bot.guilds = [runtime.guild]
                with mock.patch.object(honeypot.joinwatch.joinwatch_publication, "publish_joinwatch_incident", mock.AsyncMock()), mock.patch.object(honeypot.discord.utils, "format_dt", lambda value, style: value.isoformat(), create=True):
                    await runtime.cog.on_member_join(runtime.member)
                    assignment = runtime.pending_assignments["200"]
                    self.assertTrue(assignment["restore_incident"])
                    assignment["apply_at"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
                    runtime.cog._get_member_or_fetch = mock.AsyncMock(return_value=None)
                    await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)
                runtime.guild.ban.assert_not_awaited()
                runtime.cog._record_daily_stat.assert_not_awaited()
                self.assertIn("200", runtime.pending_roles)
                self.assertNotIn("200", runtime.pending_assignments)
                if source == "test":
                    runtime.cog._increment_stat.assert_not_awaited()

    async def test_older_wave_rejoin_restores_recorded_role_and_progress(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime = _make_runtime(honeypot, random_delay=False)
                runtime.member.created_at = datetime.now(timezone.utc) - timedelta(days=60)
                config = runtime.cog.config.guild(runtime.guild).all.return_value
                config.update(joinwatch_enabled=False, joinwatch_auto_role_enabled=False,
                              joinwatch_auto_role_id=999, joinwatch_verified_members={"200": {}})
                deadline = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
                runtime.pending_roles["200"] = {
                    "role_id": 501, "incident_id": "wave", "source": "wave",
                    "expires_at": deadline, "failures": 1, "stage": 1,
                    "captcha_enabled": True,
                }
                channel = _captcha_channel(runtime)
                with _without_captcha_rendering_or_staff_alerts(honeypot, runtime.cog):
                    await runtime.cog.on_member_join(runtime.member)
                channel.send.assert_awaited_once()
                self.assertIn(runtime.role, runtime.member.roles)
                entry = runtime.pending_roles["200"]
                self.assertEqual(entry["incident_id"], "wave")
                self.assertEqual(entry["expires_at"], deadline)
                self.assertEqual((entry["failures"], entry["stage"]), (1, 1))

    async def test_present_test_rejoin_reapplies_without_public_counts(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime = _make_runtime(honeypot, random_delay=True)
            started = datetime.now(timezone.utc) - timedelta(hours=1)
            runtime.pending_roles["200"] = {
                "role_id": 501, "incident_id": "test", "test": True, "source": "test",
                "applied_at": started.isoformat(),
                "expires_at": (started + timedelta(days=1)).isoformat(),
            }
            runtime.cog._increment_stat = mock.AsyncMock()
            runtime.cog.bot.guilds = [runtime.guild]
            with mock.patch.object(honeypot.joinwatch.joinwatch_publication, "publish_joinwatch_incident", mock.AsyncMock()), mock.patch.object(honeypot.discord.utils, "format_dt", lambda value, style: value.isoformat(), create=True):
                await runtime.cog.on_member_join(runtime.member)
                runtime.pending_assignments["200"]["apply_at"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
                await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)
            self.assertIn(runtime.role, runtime.member.roles)
            self.assertTrue(runtime.pending_roles["200"]["test"])
            self.assertEqual(runtime.pending_roles["200"]["applied_at"], started.isoformat())
            runtime.cog._record_daily_stat.assert_not_awaited()
            runtime.cog._increment_stat.assert_not_awaited()

    async def test_expired_test_is_not_reapplied_before_the_next_timer_tick(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as honeypot:
            runtime = _make_runtime(honeypot, random_delay=False)
            runtime.pending_roles["200"] = {
                "role_id": 501, "incident_id": "test", "test": True, "source": "test",
                "captcha_enabled": True, "verification_state": "active",
                "expires_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
            }
            with _without_captcha_rendering_or_staff_alerts(honeypot, runtime.cog):
                await runtime.cog.on_member_join(runtime.member)
            runtime.member.add_roles.assert_not_awaited()
            self.assertNotIn("200", runtime.pending_assignments)

    async def test_immediate_shadowban_records_daily_stat_before_lifetime_counter(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime = _make_runtime(honeypot, random_delay=False)
                original_increment = runtime.cog._increment_stat

                async def fail_role_counter(guild, key, amount=1):
                    if key == "joinwatch_auto_roles":
                        raise RuntimeError("config unavailable")
                    await original_increment(guild, key, amount)

                runtime.cog._increment_stat = mock.AsyncMock(
                    side_effect=fail_role_counter
                )
                with (
                    mock.patch.object(honeypot.discord, "Embed", _Embed),
                    mock.patch.object(
                        honeypot.discord,
                        "Color",
                        SimpleNamespace(orange=mock.Mock(return_value=None)),
                    ),
                    mock.patch.object(
                        honeypot.discord,
                        "utils",
                        SimpleNamespace(format_dt=lambda value, style: value.isoformat()),
                        create=True,
                    ),
                ):
                    with self.assertRaisesRegex(RuntimeError, "config unavailable"):
                        await runtime.cog.on_member_join(runtime.member)

                runtime.member.add_roles.assert_awaited_once()
                runtime.cog._record_daily_stat.assert_awaited_once_with(
                    runtime.guild, mock.ANY, "shadowbans"
                )

    async def test_rejoin_reuses_alert_and_preserves_original_deadline(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime = _make_runtime(honeypot, random_delay=False)

                with (
                    mock.patch.object(honeypot.discord, "Embed", _Embed),
                    mock.patch.object(
                        honeypot.discord,
                        "Color",
                        SimpleNamespace(orange=mock.Mock(return_value=None)),
                    ),
                    mock.patch.object(
                        honeypot.discord,
                        "utils",
                        SimpleNamespace(format_dt=lambda value, style: value.isoformat()),
                        create=True,
                    ),
                ):
                    await runtime.cog.on_member_join(runtime.member)
                    first_deadline = runtime.pending_roles[str(runtime.member.id)]["expires_at"]

                    runtime.member.roles = []
                    runtime.member.joined_at = datetime.now(timezone.utc)
                    await runtime.cog.on_member_join(runtime.member)

                self.assertEqual(runtime.alert_channel.send.await_count, 1)
                self.assertEqual(runtime.member.add_roles.await_count, 2)
                self.assertEqual(len(runtime.pending_roles), 1)
                incident = runtime.pending_roles[str(runtime.member.id)]
                self.assertEqual(incident["expires_at"], first_deadline)
                self.assertEqual(incident["join_count"], 2)
                runtime.alert_channel.get_partial_message.assert_called_once_with(701)
                runtime.partial_message.edit.assert_awaited_once()
                edited_embed = runtime.partial_message.edit.await_args.kwargs["embed"]
                activity_fields = [
                    field for field in edited_embed.fields if field.name == "Join activity:"
                ]
                self.assertEqual(len(activity_fields), 1)
                self.assertIn("2", activity_fields[0].value)

    async def test_rejoin_keeps_original_randomized_assignment_and_deadline(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime = _make_runtime(honeypot, random_delay=True)
                with (
                    mock.patch.object(honeypot.discord, "Embed", _Embed),
                    mock.patch.object(
                        honeypot.discord,
                        "Color",
                        SimpleNamespace(orange=mock.Mock(return_value=None)),
                    ),
                    mock.patch.object(
                        honeypot.discord,
                        "utils",
                        SimpleNamespace(format_dt=lambda value, style: value.isoformat()),
                        create=True,
                    ),
                    mock.patch.object(
                        honeypot.joinwatch.random,
                        "randint",
                        side_effect=(5, 10),
                    ) as randint,
                ):
                    await runtime.cog.on_member_join(runtime.member)
                    first_assignment = dict(runtime.pending_assignments[str(runtime.member.id)])

                    runtime.member.joined_at = datetime.now(timezone.utc)
                    await runtime.cog.on_member_join(runtime.member)

                assignment = runtime.pending_assignments[str(runtime.member.id)]
                self.assertEqual(runtime.alert_channel.send.await_count, 1)
                self.assertEqual(randint.call_count, 1)
                self.assertEqual(assignment["apply_at"], first_assignment["apply_at"])
                self.assertIn("expires_at", assignment)
                self.assertEqual(assignment["join_count"], 2)
                self.assertEqual(assignment["alert_message_id"], 701)
                runtime.partial_message.edit.assert_awaited_once()

    async def test_randomized_assignment_preserves_incident_deadline_when_applied(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime = _make_runtime(honeypot, random_delay=True)
                runtime.cog.bot.guilds = [runtime.guild]
                with (
                    mock.patch.object(honeypot.discord, "Embed", _Embed),
                    mock.patch.object(
                        honeypot.discord,
                        "Color",
                        SimpleNamespace(orange=mock.Mock(return_value=None)),
                    ),
                    mock.patch.object(
                        honeypot.discord,
                        "utils",
                        SimpleNamespace(format_dt=lambda value, style: value.isoformat()),
                        create=True,
                    ),
                    mock.patch.object(
                        honeypot.joinwatch.random,
                        "randint",
                        return_value=5,
                    ),
                ):
                    await runtime.cog.on_member_join(runtime.member)

                member_key = str(runtime.member.id)
                original_deadline = runtime.pending_assignments[member_key]["expires_at"]
                runtime.pending_assignments[member_key]["apply_at"] = (
                    datetime.now(timezone.utc) - timedelta(minutes=1)
                ).isoformat()

                with (
                    mock.patch.object(
                        honeypot.joinwatch.joinwatch_publication,
                        "publish_joinwatch_incident",
                        mock.AsyncMock(),
                    ),
                    mock.patch.object(
                        honeypot.discord,
                        "utils",
                        SimpleNamespace(format_dt=lambda value, style: value.isoformat()),
                        create=True,
                    ),
                ):
                    await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)

                self.assertNotIn(member_key, runtime.pending_assignments)
                self.assertIn(member_key, runtime.pending_roles)
                applied = runtime.pending_roles[member_key]
                self.assertEqual(applied["expires_at"], original_deadline)
                self.assertEqual(applied["join_count"], 1)
                self.assertEqual(applied["alert_message_id"], 701)
                self.assertIn(runtime.role, runtime.member.roles)

    async def test_new_incident_status_edit_uses_partial_message_without_fetch(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime = _make_runtime(honeypot, random_delay=False)
                with (
                    mock.patch.object(honeypot.discord, "Embed", _Embed),
                    mock.patch.object(
                        honeypot.discord,
                        "Color",
                        SimpleNamespace(orange=mock.Mock(return_value=None)),
                    ),
                    mock.patch.object(
                        honeypot.discord,
                        "utils",
                        SimpleNamespace(format_dt=lambda value, style: value.isoformat()),
                        create=True,
                    ),
                ):
                    await runtime.cog.on_member_join(runtime.member)
                    incident = runtime.pending_roles[str(runtime.member.id)]
                    await honeypot.joinwatch.joinwatch_publication.publish_joinwatch_incident(
                        runtime.cog,
                        runtime.guild,
                        incident,
                        "Banned",
                    )

                runtime.alert_channel.fetch_message.assert_not_awaited()
                runtime.alert_channel.get_partial_message.assert_called_once_with(701)
                runtime.partial_message.edit.assert_awaited_once()
                edited_embed = runtime.partial_message.edit.await_args.kwargs["embed"]
                status_fields = [
                    field for field in edited_embed.fields if field.name == "Auto-role:"
                ]
                self.assertEqual(len(status_fields), 1)
                self.assertEqual(status_fields[0].value, "Banned")
                runtime.cog._record_daily_stat.assert_awaited_once_with(
                    runtime.guild,
                    mock.ANY,
                    "shadowbans",
                )

    async def test_missing_alert_disables_later_edits_without_weakening_role(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime = _make_runtime(honeypot, random_delay=False)
                runtime.cog._record_operational_failure = mock.AsyncMock()
                runtime.partial_message.edit.side_effect = honeypot.discord.NotFound()
                with (
                    mock.patch.object(honeypot.discord, "Embed", _Embed),
                    mock.patch.object(
                        honeypot.discord,
                        "Color",
                        SimpleNamespace(orange=mock.Mock(return_value=None)),
                    ),
                    mock.patch.object(
                        honeypot.discord,
                        "utils",
                        SimpleNamespace(format_dt=lambda value, style: value.isoformat()),
                        create=True,
                    ),
                ):
                    await runtime.cog.on_member_join(runtime.member)

                    runtime.member.roles = []
                    runtime.member.joined_at = datetime.now(timezone.utc)
                    await runtime.cog.on_member_join(runtime.member)

                    runtime.member.roles = []
                    runtime.member.joined_at = datetime.now(timezone.utc)
                    await runtime.cog.on_member_join(runtime.member)

                incident = runtime.pending_roles[str(runtime.member.id)]
                self.assertTrue(incident.get("alert_updates_disabled", False))
                self.assertEqual(runtime.partial_message.edit.await_count, 1)
                self.assertEqual(runtime.member.add_roles.await_count, 3)
                self.assertEqual(runtime.alert_channel.send.await_count, 1)
                runtime.cog._record_operational_failure.assert_awaited_once()

    async def test_transient_alert_failure_keeps_later_updates_enabled(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime = _make_runtime(honeypot, random_delay=False)
                runtime.cog._record_operational_failure = mock.AsyncMock()
                with (
                    mock.patch.object(honeypot.discord, "Embed", _Embed),
                    mock.patch.object(
                        honeypot.discord,
                        "Color",
                        SimpleNamespace(orange=mock.Mock(return_value=None)),
                    ),
                    mock.patch.object(
                        honeypot.discord,
                        "utils",
                        SimpleNamespace(format_dt=lambda value, style: value.isoformat()),
                        create=True,
                    ),
                ):
                    await runtime.cog.on_member_join(runtime.member)
                    runtime.partial_message.edit.side_effect = (
                        honeypot.discord.HTTPException("temporary failure")
                    )
                    incident = runtime.pending_roles[str(runtime.member.id)]
                    await honeypot.joinwatch.joinwatch_publication.publish_joinwatch_incident(
                        runtime.cog,
                        runtime.guild,
                        incident,
                        "Retrying later.",
                    )

                self.assertFalse(incident.get("alert_updates_disabled", False))
                runtime.cog._record_operational_failure.assert_awaited_once()

    async def test_missing_alert_channel_disables_later_updates(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime = _make_runtime(honeypot, random_delay=False)
                runtime.cog._record_operational_failure = mock.AsyncMock()
                with (
                    mock.patch.object(honeypot.discord, "Embed", _Embed),
                    mock.patch.object(
                        honeypot.discord,
                        "Color",
                        SimpleNamespace(orange=mock.Mock(return_value=None)),
                    ),
                    mock.patch.object(
                        honeypot.discord,
                        "utils",
                        SimpleNamespace(format_dt=lambda value, style: value.isoformat()),
                        create=True,
                    ),
                ):
                    await runtime.cog.on_member_join(runtime.member)
                    incident = runtime.pending_roles[str(runtime.member.id)]
                    runtime.guild.get_channel = lambda _channel_id: None
                    runtime.cog.bot.get_channel = mock.Mock(return_value=None)
                    await honeypot.joinwatch.joinwatch_publication.publish_joinwatch_incident(
                        runtime.cog,
                        runtime.guild,
                        incident,
                        "Role manually removed",
                    )

                self.assertTrue(incident.get("alert_updates_disabled", False))
                runtime.partial_message.edit.assert_not_awaited()
                runtime.cog._record_operational_failure.assert_awaited_once()

    async def test_terminal_timer_settles_in_original_alert_without_new_message(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime = _make_runtime(honeypot, random_delay=False)
                runtime.cog.bot.guilds = [runtime.guild]
                discord_stubs = (
                    mock.patch.object(honeypot.discord, "Embed", _Embed),
                    mock.patch.object(
                        honeypot.discord,
                        "Color",
                        SimpleNamespace(
                            orange=mock.Mock(return_value=None),
                            dark_red=mock.Mock(return_value=None),
                        ),
                    ),
                    mock.patch.object(
                        honeypot.discord,
                        "utils",
                        SimpleNamespace(format_dt=lambda value, style: value.isoformat()),
                        create=True,
                    ),
                )
                with discord_stubs[0], discord_stubs[1], discord_stubs[2]:
                    await runtime.cog.on_member_join(runtime.member)
                    member_key = str(runtime.member.id)
                    runtime.pending_roles[member_key]["expires_at"] = (
                        datetime.now(timezone.utc) - timedelta(minutes=1)
                    ).isoformat()

                    await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)

                self.assertNotIn(member_key, runtime.pending_roles)
                self.assertEqual(runtime.alert_channel.send.await_count, 1)
                runtime.partial_message.edit.assert_awaited_once()
                final_embed = runtime.partial_message.edit.await_args.kwargs["embed"]
                status_fields = [
                    field for field in final_embed.fields if field.name == "Auto-role:"
                ]
                self.assertEqual(len(status_fields), 1)
                self.assertEqual(
                    status_fields[0].value,
                    "Auto-role timer expired",
                )

    async def test_rejoins_after_delayed_role_application_share_one_counter(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime = _make_runtime(honeypot, random_delay=True)
                runtime.cog.bot.guilds = [runtime.guild]
                with (
                    mock.patch.object(honeypot.discord, "Embed", _Embed),
                    mock.patch.object(
                        honeypot.discord,
                        "Color",
                        SimpleNamespace(orange=mock.Mock(return_value=None)),
                    ),
                    mock.patch.object(
                        honeypot.discord,
                        "utils",
                        SimpleNamespace(format_dt=lambda value, style: value.isoformat()),
                        create=True,
                    ),
                    mock.patch.object(
                        honeypot.joinwatch.random,
                        "randint",
                        side_effect=(5, 7, 9),
                    ) as randint,
                ):
                    await runtime.cog.on_member_join(runtime.member)
                    member_key = str(runtime.member.id)
                    original_deadline = runtime.pending_assignments[member_key]["expires_at"]
                    runtime.pending_assignments[member_key]["apply_at"] = (
                        datetime.now(timezone.utc) - timedelta(minutes=1)
                    ).isoformat()

                    with mock.patch.object(
                        honeypot.joinwatch.joinwatch_publication,
                        "publish_joinwatch_incident",
                        mock.AsyncMock(),
                    ):
                        await honeypot.joinwatch.joinwatch_auto_role_loop(runtime.cog)

                    runtime.member.roles = []
                    runtime.member.joined_at = datetime.now(timezone.utc)
                    await runtime.cog.on_member_join(runtime.member)

                    runtime.member.joined_at = datetime.now(timezone.utc)
                    await runtime.cog.on_member_join(runtime.member)

                assignment = runtime.pending_assignments[member_key]
                self.assertEqual(assignment["join_count"], 3)
                self.assertEqual(assignment["expires_at"], original_deadline)
                self.assertEqual(randint.call_count, 2)
                self.assertEqual(runtime.alert_channel.send.await_count, 1)

    async def test_pre_change_pending_role_keeps_its_deadline_on_rejoin(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                runtime = _make_runtime(honeypot, random_delay=False)
                member_key = str(runtime.member.id)
                original_deadline = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
                runtime.pending_roles[member_key] = {
                    "role_id": runtime.role.id,
                    "applied_at": datetime.now(timezone.utc).isoformat(),
                    "expires_at": original_deadline,
                    "alert_channel_id": runtime.alert_channel.id,
                    "alert_message_id": 701,
                }
                with (
                    mock.patch.object(honeypot.discord, "Embed", _Embed),
                    mock.patch.object(
                        honeypot.discord,
                        "Color",
                        SimpleNamespace(orange=mock.Mock(return_value=None)),
                    ),
                    mock.patch.object(
                        honeypot.discord,
                        "utils",
                        SimpleNamespace(format_dt=lambda value, style: value.isoformat()),
                        create=True,
                    ),
                ):
                    await runtime.cog.on_member_join(runtime.member)

                upgraded = runtime.pending_roles[member_key]
                self.assertEqual(upgraded["expires_at"], original_deadline)
                self.assertEqual(upgraded["join_count"], 2)
                self.assertEqual(runtime.alert_channel.send.await_count, 0)
                self.assertEqual(runtime.member.add_roles.await_count, 1)
                runtime.partial_message.edit.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
