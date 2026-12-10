"""Observe this bot's discord.py REST calls without changing their arguments or results."""

import asyncio
import re
import sys
import weakref
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import count
from math import isfinite
from time import perf_counter
from types import SimpleNamespace
from typing import Any

from aiohttp import ClientSession, TraceConfig
from yarl import URL

_DISCORD_ORIGIN = URL("https://discord.com")
_HTTP_SESSION = "_HTTPClient__session"
_MISSING = object()
_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
_API_PATH = re.compile(r"/api/v[0-9]{1,2}/(.{1,1024})", re.ASCII)
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_.]{0,127}", re.ASCII)
_SNOWFLAKE = re.compile(r"[0-9]{1,19}", re.ASCII)
_MAX_SIGNED_ID = (1 << 63) - 1
_FRAME_LIMIT = 24
_HTTP_RATE_LIMIT = 429
_WEBHOOK_ROUTE_LENGTH = 2
_GUILD_RESOURCE_ID = 3
_MS_PER_SECOND = 1000
_MAX_RETRY_HEADER_LENGTH = 24
_MAX_RETRY_SECONDS = 24 * 60 * 60

# The only literal segments that may reach the diagnostic trace
_PUBLIC_SEGMENTS = frozenset(
    [
        "@me",
        "active",
        "applications",
        "archived",
        "audit-logs",
        "auth",
        "auto-moderation",
        "bans",
        "bulk-ban",
        "bulk-delete",
        "callbacks",
        "channels",
        "commands",
        "connections",
        "crosspost",
        "discoverability",
        "emojis",
        "entitlements",
        "followers",
        "gateway",
        "guilds",
        "incident-actions",
        "integrations",
        "invites",
        "logout",
        "member-counts",
        "members",
        "messages",
        "mfa",
        "oauth2",
        "onboarding",
        "permissions",
        "pins",
        "polls",
        "preview",
        "private",
        "prune",
        "public",
        "reactions",
        "recipients",
        "roles",
        "rules",
        "scheduled-events",
        "screening-form",
        "send-soundboard-sound",
        "soundboard-default-sounds",
        "soundboard-sounds",
        "stage-instances",
        "sticker-packs",
        "stickers",
        "subscriptions",
        "templates",
        "thread-members",
        "threads",
        "typing",
        "users",
        "vanity-url",
        "voice-states",
        "voice-status",
        "webhooks",
        "welcome-screen",
        "widget",
        "widget.json",
    ]
)
_DYNAMIC_AFTER = {
    "invites": "{invite_code}",
    "reactions": "{emoji}",
    "templates": "{template_code}",
}
_ENTITY_AFTER = {
    "applications": "{application_id}",
    "members": "{user_id}",
    "bans": "{user_id}",
    "roles": "{role_id}",
    "thread-members": "{user_id}",
    "messages": "{message_id}",
    "users": "{user_id}",
    "webhooks": "{webhook_id}",
    "stage-instances": "{channel_id}",
    "channels": "{channel_id}",
    "guilds": "{guild_id}",
}
_SYSTEM_MODULES = ("discord.", "redbot.core.", "aiohttp.", "asyncio.")


def _snowflake(value: str) -> int | None:
    if _SNOWFLAKE.fullmatch(value):
        number = int(value)
        if 0 < number <= _MAX_SIGNED_ID:
            return number
    return None


def _normalized_route(parts: list[str]) -> str:
    safe = []
    previous = ""
    for part in parts:
        if previous in _DYNAMIC_AFTER and part != "@me":
            safe.append(_DYNAMIC_AFTER[previous])
        elif part in _PUBLIC_SEGMENTS:
            safe.append(part)
        elif _snowflake(part) is not None:
            safe.append(_ENTITY_AFTER.get(previous, "{id}"))
        else:
            safe.append("{value}")
        previous = part
    return "/" + "/".join(safe)


def _route_scope(parts: list[str]) -> tuple[int | None, int | None]:
    first = parts[0]
    second = parts[1] if len(parts) > 1 else ""
    if first in {"channels", "stage-instances"}:
        return None, _snowflake(second)
    if first == "guilds":
        return _snowflake(second), None
    if (
        len(parts) > _GUILD_RESOURCE_ID
        and first in {"applications", "users"}
        and parts[2] == "guilds"
    ):
        return _snowflake(parts[_GUILD_RESOURCE_ID]), None
    return None, None


