from __future__ import annotations

import asyncio
import json
import logging
import random
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import aiohttp

RELAY_TOKEN_SERVICE = "githubrelay"
_CONNECT_TIMEOUT_SECONDS = 15
_HEARTBEAT_SECONDS = 10
# Pongs count as received data, so silence means that the connection is dead.
# The aiohttp heartbeat alone can wait indefinitely for a TLS shutdown reply
_RECEIVE_TIMEOUT_SECONDS = 2 * _HEARTBEAT_SECONDS
_MAX_MESSAGE_BYTES = 64 * 1024
_MIN_RETRY_SECONDS = 1.0
_MAX_RETRY_SECONDS = 60.0
_HTTP_UNAUTHORIZED = 401
_END_OF_CONNECTION = frozenset(
    {
        aiohttp.WSMsgType.CLOSE,
        aiohttp.WSMsgType.CLOSING,
        aiohttp.WSMsgType.CLOSED,
        aiohttp.WSMsgType.ERROR,
    }
)

log = logging.getLogger(__name__)


class InvalidRelaySettings(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class RelaySettings:
    url: str
    token: str = field(repr=False)


async def load_relay_settings(bot: Any) -> RelaySettings | None:
    get_tokens = getattr(bot, "get_shared_api_tokens", None)
    if not callable(get_tokens):
        return None
    raw = await get_tokens(RELAY_TOKEN_SERVICE)
    if not raw:
        return None
    if not isinstance(raw, Mapping):
        raise InvalidRelaySettings("GitHub relay settings are invalid")
    url = str(raw.get("url") or "").strip().rstrip("/")
    token = str(raw.get("token") or "").strip()
    if not url or not token:
        raise InvalidRelaySettings("GitHub relay requires both url and token")
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.path:
        raise InvalidRelaySettings("GitHub relay url must be an https origin")
    return RelaySettings(url=url, token=token)


class GitHubRelay:
    """Receive pull request events over an outbound WebSocket to the webhook relay.

    The relay does not store events, so ``on_connection_change`` lets the owner
    catch up after every reconnect and poll more often while disconnected.
    """

    def __init__(
        self,
        settings: RelaySettings,
        *,
        support: Any,
        on_pull_request: Callable[[str, int], None],
        on_connection_change: Callable[[bool], None],
        min_retry_seconds: float = _MIN_RETRY_SECONDS,
    ) -> None:
        self._settings = settings
        self._support = support
        self._on_pull_request = on_pull_request
        self._on_connection_change = on_connection_change
        self._min_retry_seconds = min_retry_seconds
        self._connected = False
        self._reported_outages: set[str] = set()
        self._closing = False
        self._task: asyncio.Task[None] | None = None

    @property
    def connected(self) -> bool:
        return self._connected

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="github-tickets-relay")

    async def close(self) -> None:
        self._closing = True
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run(self) -> None:
        retry_seconds = self._min_retry_seconds
        loop = asyncio.get_running_loop()
        async with aiohttp.ClientSession() as session:
            while not self._closing:
                started_at = loop.time()
                try:
                    await self._receive(session)
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as error:
                    await self._report_outage(error)
                except Exception as error:
                    log.exception("GitHub webhook relay client failed")
                    await self._support.report_global_error(
                        source="GitHubTickets",
                        action="receive GitHub webhook relay events",
                        error=error,
                    )
                if loop.time() - started_at >= _MAX_RETRY_SECONDS:
                    retry_seconds = self._min_retry_seconds
                await asyncio.sleep(retry_seconds * random.uniform(0.5, 1.0))
                retry_seconds = min(_MAX_RETRY_SECONDS, retry_seconds * 2)

    async def _receive(self, session: aiohttp.ClientSession) -> None:
        connection = await asyncio.wait_for(
            session.ws_connect(
                f"{self._settings.url}/connect",
                headers={"Authorization": f"Bearer {self._settings.token}"},
                heartbeat=_HEARTBEAT_SECONDS,
                max_msg_size=_MAX_MESSAGE_BYTES,
            ),
            _CONNECT_TIMEOUT_SECONDS,
        )
        try:
            # Before Python 3.12, wait_for can swallow a cancellation
            if self._closing:
                return
            log.info("Connected to the GitHub webhook relay")
            self._reported_outages.clear()
            self._set_connected(True)
            while not self._closing:
                message = await connection.receive(timeout=_RECEIVE_TIMEOUT_SECONDS)
                if message.type in _END_OF_CONNECTION:
                    break
                if message.type is aiohttp.WSMsgType.TEXT:
                    self._handle_message(message.data)
        finally:
            if self._connected:
                self._set_connected(False)
            await connection.close()
        log.info("Disconnected from the GitHub webhook relay")

    def _set_connected(self, connected: bool) -> None:
        self._connected = connected
        self._on_connection_change(connected)

    def _handle_message(self, data: str) -> None:
        try:
            event = json.loads(data)
        except ValueError:
            event = None
        if not isinstance(event, dict):
            log.warning("Ignored a malformed GitHub relay message")
            return
        if event.get("type") != "pull_request":
            return
        repository, number = event.get("repository"), event.get("number")
        if not isinstance(repository, str) or type(number) is not int or number <= 0:
            log.warning("Ignored a malformed GitHub relay message")
            return
        self._on_pull_request(repository, number)

    async def _report_outage(self, error: Exception) -> None:
        status = error.status if isinstance(error, aiohttp.WSServerHandshakeError) else None
        reason = type(error).__name__ if status is None else f"HTTP {status}"
        if reason in self._reported_outages:
            return
        self._reported_outages.add(reason)
        if status != _HTTP_UNAUTHORIZED:
            log.warning("GitHub webhook relay is unavailable: %s", reason)
            return
        # The original error carries request headers with the token
        await self._support.report_global_error(
            source="GitHubTickets",
            action="connect to the GitHub webhook relay",
            error=InvalidRelaySettings("GitHub relay rejected the token"),
        )
