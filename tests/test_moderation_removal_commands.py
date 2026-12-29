import unittest
from datetime import datetime, timezone
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

FIRST = 125000000000000001
SECOND = 125000000000000002
THIRD = 125000000000000003


class RemovalCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        try:
            command = getattr(import_module("redbot.core.commands"), "Command", None)
        except ImportError:
            self.skipTest("Requires the Red command parser")
        if not hasattr(command, "_parse_arguments"):
            self.skipTest("Requires the Red command parser")

        self.module = import_module("NHCogs.nhmoderation.nhmoderation")
        self.removal = import_module("NHCogs.nhmoderation.removal_commands")
        self.view = import_module("discord.ext.commands.view").StringView
        self.store_class = import_module("NHCogs.settings_store").SettingsStore
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "settings.sqlite"
        self.cog = object.__new__(self.module.NHModeration)
        self.cog.config = self.settings().namespace("NHModeration", guild_defaults=self.removal.SETTING_DEFAULTS)
        self.cog.sanctions = SimpleNamespace(execute=AsyncMock(return_value=391))

    def settings(self):
        return self.store_class(self.path)

    def context(self, *, private=False, author_id=30):
        role = object()
        author = Mock(spec=self.module.discord.Member, id=author_id, bot=False)
        member = Mock(spec=self.module.discord.Member, id=FIRST)
        members = {member.id: member, author.id: author}
        channel = SimpleNamespace(
            id=20,
            permissions_for=lambda target: SimpleNamespace(
                view_channel=not private or target is not role, manage_messages=target is author,
            ),
        )
        guild = SimpleNamespace(
            id=10, default_role=role, get_member=Mock(side_effect=members.get),
            fetch_member=AsyncMock(), unavailable=False, get_channel_or_thread={channel.id: channel}.get,
        )
        bot = SimpleNamespace(get_guild={guild.id: guild}.get, is_owner=AsyncMock(return_value=False))
        self.cog.bot = bot
        return SimpleNamespace(
            bot=bot, guild=guild, channel=channel, author=author, clean_prefix="?",
            message=SimpleNamespace(id=100, attachments=[], reference=None), send=AsyncMock(),
        )

    async def invoke(self, name, ctx, arguments=""):
        command = getattr(self.cog, name).copy()
        command.cog = self.cog
        ctx.command = command
        ctx.view = self.view(arguments)
        try:
            await command._parse_arguments(ctx)
            await command.callback(*ctx.args, **ctx.kwargs)
        except self.module.commands.CommandError as error:
            await self.cog.cog_command_error(ctx, error)

    def unknown_member(self, code=10007):
        response = SimpleNamespace(status=404, reason="Not Found")
        return self.module.discord.NotFound(response, {"code": code, "message": "Synthetic API response"})

    def last_sanction(self):
        return self.cog.sanctions.execute.await_args.kwargs

    async def test_repost_notice_channel_read_set_and_clear(self):
        ctx = self.context()
        self.cog._reaction_presets = {}
        self.cog.config = self.settings().namespace("NHModeration", guild_defaults={"repost_notice_channel": None})
        channel = Mock(spec=self.module.discord.TextChannel, id=SECOND, guild=ctx.guild, mention=f"<#{SECOND}>")
        channel.name = "reposts"
        channel.permissions_for.return_value = SimpleNamespace(view_channel=True, send_messages=True)
        ctx.guild.me = object()
        ctx.guild.get_channel = {SECOND: channel}.get
        command = "nhmod_reactions_alert_repost_channel"
        await self.invoke(command, ctx)
        self.assertIn("?nhmod reactions alert repost-channel <channel|clear>", ctx.send.await_args.args[0])
        await self.invoke(command, ctx, channel.mention)
        self.assertEqual(await self.cog.config.guild(ctx.guild).repost_notice_channel(), SECOND)
        self.assertFalse(ctx.send.await_args.kwargs["allowed_mentions"].users)
        await self.invoke(command, ctx)
        self.assertIn("#reposts", ctx.send.await_args.args[0])
        await self.invoke(command, ctx, "clear")
        self.assertIsNone(await self.cog.config.guild(ctx.guild).repost_notice_channel())

    async def test_repost_command_parses_one_emoji_and_shows_usage_when_missing(self):
        ctx = self.context(private=True)
        self.cog._reaction_presets = {}
        self.cog._update_reactions = AsyncMock()
        await self.invoke("nhmod_reactions_alert_repost", ctx)
        self.assertIn("?nhmod reactions alert repost <emoji|clear>", ctx.send.await_args.args[0])
        await self.invoke("nhmod_reactions_alert_repost", ctx, "🔁 🔂")
        self.cog._update_reactions.assert_not_awaited()
        await self.invoke("nhmod_reactions_alert_repost", ctx, "🔁")
        self.assertEqual(ctx.send.await_args.args, ("Repost emoji: 🔁",))
        await self.invoke("nhmod_reactions_alert_repost", ctx, "clear")
        self.assertEqual(ctx.send.await_args.args, ("Repost alerts are off",))

    def flag_context(self, alert_channel):
        ctx = self.context(private=True)
        self.cog.bot = ctx.bot
        ctx.bot.user = SimpleNamespace(id=50)
        ctx.bot.get_cog = lambda name: self.cog
        self.cog.sanctions.enabled = Mock(return_value=True)
        self.cog._reaction_presets = {10: self.module.ReactionPresetSettings(
            enabled=True, channels=frozenset({21}), alert_channel=alert_channel, alert_emoji="flag",
        )}
        source = SimpleNamespace(id=21, fetch_message=AsyncMock(return_value=SimpleNamespace(reactions=[])))
        ctx.guild.get_channel = {20: ctx.channel, 21: source}.get
        return ctx, source, "https://discord.com/channels/10/21/200"

    async def test_warnflags_links_require_a_private_channel_and_a_configured_source(self):
        ctx, source, link = self.flag_context(alert_channel=22)
        for invalid in (link.replace("/10/", "/90/"), link.replace("/21/", "/20/")):
            await self.invoke("warnflags", ctx, invalid)
            source.fetch_message.assert_not_awaited()

        await self.invoke("warnflags", ctx, link)
        source.fetch_message.assert_awaited_once_with(200)
        self.assertIn("No one", ctx.send.await_args.args[0])
        ctx.channel.permissions_for = lambda _: SimpleNamespace(view_channel=True, manage_messages=True)
        await self.invoke("warnflags", ctx, link)
        self.assertIn("hidden", ctx.send.await_args.args[0])
        source.fetch_message.assert_awaited_once()

    async def test_warnflags_reply_only_accepts_an_open_bot_alert(self):
        ctx, source, link = self.flag_context(alert_channel=20)
        self.cog._settings_store = SimpleNamespace(has_reaction_alert=AsyncMock(return_value=True))
        ctx.message.reference = SimpleNamespace(channel_id=20, message_id=100)
        alert = SimpleNamespace(id=100, author=ctx.author, content=f"flag 10 people flagged a message {link}", webhook_id=None)
        ctx.channel.fetch_message = AsyncMock(return_value=alert)
        await self.invoke("warnflags", ctx)
        source.fetch_message.assert_not_awaited()
        alert.author = ctx.bot.user
        await self.invoke("warnflags", ctx)
        source.fetch_message.assert_awaited_once_with(200)
        alert.content += "\nValid report · <@30>"
        await self.invoke("warnflags", ctx)
        self.assertIn("already been reviewed", ctx.send.await_args.args[0])
        source.fetch_message.assert_awaited_once()

    async def test_warnflags_reply_keeps_the_reviewer_and_credits_the_moderator_issuing_warnings(self):
        ctx, _, link = self.flag_context(alert_channel=20)
        self.cog._reaction_reviews = {}
        self.cog._settings_store = SimpleNamespace(has_reaction_alert=AsyncMock(return_value=True))
        ctx.bot.cog_disabled_in_guild = AsyncMock(return_value=False)
        ctx.message.reference = SimpleNamespace(channel_id=20, message_id=101)
        alert = SimpleNamespace(
            id=101, author=ctx.bot.user, webhook_id=None, edit=AsyncMock(),
            content=f"flag 10 people flagged a message {link}\nFalse positive · <@31>",
        )
        ctx.channel.fetch_message = AsyncMock(return_value=alert)
        review = self.module.reaction_review
        with patch.object(review, "eligible_members", return_value=[FIRST]):
            await self.invoke("warnflags", ctx)
        prompt = ctx.send.await_args.kwargs["view"]
        click = SimpleNamespace(
            id=102, guild_id=10, channel_id=20, user=ctx.author, response=AsyncMock(),
            delete_original_response=AsyncMock(), edit_original_response=AsyncMock(),
        )
        self.cog.sanctions.warn_group = AsyncMock(return_value=(391, 1))
        with patch.object(review.FlaggedPost, "voters", return_value={FIRST}):
            await prompt.children[0].callback(click)
        self.assertEqual(alert.edit.await_args.kwargs["content"], f"{alert.content}\nWarnings issued: 1 · <@30>")
        click.delete_original_response.assert_awaited_once()
        click.edit_original_response.assert_not_awaited()

    async def test_ban_days_and_reason_through_parser(self):
        ctx = self.context()
        await self.cog.config.guild(ctx.guild).set_raw("ban_days", value=4)
        for arguments, days, reason in (
            (f"<@{FIRST}>", 4, None), (f"{FIRST} spam and abuse", 4, "spam and abuse"),
            (f"{FIRST} 0 preserve messages", 0, "preserve messages"), (f"{FIRST} 7", 7, None),
        ):
            with self.subTest(arguments=arguments):
                await self.invoke("ban", ctx, arguments)
                call = self.last_sanction()
                self.assertEqual((call["days"], call["reason"]), (days, reason))
                self.assertEqual(call["target"].id, FIRST)
                self.assertEqual(call["request_id"], f"command:100:{FIRST}")
        ctx.guild.fetch_member.assert_not_awaited()
        self.assertEqual(ctx.send.await_args.args, ("User banned",))
        self.assertFalse(ctx.send.await_args.kwargs["allowed_mentions"].users)

    async def test_custom_ban_replies_survive_reload_and_only_apply_to_successful_bans(self):
        staff = self.context(private=True)
        replies = ["Done. That felt good.", "Bye @everyone {user}"]
        for text in replies:
            await self.invoke("nhmod_ban_replies_add", staff, text)
        self.cog.config = self.settings().namespace("NHModeration", guild_defaults=self.removal.SETTING_DEFAULTS)
        await self.invoke("nhmod_ban_replies", staff)
        fields = staff.send.await_args.kwargs["embed"].fields
        self.assertEqual([field.value for field in fields[:-1]], replies)
        self.assertIn("?nhmod ban replies remove <number>", fields[-1].value)
        self.assertEqual(await self.cog.config.guild_from_id(99).ban_replies(), [])

        ctx = self.context()
        with patch.object(self.removal.random, "choice", return_value=replies[1]) as choose:
            await self.invoke("ban", ctx, f"{FIRST} 1 hardtrolling")
            self.assertEqual(self.last_sanction()["reason"], "hardtrolling")
            self.assertEqual(ctx.send.await_args.args, (replies[1],))
            self.assertFalse(ctx.send.await_args.kwargs["allowed_mentions"].everyone)
            self.assertTrue(ctx.send.await_args.kwargs["suppress_embeds"])
            await self.invoke("tempban", ctx, f"{FIRST} 1d")
            self.assertEqual(ctx.send.await_args.args, ("Temporary ban applied",))
            self.cog.sanctions.execute.side_effect = self.module.commands.UserFeedbackCheckFailure("Denied")
            await self.invoke("ban", ctx, str(FIRST))
            self.assertEqual(ctx.send.await_args.args, ("Denied",))
            choose.assert_called_once_with(replies)

    async def test_ban_reply_validation_and_removing_the_last_entry(self):
        ctx = self.context(private=True)
        await self.invoke("nhmod_ban_replies_add", self.context(), "Public edit")
        for action, usage in (("add", "<text>"), ("remove", "<number>")):
            await self.invoke("nhmod_ban_replies_" + action, ctx)
            self.assertIn(f"?nhmod ban replies {action} {usage}", ctx.send.await_args.args[0])
        for text in ("One", "Two", "One", "x" * 1025):
            await self.invoke("nhmod_ban_replies_add", ctx, text)
        for number in ("0", "-1", "3", "1 extra"):
            await self.invoke("nhmod_ban_replies_remove", ctx, number)
        self.assertEqual(await self.cog.config.guild(ctx.guild).ban_replies(), ["One", "Two"])
        await self.invoke("nhmod_ban_replies_remove", ctx, "1")
        await self.invoke("ban", ctx, str(FIRST))
        self.assertEqual(ctx.send.await_args.args, ("Two",))
        await self.invoke("nhmod_ban_replies_remove", ctx, "1")
        await self.invoke("ban", ctx, str(FIRST))
        self.assertEqual(ctx.send.await_args.args, ("User banned",))

    async def test_shadowban_overview_prompts_for_sync_once_per_joinwatch_role(self):
        ctx = self.context(private=True)
        self.cog.bot = ctx.bot
        self.cog._mute_role_locks = {}
        hp = SimpleNamespace(joinwatch_auto_role_id=AsyncMock(return_value=4), captcha_channel=AsyncMock(return_value=400))
        ctx.bot.get_cog = {"Honeypot": SimpleNamespace(config=SimpleNamespace(guild=lambda _: hp))}.get
        ctx.guild.get_role = lambda rid: SimpleNamespace(id=rid, name="JoinWatch", is_default=lambda: False, managed=False)
        ctx.guild.get_channel = {400: SimpleNamespace(name="captcha")}.get
        ctx.guild.categories = ctx.guild.channels = []
        config = self.cog.config.guild(ctx.guild)
        await config.set_raw("shadowban_exceptions", value=[])
        await config.set_raw("shadowban_view_allows", value={})
        await config.set_raw("shadowban_sync_role_id", value=None)

        async def overview():
            await self.invoke("nhmod_shadowban", ctx)
            return str(ctx.send.await_args.kwargs["embed"].to_dict())

        self.assertIn("Review exceptions first, then run `?nhmod shadowban sync`", await overview())
        await self.invoke("nhmod_shadowban_sync", ctx)
        self.assertEqual(await config.shadowban_sync_role_id(), 4)
        self.assertNotIn("Review exceptions first", await overview())
        hp.joinwatch_auto_role_id.return_value = 5
        self.assertIn("Review exceptions first", await overview())

    async def test_voice_mute_requires_a_positive_duration_and_preserves_reason(self):
        ctx = self.context()
        for arguments in (str(FIRST), f"{FIRST} 0m", f"{FIRST} nonsense"):
            await self.invoke("voicemute", ctx, arguments)
            self.cog.sanctions.execute.assert_not_awaited()
            if arguments == str(FIRST):
                self.assertIn("?voicemute <member> <duration> [reason]", ctx.send.await_args.args[0])
        start = datetime.now(timezone.utc).timestamp()
        await self.invoke("voicemute", ctx, f"<@{FIRST}> 30m loud audio")
        request = self.last_sanction()
        self.assertEqual(request["action"], "voicemute")
        self.assertEqual(request["target"].id, FIRST)
        self.assertEqual(request["reason"], "loud audio")
        self.assertAlmostEqual(request["expires_at"], start + 1800, delta=2)
        self.assertEqual(ctx.send.await_args.args, ("User muted in voice",))
        self.assertFalse(ctx.send.await_args.kwargs["allowed_mentions"].everyone)
        await self.invoke("voiceunmute", ctx, f"{FIRST} fixed")
        self.assertEqual(self.last_sanction()["action"], "voiceunmute")
        self.assertEqual(ctx.send.await_args.args, ("User unmuted in voice",))

    async def test_voiceban_has_its_own_replies_and_voiceunban_always_has_one_fixed_reply(self):
        staff = self.context(private=True)
        await self.invoke("nhmod_ban_replies_add", staff, "Server ban")
        await self.invoke("voiceban", staff, f"{FIRST} private reason")
        self.assertEqual(staff.send.await_args.args, ("User banned from voice",))
        self.assertEqual(self.last_sanction()["reason"], "private reason")
        self.assertEqual(self.last_sanction()["action"], "voiceban")
        self.assertEqual(self.last_sanction()["request_id"], f"command:100:{FIRST}")
        choices = ["Quiet @everyone", "Another"]
        for text in choices:
            await self.invoke("nhmod_mute_voicereplies_add", staff, text)
        self.cog.config = self.settings().namespace("NHModeration", guild_defaults=self.removal.SETTING_DEFAULTS)
        await self.invoke("nhmod_mute_voicereplies", staff)
        fields = staff.send.await_args.kwargs["embed"].fields
        self.assertEqual([f.value for f in fields[:-1]], choices)
        self.assertIn("?nhmod mute voicereplies remove <number>", fields[-1].value)
        for private in (True, False):
            ctx = self.context(private=private)
            with patch.object(self.removal.random, "choice", return_value=choices[0]) as choose:
                await self.invoke("voiceban", ctx, str(FIRST))
                self.assertEqual(ctx.send.await_count, 1)
                self.assertEqual(ctx.send.await_args.args, (choices[0],))
                self.assertFalse(ctx.send.await_args.kwargs["allowed_mentions"].everyone)
                self.assertTrue(ctx.send.await_args.kwargs["suppress_embeds"])
                ctx.send.reset_mock()
                await self.invoke("voiceunban", ctx, str(FIRST))
                self.assertEqual(self.last_sanction()["action"], "voiceunban")
                self.assertEqual(ctx.send.await_count, 1)
                self.assertEqual(ctx.send.await_args.args, ("User unbanned from voice",))
                choose.assert_called_once_with(choices)
        for _ in choices:
            await self.invoke("nhmod_mute_voicereplies_remove", staff, "1")
        await self.invoke("voiceban", staff, str(FIRST))
        self.assertEqual(staff.send.await_args.args, ("User banned from voice",))
        await self.invoke("ban", staff, str(FIRST))
        self.assertEqual(staff.send.await_args.args, ("Server ban",))

    async def test_voice_partial_results_replace_success_in_public_and_private(self):
        for name in ("voiceban", "voicemute", "voiceunmute"):
            notice = self.module.mute_commands.text(f"partial.{name}")
            self.cog.sanctions.execute.side_effect = self.module.VoiceActionIncomplete(notice)
            for private in (True, False):
                ctx = self.context(private=private)
                await self.invoke(name, ctx, f"{FIRST} 1h bad alt")
                ctx.send.assert_awaited_once()
                self.assertEqual(ctx.send.await_args.args, (notice,))
                self.assertFalse(ctx.send.await_args.kwargs["allowed_mentions"].everyone)
                if name == "voiceban":
                    self.assertIsNone(self.last_sanction()["expires_at"])
                    self.assertEqual(self.last_sanction()["reason"], "1h bad alt")

    async def test_voice_reply_settings_and_failures_stay_private(self):
        staff, public = self.context(private=True), self.context()
        await self.invoke("nhmod_mute_voicereplies_add", public, "Public edit")
        self.assertIn("channel hidden", public.send.await_args.args[0])
        await self.invoke("nhmod_mute_voicereplies_add", staff, "Success")
        for name, args in (("nhmod_mute_voicereplies", ""), ("nhmod_mute_voicereplies_remove", "1")):
            await self.invoke(name, public, args)
            self.assertIn("channel hidden", public.send.await_args.args[0])
        await self.invoke("nhmod_mute_voicereplies_add", staff, "Success")
        await self.invoke("nhmod_mute_voicereplies_remove", staff, "2")
        self.assertIn("?nhmod mute voicereplies", staff.send.await_args.args[0])
        self.assertEqual(await self.cog.config.guild(staff.guild).voiceban_replies(), ["Success"])
        self.assertEqual(await self.cog.config.guild(staff.guild).ban_replies(), [])
        self.assertEqual(await self.cog.config.guild_from_id(99).voiceban_replies(), [])
        for action, usage in (("add", "<text>"), ("remove", "<number>")):
            await self.invoke("nhmod_mute_voicereplies_" + action, staff)
            self.assertIn(f"?nhmod mute voicereplies {action} {usage}", staff.send.await_args.args[0])
        self.cog.sanctions.execute.side_effect = self.module.commands.UserFeedbackCheckFailure("Private failure")
        for command in ("voiceban", "voiceunban", "voiceunmute", "voicemute"):
            for ctx in (staff, public):
                ctx.send.reset_mock()
                await self.invoke(command, ctx, f"{FIRST} 5m" if command == "voicemute" else str(FIRST))
                self.assertEqual(ctx.send.await_count, 1)
                self.assertNotIn("Success", ctx.send.await_args.args[0])
                self.assertNotIn("User unbanned", ctx.send.await_args.args[0])
            self.assertEqual(staff.send.await_args.args, ("Private failure",))
            self.assertNotIn("Private failure", public.send.await_args.args[0])

    async def test_invalid_commands_show_active_prefixed_usage_before_target_lookup(self):
        for command, args, suffix in (
            ("masswarn", "", "<users...> [points] [reason]"),
            ("case", "", "<case_id> [user]"),
            ("unwarn", "", "<case_id> <user|all> [reason]"),
            ("voicemute", "", "<member> <duration> [reason]"),
            ("voiceunmute", "", "<member> [reason]"),
            ("warnflags", "", "<message_link> [reason]"),
            ("ban", "", "<user> [days] [reason]"),
            ("ban", f"{FIRST} -1", "<user> [days] [reason]"),
            ("ban", f"{FIRST} 8", "<user> [days] [reason]"),
            ("massban", f"{FIRST} <@invalid>", "<users...> [days] [reason]"),
            ("tempban", f"{FIRST}", "<member> <duration> [days] [reason]"),
            ("tempban", f"{FIRST} 7", "<member> <duration> [days] [reason]"),
            ("tempban", f"{FIRST} 7zz 0", "<member> <duration> [days] [reason]"),
            ("tempban", f"{FIRST} 0d", "<member> <duration> [days] [reason]"),
        ):
            with self.subTest(command=command, args=args):
                ctx = self.context()
                await self.invoke(command, ctx, args)
                reply = ctx.send.await_args.args[0]
                self.assertIn(f"?{command} {suffix}", reply)
                if command == "warnflags":
                    self.assertIn("reply", reply.lower())
                ctx.guild.get_member.assert_not_called()
                ctx.guild.fetch_member.assert_not_awaited()
        self.cog.sanctions.execute.assert_not_awaited()

    async def test_tempban_applies_default_and_explicit_cleanup_days(self):
        ctx = self.context()
        now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
        await self.cog.config.guild(ctx.guild).set_raw("ban_days", value=4)
        for arguments, days, reason, seconds in (
            ("7d", 4, None, 604800), ("7d 0", 0, None, 604800), ("7d 3 spam", 3, "spam", 604800),
            ("2d3h spam", 4, "spam", 183600),
        ):
            with self.subTest(arguments=arguments), patch.object(self.removal, "datetime") as clock:
                clock.now.return_value = now
                await self.invoke("tempban", ctx, f"{FIRST} {arguments}")
                call = self.last_sanction()
                self.assertEqual((call["action"], call["days"], call["reason"]), ("tempban", days, reason))
                self.assertEqual(call["expires_at"], now.timestamp() + seconds)

    async def group_context(self, *, private=True, author_id=30):
        ctx = self.context(private=private, author_id=author_id)
        ctx.message.created_at = datetime.now(timezone.utc)
        ctx.author.top_role = 8
        members = {uid: SimpleNamespace(id=uid, top_role=1) for uid in (FIRST, SECOND, THIRD)}
        members[ctx.author.id] = ctx.author
        ctx.guild.get_member = members.get
        ctx.guild.owner_id = 100
        ctx.guild.me = SimpleNamespace(
            id=99, top_role=10, guild_permissions=SimpleNamespace(ban_members=True, view_audit_log=True),
        )
        ctx.guild.ban = AsyncMock()
        ctx.guild.fetch_ban = AsyncMock()
        ctx.guild.unban = AsyncMock()
        ctx.bot.get_user = lambda user_id: None
        ctx.bot.get_cog = lambda name: self.cog
        self.cog.bot = ctx.bot
        self.cog.cases_active = True
        self.cog.transparency_channel_id = AsyncMock(return_value=51)
        self.cog.case_publications = self.module.CasePublications(self.cog)
        self.cog.history = self.module.NHModerationHistory(self.path.parent / "moderation.sqlite")
        snapshot = import_module("NHCogs.nhmoderation.case_import").RedSnapshot
        self.cog.history._store.import_red_cases(snapshot(
            guild_id=10, bot_id=99, digest="first", imported_at=self.cog.history.utc_now(),
            cases={}, log_settings={"mod_log": 51, "latest_case_number": 9534},
            warnings={}, mutes={}, mod={},
        ))
        self.cog.history.database.open()
        self.addCleanup(self.cog.history.database.close)
        await self.cog.history.initialize()
        self.cog.sanctions = self.module.Sanctions(self.cog)
        return ctx

    def unprivileged_context(self):
        ctx = self.context(author_id=FIRST)
        self.module.commands.Cog.__init__(self.cog)
        self.cog.requires.ready_event.set()
        ctx.cog = self.cog
        ctx.bot.can_run = AsyncMock(return_value=True)
        ctx.bot.is_owner = ctx.bot.is_admin = ctx.bot.is_mod = AsyncMock(return_value=False)
        ctx.bot.verify_permissions_hooks = AsyncMock(return_value=None)
        ctx.bot.cog_disabled_in_guild = AsyncMock(return_value=False)
        ctx.bot.dispatch = Mock()
        ctx.author.voice = ctx.channel.category = None
        ctx.author.roles = []
        ctx.guild.owner_id = THIRD
        ctx.permissions = self.module.discord.Permissions.none()
        ctx.bot_permissions = self.module.discord.Permissions.all()
        return ctx

    async def invoke_denied(self, ctx, name, arguments):
        command = getattr(self.cog, name).copy()
        command.cog = self.cog
        command.requires.ready_event.set()
        ctx.permission_state = import_module("redbot.core.commands.requires").PermState.NORMAL
        ctx.view = self.view(f"?{name} {arguments}")
        ctx.view.get_word()
        position = ctx.view.index
        ctx.send.reset_mock()
        with self.assertRaises(self.module.commands.CheckFailure) as denied:
            await command.invoke(ctx)
        await command.dispatch_error(ctx, denied.exception)
        self.assertEqual(ctx.view.index, position)
        ctx.guild.get_member.assert_not_called()
        ctx.guild.fetch_member.assert_not_awaited()
        self.cog.sanctions.execute.assert_not_awaited()

    async def test_denied_commands_reply_about_the_attempt_without_resolving_targets(self):
        ctx = self.unprivileged_context()
        for name, pool in (
            ("ban", "ban"), ("tempban", "ban"), ("massban", "ban"), ("kick", "kick"),
            ("warn", "warning"), ("masswarn", "warning"), ("mute", "smute"),
            ("voicemute", "voicemute"), ("voiceban", "voiceban"),
        ):
            for kind in ("self_target", "denied_target"):
                with self.subTest(command=name, kind=kind):
                    ctx.author.id += 1
                    target = f"<@!{ctx.author.id}>" if kind == "self_target" else str(FIRST)
                    await self.invoke_denied(ctx, name, f"{target} 1h private note")
                    ctx.send.assert_awaited_once()
                    replies = self.removal.message_variants(f"nhmoderation.cases.{kind}.{pool}")
                    self.assertIn(ctx.send.await_args.args[0], replies)
                    self.assertFalse(ctx.send.await_args.kwargs["allowed_mentions"].users)

    async def test_denial_jokes_share_a_cooldown_and_respect_other_failures(self):
        ctx = self.unprivileged_context()
        ctx.bot.can_run.return_value = False
        await self.invoke_denied(ctx, "ban", str(FIRST))
        ctx.send.assert_not_awaited()
        ctx.bot.can_run.return_value = True
        denied = self.module.catalog_text("shared.command_feedback.denied")
        for name, args in (("ban", ""), ("kick", "nonsense"), ("unban", str(SECOND))):
            await self.invoke_denied(ctx, name, args)
            self.assertEqual(ctx.send.await_args.args, (denied,))
        await self.invoke_denied(ctx, "masswarn", f"{FIRST} <@{SECOND}>")
        replies = self.removal.message_variants("nhmoderation.cases.denied_target.warning")
        self.assertIn(ctx.send.await_args.args[0], replies)
        await self.invoke_denied(ctx, "mute", str(FIRST))
        ctx.send.assert_not_awaited()
        ctx.author.id = SECOND
        await self.invoke_denied(ctx, "mute", f"{SECOND} {SECOND} 1h")
        self.assertIn(ctx.send.await_args.args[0], self.removal.message_variants("nhmoderation.cases.self_target.smute"))

    async def test_public_self_target_replies(self):
        await self.check_self_target_replies(private=False)

    async def test_private_self_target_replies(self):
        await self.check_self_target_replies(private=True)

    async def check_self_target_replies(self, *, private):
        ctx = await self.group_context(private=private, author_id=FIRST)
        ctx.guild.kick = AsyncMock()
        for name, action, suffix in (
            ("ban", "ban", ""), ("tempban", "ban", " 1h"), ("massban", "ban", f" <@{FIRST}>"),
            ("kick", "kick", ""), ("warn", "warning", ""), ("masswarn", "warning", f" {FIRST}"),
            ("mute", "smute", f" {FIRST} 1h"), ("voicemute", "voicemute", " 1h"),
            ("voiceban", "voiceban", ""),
        ):
            with self.subTest(private=private, command=name):
                ctx.message.id += 1
                ctx.send.reset_mock()
                await self.invoke(name, ctx, f"{FIRST}{suffix} private reason")
                ctx.send.assert_awaited_once()
                replies = self.removal.message_variants(f"nhmoderation.cases.self_target.{action}")
                self.assertIn(ctx.send.await_args.args[0], replies)
                self.assertFalse(ctx.send.await_args.kwargs["allowed_mentions"].users)
        self.assertEqual(await self.cog.history.member_cases(10, FIRST, None), [])
        ctx.guild.ban.assert_not_awaited()
        ctx.guild.kick.assert_not_awaited()

    async def peer_context(self):
        ctx = await self.group_context(private=False, author_id=FIRST)
        ctx.bot.is_owner.return_value = True
        ctx.guild.get_member(SECOND).top_role = ctx.author.top_role
        return ctx

    def button_click(self, ctx, user):
        return SimpleNamespace(
            user=user, guild_id=ctx.guild.id, channel_id=ctx.channel.id,
            response=SimpleNamespace(send_message=AsyncMock(), edit_message=AsyncMock()),
        )

    async def test_only_invoking_bot_owner_can_confirm_a_peer_ban_once(self):
        ctx = await self.peer_context()

        async def respond(content, **kwargs):
            if "view" not in kwargs:
                return
            view = kwargs["view"]
            self.assertIn("?ban", content)
            self.assertIn(f"<@{SECOND}>", content)
            self.assertNotIn("private reason", content)
            self.assertFalse(kwargs["allowed_mentions"].users)
            self.assertEqual([button.label for button in view.children], ["Confirm", "Cancel"])
            ctx.guild.ban.assert_not_awaited()
            self.assertEqual(await self.cog.history.member_cases(10, SECOND, None), [])
            stranger = self.button_click(ctx, ctx.guild.get_member(THIRD))
            self.assertFalse(await view.interaction_check(stranger))
            self.assertTrue(stranger.response.send_message.await_args.kwargs["ephemeral"])
            click = self.button_click(ctx, ctx.author)
            self.assertTrue(await view.interaction_check(click))
            self.assertFalse(await view.interaction_check(self.button_click(ctx, ctx.author)))
            await view.children[0].callback(click)
            self.assertIsNone(click.response.edit_message.await_args.kwargs["view"])

        ctx.send.side_effect = respond
        await self.invoke("ban", ctx, f"<@{SECOND}> 0 private reason")
        self.assertEqual(ctx.send.await_count, 2)
        ctx.guild.ban.assert_awaited_once()
        self.assertEqual(ctx.guild.ban.await_args.args[0].id, SECOND)
        self.assertEqual(len(await self.cog.history.member_cases(10, SECOND, None)), 1)

    async def test_cancelling_a_peer_prompt_stops_the_whole_group_before_enforcement(self):
        ctx = await self.peer_context()

        async def cancel(content, *, view, **kwargs):
            ctx.guild.ban.assert_not_awaited()
            click = self.button_click(ctx, ctx.author)
            self.assertTrue(await view.interaction_check(click))
            await view.children[1].callback(click)

        ctx.send.side_effect = cancel
        for name in ("massban", "masswarn"):
            ctx.message.id += 1
            await self.invoke(name, ctx, f"{THIRD} {SECOND}")
        self.assertEqual(ctx.send.await_count, 2)
        ctx.guild.ban.assert_not_awaited()
        self.assertEqual(await self.cog.history.pending_publications(), [])

    async def test_peer_case_changes_require_confirmation_without_disclosing_the_target(self):
        ctx = await self.peer_context()
        ctx.channel.permissions_for = lambda member: SimpleNamespace(
            view_channel=member is ctx.author, manage_messages=member is ctx.author,
        )
        accept = True
        prompts = []

        async def answer(content, **kwargs):
            if "view" not in kwargs:
                return
            view = kwargs["view"]
            prompts.append(content)
            click = self.button_click(ctx, ctx.author)
            self.assertTrue(await view.interaction_check(click))
            await view.children[0 if accept else 1].callback(click)

        ctx.send.side_effect = answer
        for issue, args, change, update in (
            ("warn", str(SECOND), "unwarn", ""),
            ("masswarn", f"{SECOND} {THIRD}", "unwarn", " all"),
            ("tempban", f"{SECOND} 1h", "duration", " +1h"),
        ):
            ctx.message.id += 1
            await self.invoke(issue, ctx, args)
            number = (await self.cog.history.member_cases(10, SECOND, None))[0]["case_number"]
            case = await self.cog.history.case_detail(10, number)
            for accept in (False, True):
                ctx.message.id += 1
                prompts.clear()
                await self.invoke(change, ctx, f"{number}{update}")
                self.assertEqual(len(prompts), 1)
                self.assertIn(f"#{number}", prompts[0])
                self.assertNotIn(str(SECOND), prompts[0])
                current = await self.cog.history.case_detail(10, number)
                self.assertEqual(current["revision"] != case["revision"], accept)

    async def test_peer_timeout_or_lost_authority_cannot_ban(self):
        ctx = await self.peer_context()
        with patch.object(self.removal.PeerConfirmation, "wait", return_value=True):
            await self.invoke("ban", ctx, str(SECOND))
        ctx.send.return_value.edit.assert_awaited_once_with(content=self.module.case_text("expired"), view=None)
        ctx.guild.ban.assert_not_awaited()

        async def confirm(content, **kwargs):
            if "view" in kwargs:
                ctx.bot.is_owner.return_value = False
                await kwargs["view"].children[0].callback(self.button_click(ctx, ctx.author))

        ctx.message.id += 1
        ctx.send.side_effect = confirm
        await self.invoke("ban", ctx, str(SECOND))
        ctx.guild.ban.assert_not_awaited()
        self.assertEqual(await self.cog.history.member_cases(10, SECOND, None), [])

    async def test_higher_target_is_blocked_even_if_promoted_during_confirmation(self):
        ctx = await self.peer_context()

        async def promote(content, **kwargs):
            if "view" in kwargs:
                ctx.guild.get_member(SECOND).top_role += 1
                await kwargs["view"].children[0].callback(self.button_click(ctx, ctx.author))

        ctx.send.side_effect = promote
        await self.invoke("ban", ctx, str(SECOND))
        self.assertEqual(ctx.send.await_args.args, (self.module.case_text("hierarchy"),))
        ctx.send.reset_mock()
        ctx.message.id += 1
        await self.invoke("ban", ctx, str(SECOND))
        ctx.send.assert_awaited_once()
        self.assertEqual(ctx.send.await_args.args, (self.module.case_text("hierarchy"),))
        ctx.guild.ban.assert_not_awaited()

    async def test_lifts_and_invalid_arguments_keep_their_normal_replies(self):
        ctx = await self.group_context(author_id=FIRST)
        with patch.object(self.removal.random, "choice") as choose:
            for name in ("unban", "unmute", "voiceunmute", "voiceunban"):
                with self.subTest(command=name):
                    ctx.message.id += 1
                    ctx.send.reset_mock()
                    await self.invoke(name, ctx, str(FIRST))
                    self.assertIn(self.module.case_text("protected"), ctx.send.await_args.args[0])
            await self.invoke("tempban", ctx, f"{FIRST} invalid")
            self.assertIn("?tempban", ctx.send.await_args.args[0])
            choose.assert_not_called()

    async def test_mixed_groups_skip_the_moderator_and_keep_the_summary(self):
        ctx = await self.group_context(private=False, author_id=FIRST)
        for name, key in (("masswarn", "nhmoderation.cases.group_result"), ("massban", "removal.massban_result")):
            with self.subTest(command=name):
                ctx.message.id += 1
                ctx.send.reset_mock()
                await self.invoke(name, ctx, f"{FIRST} {SECOND} private reason")
                ctx.send.assert_awaited_once()
                self.assertEqual(ctx.send.await_args.args, (self.module.users_message(key, 1, 2),))
        self.assertEqual(await self.cog.history.member_cases(10, FIRST, None), [])
        self.assertEqual(len(await self.cog.history.member_cases(10, SECOND, None)), 2)

    async def test_group_warning_commands_render_history_and_linked_unwarns(self):
        ctx = await self.group_context()
        await self.invoke("masswarn", ctx, f"{FIRST} <@{SECOND}> {THIRD} {FIRST} 2 False report")
        self.assertIn("Case #9535", ctx.send.await_args.args[0])
        ledger = self.cog.history.ledger
        original, = await self.cog.history.pending_publications()
        self.assertTrue(ledger.claim_post(original, "receipt"))
        await self.cog.case_publications.receipt(10, 51, "receipt", 101)
        ctx.message.id += 1
        await self.invoke("unwarn", ctx, "9535")
        self.assertIn("?unwarn 9535 <user|all>", ctx.send.await_args.args[0])
        self.assertEqual(len(ledger.active(10, "warning")), 3)
        await self.invoke("unwarn", ctx, f"9535 <@{FIRST}> Approved")
        await self.invoke("read", ctx, str(FIRST))
        self.assertIn("Lifted", ctx.send.await_args.args[0])
        await self.invoke("read", ctx, str(SECOND))
        self.assertIn("Active", ctx.send.await_args.args[0])
        await self.invoke("case", ctx, "9535")
        embed = ctx.send.await_args.kwargs["embed"]
        self.assertIn("Group Warning", embed.title)
        self.assertEqual([f.name for f in embed.fields[:2]], ["Active (2)", "Lifted (1)"])
        await self.invoke("case", ctx, f"9535 {SECOND}")
        individual = str(ctx.send.await_args.kwargs["embed"].to_dict())
        self.assertIn(str(SECOND), individual)
        self.assertNotIn(str(FIRST), individual)
        self.assertNotIn("Approved", individual)
        ctx.message.id += 1
        await self.invoke("unwarn", ctx, "9535 all Resolved")
        detail = await self.cog.history.case_detail(10, 9535)
        posts = [self.module.case_messages.transparency_payload(ctx.bot, ctx.guild, detail, row)["embed"]
                 for row in detail["publications"]]
        self.assertEqual([e.title.split(" | ")[0] for e in posts], ["Case #9535"] * 3)
        self.assertEqual(posts[0].fields[0].name, "Members (3)")
        self.assertIn(str(FIRST), posts[1].author.name)
        self.assertNotIn(str(FIRST), posts[2].fields[0].value)
        self.assertEqual(posts[2].fields[0].name, "Members (2)")
        self.assertEqual([e.url for e in posts[1:]], ["https://discord.com/channels/10/51/101"] * 2)

    async def test_ban_deadlines_require_bot_permissions_but_cancelling_expiry_does_not(self):
        ctx = await self.group_context()
        permissions = ctx.guild.me.guild_permissions
        denied = "I need Ban Members and View Audit Log to set a ban deadline"
        permissions.view_audit_log = False
        await self.invoke("tempban", ctx, f"{FIRST} 1d")
        self.assertEqual(ctx.send.await_args.args, (denied,))
        ctx.guild.ban.assert_not_awaited()
        self.assertIsNone(self.cog.history.ledger.operation(10, f"command:100:{FIRST}"))
        ctx.message.id += 1
        await self.invoke("ban", ctx, str(FIRST))
        ctx.guild.ban.assert_awaited_once()
        for ban_members, audit in ((True, False), (False, True)):
            permissions.ban_members, permissions.view_audit_log = ban_members, audit
            ctx.message.id += 1
            await self.invoke("duration", ctx, "9535 +1d")
            self.assertEqual(ctx.send.await_args.args, (denied,))
            self.assertIsNone((await self.cog.history.case_detail(10, 9535))["expires_at"])
        permissions.ban_members = True
        ctx.message.id += 1
        await self.invoke("duration", ctx, "9535 +1d")
        deadline = (await self.cog.history.case_detail(10, 9535))["expires_at"]
        self.assertIsNotNone(deadline)
        permissions.view_audit_log = False
        ctx.message.id += 1
        await self.invoke("duration", ctx, "9535 +2d")
        self.assertEqual(ctx.send.await_args.args, (denied,))
        self.assertEqual((await self.cog.history.case_detail(10, 9535))["expires_at"], deadline)
        ctx.message.id += 1
        await self.invoke("duration", ctx, "9535 permanent")
        self.assertIsNone((await self.cog.history.case_detail(10, 9535))["expires_at"])

    async def test_massban_counts_conversions_outside_the_group_and_replays_the_same_result(self):
        ctx = await self.group_context()
        await self.invoke("tempban", ctx, f"{FIRST} 1d")
        ctx.guild.me.guild_permissions.view_audit_log = False
        ctx.channel.permissions_for = lambda _: SimpleNamespace(view_channel=True, manage_messages=True)
        ctx.message.id += 1
        ctx.guild.ban.reset_mock()
        ctx.guild.ban.side_effect = [None, self.unknown_member(), self.unknown_member()]
        for _ in range(2):
            ctx.send.reset_mock()
            await self.invoke("massban", ctx, f"{FIRST} {SECOND} <@{FIRST}> {THIRD} Raid")
            ctx.send.assert_awaited_once()
            self.assertEqual(ctx.send.await_args.args, ("New bans 1 · Made permanent 1 · Failed 1",))
            self.assertFalse(ctx.send.await_args.kwargs["allowed_mentions"].users)
            original = await self.cog.history.case_detail(10, 9535)
            self.assertIsNone(original["expires_at"])
            self.assertEqual([e["event_type"] for e in original["events"]], ["tempban", "duration"])
            group = await self.cog.history.case_detail(10, 9536)
            self.assertEqual([m["target_id"] for m in group["members"]], [SECOND])
        self.assertEqual([call.args[0].id for call in ctx.guild.ban.await_args_list], [SECOND, THIRD, THIRD])

    async def test_massban_only_converts_existing_ban_without_creating_a_group(self):
        ctx = await self.group_context()
        await self.invoke("tempban", ctx, f"{FIRST} 1d")
        ctx.message.id += 1
        await self.invoke("massban", ctx, str(FIRST))
        self.assertEqual(ctx.send.await_args.args, ("New bans 0 · Made permanent 1 · Failed 0",))
        ctx.guild.ban.assert_awaited_once()
        self.assertIsNone(await self.cog.history.case_detail(10, 9536))

    async def test_massban_groups_only_successful_bans_and_keeps_failures_private(self):
        ctx = await self.group_context()
        ctx.guild.get_member = {FIRST: ctx.guild.get_member(FIRST), ctx.author.id: ctx.author}.get
        ctx.guild.fetch_member.side_effect = self.unknown_member()

        async def ban(target, **kwargs):
            if target.id == SECOND:
                post, = await self.cog.history.pending_publications()
                self.assertIsNone(await self.cog.case_publications._current_case(ctx.guild, post))
                raise self.unknown_member()

        ctx.guild.ban.side_effect = ban
        await self.invoke("massban", ctx, f"{FIRST} <@!{FIRST}> {SECOND} <@{THIRD}> 1 Raid")
        attempts = ctx.guild.ban.await_args_list
        self.assertEqual([call.args[0].id for call in attempts], [FIRST, SECOND, THIRD])
        for call in attempts:
            self.assertEqual(call.kwargs, {"reason": "Raid", "delete_message_seconds": 86400})
        summary, failure = ctx.send.await_args_list
        self.assertEqual(summary.args, ("Banned 2 · Failed 1",))
        self.assertFalse(summary.kwargs["allowed_mentions"].users)
        self.assertIn(f"`{SECOND}`", failure.args[0])
        detail = await self.cog.history.case_detail(10, 9535)
        self.assertEqual([m["target_id"] for m in detail["members"]], [FIRST, THIRD])
        post, = await self.cog.history.pending_publications()
        self.assertIsNotNone(await self.cog.case_publications._current_case(ctx.guild, post))
        self.assertFalse(await self.cog.history.member_cases(10, SECOND, "ban"))

        ctx.message.id += 1
        await self.invoke("unban", ctx, f"{FIRST} Appeal")
        detail = await self.cog.history.case_detail(10, 9535)
        self.assertEqual([p["kind"] for p in detail["publications"]], ["original", "unban"])
        self.assertEqual(detail["status"], "active")

        ctx.message.id += 1
        ctx.send.reset_mock()
        ctx.channel.permissions_for = lambda _: SimpleNamespace(view_channel=True, manage_messages=True)
        ctx.guild.ban.side_effect = [None, self.unknown_member()]
        await self.invoke("massban", ctx, f"{FIRST} {SECOND} 0 Raid")
        ctx.send.assert_awaited_once()
        self.assertEqual(ctx.send.await_args.args, ("Banned 1 · Failed 1",))
        self.assertFalse(ctx.send.await_args.kwargs["allowed_mentions"].users)

    async def test_group_unwarn_checks_setup_and_case_before_parsing_target(self):
        ctx = await self.group_context()
        await self.invoke("massban", ctx, f"{FIRST} {SECOND} Raid")
        for args in ("9535", "9535 Appeal"):
            await self.invoke("unwarn", ctx, args)
            self.assertEqual(ctx.send.await_args.args[0], self.module.case_text("not_warning"))
        self.cog.cases_active = False
        with patch.object(self.cog.history, "case_detail") as lookup:
            await self.invoke("unwarn", ctx, "9535 all")
            lookup.assert_not_awaited()
        self.assertEqual(ctx.send.await_args.args[0], self.module.case_text("not_ready"))

    async def test_group_reason_waits_for_original_and_avoids_orphaned_updates(self):
        ctx = await self.group_context()
        await self.invoke("masswarn", ctx, f"{FIRST} {SECOND} Spam")
        await self.invoke("reason", ctx, "9535 Raid")
        self.assertIn("post update", ctx.send.await_args.args[0])
        original, correction = await self.cog.history.pending_publications()
        publisher = self.cog.case_publications
        self.assertIsNone(await publisher._current_case(ctx.guild, correction))
        await self.cog.history.finish_publication(original, "post_failed")
        self.assertEqual(await publisher._create(ctx.guild, correction), "missing")
        await self.invoke("reason", ctx, "9535 Updated")
        self.assertIn("no original post", ctx.send.await_args.args[0])

    async def test_failed_membership_lookup_cannot_be_used_as_nonmember_ban(self):
        ctx = self.context()
        ctx.guild.fetch_member.side_effect = self.unknown_member(code=10004)
        await self.invoke("ban", ctx, str(SECOND))
        self.cog.sanctions.execute.assert_not_awaited()
        self.assertIn("couldn't check", ctx.send.await_args.args[0])
        self.assertNotIn("Synthetic API response", ctx.send.await_args.args[0])

    async def test_flag_preview_lookup_uses_reply_priority_and_handles_rate_limits(self):
        ctx, _, link = self.flag_context(alert_channel=22)
        ctx.guild.fetch_member.side_effect = self.module.discord.RateLimited(1)
        gate = self.removal.for_bot(ctx.bot)
        with patch.object(self.module.reaction_review.FlaggedPost, "voters", return_value={SECOND}), \
                patch.object(gate, "run", wraps=gate.run) as scheduled:
            await self.invoke("warnflags", ctx, link)
        scheduled.assert_awaited_once_with(self.removal.Priority.REPLY, ctx.guild.fetch_member, SECOND)
        self.assertIn("couldn't check", ctx.send.await_args.args[0])

    async def test_cache_miss_resolves_current_member_at_enforcement_priority(self):
        ctx = self.context()
        member = SimpleNamespace(id=SECOND)
        ctx.guild.fetch_member.return_value = member
        gate = self.removal.for_bot(ctx.bot)
        with patch.object(gate, "run", wraps=gate.run) as scheduled:
            await self.invoke("ban", ctx, str(SECOND))
        scheduled.assert_awaited_once_with(self.removal.Priority.ENFORCEMENT, ctx.guild.fetch_member, SECOND)
        self.assertIs(self.last_sanction()["target"], member)

    async def test_kick_requires_current_member_and_unban_accepts_a_mention(self):
        ctx = self.context()
        ctx.guild.fetch_member.side_effect = self.unknown_member()
        await self.invoke("kick", ctx, f"{SECOND} reason")
        self.assertIn("no longer a member", ctx.send.await_args.args[0])
        self.cog.sanctions.execute.assert_not_awaited()
        await self.invoke("kick", ctx, f"{FIRST} 7 reasons")
        self.assertEqual((self.last_sanction()["action"], self.last_sanction()["reason"]), ("kick", "7 reasons"))
        ctx.guild.fetch_member.reset_mock()
        await self.invoke("unban", ctx, f"<@{SECOND}> appeal accepted")
        ctx.guild.fetch_member.assert_not_awaited()
        call = self.last_sanction()
        self.assertEqual((call["action"], call["target"].id, call["reason"]), ("unban", SECOND, "appeal accepted"))
        self.assertEqual(ctx.send.await_args.args, ("Ban lifted",))

    async def test_rejected_kick_reports_failure_once(self):
        ctx = self.context()
        self.cog.sanctions.execute.side_effect = self.module.commands.UserFeedbackCheckFailure("This member cannot be kicked")
        await self.invoke("kick", ctx, str(FIRST))
        ctx.send.assert_awaited_once()
        self.assertEqual(ctx.send.await_args.args, ("This member cannot be kicked",))

    async def test_private_settings_keep_independent_values_after_reopening_storage(self):
        ctx = self.context(private=True)
        self.assertEqual(
            [await self.removal.current_setting(self.cog, ctx.guild, key) for key in self.removal.SETTING_DEFAULTS],
            [0, [], [], None, True, True],
        )
        await self.invoke("nhmod_ban_days", ctx)
        self.assertIn("0 days (preserve messages)", ctx.send.await_args.args[0])
        self.assertIn("?nhmod ban days <days>", ctx.send.await_args.args[0])
        await self.invoke("nhmod_dm_enabled", ctx, "false")
        self.assertEqual(ctx.send.await_args.args, ("Sanction DMs: Disabled",))
        await self.invoke("nhmod_invite", ctx, "https://discord.gg/example")
        self.assertEqual(ctx.send.await_args.args, ("Return URL: <https://discord.gg/example>",))
        self.cog.config = self.settings().namespace("NHModeration", guild_defaults=self.removal.SETTING_DEFAULTS)
        await self.invoke("nhmod_dm_enabled", ctx)
        self.assertIn("Disabled", ctx.send.await_args.args[0])
        await self.invoke("nhmod_dm_showmoderator", ctx)
        self.assertIn("Enabled", ctx.send.await_args.args[0])
        await self.invoke("nhmod_invite", ctx)
        self.assertIn("https://discord.gg/example", ctx.send.await_args.args[0])
        await self.invoke("nhmod_invite", ctx, "clear trailing")
        self.assertEqual(await self.removal.current_setting(self.cog, ctx.guild, "invite_url"), "https://discord.gg/example")
        await self.invoke("nhmod_invite", ctx, "clear")
        self.assertEqual(ctx.send.await_args.args, ("Return URL: Not configured",))
        await self.invoke("nhmod_invite", ctx, "javascript:alert(1)")
        self.assertIn("Enter a valid HTTP or HTTPS URL", ctx.send.await_args.args[0])

    async def test_public_configuration_cannot_read_or_change_return_url(self):
        ctx = self.context()
        await self.invoke("nhmod_invite", ctx, "https://discord.gg/example")
        self.assertIn("channel hidden", ctx.send.await_args.args[0])
        self.assertIsNone(await self.removal.current_setting(self.cog, ctx.guild, "invite_url"))

    async def test_group_overviews_show_current_settings_and_separate_read_write_forms(self):
        ctx = self.context(private=True)
        await self.invoke("nhmod_ban_days", ctx, "1")
        await self.invoke("nhmod_ban", ctx)
        embed = ctx.send.await_args.kwargs["embed"]
        self.assertEqual(embed.fields[0].value, "1 day")
        self.assertEqual(embed.fields[1].value, "0")
        self.assertIn("`?nhmod ban replies`", embed.fields[2].value)
        self.assertIn("`?nhmod ban days`", embed.fields[2].value)
        self.assertIn("`?nhmod ban days <days>`", embed.fields[2].value)
        await self.invoke("nhmod_dm_showmoderator", ctx, "false")
        await self.invoke("nhmod_dm", ctx)
        embed = ctx.send.await_args.kwargs["embed"]
        self.assertEqual(embed.title, "Sanction DMs")
        self.assertEqual([field.value for field in embed.fields[:2]], ["Enabled", "Disabled"])
        self.assertIn("`?nhmod dm showmoderator`", embed.fields[2].value)
        self.assertIn("`?nhmod dm showmoderator <true|false>`", embed.fields[2].value)

    def test_only_manage_messages_is_required_from_the_caller(self):
        for attribute in (
            "kick", "ban", "tempban", "massban", "masswarn", "unwarn", "case", "unban", "nhmod_ban", "nhmod_ban_days",
            "nhmod_ban_replies", "nhmod_ban_replies_add", "nhmod_ban_replies_remove",
            "voicemute", "voiceunmute", "nhmod_mute_voicemuterole", "nhmod_mute_voicemutesync",
            "nhmod_mute_setup", "nhmod_shadowban", "nhmod_shadowban_sync", "nhmod_shadowban_exceptions",
            "nhmod_shadowban_exceptions_add", "nhmod_shadowban_exceptions_remove",
            "voiceban", "voiceunban", "nhmod_mute_voicereplies", "nhmod_mute_voicereplies_add", "nhmod_mute_voicereplies_remove",
            "nhmod_invite", "nhmod_dm", "nhmod_dm_enabled", "nhmod_dm_showmoderator",
        ):
            with self.subTest(attribute=attribute):
                command = getattr(self.cog, attribute)
                self.assertEqual(command.requires.user_perms, self.module.discord.Permissions(manage_messages=True))
