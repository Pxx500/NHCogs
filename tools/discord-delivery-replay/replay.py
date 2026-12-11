"""Exercise the Punish modal and NHModeration member listener without Discord credentials."""

import argparse
import asyncio
import json
import sqlite3
from collections import Counter
from contextlib import closing
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import discord
import redbot
from fixtures import (
    AUDIT,
    EV,
    EVIDENCE,
    FEATURES,
    GUILD,
    IV,
    MODLOG,
    SOURCE,
    STONE,
    TARGET,
    TIER,
    VSCODE,
    guild_payload,
    interaction,
    member,
    message,
    role_sequences,
)
from redbot.__main__ import parse_cli_flags
from redbot.core import data_manager, modlog
from redbot.core.bot import Red
from wire import Wire

from NHCogs.honeypot.honeypot import Honeypot
from NHCogs.honeypot.manual_punishment import (
    MemberAction,
    PunishmentDetailsModal,
    PunishmentSelection,
)
from NHCogs.nhmoderation.nhmoderation import NHModeration
from NHCogs.operational_support import OperationalSupport
from NHCogs.traffic.transport import TrafficObserver

SCENARIOS = (
    "quiet",
    "burst",
    "route-limit",
    "global-limit",
    "slow-modlog",
    "failed-evidence",
    "lost-response",
    "restart-unsent",
    "restart-inflight",
    "role-sequences",
)


async def intake(cog, guild, start, count):
    async def dispatch(offset):
        uid = GUILD + 100 + start + offset
        before = discord.Member(data=member(uid), state=guild._state, guild=guild)
        after = discord.Member(data=member(uid, [TIER]), state=guild._state, guild=guild)
        await cog.on_audit_member_update(before, after)

    await asyncio.gather(*(dispatch(offset) for offset in range(count)))


def pending_count(database):
    with closing(sqlite3.connect(database)) as conn:
        return conn.execute("SELECT COUNT(*) FROM role_audit_batches").fetchone()[0]


async def prepare(bot):
    state = bot._connection
    state.user = discord.ClientUser(state=state, data=await bot.http.static_login("offline-only"))
    guild = discord.Guild(state=state, data=guild_payload())
    state._add_guild(guild)
    bot._red_ready.set()
    await modlog._init(bot)
    await modlog.set_modlog_channel(guild, guild.get_channel(MODLOG))
    support = OperationalSupport(bot)
    await support.settings_store.initialize()
    await support.operational_errors.initialize()
    audit = NHModeration(bot, support)
    honeypot = Honeypot(bot, support)
    await audit.history.initialize()
    await asyncio.to_thread(honeypot._case_store.initialize)
    await honeypot._message_registry.initialize()
    await honeypot.config.guild(guild).manual_evidence_channel.set(EVIDENCE)
    await audit.config.guild(guild).audit_events.set(
        {"user_change": {"enabled": True, "channel": AUDIT}}
    )
    source = state.create_message(
        channel=guild.get_channel(SOURCE),
        data=message(GUILD + 50, SOURCE, TARGET, "Synthetic evidence"),
    )
    modal = PunishmentDetailsModal(
        honeypot._manual_punishment, source, PunishmentSelection(member_action=MemberAction.BAN)
    )
    modal.reason._value = "Synthetic reason"
    submission = interaction(state)
    return guild, support, audit, honeypot, modal, submission


async def exercise(bot, wire, size):
    guild, support, audit, honeypot, modal, submission = await prepare(bot)
    if wire.scenario == "role-sequences":
        await role_sequences(audit, guild)
    else:
        await intake(audit, guild, 0, size)
    if wire.scenario == "restart-unsent":
        # Reconstruct the consumer from the same disk before its first send.
        if wire.audit_count or wire.accepted:
            raise AssertionError("Unexpected publication before worker startup")
        audit = NHModeration(bot, support)
        await audit.history.initialize()
    worker = asyncio.create_task(audit.audit.deliver_roles())
    try:
        if size:
            await wire.audit_started.wait()
        if wire.scenario == "restart-inflight":
            # Stop the consumer after the server stored the first post, before its reply.
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            wire.release_response.set()
            audit = NHModeration(bot, support)
            await audit.history.initialize()
            worker = asyncio.create_task(audit.audit.deliver_roles())
        if wire.scenario == "global-limit":
            while bot.http._global_over.is_set():  # noqa: ASYNC110 - discord.py exposes only the inverse event
                await asyncio.sleep(0)

        async def submit():
            wire.mark("submit")
            await modal.on_submit(submission)
            wire.mark("complete")

        await asyncio.gather(submit(), intake(audit, guild, size, size))
        database = data_manager.cog_data_path(audit) / "moderation.sqlite"
        while await asyncio.to_thread(pending_count, database):
            if worker.done():
                await worker
                raise RuntimeError("Audit worker exited prematurely")
            await asyncio.sleep(0.005)
    finally:
        tasks = [worker, *honeypot._post_ban_sweep_tasks]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await honeypot._message_registry.close()
        await asyncio.to_thread(honeypot._case_store.close)
    wire.reported_errors = await support.operational_errors.active_count(guild.id)


