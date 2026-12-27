import asyncio
import io
import json
import unittest
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from aiohttp import ClientPayloadError

from NHCogs import approved_guilds


class ReportsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        try:
            self.discord = import_module("discord")
            import_module("redbot.core.bot")
            commands = import_module("redbot.core.commands")
        except ImportError:
            self.skipTest("Requires discord.py and Red")
        if not hasattr(commands, "Command") or not hasattr(self.discord.ui, "Modal"):
            self.skipTest("Requires discord.py UI")
        self.intake = import_module("NHCogs.nhmoderation.report_intake")
        self.store_module = import_module("NHCogs.nhmoderation.report_store")
        self.service = import_module("NHCogs.nhmoderation.reports")
        self.views = import_module("NHCogs.nhmoderation.report_views")
        self.menu = import_module("NHCogs.nhmisc.dm_menu")
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "moderation.sqlite"
        self.database = import_module("NHCogs.nhmoderation.store").ModerationStore(self.path)
        self.database._initialize_sync()
        self.store = self.store_module.ReportStore(self.database.database)
        self.now = 1800000000
        self.ids = iter(range(100, 1000))

    def test_open_limit_concurrent_restart_and_rolling_boundaries(self):
        guild, reporter, destination = 7, 42, 27

        async def submit_once():
            return await self.store.io(self.store.reserve, guild, reporter, destination, self.now)

        async def race():
            return await asyncio.gather(submit_once(), submit_once())

        first = asyncio.run(race())
        self.assertCountEqual([row.state for row in first], ["reserved", "pending"])
        self.assertEqual(first[0].number, 1)
        self.assertTrue(self.store.accept(guild, 1, self.now))
        restarted = self.store_module.ReportStore(
            self.store_module.SQLiteConnectionManager(self.path)
        )
        self.assertEqual(restarted.eligibility(guild, reporter, self.now).state, "open")
        self.assertIsNotNone(restarted.close((guild, 1), 21, self.now, outgoing="", note=""))
        self.assertEqual(
            restarted.eligibility(guild, reporter, self.now + 59).retry_at, self.now + 60
        )
        second = restarted.reserve(guild, reporter, destination, self.now + 60)
        self.assertEqual(second.number, 2)
        restarted.accept(guild, 2, self.now + 60)
        restarted.close((guild, 2), 21, self.now + 60, outgoing="", note="")
        self.assertEqual(
            restarted.eligibility(guild, reporter, self.now + 61).retry_at, self.now + 3600
        )
        for report_number, offset in ((3, 3600), (4, 3660)):
            next_report = restarted.reserve(guild, reporter, destination, self.now + offset)
            self.assertEqual(next_report.number, report_number)
            restarted.accept(guild, report_number, self.now + offset)
            restarted.close((guild, report_number), 21, self.now + offset, outgoing="", note="")
        self.assertEqual(
            restarted.eligibility(guild, reporter, self.now + 3661).retry_at, self.now + 86400
        )
        self.assertEqual(restarted.eligibility(guild, reporter, self.now + 86400).state, "ready")
        self.assertEqual(restarted.reserve(8, reporter, 29, self.now).number, 1)

    def test_blocks_are_private_persistent_and_apply_to_pending_intake(self):
        reservation = self.store.reserve(7, 42, 27, self.now)
        self.assertTrue(
            self.store.set_block(7, 42, 21, self.now, block=True, reason="private reason")
        )
        self.assertFalse(self.store.accept(7, reservation.number, self.now))
        self.store.abandon(7, reservation.number)
        restarted = self.store_module.ReportStore(
            self.store_module.SQLiteConnectionManager(self.path)
        )
        self.assertEqual(restarted.eligibility(7, 42, self.now).state, "blocked")
        self.assertEqual(restarted.eligibility(8, 42, self.now).state, "ready")
        self.assertEqual(restarted.blocked(7)[0]["reason"], "private reason")
        self.assertTrue(restarted.set_block(7, 42, 21, self.now, block=False))
        self.assertEqual(restarted.reserve(7, 42, 27, self.now).number, 1)
        restarted.accept(7, 1, self.now)
        restarted.set_block(7, 42, 21, self.now, block=True, reason="private reason")
        report = restarted.report(7, 1)
        self.assertTrue(
            restarted.add_reporter_messages(
                report,
                (self.intake.ReportPart("this is a reply", ()),),
                self.now,
            )
        )
        restarted.delete_guild(7)
        self.assertIsNone(restarted.report(7, 1))
        self.assertFalse(restarted.blocked(7))
        self.assertEqual(restarted.reserve(7, 42, 27, self.now).number, 1)

    async def asyncSetUp(self):
        self.bot_member = SimpleNamespace(id=5, bot=True)
        self.default_role = object()
        self.mod_role = object()
        self.reporter = MagicMock(spec=self.discord.Member, id=42, bot=False)
        self.reporter.display_name = "Mira"
        self.staff = SimpleNamespace(id=21, display_name="A Moderator", bot=False)
        self.other_staff = SimpleNamespace(id=31, display_name="Second Moderator", bot=False)
        self.members = {
            person.id: person
            for person in (self.reporter, self.staff, self.other_staff, self.bot_member)
        }
        for member in self.members.values():
            member.timed_out_until = None
        self.dm_posts = []
        self.staff_posts = []
        self.destination_posts = []
        self.received = []
        self.saved_summary = None
        self.public = False
        self.mixed_audience = False

        def dm_posts(content=None, **kwargs):
            message = SimpleNamespace(
                id=next(self.ids),
                edit=AsyncMock(),
                content=content,
                **kwargs,
            )
            self.dm_posts.append(message)
            return message

        self.dm = SimpleNamespace(id=90, send=AsyncMock(side_effect=dm_posts))
        self.reporter.dm_channel = self.dm
        self.thread = MagicMock(spec=self.discord.Thread)
        self.thread.id = 291
        self.thread.parent_id = 27
        self.thread.archived = self.thread.locked = False
        self.thread.edit = AsyncMock(return_value=self.thread)
        self.thread.delete = AsyncMock()

        async def mirror(**kwargs):
            files = [file.fp.read() for file in kwargs.get("files", ())]
            message = SimpleNamespace(
                id=next(self.ids),
                author=self.bot_member,
                embeds=kwargs["embeds"],
                files=files,
            )
            self.thread.last_message_id = message.id
            self.staff_posts.append(message)
            return message

        self.thread.send = AsyncMock(side_effect=mirror)
        self.channel = MagicMock(spec=self.discord.TextChannel)
        self.channel.id = 27
        self.channel.overwrites = {}
        self.channel.permissions_for = self.permissions_for
        self.channel.name = "report-review"
        self.channel.get_partial_message = Mock(side_effect=lambda _: self.saved_summary)

        async def summary(**kwargs):
            message = SimpleNamespace(id=next(self.ids), **kwargs)
            message.edit = AsyncMock()
            message.delete = AsyncMock()
            message.create_thread = AsyncMock(return_value=self.thread)
            self.saved_summary = message
            self.destination_posts.append(message)
            return message

        self.channel.send = AsyncMock(side_effect=summary)
        self.setup_guild()

    def setup_guild(self):
        self.guild = SimpleNamespace(
            id=7,
            name="Test Guild",
            unavailable=False,
            me=self.bot_member,
            roles=[self.default_role, self.mod_role],
            default_role=self.default_role,
            members=list(self.members.values()),
            get_member=self.members.get,
            get_channel={self.channel.id: self.channel}.get,
            get_thread={self.thread.id: self.thread}.get,
        )
        self.channel.guild = self.guild
        self.reporter.mutual_guilds = [self.guild]
        self.setting = AsyncMock(return_value=self.channel.id)
        self.bot = SimpleNamespace(
            get_guild={self.guild.id: self.guild}.get,
            get_user=self.members.get,
            user=self.bot_member,
            get_context=AsyncMock(return_value=SimpleNamespace(valid=False)),
            add_view=Mock(),
            wait_until_ready=AsyncMock(),
        )
        cog = SimpleNamespace(
            bot=self.bot,
            config=SimpleNamespace(guild=lambda _: SimpleNamespace(report_channel_id=self.setting)),
        )
        self.reports = self.service.Reports(cog, self.store.database)
        self.reports._running = True
        self.dm_router = object()
        self.bot.get_cog = lambda name: (
            SimpleNamespace(reports=self.reports)
            if name == "NHModeration"
            else self.dm_router
            if name == "NHMisc"
            else None
        )
        self.addAsyncCleanup(self.reports.stop)

    def permissions_for(self, subject):
        may_moderate = subject in (self.mod_role, self.staff, self.other_staff, self.bot_member)
        permissions = (
            self.discord.Permissions.all() if may_moderate else self.discord.Permissions.none()
        )
        permissions.view_channel = (
            permissions.view_channel
            or self.public
            or self.mixed_audience
            and (subject is self.reporter)
        )
        return permissions

    def interaction(self, who, channel, message):
        response = SimpleNamespace(
            defer=AsyncMock(),
            send_modal=AsyncMock(),
            send_message=AsyncMock(),
            edit_message=AsyncMock(),
        )
        response.is_done = lambda: bool(
            response.defer.await_count or response.send_message.await_count
        )
        return SimpleNamespace(
            id=next(self.ids),
            edit_original_response=AsyncMock(),
            delete_original_response=AsyncMock(),
            user=who,
            channel=channel,
            channel_id=channel.id,
            message=message,
            client=self.bot,
            guild=self.guild if channel is self.channel else None,
            guild_id=self.guild.id if channel is self.channel else None,
            response=response,
            followup=SimpleNamespace(send=AsyncMock()),
        )

    def dm_message(self, body, attachments=(), reference=None):
        return SimpleNamespace(
            author=self.reporter,
            channel=self.dm,
            content=body,
            attachments=attachments,
            reference=reference,
        )

    def attachment(self, filename, data):
        return SimpleNamespace(
            filename=filename,
            size=len(data),
            url=f"https://cdn.discordapp.com/{filename}",
            read=AsyncMock(return_value=data),
        )

    async def click(self, view, key, interaction):
        button = next(item for item in view.children if item.label == self.views.report_text(key))
        await button.callback(interaction)

    async def publish_report(self, accounts=()):
        draft = self.intake.Session(42, self.dm, None, (self.guild,), guild_id=7)
        draft.accounts = accounts
        parts = (self.intake.ReportPart("a report", ()),)
        key, fields, accepted = await self.reports.submit(draft, parts)
        self.assertEqual((key, fields["number"], accepted), ("intake_received", 1, True))
        self.assertEqual(self.staff_posts[-1].embeds[0].description, "a report")
        self.staff_posts.clear()  # Track subsequent activity separately from the opening post
        return self.store.report(7, 1)

    def enable_cases(self):
        with self.store.database.transaction() as con:
            con.execute("INSERT INTO moderation_case_imports VALUES (7, 'test', 0, 'test')")
        sanctions = import_module("NHCogs.nhmoderation.sanctions")
        ledger = import_module("NHCogs.nhmoderation.case_ledger").CaseLedger(
            self.store.database, self.database._insert_observation
        )
        self.bot.cog_disabled_in_guild = AsyncMock(return_value=False)
        self.staff.top_role = 5
        self.bot_member.top_role = 10
        self.bot_member.guild_permissions = self.discord.Permissions.all()
        self.guild.owner_id = 900
        self.guild.ban = AsyncMock()
        cog = self.reports.cog
        cog.history = SimpleNamespace(ledger=ledger, imported_guilds={7}, rebuild=AsyncMock())
        cog.cases_active = True
        cog.transparency_channel_id = AsyncMock(return_value=None)
        cog.case_publications = SimpleNamespace(collecting=set(), wake=Mock())
        cog.sanctions = sanctions.Sanctions(cog)
        ids = (100000000000000001, 100000000000000002)
        for uid in ids:
            self.members[uid] = SimpleNamespace(id=uid, display_name=str(uid), top_role=1)
        return ids

    async def test_missing_summary_closes_report_and_preserves_pending_thread_messages(self):
        target, _ = self.enable_cases()
        report = await self.publish_report()
        self.assertTrue(self.saved_summary.view.ban.disabled)
        self.store.add_reporter_messages(report, (self.intake.ReportPart("detail", ()),), self.now)
        click = self.interaction(self.staff, self.channel, self.saved_summary)
        self.saved_summary.edit.side_effect = self.discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), "Unknown Message"
        )
        result = await self.reports._apply_action(
            click, report, self.views.ReportAction("link", (target,))
        )
        self.assertIn(self.views.report_text("summary_gone"), result)
        self.assertEqual(self.store.report(7, 1)["state"], "closed")
        self.assertTrue(await self.reports._project_close(self.store.closures()[0]))
        self.assertEqual(self.staff_posts[-1].embeds[0].description, "detail")
        self.thread.edit.assert_awaited_once_with(archived=True, locked=True)
        self.assertEqual(self.store.report_mirrors(7, 1), [])

    async def test_missing_channel_during_recovery_releases_reporter(self):
        report = await self.publish_report()
        self.store.record_actions(report, 21, (123,), self.now, link=True)
        self.guild.get_channel = {}.get
        self.guild.unavailable = True
        self.assertFalse(await self.reports._mirror_report(report))
        self.assertEqual(self.store.report(7, 1)["state"], "open")
        self.guild.unavailable = False
        self.assertTrue(await self.reports._mirror_report(report))
        self.assertEqual(self.store.report(7, 1)["state"], "closed")
        self.assertEqual(self.store.report_mirrors(7, 1), [])

    async def test_new_intake_checks_for_deleted_summary_but_keeps_rate_limit(self):
        report = await self.publish_report()
        self.channel.fetch_message.side_effect = OSError("timeout")
        self.assertEqual((await self.reports.eligibility(self.guild, 42)).state, "open")
        self.channel.fetch_message.assert_awaited_once_with(report["summary_id"])
        self.channel.fetch_message.side_effect = self.discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), "Unknown Message"
        )
        self.assertEqual((await self.reports.eligibility(self.guild, 42)).state, "limited")
        self.assertEqual(self.store.eligibility(7, 42, report["accepted_at"] + 60).state, "ready")

    async def test_returning_member_can_be_warned_without_refreshing_summary(self):
        target, _ = self.enable_cases()
        member = self.members.pop(target)
        await self.publish_report((target,))
        view = self.saved_summary.view
        self.assertFalse(view.ban.disabled)
        self.assertFalse(view.warn.disabled)
        absent = self.interaction(self.staff, self.channel, self.saved_summary)
        await self.click(view, "warning", absent)
        absent.response.send_modal.assert_not_awaited()
        self.assertEqual(
            absent.response.send_message.await_args.args[0], self.views.report_text("no_targets")
        )
        self.members[target] = member
        click = self.interaction(self.staff, self.channel, self.saved_summary)
        await self.click(view, "warning", click)
        form = click.response.send_modal.await_args.args[0]
        self.assertEqual([opt.value for opt in form.accounts.options], [str(target)])
        form.accounts._values = [str(target)]
        form.amount._value = "1"
        await form.on_submit(click)
        review = click.response.send_message.await_args.kwargs["view"]
        confirm = self.interaction(self.staff, self.channel, self.saved_summary)
        await self.click(review, "confirm_warning", confirm)
        confirm.delete_original_response.assert_awaited_once_with()
        confirm.edit_original_response.assert_not_awaited()
        self.assertIn("Case #1", str(self.saved_summary.edit.await_args.kwargs["embed"].to_dict()))
        self.assertTrue(self.saved_summary.edit.await_args.kwargs["view"].warn.disabled)

    async def test_review_survives_abandoned_and_invalid_edits_until_replaced_or_cancelled(self):
        target, _ = self.enable_cases()
        report = await self.publish_report((target,))
        click = self.interaction(self.staff, self.channel, self.saved_summary)
        action = self.views.ReportAction("warning", (target,), reason="Original")
        await self.reports.review_action(click, report, action)
        review = click.response.send_message.await_args.kwargs["view"]

        async def edit():
            interaction = self.interaction(self.staff, self.channel, self.saved_summary)
            self.assertTrue(await review.interaction_check(interaction))
            await self.click(review, "edit", interaction)
            form = interaction.response.send_modal.await_args.args[0]
            self.assertEqual(form.reason.default, "Original")
            form.accounts._values = [str(target)]
            form.amount._value = "2"
            return form

        late = await edit()
        for error in ("invalid_points", "closing_hint"):
            invalid = await edit()
            if error == "invalid_points":
                invalid.amount._value = "-1"
            else:
                invalid.outgoing._value = "Closure"
            submit = self.interaction(self.staff, self.channel, self.saved_summary)
            await invalid.on_submit(submit)
            self.assertEqual(
                submit.response.send_message.await_args.args[0], self.views.report_text(error)
            )
            self.assertFalse(review.is_finished())
        valid = await edit()
        valid.reason._value = "Updated"
        submit = self.interaction(self.staff, self.channel, self.saved_summary)
        await valid.on_submit(submit)
        self.assertTrue(review.is_finished())
        updated = submit.response.edit_message.await_args.kwargs["view"]
        self.assertEqual(updated.action.reason, "Updated")
        stale = self.interaction(self.staff, self.channel, self.saved_summary)
        await late.on_submit(stale)
        stale.response.edit_message.assert_not_awaited()
        self.assertEqual(
            stale.response.send_message.await_args.args[0], self.views.report_text("stale")
        )
        cancel = self.interaction(self.staff, self.channel, self.saved_summary)
        await self.click(updated, "cancel", cancel)
        self.assertTrue(updated.is_finished())
        self.assertIsNone(cancel.response.edit_message.await_args.kwargs["view"])
        self.assertEqual(self.store.summary(report)[1], [])

    async def test_report_sanction_rechecks_authorization_membership_and_active_tempban(self):
        uid, _ = self.enable_cases()
        module = import_module("NHCogs.nhmoderation.sanctions")
        sanctions = self.reports.cog.sanctions
        sanctions.commit = AsyncMock()
        target = self.members[uid]
        sanctions.active_case = AsyncMock(
            return_value={"case_number": 9, "revision": 1, "expires_at": self.now}
        )
        sanctions._is_banned = AsyncMock(return_value=True)
        for condition in ("permission", "left", "tempban"):
            with self.subTest(condition=condition):
                self.members[uid] = target

                async def existing(*_args, left=condition == "left"):
                    if left:
                        self.members.pop(uid)

                with (
                    patch.object(sanctions, "_existing", existing),
                    self.assertRaises(module.SanctionRejected),
                ):
                    await sanctions.execute(
                        guild=self.guild,
                        actor=self.staff,
                        target=target,
                        action="ban",
                        request_id="report:100:2",
                        authorized=Mock(return_value=condition != "permission"),
                    )
        sanctions.active_case.assert_awaited_once()
        sanctions._is_banned.assert_awaited_once()
        sanctions.commit.assert_not_awaited()
        self.guild.ban.assert_not_awaited()

    async def test_group_warning_leaves_ineligible_target_open_for_review(self):
        targets = self.enable_cases()
        report = await self.publish_report(targets)
        click = self.interaction(self.staff, self.channel, self.saved_summary)
        self.members[targets[1]].top_role = 11
        action = self.views.ReportAction("warning", targets, close=True)
        result = await self.reports._apply_action(click, report, action)
        self.assertIn("Case #1", result)
        self.assertIn(self.views.report_text("failed_targets", accounts=f"<@{targets[1]}>"), result)
        self.assertEqual(self.store.report(7, 1)["state"], "open")
        self.assertEqual([op["target_id"] for op in self.store.summary(report)[1]], [targets[0]])
        self.dm.send.assert_not_awaited()

    async def test_settled_ban_replaces_pending_notice_with_case_number(self):
        target, _ = self.enable_cases()
        report = await self.publish_report((target,))
        click = self.interaction(self.staff, self.channel, self.saved_summary)
        self.guild.ban.side_effect = OSError("timeout")
        await self.reports._apply_action(click, report, self.views.ReportAction("ban", (target,)))
        pending = self.views.report_text("pending_cases")
        self.assertIn(
            pending, [f.name for f in self.saved_summary.edit.await_args.kwargs["embed"].fields]
        )
        with self.store.database.transaction() as con:
            con.execute(
                "UPDATE moderation_operations SET state='done', case_number=17 WHERE state='pending'"
            )
        self.assertTrue(await self.reports._mirror_report(report))
        fields = self.saved_summary.edit.await_args.kwargs["embed"].fields
        self.assertNotIn(pending, [f.name for f in fields])
        self.assertIn("Case #17", fields[-1].value)
        self.guild.ban.assert_awaited_once()

    async def test_invalid_or_excess_account_ids_do_not_change_draft(self):
        await self.reports.intake.start_shortcut(self.guild, self.reporter)
        session = self.reports.intake.sessions[42]
        ids = " ".join(str(100000000000000001 + n) for n in range(11))
        for value, error in (("bad ID", "invalid_user"), (ids, "too_many")):
            form = self.intake.ReportForm(self.reports.intake, session, True)
            form.accounts._value = value
            submit = self.interaction(self.reporter, self.dm, self.dm_posts[-1])
            await form.on_submit(submit)
            self.assertEqual(submit.followup.send.await_args.args[0], self.views.report_text(error))
            self.assertFalse(session.accounts)
        self.assertFalse(self.destination_posts)

    async def test_long_subject_text_and_file_are_posted_together_in_thread(self):
        draft = self.intake.Session(42, self.dm, None, (self.guild,), guild_id=7, subject="*" * 85)
        part = self.intake.ReportPart("a" * 4000, (("proof.txt", b"proof"),))
        self.assertTrue((await self.reports.submit(draft, (part,)))[-1])
        self.assertNotIn("files", self.channel.send.await_args.kwargs)
        self.assertNotIn(part.content, self.saved_summary.embed.description)
        self.assertIsNone(self.saved_summary.embed.footer.text)
        self.assertEqual(self.staff_posts[0].embeds[0].author.name, draft.subject)
        self.assertEqual(len(self.staff_posts), 1)
        self.assertEqual(self.staff_posts[0].files, [b"proof"])
        self.assertEqual(self.staff_posts[0].embeds[0].description, part.content)

    async def test_report_group_warning_review_confirmation_and_duplicate(self):
        targets = self.enable_cases()
        report = await self.publish_report(targets)
        click = self.interaction(self.staff, self.channel, self.saved_summary)
        await self.click(self.saved_summary.view, "warning", click)
        form = click.response.send_modal.await_args.args[0]
        self.assertEqual(len(form.to_dict()["components"]), 5)
        self.assertFalse(any(option.default for option in form.accounts.options))
        form.accounts._values = list(map(str, targets))
        form.amount._value = "2"
        form.reason._value = "Public reason"
        form.outgoing._value = "Reviewed"
        form.close_after._value = True
        await form.on_submit(click)
        review = click.response.send_message.await_args.kwargs
        self.assertTrue(review["ephemeral"])
        self.assertEqual(self.store.summary(report)[1], [])
        confirm = self.interaction(self.staff, self.channel, self.saved_summary)
        self.assertTrue(await review["view"].interaction_check(confirm))
        await self.click(review["view"], "confirm_warning", confirm)
        confirm.delete_original_response.assert_awaited_once_with()
        confirm.edit_original_response.assert_not_awaited()
        self.assertIn("Case #1", str(self.saved_summary.edit.await_args.kwargs["embed"].to_dict()))
        self.assertEqual(self.store.report(7, 1)["state"], "closed")
        with self.store.database.connection() as con:
            cases = con.execute(
                "SELECT case_number, points, reason FROM moderation_operations"
            ).fetchall()
        self.assertEqual(list(map(tuple, cases)), [(1, 2, "Public reason")] * 2)
        self.assertEqual(len(self.staff_posts), 0)
        self.assertEqual(len(self.dm_posts), 1)
        self.assertNotIn("Public reason", self.dm_posts[0].embed.description)
        self.assertIsNone(self.dm_posts[0].content)
        self.assertTrue(self.dm_posts[0].embed.description.endswith("\n\nReviewed"))
        self.assertFalse(await review["view"].interaction_check(confirm))

    async def test_report_partial_ban_only_retries_failed_target(self):
        targets = self.enable_cases()
        report = await self.publish_report(targets)
        click = self.interaction(self.staff, self.channel, self.saved_summary)
        await self.click(self.saved_summary.view, "ban", click)
        form = click.response.send_modal.await_args.args[0]
        fields = form.to_dict()["components"]
        self.assertEqual(len(fields), 5)
        select = fields[1]["component"]
        self.assertNotIn("disabled", select)
        self.assertTrue(select["options"][0]["default"])
        form.accounts._values = list(map(str, targets))
        form.amount._values = ["2"]
        form.close_after._value = True
        await form.on_submit(click)
        action = click.response.send_message.await_args.kwargs["view"].action
        self.members[targets[1]].top_role = 11
        result = await self.reports._apply_action(click, report, action)
        self.assertIn("Case #1", result)
        self.assertIn(str(targets[1]), result)
        self.guild.ban.assert_awaited_once_with(
            self.members[targets[0]], reason=None, delete_message_seconds=172800
        )
        self.assertEqual(self.store.report(7, 1)["state"], "open")
        self.assertEqual(
            await self.reports._apply_action(click, report, action),
            self.views.report_text("changed"),
        )
        await self.click(self.saved_summary.view, "ban", click)
        remaining = click.response.send_modal.await_args.args[0].accounts.options
        self.assertEqual([opt.value for opt in remaining], [str(targets[1])])
        self.dm.send.assert_not_awaited()

    async def test_add_account_confirmation_requires_current_member_and_permission(self):
        target, other = self.enable_cases()
        report = await self.publish_report()
        click = self.interaction(self.staff, self.channel, self.saved_summary)
        await self.click(self.saved_summary.view, "link", click)
        form = click.response.send_modal.await_args.args[0]
        form.account._value = "bad ID"
        invalid = self.interaction(self.staff, self.channel, self.saved_summary)
        await form.on_submit(invalid)
        self.assertEqual(
            invalid.response.send_message.await_args.args[0], self.views.report_text("invalid_user")
        )
        form.account._value = str(target)
        await form.on_submit(click)
        action = click.response.send_message.await_args.kwargs["view"].action
        self.assertEqual(self.reports._accounts(self.store.summary(report)[0]), ())
        self.public = True
        self.assertEqual(
            await self.reports._apply_action(click, report, action),
            self.views.report_text("forbidden"),
        )
        self.public = False
        await self.reports._apply_action(click, report, action)
        self.assertEqual(self.reports._accounts(self.store.summary(report)[0]), (target,))
        self.assertEqual(
            await self.reports._selection_error(click, report, action), "already_linked"
        )
        del self.members[other]
        unknown = self.views.ReportAction("link", (other,))
        self.assertEqual(await self.reports._selection_error(click, report, unknown), "unverified")
        self.store.delete_user(target, requester="user", team_label="staff")
        self.assertEqual(self.reports._accounts(self.store.summary(report)[0]), ())

    async def test_followups_group_only_one_submission_and_survive_lost_delivery_receipt(self):
        report = await self.publish_report()
        part = self.intake.ReportPart
        first = self.store.add_reporter_messages(
            report,
            (part("first", ()), part("second", (("proof.txt", b"proof"),))),
            self.now,
        )
        self.store.add_reporter_messages(report, (part("later", ()),), self.now)
        row, files = self.store.mirror(first[0])
        self.assertEqual(row["content"], "first\nsecond")
        self.assertEqual(files[0]["content"], b"proof")
        with patch.object(self.reports.store, "record_mirror", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                await self.reports._mirror_one(report, first[0])

        async def history(**kwargs):
            for post in self.staff_posts:
                yield post

        self.thread.history = history
        with patch.object(self.reports, "_time", return_value=self.reports._time() + 60):
            self.assertTrue(await self.reports._mirror_report(report))
        self.assertEqual(len(self.staff_posts), 2)
        first_post, later = self.staff_posts
        self.assertEqual(first_post.files, [b"proof"])
        self.assertEqual(first_post.embeds[0].author.name, "Mira · Reporter")
        self.assertIsNone(first_post.embeds[0].footer.text)
        self.assertIsNone(later.embeds[0].author.name)
        self.assertEqual(later.embeds[0].description, "later")
        self.thread.last_message_id = 99999
        self.store.add_reporter_messages(report, (part("after staff comment", ()),), self.now)
        self.assertTrue(await self.reports._mirror_report(report))
        self.assertEqual(self.staff_posts[-1].embeds[0].author.name, "Mira · Reporter")
        self.assertEqual(self.store.report_mirrors(7, 1), [])

    async def test_long_report_and_closing_dm_preserve_evidence_without_duplicate_posts(self):
        draft = self.intake.Session(
            42, self.dm, None, (self.guild,), guild_id=7, subject="Requests"
        )
        draft.accounts = tuple(range(100000000000000001, 100000000000000011))
        part = self.intake.ReportPart
        parts = (part("a" * 4000, ()), part("b" * 4000, (("proof.txt", b"proof"),)), part("c", ()))
        self.assertTrue((await self.reports.submit(draft, parts))[-1])
        self.assertEqual(
            [post.embeds[0].description for post in self.staff_posts],
            [part.content for part in parts],
        )
        self.assertEqual([post.files for post in self.staff_posts], [[], [b"proof"], []])
        self.assertEqual(
            [post.embeds[0].author.name for post in self.staff_posts], ["Requests", None, None]
        )
        self.assertEqual(self.saved_summary.embed.description, "From <@42>")
        self.assertFalse(self.saved_summary.view.ban.disabled)
        contact = self.interaction(self.staff, self.channel, self.saved_summary)
        await self.reports.close_report(contact, self.store.report(7, 1), "d" * 1600, "")
        edit = self.saved_summary.edit.await_args.kwargs
        self.assertLessEqual(len(edit["embed"]), 6000)
        self.assertLessEqual(len(edit["embed"].description), 4096)
        self.assertIsNone(edit["content"])
        self.assertEqual("".join(field.value for field in edit["embed"].fields[-2:]), "d" * 1600)
        self.assertEqual(len(self.staff_posts), 3)
        self.assertIsNone(edit["view"])

    async def test_uncertain_ban_is_not_reapplied_and_summary_recovers_when_settled(self):
        target, _ = self.enable_cases()
        report = await self.publish_report((target,))
        click = self.interaction(self.staff, self.channel, self.saved_summary)
        self.guild.ban.side_effect = OSError("timeout")
        action = self.views.ReportAction("ban", (target,), close=True)
        result = await self.reports._apply_action(click, report, action)
        self.assertIn(str(target), result)
        self.assertEqual(self.store.report(7, 1)["state"], "open")
        self.assertEqual(self.store.pending_report_mirrors(), [])
        self.assertEqual(await self.reports._selection_error(click, report, action), "changed")
        self.assertTrue(self.saved_summary.edit.await_args.kwargs["view"].ban.disabled)
        with self.store.database.transaction() as con:
            con.execute("UPDATE moderation_operations SET state='failed' WHERE state='pending'")
        self.assertEqual(len(self.store.pending_report_mirrors()), 1)
        self.assertTrue(await self.reports._mirror_report(report))
        self.assertFalse(self.saved_summary.edit.await_args.kwargs["view"].ban.disabled)
        self.guild.ban.assert_awaited_once()

    async def open_user_report_form(self):
        menu = self.menu.DMMenu(self.bot)
        self.addAsyncCleanup(menu.stop)
        first = self.attachment("first.png", b"first")
        await menu.on_message(self.dm_message("first message", (first,)))
        await menu.on_message(self.dm_message("later unrelated DM"))
        self.assertEqual(len(self.dm_posts), 1)
        start = self.interaction(self.reporter, self.dm, self.dm_posts[-1])
        await self.click(self.dm_posts[-1].view, "menu_report", start)
        self.assertFalse(self.destination_posts)
        await self.click(self.dm_posts[-1].view, "use_message", start)
        self.assertIn("includes the original message", self.dm_posts[-1].content)
        await self.click(self.dm_posts[-1].view, "report_users", start)
        form = start.response.send_modal.await_args.args[0]
        self.assertIn("Additional details", form.children[2].text)
        return start, form

    async def test_real_views_preserve_original_edit_and_submission_order(self):
        start, form = await self.open_user_report_form()
        form.accounts._value = "100000000000000001, <@100000000000000001>\n100000000000000002"
        form.subject._value = "Friend requests"
        form.body._value = "second message"
        form.files._values = [self.attachment("second.txt", b"second")]
        await form.on_submit(start)
        self.assertTrue(any("first.png" in (post.content or "") for post in self.dm_posts))
        preview = self.dm_posts[-1].view
        await self.reports.intake.receive(self.dm_message("never reviewed"))
        await self.click(preview, "edit", start)
        correction = start.response.send_modal.await_args.args[0]
        self.assertEqual(correction.body.default, "second message")
        correction.body._value = "second message corrected"
        correction.subject._value = "Friend requests"
        correction.accounts._value = correction.accounts.default
        await correction.on_submit(start)
        await self.click(self.dm_posts[-1].view, "add_more", start)
        addition = start.response.send_modal.await_args.args[0]
        addition.body._value = "third message"
        await addition.on_submit(start)
        self.assertIn("third message", self.dm_posts[-1].content)
        latest = self.dm_posts[-1].view
        with patch.object(self.intake, "tell", new=AsyncMock()) as feedback:
            await self.click(preview, "submit", start)
            feedback.assert_awaited_once_with(start, "stale")
        self.assertFalse(self.destination_posts)
        await self.click(latest, "submit", start)
        self.assertEqual(len(self.destination_posts), 1)
        self.assertEqual(self.saved_summary.embed.description, "From <@42>")
        self.assertNotIn("files", self.channel.send.await_args.kwargs)
        self.assertEqual(
            [button.label for button in self.saved_summary.view.children],
            ["Reply", "Warn", "Ban", "Add account", "Close"],
        )
        self.assertEqual(len(self.staff_posts), 1)
        opening = self.staff_posts[0]
        self.assertEqual(opening.embeds[0].author.name, "Friend requests")
        self.assertEqual(
            opening.embeds[0].description, "first message\nsecond message corrected\nthird message"
        )
        self.assertEqual(opening.files, [b"first", b"second"])
        self.assertEqual(self.store.report_mirrors(7, 1), [])
        self.assertIn("Submitted report #1", self.dm_posts[-1].content)
        self.assertEqual(self.saved_summary.embed.fields[0].value.count("unverified"), 2)
        self.assertFalse(self.saved_summary.view.ban.disabled)
        self.assertFalse(self.saved_summary.view.warn.disabled)

    async def test_failed_add_message_keeps_only_the_last_reviewed_draft(self):
        start, form = await self.open_user_report_form()
        await form.on_submit(start)
        preview = self.dm_posts[-1].view
        await self.click(preview, "add_more", start)
        addition = start.response.send_modal.await_args.args[0]
        addition.body._value = "not yet reviewed"
        addition.files._values = [self.attachment("extra.txt", b"extra")]
        with patch.object(self.dm, "send", AsyncMock(side_effect=OSError("timeout"))):
            await addition.on_submit(start)
        await self.click(preview, "submit", start)
        self.assertEqual(self.staff_posts[0].embeds[0].description, "first message")
        self.assertEqual(self.staff_posts[0].files, [b"first"])

    async def test_failed_edit_and_restart_keep_the_complete_reviewed_submission(self):
        start, form = await self.open_user_report_form()
        form.accounts._value = "100000000000000001"
        form.subject._value = "Reviewed subject"
        form.body._value = "Reviewed details"
        form.files._values = [self.attachment("reviewed.txt", b"reviewed")]
        await form.on_submit(start)
        preview = self.dm_posts[-1].view
        await self.click(preview, "edit", start)
        edit = start.response.send_modal.await_args.args[0]
        edit.accounts._value = "100000000000000002"
        edit.subject._value = "New subject"
        edit.body._value = "x" * self.intake.PREVIEW_PAGE
        upload = self.attachment("new.txt", b"new")
        edit.files._values = [upload]
        send = self.dm.send

        async def fail_last_page(*args, **kwargs):
            if "view" in kwargs:
                raise OSError("Preview controls unavailable")
            return await send(*args, **kwargs)

        with patch.object(self.dm, "send", side_effect=fail_last_page):
            await edit.on_submit(start)
        self.assertIn("New subject", self.dm_posts[-1].content)
        await self.click(preview, "edit", start)
        restored = start.response.send_modal.await_args.args[0]
        self.assertEqual(restored.accounts.default, form.accounts.value)
        self.assertEqual(restored.subject.default, form.subject.value)
        self.assertEqual(restored.body.default, form.body.value)
        with patch.object(self.dm, "send", side_effect=OSError("New prompt unavailable")):
            await self.click(preview, "start_over", start)
        await self.click(preview, "submit", start)
        (opening,) = self.staff_posts
        self.assertEqual(opening.embeds[0].author.name, "Reviewed subject")
        self.assertEqual(opening.embeds[0].description, "first message\nReviewed details")
        self.assertEqual(opening.files, [b"first", b"reviewed"])
        upload.read.assert_not_awaited()
        rows, _ = self.store.summary(self.store.report(7, 1))
        self.assertEqual(self.reports._accounts(rows), (100000000000000001,))

    async def test_cancelled_preview_cannot_change_the_previous_submit_button(self):
        start, form = await self.open_user_report_form()
        await form.on_submit(start)
        preview = self.dm_posts[-1].view
        await self.click(preview, "add_more", start)
        addition = start.response.send_modal.await_args.args[0]
        addition.body._value = "never reviewed"
        with patch.object(self.dm, "send", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await addition.on_submit(start)
        await self.click(preview, "submit", start)
        self.assertEqual(self.staff_posts[0].embeds[0].description, "first message")

    async def test_submission_receipt_allows_reply_after_restart_before_staff_contact(self):
        start, form = await self.open_user_report_form()
        await form.on_submit(start)
        await self.click(self.dm_posts[-1].view, "submit", start)
        receipt = self.dm_posts[-1]
        self.assertEqual(receipt.view.reply.label, "Reply")
        self.assertIsNone(self.saved_summary.embed.title)
        self.assertEqual(self.saved_summary.embed.author.name, "Report #1 · Open")
        self.assertIsNone(self.saved_summary.embed.author.url)
        self.assertEqual(self.store.dm_report(self.dm_posts[-1].id, 42)["number"], 1)
        self.assertIsNone(self.store.dm_report(self.dm_posts[-1].id, 43))
        self.assertEqual(self.store.report_mirrors(7, 1), [])
        await self.reports.stop()
        await self.reports.start()
        restored = self.bot.add_view.call_args_list[-1].args[0]
        reply = self.interaction(self.reporter, self.dm, receipt)
        await self.click(restored, "report_reply", reply)
        followup = reply.response.send_modal.await_args.args[0]
        followup.body._value = "One more thing"
        await followup.on_submit(reply)
        self.assertEqual(len(self.staff_posts), 2)
        self.assertEqual(self.staff_posts[-1].embeds[0].description, "One more thing")
        contact = self.interaction(self.staff, self.channel, self.saved_summary)
        await self.reports.close_report(contact, self.store.report(7, 1), "", "")
        late = self.interaction(self.reporter, self.dm, receipt)
        await self.click(restored, "report_reply", late)
        late.response.send_modal.assert_not_awaited()
        self.assertEqual(late.response.send_message.await_args.args[0], "This report is closed")

    async def test_failed_opening_post_removes_thread_and_summary(self):
        self.thread.send.side_effect = OSError("timeout")
        draft = self.intake.Session(42, self.dm, None, (self.guild,), guild_id=7)
        parts = (self.intake.ReportPart("", (("proof.png", b"proof"),)),)
        self.assertEqual(await self.reports.submit(draft, parts), ("intake_failed", {}, False))
        self.thread.delete.assert_awaited_once()
        self.saved_summary.delete.assert_awaited_once()
        self.assertIsNone(self.store.report(7, 1))
        self.assertNotIn("files", self.channel.send.await_args.kwargs)

    async def test_attachment_only_report_starts_with_subject_in_thread(self):
        draft = self.intake.Session(
            42, self.dm, None, (self.guild,), guild_id=7, subject="Screenshot"
        )
        parts = (self.intake.ReportPart("", (("proof.png", b"proof"),)),)
        self.assertTrue((await self.reports.submit(draft, parts))[-1])
        self.assertEqual(self.saved_summary.embed.description, "From <@42>")
        self.assertNotIn("files", self.channel.send.await_args.kwargs)
        self.assertEqual(self.staff_posts[0].files, [b"proof"])
        self.assertEqual(self.staff_posts[0].embeds[0].author.name, draft.subject)
        self.assertIsNone(self.staff_posts[0].embeds[0].description)
        self.assertEqual(self.store.report_mirrors(7, 1), [])

    async def test_staff_reply_is_silent_only_when_logged_and_delivered(self):
        await self.publish_report()
        for error, notice in (
            (None, None),
            (
                self.discord.HTTPException(
                    SimpleNamespace(status=400, reason="Bad Request"), "Rejected"
                ),
                "staff_reply_unlogged",
            ),
            (OSError("timeout"), "staff_reply_unlogged"),
        ):
            contact = self.interaction(self.staff, self.channel, self.saved_summary)
            await self.reports.begin_staff_reply(contact)
            form = contact.response.send_modal.await_args.args[0]
            if error:
                self.thread.send.side_effect = error
            form.body._value = "Reply text"
            await form.on_submit(contact)
            contact.response.defer.assert_awaited_once_with()
            contact.response.send_message.assert_not_awaited()
            if notice:
                self.assertEqual(
                    contact.followup.send.await_args.args[0], self.views.report_text(notice)
                )
                self.assertTrue(contact.followup.send.await_args.kwargs["ephemeral"])
            else:
                contact.followup.send.assert_not_awaited()
                self.assertIn("Reply text", self.staff_posts[-1].embeds[0].description)

    async def test_staff_reply_delivery_lock_signatures_failure_and_closed_rejection(self):
        report = await self.publish_report()
        contact = self.interaction(self.staff, self.channel, self.saved_summary)
        competing = self.interaction(self.other_staff, self.channel, self.saved_summary)
        await self.reports.begin_staff_reply(contact)
        with patch.object(self.service, "tell", new=AsyncMock()) as tell:
            await self.reports.begin_staff_reply(competing)
            tell.assert_awaited_once_with(competing, "busy", moderator="A Moderator")
        form = contact.response.send_modal.await_args.args[0]
        self.assertEqual(form.sender, "Moderation team")
        self.dm.send.side_effect = self.delayed_dm
        self.dm_started, self.dm_release = asyncio.Event(), asyncio.Event()

        with patch.object(self.service, "tell", new=AsyncMock()) as feedback:
            flight = asyncio.create_task(
                self.reports.send_staff_reply(
                    contact,
                    report,
                    form.token,
                    form.sender,
                    "Team answer",
                )
            )
            await self.dm_started.wait()
            self.reports._reply_lock(report).deadline = 0
            await self.reports.begin_staff_reply(competing)
            self.assertEqual(self.reports._reply_lock(report).actor_id, self.staff.id)
            self.dm_release.set()
            await flight
            await self.reports.begin_staff_reply(competing)
            next_form = competing.response.send_modal.await_args.args[0]
            next_form.signed._value = True
            locked = self.reports._reply_lock(report)
            await self.reports.send_staff_reply(contact, report, form.token, form.sender, "stale")
            self.assertIs(self.reports._reply_lock(report), locked)
            response = SimpleNamespace(status=403, reason="Forbidden")
            self.dm.send.side_effect = self.discord.Forbidden(
                response, {"message": "DM disabled", "code": 50007}
            )
            await self.reports.send_staff_reply(
                competing, report, next_form.token, next_form.sender, "Signed answer"
            )
            self.assertEqual(self.store.report(7, 1)["state"], "open")
            feedback.assert_awaited_with(competing, "staff_reply_failed")
            self.assertIn("could not be delivered", self.staff_posts[-1].embeds[0].footer.text)
            self.assertEqual(
                self.staff_posts[-1].embeds[0].description, "<@31> → <@42>\nSigned answer"
            )
            self.assertIn("as **Moderation team**", self.staff_posts[0].embeds[0].description)
            self.assertIn("**Moderation team**", self.received[0]["embed"].description)
            self.assertNotIn("A Moderator", self.received[0]["embed"].description)
            reply_dm = self.store.dm_report(self.received[0]["message"].id, self.reporter.id)
            self.assertEqual(reply_dm["number"], 1)
            await self.reports.close_report(contact, report, "", "staff only")
            feedback.assert_awaited_with(contact, "staff_close_failed")
            self.assertEqual(self.store.report(7, 1)["state"], "closed")
            self.assertIn(
                "staff only",
                [item.embeds[0].description.splitlines()[-1] for item in self.staff_posts],
            )
            self.thread.edit.assert_awaited_with(archived=True, locked=True)
            await self.reports.intake.reply_button(
                self.interaction(self.reporter, self.dm, self.received[0]["message"])
            )
            self.assertNotIn(self.reporter.id, self.reports.intake.sessions)

    async def test_abandoned_form_and_closed_report_cannot_send_a_late_reply(self):
        report = await self.publish_report()
        contact = self.interaction(self.staff, self.channel, self.saved_summary)
        competing = self.interaction(self.other_staff, self.channel, self.saved_summary)
        with patch.object(self.service, "tell", new=AsyncMock()):
            await self.reports.begin_staff_reply(contact)
            expired = contact.response.send_modal.await_args.args[0]
            self.reports._reply_lock(report).deadline = 0
            await self.reports.begin_staff_reply(competing)
            live = competing.response.send_modal.await_args.args[0]
            await self.reports.send_staff_reply(
                contact, report, expired.token, expired.sender, "Too late"
            )
            self.assertEqual(self.reports._reply_lock(report).token, live.token)
            self.dm.send.assert_not_awaited()
            await self.reports.close_report(contact, report, "", "")
            await self.reports.send_staff_reply(
                competing, report, live.token, live.sender, "Already closed"
            )
        self.dm.send.assert_awaited_once()
        self.assertEqual(self.store.report(7, 1)["state"], "closed")

    async def test_consecutive_successful_replies_choose_signatures_independently(self):
        report = await self.publish_report()
        for signed in (True, False):
            contact = self.interaction(self.staff, self.channel, self.saved_summary)
            await self.reports.begin_staff_reply(contact)
            form = contact.response.send_modal.await_args.args[0]
            form.signed._value = signed
            form.body._value = "Answer"
            with patch.object(self.service, "tell", new=AsyncMock()):
                await form.on_submit(contact)
            self.assertIsNone(self.reports._reply_lock(report))
        self.assertIn("A Moderator", self.dm_posts[0].embed.description)
        self.assertIn("Moderation team", self.dm_posts[1].embed.description)
        self.assertNotIn("A Moderator", self.dm_posts[1].embed.description)

    async def delayed_dm(self, content=None, **kwargs):
        self.dm_started.set()
        await self.dm_release.wait()
        message = SimpleNamespace(id=next(self.ids), content=content)
        self.received.append({**kwargs, "message": message})
        return message

    async def test_destination_checks_member_exceptions_without_resolving_every_member(self):
        permissions = Mock(side_effect=self.permissions_for)
        self.channel.permissions_for = permissions
        self.guild.members.extend(SimpleNamespace(timed_out_until=None) for _ in range(1000))
        self.assertIs(await self.reports.destination(self.guild), self.channel)
        self.assertLess(permissions.call_count, 10)
        self.staff.timed_out_until = self.now + 60

        def timed_out(member):
            result = self.permissions_for(member)
            if member is self.staff:
                result.manage_messages = False
            return result

        self.channel.permissions_for = timed_out
        self.assertIsNone(await self.reports.destination(self.guild))

    async def test_destination_visibility_at_admission_and_concurrent_submission(self):
        admission = import_module("NHCogs.discord_admission")
        gate = admission.for_bot(self.bot)
        ready, release = asyncio.Event(), asyncio.Event()

        async def block():
            ready.set()
            await release.wait()

        blocking = asyncio.create_task(
            gate.run_message(admission.Priority.REPLY, self.channel.id, block)
        )
        await ready.wait()
        session = self.intake.Session(42, self.dm, None, (self.guild,), guild_id=7)
        parts = (self.intake.ReportPart("private payload", ()),)
        submitting = asyncio.create_task(self.reports.submit(session, parts))
        try:
            for _ in range(100):
                await asyncio.sleep(0.01)
                if (
                    await self.store.io(self.store.eligibility, 7, 42, self.now)
                ).state == "pending":
                    break
            else:
                self.fail("Report never reserved")
            duplicate = await self.reports.submit(session, parts)
            self.assertEqual(duplicate[0], "held")
        finally:
            self.public = True
            release.set()
            await blocking
        failed = await submitting
        self.assertFalse(failed[-1])
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.store.eligibility(7, 42, self.now).state, "ready")
        self.public = False
        self.mixed_audience = True
        self.channel.overwrites = {
            self.reporter: self.discord.PermissionOverwrite(view_channel=True)
        }
        self.assertIsNone(await self.reports.destination(self.guild))
        self.channel.overwrites.clear()
        self.mixed_audience = False
        accepted = await self.reports.submit(session, parts)
        self.assertEqual((accepted[1]["number"], accepted[2]), (1, True))

    async def test_reporter_reply_controls_survive_reload_and_prevent_unintended_forwarding(self):
        report = await self.publish_report()
        contact = self.interaction(self.staff, self.channel, self.saved_summary)
        await self.reports.begin_staff_reply(contact)
        form = contact.response.send_modal.await_args.args[0]
        form.signed._value = True
        await self.reports.send_staff_reply(
            contact, report, form.token, form.sender, "Staff response"
        )
        invitation = self.dm_posts[-1]
        self.assertIn("A Moderator", invitation.embed.description)
        await self.reports.stop()
        self.reports = self.service.Reports(
            SimpleNamespace(bot=self.bot, config=self.reports.cog.config), self.store.database
        )
        self.addAsyncCleanup(self.reports.stop)
        await self.reports.start()
        self.assertEqual(self.bot.add_view.call_count, 2)
        restored_view = self.bot.add_view.call_args_list[-1].args[0]
        self.assertTrue(restored_view.is_persistent())
        reply = self.interaction(self.reporter, self.dm, invitation)
        await self.click(restored_view, "report_reply", reply)
        form = reply.response.send_modal.await_args.args[0]
        self.assertIs(self.dm_posts[-1], invitation)
        form.more._value = True
        await form.on_submit(reply)
        self.assertIn("#1", self.dm_posts[-1].content)
        prompt = self.dm_posts[-1]
        await self.reports.intake.receive(
            self.dm_message(
                "unconfirmed direct reply",
                reference=SimpleNamespace(message_id=invitation.id),
            )
        )
        await self.reports.intake.receive(
            self.dm_message(
                "confirmed first part",
                reference=SimpleNamespace(message_id=prompt.id),
            )
        )
        await self.reports.intake.receive(self.dm_message("confirmed second part"))
        self.assertIn("Messages 2 · Files 0", prompt.edit.await_args.kwargs["content"])
        await self.click(prompt.view, "preview", reply)
        self.assertNotIn("10 minutes", prompt.content)
        self.assertNotIn("10 minutes", self.dm_posts[-1].content)
        await self.click(self.dm_posts[-1].view, "submit", reply)
        self.assertEqual(len(self.staff_posts), 2)
        self.assertIn("Staff response", self.staff_posts[0].embeds[0].description)
        self.assertEqual(
            self.staff_posts[1].embeds[0].description, "confirmed first part\nconfirmed second part"
        )

    async def open_followup(self):
        await self.publish_report()
        contact = self.interaction(self.staff, self.channel, self.saved_summary)
        await self.reports.begin_staff_reply(contact)
        form = contact.response.send_modal.await_args.args[0]
        form.body._value = "Any screenshots?"
        await form.on_submit(contact)
        invitation = self.dm_posts[-1]
        reply = self.interaction(self.reporter, self.dm, invitation)
        await self.click(invitation.view, "report_reply", reply)
        return reply, reply.response.send_modal.await_args.args[0]

    async def test_followup_checks_active_draft_before_opening_form(self):
        reply, form = await self.open_followup()
        form.more._value = True
        form.body._value = "Keep this"
        await form.on_submit(reply)
        other = self.interaction(self.reporter, self.dm, reply.message)
        await self.reports.intake.reply_button(other)
        other.response.send_modal.assert_not_awaited()
        self.assertEqual(
            other.response.send_message.await_args.args[0], self.views.report_text("active")
        )
        self.assertEqual(
            [part.content for part in self.reports.intake.sessions[42].parts], ["Keep this"]
        )

    async def test_followup_rejects_closed_report_before_composing(self):
        reply, form = await self.open_followup()
        contact = self.interaction(self.staff, self.channel, self.saved_summary)
        await self.reports.close_report(contact, self.store.report(7, 1), "", "")
        form.more._value = True
        form.body._value = "More details"
        await form.on_submit(reply)
        self.assertFalse(self.reports.intake.sessions)
        self.assertEqual(reply.followup.send.await_args.args[0], self.views.report_text("closed"))

    async def test_followup_prompt_failure_releases_draft_and_notifies_reporter(self):
        reply, form = await self.open_followup()
        form.more._value = True
        self.dm.send.side_effect = OSError("timeout")
        await form.on_submit(reply)
        self.assertFalse(self.reports.intake.sessions)
        self.assertEqual(
            reply.followup.send.await_args.args[0], self.views.report_text("followup_failed")
        )

    async def test_empty_followup_requires_content_or_attachment(self):
        reply, form = await self.open_followup()
        await form.on_submit(reply)
        self.assertFalse(self.reports.intake.sessions)
        self.assertEqual(
            reply.followup.send.await_args.args[0], self.views.report_text("empty_reply")
        )

    async def test_reporter_quick_followup_sends_only_the_submitted_text_and_files(self):
        reply, quick = await self.open_followup()
        quick.body._value = "Here"
        quick.files._values = [self.attachment("proof.png", b"proof")]
        await quick.on_submit(reply)
        self.assertEqual(len(self.staff_posts), 2)
        self.assertEqual(self.staff_posts[-1].embeds[0].description, "Here")
        self.assertEqual(self.staff_posts[-1].files, [b"proof"])
        self.assertIs(self.dm_posts[-1], reply.message)
        contact = self.interaction(self.staff, self.channel, self.saved_summary)
        await self.reports.close_report(contact, self.store.report(7, 1), "", "")
        await quick.on_submit(reply)
        self.assertEqual(len(self.staff_posts), 2)

    async def test_expired_draft_and_failed_disable_cannot_affect_replacement(self):
        await self.reports.intake.start_shortcut(self.guild, self.reporter)
        first = self.reports.intake.sessions[self.reporter.id]
        initial_view = first.view
        original_deadline = first.deadline
        self.assertAlmostEqual(original_deadline - asyncio.get_running_loop().time(), 10 * 60, delta=2)
        first.deadline -= 595
        await self.reports.intake.receive(self.dm_message("activity before expiry"))
        self.assertGreater(first.deadline, original_deadline - 1)
        first.deadline = 0
        first.prompt.edit.side_effect = OSError("Edit unavailable")
        await self.reports.intake._expire(first)
        self.assertIn("expired", self.dm_posts[-1].content)
        await self.reports.intake.start_shortcut(self.guild, self.reporter)
        later = self.reports.intake.sessions[self.reporter.id]
        await self.click(
            initial_view, "cancel", self.interaction(self.reporter, self.dm, first.prompt)
        )
        self.assertIs(self.reports.intake.sessions[self.reporter.id], later)
        self.assertEqual(later.parts, [])
        self.assertEqual(self.destination_posts, [])

    async def test_reporter_recovery_records_confirmed_dm_without_resending_it(self):
        report = await self.publish_report()
        contact = self.interaction(self.staff, self.channel, self.saved_summary)
        await self.reports.begin_staff_reply(contact)
        form = contact.response.send_modal.await_args.args[0]
        mirror_side_effect = self.thread.send.side_effect
        self.thread.send.side_effect = OSError("Thread send temporarily unavailable")
        await self.reports.send_staff_reply(
            contact, report, form.token, form.sender, "Saved message"
        )
        [pending] = self.store.report_mirrors(7, 1)
        row, files = self.store.mirror(pending)
        self.assertEqual(row["delivery"], "confirmed")
        self.assertEqual((row["actor_id"], row["sender"]), (self.staff.id, "Moderation team"))
        self.assertIsNotNone(row["dm_message_id"])
        self.assertFalse(files)
        self.thread.send.side_effect = mirror_side_effect
        await self.reports.stop()
        self.reports = self.service.Reports(
            SimpleNamespace(bot=self.bot, config=self.reports.cog.config), self.store.database
        )
        self.addAsyncCleanup(self.reports.stop)
        await self.reports.start()
        for _ in range(100):
            await asyncio.sleep(0.01)
            if self.store.mirror(pending) is None:
                break
        else:
            self.fail("Saved reply was not mirrored after restart")
        self.dm.send.assert_awaited_once()
        self.assertIn("Saved message", self.staff_posts[-1].embeds[0].description)

    async def test_real_red_report_parser_discards_inline_content_and_attachment(self):
        moderation = import_module("NHCogs.nhmoderation.nhmoderation")
        string_view = import_module("discord.ext.commands.view").StringView
        cog = object.__new__(moderation.NHModeration)
        cog.reports = self.reports
        command = moderation.NHModeration.report_shortcut.copy()
        command.cog = cog
        message = SimpleNamespace(
            id=301,
            delete=AsyncMock(),
            content="?report private text",
            attachments=(self.attachment("secret.png", b"secret"),),
        )
        public_channel = SimpleNamespace(
            id=28, permissions_for=lambda _: SimpleNamespace(manage_messages=True)
        )
        ctx = SimpleNamespace(
            bot=self.bot,
            guild=self.guild,
            author=self.reporter,
            channel=public_channel,
            command=command,
            clean_prefix="?",
            view=string_view(" private text"),
            message=message,
            send=AsyncMock(),
        )
        await command._parse_arguments(ctx)
        await command.callback(*ctx.args, **ctx.kwargs)
        message.delete.assert_awaited_once()
        self.assertTrue(self.reports.is_shortcut_source(message.id))
        self.assertEqual(ctx.send.await_args.args, ("Check your DMs to continue your report",))
        self.assertEqual(self.reports.intake.sessions[self.reporter.id].parts, [])
        self.assertIn("10 minutes", self.dm_posts[-1].content)
        self.assertEqual(self.destination_posts, [])
        self.reports.intake.delete_user(self.reporter.id)
        public_channel.permissions_for = lambda _: SimpleNamespace(manage_messages=False)
        self.dm.send.side_effect = OSError("DMs unavailable")
        await command.callback(*ctx.args, **ctx.kwargs)
        message.delete.assert_awaited_once()
        self.assertEqual(
            ctx.send.await_args.args,
            ("I couldn't message you. Allow DMs from this server and try again",),
        )
        self.assertEqual(self.destination_posts, [])

    async def test_real_red_block_parser_reports_full_usage_and_requires_manage_messages(self):
        moderation = import_module("NHCogs.nhmoderation.nhmoderation")
        string_view = import_module("discord.ext.commands.view").StringView
        cog = object.__new__(moderation.NHModeration)
        cog.reports = self.reports
        command = moderation.NHModeration.nhmod_reports_block.copy()
        command.cog = cog
        self.guild.get_channel_or_thread = self.guild.get_channel
        self.staff.guild = self.guild
        ctx = SimpleNamespace(
            bot=self.bot,
            guild=self.guild,
            author=self.staff,
            channel=self.channel,
            command=command,
            clean_prefix="?",
            view=string_view(""),
            message=SimpleNamespace(id=300, attachments=[]),
            send=AsyncMock(),
            permissions=self.discord.Permissions(manage_messages=True),
        )
        with self.assertRaises(moderation.commands.MissingRequiredArgument) as raised:
            await command._parse_arguments(ctx)
        await cog.cog_command_error(ctx, raised.exception)
        self.assertIn("?nhmod reports block <user> [reason]", ctx.send.await_args.args[0])
        ctx.view = string_view(" <@42> private reason")
        await command._parse_arguments(ctx)
        await command.callback(*ctx.args, **ctx.kwargs)
        self.assertEqual(self.store.blocked(7)[0]["reason"], "private reason")
        self.assertNotIn("private reason", ctx.send.await_args.args[0])
        self.assertEqual(
            command.requires.user_perms, self.discord.Permissions(manage_messages=True)
        )
        ctx.author = self.reporter
        ctx.view = string_view(" <@43> inaccessible")
        await command._parse_arguments(ctx)
        with self.assertRaises(moderation.commands.UserFeedbackCheckFailure):
            await command.callback(*ctx.args, **ctx.kwargs)
        self.assertEqual([row["user_id"] for row in self.store.blocked(7)], [42])

    async def test_close_form_dismissal_and_optional_fields(self):
        for outgoing, note in (
            ("", ""),
            ("member text", ""),
            ("", "internal text"),
            ("both", "staff only"),
        ):
            with self.subTest(outgoing=outgoing, note=note):
                self.store.delete_guild(7)
                self.dm_posts.clear()
                self.staff_posts.clear()
                report = await self.publish_report()
                contact = self.interaction(self.staff, self.channel, self.saved_summary)
                await self.reports.begin_close(contact)
                form = contact.response.send_modal.await_args.args[0]
                self.assertFalse(form.outgoing.required)
                self.assertFalse(form.note.required)
                self.assertEqual(self.store.report(7, 1)["state"], "open")
                await self.reports.close_report(contact, report, outgoing, note)
                self.assertEqual(self.store.report(7, 1)["state"], "closed")
                self.assertIsNone(self.dm_posts[-1].content)
                heading = "**Report #1 on Test Guild has been closed**"
                expected = f"{heading}\n\n{outgoing}" if outgoing else heading
                self.assertEqual(self.dm_posts[-1].embed.description, expected)
                self.assertIsNone(self.dm_posts[-1].view)
                self.saved_summary.edit.assert_awaited_once()
                self.assertIsNone(self.saved_summary.edit.await_args.kwargs["view"])
                private_bodies = [
                    post.embeds[0].description.splitlines()[-1] for post in self.staff_posts
                ]
                self.assertEqual(
                    private_bodies,
                    [note] if note else [],
                )
                closed = self.saved_summary.edit.await_args.kwargs["embed"]
                self.assertEqual(closed.author.name, "Report #1 · Closed")
                self.assertEqual(closed.description, "From <@42>")
                contact.followup.send.assert_not_awaited()
                if outgoing:
                    self.assertEqual(closed.fields[-1].value, outgoing)
                else:
                    self.assertIn("Closed by", closed.fields[-1].value)

    async def test_menu_only_links_policy_before_cutover_and_write_new_discards_original(self):
        menu = self.menu.DMMenu(self.bot)
        self.addAsyncCleanup(menu.stop)
        self.reports._running = False
        await menu.on_message(self.dm_message("before cutover"))
        (policy,) = self.dm_posts[-1].view.children
        self.assertEqual(policy.label, "Privacy Policy")
        self.assertEqual(policy.style, self.discord.ButtonStyle.link)
        self.assertEqual(policy.url, "https://github.com/Pxx500/NHCogs/blob/master/PRIVACY.md")
        self.assertFalse(menu.entries)
        self.reports._running = True
        await menu.on_message(
            self.dm_message("original report", (self.attachment("skip.png", b"x"),))
        )
        interaction = self.interaction(self.reporter, self.dm, self.dm_posts[-1])
        await self.click(self.dm_posts[-1].view, "menu_report", interaction)
        choice = self.dm_posts[-1].view
        with patch.object(self.dm, "send", AsyncMock(side_effect=OSError("timeout"))):
            await self.click(choice, "use_message", interaction)
        await self.click(self.dm_posts[-1].view, "write_new", interaction)
        session = self.reports.intake.sessions[self.reporter.id]
        self.assertFalse(session.parts)
        self.assertEqual(session.prompt.content, "What are you reporting on Test Guild?")
        await self.click(session.view, "cancel", interaction)
        self.assertFalse(self.reports.intake.sessions)
        self.assertFalse(self.destination_posts)

    async def test_lost_summary_receipt_is_reconciled_without_accepting_failed_report(self):
        published = self.channel.send.side_effect

        async def lost_receipt(**kwargs):
            await published(**kwargs)
            raise OSError("Response lost after Discord accepted the summary")

        async def history(**kwargs):
            self.assertTrue(kwargs["oldest_first"])
            yield SimpleNamespace(
                id=self.saved_summary.id,
                author=self.bot_member,
                embeds=[self.saved_summary.embed],
            )

        self.channel.send.side_effect = lost_receipt
        self.channel.history = history
        session = self.intake.Session(42, self.dm, None, (self.guild,), guild_id=7)
        parts = (self.intake.ReportPart("private submission", ()),)
        key, _, accepted = await self.reports.submit(session, parts)
        self.assertEqual((key, accepted), ("intake_failed", False))
        self.assertEqual(len(self.destination_posts), 1)
        self.saved_summary.delete.assert_awaited_once()
        self.assertIsNone(self.store.report(7, 1))
        self.assertEqual(self.store.eligibility(7, 42, self.now).state, "ready")
        self.channel.send.side_effect = published
        self.assertEqual((await self.reports.submit(session, parts))[1]["number"], 1)

    async def test_interrupted_summary_waits_for_receipt_before_retry_without_restart(self):
        original_send = self.channel.send.side_effect
        self.reports._time = lambda: self.now
        visible = False

        async def lost_receipt(**kwargs):
            await original_send(**kwargs)
            raise ClientPayloadError("Partial response")

        async def history(**kwargs):
            if visible:
                yield SimpleNamespace(
                    id=self.saved_summary.id, author=self.bot_member, embeds=[self.saved_summary.embed]
                )

        self.channel.history = history
        self.channel.send.side_effect = lost_receipt
        session = self.intake.Session(42, self.dm, None, (self.guild,), guild_id=7)
        parts = (self.intake.ReportPart("private submission", ()),)
        self.assertEqual(await self.reports.submit(session, parts), ("intake_failed", {}, False))
        self.assertEqual(self.reports._pending_cleanup, {(7, 1)})
        self.assertEqual((await self.reports.submit(session, parts))[0], "held")
        self.channel.send.assert_awaited_once()
        self.assertFalse(self.staff_posts)

        visible = True
        failed = self.saved_summary
        await self.reports._recover_pending()
        failed.delete.assert_awaited_once()
        self.assertFalse(self.reports._pending_cleanup)
        self.channel.send.side_effect = original_send
        self.assertTrue((await self.reports.submit(session, parts))[2])
        self.assertEqual((await self.reports.submit(session, parts))[0], "exists")
        self.assertEqual(len(self.staff_posts), 1)
        self.assertEqual(self.store.report(7, 1)["summary_id"], self.saved_summary.id)

    async def test_interrupted_reservation_read_is_recovered_before_retry(self):
        session = self.intake.Session(42, self.dm, None, (self.guild,), guild_id=7)
        parts = (self.intake.ReportPart("private submission", ()),)
        with patch.object(self.reports.store, "report", side_effect=RuntimeError("read failed")):
            with self.assertRaisesRegex(RuntimeError, "read failed"):
                await self.reports.submit(session, parts)
        self.assertEqual(self.reports._pending_cleanup, {(7, 1)})
        await self.reports._recover_pending()
        self.assertTrue((await self.reports.submit(session, parts))[2])
        self.channel.send.assert_awaited_once()
        self.assertEqual(len(self.staff_posts), 1)

    async def test_caller_cancellation_after_reservation_finishes_only_one_submission(self):
        session = self.intake.Session(42, self.dm, None, (self.guild,), guild_id=7)
        parts = (self.intake.ReportPart("private submission", ()),)
        store = self.reports.store
        run = store.io
        reserved, release = asyncio.Event(), asyncio.Event()

        async def pause_after_commit(operation, *args, **kwargs):
            result = await run(operation, *args, **kwargs)
            if operation == store.reserve:
                reserved.set()
                await release.wait()
            return result

        with patch.object(store, "io", side_effect=pause_after_commit):
            submitting = asyncio.create_task(self.reports.submit(session, parts))
            try:
                await asyncio.wait_for(reserved.wait(), timeout=5)
                submitting.cancel()
            finally:
                release.set()
            with self.assertRaises(asyncio.CancelledError):
                await submitting
        await self.reports._recover_pending()
        self.assertEqual((await self.reports.submit(session, parts))[0], "exists")
        self.channel.send.assert_awaited_once()
        self.assertEqual(len(self.staff_posts), 1)
        self.saved_summary.delete.assert_not_awaited()

    async def test_report_menu_finds_existing_report_after_destination_clears_and_user_is_blocked(
        self,
    ):
        await self.publish_report()
        self.setting.return_value = None
        await self.reports.store.io(
            self.reports.store.set_block,
            7,
            self.reporter.id,
            self.staff.id,
            self.now,
            block=True,
            reason="private reason",
        )
        menu = self.menu.DMMenu(self.bot)
        self.addAsyncCleanup(menu.stop)
        await menu.on_message(self.dm_message("contact about my open report"))
        interaction = self.interaction(self.reporter, self.dm, self.dm_posts[-1])
        await self.click(self.dm_posts[-1].view, "menu_report", interaction)
        self.assertIn("already have report #1 open on Test Guild", self.dm_posts[-1].content)
        self.assertNotIn("private reason", self.dm_posts[-1].content)
        self.assertFalse(self.reports.intake.sessions)
        receipt = self.dm_posts[-1]
        reply = self.interaction(self.reporter, self.dm, receipt)
        await self.click(receipt.view, "report_reply", reply)
        self.assertEqual(reply.response.send_modal.await_args.args[0].report["number"], 1)

    async def test_server_picker_releases_session_before_reply_to_existing_report(self):
        await self.publish_report()
        other = SimpleNamespace(id=8, name="Second Guild")
        self.reporter.mutual_guilds = [self.guild, other]
        menu = self.menu.DMMenu(self.bot)
        self.addAsyncCleanup(menu.stop)
        with patch.object(self.reports, "destination", new=AsyncMock(return_value=self.channel)):
            await menu.on_message(self.dm_message("private DM"))
            click = self.interaction(self.reporter, self.dm, self.dm_posts[-1])
            await self.click(self.dm_posts[-1].view, "menu_report", click)
            select = self.dm_posts[-1].view.children[0]
            select._values = ["7"]
            await select.callback(click)
        self.assertFalse(self.reports.intake.sessions)
        receipt = self.dm_posts[-1]
        reply = self.interaction(self.reporter, self.dm, receipt)
        await self.click(receipt.view, "report_reply", reply)
        form = reply.response.send_modal.await_args.args[0]
        self.assertFalse(form.body.value)
        self.assertEqual(form.report["guild_id"], 7)
        self.assertFalse(self.staff_posts)

    async def test_menu_offers_only_approved_servers(self):
        self.reporter.mutual_guilds = [self.guild]
        with (
            patch.object(approved_guilds, "APPROVED_GUILD_IDS", frozenset({8})),
            patch.object(self.reports, "destination", new=AsyncMock(return_value=self.channel)),
        ):
            await self.reports.intake.start_menu(self.dm_message("private DM"), "private DM", ())
        self.assertEqual(
            self.dm_posts[-1].content, "Reporting is currently unavailable on your servers"
        )
        self.assertFalse(self.reports.intake.sessions)

    async def test_menu_offers_guild_selection_and_shows_selected_guild_in_preview(self):
        other = SimpleNamespace(
            id=8,
            name="Second Guild",
            unavailable=False,
            get_member=self.members.get,
        )
        self.reporter.mutual_guilds = [self.guild, other]
        self.bot.get_guild = {self.guild.id: self.guild, other.id: other}.get
        menu = self.menu.DMMenu(self.bot)
        self.addAsyncCleanup(menu.stop)
        with patch.object(self.reports, "destination", new=AsyncMock(return_value=self.channel)):
            await menu.on_message(self.dm_message("original report"))
            interaction = self.interaction(self.reporter, self.dm, self.dm_posts[-1])
            await self.click(self.dm_posts[-1].view, "menu_report", interaction)
            select = self.dm_posts[-1].view.children[0]
            self.assertCountEqual(
                [option.label for option in select.options], ["Second Guild", "Test Guild"]
            )
            select._values = ["8"]
            await select.callback(interaction)
            await self.click(self.dm_posts[-1].view, "use_message", interaction)
            await self.click(self.dm_posts[-1].view, "report_other", interaction)
            await interaction.response.send_modal.await_args.args[0].on_submit(interaction)
            self.assertIn("10 minutes", self.dm_posts[0].embed.description)
            self.assertFalse(any("10 minutes" in (post.content or "") for post in self.dm_posts))
            self.assertTrue(
                any(
                    "Preview for your report on Second Guild" in (post.content or "")
                    for post in self.dm_posts
                )
            )

    async def test_self_deletion_keeps_report_limits_and_moderator_erasure_keeps_reply_route(self):
        report = await self.publish_report()
        contact = self.interaction(self.staff, self.channel, self.saved_summary)
        await self.reports.begin_staff_reply(contact)
        token = self.reports._reply_lock(report).token
        await self.reports.send_staff_reply(contact, report, token, "A Moderator", "Staff response")
        invitation = self.dm_posts[-1]
        await self.reports.begin_staff_reply(contact)
        await self.reports.delete_user(self.staff.id, requester="user")
        self.assertIsNone(self.reports._reply_lock(report))
        self.assertEqual(self.store.dm_report(invitation.id, self.reporter.id)["number"], 1)
        with self.store.database.connection() as con:
            row = con.execute(
                "SELECT actor_id, sender, content FROM report_messages WHERE kind='moderator'"
            ).fetchone()
        self.assertEqual(tuple(row), (None, "Moderation team", ""))
        self.store.set_block(
            8, self.reporter.id, self.staff.id, self.now, block=True, reason="private"
        )
        accepted_at = report["accepted_at"]
        await self.reports.delete_user(self.reporter.id, requester="user_strict")
        self.assertEqual(self.store.eligibility(7, self.reporter.id, accepted_at).state, "open")
        self.assertEqual(self.store.eligibility(8, self.reporter.id, accepted_at).state, "blocked")
        self.store.close((7, 1), self.staff.id, accepted_at, outgoing="", note="")
        self.assertEqual(self.store.eligibility(7, self.reporter.id, accepted_at).state, "limited")
        await self.reports.delete_user(self.reporter.id, requester="discord_deleted_user")
        self.assertIsNone(self.store.report(7, 1))
        self.assertEqual(self.store.eligibility(8, self.reporter.id, accepted_at).state, "ready")

    def test_installed_discord_enforces_nonce_on_json_and_multipart_messages(self):
        parameters = import_module("discord.http").handle_message_parameters
        with parameters(content="ready", nonce="nhr-1") as request:
            self.assertEqual(
                (request.payload["nonce"], request.payload["enforce_nonce"]), ("nhr-1", True)
            )
        file = self.discord.File(io.BytesIO(b"payload"), filename="example.txt")
        with parameters(files=[file], nonce="nhr-1") as request:
            payload = json.loads(request.multipart[0]["value"])
            self.assertEqual((payload["nonce"], payload["enforce_nonce"]), ("nhr-1", True))

    async def test_permanent_mirror_failure_excises_only_that_message_from_delivery(self):
        await self.publish_report()
        parts = (self.intake.ReportPart("text to attach", (("payload.bin", b"payload"),)),)
        reply_session = SimpleNamespace(guild_id=7, user_id=42, number=1)
        normal_send = self.thread.send.side_effect
        response = SimpleNamespace(status=413, reason="Request Entity Too Large")
        self.thread.send.side_effect = self.discord.HTTPException(response, "Too large")
        status, _, done = await self.reports.submit(reply_session, parts)
        self.assertEqual((status, done), ("reporter_reply_failed", True))
        self.assertEqual(self.store.report_mirrors(7, 1), [])
        self.thread.send.side_effect = normal_send
        parts = (self.intake.ReportPart("new valid reply", ()),)
        self.assertEqual(
            (await self.reports.submit(reply_session, parts))[0], "reporter_reply_received"
        )
        self.assertEqual(self.staff_posts[-1].embeds[0].description, "new valid reply")

    async def test_pending_report_releases_missing_or_no_longer_private_destination(self):
        for state in ("removed", "public"):
            with self.subTest(state=state):
                self.store.delete_guild(7)
                self.store.reserve(7, self.reporter.id, self.channel.id, self.now)
                self.store.start_summary(7, 1, self.now)
                self.reports._time = lambda: self.now + 31
                self.public = state == "public"
                self.guild.get_channel = (
                    {self.channel.id: self.channel}.get if self.public else {}.get
                )
                self.assertTrue(await self.reports._recover_abandonment((7, 1)))
                self.assertEqual(
                    self.store.eligibility(7, self.reporter.id, self.now).state, "ready"
                )

    async def test_close_continues_after_losing_summary_or_thread_and_strips_fields(self):
        report = await self.publish_report()
        contact = self.interaction(self.staff, self.channel, self.saved_summary)
        response = SimpleNamespace(status=404, reason="Not Found")
        self.saved_summary.edit.side_effect = self.discord.NotFound(response, "Unknown message")
        self.guild.get_thread = {}.get
        self.guild.fetch_channel = AsyncMock(
            side_effect=self.discord.NotFound(response, "Unknown channel")
        )
        await self.reports.close_report(contact, report, "   ", "    ")
        self.assertEqual(self.store.closures(), [])
        self.assertEqual(self.store.report_mirrors(7, 1), [])
        self.assertIsNone(self.dm_posts[-1].content)

    async def test_reply_form_reopen_invalidates_old_form_and_rechecks_permissions(self):
        report = await self.publish_report()
        contact = self.interaction(self.staff, self.channel, self.saved_summary)
        await self.reports.begin_staff_reply(contact)
        first = contact.response.send_modal.await_args.args[0]
        self.assertEqual(first.timeout, 10 * 60)
        await self.reports.begin_staff_reply(contact)
        form = contact.response.send_modal.await_args.args[0]
        self.assertNotEqual(first.token, form.token)
        del self.members[self.staff.id]
        form.body._value = "No longer authorized"
        await form.on_submit(contact)
        self.assertIsNone(self.reports._reply_lock(report))
        self.members[self.staff.id] = self.staff
        await self.reports.begin_staff_reply(contact)
        token = self.reports._reply_lock(report).token
        await self.reports.send_staff_reply(contact, report, token, "A Moderator", "   ")
        self.assertIsNone(self.reports._reply_lock(report))
        self.assertEqual(self.dm_posts, [])

    async def test_shortcut_and_reporter_reply_do_not_start_when_dm_router_is_unloaded(self):
        self.dm_router = None
        message = SimpleNamespace(id=301, delete=AsyncMock(), content="?report")
        channel = SimpleNamespace(
            id=28, permissions_for=lambda _: SimpleNamespace(manage_messages=True)
        )
        ctx = SimpleNamespace(
            guild=self.guild, author=self.reporter, message=message, channel=channel
        )
        self.assertEqual(await self.reports.shortcut(ctx), "unavailable")
        message.delete.assert_awaited_once()
        interaction = self.interaction(self.reporter, self.dm, message)
        await self.reports.intake.reply_button(interaction)
        self.assertIn("unavailable", interaction.response.send_message.await_args.args[0])
        self.assertEqual(self.dm_posts, [])

    async def test_dispatched_send_time_views_stop_and_global_routing_remains_registered(self):
        client = self.discord.Client(intents=self.discord.Intents.none())
        store = client._connection._view_store
        self.bot.add_view = client.add_view
        await self.reports.start()
        original_summary, original_dm = self.channel.send.side_effect, self.dm.send.side_effect

        async def send_summary(**kwargs):
            result = await original_summary(**kwargs)
            store.add_view(kwargs["view"], result.id)
            return result

        async def send_dm(content=None, **kwargs):
            result = original_dm(content, **kwargs)
            store.add_view(kwargs["view"], result.id)
            return result

        self.channel.send.side_effect = send_summary
        self.dm.send.side_effect = send_dm
        report = await self.publish_report()
        self.assertTrue(self.saved_summary.view.is_finished())
        contact = self.interaction(self.staff, self.channel, self.saved_summary)
        await self.reports.begin_staff_reply(contact)
        token = self.reports._reply_lock(report).token
        await self.reports.send_staff_reply(contact, report, token, "A Moderator", "A response")
        self.assertTrue(self.dm_posts[-1].view.is_finished())
        self.assertEqual(set(store.persistent_views), set(self.reports._views))
        await self.reports.stop()
        self.assertEqual(store.persistent_views, [])
        await client.close()

    async def test_close_archives_remaining_thread_after_summary_is_deleted(self):
        report = await self.publish_report()
        contact = self.interaction(self.staff, self.channel, self.saved_summary)
        response = SimpleNamespace(status=404, reason="Not Found")
        self.saved_summary.edit.side_effect = self.discord.NotFound(response, "Unknown message")
        await self.reports.close_report(contact, report, "", "private closure note")
        self.assertEqual(
            contact.followup.send.await_args.args[0], self.views.report_text("staff_close_unlogged")
        )
        self.thread.edit.assert_awaited_with(archived=True, locked=True)
        self.assertIn(
            "private closure note",
            [part.embeds[0].description.splitlines()[-1] for part in self.staff_posts],
        )
        self.assertEqual(self.store.closures(), [])

    def test_closure_scan_includes_newer_reports_when_many_older_ones_are_paused(self):
        for number in range(1, 52):
            self.store.reserve(7, 1000 + number, self.channel.id, self.now)
            self.store.accept(7, number, self.now)
            self.store.close((7, number), self.staff.id, self.now + number, outgoing="", note="")
        self.assertEqual([report["number"] for report in self.store.closures()], list(range(1, 52)))
