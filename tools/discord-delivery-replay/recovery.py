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


async def replay():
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

            first = AuditOutbox(path)
            first.open()
            try:
                nonce = first.append(GUILD, AUDIT, time(), {"description": f"<@{TARGET}> lost receipt"})
                try:
                    await first.deliver(nonce, publish)
                except aiohttp.ServerDisconnectedError:
                    pass
                else:
                    raise AssertionError("Expected the server to accept the POST and drop the connection")
            finally:
                first.close()

            restarted = AuditOutbox(path)
            restarted.open()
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
                assert restarted.schedule(set(), 1) == ([], None)
            finally:
                publisher.stop()
                await worker
                restarted.close()
    attempts = [event for event in wire.events if event["name"] == "audit-post"]
    assert [event["status"] for event in attempts] == [None, 200]
    assert all(event["nonce"] == nonce and event["enforce_nonce"] for event in attempts)
    assert len(wire.accepted) == 1 and not notices
    return {"discord": discord.__version__, "attempts": len(attempts), "accepted": 1, "pending": 0}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(replay())))
