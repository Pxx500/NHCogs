"""Measure foreground submission to discord.py HTTP entry on a loopback server."""

import argparse
import asyncio
import json
from collections import Counter
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from math import ceil
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns, process_time_ns, time
from unittest.mock import patch

import discord
from fixtures import AUDIT, GUILD, SOURCE, TARGET, guild_payload
from wire import Wire

from NHCogs.discord_admission import Priority, for_bot
from NHCogs.nhmoderation.audit_outbox import AuditOutbox, AuditPublisher
from NHCogs.traffic.transport import TrafficObserver

CASES = ("quiet", "parked", "draining", "simultaneous", "intake", "route-limit", "global-limit", "restart", "shared-route", "mixed")
CLOCK = ContextVar("submission", default=None)


def distribution(samples):
    ordered = sorted(samples)
    return {
        "n": len(ordered),
        "median_ms": median(ordered),
        "p95_ms": ordered[ceil(len(ordered) * 0.95) - 1],
        "p99_ms": ordered[ceil(len(ordered) * 0.99) - 1],
        "max_ms": ordered[-1],
    }


class AuditLoad:
    def __init__(self, path, gate, guild, wire, case):
        self.store = AuditOutbox(path)
        self.gate = gate
        self.channel = guild.get_channel(AUDIT)
        self.wire = wire
        self.case = case
        self.completed = asyncio.Event()
        self.queued = 0 if case == "quiet" else 24
        self.errors = []
        self.publisher = AuditPublisher(self.store, self.dispatch, self.report)
        self.task = None
        self.writer = None
        self.maintenance = []

    async def insert(self, first, count):
        for i in range(first, first + count):
            await self.store.io(self.store.append, GUILD, AUDIT, time(), {"description": f"<@{GUILD + 100 + i}>"})
            self.publisher.wake()

    async def publish(self, part):
        return await self.channel.send(embed=discord.Embed.from_dict(part.payload), nonce=part.nonce)

    async def dispatch(self, guild_id, channel_id, nonce):
        await self.gate.run_message(Priority.AUDIT, channel_id, self.store.deliver, nonce, self.publish)
        if len(self.wire.accepted) == self.queued:
            self.completed.set()

    async def report(self, guild_id, detail):
        self.errors.append(detail)

    async def start(self, bot, path, samples):
        await self.store.io(self.store.open)
        await self.insert(0, self.queued)
        if self.case == "restart":
            await self.store.io(self.store.close)
            self.store = AuditOutbox(path)
            await self.store.io(self.store.open)
            self.publisher = AuditPublisher(self.store, self.dispatch, self.report)
        if self.case not in {"parked", "quiet"}:
            self.task = asyncio.create_task(self.publisher.run())
            await self.wire.audit_started.wait()
            if self.case == "global-limit":
                while bot.http._global_over.is_set():  # noqa: ASYNC110
                    await asyncio.sleep(0)
        if self.case == "mixed":
            msg = self.channel.get_partial_message(GUILD + 500)
            for _ in range(24):
                self.maintenance.append(asyncio.create_task(self.gate.run_scoped(
                    Priority.BACKGROUND, ("edit-message", self.channel.id), msg.edit, content="Scheduled update"
                )))
        if self.case == "intake":
            self.queued += samples
            self.writer = asyncio.create_task(self.insert(24, samples))

    async def drain(self):
        if self.writer:
            await self.writer
        if self.queued and not self.task:
            self.task = asyncio.create_task(self.publisher.run())
        if self.queued:
            await self.completed.wait()
        pending = await self.store.io(self.store.schedule, set(), 2)
        if self.errors or len(self.wire.accepted) != self.queued or pending != ([], None):
            raise AssertionError("Audit backlog did not reconcile")

    async def close(self):
        await asyncio.gather(*self.maintenance)
        if self.writer:
            await self.writer
        self.publisher.stop()
        if self.task:
            await self.task
        await self.store.io(self.store.close)


@asynccontextmanager
async def heartbeat():
    lag = []

    async def observe():
        loop = asyncio.get_running_loop()
        while True:
            start = loop.time()
            await asyncio.sleep(.005)
            lag.append(max(0, (loop.time() - start - .005) * 1000))

    beat = asyncio.create_task(observe())
    try:
        yield lag
    finally:
        beat.cancel()
        await asyncio.gather(beat, return_exceptions=True)


