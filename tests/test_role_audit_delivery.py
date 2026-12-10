import asyncio
import json
import unittest
from contextlib import ExitStack
from dataclasses import replace
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import AsyncMock

from tests.test_nhmoderation_cog import loaded_nhmoderation


class RoleAuditDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        cog = stack.enter_context(loaded_nhmoderation())
        module = import_module("NHCogs.nhmoderation.role_audit_delivery")
        path = stack.enter_context(TemporaryDirectory())
        self.path = Path(path) / "moderation.sqlite"
        await cog.NHModerationHistory(self.path).initialize()
        self.delivery_type = module.RoleAuditDelivery
        self.change_type = module.RoleChange
        self.failures = AsyncMock()
        self.received_at = time() - 10
        self.workers = []
        self.addAsyncCleanup(self.stop_workers)

    async def stop_workers(self):
        for task in self.workers:
            task.cancel()
        await asyncio.gather(*self.workers, return_exceptions=True)

    def role_change(self, audit_id, role_id, *, action="added", guild=10,
                    channel=20, member=30, actor=40, reason="Review", context=None):
        return self.change_type(
            guild_id=guild, channel_id=channel, member_id=member, received_at=self.received_at,
            entry_id=audit_id, actor_id=actor, reason=reason,
            changes=[(action, role_id)], context=context or [],
        )

    def start(self, delivery):
        worker = asyncio.create_task(delivery.run())
        self.workers.append(worker)
        return worker

    async def wait_for(self, condition):
        async def until():
            while not condition():
                for worker in self.workers:
                    if worker.done() and not worker.cancelled():
                        await worker
                await asyncio.sleep(0.005)
        await asyncio.wait_for(until(), timeout=3)

    async def test_preserves_order_and_separates_reasons_actors_guilds_and_channels(self):
        sends = AsyncMock()
        delivery = self.delivery_type(self.path, sends, self.failures)
        for change in (
            self.role_change(1, 50, action="removed"),
            self.role_change(2, 51),
            self.role_change(3, 52, actor=41),
            self.role_change(4, 53, actor=41, reason="Other reason"),
            self.role_change(5, 54, actor=41, reason="Other reason", channel=21),
            self.role_change(6, 55, actor=41, reason="Other reason", channel=21, guild=11),
            self.role_change(7, 56, actor=None, reason=None),
            self.role_change(8, 57, actor=None, reason=None),
            self.role_change(2, 51),
        ):
            await delivery.enqueue(change)
        self.start(delivery)
        await self.wait_for(lambda: sends.await_count == 7)
        batches = [call.args[0] for call in sends.await_args_list]
        rows = [batch for batch in batches if batch["guild_id"] == 10]
        self.assertEqual(
            [(row["channel_id"], row["actor_id"], row["reason"], json.loads(row["changes"])) for row in rows],
            [
                (20, 40, "Review", [["removed", 50], ["added", 51]]),
                (20, 41, "Review", [["added", 52]]),
                (20, 41, "Other reason", [["added", 53]]),
                (21, 41, "Other reason", [["added", 54]]),
                (20, None, None, [["added", 56]]),
                (20, None, None, [["added", 57]]),
            ],
        )
        self.assertEqual(json.loads(next(batch for batch in batches if batch["guild_id"] == 11)["changes"]), [["added", 55]])
        self.failures.assert_not_awaited()

    async def test_restarts_after_a_retry_with_the_same_nonce(self):
        original_send = AsyncMock(side_effect=OSError("response was lost"))
        original = self.delivery_type(self.path, original_send, self.failures)
        await original.enqueue(self.role_change(1, 51))
        first_worker = self.start(original)
        await self.wait_for(lambda: original_send.await_count == 1)
        first_worker.cancel()
        await asyncio.gather(first_worker, return_exceptions=True)

        after_restart = AsyncMock()
        restarted = self.delivery_type(self.path, after_restart, self.failures)
        await restarted.enqueue(self.role_change(1, 51))
        self.start(restarted)
        await self.wait_for(lambda: after_restart.await_count == 1)
        before, after = original_send.await_args.args[0], after_restart.await_args.args[0]
        self.assertEqual(after["nonce"], before["nonce"])
        self.assertEqual(after["changes"], before["changes"])
        self.assertEqual(after["attempts"], 1)
        self.failures.assert_not_awaited()

    async def test_splits_large_batches_without_losing_role_changes(self):
        sends = AsyncMock()
        delivery = self.delivery_type(self.path, sends, self.failures)
        change = replace(
            self.role_change(1, 51, context=[("Before", "Nickname: Synthetic")]),
            changes=[("added", role_id) for role_id in range(60, 165)],
        )
        await delivery.enqueue(change)
        self.start(delivery)
        await self.wait_for(lambda: sends.await_count == 4)
        decoded = [item for call in sends.await_args_list for item in json.loads(call.args[0]["changes"])]
        self.assertEqual(decoded, [["added", role_id] for role_id in range(60, 165)])
        contexts = [json.loads(call.args[0]["context"]) for call in sends.await_args_list]
        self.assertEqual(contexts, [[["Before", "Nickname: Synthetic"]], [], [], []])

    async def test_fixed_window_expires_from_first_change(self):
        sends = AsyncMock()
        delivery = self.delivery_type(self.path, sends, self.failures)
        first = self.role_change(1, 50)
        await delivery.enqueue(first)
        await delivery.enqueue(replace(self.role_change(2, 51), received_at=first.received_at + 0.75))
        await delivery.enqueue(replace(self.role_change(3, 52), received_at=first.received_at + 1.25))
        self.start(delivery)
        await self.wait_for(lambda: sends.await_count == 2)
        batches = [json.loads(call.args[0]["changes"]) for call in sends.await_args_list]
        self.assertEqual(batches, [[["added", 50], ["added", 51]], [["added", 52]]])
