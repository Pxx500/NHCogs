import asyncio
import sqlite3
import unittest
from contextlib import ExitStack
from importlib import import_module
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests.harness import _operational_support
from tests.test_nhmoderation_cog import _OverviewEmbed, loaded_nhmoderation

_BOT_MEMBER = object()


class _AuditEmbed(_OverviewEmbed):
    def set_author(self, *, name, icon_url):
        self.author = SimpleNamespace(name=name, icon_url=icon_url)


def _channel(channel_id, *, private=True, send_messages=True, embed_links=True):
    return SimpleNamespace(
        id=channel_id,
        name="private-edit-log",
        permissions_for=lambda member: SimpleNamespace(
            view_channel=member is _BOT_MEMBER or not private,
            send_messages=send_messages, embed_links=embed_links,
        ),
        send=AsyncMock(return_value=SimpleNamespace(id=1, guild=SimpleNamespace(id=10),
                                                   channel=SimpleNamespace(id=channel_id))),
    )


class MessageEditAuditTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.module = stack.enter_context(loaded_nhmoderation())
        stack.enter_context(patch.object(self.module.discord, "Embed", _AuditEmbed))
        stack.enter_context(patch.object(self.module.discord.utils, "escape_markdown", str, create=True))
        self.destination, self.red_modlog = _channel(20), _channel(21)
        self.guild = SimpleNamespace(
            id=10, me=_BOT_MEMBER, default_role=object(),
            get_channel={20: self.destination, 21: self.red_modlog}.get,
        )
        self.bot = SimpleNamespace(cog_disabled_in_guild=AsyncMock(return_value=False), get_guild={10: self.guild}.get)
        self.subject = self.module.NHModeration(self.bot, _operational_support())
        self.subject.audit.outbox.open()
        self.addCleanup(self.subject.audit.outbox.close)
        self.settings = self.subject.config.guild(self.guild)
        self.before = SimpleNamespace(
            author=SimpleNamespace(
                bot=False, id=60, mention="<@60>", display_name="Test member",
                display_avatar=SimpleNamespace(url="https://example.test/avatar"),
            ),
            channel=SimpleNamespace(id=30, name="italian-general", mention="<#30>", parent_id=31),
            guild=self.guild, content="previous @everyone content", reference=None,
        )
        self.after = SimpleNamespace(id=40, content="current content", jump_url=(
            "https://discord.com/channels/10/30/40"
        ))
        self.guild.get_channel_or_thread = {30: self.before.channel}.get

    async def set_event(self, **overrides):
        await self.settings.set_raw(
            "audit_events", "message_edit", value={"enabled": True, "channel": 20} | overrides,
        )

    async def dispatch(self):
        await self.subject.on_audit_message_edit(self.before, self.after)
        await self.flush()

    async def flush(self):
        store = self.subject.audit.outbox
        with patch.object(store, "_clock", return_value=time() + 11):
            for route in store.schedule(set(), 2)[0]:
                await self.subject.audit._dispatch_message(*route)

    async def test_two_edits_make_one_post_after_restart_and_keep_both_comparisons(self):
        await self.set_event()
        await self.subject.on_audit_message_edit(self.before, self.after)
        self.before.content = self.after.content
        self.after.content = "final revision"
        await self.subject.on_audit_message_edit(self.before, self.after)
        self.destination.send.assert_not_awaited()
        self.subject.audit.outbox.close()
        self.subject = self.module.NHModeration(self.bot, _operational_support())
        self.subject.audit.outbox.open()
        self.addCleanup(self.subject.audit.outbox.close)
        await self.flush()
        self.destination.send.assert_awaited_once()
        description = self.destination.send.await_args.kwargs["embed"].description
        self.assertIn("**Before** previous @everyone content\n**After** current content", description)
        self.assertIn("**Before** current content\n**After** final revision", description)
        self.assertEqual(description.count(f"[#italian-general]({self.after.jump_url})"), 2)

    async def test_embed_shows_before_after_and_link_without_pings(self):
        await self.set_event(color=0x284456)
        await self.dispatch()
        self.destination.send.assert_awaited_once()
        kwargs = self.destination.send.await_args.kwargs
        embed = kwargs["embed"]
        rendered = " ".join((embed.description, *(field.value for field in embed.fields)))
        for expected in (self.before.content, self.after.jump_url, "60", "30"):
            self.assertIn(expected, rendered)
        self.assertIn(f"**Before** {self.before.content}\n**After** {self.after.content}", rendered)
        self.assertEqual(embed.color, 0x284456)
        self.assertEqual(embed.fields, [])
        self.assertEqual(rendered.count("<@60>"), 1)
        self.assertIn("(`60`)", rendered)
        self.assertEqual(
            embed.description.splitlines()[0],
            f"Message edited · <@60> (`60`) · [#italian-general]({self.after.jump_url})",
        )
        mentions = kwargs["allowed_mentions"]
        self.assertFalse(mentions.everyone or mentions.roles or mentions.users)
        self.red_modlog.send.assert_not_awaited()

    async def test_thread_name_cannot_close_the_message_link_early(self):
        self.before.channel.name = "builds [EU](test)"
        await self.set_event()
        await self.dispatch()
        header = self.destination.send.await_args.kwargs["embed"].description.splitlines()[0]
        self.assertTrue(header.endswith(r"[#builds \[EU\](test)](" + self.after.jump_url + ")"))

    async def test_destination_made_public_while_waiting_does_not_receive_queued_edit(self):
        await self.set_event()
        admission = import_module("NHCogs.discord_admission")
        gate = admission.for_bot(self.bot)
        occupied = asyncio.Event()
        release = asyncio.Event()

        async def hold():
            occupied.set()
            await release.wait()

        blocker = asyncio.create_task(gate.run_scoped(admission.Priority.AUDIT, ("messages", 20), hold))
        await occupied.wait()
        ready = asyncio.Event()
        original = gate.run_scoped

        async def enqueue(*args, **kwargs):
            ready.set()
            return await original(*args, **kwargs)

        try:
            with patch.object(gate, "run_scoped", enqueue):
                edit = asyncio.create_task(self.dispatch())
                await asyncio.wait_for(ready.wait(), 2)
                self.guild.get_channel = {20: _channel(20, private=False)}.get
                with self.assertLogs("red.NHModeration.audit", "WARNING") as logged:
                    release.set()
                    await asyncio.wait_for(edit, 2)
            self.guild.get_channel(20).send.assert_not_awaited()
            self.destination.send.assert_not_awaited()
            self.assertNotIn(self.before.content, str(logged.output))
        finally:
            release.set()
            await blocker

    async def test_missing_and_public_routes_do_not_disclose_content(self):
        with patch.object(
            self.module.modlog, "get_modlog_channel", AsyncMock(return_value=self.red_modlog),
            create=True,
        ) as red_lookup:
            for channel_id in (None, 123, 22):
                with self.subTest(channel_id=channel_id):
                    public = _channel(22, private=False)
                    original = self.guild.get_channel
                    self.guild.get_channel = {20: self.destination, 22: public}.get
                    await self.set_event(channel=channel_id)
                    with self.assertLogs("red.NHModeration.audit", "WARNING") as messages:
                        await self.dispatch()
                    self.assertIn("10", messages.output[0])
                    self.assertNotIn(self.before.content, messages.output[0])
                    self.assertNotIn(self.after.content, messages.output[0])
                    self.guild.get_channel = original
                    public.send.assert_not_awaited()
            red_lookup.assert_not_awaited()
        self.red_modlog.send.assert_not_awaited()
        self.destination.send.assert_not_awaited()

    async def test_embed_keeps_black_and_puts_custom_emoji_in_description(self):
        emoji = "<:audit:123456789012345678>"
        await self.set_event(color=0, emoji=emoji)
        await self.dispatch()
        embed = self.destination.send.await_args.kwargs["embed"]
        self.assertEqual(embed.color, 0)
        self.assertIn(emoji, embed.description)

    async def test_plaintext_keeps_link_and_disables_mentions(self):
        for embeds, embed_permission in ((False, True), (True, False)):
            with self.subTest(embeds=embeds, embed_permission=embed_permission):
                await self.set_event(embeds=embeds)
                self.destination = _channel(20, embed_links=embed_permission)
                self.guild.get_channel = {20: self.destination}.get
                await self.dispatch()
                content = self.destination.send.await_args.args[0]
                self.assertIn(self.before.content, content)
                self.assertIn(f"[#italian-general]({self.after.jump_url})", content)
                self.assertIn(f"**After** {self.after.content}", content)

    async def test_long_versions_share_space_and_keep_the_link(self):
        for embeds, limit in ((True, 4096), (False, 2000)):
            await self.set_event(embeds=embeds)
            for before, after in (("x" * 4000, "y" * 4000), ("", "y" * 3000), ("x" * 3000, "")):
                self.before.content, self.after.content = before, after
                await self.dispatch()
                sent = self.destination.send.await_args
                if embeds:
                    body = sent.kwargs["embed"].description
                    self.assertIn(self.after.jump_url, body)
                else:
                    body = sent.args[0]
                    self.assertIn(self.after.jump_url, body)
                self.assertLessEqual(len(body), limit)
                self.assertIn("x" * 700 if before else "**Before** No text", body)
                self.assertIn("y" * 700 if after else "**After** No text", body)
                if len(before) + len(after) > limit:
                    self.assertIn("…", body)
                else:
                    self.assertIn(before or after, body)

    async def test_suppresses_disabled_ignored_and_unchanged_edits(self):
        await self.dispatch()
        await self.set_event()
        await self.settings.set_raw("audit_ignored_channels", value=[31])
        await self.dispatch()
        await self.settings.set_raw("audit_ignored_channels", value=[30])
        await self.dispatch()
        await self.settings.clear_raw("audit_ignored_channels")
        await self.settings.set_raw("audit_ignored_users", value=[60])
        await self.dispatch()
        await self.settings.clear_raw("audit_ignored_users")
        self.before.author.bot = True
        await self.dispatch()
        self.before.author.bot = False
        self.bot.cog_disabled_in_guild.return_value = True
        await self.dispatch()
        self.bot.cog_disabled_in_guild.return_value = False
        self.after.content = self.before.content
        await self.dispatch()
        self.destination.send.assert_not_awaited()

    async def test_bot_option_allows_edit_to_empty_and_missing_send_permission_blocks(self):
        await self.set_event(bots=True)
        self.after.content = ""
        self.before.author.bot = True
        blocked = _channel(20, send_messages=False)
        self.guild.get_channel = {20: blocked}.get
        await self.dispatch()
        blocked.send.assert_not_awaited()
        self.guild.get_channel = {20: self.destination}.get
        await self.dispatch()
        self.destination.send.assert_awaited_once()

    async def test_long_emoji_edits_fit_discords_plain_text_limit(self):
        await self.set_event(embeds=False)
        self.before.content = "🐟" * 1500
        self.after.content = "🦈" * 1500
        await self.dispatch()
        content = self.destination.send.await_args.args[0]
        self.assertLessEqual(len(content.encode("utf-16-le")), 4000)
        self.assertIn("🐟", content)
        self.assertIn("🦈", content)
        self.assertIn(self.after.jump_url, content)

    async def test_color_change_preserves_an_accepted_private_edit(self):
        await self.set_event(color=0x284456)
        await self.subject.on_audit_message_edit(self.before, self.after)
        await self.set_event(color=0)
        await self.flush()
        self.destination.send.assert_awaited_once()
        self.assertEqual(self.destination.send.await_args.kwargs["embed"].color, 0x284456)

    async def test_storage_and_intake_failures_are_counted_without_message_text(self):
        await self.set_event()
        audit = self.subject.audit
        reporter = self.subject.report_operational_error = AsyncMock()
        with patch.object(audit.outbox, "collect", side_effect=sqlite3.OperationalError("database or disk is full")):
            await self.subject.on_audit_message_edit(self.before, self.after)
        self.assertEqual(audit.unaccepted[10], 1)
        self.assertIn("storage is full", str(reporter.await_args.kwargs["error"]))
        self.assertNotIn(self.before.content, str(reporter.await_args))
        with patch("NHCogs.nhmoderation.audit.MAX_INTAKE_HANDLERS", 0):
            await self.subject.on_audit_message_edit(self.before, self.after)
        self.assertEqual(audit.unaccepted[10], 2)
        await self.flush()
        self.destination.send.assert_not_awaited()

    async def test_dm_edit_during_storage_outage_skips_guild_diagnostics(self):
        audit = self.subject.audit
        audit._storage_offline = True
        dm = SimpleNamespace(id=123, guild=None)
        await self.subject.on_audit_message_edit(dm, dm)
        self.assertEqual(dict(audit.unaccepted), {})

    async def test_embed_permission_lost_before_sending_uses_plain_text_for_a_fitting_post(self):
        await self.set_event()
        await self.subject.on_audit_message_edit(self.before, self.after)
        self.destination = _channel(20, embed_links=False)
        self.guild.get_channel = {20: self.destination}.get
        await self.flush()
        self.destination.send.assert_awaited_once()
        body = self.destination.send.await_args.args[0]
        self.assertIn(self.before.content, body)
        self.assertIn(self.after.content, body)
        self.assertIn(self.after.jump_url, body)
