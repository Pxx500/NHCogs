"""Exercise the Punish modal and NHModeration member listener without Discord credentials."""

import argparse
import asyncio
import json
import sqlite3
from collections import Counter
from contextlib import asynccontextmanager, closing
from http import HTTPStatus
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter, process_time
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
    MOD,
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
    "public-role-sequences",
    "join-and-roles",
    "disk-full",
    "channel-made-public",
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
        return conn.execute("SELECT COUNT(*) FROM audit_parts").fetchone()[0]


async def enable_cases(audit, guild):
    # The benchmark baseline predates the ledger.
    from NHCogs.nhmoderation.case_import import RedSnapshot  # noqa: PLC0415

    snapshot = RedSnapshot(
        guild_id=guild.id, bot_id=guild.me.id, digest="offline", imported_at=audit.history.utc_now(),
        cases={}, log_settings={"mod_log": MODLOG, "latest_case_number": 0}, warnings={}, mutes={}, mod={},
    )
    await asyncio.to_thread(audit.history._store.import_red_cases, snapshot)
    await audit.history.initialize()
    audit.cases_active = guild.id in audit.history.imported_guilds
    await audit.config.guild(guild).set_raw("transparency_channel_id", value=MODLOG)


@asynccontextmanager
async def active_moderation(audit):
    # Expose only the active service. Loading the whole cog would start unrelated
    # startup reconciliation and consume the queued audit fixtures too early.
    get_cog = audit.bot.get_cog

    def lookup(name):
        return audit if name == "NHModeration" else get_cog(name)

    posted = asyncio.Event()
    receipt = audit.case_publications.receipt

    async def record(*args):
        await receipt(*args)
        posted.set()

    with patch.object(audit.bot, "get_cog", lookup), patch.object(audit.case_publications, "receipt", record):
        worker = asyncio.create_task(audit.case_publications.run())
        try:
            yield posted
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)


async def prepare(bot, public=False, *, baseline=False):
    state = bot._connection
    state.user = discord.ClientUser(state=state, data=await bot.http.static_login("offline-only"))
    data = guild_payload()
    if public:
        data["roles"][0]["permissions"] = str(discord.Permissions(view_channel=True).value)
    guild = discord.Guild(state=state, data=data)
    state._add_guild(guild)
    bot._red_ready.set()
    support = OperationalSupport(bot)
    await support.settings_store.initialize()
    await support.operational_errors.initialize()
    audit = NHModeration(bot, support)
    honeypot = Honeypot(bot, support)
    if baseline:
        await modlog._init(bot)
        await modlog.set_modlog_channel(guild, guild.get_channel(MODLOG))
        await audit.history.initialize()
    else:
        await enable_cases(audit, guild)
    # Match the production cog's connection lifetime on both measured revisions.
    # Opening and checkpointing a fresh SQLite connection per ban changes latency.
    honeypot._message_registry.open(flush_interval=1.0)
    await honeypot._message_registry.initialize()
    honeypot._case_store.open()
    await asyncio.to_thread(honeypot._case_store.initialize, startup=True)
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


async def edit(audit, guild, channel, before, after):
    await audit.config.guild(guild).set_raw("audit_events", "message_edit", value={"enabled": True, "channel": channel})
    source = guild.get_channel(SOURCE)
    versions = [guild._state.create_message(channel=source, data=message(GUILD + 400, SOURCE, TARGET, content))
                for content in (before, after)]
    await audit.on_audit_message_edit(*versions)


async def full_disk_edit(audit, guild, wire):
    store = audit.audit.outbox

    def cap_file():
        # Restrict only this temporary SQLite database, never fill the host filesystem.
        with store._database.connection() as conn:
            pages = conn.execute("PRAGMA page_count").fetchone()[0]
            conn.execute(f"PRAGMA max_page_count = {int(pages)}")

    await store.io(cap_file)
    await edit(audit, guild, EVIDENCE, chr(0x7532) * 2000, chr(0x4e59) * 2000)
    wire.refused = audit.audit.unaccepted[guild.id]
    if wire.refused != 1 or await store.io(store.schedule, set(), 2) != ([], None):
        raise AssertionError("SQLite exhaustion must reject only the audit edit and keep no partial post")


