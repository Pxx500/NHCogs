"""Verify public GTNewHorizons pull requests against the GitHub REST API."""

from __future__ import annotations

import asyncio
import math
import re
import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from enum import Enum, auto
from http import HTTPStatus

import aiohttp

_INTERACTIVE_RESERVE = 10

_LINK = re.compile(
    r"https://github\.com/GTNewHorizons/([a-z0-9_.-]+)/pull/([1-9][0-9]{0,17})"
    r"(?:/(?:files|changes|checks|commits(?:/[a-f0-9]+)?))?/?(?:[?#]\S*)?",
    re.ASCII | re.IGNORECASE,
)


def _header_number(value: str | None, default: float) -> float:
    try:
        number = float(value) if value is not None else default
    except ValueError:
        return default
    return number if math.isfinite(number) and number >= 0 else default


def _retry_time(value: str | None, now: float) -> float:
    if value:
        try:
            return max(now + 1, parsedate_to_datetime(value).timestamp())
        except (ValueError, OverflowError, OSError):
            pass
    return now + max(1, _header_number(value, 60))


@dataclass(frozen=True)
class PullRequest:
    repo: str
    number: int

    @classmethod
    def parse(cls, url: str) -> PullRequest | None:
        match = _LINK.fullmatch(url.strip())
        if not match or match[1] in (".", ".."):
            return None
        return cls(match[1], int(match[2]))

    @property
    def link(self) -> str:
        return f"https://github.com/GTNewHorizons/{self.repo}/pull/{self.number}"


class PullState(Enum):
    OPEN = auto()
    DRAFT = auto()
    CLOSED = auto()
    NOT_FOUND = auto()
    UNAVAILABLE = auto()
    RATE_LIMITED = auto()

    @classmethod
    def from_payload(cls, pull: PullRequest, data: object) -> PullState:
        match data:
            case {"base": {"repo": {"full_name": str(name)}}, "number": int(number), "state": str(state)}:
                if name.casefold() != f"gtnewhorizons/{pull.repo}".casefold() or number != pull.number:
                    return cls.UNAVAILABLE
                if state == "closed":
                    return cls.CLOSED
                draft = data.get("draft")
                if state == "open" and isinstance(draft, bool):
                    return cls.DRAFT if draft else cls.OPEN
        return cls.UNAVAILABLE


class PullRequests:
    """Share the anonymous quota between interactive checks and cleanup."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._retry_at = 0.0
        self._background_retry_at = 0.0

    def background_delay(self) -> float:
        return max(self._retry_at, self._background_retry_at) - time.time()

    async def check(self, pull: PullRequest, *, background: bool = False) -> PullState:
        async with self._lock:
            if self._retry_at > time.time() or (background and self.background_delay() > 0):
                return PullState.RATE_LIMITED
            try:
                async with aiohttp.ClientSession(
                    timeout=aiohttp.ClientTimeout(total=8),
                    headers={"Accept": "application/vnd.github+json", "User-Agent": "NHCogs-GitHubTickets"},
                ) as session, session.get(
                    f"https://api.github.com/repos/GTNewHorizons/{pull.repo}/pulls/{pull.number}",
                    allow_redirects=False,
                ) as response:
                    return await self._read(response, pull)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
                return PullState.UNAVAILABLE

    async def _read(self, response: aiohttp.ClientResponse, pull: PullRequest) -> PullState:
        now = time.time()
        remaining = _header_number(response.headers.get("X-RateLimit-Remaining"), 60)
        reset = max(now + 1, _header_number(response.headers.get("X-RateLimit-Reset"), now + 3600))
        if remaining <= _INTERACTIVE_RESERVE:
            self._background_retry_at = reset
        if remaining == 0:
            self._retry_at = reset
        if response.status in (HTTPStatus.FORBIDDEN, HTTPStatus.TOO_MANY_REQUESTS):
            retry = response.headers.get("Retry-After")
            if response.status == HTTPStatus.FORBIDDEN and remaining > 0 and retry is None:
                body = await response.json()
                if not isinstance(body, dict) or "rate limit" not in str(body.get("message")).casefold():
                    return PullState.UNAVAILABLE
            self._retry_at = max(self._retry_at, _retry_time(retry, now))
            return PullState.RATE_LIMITED
        if response.status == HTTPStatus.NOT_FOUND:
            return PullState.NOT_FOUND
        if response.status != HTTPStatus.OK:
            return PullState.UNAVAILABLE

        return PullState.from_payload(pull, await response.json())
