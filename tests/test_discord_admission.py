import asyncio
import unittest
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

spec = spec_from_file_location("discord_admission", Path(__file__).parents[1] / "NHCogs/discord_admission.py")
delivery = module_from_spec(spec)
spec.loader.exec_module(delivery)


class AdmissionTests(unittest.IsolatedAsyncioTestCase):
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

        async def hold(name):
            entered.append(name)
            await release.wait()

        tasks = []
        try:
            for scope in ("slow", "slow", "ready"):
                tasks.append(asyncio.create_task(gate.run_scoped(delivery.Priority.AUDIT, scope, hold, scope)))
                await asyncio.sleep(0)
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