def check_audit(wire, size):
    audit = [e for e in wire.events if e["name"] == "audit-post"]
    accepted = [e["nonce"] for e in audit if e["status"] == HTTPStatus.OK]
    posts = size * 2
    if wire.scenario == "role-sequences":
        posts = 2
        expected_roles = [list(map(str, (EV, IV))), list(map(str, (FEATURES, STONE, VSCODE)))]
        if wire.role_mentions != expected_roles:
            raise AssertionError(f"Incorrect role change grouping: {wire.role_mentions}")
    expected_subjects = list(range(GUILD + 100, GUILD + 100 + posts))
    if sorted(wire.subjects) != expected_subjects:
        raise AssertionError("Delivered audit member identities differ from the input wave")
    unconfirmed = wire.accepted.keys() - set(accepted)
    if unconfirmed and wire.scenario != "lost-response":
        raise AssertionError("Unexpected unconfirmed audit posts")
    if len(set(accepted)) != len(accepted) or len(wire.accepted) != posts:
        raise AssertionError("Audit count or nonce identity differs from input")
    if any(not e["nonce"] or not e["enforce_nonce"] for e in audit):
        raise AssertionError("Audit delivery lost its enforced nonce")
    if wire.scenario in {"global-limit", "route-limit", "slow-modlog"} and not wire.fault_injected:
        raise AssertionError("The simulated cooldown was never reached")
    if wire.scenario in {"global-limit", "route-limit"} and audit[0]["nonce"] != audit[1]["nonce"]:
        raise AssertionError("Retry changed the audit nonce")
    if wire.scenario in {"lost-response", "restart-inflight"}:
        lost = next(e for e in audit if e["status"] is None)
        recovered = [
            e for e in audit if e["status"] == HTTPStatus.OK and e["nonce"] == lost["nonce"]
        ]
        if unconfirmed:
            if unconfirmed != {lost["nonce"]} or wire.reported_errors != 1:
                raise AssertionError("Lost acknowledgement without a matching operational error")
        elif len(recovered) != 1 or recovered[0]["message_id"] != lost["message_id"]:
            raise AssertionError("Ambiguous send did not recover its original message")
    return unconfirmed


def summarize(wire, size):
    names = [e["name"] for e in wire.events]
    required = ["submit", "defer", "evidence"]
    if wire.scenario != "failed-evidence":
        required += ["source-delete", "ban", "modlog", "evidence-update", "public-result"]
    elif "ban" in names or "source-delete" in names:
        raise AssertionError("Failed evidence capture permitted an irreversible effect")
    required += ["followup", "complete"]
    positions = [names.index(name) for name in required]
    if positions != sorted(positions) or names.count("ban") != int(
        wire.scenario != "failed-evidence"
    ):
        raise AssertionError(f"Unexpected moderation sequence: {names}")
    unconfirmed = check_audit(wire, size)
    starts = {name: next(e["ms"] for e in wire.events if e["name"] == name) for name in required}
    return {
        "scenario": wire.scenario,
        "red": redbot.__version__,
        "discord": discord.__version__,
        "audit_records": 5 if wire.scenario == "role-sequences" else size * 2,
        "server_accepted": len(wire.accepted),
        "unconfirmed": len(unconfirmed),
        "active_errors": wire.reported_errors,
        "attempts": dict(
            Counter(e["method"] for e in wire.events if "method" in e and e["name"] != "login")
        ),
        "from_submit_ms": {name: round(starts[name] - starts["submit"], 3) for name in starts},
        "events": wire.events,
    }


async def run(scenario, size, observe):
    wire = Wire(scenario)
    with TemporaryDirectory() as work:
        directory = Path(work)
        bootstrap = directory / "instances.json"
        bootstrap.write_text(
            json.dumps(
                {
                    "offline": {
                        **data_manager.basic_config_default,
                        "DATA_PATH": work,
                        "STORAGE_TYPE": "JSON",
                        "STORAGE_DETAILS": {},
                    }
                }
            )
        )
        with patch.object(data_manager, "config_file", bootstrap):
            data_manager.load_basic_configuration("offline")
        async with (
            wire.serve() as connector,
            Red(command_prefix="!", cli_flags=parse_cli_flags([]), bot_dir=directory) as bot,
        ):
            bot.http.connector = connector
            observed = Counter()

            def observe_event(event, **fields):
                observed[event] += 1

            observer = TrafficObserver(bot, observe_event)
            if observe:
                observer.install()
            try:
                await asyncio.wait_for(exercise(bot, wire, size), timeout=60)
                if observe and (
                    observer.coverage != "traced" or not observed["http_attempt_started"]
                ):
                    raise AssertionError("TrafficObserver missed the real bot-token transport")
            finally:
                observer.close()
    server_attempts = sum(
        "method" in event and event["name"] not in {"defer", "followup"} for event in wire.events
    )
    if observe and observed["http_attempt_started"] != server_attempts:
        raise AssertionError(
            f"Trace captured {observed['http_attempt_started']} of {server_attempts} bot HTTP attempts"
        )
    return {**summarize(wire, size), "observer": dict(observed) if observe else None}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", choices=SCENARIOS)
    parser.add_argument(
        "--burst-size", type=int, default=8, help="Records per wave, two waves per busy run"
    )
    parser.add_argument(
        "--observer", action="store_true", help="Enable DiscordTraffic transport instrumentation"
    )
    parser.add_argument(
        "--require-confirmation",
        action="store_true",
        help="Fail if any accepted post remains unconfirmed",
    )
    args = parser.parse_args()
    if args.burst_size < 1:
        parser.error("--burst-size must be positive")
    size = 0 if args.scenario in {"quiet", "role-sequences"} else args.burst_size
    result = asyncio.run(run(args.scenario, size, args.observer))
    print(json.dumps(result))
    if args.require_confirmation and result["unconfirmed"]:
        parser.exit(1, "The audit queue finished with an unconfirmed send\n")