async def first_wave(audit, guild, wire, size):
    if wire.scenario == "channel-made-public":
        audit_channel = guild.get_channel(AUDIT)
        audit_channel._fill_overwrites({"permission_overwrites": [
            {"id": str(GUILD), "type": 0, "allow": "0", "deny": str(discord.Permissions(view_channel=True).value)}
        ]})
        await edit(audit, guild, AUDIT, "Private original", "Private revision")
        if await audit.audit.outbox.io(audit.audit.outbox.schedule, set(), 2) == ([], None):
            raise AssertionError("Private edit must be accepted while the channel is private")
        audit_channel._fill_overwrites({"permission_overwrites": []})
    elif wire.scenario == "join-and-roles":
        await audit.config.guild(guild).set_raw("audit_events", "user_join", value={"enabled": True, "channel": AUDIT})
        joined = discord.Member(data=member(GUILD + 101), state=guild._state, guild=guild)
        await audit.on_audit_member_join(joined)
        await role_sequences(audit, guild, first=2, stop=5, mark=wire.mark)
    elif wire.scenario.endswith("role-sequences"):
        await role_sequences(audit, guild, first=0, stop=2, mark=wire.mark)
    else:
        await intake(audit, guild, 0, size)


async def reopen_moderation(bot, support):
    audit = NHModeration(bot, support)
    await audit.history.initialize()
    audit.cases_active = GUILD in audit.history.imported_guilds
    return audit


async def start_consumer(audit, bot, support, wire, database):
    if wire.scenario == "restart-unsent":
        if wire.audit_count or wire.accepted or not await asyncio.to_thread(pending_count, database):
            raise AssertionError("Expected persisted intake before worker startup")
        await audit.audit.outbox.io(audit.audit.outbox.close)
        audit = await reopen_moderation(bot, support)
    wire.initial_parts = await asyncio.to_thread(pending_count, database)
    await audit.audit.start_delivery()
    return audit


