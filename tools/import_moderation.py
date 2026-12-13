"""Run a one-time Red case import against an offline copy of moderation.sqlite."""

import argparse
import asyncio
import json
from contextlib import closing
from pathlib import Path

from NHCogs.nhmoderation.case_import import RedSnapshot
from NHCogs.nhmoderation.history import NHModerationHistory
from NHCogs.nhmoderation.models import BanChartQuery
from NHCogs.nhmoderation.store import ModerationStore
from NHCogs.storage import connect


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cogs", type=Path, required=True, help="Frozen Red cogs data directory")
    parser.add_argument("--database", type=Path, required=True, help="Offline moderation.sqlite")
    parser.add_argument("--guild", type=int, required=True)
    parser.add_argument("--bot-id", type=int, required=True)
    args = parser.parse_args()
    snapshot = RedSnapshot.load(args.cogs, args.guild, args.bot_id)
    inserted = ModerationStore(args.database).import_red_cases(snapshot)
    # Rebuild even on an identical replay to recover interruption after the ledger commit
    chart = asyncio.run(rebuild(args.database, args.guild))
    with closing(connect(args.database)) as db:
        counts = dict(db.execute(
            """SELECT match_kind, COUNT(*) FROM moderation_case_numbers
               WHERE guild_id = ? GROUP BY match_kind""", (args.guild,)
        ))
        active = dict(db.execute(
            """SELECT action, COUNT(*) FROM moderation_cases
               WHERE guild_id = ? AND status = 'active' GROUP BY action""", (args.guild,)
        ))
        if sum(counts.values()) != len(snapshot.cases):
            raise RuntimeError("Case number count differs from the snapshot")
    print(json.dumps({
        "imported": inserted,
        "numbers": counts,
        "active_from_red": active,
        "chart_including_automation": chart,
    }, indent=2))


async def rebuild(database: Path, guild_id: int) -> int:
    history = NHModerationHistory(database)
    await history.rebuild(guild_id)
    chart = await history.get_ban_chart(BanChartQuery(guild_id, include_automation=True))
    return chart.total_count


if __name__ == "__main__":
    main()