def _identifier(value: object) -> str:
    return value if type(value) is str and _IDENTIFIER.fullmatch(value) else "unknown"


def _handler_attribution() -> tuple[str, str, str]:
    commands = sys.modules.get("discord.ext.commands")
    cog_type = getattr(commands, "Cog", ())
    context_type = getattr(commands, "Context", ())
    tasks = sys.modules.get("discord.ext.tasks")
    loop_type = getattr(tasks, "Loop", ())
    loop_code = getattr(getattr(loop_type, "_loop", None), "__code__", None)
    frame = sys._getframe(1)
    cog = handler = fallback = outer_handler = "unknown"
    try:
        for _ in range(_FRAME_LIMIT):
            if frame is None:
                break
            if frame.f_code is loop_code and isinstance(frame.f_locals.get("self"), loop_type):
                return cog, outer_handler, "background"
            module = frame.f_globals.get("__name__", "")
            if (
                type(module) is str
                and module not in {__name__, "redbot.core"}
                and not module.startswith(_SYSTEM_MODULES)
            ):
                locals_ = frame.f_locals
                self_ = locals_.get("self")
                name = outer_handler = _identifier(frame.f_code.co_name)
                if isinstance(self_, cog_type):
                    cog, handler = _identifier(type(self_).__qualname__), name
                    if getattr(getattr(type(self_), name, None), "__cog_listener__", False):
                        return cog, handler, "listener"
                elif fallback == "unknown":
                    fallback = name
                ctx = locals_.get("ctx")
                if isinstance(ctx, context_type) and ctx.command is not None:
                    callback = ctx.command.callback
                    name = _identifier(
                        getattr(getattr(callback, "__code__", None), "co_name", None)
                    )
                    command_cog = ctx.command.cog
                    if command_cog is not None:
                        cog = _identifier(type(command_cog).__qualname__)
                    return cog, name, "command"
            frame = frame.f_back
    finally:
        del frame
    return cog, handler if handler != "unknown" else fallback, "unknown"


@dataclass(slots=True)
class _Operation:
    task: weakref.ReferenceType[asyncio.Task] | None
    session: weakref.ReferenceType[ClientSession] | None
    path_hash: int
    method: str
    fields: dict[str, Any]
    started_at: float
    attempts: int = 0


def _retry_after_ms(headers) -> int | None:
    value = headers.get("Retry-After")
    if type(value) is str and len(value) <= _MAX_RETRY_HEADER_LENGTH:
        try:
            seconds = float(value)
        except ValueError:
            return None
        if isfinite(seconds) and 0 <= seconds <= _MAX_RETRY_SECONDS:
            return round(seconds * _MS_PER_SECOND)
    return None


