import asyncio
import importlib.util
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

MODULE_PATH = Path(__file__).parents[1] / "NHCogs" / "traffic" / "transport.py"
SPEC = importlib.util.spec_from_file_location("nhcogs_traffic_transport_test", MODULE_PATH)
transport = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = transport


def setUpModule():
    SPEC.loader.exec_module(transport)


class HTTPClient:
    token = "test-token"

    def __init__(self, session):
        self._HTTPClient__session = session
        self.before_request = None
        self.calls = 0

    async def request(self, route, **kwargs):
        self.calls += 1
        if self.before_request is not None:
            await self.before_request()
        while True:
            async with self._HTTPClient__session.request(
                route.method, route.url, **kwargs
            ) as result:
                if result.status != 429:
                    return await result.json()


class Cog:
    pass


class NativeModerator(Cog):
    async def mod_command(self, ctx):
        return await ctx.http.request(ctx.route)

    async def refresh(self, http, route):
        await http.request(route)


class TrafficObserverTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.statuses = [200]
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

        async def respond(request):
            self.entered.set()
            await self.release.wait()
            status = self.statuses.pop(0)
            if status is None:
                return web.Response(body=b"invalid JSON", content_type="application/json")
            return web.json_response({"value": 42}, status=status, headers={"Retry-After": "0.5"})

        app = web.Application()
        app.router.add_route("*", "/{path:.*}", respond)
        self.server = TestServer(app)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        self.session = ClientSession()
        self.addAsyncCleanup(self.session.close)
        self.origin = self.server.make_url("/").origin()
        origin = patch.object(transport, "_DISCORD_ORIGIN", self.origin)
        origin.start()
        self.addCleanup(origin.stop)
        self.http = HTTPClient(self.session)
        self.bot = SimpleNamespace(
            http=self.http,
            get_channel={123: SimpleNamespace(guild=SimpleNamespace(id=456))}.get,
        )
        self.events = []
        self.observer = transport.TrafficObserver(self.bot, self.record)
        self.addCleanup(self.observer.close)

    def record(self, name, **fields):
        self.events.append((name, fields))

    def route(self, path="/channels/123/messages"):
        return SimpleNamespace(method="GET", url=str(self.server.make_url("/api/v10" + path)))

    async def test_one_logical_operation_records_two_attempts_and_ignores_shared_session(self):
        self.observer.install()
        self.observer.install()
        self.assertEqual(self.observer.coverage, "traced")
        async with self.session.get(self.route().url):
            pass
        self.statuses = [429, 200]

        self.assertEqual(await self.http.request(self.route()), {"value": 42})

        events = [
            (name, fields) for name, fields in self.events if not name.startswith("transport_")
        ]
        self.assertEqual(
            [name for name, _ in events],
            [
                "operation_started",
                "http_attempt_started",
                "http_attempt_response",
                "http_attempt_started",
                "http_attempt_response",
                "operation_finished",
            ],
        )
        self.assertEqual(len({fields["operation_id"] for _, fields in events}), 1)
        self.assertEqual({fields["guild_id"] for _, fields in events}, {456})
        self.assertEqual(
            {fields["route"] for _, fields in events}, {"/channels/{channel_id}/messages"}
        )
        responses = [fields for name, fields in events if name == "http_attempt_response"]
        self.assertEqual(
            [(fields["attempt"], fields["status"]) for fields in responses], [(1, 429), (2, 200)]
        )
        self.assertEqual(responses[0]["retry_after_ms"], 500)
        self.assertEqual(self.http.calls, 1)

    async def test_task_inheritance_does_not_count_matching_shared_session_request(self):
        async def shared_request():
            async with self.session.get(self.route().url):
                pass

        async def inherited_request():
            await asyncio.create_task(shared_request())

        self.http.before_request = inherited_request
        self.statuses = [200, 200]
        self.observer.install()

        await self.http.request(self.route())

        attempts = [
            fields["attempt"] for name, fields in self.events if name == "http_attempt_started"
        ]
        self.assertEqual(attempts, [1])

    async def test_concurrent_calls_are_separate_and_task_ids_correlate_sequential_calls(self):
        async def request_twice():
            await self.http.request(self.route())
            await self.http.request(self.route())

        self.statuses = [200, 200, 200, 200]
        self.observer.install()
        await asyncio.gather(request_twice(), request_twice())

        starts = [fields for name, fields in self.events if name == "operation_started"]
        attempts = [fields for name, fields in self.events if name == "http_attempt_response"]
        self.assertEqual(len({fields["operation_id"] for fields in starts}), 4)
        self.assertEqual(len({fields["task_id"] for fields in starts}), 2)
        self.assertEqual({fields["attempt"] for fields in attempts}, {1})
        self.assertEqual(
            {fields["operation_id"]: fields["task_id"] for fields in starts},
            {fields["operation_id"]: fields["task_id"] for fields in attempts},
        )

    async def test_cancellation_reaches_caller_and_closes_attempt_and_operation(self):
        self.release.clear()
        self.observer.install()
        request = asyncio.create_task(self.http.request(self.route()))
        await asyncio.wait_for(self.entered.wait(), timeout=2)

        request.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await request
        self.release.set()

        self.assertEqual(
            [name for name, _ in self.events if not name.startswith("transport_")],
            [
                "operation_started",
                "http_attempt_started",
                "http_attempt_cancelled",
                "operation_cancelled",
            ],
        )

    async def test_sink_failure_leaves_request_results_and_errors_unchanged(self):
        def broken_sink(*args, **kwargs):
            raise RuntimeError("sink unavailable")

        observer = transport.TrafficObserver(self.bot, broken_sink)
        self.addCleanup(observer.close)
        observer.install()
        self.assertEqual(await self.http.request(self.route()), {"value": 42})

        original_error = ValueError("original caller-facing error")

        async def fail():
            raise original_error

        self.http.before_request = fail
        with self.assertRaises(ValueError) as caught:
            await self.http.request(self.route())
        self.assertIs(caught.exception, original_error)
        self.assertEqual(self.http.calls, 2)

    async def test_session_replacement_restarts_trace_and_preserves_third_party_wrapper(self):
        self.observer.install()
        previous = self.http.request

        async def other_request(*args, **kwargs):
            return await previous(*args, **kwargs)

        self.http.request = other_request
        replacement = ClientSession()
        self.addAsyncCleanup(replacement.close)
        self.http._HTTPClient__session = replacement
        await self.http.request(self.route())

        self.assertIn("transport_changed", [name for name, _ in self.events])
        self.assertIn("http_attempt_response", [name for name, _ in self.events])
        self.assertEqual(self.session.trace_configs, [])
        self.observer.close()
        self.observer.close()
        self.assertIs(self.http.request, other_request)
        self.assertEqual(replacement.trace_configs, [])

        saved_count = len(self.events)
        observer = transport.TrafficObserver(self.bot, self.record)
        self.addCleanup(observer.close)
        observer.install()
        self.statuses = [200]
        await self.http.request(self.route())
        events = [name for name, _ in self.events[saved_count:]]
        self.assertEqual(events.count("operation_started"), 1)
        self.assertEqual(events.count("http_attempt_started"), 1)
        self.assertEqual(self.http.calls, 2)

    async def test_unload_during_request_suppresses_late_callbacks(self):
        self.release.clear()
        self.observer.install()
        request = asyncio.create_task(self.http.request(self.route()))
        await asyncio.wait_for(self.entered.wait(), timeout=2)
        self.observer.close()
        self.release.set()

        self.assertEqual(await request, {"value": 42})
        self.assertEqual(self.observer.coverage, "closed")
        self.assertEqual(
            [name for name, _ in self.events],
            ["transport_traced", "operation_started", "http_attempt_started", "transport_closed"],
        )

    async def test_route_values_queries_tokens_and_other_guild_claims_never_reach_sink(self):
        self.statuses = [200, 200]
        self.observer.install()
        route = self.route(
            "/channels/123/messages/789/reactions/secret_emoji/@me?token=secret_query"
        )
        route.guild_id = 999
        await self.http.request(route)
        await self.http.request(self.route("/webhooks/123/secret_webhook/messages/456"))

        starts = [fields for name, fields in self.events if name == "operation_started"]
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0]["guild_id"], 456)
        self.assertEqual(
            starts[0]["route"], "/channels/{channel_id}/messages/{message_id}/reactions/{emoji}/@me"
        )
        self.assertNotIn("secret", repr(self.events))

    async def test_same_task_direct_request_with_identical_route_is_outside_coverage(self):
        async def shared_request():
            async with self.session.get(self.route().url):
                pass

        self.http.before_request = shared_request
        self.statuses = [200, 200]
        self.observer.install()

        await self.http.request(self.route())

        attempts = [
            fields["attempt"] for name, fields in self.events if name == "http_attempt_started"
        ]
        self.assertEqual(attempts, [1])

    async def test_body_parse_failure_after_http_response_remains_an_operation_error(self):
        self.statuses = [None]
        self.observer.install()

        with self.assertRaises(json.JSONDecodeError):
            await self.http.request(self.route())

        events = [
            (name, fields) for name, fields in self.events if not name.startswith("transport_")
        ]
        self.assertEqual(
            [name for name, _ in events],
            [
                "operation_started",
                "http_attempt_started",
                "http_attempt_response",
                "operation_failed",
            ],
        )
        self.assertEqual(events[2][1]["status"], 200)

    async def test_trace_setup_failure_keeps_logical_capture_and_recovers_when_available(self):
        with patch.object(transport, "TraceConfig", side_effect=RuntimeError("trace setup failed")):
            self.observer.install()
            self.assertEqual(self.observer.coverage, "logical_only")
            self.assertEqual(await self.http.request(self.route()), {"value": 42})

        self.assertIn("operation_finished", [name for name, _ in self.events])
        self.assertNotIn("http_attempt_started", [name for name, _ in self.events])
        self.assertEqual(self.session.trace_configs, [])
        self.assertEqual(self.observer.coverage, "traced")

    async def test_native_red_cog_command_is_attributed_to_its_handler(self):
        class Context(SimpleNamespace):
            pass

        cog = NativeModerator()
        ctx = Context(
            http=self.http,
            route=self.route(),
            command=SimpleNamespace(callback=NativeModerator.mod_command, cog=cog),
        )
        self.observer.install()
        framework = SimpleNamespace(Cog=Cog, Context=Context)
        # Match the package namespace used by Red's bundled cogs in the actual frame
        with patch.dict(sys.modules, {"discord.ext.commands": framework}):
            with patch.dict(
                NativeModerator.mod_command.__globals__, {"__name__": "redbot.cogs.mod.mod"}
            ):
                await cog.mod_command(ctx)

        start = next(fields for name, fields in self.events if name == "operation_started")
        self.assertEqual(
            (start["cog"], start["handler"], start["trigger"]),
            ("NativeModerator", "mod_command", "command"),
        )

    async def test_discord_task_loop_is_attributed_as_background(self):
        class Loop:
            def __init__(self, callback):
                self.coro = callback

            async def _loop(self, *args):
                await self.coro(*args)

        cog = NativeModerator()
        self.observer.install()
        framework = {
            "discord.ext.commands": SimpleNamespace(Cog=Cog),
            "discord.ext.tasks": SimpleNamespace(Loop=Loop),
        }
        with patch.dict(sys.modules, framework):
            await Loop(cog.refresh)._loop(self.http, self.route())

        start = next(fields for name, fields in self.events if name == "operation_started")
        self.assertEqual(
            (start["cog"], start["handler"], start["trigger"]),
            ("NativeModerator", "refresh", "background"),
        )
