from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import aiohttp
from aiohttp import web

from tests.githubtickets_loader import isolated_githubtickets_modules


async def _wait_until(predicate) -> None:
    async def poll() -> None:
        while not predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.005)

    await asyncio.wait_for(poll(), 3)


class RelayServer:
    def __init__(self) -> None:
        self.tokens: list[str | None] = []
        self.sockets: list[web.WebSocketResponse] = []
        self.status = 101
        self.url = ""

    async def __aenter__(self):
        app = web.Application()
        app.router.add_get("/connect", self._connect)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{self._runner.addresses[0][1]}"
        return self

    async def __aexit__(self, *_args):
        await self._runner.cleanup()

    async def _connect(self, request):
        self.tokens.append(request.headers.get("Authorization"))
        if self.status != 101:
            return web.Response(status=self.status)
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        self.sockets.append(socket)
        async for _message in socket:
            pass
        return socket


class RelayClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        modules = isolated_githubtickets_modules(Path(directory.name))
        self.mods = modules.__enter__()
        self.addCleanup(modules.__exit__, None, None, None)

    def _relay(self, server: RelayServer):
        relay_module = self.mods.github_relay
        events: list[tuple[str, int]] = []
        states: list[bool] = []
        support = SimpleNamespace(report_global_error=mock.AsyncMock())
        relay = relay_module.GitHubRelay(
            relay_module.RelaySettings(server.url, "bot-token"),
            support=support,
            on_pull_request=lambda repo, number: events.append((repo, number)),
            on_connection_change=states.append,
            min_retry_seconds=0.01,
        )
        self.addAsyncCleanup(relay.close)
        return relay, events, states, support

    async def test_receives_events_and_ignores_malformed_messages(self):
        async with RelayServer() as server:
            relay, events, states, _support = self._relay(server)
            relay.start()
            await _wait_until(lambda: relay.connected and server.sockets)
            for message in (
                "not json",
                "[]",
                '{"type":"pull_request","repository":"o/r","number":true}',
                '{"type":"pull_request","repository":null,"number":9}',
                '{"type":"future","repository":"o/r","number":9}',
                '{"type":"pull_request","repository":"o/r","number":9}',
            ):
                await server.sockets[0].send_str(message)
            await _wait_until(lambda: events)
            self.assertEqual(events, [("o/r", 9)])
            self.assertEqual(server.tokens, ["Bearer bot-token"])
            await relay.close()
            self.assertEqual(states, [True, False])
            self.assertFalse(relay.connected)

    async def test_reconnects_after_the_relay_drops_the_connection(self):
        async with RelayServer() as server:
            relay, _events, states, _support = self._relay(server)
            relay.start()
            await _wait_until(lambda: relay.connected and server.sockets)
            await server.sockets[0].close()
            await _wait_until(lambda: len(server.sockets) == 2 and relay.connected)
            self.assertEqual(states, [True, False, True])
            await relay.close()

    async def test_reports_a_rejected_token_once_without_exposing_it(self):
        async with RelayServer() as server:
            server.status = 401
            relay, _events, states, support = self._relay(server)
            relay.start()
            await _wait_until(lambda: len(server.tokens) >= 3)
            await relay.close()
            support.report_global_error.assert_awaited_once()
            error = support.report_global_error.await_args.kwargs["error"]
            self.assertNotIsInstance(error, aiohttp.ClientError)
            self.assertNotIn("bot-token", repr(error))
            self.assertEqual(states, [])

    async def test_silent_connection_is_replaced(self):
        async with RelayServer() as server:
            relay, _events, states, _support = self._relay(server)
            with mock.patch.object(
                self.mods.github_relay, "_RECEIVE_TIMEOUT_SECONDS", 0.05
            ):
                relay.start()
                await _wait_until(lambda: len(states) >= 3)
                await relay.close()
            self.assertEqual(states[:3], [True, False, True])

    async def test_close_wins_when_the_connection_completes_at_the_same_time(self):
        async with RelayServer() as server:
            relay, _events, states, _support = self._relay(server)
            receive = relay._receive

            async def receive_after_close(session):
                relay._closing = True
                await receive(session)

            relay._receive = receive_after_close
            relay.start()
            await asyncio.wait_for(relay._task, 3)
            self.assertEqual(states, [])

    async def test_reports_a_rejected_token_after_another_failure(self):
        async with RelayServer() as server:
            server.status = 503
            relay, _events, _states, support = self._relay(server)
            relay.start()
            await _wait_until(lambda: len(server.tokens) >= 2)
            support.report_global_error.assert_not_awaited()
            server.status = 401
            await _wait_until(lambda: support.report_global_error.await_count)
            await relay.close()

    async def test_an_unexpected_failure_is_reported_and_does_not_stop_the_relay(self):
        async with RelayServer() as server:
            relay, events, _states, support = self._relay(server)
            handled = relay._on_pull_request
            relay._on_pull_request = mock.Mock(side_effect=[RuntimeError("boom"), None])
            message = '{"type":"pull_request","repository":"o/r","number":9}'
            relay.start()
            await _wait_until(lambda: relay.connected and server.sockets)
            with self.assertLogs(self.mods.github_relay.log, "ERROR"):
                await server.sockets[0].send_str(message)
                await _wait_until(lambda: len(server.sockets) == 2 and relay.connected)
            support.report_global_error.assert_awaited_once()
            relay._on_pull_request = handled
            await server.sockets[1].send_str(message)
            await _wait_until(lambda: events)
            await relay.close()

    async def test_settings_require_an_https_origin_and_a_token(self):
        relay_module = self.mods.github_relay

        async def load(tokens):
            async def get_shared_api_tokens(service):
                self.assertEqual(service, "githubrelay")
                return tokens

            return await relay_module.load_relay_settings(
                SimpleNamespace(get_shared_api_tokens=get_shared_api_tokens)
            )

        self.assertIsNone(await load({}))
        settings = await load({"url": "https://relay.test/ ", "token": " secret "})
        self.assertEqual((settings.url, settings.token), ("https://relay.test", "secret"))
        self.assertNotIn("secret", repr(settings))
        for tokens in (
            {"url": "https://relay.test"},
            {"token": "secret"},
            {"url": "http://relay.test", "token": "secret"},
            {"url": "https://relay.test/webhook", "token": "secret"},
        ):
            with self.subTest(tokens=tokens), self.assertRaises(relay_module.InvalidRelaySettings):
                await load(tokens)


class RelaySyncTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        modules = isolated_githubtickets_modules(Path(directory.name))
        self.mods = modules.__enter__()
        self.addCleanup(modules.__exit__, None, None, None)

    def _service(self, **kwargs):
        service = self.mods.github_sync.GitHubSyncService(
            SimpleNamespace(),
            SimpleNamespace(organization="GTNewHorizons"),
            SimpleNamespace(),
            support=SimpleNamespace(
                report_global_error=mock.AsyncMock(), report_operational_error=mock.AsyncMock()
            ),
            get_guild_ids=lambda: (),
            get_settings=mock.AsyncMock(),
            is_eligible_member=lambda _guild, _user: False,
            **kwargs,
        )
        service._outbox_loop = mock.AsyncMock()
        service._team_sync_loop = mock.AsyncMock()
        service.poll_labeled_pull_requests_once = mock.AsyncMock(return_value=True)
        service.poll_active_tickets_once = mock.AsyncMock(return_value=True)
        self.addAsyncCleanup(service.close)
        return service

    async def test_a_burst_is_checked_once_and_then_rechecked(self):
        service = self._service(event_check_delays=(0.03, 0.12))
        service.check_pull_request = mock.AsyncMock()
        service.start()
        for repository in ("GTNewHorizons/Repo", "gtnewhorizons/repo", "GTNewHorizons/Repo"):
            service.notify_pull_request(repository, 9)
        service.notify_pull_request("someone-else/Repo", 9)
        await asyncio.sleep(0.08)
        service.check_pull_request.assert_awaited_once_with("gtnewhorizons/repo", 9)
        await _wait_until(lambda: service.check_pull_request.await_count == 2)
        await asyncio.sleep(0.05)
        self.assertEqual(service.check_pull_request.await_count, 2)

    async def test_constant_events_do_not_postpone_the_first_check(self):
        service = self._service(event_check_delays=(0.05, 10))
        key = ("gtnewhorizons/repo", 9)
        loop = asyncio.get_running_loop()
        start = loop.time() - 1
        with mock.patch.object(loop, "time") as clock:
            for index in range(12):
                clock.return_value = start + index / 100
                service.notify_pull_request("GTNewHorizons/Repo", 9)
                first, followup = service._event_checks[key]
                self.assertEqual(first, start + 0.05)
                self.assertEqual(followup, clock.return_value + 10)

        service.check_pull_request = mock.AsyncMock()
        service.start()
        await _wait_until(lambda: service.check_pull_request.await_count >= 1)
        self.assertEqual(service.check_pull_request.await_args.args, key)

    async def test_a_failed_check_does_not_stop_later_events(self):
        service = self._service(event_check_delays=(0.0,))
        service.check_pull_request = mock.AsyncMock(side_effect=[RuntimeError("boom"), None])
        service.start()
        with self.assertLogs(self.mods.github_sync.log, "ERROR"):
            service.notify_pull_request("GTNewHorizons/Repo", 9)
            await _wait_until(lambda: service.check_pull_request.await_count == 1)
        service.notify_pull_request("GTNewHorizons/Repo", 10)
        await _wait_until(lambda: service.check_pull_request.await_count == 2)

    async def test_connection_changes_poll_immediately_and_switch_the_interval(self):
        service = self._service(
            search_poll_seconds=0.02, active_poll_seconds=0.02, relayed_poll_seconds=30
        )
        polls = (service.poll_labeled_pull_requests_once, service.poll_active_tickets_once)
        service.start()
        await _wait_until(lambda: all(poll.await_count >= 3 for poll in polls))
        service.set_relay_connected(True)
        before = [poll.await_count for poll in polls]
        await asyncio.sleep(0.15)
        # One poll right after connecting and another after the short interval
        for poll, count in zip(polls, before, strict=True):
            self.assertGreaterEqual(poll.await_count, count + 2)
        connected = [poll.await_count for poll in polls]
        await asyncio.sleep(0.1)
        self.assertEqual([poll.await_count for poll in polls], connected)
        service.set_relay_connected(False)
        await _wait_until(
            lambda: all(
                poll.await_count >= before + 3
                for poll, before in zip(polls, connected, strict=True)
            )
        )

    async def test_incomplete_polls_retry_at_the_short_interval_while_connected(self):
        service = self._service(
            search_poll_seconds=0.02, active_poll_seconds=0.02, relayed_poll_seconds=30
        )
        service.poll_labeled_pull_requests_once = mock.AsyncMock(return_value=False)
        service.poll_active_tickets_once = mock.AsyncMock(return_value=False)
        service.set_relay_connected(True)
        service.start()
        await _wait_until(lambda: service.poll_active_tickets_once.await_count >= 4)
        await _wait_until(lambda: service.poll_labeled_pull_requests_once.await_count >= 4)


if __name__ == "__main__":
    unittest.main()
