"""Temporary event-loop lag measurement. See NHCogs/README.md."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone

from NHCogs.messages import message as discord_text

log = logging.getLogger("red.NHCogs.loop_lag")

# asyncio debug mode also times callbacks, but it captures a stack on every
# scheduled call. This wrapper saves shallow task identity before each step.
# It inspects the await chain only when a callback is slow.
FAST_CALLBACK_LABEL = discord_text("shared.loop_lag.under_one_ms")
OTHER_CALLBACK_LABEL = discord_text("shared.loop_lag.other_callbacks")
THRESHOLD_SECONDS = 0.1
PROBE_SECONDS = 1.0
MIN_ATTRIBUTED_SECONDS = 0.001
WINDOW_SECONDS = 48 * 60 * 60
SUMMARY_LIMIT = 5
MAX_LABELS = 32
LABEL_LIMIT = 300
CHAIN_LIMIT = 8
MS_PER_SECOND = 1000

perf_counter = time.perf_counter
wall_time = time.time


class _Measurement:
    """Process-local window. One object so the flags can change without globals."""

    def __init__(self) -> None:
        self.handle_run = None
        self.timer_run = None
        self.active = False
        self.active_until = 0.0
        self.generation = 0
        self.stop_task: asyncio.Task | None = None
        self.sizes_logged = False
        self.probe: asyncio.TimerHandle | None = None
        self.window: dict[str, tuple[int, float]] = {}
        self.worst_delay = 0.0
        self.worst_window: list[tuple[str, tuple[int, float]]] = []
        self.samples = 0
        self.records: dict[str, list[float]] = {}


_measurement = _Measurement()


def active() -> bool:
    """Return whether callbacks are being timed."""
    return _measurement.active


def format_deadline(deadline: float) -> str:
    """Return a UTC minute stamp for a measurement deadline."""
    moment = datetime.fromtimestamp(deadline, timezone.utc)
    return moment.strftime("%Y-%m-%d %H:%M UTC")


def summary_text() -> str:
    """Return the maintainer summary for this process."""
    if _measurement.active:
        lines = [
            discord_text(
                "shared.loop_lag.enabled", deadline=format_deadline(_measurement.active_until)
            )
        ]
    else:
        lines = [discord_text("shared.loop_lag.disabled")]
    rows = sorted(
        _measurement.records.items(), key=lambda item: (-item[1][2], -item[1][0], item[0])
    )
    if _measurement.samples:
        lines.append(
            discord_text(
                "shared.loop_lag.worst_window",
                delay=_measurement.worst_delay * MS_PER_SECOND,
                samples=_measurement.samples,
            )
        )
        for label, (count, duration) in _measurement.worst_window:
            lines.append(
                discord_text(
                    "shared.loop_lag.callback",
                    label=_clip(label, 125),
                    milliseconds=duration * MS_PER_SECOND,
                    count=count,
                )
            )
    else:
        lines.append(discord_text("shared.loop_lag.no_samples"))
    if not rows:
        lines.append(discord_text("shared.loop_lag.no_callbacks"))
    for label, row in rows[:SUMMARY_LIMIT]:
        lines.append(
            discord_text(
                "shared.loop_lag.callback_stats",
                label=_clip(label, 160),
                count=row[0],
                maximum=row[2],
            )
        )
    return "\n".join(lines)


async def enable(bot, config) -> float:
    """Start a window, log joinwatch sizes once, and return the deadline."""
    deadline = wall_time() + WINDOW_SECONDS
    await config.loop_lag_until.set(deadline)
    _measurement.records.clear()
    _measurement.samples = 0
    _measurement.worst_delay = 0.0
    _measurement.worst_window.clear()
    _measurement.sizes_logged = False
    _begin(config, deadline, resumed=False)
    await _log_sizes_once(bot, report_missing=True)
    return deadline


async def disable(config) -> None:
    """Stop timing and clear the stored deadline."""
    _disarm()
    await _clear_deadline(config)
    log.info("Loop lag measurement stopped")


async def resume(bot, config) -> None:
    """Continue an open window after a restart or reload."""
    try:
        raw = await config.loop_lag_until()
    except Exception:
        log.exception("Loop lag measurement could not read its deadline")
        return
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        return
    if raw <= wall_time():
        _disarm()
        await _clear_deadline(config)
        return
    _begin(config, float(raw), resumed=True)
    await _log_sizes_once(bot, report_missing=False)


async def note_suite_loaded(bot) -> None:
    """Log joinwatch sizes once Honeypot can be seen. See NHCogs/README.md."""
    if not _measurement.active:
        return
    try:
        await _log_sizes_once(bot, report_missing=True)
    except Exception:
        log.exception("Loop lag measurement could not log joinwatch sizes")


def pause() -> None:
    """Remove the timing wrapper without clearing a stored window."""
    _disarm()
    _measurement.sizes_logged = False


def _begin(config, deadline: float, *, resumed: bool) -> None:
    generation = _open(deadline)
    _schedule_stop(generation, deadline, config)
    when = format_deadline(deadline)
    if resumed:
        log.info("Loop lag measurement resumed until %s", when)
    else:
        log.info("Loop lag measurement started until %s", when)


def _open(deadline: float) -> int:
    _cancel_stop_task()
    _measurement.generation += 1
    _measurement.active_until = deadline
    _measurement.active = True
    _install()
    _schedule_probe(asyncio.get_running_loop())
    return _measurement.generation


def _schedule_probe(loop: asyncio.AbstractEventLoop) -> None:
    if _measurement.probe is not None:
        _measurement.probe.cancel()
    _measurement.window.clear()
    deadline = loop.time() + PROBE_SECONDS
    _measurement.probe = loop.call_at(deadline, _sample_delay, loop, deadline)


def _sample_delay(loop: asyncio.AbstractEventLoop, deadline: float) -> None:
    delay = max(0.0, loop.time() - deadline)
    _measurement.samples += 1
    if delay > _measurement.worst_delay or delay > THRESHOLD_SECONDS:
        busiest = sorted(_measurement.window.items(), key=lambda item: item[1][1], reverse=True)[:SUMMARY_LIMIT]
        if delay > _measurement.worst_delay:
            _measurement.worst_delay = delay
            _measurement.worst_window = busiest
        if delay > THRESHOLD_SECONDS:
            details = ", ".join(
                f"{label} {total * MS_PER_SECOND:.0f} ms/{count} calls"
                for label, (count, total) in busiest
            )
            log.warning("Event-loop timer late by %.0f ms. Callback totals: %s",
                        delay * MS_PER_SECOND, details or "none recorded")
    _schedule_probe(loop)


def _disarm() -> None:
    _measurement.generation += 1
    _deactivate()
    _cancel_stop_task()


def _deactivate() -> None:
    _measurement.active = False
    _uninstall()
    if _measurement.probe is not None:
        _measurement.probe.cancel()
        _measurement.probe = None
    _measurement.window.clear()


def _cancel_stop_task() -> None:
    task = _measurement.stop_task
    _measurement.stop_task = None
    if task is not None and not task.done():
        task.cancel()


def _schedule_stop(generation: int, deadline: float, config) -> None:
    _measurement.stop_task = asyncio.create_task(
        _wait_and_stop(generation, deadline, config),
        name="nhcogs-loop-lag",
    )


async def _wait_and_stop(generation: int, deadline: float, config) -> None:
    if generation != _measurement.generation:
        return
    try:
        delay = deadline - wall_time()
        if delay > 0:
            await asyncio.sleep(delay)
    except asyncio.CancelledError:
        return
    if generation != _measurement.generation:
        return
    _deactivate()
    try:
        current = await config.loop_lag_until()
        if generation != _measurement.generation or current != deadline:
            return
        await config.loop_lag_until.set(None)
    except Exception:
        log.exception("Loop lag measurement could not clear its deadline")
        return
    if generation != _measurement.generation:
        return
    log.info("Loop lag measurement stopped")


async def _clear_deadline(config) -> None:
    try:
        await config.loop_lag_until.set(None)
    except Exception:
        log.exception("Loop lag measurement could not clear its deadline")


def _install() -> None:
    events = asyncio.events
    # TimerHandle inherits Handle._run. Save both before either class changes,
    # then set the wrapper on TimerHandle itself.
    handle_run = events.Handle._run
    timer_run = events.TimerHandle._run
    if handle_run is not _timed_run:
        _measurement.handle_run = handle_run
    if timer_run is not _timed_run:
        _measurement.timer_run = timer_run
    events.Handle._run = _timed_run
    events.TimerHandle._run = _timed_run


def _uninstall() -> None:
    events = asyncio.events
    if _measurement.handle_run is not None and events.Handle._run is _timed_run:
        events.Handle._run = _measurement.handle_run
    if _measurement.timer_run is not None and events.TimerHandle._run is _timed_run:
        events.TimerHandle._run = _measurement.timer_run


def _timed_run(self):
    original = (
        _measurement.timer_run
        if isinstance(self, asyncio.events.TimerHandle)
        else _measurement.handle_run
    )
    if not _measurement.active or original is None:
        return None if original is None else original(self)
    probe = _measurement.probe
    task_label = _capture_task_label(self)
    started = perf_counter()
    try:
        return original(self)
    finally:
        elapsed = perf_counter() - started
        if probe is not None and probe is _measurement.probe and self._loop is probe._loop:
            try:
                _collect_window_time(self, elapsed, task_label)
            except Exception:
                log.exception("Loop lag sampler failed to identify callback")
        if elapsed > THRESHOLD_SECONDS:
            _record(self, elapsed, task_label=task_label)


def _collect_window_time(handle, elapsed: float, task_label: str | None) -> None:
    window = _measurement.window
    if elapsed < MIN_ATTRIBUTED_SECONDS:
        label = FAST_CALLBACK_LABEL
    else:
        callback = handle._callback
        label = task_label or _clip(_describe_callback(callback, getattr(callback, "__self__", None)))
        if len(window) >= MAX_LABELS and label not in window:
            label = OTHER_CALLBACK_LABEL
    count, total = window.get(label, (0, 0.0))
    window[label] = (count + 1, total + elapsed)


def _record(handle, elapsed: float, *, task_label: str | None = None) -> None:
    try:
        label = _clip(_label(handle, task_label=task_label))
        elapsed_ms = elapsed * MS_PER_SECOND
        _remember(label, elapsed_ms)
        log.warning("Loop lag: %s took %.0f ms", label, elapsed_ms)
    except Exception:
        log.exception("Loop lag recorder failed")


def _remember(label: str, elapsed_ms: float) -> None:
    records = _measurement.records
    row = records.get(label)
    if row is None:
        if len(records) >= MAX_LABELS:
            smallest = min(records, key=lambda key: records[key][2])
            if records[smallest][2] >= elapsed_ms:
                return
            del records[smallest]
        records[label] = [1, elapsed_ms, elapsed_ms]
        return
    row[0] += 1
    row[1] += elapsed_ms
    row[2] = max(row[2], elapsed_ms)


def _capture_task_label(handle) -> str | None:
    """Save the outer handler name without walking its await chain."""
    try:
        task = getattr(getattr(handle, "_callback", None), "__self__", None)
        if task is None or not _is_task(task):
            return None
        coroutine = task.get_coro()
        frame = getattr(coroutine, "cr_frame", None)
        if frame is None:
            return None
        code = getattr(coroutine, "cr_code", None)
        callback = (
            frame.f_locals.get("coro")
            if code is not None and code.co_name == "_run_event"
            else coroutine
        )
        if callback is None:
            return None
        name = getattr(callback, "__qualname__", None) or type(callback).__name__
        owner = getattr(callback, "__self__", None) or frame.f_locals.get("self")
        cog = getattr(owner, "qualified_name", None)
        parts = [name]
        if isinstance(cog, str) and cog:
            parts.append(f"cog={cog}")
        if task_name := _task_name(task):
            parts.append(f"task={task_name}")
        return _clip(" ".join(parts))
    except Exception:
        return None


def _label(handle, *, task_label: str | None = None) -> str:
    callback = getattr(handle, "_callback", None)
    if callback is None:
        return discord_text("shared.loop_lag.unknown_callback")
    owner = getattr(callback, "__self__", None)
    if _is_task(owner):
        return _describe_task(owner, task_label=task_label)
    return _describe_callback(callback, owner)


def _is_task(owner) -> bool:
    return callable(getattr(owner, "get_coro", None)) and callable(getattr(owner, "get_name", None))


def _describe_callback(callback, owner) -> str:
    qualname = (
        getattr(callback, "__qualname__", None)
        or getattr(callback, "__name__", None)
        or type(callback).__name__
    )
    cog = getattr(owner, "qualified_name", None) if owner is not None else None
    if isinstance(cog, str) and cog:
        return f"{qualname} cog={cog}"
    module = getattr(callback, "__module__", None)
    if isinstance(module, str) and module and module != "builtins":
        return f"{module}.{qualname}"
    return str(qualname)


def _describe_task(task, *, task_label: str | None = None) -> str:
    frames = _chain(task)
    interesting = [entry for entry in frames if not _is_scheduler(entry[0])]
    if task_label and (
        not interesting or all(frame is None for _code, frame, _name in interesting)
    ):
        return task_label
    chosen = interesting or frames
    if not chosen:
        function = "task"
    elif len(chosen) == 1:
        function = chosen[0][2]
    else:
        function = f"{chosen[0][2]} -> {chosen[-1][2]}"
    parts = [function]
    cog = _cog_name(chosen) or _cog_name(frames)
    if cog:
        parts.append(f"cog={cog}")
    task_name = _task_name(task)
    if task_name:
        parts.append(f"task={task_name}")
    return " ".join(parts)


def _chain(task) -> list[tuple]:
    try:
        current = task.get_coro()
    except Exception:
        return []
    frames: list[tuple] = []
    seen: set[int] = set()
    while current is not None and id(current) not in seen and len(frames) < CHAIN_LIMIT:
        seen.add(id(current))
        code = getattr(current, "cr_code", None)
        if code is not None:
            frames.append((
                code,
                getattr(current, "cr_frame", None),
                getattr(current, "__qualname__", code.co_name),
            ))
        nxt = getattr(current, "cr_await", None)
        current = nxt if getattr(nxt, "cr_code", None) is not None else None
    return frames


def _is_scheduler(code) -> bool:
    if code.co_name == "_run_event":
        return True
    filename = str(getattr(code, "co_filename", "")).replace("\\", "/")
    return "/asyncio/" in filename


def _cog_name(frames) -> str | None:
    for _code, frame, _qualname in frames:
        if frame is None:
            continue
        self_obj = frame.f_locals.get("self")
        name = getattr(self_obj, "qualified_name", None)
        if isinstance(name, str) and name:
            return name
    return None


def _task_name(task) -> str:
    try:
        name = task.get_name()
    except Exception:
        return ""
    if not isinstance(name, str) or not name or name.startswith("Task-"):
        return ""
    return name


def _clip(label: str, limit: int = LABEL_LIMIT) -> str:
    if len(label) <= limit:
        return label
    return label[: limit - 3] + "..."


def _honeypot(bot):
    get_cog = getattr(bot, "get_cog", None)
    if not callable(get_cog):
        return None
    try:
        return get_cog("Honeypot")
    except Exception:
        log.exception("Loop lag measurement could not find Honeypot")
        return None


async def _log_sizes_once(bot, *, report_missing: bool) -> None:
    if not _measurement.active or _measurement.sizes_logged:
        return
    if _honeypot(bot) is None:
        if report_missing:
            log.info("Loop lag: Honeypot is not loaded, so joinwatch sizes were not read")
            _measurement.sizes_logged = True
        return
    await _log_sizes(bot)
    _measurement.sizes_logged = True


async def _log_sizes(bot) -> None:
    honeypot = _honeypot(bot)
    guilds = _guilds(bot)
    if not guilds:
        log.info("Loop lag: no guilds were available for joinwatch sizes")
        return
    guild_ids = [guild.id for guild in guilds]
    counts = await _history_counts(getattr(honeypot, "_case_store", None), guild_ids)
    for guild in guilds:
        observations = counts.get(guild.id)
        rendered = "unavailable" if observations is None else str(observations)
        sizes = await _live_sizes(honeypot, guild)
        log.info(
            "Loop lag sizes: guild %s verified_members=%s pending_roles=%s "
            "pending_role_assignments=%s join_history_observations=%s",
            guild.id,
            sizes["verified"],
            sizes["pending_role"],
            sizes["pending_assignment"],
            rendered,
        )


def _guilds(bot) -> list:
    found = []
    seen: set[int] = set()
    for guild in getattr(bot, "guilds", ()) or ():
        guild_id = getattr(guild, "id", None)
        if isinstance(guild_id, int) and guild_id not in seen:
            seen.add(guild_id)
            found.append(guild)
    found.sort(key=lambda guild: guild.id)
    return found


def _source_lock(cog):
    lock = getattr(cog, "_joinwatch_live_source_lock", None)
    if lock is not None:
        return lock
    lock = asyncio.Lock()
    try:
        cog._joinwatch_live_source_lock = lock
    except Exception:
        return None
    return lock


async def _live_sizes(honeypot, guild) -> dict[str, int]:
    """Count SQLite live JoinWatch rows."""
    empty = {"verified": 0, "pending_role": 0, "pending_assignment": 0}
    store = getattr(honeypot, "_case_store", None)
    guild_id = getattr(guild, "id", None)
    if store is None or not isinstance(guild_id, int) or not callable(getattr(store, "counts", None)):
        return empty
    lock = _source_lock(honeypot)

    async def read() -> dict[str, int]:
        try:
            totals = await asyncio.to_thread(store.counts, guild_id)
        except Exception:
            log.warning("Loop lag: could not count live JoinWatch rows for guild %s", guild_id)
            return empty
        if not isinstance(totals, dict):
            return empty
        return {kind: _as_count(totals.get(kind)) for kind in empty}

    if lock is None:
        return await read()
    async with lock:
        return await read()


def _as_count(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


async def _history_counts(store, guild_ids: list[int]) -> dict[int, int | None]:
    if store is None or not callable(getattr(store, "count_observations", None)):
        log.info("Loop lag: Honeypot has no join-history store")
        return dict.fromkeys(guild_ids)

    def read() -> dict[int, int | None]:
        found: dict[int, int | None] = {}
        for guild_id in guild_ids:
            try:
                found[guild_id] = store.count_observations(guild_id)
            except Exception:
                log.warning("Loop lag: could not count join history for guild %s", guild_id)
                found[guild_id] = None
        return found

    return await asyncio.to_thread(read)
