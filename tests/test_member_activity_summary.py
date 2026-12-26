import json
import types
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from tests.test_chatchart import load_nhmisc_module

nhmisc = load_nhmisc_module()


class MemberActivitySummaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_daily_retention_expires_detail_and_history_during_empty_days(self):
        with TemporaryDirectory() as directory:
            store = nhmisc.ActivityStore(Path(directory) / "activity.sqlite3")
            await store.initialize()
            guild = types.SimpleNamespace(id=1, member_count=100)
            cog = nhmisc.NHMisc.__new__(nhmisc.NHMisc)
            cog.bot = object()
            cog._activity_store = store
            config = mock.AsyncMock(return_value={
                "activity_channel": None,
                "activity_history_retention_days": 2,
                "activity_detail_retention_days": 2,
            })
            cog.config = types.SimpleNamespace(guild=lambda _: types.SimpleNamespace(all=config))
            cog._support = types.SimpleNamespace(get_log_channel=lambda *_: None)
            active = datetime(2026, 7, 24, 12, tzinfo=timezone.utc)
            await store.record_message(guild.id, active.date(), 12, 42, 100, None, active)

            with mock.patch.object(nhmisc, "approved_guilds", return_value=[guild]):
                for elapsed in (1, 2, 3):
                    today = active.date() + timedelta(days=elapsed)
                    cog._utc_today = mock.Mock(return_value=today)
                    await cog._close_stale_activity_days_for_all_guilds(send_reports=True)
                    self.assertEqual(
                        await store.count_detail_rows_older_than(guild.id, today),
                        1 if elapsed == 1 else 0,
                    )
                    self.assertEqual(
                        await store.count_history_rows_older_than(guild.id, today),
                        (1, 1, 1) if elapsed <= 2 else (0, 0, 0),
                    )

            config.reset_mock()
            await cog._close_stale_activity_days_for_guild(guild, send_reports=True)
            config.assert_not_awaited()

    async def test_summary_uses_configured_utc_retention_without_a_report_channel(self):
        with TemporaryDirectory() as directory:
            cog = nhmisc.NHMisc.__new__(nhmisc.NHMisc)
            cog._activity_store = nhmisc.ActivityStore(Path(directory) / "activity.sqlite3")
            await cog._activity_store.initialize()
            config = types.SimpleNamespace(
                activity_detail_retention_days=mock.AsyncMock(return_value=2),
                activity_channel=mock.AsyncMock(return_value=None),
            )
            cog.config = types.SimpleNamespace(guild_from_id=lambda guild_id: config)
            for day in (24, 25, 26):
                await cog._activity_store.record_message(
                    guild_id=1,
                    date_utc=date(2026, 7, day),
                    hour_utc=12,
                    user_id=42,
                    channel_id=100,
                    thread_id=None,
                    now_utc=datetime(2026, 7, day, 12, tzinfo=timezone.utc),
                )
            summary = await cog.get_member_activity_summary(
                1, 42, now=datetime(2026, 7, 27, 1, tzinfo=timezone(timedelta(hours=2))),
            )

        self.assertEqual(json.loads(json.dumps(summary)), {
            "messages": 2,
            "active_days": 2,
            "distinct_channels": 1,
            "availability": "observed",
            "coverage": "unknown",
            "window_start": "2026-07-25T00:00:00+00:00",
            "window_end": "2026-07-26T23:00:00+00:00",
            "captured_at": "2026-07-26T23:00:00+00:00",
        })


if __name__ == "__main__":
    unittest.main()
