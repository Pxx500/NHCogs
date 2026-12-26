"""Repeat the actual punishment modal to measure end-to-end tails within one Red instance."""

import argparse
import asyncio
import json
from collections import Counter
from contextlib import nullcontext
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from unittest.mock import patch

import discord
from fixtures import GUILD, SOURCE, interaction, member, message
from redbot.__main__ import parse_cli_flags
from redbot.core import data_manager
from redbot.core.bot import Red
from replay import (
    MemberAction,
    PunishmentDetailsModal,
    PunishmentSelection,
    active_moderation,
    intake,
    prepare,
)
from wire import Wire

from NHCogs.traffic.transport import TrafficObserver


async def transactions(bot, wire, samples, busy, baseline):
    guild, _, audit, honeypot, _, _ = await prepare(bot, baseline=baseline)
    initial = 75 if busy else 0
    if baseline:
        worker = asyncio.create_task(audit.audit.deliver_roles())
    else:
        await audit.audit.start_delivery()
    await intake(audit, guild, 0, initial)
    if initial:
        await wire.audit_started.wait()
    next_wave = asyncio.create_task(intake(audit, guild, initial, initial))
    results = []
    try:
        async with (nullcontext() if baseline else active_moderation(audit)) as posted:
            for i in range(samples):
                target = GUILD + 10000 + i
                guild._add_member(discord.Member(data=member(target), state=bot._connection, guild=guild))
                source = bot._connection.create_message(
                    channel=guild.get_channel(SOURCE), data=message(GUILD + 2000 + i, SOURCE, target, "Synthetic evidence")
                )
                modal = PunishmentDetailsModal(
                    honeypot._manual_punishment, source, PunishmentSelection(member_action=MemberAction.BAN)
                )
                modal.reason._value = "Synthetic reason"
                start = wire.mark("submit")["ms"]
                index = len(wire.events)
                await modal.on_submit(interaction(bot._connection))
                if posted is not None:
                    await asyncio.wait_for(posted.wait(), 10)
                    posted.clear()
                milestones = {e["name"]: e["ms"] - start for e in wire.events[index:] if "method" in e}
                results.append({k: milestones[k] for k in ("defer", "evidence", "source-delete", "ban", "modlog", "followup")})
        await next_wave
        while True:
            wire.audit_started.clear()
            if len(wire.subjects) >= initial * 2:
                break
            await wire.audit_started.wait()
        if sorted(wire.subjects) != list(range(GUILD + 100, GUILD + 100 + initial * 2)):
            raise AssertionError("Audit inputs did not reconcile")
    finally:
        if baseline:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        else:
            await audit.audit.stop_delivery()
        for task in honeypot._post_ban_sweep_tasks.copy():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await honeypot._message_registry.close()
        await asyncio.to_thread(honeypot._case_store.close)
    return results


async def run(args):
    wire = Wire("burst" if args.busy else "quiet")
    with TemporaryDirectory() as work:
        directory = Path(work)
        bootstrap = directory / "instances.json"
        bootstrap.write_text(json.dumps({"offline": {**data_manager.basic_config_default,
                                                     "DATA_PATH": work, "STORAGE_TYPE": "JSON", "STORAGE_DETAILS": {}}}))
        with patch.object(data_manager, "config_file", bootstrap):
            data_manager.load_basic_configuration("offline")
        async with (
            wire.serve() as connector,
            Red(command_prefix="!", cli_flags=parse_cli_flags([]), bot_dir=directory) as bot,
        ):
            bot.http.connector = connector
            watched = Counter()

            def record(event, **fields):
                watched[event] += 1

            observer = TrafficObserver(bot, record)
            if args.observer:
                observer.install()
            try:
                rows = await asyncio.wait_for(transactions(bot, wire, args.samples, args.busy, args.baseline), 180)
            finally:
                observer.close()
            if args.observer and watched["http_attempt_started"] != sum(
                    "method" in e and e["name"] not in {"defer", "followup"} for e in wire.events):
                raise AssertionError("Incorrect observer coverage")
    return {
        **vars(args), "audit_posts": len(wire.accepted), "samples_ms": rows,
        "medians_ms": {key: median(r[key] for r in rows) for key in rows[0]}, "timeline": wire.events,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=128)
    parser.add_argument("--busy", action="store_true")
    parser.add_argument("--observer", action="store_true")
    parser.add_argument("--baseline", action="store_true", help="Run with production code at eb04474 on PYTHONPATH")
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")
    print(json.dumps(asyncio.run(run(args))))
