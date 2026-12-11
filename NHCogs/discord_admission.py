"""Per-bot admission for competing Discord calls. discord.py owns HTTP retries."""

import asyncio
from collections import OrderedDict
from enum import IntEnum

MAX_SYNC_BEFORE_AUDIT = 4


class Priority(IntEnum):
    ENFORCEMENT = 0
    REPLY = 1
    BACKGROUND = 2
    AUDIT = 3


def for_bot(bot):
    """Reuse the suite's gate across its components."""
    gate = getattr(bot, "_nh_discord_admission", None)
    if gate is None:
        def global_ready():
            # Login may replace the HTTP session and its global rate limit event.
            event = getattr(getattr(bot, "http", None), "_global_over", None)
            return event if isinstance(event, asyncio.Event) else None

        gate = bot._nh_discord_admission = DiscordAdmission(global_ready=global_ready)
    return gate


def close_for_bot(bot):
    gate = getattr(bot, "_nh_discord_admission", None)
    if gate is not None:
        gate.close()
        del bot._nh_discord_admission


class DiscordAdmission:
    """Reserve foreground capacity and pace background starts on the bot event loop."""

    def __init__(self, *, capacity=6, background_capacity=2, background_interval=0.05, global_ready=None):
        if not 0 < background_capacity < capacity - 1 or background_interval < 0:
            raise ValueError("Reserve at least two foreground slots and use a nonnegative interval")
        self._global_ready = global_ready
        self.capacity = capacity
        self.background_capacity = background_capacity
        self.interval = background_interval
        self._active = self._background = 0
        self._next_start = 0.0
        self._busy = set()
        # Index eligible scopes separately so a blocked channel cannot make a release
        # scan all its waiters. Rotate ready scopes after each grant within a lane.
        self._waiters = [{} for _ in Priority]
        self._ready = [OrderedDict() for _ in Priority]
        self._timer = None
        self._global_wait = None
        self._closed = False
        self._sync_streak = 0

    def close(self):
        self._closed = True
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._global_wait is not None:
            self._global_wait.cancel()
        for lane, ready in zip(self._waiters, self._ready, strict=True):
            for queue in lane.values():
                for waiter in queue:
                    waiter.cancel()
            lane.clear()
            ready.clear()

    def _available(self, priority):
        if priority == Priority.ENFORCEMENT:
            return True
        if self._active >= self.capacity - 1:
            return False
        return priority == Priority.REPLY or self._background < self.background_capacity

    def _reserve(self, priority, scope):
        self._active += 1
        if scope is not None:
            self._busy.add(scope)
            for ready in self._ready:
                ready.pop(scope, None)
        if priority >= Priority.BACKGROUND:
            self._background += 1
            self._next_start = asyncio.get_running_loop().time() + self.interval
            if priority == Priority.AUDIT or not self._ready[Priority.AUDIT]:
                self._sync_streak = 0
            else:
                self._sync_streak += 1

    def _dispatch(self, priority):
        ready = self._ready[priority]
        while ready and self._available(priority):
            if priority >= Priority.BACKGROUND:
                event = self._global_ready() if self._global_ready else None
                if event is not None and not event.is_set():
                    if self._global_wait is None:
                        self._global_wait = asyncio.create_task(event.wait())
                        self._global_wait.add_done_callback(self._global_resumed)
                    return
                loop = asyncio.get_running_loop()
                if self._next_start > loop.time():
                    if self._timer is None:
                        self._timer = loop.call_at(self._next_start, self._tick)
                    return
            scope, _ = ready.popitem(last=False)
            queue = self._waiters[priority][scope]
            waiter, _ = queue.popitem(last=False)
            if not queue:
                del self._waiters[priority][scope]
            else:
                ready[scope] = None
            if not waiter.done():
                self._reserve(priority, scope)
                waiter.set_result(None)
                if priority >= Priority.BACKGROUND:
                    return

    def _global_resumed(self, task):
        self._global_wait = None
        if not task.cancelled():
            self._wake()

    def _tick(self):
        self._timer = None
        self._wake()

    def _wake(self):
        if self._closed:
            return
        self._dispatch(Priority.REPLY)
        while self._available(Priority.BACKGROUND):
            if self._ready[Priority.AUDIT] and (self._sync_streak >= MAX_SYNC_BEFORE_AUDIT or not self._ready[Priority.BACKGROUND]):
                priority = Priority.AUDIT
            elif self._ready[Priority.BACKGROUND]:
                priority = Priority.BACKGROUND
            else:
                return
            previous = self._background
            self._dispatch(priority)
            if self._background == previous:
                return

    def _release(self, priority, scope):
        self._active -= 1
        if priority >= Priority.BACKGROUND:
            self._background -= 1
        if scope is not None:
            self._busy.remove(scope)
            for lane, ready in zip(self._waiters, self._ready, strict=True):
                if scope in lane:
                    ready[scope] = None
        self._wake()

    async def _wait(self, priority, scope):
        waiter = asyncio.get_running_loop().create_future()
        lane = self._waiters[priority]
        queue = lane.setdefault(scope, OrderedDict())
        queue[waiter] = None
        if scope not in self._busy:
            self._ready[priority][scope] = None
        self._wake()
        try:
            await waiter
        except asyncio.CancelledError:
            if not waiter.cancelled():
                self._release(priority, scope)
            elif waiter in queue:
                del queue[waiter]
                if not queue and lane.get(scope) is queue:
                    del lane[scope]
                    self._ready[priority].pop(scope, None)
            raise

    async def run_scoped(self, priority, scope, operation, /, *args, **kwargs):
        """Serialize calls sharing a route after it becomes eligible."""
        if priority == Priority.ENFORCEMENT:
            raise ValueError("Use direct admission for enforcement requests")
        return await self._run(priority, scope, operation, args, kwargs)

    async def run(self, priority, operation, /, *args, **kwargs):
        return await self._run(priority, None, operation, args, kwargs)

    async def _run(self, priority, scope, operation, args, kwargs):
        if self._closed:
            raise asyncio.CancelledError
        if (priority < Priority.BACKGROUND and self._available(priority)
                and scope not in self._busy and not self._ready[priority]):
            self._reserve(priority, scope)
        else:
            while True:
                await self._wait(priority, scope)
                if self._closed:
                    self._release(priority, scope)
                    raise asyncio.CancelledError
                event = self._global_ready() if priority >= Priority.BACKGROUND and self._global_ready else None
                if event is None or event.is_set():
                    break
                self._release(priority, scope)
        try:
            return await operation(*args, **kwargs)
        finally:
            self._release(priority, scope)
