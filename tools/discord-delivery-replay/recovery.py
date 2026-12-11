"""Replay a lost audit acknowledgement across two SQLite publisher instances."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time

import aiohttp
import discord
from fixtures import AUDIT, GUILD, TARGET, guild_payload
from wire import Wire

from NHCogs.nhmoderation.audit_outbox import AuditOutbox, AuditPublisher


async def replay(*, late=False):
    wire = Wire("lost-response")
    with TemporaryDirectory() as work:
        path = Path(work) / "audit.sqlite"
        async with (
            wire.serve() as connector,
            discord.Client(intents=discord.Intents.none(), connector=connector) as bot,
        ):
            state = bot._connection
            state.user = discord.ClientUser(state=state, data=await bot.http.static_login("offline-only"))
            channel = discord.Guild(state=state, data=guild_payload()).get_channel(AUDIT)

            async def publish(part):
                assert (part.guild_id, part.channel_id) == (GUILD, AUDIT)
                return await channel.send(embed=discord.Embed.from_dict(part.payload), nonce=part.nonce,
                                          allowed_mentions=discord.AllowedMentions.none())

            received = time()
            first = AuditOutbox(path)
            first.open()
            try:
                nonce = first.append(GUILD, AUDIT, received, {"description": f"<@{TARGET}> lost receipt"})
                try:
                    await first.deliver(nonce, publish)
                except aiohttp.ServerDisconnectedError:
                    pass
                else:
                    raise AssertionError("Expected the server to accept the POST and drop the connection")
            finally:
                first.close()

            now = received + (31 if late else 1)
            restarted = AuditOutbox(path, clock=lambda: now)
            restarted.open()
            next_nonce = restarted.append(GUILD, AUDIT, now, {"description": "Later post"}) if late else nonce
            confirmed = asyncio.Event()
            notices = []

            async def dispatch(guild_id, channel_id, pending_nonce):
                await restarted.deliver(pending_nonce, publish)
                confirmed.set()

            async def report(guild_id, detail):
                notices.append(detail)

            publisher = AuditPublisher(restarted, dispatch, report)
            worker = asyncio.create_task(publisher.run())
            try:
                await asyncio.wait_for(confirmed.wait(), 4)
                if late:
                    due, wake = restarted.schedule(set(), 1)
                    assert not due and wake > 0
                    now = received + 86400
                    assert restarted.expire() == {GUILD: 1}
                assert restarted.schedule(set(), 1) == ([], None)
            finally:
                publisher.stop()
                await worker
                restarted.close()
    return check_attempts(wire, nonce, next_nonce, notices, late)


def check_attempts(wire, nonce, next_nonce, notices, late):
    attempts = [event for event in wire.events if event["name"] == "audit-post"]
    assert [event["status"] for event in attempts] == [None, 200]
    assert [event["nonce"] for event in attempts] == [nonce, next_nonce]
    assert all(event["enforce_nonce"] for event in attempts)
    assert len(wire.accepted) == 1 + int(late)
    assert len(notices) == int(late)
    return {"attempts": len(attempts), "accepted": len(wire.accepted), "expired": int(late), "pending": 0}


async def main():
    return {"discord": discord.__version__, "recent": await replay(), "past_retry_window": await replay(late=True)}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(main())))
