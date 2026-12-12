import asyncio
import sqlite3
import threading
import unittest
from contextlib import closing
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests.test_discord_admission import delivery
from tests.test_nhmoderation_cog import loaded_nhmoderation


class AuditOutboxTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        fixture = loaded_nhmoderation()
        fixture.__enter__()
        self.addCleanup(fixture.__exit__, None, None, None)
        self.module = import_module("NHCogs.nhmoderation.audit_outbox")
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "audit.sqlite"
        self.now = 1000.0
        self.open()

    def open(self):
        self.store = self.module.AuditOutbox(self.path, clock=lambda: self.now)
        self.store.open()
        self.addCleanup(self.store.close)

    def append(self, *, guild=1, channel=2, content="private edit"):
        return self.store.append(guild, channel, self.now, {"description": content})

    def test_member_flags_keep_reversals_gaps_and_attribution_boundaries(self):
        def change(before, after, *, subject=30, actor=40, reason="review"):
            member = f"<@{subject}> ({subject})"
            return {"kind": "user_change", "subject": subject, "at": self.now, "details": {
                "title": "Member updated", "member_label": member, "description": member,
                "flag_transition": [before, after],
                "fields": [("Before", str(before)), ("After", str(after)),
                           ("Changed by", f"<@{actor}>"), ("Reason", reason)],
            }}

        first = change(0, 1)
        for following in (change(1, 2), change(4, 6), change(1, 3, actor=41), change(1, 3, reason="second")):
            with self.subTest(following=following):
                body = self.module.render_descriptions([first, following])
                self.assertEqual(body.count("Before:"), 2)
                self.assertEqual(body.count("Changed by:"), 2)
                self.assertEqual(body.count("Reason:"), 2)
        separate = self.module.render_descriptions([first, change(1, 3, subject=31), change(3, 7)])
        self.assertEqual(separate.count("Member updated"), 3)
        self.assertEqual(separate.count("Before:"), 3)

    def test_lost_reply_and_restart_reuse_original_nonce(self):
        nonce = self.append()
        first = self.store.begin_attempt(nonce)
        self.assertEqual(first.payload, {"description": "private edit"})
        self.store.close()
        self.open()
        self.now += 1
        self.assertEqual(self.store.begin_attempt(nonce), first)
        self.assertTrue(self.store.confirm(1, 2, nonce))
        self.assertIsNone(self.store.begin_attempt(nonce))
        self.assertFalse(self.store.confirm(1, 2, nonce))

    def test_old_ambiguous_part_is_held_once_and_later_send_can_proceed(self):
        first = self.append()
        second = self.append(content="next")
        third = self.append(channel=3, content="other channel")
        self.assertIsNone(self.store.begin_attempt(second))
        attempted = self.store.begin_attempt(first)
        self.assertEqual(self.store.begin_attempt(third).channel_id, 3)
        self.now += self.module.NONCE_RETRY_SECONDS
        with self.assertRaises(self.module.UnconfirmedDelivery):
            self.store.begin_attempt(first)
        self.assertIsNone(self.store.begin_attempt(first))
        self.assertEqual(self.store.begin_attempt(second).payload["description"], "next")
        self.assertFalse(self.store.confirm(99, 2, first))
        self.assertFalse(self.store.confirm(1, 99, first))
        self.assertTrue(self.store.confirm(1, 2, attempted.nonce))

    async def test_publisher_finishes_uncertain_posts_without_operator_action(self):
        acknowledged = self.append(channel=7)
        expired = self.append(channel=8)
        for nonce in (acknowledged, expired):
            self.store.begin_attempt(nonce)
        self.store.close()
        self.open()
        self.now += self.module.NONCE_RETRY_SECONDS + 1
        following = self.append(channel=7, content="another event")
        confirmed = asyncio.Event()
        cleaned = asyncio.Event()
        sent = []

        async def send(part):
            sent.append(part.nonce)
            return SimpleNamespace(id=1, guild=SimpleNamespace(id=1), channel=SimpleNamespace(id=part.channel_id))

        async def dispatch(guild_id, channel_id, nonce):
            await self.store.deliver(nonce, send)
            if nonce == following:
                confirmed.set()

        async def report(guild_id, detail):
            if "expired" in detail:
                cleaned.set()

        publisher = self.module.AuditPublisher(self.store, dispatch, report)
        worker = asyncio.create_task(publisher.run())
        try:
            await asyncio.wait_for(confirmed.wait(), 2)
            receipt = SimpleNamespace(nonce=acknowledged, guild=SimpleNamespace(id=1), channel=SimpleNamespace(id=7),
                                      author=SimpleNamespace(id=42), webhook_id=None)
            self.assertTrue(await self.store.confirm_message(receipt, 42))
            self.now = 1000 + self.module.RETENTION_SECONDS
            publisher.wake()
            await asyncio.wait_for(cleaned.wait(), 2)
            self.assertEqual(self.store.guild_status(1), (0, 0, 0, 0))
            self.assertFalse(self.store.confirm(1, 8, expired))
            self.assertEqual(sent, [following])
        finally:
            publisher.stop()
            await asyncio.wait_for(worker, 2)

    def test_expiry_runs_from_intake_including_unsent_and_held_content(self):
        held = self.append()
        self.store.begin_attempt(held)
        self.now += self.module.NONCE_RETRY_SECONDS
        with self.assertRaises(self.module.UnconfirmedDelivery):
            self.store.begin_attempt(held)
        unsent = self.append()
        self.store.close()
        self.open()
        self.now = 1000.0 + self.module.RETENTION_SECONDS
        self.assertEqual(self.store.expire(), {1: 1})
        self.assertFalse(self.store.confirm(1, 2, held))
        self.assertIsNotNone(self.store.begin_attempt(unsent))
        self.now += self.module.NONCE_RETRY_SECONDS
        self.assertEqual(self.store.expire(), {1: 1})
        self.assertIsNone(self.store.begin_attempt(unsent))

    async def test_gateway_confirmation_requires_bot_author_guild_channel_and_attempt(self):
        nonce = self.append()
        own = SimpleNamespace(nonce=nonce, author=SimpleNamespace(id=40),
                              guild=SimpleNamespace(id=1), channel=SimpleNamespace(id=2), webhook_id=None)
        self.assertFalse(await self.store.confirm_message(own, 40))
        self.store.begin_attempt(nonce)
        self.assertFalse(await self.store.confirm_message(own, 41))
        own.webhook_id = 5
        self.assertFalse(await self.store.confirm_message(own, 40))
        own.webhook_id = None
        self.assertTrue(await self.store.confirm_message(own, 40))

    def event(self, member, kind, value, **changes):
        fields = {"guild_id": 1, "channel_id": 2, "subject_id": member, "kind": kind, "received_at": self.now,
                  "sources": ((90, True),), "private": False, "presentation": (True, None, ""), "details": {"description": value}}
        return self.module.AuditEvent(**(fields | changes))

    def test_collect_preserves_input_details_when_indexing_mentioned_users(self):
        details = {"fields": [["Owner", "<@123>"]], "description": "change"}
        nonce = self.store.collect(self.event(5, "change", "", details=details))
        self.assertNotIn("user_refs", details)
        self.assertEqual(self.store.inspect(nonce)["events"][0]["details"]["user_refs"], [123])

    async def test_late_erasure_queued_during_close_finishes_on_the_retiring_writer(self):
        nonce = self.store.collect(self.event(5, "change", "private content"))
        closing = threading.Event()
        release = threading.Event()
        close_db = self.store._database.close

        def delayed_close():
            closing.set()
            if not release.wait(5):
                raise TimeoutError("Test did not release close")
            close_db()

        with patch.object(self.store._database, "close", delayed_close):
            shutdown = asyncio.create_task(self.store.io(self.store.close))
            try:
                self.assertTrue(await asyncio.to_thread(closing.wait, 5))
                erase = asyncio.create_task(self.store.io(self.store.forget_user, 5))
                await asyncio.sleep(0)
            finally:
                release.set()
            await asyncio.gather(shutdown, erase)
        self.assertIsNone(self.store._writer)
        self.assertIsNone(self.store.inspect(nonce))

    async def test_failed_migration_releases_database_and_writer(self):
        self.store.close()
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("PRAGMA user_version = 9999")
        with self.assertRaisesRegex(ValueError, "newer than supported"):
            await self.store.io(self.store.open)
        self.assertFalse(self.store._database.is_persistent)
        self.assertIsNone(self.store._database._connection)
        self.assertIsNone(self.store._writer)

    async def test_erasure_without_a_running_publisher_uses_secure_short_lived_connections(self):
        def insecure_default(*args, **kwargs):
            conn = sqlite3.connect(*args, **kwargs)
            conn.execute("PRAGMA secure_delete = OFF")
            return conn

        for guild_id, operation in enumerate(("forget_user", "forget_guild"), start=10):
            marker = (operation + "-private-content-") * 160
            self.store.collect(self.event(5, "change", marker, guild_id=guild_id))
            self.assertIn(marker.encode()[:512], self.path.read_bytes())
            inactive = self.module.AuditOutbox(self.path)
            if operation == "forget_guild":
                await inactive.io(inactive.open)
                await inactive.io(inactive.close)
            inactive._database.connection_factory = insecure_default
            key = 5 if operation == "forget_user" else guild_id
            await inactive.io(getattr(inactive, operation), key)
            self.assertIsNone(inactive._writer)
            for db_file in self.path.parent.glob("audit.sqlite*"):
                self.assertNotIn(marker.encode()[:512], db_file.read_bytes())

    def test_fixed_window_survives_restart_and_seals_at_exact_boundary(self):
        first = self.store.collect(self.event(5, "join", "welcome"))
        self.now += 9
        self.assertEqual(self.store.collect(self.event(5, "roles", "granted")), first)
        self.assertIsNone(self.store.begin_attempt(first))
        self.store.close()
        self.open()
        self.now += 1
        second = self.store.collect(self.event(5, "roles", "removed"))
        self.assertNotEqual(second, first)
        part = self.store.begin_attempt(first)
        self.assertEqual([e["details"]["description"] for e in part.payload["events"]], ["welcome", "granted"])
        self.assertTrue(self.store.confirm(1, 2, first))
        self.assertIsNone(self.store.begin_attempt(second))

    def test_mixed_subjects_share_only_one_family_and_respect_size_and_source(self):
        first = self.store.collect(self.event(5, "roles", "one"))
        self.assertEqual(first, self.store.collect(self.event(6, "roles", "two")))
        self.assertEqual(first, self.store.collect(self.event(7, "roles", "three")))
        second = self.store.collect(self.event(8, "roles", "four"))
        self.assertNotEqual(second, first)
        self.assertEqual(second, self.store.collect(self.event(8, "join", "five")))
        third = self.store.collect(self.event(9, "join", "six"))
        fourth = self.store.collect(self.event(9, "join", "seven", private=True))
        fifth = self.store.collect(self.event(9, "join", "eight", private=True, sources=((91, False),)))
        self.assertEqual(len({first, second, third, fourth, fifth}), 5)
        self.assertEqual(len(self.store.begin_attempt(first).payload["events"]), 3)

    def test_fifth_record_closes_immediately_and_each_destination_can_progress(self):
        nonce = self.store.collect(self.event(5, "roles", "1"))
        for index in range(2, 6):
            self.assertEqual(self.store.collect(self.event(5, "roles", str(index))), nonce)
        self.assertEqual(len(self.store.begin_attempt(nonce).payload["events"]), 5)
        other = self.store.collect(self.event(5, "roles", "other", channel_id=3))
        self.now += 10
        self.assertEqual(self.store.begin_attempt(other).channel_id, 3)

    def test_schedule_skips_busy_destinations_and_wakes_for_held_expiry(self):
        slow = self.append(channel=7)
        self.append(channel=7)
        other = self.store.collect(self.event(5, "roles", "other"))
        pending, delay = self.store.schedule(set(), 2)
        self.assertEqual(pending, [(1, 7, slow)])
        self.assertEqual(delay, 10)
        self.now += 10
        pending, _ = self.store.schedule({(1, 7)}, 1)
        self.assertEqual(pending, [(1, 2, other)])
        self.assertTrue(self.store.begin_attempt(slow))
        self.now += self.module.NONCE_RETRY_SECONDS
        with self.assertRaises(self.module.UnconfirmedDelivery):
            self.store.begin_attempt(slow)
        pending, delay = self.store.schedule({(1, 7), (1, 2)}, 0)
        self.assertFalse(pending)
        self.assertEqual(delay, 1000 + self.module.RETENTION_SECONDS - self.now)

    def test_confirmed_payload_is_removed_from_database_and_journal(self):
        marker = "audit-private-for-recovery-test-" * 20
        nonce = self.append(content=marker)
        self.store.begin_attempt(nonce)
        self.assertIn(marker.encode(), self.path.read_bytes())
        self.store.confirm(1, 2, nonce)
        for file in self.path.parent.iterdir():
            self.assertNotIn(marker.encode(), file.read_bytes(), file.name)

    def test_restart_discovers_uncertain_head_without_remembering_its_nonce(self):
        first = self.append()
        next_nonce = self.append()
        self.store.begin_attempt(first)
        self.store.close()
        self.now += self.module.NONCE_RETRY_SECONDS + 1
        self.open()
        due, _ = self.store.schedule(set(), 2)
        self.assertEqual(len(due), 1)
        with self.assertRaises(self.module.UnconfirmedDelivery):
            self.store.begin_attempt(due[0][2])
        self.assertEqual(self.store.schedule(set(), 2)[0], [(1, 2, next_nonce)])

    async def test_a_page_of_rate_limited_destinations_does_not_block_the_next_channel(self):
        loop = asyncio.get_running_loop()
        expiry = loop.time() + 60
        ready_channel = self.module.ROUTE_PAGE_SIZE + 1
        gate = delivery.DiscordAdmission(bucket_expiry=lambda scope: expiry if scope[1] != ready_channel else None)
        for channel in range(1, ready_channel + 1):
            self.append(channel=channel)
        sent = asyncio.Event()

        async def publish(part):
            self.assertEqual(part.channel_id, ready_channel)
            sent.set()
            return SimpleNamespace(id=1, guild=SimpleNamespace(id=1), channel=SimpleNamespace(id=ready_channel))

        async def dispatch(guild_id, channel_id, nonce):
            await gate.run_scoped(delivery.Priority.AUDIT, ("messages", channel_id), self.store.deliver, nonce, publish)

        publisher = self.module.AuditPublisher(self.store, dispatch, AsyncMock())
        worker = asyncio.create_task(publisher.run())
        try:
            await asyncio.wait_for(sent.wait(), 2)
        finally:
            publisher.stop()
            gate.close()
            await asyncio.wait_for(worker, 2)
        self.assertEqual(self.store.guild_status(1)[0], self.module.ROUTE_PAGE_SIZE)

    async def test_publisher_drains_other_channel_after_restart_while_first_is_waiting(self):
        slow = self.append(channel=7)
        next_slow = self.append(channel=7)
        quick = self.append(channel=8)
        self.store.close()
        self.open()
        entered = []
        blocked, handled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def send(part):
            entered.append(part.nonce)
            if part.nonce == slow:
                blocked.set()
                await release.wait()
            else:
                handled.set()
            return SimpleNamespace(id=1, guild=SimpleNamespace(id=part.guild_id),
                                   channel=SimpleNamespace(id=part.channel_id))

        async def dispatch(guild_id, channel_id, nonce):
            await self.store.deliver(nonce, send)

        publisher = self.module.AuditPublisher(self.store, dispatch, AsyncMock())
        worker = asyncio.create_task(publisher.run())
        try:
            await asyncio.wait_for(blocked.wait(), 2)
            await asyncio.wait_for(handled.wait(), 2)
            self.assertIn(quick, entered)
            self.assertNotIn(next_slow, entered)
            handled.clear()
            release.set()
            await asyncio.wait_for(handled.wait(), 2)
            self.assertEqual(entered[-1], next_slow)
        finally:
            release.set()
            publisher.stop()
            await asyncio.wait_for(worker, 2)

    async def test_reload_preserves_route_ownership_until_an_inflight_send_finishes(self):
        old = self.store
        slow = self.append(channel=7)
        entered, release, quick, next_slow = (asyncio.Event() for _ in range(4))
        sent = []

        async def send(part):
            sent.append(part.nonce)
            if part.nonce == slow:
                entered.set()
                await release.wait()
            elif part.channel_id == 8:
                quick.set()
            else:
                next_slow.set()
            return SimpleNamespace(id=1, guild=SimpleNamespace(id=1), channel=SimpleNamespace(id=part.channel_id))

        async def old_dispatch(guild_id, channel_id, nonce):
            await old.deliver(nonce, send)

        first = self.module.AuditPublisher(old, old_dispatch, AsyncMock())
        worker = asyncio.create_task(first.run())
        tasks = [worker]
        publishers = [first]
        try:
            await asyncio.wait_for(entered.wait(), 2)
            first.stop()
            self.open()
            second = self.append(channel=7)
            third = self.append(channel=8)

            async def new_dispatch(guild_id, channel_id, nonce):
                await self.store.deliver(nonce, send)

            replacement = self.module.AuditPublisher(self.store, new_dispatch, AsyncMock())
            publishers.append(replacement)
            tasks.append(asyncio.create_task(replacement.run()))
            await asyncio.wait_for(quick.wait(), 2)
            self.assertEqual(sent, [slow, third])
            release.set()
            await asyncio.wait_for(next_slow.wait(), 2)
            self.assertEqual(sent, [slow, third, second])
        finally:
            release.set()
            for publisher in publishers:
                publisher.stop()
            await asyncio.wait_for(asyncio.gather(*tasks), 3)

    def test_expiry_preserves_younger_records_and_holds_a_changed_attempt(self):
        for attempted in (False, True):
            with self.subTest(attempted=attempted):
                nonce = self.store.collect(self.event(5, "roles", "first"))
                self.now += 3
                self.assertEqual(self.store.collect(self.event(5, "roles", "second")), nonce)
                self.now += 7
                if attempted:
                    self.assertIsNotNone(self.store.begin_attempt(nonce))
                self.now += self.module.RETENTION_SECONDS - 10
                self.assertEqual(self.store.expire(), {1: 1})
                self.store.close()
                self.open()
                if attempted:
                    self.assertIsNone(self.store.begin_attempt(nonce))
                else:
                    self.assertEqual([e["details"]["description"] for e in self.store.inspect(nonce)["events"]], ["second"])
                self.now += 3
                self.assertEqual(self.store.expire(), {1: 1})
                self.assertEqual(self.store.schedule(set(), 2), ([], None))

    async def test_preflight_snapshot_must_still_match_at_first_attempt(self):
        nonce = self.store.collect(self.event(5, "roles", "initial"))
        approved = self.store.inspect(nonce)
        record = approved["events"][0]["id"]
        self.store.resolve_record(nonce, record, {"description": "changed"})
        self.now += 10
        publish = AsyncMock()
        await self.store.deliver(nonce, publish, approved)
        publish.assert_not_awaited()
        self.assertFalse(self.store.confirm(1, 2, nonce))
        self.assertIsNotNone(self.store.begin_attempt(nonce, self.store.inspect(nonce)))

    async def test_reload_purge_after_begin_before_submit_prevents_the_post(self):
        old = self.store
        nonce = old.collect(self.event(7, "edit", "do not send"))
        self.now += 10
        self.open()
        entered, release = threading.Event(), threading.Event()
        begin = old.begin_attempt

        def pause(*args):
            part = begin(*args)
            entered.set()
            release.wait(3)
            return part

        old.begin_attempt = pause
        publish = AsyncMock()
        pending = asyncio.create_task(old.deliver(nonce, publish))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            await self.store.io(self.store.forget_user, 7)
        finally:
            release.set()
            await pending
        publish.assert_not_awaited()
        self.assertIsNone(self.store.inspect(nonce))

    def test_expired_retry_does_not_spin_when_preflight_also_fails(self):
        nonce = self.append()
        self.store.begin_attempt(nonce)
        self.now += self.module.NONCE_RETRY_SECONDS
        self.assertIn("could not be confirmed", self.store.record_failure(nonce, None))
        self.assertIsNone(self.store.inspect(nonce))
        self.assertGreater(self.store.schedule(set(), 2)[1], 0)

    def test_known_rejection_ambiguous_retry_and_long_rate_limit(self):
        nonce = self.append()
        self.store.begin_attempt(nonce)
        self.assertIn("HTTP 400", self.store.record_failure(nonce, 400))
        self.assertIsNone(self.store.inspect(nonce))
        nonce = self.append()
        self.store.begin_attempt(nonce)
        self.assertIsNone(self.store.record_failure(nonce, 429, 120))
        self.assertEqual(self.store.schedule(set(), 1), ([], 120))
        self.now += 120
        self.assertIsNotNone(self.store.begin_attempt(nonce))
        self.assertTrue(self.store.confirm(1, 2, nonce))
        nonce = self.append()
        self.store.begin_attempt(nonce)
        self.store.close()
        self.open()
        self.assertIsNotNone(self.store.begin_attempt(nonce))
        self.assertIn("could not be confirmed", self.store.record_failure(nonce, 404))
        self.assertTrue(self.store.confirm(1, 2, nonce))

    async def test_worker_recovers_after_a_database_lock(self):
        nonce = self.append()
        dispatched = asyncio.Event()
        first_check = threading.Event()
        expire = self.store.expire

        def expire_pending():
            first_check.set()
            return expire()

        self.store.expire = expire_pending
        async def dispatch(guild_id, channel_id, found):
            self.assertEqual(found, nonce)
            self.store.begin_attempt(found)
            self.store.confirm(guild_id, channel_id, found)
            dispatched.set()

        with self.store._database.connection() as conn:
            conn.execute("PRAGMA busy_timeout = 10")
        publisher = self.module.AuditPublisher(self.store, dispatch, AsyncMock())
        with closing(sqlite3.connect(self.path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            task = asyncio.create_task(publisher.run())
            try:
                self.assertTrue(await asyncio.to_thread(first_check.wait, 2))
                await asyncio.sleep(.05)
                self.assertFalse(task.done())
                self.assertFalse(dispatched.is_set())
                writer.rollback()
                await asyncio.wait_for(dispatched.wait(), 3)
            finally:
                publisher.stop()
                await asyncio.wait_for(task, 2)

    def test_erasure_prevents_stale_intake_from_recreating_guild_or_user_after_reload(self):
        old = self.store
        with old.track_intake() as token:
            self.open()
            self.store.forget_guild(8)
            self.store.forget_user(6)
            self.assertIsNone(old.collect(self.event(5, "join", "removed", guild_id=8), None, token))
            self.assertIsNone(old.collect(self.event(6, "join", "removed"), None, token))
            self.assertIsNotNone(old.collect(self.event(7, "join", "unrelated"), None, token))
        with old.track_intake() as fresh:
            self.assertIsNotNone(old.collect(self.event(6, "join", "new activity"), None, fresh))

    def test_pending_attribution_cannot_restore_an_erased_moderator_or_inviter(self):
        event = self.event(5, "roles", "base")
        event.details.update(role_lookup={"added": [70]}, awaiting_lookup=True)
        nonce = self.store.collect(event)
        record_id = self.store.inspect(nonce)["events"][0]["id"]
        self.store.forget_user(7)
        self.store.close()
        self.open()
        self.assertFalse(self.store.resolve_record(nonce, record_id, {"actor": 7, "fields": [["Reason", "erased"]]}))
        retained = self.store.inspect(nonce)["events"][0]["details"]
        self.assertTrue(retained["lookup_closed"])
        self.assertIsNone(retained["role_lookup"])
        self.assertNotIn("erased", str(retained))

        joined = self.event(5, "join", "invited")
        joined.details.update(inviter=7, fields=[["Invite code", "inviter info"]])
        nonce = self.store.collect(joined)
        self.store.forget_user(7)
        self.assertFalse(any(item["details"].get("inviter") for item in (self.store.inspect(nonce) or {}).get("events", [])))

    async def test_preflight_permission_loss_retries_after_permission_returns(self):
        nonce = self.append()
        async def preflight(part):
            raise self.module.AuditPreflightError("destination unavailable")
        with self.assertRaises(PermissionError):
            await self.store.deliver(nonce, preflight)
        self.assertFalse(self.store.confirm(1, 2, nonce))
        notice = self.store.record_failure(nonce, 403)
        self.assertIn("permission", notice)
        self.now += 100
        self.assertIsNotNone(self.store.begin_attempt(nonce))
        self.assertIsNone(self.store.record_failure(nonce, 403))
        self.now += 100
        self.assertIsNotNone(self.store.begin_attempt(nonce))

    async def test_purge_of_one_member_during_first_reservation_preserves_the_others(self):
        old = self.store
        nonce = old.collect(self.event(5, "edit", "erase this"))
        self.assertEqual(nonce, old.collect(self.event(6, "edit", "keep this")))
        self.now += 10
        self.open()
        entered, release = threading.Event(), threading.Event()
        begin = old.begin_attempt
        def pause(*args):
            part = begin(*args)
            entered.set()
            release.wait(3)
            return part
        old.begin_attempt = pause
        publish = AsyncMock()
        pending = asyncio.create_task(old.deliver(nonce, publish))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 2))
            await self.store.io(self.store.forget_user, 5)
        finally:
            release.set()
            await pending
        publish.assert_not_awaited()
        remaining = self.store.begin_attempt(nonce)
        self.assertEqual([item["subject"] for item in remaining.payload["events"]], [6])
        self.assertNotIn("erase this", str(remaining.payload))

    def test_erasure_matches_mentions_in_structured_fields_and_preserves_unrelated_enrichment(self):
        resource = self.event(500, "channel_change", "overwrite")
        resource.details.update(fields=[["Permissions", "<@!7>: read"]])
        nonce = self.store.collect(resource)
        self.store.forget_user(7)
        self.assertIsNone(self.store.inspect(nonce))
        with self.store.track_intake() as token:
            joined = self.event(5, "join", "base")
            joined.details.update(awaiting_lookup=True)
            nonce = self.store.collect(joined, None, token)
            rec_id = self.store.inspect(nonce)["events"][0]["id"]
            self.store.forget_user(7)
            self.assertTrue(self.store.resolve_record(nonce, rec_id, {"inviter": 8}, intake=token))
            self.assertEqual(self.store.inspect(nonce)["events"][0]["details"]["inviter"], 8)
            self.assertTrue(self.store.resolve_record(nonce, rec_id, {"actor": 7}, intake=token))
            self.assertIsNone(self.store.inspect(nonce))

    def test_local_permission_check_cannot_reset_an_earlier_ambiguous_wire_send(self):
        nonce = self.append()
        self.store.begin_attempt(nonce)
        self.store.record_failure(nonce, None)
        self.now += self.module.NONCE_RETRY_SECONDS
        self.assertIn("could not be confirmed", self.store.record_failure(nonce, 403, 0, True))
        self.assertTrue(self.store.confirm(1, 2, nonce))

    def test_erasure_on_a_new_database_handles_absent_tables(self):
        empty = self.module.AuditOutbox(self.path.parent / "fresh.sqlite")
        with empty.track_intake() as token:
            empty.forget_user(50)
            empty.forget_guild(60)
            empty.open()
            try:
                self.assertIsNone(empty.collect(self.event(50, "join", "stale"), None, token))
                self.assertIsNone(empty.collect(self.event(5, "join", "stale", guild_id=60), None, token))
            finally:
                empty.close()

    def test_small_wall_clock_reversal_keeps_order_and_cannot_extend_the_window(self):
        first = self.store.collect(self.event(5, "roles", "first grant"))
        self.now -= .125
        self.assertEqual(self.store.collect(self.event(5, "roles", "second grant")), first)
        self.now += .030
        self.assertEqual(self.store.collect(self.event(5, "roles", "third grant")), first)
        before = self.store.inspect(first)["events"]
        self.assertEqual([item["at"] for item in before], [1000, 999.875, 999.905])
        self.assertEqual([item["details"]["description"] for item in before], ["first grant", "second grant", "third grant"])
        self.store.close()
        self.open()
        self.now = 1009.875
        following = self.store.collect(self.event(5, "roles", "next window"))
        self.assertNotEqual(first, following)
        self.assertIsNotNone(self.store.begin_attempt(first))
        self.now = 999.875 + self.module.RETENTION_SECONDS
        self.assertEqual(self.store.expire(), {1: 1})
        self.assertTrue(self.store.confirm(1, 2, first))

    def test_delayed_record_does_not_join_if_its_own_window_would_already_have_closed(self):
        first = self.store.collect(self.event(5, "roles", "newer event"))
        self.now += 3
        delayed = self.store.collect(self.event(5, "roles", "late intake", received_at=self.now - 10))
        self.assertNotEqual(first, delayed)
        self.assertEqual(self.store.begin_attempt(first).payload["events"][0]["details"]["description"], "newer event")
