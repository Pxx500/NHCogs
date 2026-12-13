"""Import a frozen Red snapshot or activate a new guild in an offline moderation.sqlite."""

import argparse
import asyncio
import json
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from NHCogs.nhmoderation.case_import import RedSnapshot, ensure_empty_case_ledger
from NHCogs.nhmoderation.history import NHModerationHistory
from NHCogs.nhmoderation.models import BanChartQuery
from NHCogs.nhmoderation.settings_cutover import SettingsCutover
from NHCogs.nhmoderation.store import ModerationStore
from NHCogs.storage import connect

FRESH_GUILD_MARKER = "fresh-guild"
MAX_DISCORD_ID_LENGTH = len(str(2**63 - 1))


def discord_id(value: str) -> int:
    if value.isascii() and value.isdigit() and len(value) <= MAX_DISCORD_ID_LENGTH and 0 < int(value) < 2**63:
        return int(value)
    raise argparse.ArgumentTypeError("expected a positive Discord ID")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--cogs", type=Path, help="Frozen Red cogs data directory")
    source.add_argument("--activate-fresh-guild", action="store_true", help="Activate an empty guild ledger")
    parser.add_argument("--database", type=Path, required=True, help="Offline moderation.sqlite")
    parser.add_argument("--guild", type=discord_id, required=True)
    parser.add_argument("--bot-id", type=discord_id, help="Source bot ID for a Red import")
    parser.add_argument("--settings-dir", type=Path, help="Directory holding the offline suite settings.sqlite")
    parser.add_argument(
        "--verified-transparency-channel", type=discord_id,
        help="Snapshot ModLog channel ID verified by the operator for case publication",
    )
    args = parser.parse_args(argv)
    if args.activate_fresh_guild:
        if any(value is not None for value in (args.bot_id, args.settings_dir, args.verified_transparency_channel)):
            parser.error("--bot-id, --settings-dir and --verified-transparency-channel require --cogs")
    elif args.bot_id is None:
        parser.error("--cogs requires --bot-id")
    if args.verified_transparency_channel is not None and args.settings_dir is None:
        parser.error("--verified-transparency-channel requires --settings-dir")
    if args.settings_dir is not None and (args.settings_dir / "settings.sqlite").resolve() == args.database.resolve():
        parser.error("The moderation database and settings.sqlite must be separate files")

    try:
        if args.activate_fresh_guild:
            inserted = asyncio.run(activate_fresh_guild(args.database, args.guild))
            print(json.dumps({"activated": inserted, "guild": args.guild, "initial_case_number": 1}, indent=2))
        else:
            report = asyncio.run(import_snapshot(
                args.cogs, args.database, args.guild, args.bot_id,
                settings_directory=args.settings_dir, verified_channel=args.verified_transparency_channel,
            ))
            print(json.dumps(report, indent=2))
    except (ValueError, KeyError) as error:
        parser.error(str(error))


async def activate_fresh_guild(database: Path, guild_id: int) -> bool:
    await ModerationStore(database).initialize()
    with closing(connect(database)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT snapshot_hash FROM moderation_case_imports WHERE guild_id = ?", (guild_id,)
        ).fetchone()
        if row is not None:
            if row["snapshot_hash"] != FRESH_GUILD_MARKER:
                raise ValueError("The selected guild is already active from a Red snapshot")
            return False
        ensure_empty_case_ledger(db, guild_id)
        if db.execute(
            """SELECT 1 FROM moderation_observations WHERE guild_id = ?
               UNION ALL SELECT 1 FROM moderation_actions WHERE guild_id = ?
               LIMIT 1""", (guild_id, guild_id)
        ).fetchone() is not None:
            raise ValueError("The selected guild already has moderation history; choose a fresh guild")
        db.execute(
            """INSERT INTO moderation_case_imports (guild_id, snapshot_hash, last_number, imported_at)
               VALUES (?, ?, 0, ?)""",
            (guild_id, FRESH_GUILD_MARKER, datetime.now(timezone.utc).isoformat()),
        )
    return True


async def import_snapshot(
    source: Path, database: Path, guild_id: int, bot_id: int,
    *,
    settings_directory: Path | None = None,
    verified_channel: int | None = None,
) -> dict:
    snapshot = RedSnapshot.load(source, guild_id, bot_id)
    settings = None
    if settings_directory is not None:
        settings = await SettingsCutover.prepare(settings_directory, snapshot, verified_channel)
    inserted = ModerationStore(database).import_red_cases(snapshot)
    # Rebuild even on an identical replay to recover interruption after the ledger commit
    chart = await rebuild(database, guild_id)
    with closing(connect(database)) as db:
        counts = dict(db.execute(
            """SELECT match_kind, COUNT(*) FROM moderation_case_numbers
               WHERE guild_id = ? AND number <= ? GROUP BY match_kind""",
            (guild_id, snapshot.log_settings["latest_case_number"]),
        ))
        active = dict(db.execute(
            """SELECT action, COUNT(*) FROM moderation_cases
               WHERE guild_id = ? AND case_number <= ? AND status = 'active' GROUP BY action""",
            (guild_id, snapshot.log_settings["latest_case_number"]),
        ))
        if sum(counts.values()) != len(snapshot.cases):
            raise RuntimeError("Case number count differs from the snapshot")
    return {
        "imported": inserted,
        "settings_imported": await settings.apply() if settings is not None else False,
        "numbers": counts,
        "active_from_red": active,
        "chart_including_automation": chart,
    }


async def rebuild(database: Path, guild_id: int) -> int:
    history = NHModerationHistory(database)
    await history.rebuild(guild_id)
    chart = await history.get_ban_chart(BanChartQuery(guild_id, include_automation=True))
    return chart.total_count


if __name__ == "__main__":
    main()