class TrafficObserver:
    """Install one instance wrapper and trace registrations for one bot's HTTP client."""

    def __init__(self, bot, emit: Callable[..., None]) -> None:
        self._bot = bot
        self._emit = emit
        self._http = None
        self._wrapper = None
        self._prior_slot = _MISSING
        self._request_code = None
        self._session = None
        self._trace = None
        self._configs = None
        self._coverage = "unavailable"
        self._fault_reported = False
        self._operation: ContextVar[_Operation | None] = ContextVar(
            "discord_rest_operation", default=None
        )
        self._operation_ids = count(1)
        self._task_ids: weakref.WeakKeyDictionary[asyncio.Task, int] = weakref.WeakKeyDictionary()
        self._task_sequence = count(1)

    @property
    def coverage(self) -> str:
        if self._wrapper is not None:
            self._refresh_coverage()
        return self._coverage

    def install(self) -> None:
        if self._bot is None or self._wrapper is not None:
            return
        try:
            http = self._bot.http
            original = http.request
            if callable(original):
                self._install_request(http, original)
        except (Exception, asyncio.CancelledError):
            self._report_fault()
        if self._wrapper is None:
            self._event("transport_unavailable")
        else:
            self._refresh_coverage()

    def _install_request(self, http, original) -> None:
        observer_ref = weakref.ref(self)

        async def request(*args, **kwargs):
            observer = observer_ref()
            if observer is None or observer._bot is None:
                return await original(*args, **kwargs)
            return await observer._observe(original, args, kwargs)

        self._prior_slot = vars(http).get("request", _MISSING)
        discord_http = sys.modules.get("discord.http")
        owner = getattr(discord_http, "HTTPClient", ())
        request_owner = owner if isinstance(http, owner) else type(http)
        self._request_code = getattr(request_owner.request, "__code__", None)
        self._http, self._wrapper = http, request
        http.request = request

    def close(self) -> None:
        if self._bot is None:
            return
        self._bot = None
        try:
            if self._wrapper is not None and getattr(self._http, "request", None) is self._wrapper:
                if self._prior_slot is _MISSING:
                    del self._http.request
                else:
                    self._http.request = self._prior_slot
        except (Exception, asyncio.CancelledError):
            self._report_fault()
        self._detach_trace()
        self._http = self._wrapper = self._session = None
        self._prior_slot = _MISSING
        self._request_code = None
        self._coverage = "closed"
        self._event("transport_closed")
        self._emit = None

    def _event(self, event: str, **fields) -> None:
        if self._emit is not None:
            try:
                self._emit(event, **fields)
            except (Exception, asyncio.CancelledError):
                pass

    def _report_fault(self) -> None:
        if not self._fault_reported:
            self._fault_reported = True
            self._event("transport_observer_failed")

    def _detach_trace(self) -> None:
        configs, self._configs = self._configs, None
        trace, self._trace = self._trace, None
        if configs is not None:
            try:
                for index, config in enumerate(configs):
                    if config is trace:
                        del configs[index]
                        break
            except (Exception, asyncio.CancelledError):
                self._report_fault()

    def _set_coverage(self, coverage: str) -> None:
        if self._coverage != coverage:
            self._coverage = coverage
            self._event("transport_" + coverage)

    def _refresh_coverage(self, *, through_request: bool = False) -> None:
        try:
            if self._bot.http is not self._http:
                if self._coverage != "unavailable":
                    self._event("transport_changed")
                self._detach_trace()
                self._set_coverage("unavailable")
                return
            # A third-party wrapper can retain our callable while owning the instance slot
            visible = self._http.request is self._wrapper
            session = getattr(self._http, _HTTP_SESSION, None)
            changed = session is not self._session
            if changed:
                if self._session is not None:
                    self._event("transport_changed")
                self._detach_trace()
                self._session = session
            if not (visible or through_request):
                self._set_coverage("unavailable")
                return
            live = (
                isinstance(session, ClientSession) and not session.closed and bool(self._http.token)
            )
            configs = session.trace_configs if live else None
            if self._trace is not None and (
                configs is not self._configs or not any(config is self._trace for config in configs)
            ):
                self._event("transport_changed")
                self._detach_trace()
            if self._trace is None and self._request_code is not None and isinstance(configs, list):
                self._attach_trace(configs)
            if visible:
                self._set_coverage("traced" if self._trace is not None else "logical_only")
            else:
                self._set_coverage("unavailable")
        except (Exception, asyncio.CancelledError):
            self._detach_trace()
            self._report_fault()
            self._set_coverage("logical_only")

    def _attach_trace(self, configs: list) -> None:
        trace = TraceConfig()
        trace.on_request_start.append(self._attempt_started)
        trace.on_request_end.append(self._attempt_response)
        trace.on_request_redirect.append(self._attempt_response)
        trace.on_request_exception.append(self._attempt_exception)
        trace.freeze()
        self._trace, self._configs = trace, configs
        configs.append(trace)

    def _begin(self, route) -> _Operation | None:
        # The real HTTPClient sends authenticated bot REST only when its token is set
        if not getattr(self._http, "token", None):
            return None
        method = route.method
        if type(method) is not str or method not in _METHODS:
            return None
        url = URL(route.url)
        path = url.raw_path
        api_path = _API_PATH.fullmatch(path)
        if url.origin() != _DISCORD_ORIGIN or api_path is None:
            return None
        parts = api_path[1].split("/")
        if parts[0] == "interactions" or (
            parts[0] == "webhooks" and len(parts) > _WEBHOOK_ROUTE_LENGTH
        ):
            return None

        guild_id, channel_id = _route_scope(parts)
        if channel_id is not None:
            try:
                channel = self._bot.get_channel(channel_id)
                cached_id = getattr(getattr(channel, "guild", None), "id", None)
                if type(cached_id) is int and 0 < cached_id <= _MAX_SIGNED_ID:
                    guild_id = cached_id
            except (Exception, asyncio.CancelledError):
                self._report_fault()
        task = asyncio.current_task()
        task_id = None
        if task is not None:
            task_id = self._task_ids.get(task)
            if task_id is None:
                task_id = self._task_ids[task] = next(self._task_sequence)
        try:
            cog, handler, trigger = _handler_attribution()
        except (Exception, asyncio.CancelledError):
            self._report_fault()
            cog = handler = trigger = "unknown"

        fields = {
            "guild_id": guild_id,
            "channel_id": channel_id,
            "operation_id": next(self._operation_ids),
            "task_id": task_id,
            "cog": cog,
            "handler": handler,
            "trigger": trigger,
            "method": method,
            "route": _normalized_route(parts),
        }
        session_ref = (
            weakref.ref(self._session) if isinstance(self._session, ClientSession) else None
        )
        operation = _Operation(
            weakref.ref(task) if task else None,
            session_ref,
            hash(path),
            method,
            fields,
            perf_counter(),
        )
        self._event("operation_started", **fields)
        return operation

    async def _observe(self, original, args, kwargs):
        self._refresh_coverage(through_request=True)
        try:
            operation = self._begin(args[0] if args else kwargs.get("route"))
        except (Exception, asyncio.CancelledError):
            self._report_fault()
            operation = None
        if operation is None:
            return await original(*args, **kwargs)
        reset = self._operation.set(operation)
        outcome = "operation_finished"
        try:
            return await original(*args, **kwargs)
        except asyncio.CancelledError:
            outcome = "operation_cancelled"
            raise
        except BaseException:
            outcome = "operation_failed"
            raise
        finally:
            self._operation.reset(reset)
            self._event(
                outcome,
                **operation.fields,
                duration_ms=(perf_counter() - operation.started_at) * _MS_PER_SECOND,
            )

    def _current_operation(self, session) -> _Operation | None:
        if self._bot is None:
            return None
        operation = self._operation.get()
        if (
            operation is not None
            and operation.session is not None
            and operation.session() is session
            and operation.task is not None
            and operation.task() is asyncio.current_task()
        ):
            return operation
        return None

    def _is_discord_request(self) -> bool:
        # aiohttp calls its trace from the request coroutine. The first caller
        # outside aiohttp is the code that actually used the shared session
        frame = sys._getframe(2)
        try:
            for _ in range(_FRAME_LIMIT):
                if frame is None:
                    break
                module = frame.f_globals.get("__name__", "")
                if module != "aiosignal" and not module.startswith("aiohttp."):
                    return (
                        frame.f_code is self._request_code
                        and frame.f_locals.get("self") is self._http
                    )
                frame = frame.f_back
        finally:
            del frame
        return False

    async def _attempt_started(self, session, ctx: SimpleNamespace, params) -> None:
        try:
            operation = self._current_operation(session)
            if operation is None or not self._is_discord_request():
                return
            if (
                params.method != operation.method
                or params.url.origin() != _DISCORD_ORIGIN
                or hash(params.url.raw_path) != operation.path_hash
            ):
                return
            operation.attempts += 1
            ctx.attempt = operation.attempts
            ctx.started_at = perf_counter()
            self._event("http_attempt_started", **operation.fields, attempt=ctx.attempt)
        except (Exception, asyncio.CancelledError):
            self._report_fault()

    async def _attempt_response(self, session, ctx: SimpleNamespace, params) -> None:
        try:
            operation = self._current_operation(session)
            if operation is None or not hasattr(ctx, "attempt"):
                return
            status = params.response.status
            retry_after = (
                _retry_after_ms(params.response.headers) if status == _HTTP_RATE_LIMIT else None
            )
            self._finish_attempt(
                "http_attempt_response", operation, ctx, status=status, retry_after_ms=retry_after
            )
        except (Exception, asyncio.CancelledError):
            self._report_fault()

    async def _attempt_exception(self, session, ctx: SimpleNamespace, params) -> None:
        try:
            operation = self._current_operation(session)
            if operation is None or not hasattr(ctx, "attempt"):
                return
            event = (
                "http_attempt_cancelled"
                if isinstance(params.exception, asyncio.CancelledError)
                else "http_attempt_failed"
            )
            self._finish_attempt(event, operation, ctx)
        except (Exception, asyncio.CancelledError):
            self._report_fault()

    def _finish_attempt(
        self, event: str, operation: _Operation, ctx: SimpleNamespace, **fields
    ) -> None:
        attempt = ctx.attempt
        del ctx.attempt
        self._event(
            event,
            **operation.fields,
            **fields,
            attempt=attempt,
            duration_ms=(perf_counter() - ctx.started_at) * _MS_PER_SECOND,
        )