async def exercise(bot, wire, size):
    guild, support, audit, honeypot, modal, submission = await prepare(
        bot, public=wire.scenario in {"public-role-sequences", "join-and-roles", "channel-made-public"}
    )
    wire.mark("first-wave-start")
    database = data_manager.cog_data_path(audit) / "audit-delivery.sqlite"
    await audit.audit.outbox.io(audit.audit.outbox.open)
    await first_wave(audit, guild, wire, size)
    wire.mark("first-wave-persisted")
    audit = await start_consumer(audit, bot, support, wire, database)
    try:
        if size or wire.scenario.endswith("role-sequences"):
            await wire.audit_started.wait()
        if wire.scenario.endswith("role-sequences"):
            # The observed examples are separated by twenty minutes. Once the first
            # window has closed, the second is independent without a 20-minute test.
            await role_sequences(audit, guild, first=2, stop=5, mark=wire.mark)
        if wire.scenario == "restart-inflight":
            await audit.audit.stop_delivery()
            audit = await reopen_moderation(bot, support)
            await audit.audit.start_delivery()
            wire.release_response.set()
        if wire.scenario == "global-limit":
            while bot.http._global_over.is_set():  # noqa: ASYNC110 - discord.py exposes only the inverse event
                await asyncio.sleep(0)

        async def submit():
            wire.mark("submit")
            await modal.on_submit(submission)
            wire.mark("complete")

        async def second_wave():
            wire.mark("second-wave-start")
            if wire.scenario == "disk-full":
                await full_disk_edit(audit, guild, wire)
            else:
                await intake(audit, guild, size, size)
            wire.mark("second-wave-persisted")

        async with active_moderation(audit) as posted:
            await asyncio.gather(submit(), second_wave())
            if wire.scenario != "failed-evidence":
                await asyncio.wait_for(posted.wait(), 10)
        while await asyncio.to_thread(pending_count, database):
            if audit.audit._publishing.done():
                await audit.audit._publishing
                raise RuntimeError("Audit worker exited prematurely")
            await asyncio.sleep(0.005)
    finally:
        await audit.audit.stop_delivery()
        tasks = list(honeypot._post_ban_sweep_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await honeypot._message_registry.close()
        await asyncio.to_thread(honeypot._case_store.close)
    wire.mark("queue-empty")
    wire.reported_errors = await support.operational_errors.active_count(guild.id)


def check_role_examples(wire):
    expected_roles = [list(map(str, (EV, IV))), list(map(str, (FEATURES, STONE, VSCODE)))]
    actions = (("Removed", "Added"), ("Added", "Added", "Added"))
    for post, roles, verbs in zip(wire.audit_bodies, expected_roles, actions, strict=True):
        description = post["embeds"][0]["description"]
        if any(f"{verb}: <@&{role}>" not in description for verb, role in zip(verbs, roles, strict=True)):
            inputs = [event for event in wire.events if event["name"] == "role-change-input"]
            raise AssertionError(f"Incorrect role changes in {wire.audit_bodies}; synthetic inputs: {inputs}")
        has_reason = "Synthetic role update" in description
        if f"<@{MOD}>" not in description or has_reason != (wire.scenario == "role-sequences"):
            raise AssertionError(f"Incorrect role attribution in synthetic post: {post}")
    if wire.role_mentions != expected_roles:
        raise AssertionError(f"Incorrect role change grouping: {wire.role_mentions}")


def check_inputs(wire, size):
    if wire.scenario == "join-and-roles":
        if len(wire.audit_bodies) != 1:
            raise AssertionError("Expected the join and the three role grants in one post")
        description = wire.audit_bodies[0]["embeds"][0]["description"]
        pieces = ["Member joined", *(f"Added: <@&{role}>" for role in (FEATURES, STONE, VSCODE))]
        offsets = [description.index(piece) for piece in pieces]
        if sorted(offsets) != offsets or wire.subjects != [GUILD + 101]:
            raise AssertionError(f"Incorrect joined-member timeline: {description}")
        return 1
    count = size * 2
    if wire.scenario.endswith("role-sequences"):
        count = 2
        check_role_examples(wire)
    if sorted(wire.subjects) != list(range(GUILD + 100, GUILD + 100 + count)):
        raise AssertionError("Delivered audit member identities differ from the input wave")
    return count


def check_audit(wire, size):
    audit = [e for e in wire.events if e["name"] == "audit-post"]
    accepted = [e["nonce"] for e in audit if e["status"] == HTTPStatus.OK]
    posts = check_inputs(wire, size)
    unconfirmed = wire.accepted.keys() - set(accepted)
    if unconfirmed:
        raise AssertionError("Unexpected unconfirmed audit posts")
    if len(set(accepted)) != len(accepted) or len(wire.accepted) > posts:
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
        if len(recovered) != 1 or recovered[0]["message_id"] != lost["message_id"]:
            raise AssertionError("Ambiguous send did not recover its original message")
    return unconfirmed


def summarize(wire, size):
    names = [e["name"] for e in wire.events]
    required = ["submit", "defer", "evidence"]
    if wire.scenario != "failed-evidence":
        required += ["source-delete", "ban", "evidence-update", "public-result"]
        published = [e for e in wire.events if e["name"] == "modlog" and e["status"] == HTTPStatus.OK]
        if len(published) != 1 or names.index("modlog") < names.index("ban"):
            raise AssertionError(f"Expected one successful case publication after the ban: {names}")
    elif any(name in names for name in ("source-delete", "ban", "modlog")):
        raise AssertionError("Failed evidence capture permitted an irreversible effect")
    required += ["followup", "complete"]
    positions = [names.index(name) for name in required]
    if positions != sorted(positions) or names.count("ban") != int(
        wire.scenario != "failed-evidence"
    ):
        raise AssertionError(f"Unexpected moderation sequence: {names}")
    unconfirmed = check_audit(wire, size)
    starts = {name: next(e["ms"] for e in wire.events if e["name"] == name) for name in required}
    if "modlog" in names:
        starts["modlog"] = wire.events[names.index("modlog")]["ms"]
    return {
        "scenario": wire.scenario,
        "red": redbot.__version__,
        "discord": discord.__version__,
        "audit_records": {
            "join-and-roles": 4, "role-sequences": 5, "public-role-sequences": 5,
            "disk-full": 1, "channel-made-public": 1,
        }.get(wire.scenario, size * 2),
        "server_accepted": len(wire.accepted),
        "unconfirmed": len(unconfirmed),
        "active_errors": wire.reported_errors,
        "attempts": dict(
            Counter(e["method"] for e in wire.events if "method" in e and e["name"] != "login")
        ),
        "from_submit_ms": {name: round(starts[name] - starts["submit"], 3) for name in starts},
        "events": wire.events,
        "role_example_posts": wire.audit_bodies if not size and wire.audit_bodies else None,
        "unaccepted_intake": getattr(wire, "refused", 0),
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
                start, cpu = perf_counter(), process_time()
                await asyncio.wait_for(exercise(bot, wire, size), timeout=120)
                elapsed, cpu_time = perf_counter() - start, process_time() - cpu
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
    return {**summarize(wire, size), "first_wave_pending_posts": wire.initial_parts,
            "duration_s": elapsed, "process_cpu_s": cpu_time, "observer": dict(observed) if observe else None}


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
    size = 0 if args.scenario in {"quiet", "role-sequences", "public-role-sequences", "join-and-roles", "disk-full", "channel-made-public"} else args.burst_size
    result = asyncio.run(run(args.scenario, size, args.observer))
    print(json.dumps(result))
    if args.require_confirmation and result["unconfirmed"]:
        parser.exit(1, "The audit queue finished with an unconfirmed send\n")
