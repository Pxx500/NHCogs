import asyncio
import unittest
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

spec = spec_from_file_location("discord_admission", Path(__file__).parents[1] / "NHCogs/discord_admission.py")
delivery = module_from_spec(spec)
spec.loader.exec_module(delivery)


class AdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_fixed_public_reasons_are_accepted_before_deleting(self):
        gate = delivery.DiscordAdmission()
        channel = SimpleNamespace(id=20, delete_messages=AsyncMock())
        message = SimpleNamespace(id=10, delete=AsyncMock())
        for reason in (None, "", "private moderator note"):
            with self.assertRaises(TypeError):
                await gate.delete_message(delivery.Priority.ENFORCEMENT, message, reason=reason)
            with self.assertRaises(TypeError):
                await gate.delete_batch(delivery.Priority.BACKGROUND, channel, [message], reason=reason)
        message.delete.assert_not_awaited()
        channel.delete_messages.assert_not_awaited()
        for reason in delivery.DeletionReason:
            self.assertTrue(reason.value.strip())
            self.assertNotIn("{", reason.value)

    async def test_delete_waits_for_confirmation_across_reload_and_failed_concurrent_attempt(self):
        bot = SimpleNamespace()
        gate = delivery.for_bot(bot)
        started = asyncio.Event()
        release = asyncio.Event()

        async def hold():
            started.set()
            await release.wait()

        message = SimpleNamespace(id=10, delete=hold)
        task = asyncio.create_task(gate.delete_message(delivery.Priority.ENFORCEMENT, message, reason=delivery.DeletionReason.GALLERY))
        await started.wait()
        message.delete = AsyncMock(side_effect=OSError())
        with self.assertRaises(OSError):
            await gate.delete_message(delivery.Priority.ENFORCEMENT, message, reason=delivery.DeletionReason.FILTER)
        delivery.close_for_bot(bot)
        fresh = delivery.start_for_bot(bot)
        waiting = asyncio.create_task(fresh.deletions.reason(10))
        await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        release.set()
        await task
        self.assertEqual(await waiting, "Media required in this channel")
        self.assertFalse(fresh.deletions.pending(10))

    async def test_unconfirmed_deletes_do_not_identify_the_bot(self):
        gate = delivery.DiscordAdmission()
        message = SimpleNamespace(id=10, delete=AsyncMock())
        priority = delivery.Priority.ENFORCEMENT
        self.assertFalse(await gate.delete_message(priority, message, reason=delivery.DeletionReason.CLEANUP, allowed=lambda: False))
        message.delete.assert_not_awaited()
        for error in (OSError(), asyncio.CancelledError()):
            message.delete.side_effect = error
            with self.assertRaises(type(error)):
                await gate.delete_message(priority, message, reason=delivery.DeletionReason.FILTER)
            self.assertFalse(gate.deletions.pending(10))
            self.assertIsNone(await gate.deletions.reason(10))

    async def test_one_item_batches_use_single_ids_and_confirmations_are_bounded(self):
        gate = delivery.DiscordAdmission(background_interval=0)
        channel = SimpleNamespace(id=20, delete_messages=AsyncMock())
        gate.deletions.LIMIT = 2
        for message_id in range(3):
            await gate.delete_batch(delivery.Priority.BACKGROUND, channel, [SimpleNamespace(id=message_id)],
                                    reason=delivery.DeletionReason.CLEANUP)
        self.assertIsNone(await gate.deletions.reason(0))
        self.assertEqual(await gate.deletions.reason(1), "Channel cleanup")
        self.assertIsNone(await gate.deletions.reason(frozenset({1})))
        gate.deletions.TTL = 0
        await gate.delete_message(delivery.Priority.ENFORCEMENT, SimpleNamespace(id=3, delete=AsyncMock()), reason=delivery.DeletionReason.FILTER)
        self.assertIsNone(await gate.deletions.reason(3))

    async def test_same_channel_audit_gets_a_turn_after_four_background_posts(self):
        resumed = asyncio.Event()
        gate = delivery.DiscordAdmission(background_interval=0, global_ready=lambda: resumed)
        order = []

        async def post(value):
            order.append(value)

        scope = ("messages", 77)
        tasks = [asyncio.create_task(gate.run_scoped(delivery.Priority.AUDIT, scope, post, "audit"))]
        tasks.extend(
            asyncio.create_task(gate.run_scoped(delivery.Priority.BACKGROUND, scope, post, index))
            for index in range(12)
        )
        await asyncio.sleep(0)
        resumed.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 2)
        self.assertEqual(order, [0, 1, 2, 3, "audit", *range(4, 12)])

    async def test_another_channel_does_not_reset_a_waiting_audits_turn(self):
        gate = delivery.DiscordAdmission(background_interval=0)
        p = delivery.Priority
        order = []
        release = asyncio.Queue()
        started = asyncio.Queue()

        async def hold(index):
            order.append(index)
            started.put_nowait(index)
            await release.get()

        async def audit():
            order.append("audit")

        async def exercise():
            running = asyncio.create_task(gate.run_message(p.BACKGROUND, 77, hold, 0))
            await started.get()
            tasks = [running, asyncio.create_task(gate.run_message(p.AUDIT, 77, audit))]
            tasks.extend(asyncio.create_task(gate.run_message(p.BACKGROUND, 77, hold, i)) for i in range(1, 7))
            for i in range(7):
                if i:
                    await started.get()
                await gate.run_message(p.BACKGROUND, 78, asyncio.sleep, 0)
                release.put_nowait(None)
            await asyncio.gather(*tasks)

        await asyncio.wait_for(exercise(), 3)
        self.assertEqual(order, [0, 1, 2, 3, 4, "audit", 5, 6])

    async def test_cancelled_background_call_leaves_global_retry_and_its_slot_with_the_client(self):
        resumed = asyncio.Event()
        resumed.set()
        started = asyncio.Event()
        retry = asyncio.Event()
        bot = SimpleNamespace(http=SimpleNamespace(_global_over=resumed))
        gate = delivery.start_for_bot(bot)

        async def read():
            resumed.clear()
            started.set()
            await retry.wait()
            resumed.set()
            raise OSError("late read failure")

        for route in ("audit-log", "invites", "vanity", "members", "bans", "edit-message", None):
            started.clear()
            retry.clear()
            scope = (route, 12) if route else None
            priority = delivery.Priority.AUDIT if route == "audit-log" else delivery.Priority.BACKGROUND
            task = asyncio.create_task(gate.run_scoped(priority, scope, read))
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            delivery.close_for_bot(bot)
            gate = delivery.start_for_bot(bot)
            if scope is not None:
                self.assertIn(scope, gate._busy)
            self.assertEqual(gate._background, 1)
            ban = asyncio.create_task(gate.run(delivery.Priority.ENFORCEMENT, asyncio.sleep, 0, "ban"))
            await asyncio.sleep(0)
            self.assertFalse(ban.done())
            retry.set()
            self.assertEqual(await asyncio.wait_for(ban, 2), "ban")
            self.assertFalse(gate._busy)
            self.assertEqual(gate._active, 0)

    async def test_observed_exhausted_bucket_skips_only_its_major_resource(self):
        loop = asyncio.get_running_loop()
        http = SimpleNamespace(
            _bucket_hashes={delivery._ROUTES["messages"]: "shared", delivery._ROUTES["edit-message"]: "shared"},
            _buckets={"shared:14": SimpleNamespace(remaining=0, expires=loop.time() + 0.1)},
        )
        gate = delivery.DiscordAdmission(background_interval=0, bucket_expiry=lambda scope: delivery._bucket_expiry(http, scope))
        order = []

        async def record(value):
            order.append(value)

        blocked = asyncio.create_task(gate.run_scoped(delivery.Priority.BACKGROUND, ("edit-message", 14), record, "edit"))
        await asyncio.sleep(0)
        await gate.run_scoped(delivery.Priority.AUDIT, ("messages", 15), record, "audit")
        self.assertEqual(order, ["audit"])
        await asyncio.wait_for(blocked, 2)
        self.assertEqual(order, ["audit", "edit"])

    async def test_global_pause_preserves_foreground_order_and_allows_webhooks(self):
        resumed = asyncio.Event()
        gate = delivery.DiscordAdmission(background_interval=0, global_ready=lambda: resumed)
        order = []

        async def record(value):
            order.append(value)

        priorities = (delivery.Priority.AUDIT, delivery.Priority.REPLY, delivery.Priority.ENFORCEMENT)
        tasks = [asyncio.create_task(gate.run(p, record, p.name)) for p in priorities]
        await asyncio.sleep(0)
        await asyncio.wait_for(gate.run_interaction_reply(record, "webhook"), 1)
        self.assertEqual(order, ["webhook"])
        resumed.set()
        await asyncio.wait_for(asyncio.gather(*tasks), 1)
        self.assertEqual(order, ["webhook", "ENFORCEMENT", "REPLY", "AUDIT"])

    async def test_reload_preserves_running_route_until_old_client_call_finishes(self):
        bot = SimpleNamespace()
        old = delivery.start_for_bot(bot)
        release = asyncio.Event()
        new_send = asyncio.Event()
        scope = ("messages", 87)
        active = asyncio.create_task(old.run_scoped(delivery.Priority.AUDIT, scope, release.wait))
        await asyncio.sleep(0)
        delivery.close_for_bot(bot)
        new = delivery.start_for_bot(bot)

        async def send():
            new_send.set()

        waiting = asyncio.create_task(new.run_scoped(delivery.Priority.REPLY, scope, send))
        await asyncio.sleep(0)
        self.assertFalse(new_send.is_set())
        release.set()
        await asyncio.wait_for(asyncio.gather(active, waiting), 1)
        self.assertTrue(new_send.is_set())

    async def test_old_producers_cannot_create_a_new_gate_after_teardown(self):
        bot = SimpleNamespace()
        old = delivery.start_for_bot(bot)
        delivery.close_for_bot(bot)
        with self.assertRaises(asyncio.CancelledError):
            await delivery.for_bot(bot).run(delivery.Priority.BACKGROUND, asyncio.sleep, 0)
        new = delivery.start_for_bot(bot)
        self.assertIsNot(old, new)
        self.assertEqual(await new.run(delivery.Priority.REPLY, asyncio.sleep, 0, "delivered"), "delivered")

    async def test_reconnect_replaces_a_paused_session_without_new_requests(self):
        bot = SimpleNamespace(http=SimpleNamespace(_global_over=asyncio.Event()))
        gate = delivery.start_for_bot(bot)
        task = asyncio.create_task(gate.run(delivery.Priority.REPLY, asyncio.sleep, 0, "sent"))
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        bot.http._global_over = asyncio.Event()
        bot.http._global_over.set()
        self.assertEqual(await asyncio.wait_for(task, 3), "sent")

    async def test_producer_unload_cancels_waiters_only(self):
        gate = delivery.DiscordAdmission(background_capacity=1, background_interval=0)
        release = asyncio.Event()
        tasks = [asyncio.create_task(gate.run(delivery.Priority.AUDIT, release.wait)) for _ in range(2)]
        await asyncio.sleep(0)
        gate.cancel_waiting(tasks)
        with self.assertRaises(asyncio.CancelledError):
            await tasks[1]
        self.assertFalse(tasks[0].done())
        release.set()
        self.assertTrue(await tasks[0])

    async def test_foreground_bursts_leave_room_for_the_other_priority_across_reload(self):
        for first, second in (
            (delivery.Priority.ENFORCEMENT, delivery.Priority.REPLY),
            (delivery.Priority.REPLY, delivery.Priority.ENFORCEMENT),
        ):
            bot = SimpleNamespace()
            gate = delivery.for_bot(bot)
            release = asyncio.Event()
            entered = []

            async def hold(priority, entered=entered, release=release):
                entered.append(priority)
                await release.wait()

            tasks = [asyncio.create_task(gate.run(first, hold, first)) for _ in range(8)]
            try:
                await asyncio.sleep(0)
                self.assertEqual(entered, [first] * (gate.capacity - 1))
                delivery.close_for_bot(bot)
                fresh = delivery.start_for_bot(bot)
                tasks.append(asyncio.create_task(fresh.run(second, hold, second)))
                await asyncio.sleep(0)
                self.assertEqual(entered[-1], second)
                self.assertEqual(fresh._active, fresh.capacity)
            finally:
                release.set()
                await asyncio.gather(*tasks, return_exceptions=True)
            self.assertEqual((fresh._active, fresh._replies), (0, 0))

    async def test_waiting_ban_and_reply_can_start_while_an_audit_send_is_blocked(self):
        gate = delivery.DiscordAdmission(capacity=3, background_capacity=1, background_interval=0)
        started = []
        release = asyncio.Event()

        async def hold(name):
            started.append(name)
            await release.wait()

        async def submit(priority, name):
            await gate.run(priority, hold, name)

        p = delivery.Priority
        tasks = []
        try:
            for priority, name in [(p.AUDIT, "log-1"), (p.AUDIT, "log-2"),
                                   (p.BACKGROUND, "sync"), (p.REPLY, "reply"), (p.ENFORCEMENT, "ban")]:
                tasks.append(asyncio.create_task(submit(priority, name)))
                await asyncio.sleep(0)
            self.assertEqual(started, ["log-1", "reply", "ban"])
            release.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 1)
            self.assertEqual(started[-2:], ["sync", "log-2"])
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def test_one_slow_route_leaves_a_background_slot_for_another_guild(self):
        gate = delivery.DiscordAdmission(capacity=4, background_capacity=2, background_interval=0)
        release = asyncio.Event()
        entered = []
        ready_started = asyncio.Event()

        async def hold(name):
            entered.append(name)
            if name == "ready":
                ready_started.set()
            await release.wait()

        tasks = []
        try:
            for scope in ("slow", "slow", "ready"):
                tasks.append(asyncio.create_task(gate.run_scoped(delivery.Priority.AUDIT, scope, hold, scope)))
            await asyncio.wait_for(ready_started.wait(), 2)
            self.assertEqual(entered, ["slow", "ready"])
        finally:
            release.set()
            await asyncio.gather(*tasks)
        self.assertEqual(entered, ["slow", "ready", "slow"])

    async def test_global_pause_starting_while_queued_blocks_new_background_work(self):
        resumed = asyncio.Event()
        resumed.set()
        gate = delivery.DiscordAdmission(capacity=3, background_capacity=1, background_interval=0,
                                         global_ready=lambda: resumed)
        release = asyncio.Event()
        admitted = asyncio.Event()
        p = delivery.Priority.AUDIT

        async def send():
            admitted.set()

        first = asyncio.create_task(gate.run(p, release.wait))
        await asyncio.sleep(0)
        queued = asyncio.create_task(gate.run(p, send))
        await asyncio.sleep(0)
        resumed.clear()
        release.set()
        await first
        await asyncio.sleep(0)
        self.assertFalse(admitted.is_set())
        resumed.set()
        await asyncio.wait_for(queued, 1)
        self.assertTrue(admitted.is_set())

    async def test_cancelling_a_granted_waiter_releases_capacity(self):
        gate = delivery.DiscordAdmission(capacity=3, background_capacity=1, background_interval=0)
        release = asyncio.Event()
        p = delivery.Priority.AUDIT
        running = asyncio.create_task(gate.run(p, release.wait))
        await asyncio.sleep(0)
        second = asyncio.create_task(gate.run(p, release.wait))
        await asyncio.sleep(0)
        release.set()
        await running
        second.cancel()
        await asyncio.gather(second, return_exceptions=True)
        self.assertTrue(await asyncio.wait_for(gate.run(p, release.wait), 1))

    async def test_same_destination_waits_for_admission_in_priority_order(self):
        gate = delivery.DiscordAdmission(capacity=3, background_capacity=1, background_interval=0)
        release = asyncio.Event()
        order = []

        async def record(name):
            order.append(name)

        p = delivery.Priority
        running = asyncio.create_task(gate.run_scoped(p.BACKGROUND, "other", release.wait))
        await asyncio.sleep(0)
        audit = asyncio.create_task(gate.run_scoped(p.AUDIT, "log", record, "audit"))
        sync = asyncio.create_task(gate.run_scoped(p.BACKGROUND, "log", record, "sync"))
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(asyncio.gather(running, audit, sync), 1)
        self.assertEqual(order, ["sync", "audit"])

    async def test_close_cancels_pending_sends_and_allows_inflight_to_finish(self):
        gate = delivery.DiscordAdmission(capacity=3, background_capacity=1, background_interval=0)
        release = asyncio.Event()
        sent = asyncio.Event()
        p = delivery.Priority.AUDIT
        running = asyncio.create_task(gate.run_scoped(p, "log", release.wait))
        await asyncio.sleep(0)
        queued = asyncio.create_task(gate.run_scoped(p, "log", sent.wait))
        await asyncio.sleep(0)
        try:
            gate.close()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(queued, 1)
            with self.assertRaises(asyncio.CancelledError):
                await gate.run(p, sent.wait)
        finally:
            release.set()
            await running
