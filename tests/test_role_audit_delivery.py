import asyncio
import sqlite3
import unittest
from contextlib import ExitStack, closing
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests.harness import _operational_support
from tests.test_nhmoderation_cog import loaded_nhmoderation


class RoleQueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.module = stack.enter_context(loaded_nhmoderation())
        self.queue = import_module("NHCogs.nhmoderation.audit_outbox")
        self.path = Path(stack.enter_context(TemporaryDirectory()))
        self.clock = 100
        self.store = self.queue.AuditOutbox(self.path / "audit.sqlite", clock=lambda: self.clock)
        self.store.open()
        self.addCleanup(self.store.close)

    def event(self, guild, subject, kind, description):
        return self.queue.AuditEvent(guild, 30, subject, kind, self.clock, (), True, (True, None, ""),
                                     {"description": description})

    async def test_one_window_for_join_and_roles_with_atomic_receipt(self):
        nonce = self.store.collect(self.event(10, 20, "user_join", "joined"))
        for entry, content in ((1, "EV removed"), (2, "IV added"), (3, "IV removed")):
            event = self.event(10, 20, "user_change", content)
            self.assertEqual(self.store.collect(event, entry), nonce)
            self.assertIsNone(self.store.collect(event, entry))
        self.assertEqual([item["details"]["description"] for item in self.store.inspect(nonce)["events"]],
                         ["joined", "EV removed", "IV added", "IV removed"])
        self.assertEqual(self.store.schedule(set(), 2), ([], 10))
        self.store.close()
        self.store.open()
        self.clock += 10
        self.assertEqual(self.store.schedule(set(), 2)[0], [(10, 30, nonce)])
        self.assertTrue(self.store.has_recorded(10, 1))
        self.assertFalse(self.store.has_recorded(11, 1))

    async def test_pending_previous_role_rows_pause_only_their_guild_on_load(self):
        db = self.path / "moderation.sqlite"
        bot = SimpleNamespace(wait_until_red_ready=AsyncMock(), cog_disabled_in_guild=AsyncMock(return_value=False))
        cog = self.module.NHModeration(bot, _operational_support())
        cog.history = self.module.NHModerationHistory(db)
        await cog.history.initialize()
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("""INSERT INTO role_audit_batches(guild_id, channel_id, member_id, deadline,
                         sealed, nonce, changes, context) VALUES (10,30,20,1,1,'original','[]','[]')""")
        audit = self.module.AuditLog(cog, db)
        cog.report_operational_error = AsyncMock()
        await audit.start_delivery()
        try:
            self.assertEqual(audit.outbox.blocked_guilds, {10})
            self.assertIsNone(await audit.event(SimpleNamespace(id=10), "user_change"))
            nonce = await audit.outbox.io(audit.outbox.append, 10, 30, time(), {})
            self.assertIsNotNone(await audit.outbox.io(audit.outbox.inspect, nonce))
            self.assertEqual((await audit.outbox.io(audit.outbox.schedule, set(), 2))[0], [])
            self.assertEqual(await cog.history.pending_role_batches(), {10: 1})
            await cog.history.delete_user_data(20, requester="user_strict")
            self.assertEqual(await cog.history.pending_role_batches(), {})
        finally:
            await audit.stop_delivery()

    async def test_unavailable_audit_database_does_not_prevent_moderation_from_loading(self):
        db = self.path / "moderation.sqlite"
        bot = SimpleNamespace(wait_until_red_ready=AsyncMock(), cog_disabled_in_guild=AsyncMock(return_value=False))
        cog = self.module.NHModeration(bot, _operational_support())
        cog.history = self.module.NHModerationHistory(db)
        await cog.history.initialize()
        audit = self.module.AuditLog(cog, db)
        initialized = asyncio.Event()
        async def run():
            initialized.set()
        with patch.object(audit.publisher, "run", run):
            try:
                with patch.object(audit.outbox, "open", side_effect=sqlite3.OperationalError("sensitive path")):
                    with self.assertLogs("red.NHModeration.audit", level="WARNING") as messages:
                        await audit.start_delivery()
                self.assertTrue(audit._storage_offline)
                self.assertNotIn("sensitive path", str(messages.output))
                await asyncio.wait_for(initialized.wait(), 4)
                self.assertFalse(audit._storage_offline)
            finally:
                await audit.stop_delivery()
