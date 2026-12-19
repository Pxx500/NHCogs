import asyncio
import importlib
import re
import sqlite3
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests.harness import _operational_support, _OverviewEmbed, moderator_context
from tests.test_nhmoderation_cog import loaded_nhmoderation


class _AuditEmbed(_OverviewEmbed):
    def set_author(self, *, name, icon_url):
        self.author = SimpleNamespace(name=name, icon_url=icon_url)

    def __len__(self):
        return len(self.description or "") + len(self.author.name)


class AuditAttributionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.module = stack.enter_context(loaded_nhmoderation())
        self.actions = SimpleNamespace(
            message_delete=object(), member_role_update=object(), member_update=object(),
            kick=object(), sticker_update=object(), thread_delete=object(), overwrite_update=object(),
        )
        stack.enter_context(patch.object(self.module.discord, "AuditLogAction", self.actions, create=True))
        stack.enter_context(patch.object(self.module.discord, "ChannelType", SimpleNamespace(private_thread=object()), create=True))
        stack.enter_context(patch.object(self.module.discord.utils, "utcnow", self.now, create=True))
        stack.enter_context(patch.object(self.module.discord, "Permissions", type("Permissions", (), {})))
        stack.enter_context(patch.object(self.module.discord, "abc", SimpleNamespace(GuildChannel=type("Channel", (), {})), create=True))
        stack.enter_context(patch.object(self.module.discord, "Embed", _AuditEmbed))
        stack.enter_context(patch.object(self.module.discord.utils, "format_dt", str, create=True))
        self.embed_links = False
        self.can_send = True
        self.channel = SimpleNamespace(id=20, send=AsyncMock(), mention="<#20>")
        self.bot_member = SimpleNamespace(
            id=50,
            guild_permissions=SimpleNamespace(view_audit_log=True, manage_guild=True),
        )
        self.channel.permissions_for = lambda member: SimpleNamespace(
            view_channel=member is self.bot_member, send_messages=self.can_send,
            embed_links=self.embed_links, view_audit_log=True,
        )
        self.guild = SimpleNamespace(
            id=10, me=self.bot_member, default_role=object(),
            get_channel={20: self.channel}.get, get_channel_or_thread={20: self.channel}.get,
            get_member=lambda _: None, audit_logs=self.audit_logs,
        )
        self.entries = []
        self.lookups = []
        self.subject = self.module.NHModeration(SimpleNamespace(
            cog_disabled_in_guild=AsyncMock(return_value=False), get_guild={10: self.guild}.get,
        ), _operational_support())
        await self.subject.history.initialize()
        self.subject.audit.outbox.open()
        self.addCleanup(self.subject.audit.outbox.close)
        self.channel.send.return_value = SimpleNamespace(id=99, channel=self.channel, guild=self.guild)

    async def flush_messages(self):
        store = self.subject.audit.outbox
        with patch.object(store, "_clock", return_value=time() + 11):
            for route in store.schedule(set(), 2)[0]:
                await self.subject.audit._dispatch_message(*route)

    @staticmethod
    def now():
        return datetime.now(timezone.utc)

    async def audit_logs(self, *, action, limit):
        self.lookups.append(action)
        yield_from = [entry for entry in self.entries if entry.action is action][:limit]
        for entry in yield_from:
            yield entry

    async def set_event(self, name):
        await self.subject.config.guild(self.guild).set_raw("audit_events", name, value={
            "enabled": True, "channel": self.channel.id,
        })

    async def test_readding_role_is_logged_when_matching_audit_entry_was_used(self):
        await self.set_event("user_change")
        role = SimpleNamespace(id=70)
        empty = SimpleNamespace(id=30, guild=self.guild, bot=False, roles=[])
        assigned = SimpleNamespace(id=30, guild=self.guild, bot=False, roles=[role])
        for audit_id, before, after in ((1001, empty, assigned), (1002, assigned, empty)):
            entry = SimpleNamespace(
                guild=self.guild, id=audit_id, action=self.actions.member_role_update,
                created_at=self.now(), target=before, user_id=40, reason="Synthetic change",
                before=SimpleNamespace(roles=before.roles), after=SimpleNamespace(roles=after.roles),
            )
            self.entries.insert(0, entry)
            await self.subject.on_audit_observed_entry(entry)
            await self.subject.on_audit_member_update(before, after)
        await self.subject.on_audit_member_update(empty, assigned)

        await self.flush_messages()
        await self.flush_messages()
        output = "\n".join(call.args[0] for call in self.channel.send.await_args_list)
        self.assertEqual(output.count("Added: <@&70>"), 2)
        self.assertEqual(output.count("Removed: <@&70>"), 1)
        self.assertEqual(output.count("<@40>"), 2)
        self.assertLess(output.index("Added:"), output.index("Removed:"))
        self.assertLess(output.index("Removed:"), output.rindex("Added:"))

    async def test_roles_and_onboarding_share_one_member_update_after_reload(self):
        await self.set_event("user_change")
        self.embed_links = True

        class Flags(self.module.discord.MemberFlags):
            def __init__(self, value):
                self.value = value

            def __iter__(self):
                for bit, name in ((2, "completed_onboarding"), (8, "started_onboarding"), (32, "started_home_actions")):
                    yield name, bool(self.value & bit)

        def member(flags, *roles):
            return SimpleNamespace(id=30, guild=self.guild, bot=False, mention="<@30>", flags=Flags(flags),
                                   roles=[SimpleNamespace(id=role) for role in roles])

        before, joined, final = member(8), member(10, 70, 71), member(42, 70, 71)
        await self.subject.on_audit_observed_entry(SimpleNamespace(
            guild=self.guild, id=100, action=self.actions.member_role_update, created_at=self.now(),
            target=before, user_id=30, reason=None, before=before, after=joined,
        ))
        start = int(time())
        with patch("NHCogs.nhmoderation.audit.time", return_value=start) as clock:
            await self.subject.on_audit_member_update(before, joined)
            clock.return_value += 1
            await self.subject.on_audit_member_update(joined, final)
        self.subject.audit.outbox.close()
        self.subject.audit.outbox.open()
        await self.flush_messages()
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.channel.send.await_args.kwargs["embed"].description.splitlines(), [
            "<@30> (30)",
            f"<t:{start}:T>–<t:{start + 1}:T> · **Member updated**",
            "Added: <@&70>, <@&71>",
            "Before: Flags: started onboarding",
            "After: Flags: completed onboarding, started onboarding, started home actions",
        ])

    async def test_member_edit_omits_self_attribution_but_keeps_reason_and_other_actors(self):
        await self.set_event("user_change")
        self.embed_links = True
        member = SimpleNamespace(id=30, guild=self.guild, bot=False, roles=[], mention="<@30>", nick="Mira")
        for actor, nick in ((30, "Mira 2"), (40, "Mira 3")):
            after = SimpleNamespace(**(vars(member) | {"nick": nick}))
            self.entries = [SimpleNamespace(
                guild=self.guild, id=100 + actor, action=self.actions.member_update, target=member,
                created_at=self.now(), user_id=actor, reason="Rename", before=member, after=after,
            )]
            await self.subject.on_audit_member_update(member, after)
            await self.flush_messages()
            embed = self.channel.send.await_args.kwargs["embed"]
            self.assertEqual(embed.description, "<@30> (30)")
            expected = {"Before": f"Nickname: {member.nick}", "After": f"Nickname: {nick}", "Reason": "Rename"}
            if actor != member.id:
                expected["Changed by"] = "<@40> (40)"
            self.assertEqual({field.name: field.value for field in embed.fields}, expected)
            member = after

    async def test_join_and_distinct_moderators_keep_one_member_heading_and_ordered_reasons(self):
        for kind in ("user_join", "user_change"):
            await self.set_event(kind)
        self.bot_member.guild_permissions.manage_guild = False
        member = SimpleNamespace(id=30, guild=self.guild, bot=False, roles=[], mention="<@30>", display_name="Test member",
                                 created_at=self.now(), joined_at=self.now())
        await self.subject.on_audit_member_join(member)
        for index, roles in enumerate(([70], [])):
            after = SimpleNamespace(**(vars(member) | {"roles": [SimpleNamespace(id=role) for role in roles]}))
            entry = SimpleNamespace(guild=self.guild, id=100 + index, action=self.actions.member_role_update,
                                    created_at=self.now(), target=member, user_id=40 + index, reason=f"reason-{index}",
                                    before=SimpleNamespace(roles=member.roles), after=SimpleNamespace(roles=after.roles))
            await self.subject.on_audit_observed_entry(entry)
            await self.subject.on_audit_member_update(member, after)
            member = after
        await self.flush_messages()
        self.channel.send.assert_awaited_once()
        body = self.channel.send.await_args.args[0]
        self.assertEqual(body.count("<@30>"), 1)
        self.assertEqual(body.count("Member updated"), 1)
        expected = ("Member joined", "Added: <@&70>", "<@40>", "reason-0", "Removed: <@&70>", "<@41>", "reason-1")
        positions = [body.index(label) for label in expected]
        self.assertEqual(positions, sorted(positions))

    async def test_large_change_uses_one_late_attribution_and_keeps_all_roles(self):
        await self.set_event("user_change")
        roles = [SimpleNamespace(id=100000000000000000 + index) for index in range(75)]
        before = SimpleNamespace(id=30, guild=self.guild, bot=False, roles=[])
        after = SimpleNamespace(**(vars(before) | {"roles": roles}))
        await self.subject.on_audit_member_update(before, after)
        self.assertEqual(self.lookups, [])
        self.entries = [SimpleNamespace(guild=self.guild, id=100, action=self.actions.member_role_update,
                                        created_at=self.now(), target=after, user_id=40, reason="large role change",
                                        before=before, after=after)]
        for _ in range(3):
            await self.flush_messages()
        posts = [call.args[0] for call in self.channel.send.await_args_list]
        self.assertEqual(len(posts), 3)
        self.assertEqual(self.lookups, [self.actions.member_role_update])
        for post in posts:
            self.assertIn("large role change", post)
            self.assertIn("<@40>", post)
            self.assertLessEqual(len(post), 2000)
        self.assertEqual([body for post in posts for body in re.findall(r"<@&(\d+)>", post)],
                         [str(role.id) for role in roles])

    async def test_late_ignored_actor_suppresses_every_part(self):
        await self.set_event("user_change")
        await self.subject.config.guild(self.guild).set_raw("audit_ignored_moderators", value=[40])
        before = SimpleNamespace(id=30, guild=self.guild, bot=False, roles=[])
        after = SimpleNamespace(**(vars(before) | {"roles": [SimpleNamespace(id=n) for n in range(70, 112)]}))
        await self.subject.on_audit_member_update(before, after)
        self.entries = [SimpleNamespace(guild=self.guild, id=100, action=self.actions.member_role_update,
                                        created_at=self.now(), target=after, user_id=40, reason="private moderation",
                                        before=before, after=after)]
        await self.flush_messages()
        self.channel.send.assert_not_awaited()
        self.assertEqual(self.subject.audit.outbox.schedule(set(), 2), ([], None))

    async def test_unknown_role_actor_keeps_change_with_an_ignore_list(self):
        await self.set_event("user_change")
        await self.subject.config.guild(self.guild).set_raw("audit_ignored_moderators", value=[777])
        before = SimpleNamespace(id=30, guild=self.guild, bot=False, roles=[])
        after = SimpleNamespace(**(vars(before) | {"roles": [SimpleNamespace(id=70)]}))
        for permitted in (False, True):
            with self.subTest(view_audit_log=permitted):
                self.bot_member.guild_permissions.view_audit_log = permitted
                await self.subject.on_audit_member_update(before, after)
                await self.flush_messages()
                self.channel.send.assert_awaited_once()
                self.assertIn("Added: <@&70>", self.channel.send.await_args.args[0])
                self.channel.send.reset_mock()

    async def test_unrelated_erasure_preserves_a_role_change_with_an_ignore_list(self):
        await self.set_event("user_change")
        await self.subject.config.guild(self.guild).set_raw("audit_ignored_moderators", value=[999])
        before = SimpleNamespace(id=30, guild=self.guild, bot=False, roles=[])
        after = SimpleNamespace(**(vars(before) | {"roles": [SimpleNamespace(id=70)]}))
        await self.subject.on_audit_member_update(before, after)
        await self.subject.red_delete_data_for_user(requester="user_strict", user_id=77)
        self.entries = [SimpleNamespace(
            id=1001, guild=self.guild, action=self.actions.member_role_update, created_at=self.now(),
            target=after, user_id=77, reason="private reason", before=before, after=after,
        )]
        await self.flush_messages()
        self.channel.send.assert_awaited_once()
        output = self.channel.send.await_args.args[0]
        self.assertIn("Added: <@&70>", output)
        self.assertNotIn("<@77>", output)
        self.assertNotIn("private reason", output)

    async def test_sealed_deletions_wait_for_their_active_moderator_lookups(self):
        await self.set_event("message_delete")
        author = SimpleNamespace(id=30, bot=False, mention="<@30>", display_name="Test member")
        source = SimpleNamespace(id=31, mention="<#31>")
        self.guild.get_channel_or_thread = {source.id: source}.get
        for ignored in ([], [777], [40]):
            with self.subTest(ignored=ignored):
                await self.subject.config.guild(self.guild).set_raw("audit_ignored_moderators", value=ignored)
                count = 0
                started = asyncio.Event()
                release = asyncio.Event()

                async def slow_lookup(*args, started=started, release=release):
                    nonlocal count
                    count += 1
                    if count == 5:
                        started.set()
                    await release.wait()
                    return SimpleNamespace(user_id=40)

                audit = self.subject.audit
                with patch.object(audit, "deletion_entry", slow_lookup):
                    listeners = [asyncio.create_task(self.subject.on_audit_message_delete(SimpleNamespace(
                        guild_id=10, channel_id=source.id, message_id=200+i,
                        cached_message=SimpleNamespace(author=author, channel=source, content=f"deleted {i}", attachments=[]),
                    ))) for i in range(5)]
                    try:
                        await asyncio.wait_for(started.wait(), 2)
                        route, = audit.outbox.schedule(set(), 2)[0]
                        dispatch = asyncio.create_task(audit._dispatch_message(*route))
                        done, _ = await asyncio.wait({dispatch}, timeout=0.1)
                    finally:
                        release.set()
                        await asyncio.gather(*listeners)
                    await dispatch
                    self.assertFalse(done, "publish raced a pending attribution")
                    if 40 in ignored:
                        self.channel.send.assert_not_awaited()
                    else:
                        self.channel.send.assert_awaited_once()
                        self.assertEqual(self.channel.send.await_args.args[0].count("<@40>"), 5)
                    self.channel.send.reset_mock()

    async def test_lookup_timeout_releases_pending_post(self):
        await self.set_event("message_delete")
        author = SimpleNamespace(id=30, bot=False, mention="<@30>", display_name="Test member")
        source = SimpleNamespace(id=31, mention="<#31>")
        self.guild.get_channel_or_thread = {source.id: source}.get
        cached = SimpleNamespace(author=author, channel=source, content="ordinary deletion", attachments=[])
        await self.subject.config.guild(self.guild).set_raw("audit_ignored_moderators", value=[777])
        lookup = AsyncMock(side_effect=asyncio.TimeoutError)
        with patch.object(self.subject.audit, "deletion_entry", lookup):
            await self.subject.on_audit_message_delete(SimpleNamespace(
                guild_id=10, channel_id=source.id, message_id=200, cached_message=cached,
            ))
        lookup.assert_awaited_once()
        await asyncio.wait_for(self.flush_messages(), 2)
        self.assertIn("ordinary deletion", self.channel.send.await_args.args[0])

    async def test_busy_optional_lookup_slots_keep_the_ninth_deletion(self):
        await self.set_event("message_delete")
        await self.subject.config.guild(self.guild).set_raw("audit_ignored_moderators", value=[777])
        author = SimpleNamespace(id=30, bot=False, mention="<@30>", display_name="Test member")
        source = SimpleNamespace(id=31, mention="<#31>")
        self.guild.get_channel_or_thread = {source.id: source}.get
        started = asyncio.Event()
        release = asyncio.Event()
        active = 0

        async def hold_lookup(*args):
            nonlocal active
            active += 1
            if active == 8:
                started.set()
            await release.wait()
            return SimpleNamespace(user_id=40)

        async def delete(index):
            message = SimpleNamespace(author=author, channel=source, content=f"deletion {index}", attachments=[])
            await self.subject.on_audit_message_delete(SimpleNamespace(
                guild_id=10, channel_id=source.id, message_id=200 + index, cached_message=message,
            ))

        with patch.object(self.subject.audit, "deletion_entry", hold_lookup):
            listeners = [asyncio.create_task(delete(i)) for i in range(8)]
            try:
                await asyncio.wait_for(started.wait(), 2)
                await asyncio.wait_for(delete(8), 2)
            finally:
                release.set()
                await asyncio.gather(*listeners)
        await self.flush_messages()
        await self.flush_messages()
        output = "\n".join(call.args[0] for call in self.channel.send.await_args_list)
        self.assertIn("deletion 8", output)
        self.assertEqual(output.count("<@40>"), 8)
        self.assertEqual(active, 8)

    async def test_restart_after_collecting_deletion_preserves_unknown_actor(self):
        await self.set_event("message_delete")
        await self.subject.config.guild(self.guild).set_raw("audit_ignored_moderators", value=[777])
        author = SimpleNamespace(id=30, bot=False, mention="<@30>", display_name="Test member")
        source = SimpleNamespace(id=31, mention="<#31>")
        self.guild.get_channel_or_thread = {source.id: source}.get
        cached = SimpleNamespace(author=author, channel=source, content="ordinary deletion", attachments=[])
        started = asyncio.Event()

        async def hold_lookup(*args):
            started.set()
            await asyncio.Event().wait()

        with patch.object(self.subject.audit, "deletion_entry", hold_lookup):
            listener = asyncio.create_task(self.subject.on_audit_message_delete(SimpleNamespace(
                guild_id=10, channel_id=source.id, message_id=200, cached_message=cached,
            )))
            try:
                await asyncio.wait_for(started.wait(), 2)
            finally:
                listener.cancel()
                await asyncio.gather(listener, return_exceptions=True)
        audit = self.subject.audit
        fresh = type(audit)(self.subject, audit.outbox._database.path.with_name("moderation.sqlite"))
        fresh.outbox.open()
        try:
            with patch.object(fresh.outbox, "_clock", return_value=time() + 11):
                route, = fresh.outbox.schedule(set(), 2)[0]
                await fresh._dispatch_message(*route)
        finally:
            fresh.outbox.close()
        self.assertIn("ordinary deletion", self.channel.send.await_args.args[0])
        self.assertNotIn("Deleted by", self.channel.send.await_args.args[0])

    async def test_bot_and_moderator_delete_same_authors_messages_in_one_channel(self):
        await self.set_event("message_delete")
        self.channel.permissions_for = lambda _: SimpleNamespace(
            view_channel=True, send_messages=True, embed_links=False, view_audit_log=True,
        )
        author = SimpleNamespace(id=30, bot=False, mention="<@30>", display_name="Test member")
        source = SimpleNamespace(id=31, mention="<#31>", permissions_for=self.channel.permissions_for)
        self.guild.get_channel_or_thread = {31: source}.get
        self.subject._mark_operational_recovered = AsyncMock()

        async def observe(actor, entry_id):
            entry = SimpleNamespace(
                id=entry_id, guild=self.guild, action=self.actions.message_delete,
                created_at=self.now(), target=author, user_id=actor, extra=SimpleNamespace(channel=source, count=1),
            )
            self.entries.insert(0, entry)
            await self.subject.on_audit_observed_entry(entry)

        async def deleted(message_id, content):
            message = SimpleNamespace(id=message_id, author=author, channel=source, content=content, attachments=[])
            await self.subject.on_audit_message_delete(SimpleNamespace(
                guild_id=10, channel_id=31, message_id=message_id, cached_message=message,
            ))
            await self.flush_messages()
            return self.channel.send.await_args.args[0]

        await self.subject._delete_moderated_message(
            SimpleNamespace(id=202, guild=self.guild, delete=AsyncMock()),
            "delete message without gallery media", self.module.DeletionReason.GALLERY,
        )
        await observe(50, 1001)
        self.assertNotIn("Deleted by", await deleted(201, "No known moderator yet"))
        await observe(40, 1002)
        self.lookups.clear()
        self.assertIn("Deleted by <@50> · Media required in this channel", await deleted(202, "Missing media"))
        self.assertIn("Deleted by <@40>", await deleted(203, "Manual removal"))
        self.assertEqual(self.lookups, [])

    async def test_slow_delete_keeps_the_message_without_guessing_an_actor_or_cancelling_the_request(self):
        await self.set_event("message_delete")
        author = SimpleNamespace(id=30, bot=False, mention="<@30>", display_name="Test member")
        source = SimpleNamespace(id=31, mention="<#31>")
        self.guild.get_channel_or_thread = {31: source}.get
        gate = self.module.for_bot(self.subject.bot)
        gate.deletions.WAIT = 0
        started = asyncio.Event()
        release = asyncio.Event()

        async def hold():
            started.set()
            await release.wait()

        message = SimpleNamespace(id=201, author=author, channel=source, content="Example", attachments=[], delete=hold)
        task = asyncio.create_task(gate.delete_message(self.module.Priority.ENFORCEMENT, message, reason=self.module.DeletionReason.FILTER))
        await started.wait()
        try:
            await self.subject.on_audit_message_delete(SimpleNamespace(
                guild_id=10, channel_id=31, message_id=201, cached_message=message,
            ))
            await self.flush_messages()
            output = self.channel.send.await_args.args[0]
            self.assertIn("Example", output)
            self.assertNotIn("Deleted by", output)
            self.assertEqual(self.lookups, [])
        finally:
            release.set()
            await task
        self.assertEqual(await gate.deletions.reason(201), "Blocked by the message filter")

    async def test_bulk_cleanup_explains_only_the_matching_batch_and_its_cached_details(self):
        await self.subject.config.guild(self.guild).set_raw("audit_events", "message_delete", value={
            "enabled": True, "channel": self.channel.id, "bulk": True, "individual": True,
        })
        self.channel.permissions_for = lambda _: SimpleNamespace(
            view_channel=True, send_messages=True, embed_links=False, view_audit_log=False,
        )
        source = SimpleNamespace(id=31, mention="<#31>", delete_messages=AsyncMock(),
                                 permissions_for=self.channel.permissions_for)
        self.guild.get_channel_or_thread = {31: source}.get
        author = SimpleNamespace(id=30, bot=False, mention="<@30>", display_name="Test member")
        cached = SimpleNamespace(id=201, author=author, channel=source, content="Example", attachments=[])
        gate = self.module.for_bot(self.subject.bot)
        await gate.delete_batch(self.module.Priority.BACKGROUND, source, [cached, SimpleNamespace(id=202)],
                                reason=self.module.DeletionReason.CLEANUP)
        for ids, expected in (({201, 203}, 0), ({202, 201}, 2)):
            self.channel.send.reset_mock()
            await self.subject.on_audit_bulk_delete(SimpleNamespace(
                guild_id=10, channel_id=31, message_ids=ids, cached_messages=[cached],
            ))
            await self.flush_messages()
            await self.flush_messages()
            output = "\n".join(call.args[0] for call in self.channel.send.await_args_list)
            self.assertEqual(output.count("Deleted by <@50> · Channel cleanup"), expected, output)

    async def test_temporary_message_expiry_requires_a_successful_delete(self):
        command_reply = importlib.import_module("NHCogs.command_reply")
        bot = self.subject.bot
        message = SimpleNamespace(id=11, delete=AsyncMock())
        await self.module.expire_message(bot, message, 0)
        message.delete.assert_awaited_once_with()
        deletions = self.module.for_bot(bot).deletions
        self.assertEqual(await deletions.reason(11), "Temporary message removed")
        missing = SimpleNamespace(id=12, delete=AsyncMock(side_effect=command_reply.discord.NotFound()))
        await self.module.expire_message(bot, missing, 0)
        self.assertIsNone(await deletions.reason(12))

    async def test_uncached_public_deletion_shows_the_reason_and_honors_ignored_actor(self):
        config = self.subject.config.guild(self.guild)
        await config.set_raw("audit_events", "message_delete", value={
            "enabled": True, "channel": self.channel.id, "cached_only": False,
        })
        self.channel.permissions_for = lambda _: SimpleNamespace(
            view_channel=True, send_messages=True, embed_links=False, view_audit_log=False,
        )
        self.guild.get_channel_or_thread = {31: SimpleNamespace(
            id=31, mention="<#31>", permissions_for=self.channel.permissions_for,
        )}.get
        for message_id, ignored in ((201, []), (202, [50])):
            await config.set_raw("audit_ignored_moderators", value=ignored)
            await self.module.for_bot(self.subject.bot).delete_message(
                self.module.Priority.ENFORCEMENT, SimpleNamespace(id=message_id, delete=AsyncMock()), reason=self.module.DeletionReason.AUTOMOD,
            )
            await self.subject.on_audit_message_delete(SimpleNamespace(
                guild_id=10, channel_id=31, message_id=message_id, cached_message=None,
            ))
            await self.flush_messages()
        self.channel.send.assert_awaited_once()
        output = self.channel.send.await_args.args[0]
        self.assertIn("Deleted by <@50> · Automated moderation", output)
        self.assertIn("`201`", output)
        self.assertEqual(self.lookups, [])

    async def test_delete_uses_only_the_matching_source_and_a_fresh_audit_count(self):
        await self.set_event("message_delete")
        author = SimpleNamespace(id=30, bot=False, mention="<@30>", display_name="Test member")
        first = SimpleNamespace(id=31, mention="<#31>")
        second = SimpleNamespace(id=32, mention="<#32>")
        self.guild.get_channel_or_thread = {first.id: first, second.id: second}.get
        entry = SimpleNamespace(
            id=1001, guild=self.guild, action=self.actions.message_delete,
            created_at=self.now(), target=author, user_id=40, extra=SimpleNamespace(channel=first, count=1),
        )
        self.entries.insert(0, entry)
        await self.subject.on_audit_observed_entry(entry)

        async def delete(source, message_id):
            cached = SimpleNamespace(author=author, channel=source, content="Synthetic old text", attachments=[])
            await self.subject.on_audit_message_delete(SimpleNamespace(
                guild_id=10, channel_id=source.id, message_id=message_id, cached_message=cached,
            ))
            await self.flush_messages()

        await delete(second, 201)
        await delete(first, 202)
        await delete(first, 203)
        entry.extra.count = 2
        await delete(first, 204)
        messages = [call.args[0] for call in self.channel.send.await_args_list]
        self.assertEqual(["<@40>" in message for message in messages], [False, True, False, True])
        self.assertEqual(messages[0].count("<@30>"), 1)
        self.assertIn("(`30`)", messages[0])
        self.assertNotIn("201", messages[0])

    async def test_uncached_deletion_keeps_the_only_message_identifier(self):
        await self.subject.config.guild(self.guild).set_raw("audit_events", "message_delete", value={
            "enabled": True, "channel": self.channel.id, "cached_only": False,
        })
        source = SimpleNamespace(id=31, mention="<#31>")
        self.guild.get_channel_or_thread = {source.id: source}.get
        await self.subject.on_audit_message_delete(SimpleNamespace(
            guild_id=10, channel_id=source.id, message_id=201, cached_message=None,
        ))
        await self.flush_messages()
        output = self.channel.send.await_args.args[0]
        self.assertIn("<#31>", output)
        self.assertIn("`201`", output)
        self.assertIn("not cached", output)

    async def test_public_delete_route_only_copies_public_source_messages(self):
        await self.set_event("message_delete")
        self.channel.permissions_for = lambda _: SimpleNamespace(
            view_channel=True, send_messages=True, embed_links=False, view_audit_log=False,
        )
        author = SimpleNamespace(id=30, bot=False, mention="<@30>", display_name="Test member")
        thread_type = object()
        with patch.object(self.module.discord, "ChannelType", SimpleNamespace(private_thread=thread_type), create=True):
            for source_id, visible, kind in ((31, True, None), (32, False, None), (33, True, thread_type)):
                source = SimpleNamespace(id=source_id, type=kind, mention=f"<#{source_id}>",
                                         permissions_for=lambda _, allowed=visible: SimpleNamespace(view_channel=allowed))
                self.guild.get_channel_or_thread = {source_id: source}.get
                message = SimpleNamespace(author=author, channel=source, content=f"source {source_id}", attachments=[])
                await self.subject.on_audit_message_delete(SimpleNamespace(
                    guild_id=10, channel_id=source_id, message_id=200, cached_message=message,
                ))
                await self.flush_messages()
        self.channel.send.assert_awaited_once()
        self.assertIn("source 31", self.channel.send.await_args.args[0])

    async def test_public_channel_deletion_uses_its_last_known_visibility(self):
        await self.set_event("channel_delete")
        self.channel.permissions_for = lambda _: SimpleNamespace(
            view_channel=True, send_messages=True, embed_links=False, view_audit_log=False,
        )
        with (patch.object(self.actions, "channel_delete", object(), create=True),
              patch.object(self.module.discord, "ChannelType", SimpleNamespace(private_thread=object()), create=True)):
            for source_id, visible in ((31, True), (32, False)):
                source = SimpleNamespace(
                    id=source_id, guild=self.guild, name=f"room-{source_id}", mention=f"<#{source_id}>", type="text",
                    permissions_for=lambda _, allowed=visible: SimpleNamespace(view_channel=allowed),
                )
                await self.subject.on_audit_channel_delete(source)
                await self.flush_messages()
        self.channel.send.assert_awaited_once()
        self.assertIn("room-31", self.channel.send.await_args.args[0])

    async def test_command_batches_keep_callers_and_respect_destination_visibility(self):
        await self.set_event("commands_used")
        self.guild.owner_id = 1
        self.subject.bot.is_owner = AsyncMock(return_value=False)
        self.subject.bot.is_admin = AsyncMock(return_value=False)
        self.subject.bot.is_mod = AsyncMock(return_value=True)
        requires = SimpleNamespace(privilege_level=SimpleNamespace(name="MOD"))
        with patch.object(self.module.discord, "ChannelType", SimpleNamespace(private_thread=object()), create=True):
            for embeds, public in ((True, True), (False, True), (True, False), (False, False)):
                with self.subTest(embeds=embeds, public=public):
                    self.channel.send.reset_mock()
                    self.channel.permissions_for = lambda member, visible=public, rich=embeds: SimpleNamespace(
                        view_channel=visible or member is self.bot_member, send_messages=True, embed_links=rich,
                    )
                    for uid, command in ((30, "ban"), (30, "kick"), (31, "unban")):
                        await self.subject.on_audit_command(SimpleNamespace(
                            guild=self.guild, channel=self.channel,
                            author=SimpleNamespace(id=uid, display_name=f"Mod {uid}", bot=False),
                            command=SimpleNamespace(qualified_name=command, requires=requires),
                            message=SimpleNamespace(content=f"!{command} private-argument"),
                        ))
                    await self.flush_messages()
                    self.channel.send.assert_awaited_once()
                    call = self.channel.send.await_args
                    body = call.kwargs["embed"].description if embeds else call.args[0]
                    self.assertEqual(body.count("<@30>"), 1)
                    self.assertEqual(body.count("<@31>"), 1)
                    expected = ("<@30>", "ban", "kick", "<@31>", "unban")
                    positions = [body.index(label) for label in expected]
                    self.assertEqual(positions, sorted(positions))
                    self.assertEqual("private-argument" in body, not public)

    async def test_report_command_stays_out_of_command_audit_intake(self):
        ctx = SimpleNamespace(guild=self.guild, command=SimpleNamespace(qualified_name="report"))
        with patch.object(self.subject.audit, "event", new_callable=AsyncMock) as event:
            await self.subject.on_audit_command(ctx)
        event.assert_not_called()

    async def test_public_log_warns_when_its_scope_changes(self):
        self.channel.permissions_for = lambda _: SimpleNamespace(view_channel=True)
        ctx = SimpleNamespace(bot=SimpleNamespace(), guild=self.guild, send=AsyncMock())
        await self.subject.config.guild(self.guild).set_raw("audit_events", "message_delete", value={"channel": 20})
        for command, args, warned in (
            (self.subject.nhmod_audit_toggle, (True, "message_delete"), True),
            (self.subject.nhmod_audit_delete_bulk, (True,), True),
            (self.subject.nhmod_audit_delete_bulk, (True,), False),
            (self.subject.nhmod_audit_embeds, (False, "message_delete"), False),
            (self.subject.nhmod_audit_toggle, (False, "message_delete"), False),
            (self.subject.nhmod_audit_delete_bulk, (False,), False),
        ):
            with self.subTest(command=command.name, args=args):
                await command.callback(self.subject, ctx, *args)
                self.assertEqual("public log" in ctx.send.await_args.args[0], warned)

    async def test_invite_code_only_appears_in_private_logs(self):
        await self.set_event("invite_created")
        invite = SimpleNamespace(guild=self.guild, channel=self.channel, code="synthetic-code", inviter=None)
        with (patch.object(self.module.discord, "Guild", type(self.guild), create=True),
              patch.object(self.module.discord, "ChannelType", SimpleNamespace(private_thread=object()), create=True)):
            for public in (True, False):
                self.channel.permissions_for = lambda member, visible=public: SimpleNamespace(
                    view_channel=visible or member is self.bot_member, send_messages=True, embed_links=False,
                )
                await self.subject.on_audit_invite_create(invite)
                await self.flush_messages()
                output = self.channel.send.await_args.args[0]
                self.assertIn(self.channel.mention, output)
                self.assertEqual(invite.code in output, not public)

    async def test_member_and_voice_logs_match_audit_attribute_changes(self):
        await self.set_event("voice_change")
        await self.set_event("user_change")
        member = SimpleNamespace(
            id=30, guild=self.guild, bot=False, roles=[], mention="<@30>", nick="Earlier",
        )
        self.entries = [SimpleNamespace(
            id=1001, guild=self.guild, action=self.actions.member_update, target=member,
            created_at=self.now(), user_id=40, reason="Mute requested",
            before=SimpleNamespace(mute=False), after=SimpleNamespace(mute=True),
        )]
        source = SimpleNamespace(id=32, mention="<#32>")
        before = SimpleNamespace(channel=None, mute=False, deaf=False)
        connected = SimpleNamespace(channel=source, mute=False, deaf=False)
        await self.subject.on_audit_voice_state_update(member, before, connected)
        await self.flush_messages()
        self.assertEqual(self.lookups, [])
        await self.subject.on_audit_voice_state_update(
            member, connected, SimpleNamespace(channel=source, mute=True, deaf=False),
        )
        await self.flush_messages()
        await self.subject.on_audit_member_update(member, SimpleNamespace(**(vars(member) | {"nick": "New"})))
        await self.flush_messages()
        messages = [call.args[0] for call in self.channel.send.await_args_list]
        self.assertEqual(["<@40>" in message for message in messages], [False, True, False])

    async def test_join_only_attributes_a_verified_counter_increment_and_reports_lookup_failure(self):
        await self.set_event("user_join")
        self.embed_links = True
        member = SimpleNamespace(
            id=30, guild=self.guild, mention="<@30>", display_name="Test member",
            created_at=self.now(), joined_at=self.now(), display_avatar=SimpleNamespace(url=None),
        )
        self.guild.features = ["VANITY_URL"]
        self.guild.invites = AsyncMock(side_effect=[[], [], [], OSError("Temporary network failure")])
        self.guild.vanity_invite = AsyncMock(side_effect=[
            SimpleNamespace(code="synthetic", uses=23, inviter=None),
            SimpleNamespace(code="synthetic", uses=23, inviter=None),
            SimpleNamespace(code="synthetic", uses=24, inviter=None),
            SimpleNamespace(code="synthetic", uses=24, inviter=None),
        ])
        self.subject.report_operational_error = AsyncMock()
        for _ in range(3):
            await self.subject.on_audit_member_join(member)
            await self.flush_messages()
        messages = [call.kwargs["embed"] for call in self.channel.send.await_args_list]
        self.assertEqual([any(field.name == "Invite code" for field in embed.fields) for embed in messages],
                         [False, False, True])
        await self.subject.on_audit_member_join(member)
        await self.flush_messages()
        self.assertEqual(self.subject.audit.unaccepted[10], 0)
        self.assertEqual(self.guild.invites.await_count, 4)
        self.assertEqual(self.channel.send.await_count, 4)
        self.subject.report_operational_error.assert_awaited_once()

    async def test_restart_during_invite_lookup_keeps_the_member_join(self):
        await self.set_event("user_join")
        await self.subject.config.guild(self.guild).set_raw("audit_ignored_moderators", value=[40])
        self.embed_links = True
        member = SimpleNamespace(id=30, guild=self.guild, mention="<@30>", display_name="Test member",
                                 created_at=self.now(), joined_at=self.now())
        entered = asyncio.Event()
        release = asyncio.Event()

        async def invites():
            entered.set()
            await release.wait()
            return []

        self.guild.features = []
        self.guild.invites = invites
        listener = asyncio.create_task(self.subject.on_audit_member_join(member))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            store = self.subject.audit.outbox
            listener.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await listener
            restarted = type(store)(store._database.path, clock=lambda: time() + 11)
            try:
                restarted.open()
                (_, _, nonce), = restarted.schedule(set(), 2)[0]
                record, = restarted.inspect(nonce)["events"]
                self.assertEqual((record["kind"], record["subject"]), ("user_join", member.id))
                with patch.object(self.subject.audit, "outbox", restarted):
                    await self.subject.audit._dispatch_message(self.guild.id, self.channel.id, nonce)
                self.channel.send.assert_awaited_once()
                self.assertIn("<@30>", self.channel.send.await_args.kwargs["embed"].description)
            finally:
                restarted.close()
        finally:
            release.set()
            await asyncio.gather(listener, return_exceptions=True)

    async def test_queue_overview_reports_intake_count_while_storage_is_unavailable(self):
        audit = self.subject.audit
        audit.unaccepted[self.guild.id] = 3
        ctx = moderator_context(guild=self.guild, channel=self.channel, send=AsyncMock())
        for offline in (True, False):
            with self.subTest(startup_failure=offline), patch.object(audit, "_storage_offline", offline), patch.object(
                audit.outbox, "guild_status", side_effect=sqlite3.OperationalError("private diagnostic")
            ) as query:
                await self.subject.nhmod_audit_queue.callback(self.subject, ctx)
                self.assertEqual(query.call_count, int(not offline))
                reply = ctx.send.await_args.args[0]
                self.assertIn("storage is unavailable", reply)
                self.assertIn("Events not accepted since reload: 3", reply)
                self.assertNotIn("Waiting posts: 0", reply)
                self.assertNotIn("private diagnostic", reply)

    async def test_queue_overview_is_private_guild_scoped_and_contains_counts_only(self):
        store = self.subject.audit.outbox
        store.append(10, 20, time(), {"description": "private sample"})
        store.append(11, 21, time(), {"description": "other server"})
        ctx = moderator_context(guild=self.guild, channel=self.channel, send=AsyncMock())
        await self.subject.nhmod_audit_queue.callback(self.subject, ctx)
        reply = ctx.send.await_args.args[0]
        self.assertIn("Waiting posts: 1", reply)
        self.assertIn("Awaiting delivery confirmation: 0", reply)
        self.assertNotIn("private sample", reply)
        self.assertNotIn("other server", reply)
        self.channel.permissions_for = lambda _: SimpleNamespace(view_channel=True)
        with self.assertRaises(self.module.commands.UserFeedbackCheckFailure):
            await self.subject.nhmod_audit_queue.callback(self.subject, ctx)
        ctx.send.assert_awaited_once()

    async def test_edit_received_during_send_denial_only_logs_a_sanitized_warning(self):
        await self.set_event("message_edit")
        self.can_send = False
        self.subject.report_operational_error = AsyncMock()
        before = SimpleNamespace(guild=self.guild, author=SimpleNamespace(id=30, bot=False),
                                 channel=self.channel, content="private original")
        after = SimpleNamespace(id=40, content="private revision")
        with self.assertLogs("red.NHModeration.audit", level="WARNING") as messages:
            await self.subject.on_audit_message_edit(before, after)
        self.assertIn("Skipped message edit audit", messages.output[0])
        self.assertNotIn(before.content, str(messages.output))
        self.assertNotIn(after.content, str(messages.output))
        self.subject.report_operational_error.assert_not_awaited()
        self.assertEqual(self.subject.audit.outbox.guild_status(self.guild.id)[0], 0)

    async def test_role_change_received_during_send_denial_retries_and_reports_once(self):
        await self.set_event("user_change")
        audit = self.subject.audit
        self.can_send = False
        self.subject.report_operational_error = AsyncMock()
        await self.subject.on_audit_member_update(
            SimpleNamespace(id=30, guild=self.guild, bot=False, roles=[]),
            SimpleNamespace(id=30, guild=self.guild, bot=False, roles=[SimpleNamespace(id=70)]),
        )
        self.assertEqual(audit.outbox.guild_status(self.guild.id)[0], 1)
        start = time() + 11
        with patch.object(audit.outbox, "_clock", return_value=start) as clock:
            route, = audit.outbox.schedule(set(), 1)[0]
            await audit.publisher._send(*route)
            await asyncio.sleep(0)
            self.subject.report_operational_error.assert_awaited_once()
            self.assertIn("permission", str(self.subject.report_operational_error.await_args.kwargs["error"]))
            self.channel.send.assert_not_awaited()
            self.can_send = True
            clock.return_value += 2
            self.assertEqual(audit.outbox.schedule(set(), 1)[0], [route])
            await audit.publisher._send(*route)
        self.channel.send.assert_awaited_once()
        self.assertIn("Added: <@&70>", self.channel.send.await_args.args[0])
        self.assertEqual(audit.outbox.guild_status(self.guild.id)[0], 0)

    async def test_pending_role_batch_retries_guild_and_destination_permissions(self):
        await self.set_event("user_change")
        delivery = self.subject.audit.outbox
        await self.subject.on_audit_member_update(
            SimpleNamespace(id=30, guild=self.guild, bot=False, roles=[]),
            SimpleNamespace(id=30, guild=self.guild, bot=False, roles=[SimpleNamespace(id=70)]),
        )
        with patch.object(delivery, "_clock", return_value=time() + 11):
            route = delivery.schedule(set(), 1)[0][0]
            self.subject.bot.get_guild = lambda _: None
            with self.assertRaises(ConnectionError):
                await self.subject.audit._dispatch_message(*route)
            self.subject.bot.get_guild = {10: self.guild}.get
            self.can_send = False
            with self.assertRaises(PermissionError):
                await self.subject.audit._dispatch_message(*route)
            self.channel.send.assert_not_awaited()
            self.can_send = True
            await self.subject.audit._dispatch_message(*route)
            self.assertEqual(self.channel.send.await_args.kwargs["nonce"], route[2])
            self.assertEqual(delivery.schedule(set(), 1), ([], None))

    async def test_missing_destination_alert_is_throttled_and_recovers(self):
        await self.set_event("voice_change")
        self.subject.report_operational_error = AsyncMock()
        self.subject._mark_operational_recovered = AsyncMock()
        member = SimpleNamespace(id=30, guild=self.guild, bot=False, mention="<@30>")
        before = SimpleNamespace(channel=None, mute=False, deaf=False)
        after = SimpleNamespace(channel=SimpleNamespace(id=32, mention="<#32>"), mute=False, deaf=False)
        self.guild.get_channel = lambda _: None
        for _ in range(2):
            await self.subject.on_audit_voice_state_update(member, before, after)
        self.subject.report_operational_error.assert_awaited_once()
        self.channel.send.assert_not_awaited()

        self.guild.get_channel = {20: self.channel}.get
        for _ in range(2):
            await self.subject.on_audit_voice_state_update(member, before, after)
            await self.flush_messages()
        self.subject._mark_operational_recovered.assert_awaited_once_with(self.guild, "route voice_change audit")
        self.assertEqual(self.channel.send.await_count, 2)

    async def test_raw_thread_ignores_thread_or_parent_category(self):
        await self.set_event("thread_delete")
        parent = SimpleNamespace(id=32, category_id=34)
        self.guild.get_channel = {20: self.channel, parent.id: parent}.get
        settings = self.subject.config.guild(self.guild)
        payload = SimpleNamespace(guild_id=10, parent_id=parent.id, thread_id=33, thread_type="public_thread")
        for ignored in (33, 32, 34):
            await settings.set_raw("audit_ignored_channels", value=[ignored])
            await self.subject.on_audit_thread_delete(payload)
        self.channel.send.assert_not_awaited()

        await settings.set_raw("audit_ignored_channels", value=[])
        await self.subject.on_audit_thread_delete(payload)
        await self.flush_messages()
        self.channel.send.assert_awaited_once()

    async def test_tag_only_sticker_change_and_ignored_actor(self):
        await self.set_event("stickers_change")
        before = SimpleNamespace(id=32, name="Synthetic sticker", emoji="🐟", description="Synthetic")
        after = SimpleNamespace(**(vars(before) | {"emoji": "🌵", "url": "https://example.test/sticker"}))
        self.entries = [SimpleNamespace(
            id=1001, guild=self.guild, action=self.actions.sticker_update, target=after,
            created_at=self.now(), user_id=40, reason=None,
            before=SimpleNamespace(emoji=before.emoji), after=SimpleNamespace(emoji=after.emoji),
        )]
        await self.subject.on_audit_sticker_update(self.guild, [before], [after])
        await self.flush_messages()
        self.assertIn("Sticker updated", self.channel.send.await_args.args[0])
        self.assertIn("Tags: 🌵", self.channel.send.await_args.args[0])
        self.assertIn("<@40>", self.channel.send.await_args.args[0])
        await self.subject.config.guild(self.guild).set_raw("audit_ignored_moderators", value=[40])
        await self.subject.on_audit_sticker_update(self.guild, [before], [after])
        self.channel.send.assert_awaited_once()

    async def test_ban_after_remove_suppresses_leave(self):
        await self.set_event("user_left")
        member = SimpleNamespace(id=30, guild=self.guild)
        ready = asyncio.Event()
        wait_for = asyncio.wait_for

        async def watch(waiter, *, timeout):
            ready.set()
            return await wait_for(waiter, timeout=timeout)

        with patch("NHCogs.nhmoderation.audit.asyncio.wait_for", watch):
            leave = asyncio.create_task(self.subject.on_audit_member_remove(member))
            await wait_for(ready.wait(), timeout=1)
            await self.subject.on_audit_member_ban(self.guild, member)
            await leave
        self.channel.send.assert_not_awaited()
