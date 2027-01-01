"""Guild setting and joinwatch command flows.

Each of these classes owns a single command surface and one or two tests;
they are grouped here rather than given a module apiece.
"""

import logging
import typing
import unittest
from contextlib import ExitStack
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
    permission_context,
)


class _OverviewAllowedMentions:
    marker = object()

    @classmethod
    def none(cls):
        return cls.marker


class _ListSetting:
    def __init__(self, values):
        self.values = values

    def __call__(self):
        return self

    async def __aenter__(self):
        return self.values

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class _ScalarSetting:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        async def read():
            return self.value

        return read()

    async def set(self, value):
        self.value = value


class AttachmentPatternTests(unittest.IsolatedAsyncioTestCase):
    async def test_pattern_commands_leave_inactive_regexes_untouched(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                ctx = moderator_context(guild=SimpleNamespace(id=100), send=mock.AsyncMock())
                group = cog.config.guild(ctx.guild)
                old = [r"^image$", "same.png"]
                try:
                    await group.set_raw("attachment_patterns", value=old)
                    await cog._prune_unknown_guild_config()
                    await cog.keyword_attachments_list(ctx)
                    self.assertIn("No custom filename patterns", ctx.send.call_args.args[0])
                    await cog.keyword_attachments_add(ctx, pattern="  Scam*.PNG  ")
                    self.assertIn("`Scam*.PNG`", ctx.send.call_args.args[0])
                    with self.assertRaisesRegex(honeypot.commands.UserFeedbackCheckFailure, "already exists"):
                        await cog.keyword_attachments_add(ctx, pattern="scam*.png")
                    await cog.keyword_attachments_list(ctx)
                    self.assertIn("1. `Scam*.PNG`", ctx.send.call_args.args[0])
                    self.assertFalse(ctx.send.call_args.kwargs["allowed_mentions"].everyone)
                    await cog.config_keywords(ctx)
                    self.assertIn("Attachment patterns: 1", ctx.send.call_args.args[0])
                    await cog.keyword_attachments_remove(ctx, pattern="scam*.png")
                    self.assertEqual(await group.attachment_wildcards(), [])
                    await cog.keyword_attachments_add(ctx, pattern="*.exe")
                    await cog.keyword_attachments_reset(ctx)
                    self.assertEqual(await group.attachment_wildcards(), [])
                    self.assertEqual(await group.get_raw("attachment_patterns"), old)
                finally:
                    cog._settings_store.close()

    async def test_pattern_limits_and_permissions(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                ctx = moderator_context(guild=SimpleNamespace(id=100), send=mock.AsyncMock())
                for command in honeypot.Honeypot.keyword_attachments.commands:
                    self.assertFalse(await command.can_run(permission_context(manage_messages=False)))
                    self.assertTrue(await command.can_run(permission_context(manage_messages=True)))
                try:
                    for pattern in (" ", "a\nb", "a" * 81):
                        with self.assertRaisesRegex(honeypot.commands.UserFeedbackCheckFailure, "1 to 80"):
                            await cog.keyword_attachments_add(ctx, pattern=pattern)
                    for i in range(10):
                        await cog.keyword_attachments_add(ctx, pattern=str(i) + "\U0001f600" * 79)
                    with self.assertRaisesRegex(honeypot.commands.UserFeedbackCheckFailure, "up to 10"):
                        await cog.keyword_attachments_add(ctx, pattern="one more")
                    await cog.keyword_attachments_list(ctx)
                    output = ctx.send.call_args.args[0]
                    self.assertIn("10. `9", output)
                    self.assertLessEqual(len(output.encode("utf-16-le")), 4000)
                finally:
                    cog._settings_store.close()

    def test_only_stars_and_question_marks_are_special(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                match = honeypot.detection._filename_matcher
                for pattern, yes, no in (
                    ("*.exe", "SETUP.EXE", "setup.exe.txt"),
                    ("scam*.png", "SCAM.png", "prefixscam.png"),
                    ("a?b", "a.b", "ab"),
                    ("[ab].txt", "[ab].txt", "a.txt"),
                    ("x+(1).png", "x+(1).png", "xx1.png"),
                    ("*x*y**.zip", "xxY.zip", "xxY.zip.bak"),
                ):
                    with self.subTest(pattern=pattern):
                        self.assertTrue(match(pattern).fullmatch(yes))
                        self.assertFalse(match(pattern).fullmatch(no))
                settings = honeypot.settings.GuildSettings.from_mapping({
                    "attachment_wildcards": ["x" * 81, "", "a\nb"] + ["*.exe"] * 20,
                })
                self.assertEqual(settings.attachment_wildcards, ["*.exe"] * 7)


class RoleNtSettingsFlowTests(unittest.IsolatedAsyncioTestCase):
    def test_role_nt_channel_commands_accept_forum_channels(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                for command in (
                    honeypot.Honeypot.punishment_role_nt_add,
                    honeypot.Honeypot.punishment_role_nt_remove_channel,
                ):
                    annotation = typing.get_type_hints(
                        command.callback,
                        globalns=vars(honeypot),
                    )["channels"]
                    converter = typing.get_args(annotation)[0]
                    accepted_types = set(typing.get_args(converter) or (converter,))

                    self.assertIn(honeypot.discord.TextChannel, accepted_types)
                    self.assertIn(honeypot.discord.ForumChannel, accepted_types)

    async def test_add_registers_one_role_for_multiple_source_channels(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                configured = _ScalarSetting({})
                cog.config = SimpleNamespace(
                    guild=lambda guild: SimpleNamespace(
                        manual_punishment_roles=configured,
                    )
                )
                cog._missing_role_assignment_permission = mock.Mock(
                    return_value=None
                )
                role = SimpleNamespace(id=500, name="French-n’t", mention="@French-n’t")
                channels = [
                    SimpleNamespace(id=100, name="french"),
                    SimpleNamespace(id=101, name="french-help"),
                ]
                ctx = SimpleNamespace(
                    bot=SimpleNamespace(),
                    guild=SimpleNamespace(id=1, owner_id=2),
                    author=SimpleNamespace(id=2),
                    send=mock.AsyncMock(),
                )

                await cog.punishment_role_nt_add(ctx, role, channels)

                self.assertEqual(
                    configured.value,
                    {
                        "500": {
                            "source_channel_ids": [100, 101],
                            "notification_channel_id": None,
                        }
                    },
                )
                rendered = ctx.send.await_args.args[0]
                self.assertIn("French-n’t", rendered)
                self.assertIn("#french", rendered)
                self.assertIn("#french-help", rendered)

    async def test_list_paginates_large_role_nt_configuration(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                configured = _ScalarSetting(
                    {
                        str(role_id): {
                            "source_channel_ids": list(range(100, 125)),
                            "notification_channel_id": None,
                        }
                        for role_id in range(500, 525)
                    }
                )
                cog.config = SimpleNamespace(
                    guild=lambda guild: SimpleNamespace(
                        manual_punishment_roles=configured,
                    )
                )
                guild = SimpleNamespace(
                    get_role=lambda role_id: SimpleNamespace(
                        id=role_id,
                        name=f"role-{role_id}-{'x' * 80}",
                    ),
                    get_channel=lambda channel_id: (
                        SimpleNamespace(
                            id=channel_id,
                            name=f"channel-{channel_id}-{'y' * 60}",
                        )
                        if channel_id is not None
                        else None
                    ),
                )
                ctx = SimpleNamespace(bot=SimpleNamespace(), guild=guild, send=mock.AsyncMock())

                await cog.punishment_role_nt_list(ctx)

                pages = [call.args[0] for call in ctx.send.await_args_list]
                self.assertGreater(len(pages), 1)
                self.assertTrue(all(len(page) <= 2_000 for page in pages))
                rendered = "\n".join(pages)
                self.assertIn("role-500-", rendered)
                self.assertIn("role-524-", rendered)


class ImageScanSettingsFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_malformed_threshold_defaults_in_public_threshold_query(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog.config = SimpleNamespace(
                    guild=lambda guild: SimpleNamespace(
                        all=mock.AsyncMock(
                            return_value={
                                "imagescan_detector_threshold": "invalid",
                            }
                        )
                    )
                )
                cog._imagescan_model_state = mock.AsyncMock(
                    return_value={
                        "configured_threshold": 20,
                        "effective_threshold": 20,
                    }
                )
                ctx = SimpleNamespace(
                    bot=SimpleNamespace(),
                    guild=SimpleNamespace(id=100),
                    send=mock.AsyncMock(),
                )

                await cog.imagescan_detector_threshold(ctx)

                ctx.send.assert_awaited_once_with(
                    "Threshold: 20 effective 20"
                )


class PurgeMaintenanceSettingsFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_maintenance_prunes_registry_at_fourteen_days(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                await cog._message_registry.initialize()
                await cog._message_registry.observe(
                    honeypot.MessageRecord(
                        message_id=400,
                        guild_id=100,
                        channel_id=300,
                        author_id=200,
                        created_at=datetime.now(timezone.utc) - timedelta(days=15),
                        pinned=False,
                        author_kind="member",
                        fingerprint="fingerprint",
                    )
                )

                await cog.purge_cache_cleanup_loop.function(cog)

                self.assertEqual(
                    await cog._message_registry.recent_by_author(100, 200),
                    (),
                )


class DiagnosticSettingsFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_malformed_dry_run_defaults_in_owner_config_output(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog.config = SimpleNamespace(
                    guild=lambda guild: SimpleNamespace(
                        all=mock.AsyncMock(
                            return_value={
                                "dry_run": "false",
                            }
                        )
                    )
                )
                ctx = moderator_context(
                    guild=SimpleNamespace(id=100),
                    send=mock.AsyncMock(),
                )

                await cog.config_honeypot(ctx)

                output = ctx.send.await_args.args[0]
                self.assertIn("Dry run: disabled", output)


class SettingCommandSettingsFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_malformed_backward_window_defaults_in_owner_query(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = honeypot.Honeypot(_Bot(), _operational_support())
                cog.config = SimpleNamespace(
                    guild=lambda guild: SimpleNamespace(
                        all=mock.AsyncMock(
                            return_value={
                                "purge_backward_seconds": "999",
                            }
                        )
                    )
                )
                ctx = SimpleNamespace(
                    bot=SimpleNamespace(),
                    guild=SimpleNamespace(id=100),
                    send=mock.AsyncMock(),
                )

                with self.assertLogs("red.Honeypot", level=logging.WARNING):
                    await cog.purge_backward(ctx)

                ctx.send.assert_awaited_once_with(
                    "Backward purge window: 60s"
                )


class JoinwatchSettingsFlowTests(unittest.IsolatedAsyncioTestCase):
    async def test_malformed_disabled_setting_does_not_publish_join_alert(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                bot = _Bot()
                bot.cog_disabled_in_guild = mock.AsyncMock(return_value=False)
                cog = honeypot.Honeypot(bot, _operational_support())
                config = {
                    "joinwatch_enabled": "false",
                    "joinwatch_channel": 300,
                    "joinwatch_min_age_hours": 24,
                    "joinwatch_auto_role_enabled": False,
                    "joinwatch_alert_enabled": True,
                }
                await cog.config.guild_from_id(100).set_raw(value=config)
                cog._case_store.initialize()
                alert_channel = SimpleNamespace(bot=SimpleNamespace(), send=mock.AsyncMock())
                cog._get_text_channel_or_thread = mock.Mock(
                    return_value=alert_channel
                )
                cog._increment_stat = mock.AsyncMock()
                honeypot.joinwatch_state.store_alert_reference = mock.AsyncMock()
                guild = SimpleNamespace(id=100)
                member = SimpleNamespace(
                    id=200,
                    guild=guild,
                    bot=False,
                    created_at=datetime.now(timezone.utc) - timedelta(hours=1),
                    joined_at=datetime.now(timezone.utc),
                    display_name="New Member",
                    display_avatar=None,
                    mention="<@200>",
                    roles=[],
                )
                embed = SimpleNamespace(
                    set_author=mock.Mock(),
                    set_thumbnail=mock.Mock(),
                    add_field=mock.Mock(),
                )

                with mock.patch.object(
                    honeypot.discord,
                    "Embed",
                    return_value=embed,
                ), mock.patch.object(
                    honeypot.discord,
                    "Color",
                    SimpleNamespace(orange=mock.Mock(return_value=None)),
                ):
                    await cog.on_member_join(member)

                alert_channel.send.assert_not_awaited()


class JoinwatchCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_bantimers_requires_moderator_permissions_and_private_output(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                command = honeypot.Honeypot.joinwatch_bantimers
                self.assertEqual(command.qualified_name, "honeypot joinwatch bantimers")
                self.assertFalse(await command.can_run(permission_context(manage_messages=False)))
                self.assertTrue(await command.can_run(permission_context(manage_messages=True)))

                cog = object.__new__(honeypot.Honeypot)
                cog.config = mock.Mock()
                ctx = SimpleNamespace(
                    bot=SimpleNamespace(),
                    guild=SimpleNamespace(default_role=object()),
                    channel=SimpleNamespace(permissions_for=lambda role: SimpleNamespace(view_channel=True)),
                    send=mock.AsyncMock(),
                )
                await command.callback(cog, ctx)
                cog.config.guild.assert_not_called()
                ctx.send.assert_awaited_once_with("Use this command in a private moderator channel")

    async def test_bantimers_includes_role_holders_without_creating_timers(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                for timed in (False, True):
                    with self.subTest(timed=timed):
                        manual = SimpleNamespace(id=12, display_name="manual")
                        automatic = SimpleNamespace(id=11, display_name="automatic")
                        pending = {
                            "11": {
                                "role_id": 99,
                                "expires_at": "2099-01-01T00:00:00+00:00",
                            }
                        } if timed else {}
                        config = dict(honeypot.settings.DEFAULTS)
                        config.update(joinwatch_auto_role_id=99)
                        role = SimpleNamespace(members=[manual, automatic] if timed else [manual])
                        guild = SimpleNamespace(
                            id=100,
                            default_role=object(), chunked=True,
                            get_role=mock.Mock(return_value=role),
                            get_member=mock.Mock(return_value=automatic),
                        )
                        cog = object.__new__(honeypot.Honeypot)
                        cog._case_store = honeypot.DetectionCaseStore(
                            Path(directory) / f"bantimers_{int(timed)}.sqlite"
                        )
                        cog._case_store.initialize()
                        if timed:
                            cog._case_store.upsert(100, 11, "pending_role", pending["11"])
                            cog._case_store.upsert(100, 13, "pending_role", {
                                "role_id": 99, "test": True, "expires_at": "2020-01-01T00:00:00+00:00",
                            })
                        cog.config = SimpleNamespace(guild=mock.Mock(
                            return_value=SimpleNamespace(all=mock.AsyncMock(return_value=config))
                        ))
                        cog._get_member_or_fetch = mock.AsyncMock(return_value=automatic)
                        ctx = moderator_context(
                            guild=guild, send=mock.AsyncMock(),
                            channel=SimpleNamespace(permissions_for=lambda role: SimpleNamespace(view_channel=False)),
                        )
                        with mock.patch.object(honeypot.discord.utils, "format_dt", return_value="later", create=True):
                            await honeypot.Honeypot.joinwatch_bantimers.callback(cog, ctx)
                        output = "\n".join(call.args[0] for call in ctx.send.await_args_list)
                        self.assertIn("Without JoinWatch timer: 1", output)
                        self.assertIn("manual (12)", output)
                        self.assertIn(f"With timer: {int(timed)}", output)
                        self.assertEqual("CAPTCHA tests: 1" in output, timed)
                        self.assertEqual("expires: later" in output, timed)
                        self.assertNotIn("due now", output)
                        self.assertEqual(len(pending), int(timed))
                        cog._get_member_or_fetch.assert_not_awaited()
                        self.assertNotIn("cache is incomplete", output)
                        guild.chunked = False
                        ctx.send.reset_mock()
                        with mock.patch.object(honeypot.discord.utils, "format_dt", return_value="later", create=True):
                            await honeypot.Honeypot.joinwatch_bantimers.callback(cog, ctx)
                        output = "\n".join(call.args[0] for call in ctx.send.await_args_list)
                        self.assertIn("Member cache is incomplete", output)
                        self.assertIn("manual (12)", output)

    async def test_max_age_accepts_only_hours_in_range(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            cog = object.__new__(hp.Honeypot)
            for hours in (0, 1, 1_000_000, 1_000_001):
                with self.subTest(hours=hours):
                    age = _ScalarSetting(24)
                    config = SimpleNamespace(joinwatch_min_age_hours=age)
                    cog.config = SimpleNamespace(guild=mock.Mock(return_value=config))
                    ctx = SimpleNamespace(bot=SimpleNamespace(), guild=object(), send=mock.AsyncMock())
                    await cog.max_age(ctx, hours)
                    if hours in (0, 1_000_001):
                        self.assertEqual(age.value, 24)
                        ctx.send.assert_awaited_once_with("Hours must be between 1 and 1000000")
                    else:
                        self.assertEqual(age.value, hours)


class GroupOverviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = stack.enter_context(TemporaryDirectory())
        self.hp = stack.enter_context(_isolated_honeypot_modules(Path(directory)))
        stack.enter_context(mock.patch.object(self.hp.discord, "Embed", _OverviewEmbed))
        stack.enter_context(mock.patch.object(self.hp.discord, "AllowedMentions", _OverviewAllowedMentions))
        self.cog = object.__new__(self.hp.Honeypot)

    def context(self, command, *, private=False):
        return moderator_context(
            guild=SimpleNamespace(id=10, default_role=object()),
            channel=SimpleNamespace(permissions_for=lambda _: SimpleNamespace(view_channel=not private)),
            clean_prefix="??", command=command, send=mock.AsyncMock(),
        )

    def rendered(self, ctx):
        parts = []
        for call in ctx.send.await_args_list:
            parts.extend(call.args)
            if "embed" in call.kwargs:
                parts.extend(field.value for field in call.kwargs["embed"].fields)
        return "\n".join(parts)

    async def test_public_channels_overview_lists_commands_without_reading_configuration(self):
        ctx = self.context(self.hp.Honeypot.channels)
        self.cog.config = SimpleNamespace(guild=mock.Mock(side_effect=AssertionError("Public config read")))
        await self.cog.channels(ctx)

        rendered = self.rendered(ctx)
        self.assertIn("Current values are hidden", rendered)
        for invocation in (
            "review [channel|clear]", "daily-stats [channel|clear]", "gif-debug [channel|clear]",
            "honeypot", "gif-detector",
        ):
            self.assertIn(f"`??honeypot channels {invocation}`", rendered)
        self.assertNotIn("Review: Not configured", rendered)
        self.assertNotIn("channels honeypot add", rendered)
        self.assertNotIn("channels gif-detector remove", rendered)

    async def test_private_channels_overview_uses_names_without_repeating_channel_ids(self):
        ctx = self.context(self.hp.Honeypot.channels, private=True)
        ctx.guild.get_channel = {77: SimpleNamespace(id=77, name="automod-filter", mention="<#77>")}.get
        settings = dict(self.hp.settings.DEFAULTS, review_channel=77)
        self.cog.bot = SimpleNamespace(get_channel=mock.Mock(return_value=None))
        self.cog.config = SimpleNamespace(guild=lambda _: SimpleNamespace(all=mock.AsyncMock(return_value=settings)))
        await self.cog.channels(ctx)

        rendered = self.rendered(ctx)
        self.assertIn("Review: #automod-filter", rendered)
        self.assertNotIn("<#77>", rendered)
        self.assertNotIn("(77)", rendered)
        self.assertIn("Destinations", rendered)
        self.assertIn("GIF debug logging: false", rendered)

    async def test_gif_overview_stops_at_channel_branch_and_lists_message_reset(self):
        ctx = self.context(self.hp.Honeypot.gif_detector, private=True)
        with mock.patch.object(self.hp.gif_detector, "config_gif_detector", new_callable=mock.AsyncMock) as configure:
            await self.cog.gif_detector(ctx)
        configure.assert_awaited_once_with(self.cog, ctx)
        rendered = self.rendered(ctx)
        self.assertIn("`??honeypot gifdetector channel`", rendered)
        self.assertNotIn("gifdetector channel add", rendered)
        self.assertNotIn("gifdetector channel remove", rendered)
        self.assertIn("`??honeypot gifdetector message [text]`", rendered)
        self.assertIn("??honeypot gifdetector message reset", rendered)
        self.assertNotIn("message set", rendered)

    async def test_gif_scope_paths_share_permission_validation(self):
        honeypot = self.hp
        values = []
        guild_config = SimpleNamespace(
            gif_detector_channels=_ListSetting(values)
        )
        cog = self.cog
        cog.config = SimpleNamespace(
            guild=mock.Mock(return_value=guild_config)
        )
        cog._missing_channel_permissions = mock.Mock(
            return_value="I need `Manage Messages` in #gifs."
        )
        target = SimpleNamespace(
            id=12,
            parent_id=10,
            parent=SimpleNamespace(id=10, mention="#gifs"),
            mention="#thread",
        )
        ctx = SimpleNamespace(
            bot=SimpleNamespace(),
            guild=object(),
            channel=target,
            send=mock.AsyncMock(),
        )

        for command in (
            honeypot.Honeypot.gif_detector_channel_add,
            honeypot.Honeypot.channels_gif_detector_add,
        ):
            with self.subTest(command=command.qualified_name):
                with self.assertRaises(
                    honeypot.commands.UserFeedbackCheckFailure
                ):
                    await command.callback(cog, ctx, target)

        self.assertEqual(values, [])
        self.assertEqual(cog._missing_channel_permissions.call_count, 2)

    async def test_deleted_channel_cleanup_clears_all_registered_references(self):
        honeypot = self.hp
        deleted_id = 44
        settings = {}
        for category in honeypot.channel_routing.CHANNEL_CATEGORIES:
            if category.cardinality == "single":
                value = deleted_id if category.key == "gif_debug" else 99
                settings[category.config_field] = _ScalarSetting(value)
            else:
                values = (
                    [11, deleted_id, 55, deleted_id]
                    if category.key == "honeypot_scope"
                    else [11, 55]
                )
                settings[category.config_field] = _ListSetting(values)
        cog = SimpleNamespace(
            config=SimpleNamespace(
                guild=mock.Mock(return_value=SimpleNamespace(**settings))
            )
        )
        channel = SimpleNamespace(
            id=deleted_id,
            guild=SimpleNamespace(id=123),
        )

        await honeypot.channel_routing.clear_deleted_channel(cog, channel)

        self.assertIsNone(settings["gif_detector_debug_channel"].value)
        self.assertEqual(settings["review_channel"].value, 99)
        self.assertEqual(settings["honeypot_channels"].values, [11, 55])
        self.assertEqual(settings["gif_detector_channels"].values, [11, 55])

    async def test_private_nested_group_reuses_parent_configuration(self):
        ctx = self.context(self.hp.Honeypot.joinwatch_autorole, private=True)
        with mock.patch.object(self.hp.joinwatch_commands, "config_joinwatch", new_callable=mock.AsyncMock) as configure:
            await self.cog.joinwatch_autorole(ctx)
        configure.assert_awaited_once_with(self.cog, ctx)
        rendered = self.rendered(ctx)
        self.assertIn("??honeypot joinwatch autorole timer", rendered)
        self.assertNotIn("Current values are hidden", rendered)

    async def test_long_group_overview_keeps_every_command_within_embed_limits(self):
        commands = [
            SimpleNamespace(
                qualified_name=f"honeypot section command-{index}", signature="<value>",
                short_doc="Configure a deliberately verbose command option safely.",
            )
            for index in range(100)
        ]
        ctx = self.context(SimpleNamespace(name="section", commands=commands))
        await self.cog._send_group_overview(ctx)

        self.assertGreater(ctx.send.await_count, 1)
        for call in ctx.send.await_args_list:
            embed = call.kwargs["embed"]
            self.assertLessEqual(len(embed.fields), 25)
            size = len(embed.title or "") + len(embed.description or "")
            for field in embed.fields:
                self.assertLessEqual(len(field.value), 1024)
                size += len(field.name) + len(field.value)
            self.assertLessEqual(size, 6000)
        rendered = self.rendered(ctx)
        for index in range(100):
            self.assertEqual(rendered.count(f"??honeypot section command-{index} <value>"), 1)

    async def test_root_overview_lists_direct_categories_without_deep_commands(self):
        ctx = self.context(self.hp.Honeypot.honeypot)
        await self.cog.honeypot(ctx)

        rendered = self.rendered(ctx)
        categories = {child.name for child in ctx.command.commands}
        self.assertTrue({"spam", "imagescan", "honeypot", "joinwatch"} <= categories)
        for child in ctx.command.commands:
            self.assertIn(f"??{child.qualified_name}", rendered)
            for nested in child.commands:
                self.assertNotIn(f"??{nested.qualified_name}", rendered)
        self.assertIn("Run a category below", ctx.send.await_args.kwargs["embed"].description)

    async def test_stats_leaf_command_renders_public_safety_counts(self):
        honeypot = self.hp
        self.assertEqual(
            honeypot.Honeypot.honeypot_stats.qualified_name,
            "honeypot stats show",
        )
        cog = self.cog
        cog.config = SimpleNamespace(
            guild=lambda _guild: SimpleNamespace(
                stats=mock.AsyncMock(return_value={
                    "detections": 7,
                    "kicked": 2,
                    "banned": 3,
                    "reviewed": 4,
                    "joinwatch_auto_roles": 5,
                    "joinwatch_auto_role_punishments": 6,
                })
            )
        )
        ctx = SimpleNamespace(bot=SimpleNamespace(), guild=object(), send=mock.AsyncMock())

        await honeypot.Honeypot.honeypot_stats.callback(cog, ctx)

        rendered = ctx.send.await_args.args[0]
        self.assertIn("Detected activity: 7", rendered)
        self.assertIn("Moderation actions: 5", rendered)
        self.assertIn("Sent for review: 4", rendered)
        self.assertIn("Automated protections: 11", rendered)

    async def test_public_groups_render_registered_commands_without_reading_settings(self):
        hp = self.hp.Honeypot
        self.cog.config = SimpleNamespace(guild=mock.Mock(side_effect=AssertionError("Public config read")))
        for group in hp.__cog_commands__:
            if group.kind != "group" or group in (hp.honeypot, hp.channels, hp.gif_detector_message):
                continue
            with self.subTest(group=group.qualified_name):
                ctx = self.context(group)
                await group.callback(self.cog, ctx)
                ctx.send.assert_awaited_once()
                self.assertIs(ctx.send.await_args.kwargs["allowed_mentions"], _OverviewAllowedMentions.marker)
                rendered = self.rendered(ctx)
                if group is hp.debug_imagescan:
                    self.assertIn("??honeypot debug imagescan importtpzip", rendered)
                for child in group.commands:
                    if not child.hidden:
                        self.assertIn(f"??{child.qualified_name}", rendered)
                    else:
                        self.assertNotIn(f"??{child.qualified_name}", rendered)