@contextmanager
def instrument_http(bot):
    original = bot.http.request

    async def http_entry(route, *pos, **kwargs):
        sample = CLOCK.get()
        if sample:
            sample["entry_ms"] = (perf_counter_ns() - sample["start"]) / 1e6
        return await original(route, *pos, **kwargs)

    with patch.object(bot.http, "request", http_entry):
        yield


async def foreground(guild, gate, args):
    bot = guild._state._get_client()
    lanes = {p.name: {"entry_ms": [], "eligible": [], "completion_ms": []} for p in (Priority.ENFORCEMENT, Priority.REPLY)}
    async def probe(p, operation, *pos, **kwargs):
        shared_reply = args.case == "shared-route" and p == Priority.REPLY
        eligible = bot.http._global_over.is_set() and not (shared_reply and ("messages", AUDIT) in gate._busy)
        sample = {"start": perf_counter_ns()}
        token = CLOCK.set(sample)
        try:
            if args.direct:
                await operation(*pos, **kwargs)
            elif p == Priority.REPLY:
                await gate.run_message(p, AUDIT if shared_reply else SOURCE, operation, *pos, **kwargs)
            else:
                await gate.run(p, operation, *pos, **kwargs)
        finally:
            CLOCK.reset(token)
        lanes[p.name]["completion_ms"].append((perf_counter_ns() - sample["start"]) / 1e6)
        lanes[p.name]["entry_ms"].append(sample["entry_ms"])
        lanes[p.name]["eligible"].append(eligible)

    for _ in range(args.samples):
        ban = probe(Priority.ENFORCEMENT, guild.ban, discord.Object(id=TARGET), delete_message_seconds=0)
        reply = probe(Priority.REPLY, guild.get_channel(AUDIT if args.case == "shared-route" else SOURCE).send, "Moderator reply")
        if args.case in {"simultaneous", "shared-route"}:
            await asyncio.gather(ban, reply)
        else:
            await ban
            await reply
    return lanes


async def measure(bot, guild, wire, path, args):
    gate = for_bot(bot)
    load = AuditLoad(path, gate, guild, wire, args.case)
    try:
        # Keep audit scheduling identical in both arms. Vary only the foreground call.
        await load.start(bot, path, args.samples)
        async with heartbeat() as lag:
            cpu = process_time_ns()
            lanes = await foreground(guild, gate, args)
            cpu_ms = (process_time_ns() - cpu) / 1e6
        await load.drain()
    finally:
        await load.close()
        gate.close()
    return {
        "samples": lanes, "summary": {p: {k: distribution(v) if v else None for k, v in data.items() if k != "eligible"} for p, data in lanes.items()},
        "loop_lag_ms": distribution(lag) if lag else None, "foreground_process_cpu_ms": cpu_ms,
        "requests": dict(Counter(e["name"] for e in wire.events)), "audit_accepted": len(wire.accepted),
        "timeline": wire.events,
    }


async def run(args):
    wire = Wire("route-limit" if args.case == "shared-route" else args.case)
    with TemporaryDirectory() as work:
        async with wire.serve() as connector, discord.Client(intents=discord.Intents.none(), connector=connector) as bot:
            state = bot._connection
            state.user = discord.ClientUser(state=state, data=await bot.http.static_login("offline-only"))
            guild = discord.Guild(state=state, data=guild_payload())
            observed = Counter()

            def record(event, **fields):
                observed[event] += 1

            observer = TrafficObserver(bot, record)
            with instrument_http(bot):
                if args.observer:
                    observer.install()
                try:
                    result = await asyncio.wait_for(measure(bot, guild, wire, Path(work) / "audit.sqlite", args), 120)
                    coverage = observer.coverage
                finally:
                    observer.close()
            if args.observer and coverage != "traced":
                raise AssertionError(f"Missed observer coverage at the client boundary: {coverage}")
            if args.case == "shared-route":
                names = [e["name"] for e in wire.events]
                if not wire.fault_injected or names.index("ban") >= names.index("staff-reply"):
                    raise AssertionError("A channel cooldown held up a ban on an independent route")
            if args.observer and observed["http_attempt_started"] != len(wire.events) - 1:
                raise AssertionError("Observer did not capture every HTTP attempt after login")
            return {**vars(args), "discord": discord.__version__, "observer_events": observed, "coverage": coverage, **result}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("case", choices=CASES)
    parser.add_argument("--samples", type=int, default=128)
    parser.add_argument("--direct", action="store_true")
    parser.add_argument("--observer", action="store_true")
    options = parser.parse_args()
    if options.samples < 1:
        parser.error("--samples must be positive")
    print(json.dumps(asyncio.run(run(options))))
