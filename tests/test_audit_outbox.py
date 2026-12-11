import asyncio
import unittest
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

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
                  "sources": ((90, True),), "private": False, "presentation": (True, None, ""), "details": {"value": value}}
        return self.module.AuditEvent(**(fields | changes))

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
        self.assertEqual([e["details"]["value"] for e in part.payload["events"]], ["welcome", "granted"])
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
