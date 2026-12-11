"""Recording replacement for the network beneath both discord.py transports."""

import asyncio
import json
import re
from contextlib import asynccontextmanager
from http import HTTPStatus
from itertools import count
from time import perf_counter

from aiohttp import TCPConnector, web
from fixtures import AUDIT, BOT, EVIDENCE, INTERACTION, MOD, MODLOG, SOURCE, message, user

COOLDOWN = 0.1


class LoopbackConnector(TCPConnector):
    """Preserve Discord request URLs and aiohttp trace hooks while connecting only to loopback."""

    def __init__(self, port):
        super().__init__()
        self.port = port

    async def _create_connection(self, req, traces, timeout):
        _, protocol = await self._loop.create_connection(self._factory, "127.0.0.1", self.port)
        return protocol


class Wire:
    def __init__(self, scenario):
        self.scenario = scenario
        self.origin = perf_counter()
        self.events = []
        self.ids = count(BOT + 1000)
        self.audit_started = asyncio.Event()
        self.release_response = asyncio.Event()
        self.audit_count = 0
        self.accepted = {}
        self.subjects = []
        self.role_mentions = []
        self.audit_bodies = []
        self.fault_injected = False

    def mark(self, name, **details):
        event = {"name": name, "ms": (perf_counter() - self.origin) * 1000, **details}
        self.events.append(event)
        return event

    @asynccontextmanager
    async def serve(self):
        app = web.Application()
        app.router.add_route("*", "/api/v10/{route:.*}", self.respond)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, "127.0.0.1", 0).start()
            async with LoopbackConnector(runner.addresses[0][1]) as connector:
                yield connector
        finally:
            await runner.cleanup()

    def limit_response(self, name, status, payload):
        limited = (name == "audit-post" and self.scenario in {"route-limit", "global-limit"}) or (
            name == "modlog" and self.scenario == "slow-modlog"
        )
        if limited and not self.fault_injected:
            self.fault_injected = True
            status, payload = (
                HTTPStatus.TOO_MANY_REQUESTS,
                {"retry_after": COOLDOWN, "global": self.scenario == "global-limit"},
            )
        return status, payload

    def accept(self, encoded, extra, nonce, payload):
        if extra["enforce_nonce"] and nonce in self.accepted:
            payload = self.accepted[nonce]
        else:
            self.accepted[nonce] = payload
            self.audit_bodies.append(encoded)
            description = encoded["embeds"][0]["description"]
            self.subjects.extend(int(uid) for uid in re.findall(r"<@(\d+)>", description) if int(uid) != MOD)
            self.role_mentions.append(re.findall(r"<@&(\d+)>", description))
        extra["message_id"] = payload["id"]
        return payload

    async def respond(self, request):
        method = request.method
        path = request.match_info["route"].split("/")
        name, payload = self.route(method, path)
        encoded = await request.json() if request.can_read_body else {}
        if name == "audit-post" and encoded.get("content") == "Moderator reply":
            name = "staff-reply"
        status = HTTPStatus.NO_CONTENT if name in {"source-delete", "ban"} else HTTPStatus.OK
        if name == "evidence" and self.scenario == "failed-evidence":
            status, payload = (
                HTTPStatus.FORBIDDEN,
                {"message": "Synthetic permission failure", "code": 50013},
            )
        status, payload = self.limit_response(name, status, payload)
        extra = {}
        if name == "audit-post":
            extra = {"nonce": encoded.get("nonce"), "enforce_nonce": encoded.get("enforce_nonce")}
        if name == "audit-post" and status == HTTPStatus.OK:
            # Model the short, recent-nonce server contract for this fault only.
            nonce = extra["nonce"]
            payload = self.accept(encoded, extra, nonce, payload)
            if self.scenario == "restart-inflight" and not self.fault_injected:
                self.fault_injected = True
                self.mark(name, method=method, status=None, **extra)
                self.audit_started.set()
                await self.release_response.wait()
                request.transport.abort()
                return web.Response()
            if self.scenario == "lost-response" and not self.fault_injected:
                self.fault_injected = True
                self.mark(name, method=method, status=None, **extra)
                self.audit_started.set()
                request.transport.abort()
                return web.Response()
        event = self.mark(name, method=method, status=status.value, **extra)
        # Model a small, equal network delay so unrelated coroutines can overlap.
        await asyncio.sleep(0.001)
        if name == "audit-post":
            if status == HTTPStatus.OK:
                self.audit_count += 1
            self.audit_started.set()
        event["response_ready_ms"] = (perf_counter() - self.origin) * 1000
        headers = {"Via": "offline"}
        if status == HTTPStatus.TOO_MANY_REQUESTS:
            headers["Retry-After"] = str(COOLDOWN)
            headers["X-RateLimit-Scope"] = "global" if payload["global"] else "user"
            if payload["global"]:
                headers["X-RateLimit-Global"] = "true"
        if status == HTTPStatus.NO_CONTENT:
            return web.Response(status=status, headers=headers)
        return web.Response(
            body=json.dumps(payload).encode(),
            status=status,
            content_type="application/json",
            headers=headers,
        )

    def route(self, method, path):  # noqa: PLR0911 - each return models one wire route
        if path == ["users", "@me"]:
            return "login", user(BOT)
        if path[0] == "interactions":
            return "defer", {"interaction": {"id": str(INTERACTION), "type": 5}}
        if path[0] == "webhooks":
            return "followup", message(next(self.ids), SOURCE, BOT)
        if path[0] == "guilds" and path[2] == "bans" and method == "PUT":
            return "ban", None
        if path[0] == "guilds" and path[2] == "audit-logs":
            return "audit-lookup", {"audit_log_entries": [], "users": []}
        if path[0] == "channels" and path[2] == "messages":
            channel = int(path[1])
            name = {
                EVIDENCE: "evidence",
                AUDIT: "audit-post",
                MODLOG: "modlog",
                SOURCE: "public-result",
            }[channel]
            if method == "DELETE":
                return ("source-delete" if channel == SOURCE else name + "-delete"), None
            if method == "PATCH":
                name += "-update"
            elif method != "POST":
                raise AssertionError((method, path))
            return name, message(path[-1] if method == "PATCH" else next(self.ids), channel, BOT)
        raise AssertionError(f"Unmodelled offline route: {method} {path[0:1]}")
