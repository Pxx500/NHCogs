"""Verify Discord bucket headers and Red reload behavior with synthetic traffic."""

import asyncio
import json
from http import HTTPStatus
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import discord
from fixtures import AUDIT, SOURCE, TARGET, guild_payload
from redbot.__main__ import parse_cli_flags
from redbot.core import data_manager
from redbot.core.bot import Red
from wire import COOLDOWN, Wire

from NHCogs.discord_admission import Priority, _bucket_expiry, for_bot
from NHCogs.traffic.transport import TrafficObserver


class ExhaustedChannel(Wire):
    async def respond(self, request):
        response = await super().respond(request)
        if request.path.endswith(f"/channels/{AUDIT}/messages"):
            response.headers.update({
                "X-RateLimit-Bucket": "create-message",
                "X-RateLimit-Limit": "2",
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset-After": "0.5",
            })
        return response


class LimitedLookup(Wire):
    def limit_response(self, name, status, payload):
        if name == "audit-lookup" and not self.fault_injected:
            self.fault_injected = True
            return HTTPStatus.TOO_MANY_REQUESTS, {"global": True, "retry_after": COOLDOWN}
        return status, payload


async def check_cancelled_lookup():
    wire = LimitedLookup("quiet")
    async with wire.serve() as connector, discord.Client(intents=discord.Intents.none(), connector=connector) as bot:
        state = bot._connection
        state.user = discord.ClientUser(state=state, data=await bot.http.static_login("offline-only"))
        guild = discord.Guild(state=state, data=guild_payload())
        gate = for_bot(bot)

        async def read():
            return [entry async for entry in guild.audit_logs(limit=5)]

        async with asyncio.timeout(3):
            lookup = asyncio.create_task(gate.run_scoped(Priority.AUDIT, ("audit-log", guild.id), read))
            while bot.http._global_over.is_set():  # noqa: ASYNC110 - wait until the client owns the retry
                await asyncio.sleep(.001)
            lookup.cancel()
            result, = await asyncio.gather(lookup, return_exceptions=True)
            assert isinstance(result, asyncio.CancelledError)
            await gate.run(Priority.ENFORCEMENT, guild.ban, discord.Object(id=TARGET), delete_message_seconds=0)
            while gate._active:  # noqa: ASYNC110 - the lookup retry can finish after the ban
                await asyncio.sleep(.001)
        assert bot.http._global_over.is_set()
        assert [event["status"] for event in wire.events if event["name"] == "audit-lookup"] == [429, 200]
        assert sum(event["name"] == "ban" for event in wire.events) == 1


async def check_bucket(observer_enabled):
    wire = ExhaustedChannel("quiet")
    async with wire.serve() as connector, discord.Client(intents=discord.Intents.none(), connector=connector) as bot:
        state = bot._connection
        state.user = discord.ClientUser(state=state, data=await bot.http.static_login("offline-only"))
        guild = discord.Guild(state=state, data=guild_payload())
        audit = guild.get_channel(AUDIT)
        source = guild.get_channel(SOURCE)
        observer = TrafficObserver(bot, lambda *args, **kwargs: None)
        if observer_enabled:
            observer.install()
        try:
            async def post(channel):
                await channel.send(embed=discord.Embed(description="workshop opening"))

            # The first client call is still completing its rate-limit refresh. Its
            # observed bucket applies only to that route and major channel ID.
            first = asyncio.create_task(post(audit))
            async with asyncio.timeout(3):
                while not _bucket_expiry(bot.http, ("messages", AUDIT)):  # noqa: ASYNC110 - client state has no event
                    await asyncio.sleep(.001)
                gate = for_bot(bot)
                entered = []

                async def submit(channel):
                    entered.append(channel.id)
                    await post(channel)

                deferred = asyncio.create_task(gate.run_scoped(Priority.BACKGROUND, ("messages", AUDIT), submit, audit))
                await asyncio.sleep(0)
                await gate.run_scoped(Priority.AUDIT, ("messages", SOURCE), submit, source)
                assert entered == [SOURCE] and not deferred.done(), entered
                await asyncio.gather(first, deferred)
            assert entered == [SOURCE, AUDIT], entered
            names = [event["name"] for event in wire.events]
            assert names == ["login", "audit-post", "public-result", "audit-post"], names
            return names
        finally:
            observer.close()


async def check_red_reload(work):
    config_file = work / "instances.json"
    config_file.write_text(json.dumps({"offline": {**data_manager.basic_config_default, "DATA_PATH": str(work),
                                                  "STORAGE_TYPE": "JSON", "STORAGE_DETAILS": {}}}))
    with patch.object(data_manager, "config_file", config_file):
        data_manager.load_basic_configuration("offline")
    async with Red(command_prefix="!", cli_flags=parse_cli_flags([]), bot_dir=work, intents=discord.Intents.all()) as bot:
        original_request = bot.http.request
        for first_removed in ("DiscordTraffic", "NHModeration"):
            await bot.load_extension(find_spec("NHCogs"))
            assert bot.get_cog("DiscordTraffic") and bot.get_cog("NHModeration")
            assert bot.http.request != original_request
            gate = bot._nh_discord_admission
            release = asyncio.Event()
            active = asyncio.create_task(gate.run_interaction_reply(release.wait))
            global_over = asyncio.Event()
            with patch.object(bot.http, "_global_over", global_over):
                waiting = asyncio.create_task(gate.run(Priority.AUDIT, asyncio.sleep, 0))
                await asyncio.sleep(0)
                assert not waiting.done() and not active.done()
                await bot.remove_cog(first_removed)
                await bot.unload_extension("NHCogs")
                assert not bot.cogs and bot.http.request == original_request
                assert isinstance((await asyncio.gather(waiting, return_exceptions=True))[0], asyncio.CancelledError)
                await bot.load_extension(find_spec("NHCogs"))
                assert gate is not bot._nh_discord_admission
                release.set()
                await active
                assert bot._nh_discord_admission._active == 0
                await bot.unload_extension("NHCogs")
            assert bot.http.request == original_request


async def main():
    await check_cancelled_lookup()
    print("An abandoned audit lookup completed its global retry and the ban reached the server")
    for enabled in (False, True):
        names = await check_bucket(enabled)
        print(f"discord.py {discord.__version__}, observer={enabled}: {names}")
    with TemporaryDirectory() as work:
        await check_red_reload(Path(work))
    print("Red reloaded all NHCogs with each observer unload order, cancelled queued work and settled the active reply")


if __name__ == "__main__":
    asyncio.run(main())
