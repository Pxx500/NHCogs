"""Per-bot admission for competing Discord calls. discord.py owns HTTP retries."""

import asyncio
from collections import OrderedDict
from enum import Enum, IntEnum
from functools import partial

from NHCogs.messages import message as discord_text

MAX_SYNC_BEFORE_AUDIT = 4
_INTERACTION_REPLY = object()

# Route.key values used by the pinned discord.py HTTPClient. Delete-message
# requests select age-specific sublimits, so a channel ID alone is insufficient.
_ROUTES = {
    "messages": "POST /channels/{channel_id}/messages",
    "edit-message": "PATCH /channels/{channel_id}/messages/{message_id}",
    "threads": "POST /channels/{channel_id}/messages/{message_id}/threads",
    "bulk-delete": "POST /channels/{channel_id}/messages/bulk-delete",
    "audit-log": "GET /guilds/{guild_id}/audit-logs",
    "invites": "GET /guilds/{guild_id}/invites",
    "vanity": "GET /guilds/{guild_id}/vanity-url",
}


def _bucket_expiry(http, scope):
    """Read an observed exhausted bucket without creating or changing client state."""
    match scope:
        case (str(operation), major):
            key = _ROUTES.get(operation)
        case _:
            return None
    if key is None:
        return None
    hashes = getattr(http, "_bucket_hashes", None)
    buckets = getattr(http, "_buckets", None)
    if isinstance(hashes, dict) and isinstance(buckets, dict):
        bucket = buckets.get(f"{hashes.get(key, key)}:{major}")
        if bucket is not None and bucket.remaining <= 0:
            return bucket.expires
    return None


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

        # Gateway events can arrive after the scheduler that sent a delete has unloaded.
        if not hasattr(bot, "_nh_message_deletions"):
            bot._nh_message_deletions = MessageDeletions()
        gate = bot._nh_discord_admission = DiscordAdmission(
            global_ready=global_ready,
            bucket_expiry=lambda scope: _bucket_expiry(getattr(bot, "http", None), scope),
            deletions=bot._nh_message_deletions,
        )
    return gate


def close_for_bot(bot):
    gate = getattr(bot, "_nh_discord_admission", None)
    if gate is not None:
        gate.close()


def start_for_bot(bot):
    """Allow a new suite to submit work after the previous instance unloaded."""
    gate = getattr(bot, "_nh_discord_admission", None)
    if gate is not None and gate._closed:
        del bot._nh_discord_admission
        fresh = for_bot(bot)
        # Already admitted requests still count until their real client calls
        # settle, even if a replacement cog starts handling new events first
        fresh._active = gate._active
        fresh._background = gate._background
        fresh._replies = gate._replies
        fresh._busy = gate._busy.copy()
        fresh._background_tasks = gate._background_tasks
        fresh._next_start = gate._next_start
        gate._successor = fresh
        return fresh
    return for_bot(bot)


class DeletionReason(Enum):
    """Only these fixed labels may be published alongside a bot deletion."""

    GALLERY = discord_text("audit.message_delete.gallery")
    FILTER = discord_text("audit.message_delete.filter")
    CLEANUP = discord_text("audit.message_delete.cleanup")
    AUTOMOD = discord_text("audit.message_delete.automod")
    GIF = discord_text("audit.message_delete.gif")
    MODERATOR = discord_text("audit.message_delete.moderator")
    COMMAND = discord_text("audit.message_delete.command")
    TEMPORARY = discord_text("audit.message_delete.temporary")
    OUTDATED = discord_text("audit.message_delete.outdated")

    @classmethod
    def public_label(cls, reason) -> str:
        if not isinstance(reason, cls):
            raise TypeError("Select a public DeletionReason")
        return reason.value


class MessageDeletions:
    """Correlate gateway events with admitted deletes on this bot's event loop."""

    TTL = 30
    LIMIT = 1024
    WAIT = 2

    def __init__(self):
        self._pending = {}
        self._confirmed = OrderedDict()

    def _expire(self, loop):
        while self._confirmed:
            expires, _ = next(iter(self._confirmed.values()))
            if expires > loop.time():
                loop.call_at(expires, self._expire, loop)
                return
            self._confirmed.popitem(last=False)

    async def execute(self, key, reason, allowed, operation, /, *args, **kwargs):
        if allowed is not None and not allowed():
            return False
        loop = asyncio.get_running_loop()
        # Concurrent attempts can race. Only a successful request owns the event.
        pending = self._pending.setdefault(key, set())
        done = loop.create_future()
        pending.add(done)
        try:
            await operation(*args, **kwargs)
            expires = loop.time() + self.TTL
            if not self._confirmed:
                loop.call_at(expires, self._expire, loop)
            self._confirmed[key] = (expires, reason)
            self._confirmed.move_to_end(key)
            if len(self._confirmed) > self.LIMIT:
                self._confirmed.popitem(last=False)
            return True
        finally:
            pending.remove(done)
            if not pending:
                del self._pending[key]
            done.set_result(None)

    def pending(self, key):
        return key in self._pending

    async def reason(self, key: int | frozenset[int]) -> str | None:
        """A bulk request only explains the matching bulk event, never a single delete."""
        if pending := self._pending.get(key):
            # The gateway can beat the REST response. Never cancel a delete on timeout.
            await asyncio.wait(pending.copy(), timeout=self.WAIT)
        confirmed = self._confirmed.get(key)
        if confirmed is None:
            return None
        expires, reason = confirmed
        return reason if expires > asyncio.get_running_loop().time() else None


class DiscordAdmission:
    """Reserve foreground capacity and pace background starts on the bot event loop."""

    def __init__(self, *, capacity=6, background_capacity=2, background_interval=0.05,
                 global_ready=None, bucket_expiry=None, deletions=None):
        if not 0 < background_capacity < capacity - 1 or background_interval < 0:
            raise ValueError("Reserve at least two foreground slots and use a nonnegative interval")
        self._global_ready = global_ready
        self._bucket_expiry = bucket_expiry
        self._cooldowns = {}
        self.capacity = capacity
        self.background_capacity = background_capacity
        self.interval = background_interval
        self._active = self._background = self._replies = 0
        self._next_start = 0.0
        self._busy = set()
        self._background_tasks = set()
        # Index eligible scopes separately so a blocked channel cannot make a release
        # scan all its waiters. Rotate ready scopes after each grant within a lane.
        self._waiters = [{} for _ in Priority]
        self._ready = [OrderedDict() for _ in Priority]
        self._timer = None
        self._global_wait = None
        self._global_event = None
        self._waiting_tasks = {}
        self._closed = False
        self._successor = None
        self.deletions = deletions if deletions is not None else MessageDeletions()
        self._sync_streak = 0

    def close(self):
        self._closed = True
        for handle in self._cooldowns.values():
            handle.cancel()
        self._cooldowns.clear()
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
        # Keep one slot for each foreground class that would otherwise be absent
        enforcing = self._active - self._background - self._replies
        reserve = int(priority != Priority.ENFORCEMENT and not enforcing)
        reserve += int(priority != Priority.REPLY and not self._replies)
        if self._active >= self.capacity - reserve:
            return False
        return priority < Priority.BACKGROUND or self._background < self.background_capacity

    def _reserve(self, priority, scope):
        self._active += 1
        if priority == Priority.REPLY:
            self._replies += 1
        elif priority >= Priority.BACKGROUND:
            self._background += 1
            self._next_start = asyncio.get_running_loop().time() + self.interval
            if priority == Priority.AUDIT or not self._waiters[Priority.AUDIT]:
                self._sync_streak = 0
            elif self._ready[Priority.AUDIT]:
                self._sync_streak += 1
        # Count a competing audit before the reservation hides this channel.
        if scope is not None and scope is not _INTERACTION_REPLY:
            self._busy.add(scope)
            for ready in self._ready:
                ready.pop(scope, None)

    def _global_paused(self):
        event = self._global_ready() if self._global_ready else None
        if event is None or event.is_set():
            return False
        if self._global_event is not event:
            if self._global_wait is not None:
                self._global_wait.cancel()
            self._global_event = event
            self._global_wait = asyncio.create_task(self._wait_for_global(event))
            self._global_wait.add_done_callback(self._global_resumed)
        return True

    async def _wait_for_global(self, event):
        # A fresh HTTP session can replace a cleared event without setting it.
        # Only a paused bot has a watcher. Check its current session on timeout.
        try:
            await asyncio.wait_for(event.wait(), timeout=1.0)
        except asyncio.TimeoutError:
            pass

    def _park_exhausted(self, scope):
        if scope is None or scope is _INTERACTION_REPLY or self._bucket_expiry is None:
            return False
        expires = self._bucket_expiry(scope)
        if expires is None:
            return False
        loop = asyncio.get_running_loop()
        if expires <= loop.time():
            return False
        for ready in self._ready:
            ready.pop(scope, None)
        if scope not in self._cooldowns:
            self._cooldowns[scope] = loop.call_at(expires, self._retry_scope, scope)
        return True

    def _retry_scope(self, scope):
        del self._cooldowns[scope]
        self._mark_ready(scope)
        self._wake()

    def _mark_ready(self, scope):
        if scope not in self._busy and scope not in self._cooldowns:
            for lane, ready in zip(self._waiters, self._ready, strict=True):
                if scope in lane:
                    ready[scope] = None

    def _dispatch(self, priority):
        ready = self._ready[priority]
        while ready and self._available(priority):
            if self._global_paused():
                if _INTERACTION_REPLY not in ready:
                    return
                scope = _INTERACTION_REPLY
            else:
                scope = next(iter(ready))
            if self._park_exhausted(scope):
                continue
            if priority >= Priority.BACKGROUND:
                loop = asyncio.get_running_loop()
                if self._next_start > loop.time():
                    if self._timer is None:
                        self._timer = loop.call_at(self._next_start, self._tick)
                    return
            del ready[scope]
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
        if task is not self._global_wait:
            return
        self._global_wait = None
        self._global_event = None
        if not task.cancelled():
            self._wake()

    def _tick(self):
        self._timer = None
        self._wake()

    def _wake(self):
        if self._closed:
            return
        self._dispatch(Priority.ENFORCEMENT)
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
            if self._background == previous and self._ready[priority]:
                return

    def _release(self, priority, scope):
        if self._successor is not None:
            self._successor._release(priority, None if scope is _INTERACTION_REPLY else scope)
            return
        self._active -= 1
        if priority == Priority.REPLY:
            self._replies -= 1
        elif priority >= Priority.BACKGROUND:
            self._background -= 1
        if scope is not None and scope is not _INTERACTION_REPLY:
            self._busy.remove(scope)
            self._mark_ready(scope)
        self._wake()

    async def _wait(self, priority, scope):
        waiter = asyncio.get_running_loop().create_future()
        task = asyncio.current_task()
        self._waiting_tasks[task] = waiter
        lane = self._waiters[priority]
        queue = lane.setdefault(scope, OrderedDict())
        queue[waiter] = None
        if scope not in self._busy and scope not in self._cooldowns:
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
                    if priority == Priority.AUDIT and not lane:
                        self._sync_streak = 0
                    self._ready[priority].pop(scope, None)
                    if scope in self._cooldowns and not any(scope in pending for pending in self._waiters):
                        self._cooldowns.pop(scope).cancel()
            raise
        finally:
            self._waiting_tasks.pop(task, None)

    def cancel_waiting(self, tasks):
        """Release this producer's queued requests while letting admitted calls settle."""
        for task in tasks:
            waiter = self._waiting_tasks.get(task)
            if waiter is not None:
                waiter.cancel()

    async def run_scoped(self, priority, scope, operation, /, *args, **kwargs):
        """Serialize calls sharing a route after it becomes eligible."""
        if priority == Priority.ENFORCEMENT:
            raise ValueError("Use direct admission for enforcement requests")
        return await self._run(priority, scope, operation, args, kwargs)

    async def run_message(self, priority, channel_id, operation, /, *args, **kwargs):
        """Share the channel's create-message limit across commands and publishers."""
        scope = ("messages", channel_id) if channel_id is not None else None
        return await self.run_scoped(priority, scope, operation, *args, **kwargs)

    async def send_message(self, priority, channel, /, *args, **kwargs):
        return await self.run_message(priority, channel.id, channel.send, *args, **kwargs)

    async def delete_message(self, priority, message, /, *, reason: DeletionReason, scope=None, allowed=None):
        args = (self.deletions.execute, message.id, DeletionReason.public_label(reason), allowed, message.delete)
        if scope is not None:
            return await self.run_scoped(priority, scope, *args)
        return await self.run(priority, *args)

    async def delete_batch(self, priority, channel, messages, /, *, reason: DeletionReason, allowed=None):
        label = DeletionReason.public_label(reason)
        messages = tuple(messages)
        # discord.py uses the single-message endpoint for a one-item batch
        key = messages[0].id if len(messages) == 1 else frozenset(message.id for message in messages)
        return await self.run_scoped(
            priority, ("bulk-delete", channel.id), self.deletions.execute, key, label, allowed,
            channel.delete_messages, messages, reason=label,
        )

    async def run(self, priority, operation, /, *args, **kwargs):
        return await self._run(priority, None, operation, args, kwargs)

    async def run_interaction_reply(self, operation, /, *args, **kwargs):
        """A follow-up webhook shares reply capacity but has its own rate limits."""
        return await self._run(Priority.REPLY, _INTERACTION_REPLY, operation, args, kwargs)

    def _background_finished(self, priority, scope, task):
        self._background_tasks.discard(task)
        self._release(priority, scope)
        if not task.cancelled():
            # A timed-out caller is no longer waiting for the result.
            task.exception()

    async def _run(self, priority, scope, operation, args, kwargs):
        if self._closed:
            raise asyncio.CancelledError
        if (priority < Priority.BACKGROUND and self._available(priority)
                and scope not in self._busy and not self._ready[priority]
                and (scope is _INTERACTION_REPLY or not self._global_paused())
                and not self._park_exhausted(scope)):
            self._reserve(priority, scope)
        else:
            while True:
                await self._wait(priority, scope)
                if self._closed:
                    self._release(priority, scope)
                    raise asyncio.CancelledError
                if scope is _INTERACTION_REPLY or not self._global_paused() and not self._park_exhausted(scope):
                    break
                self._release(priority, scope)
        background_task = None
        try:
            request = operation(*args, **kwargs)
            if priority < Priority.BACKGROUND:
                return await request
            # Cancelling discord.py during a global 429 can leave its global
            # event cleared. Keep the slot until the client finishes the call.
            background_task = asyncio.ensure_future(request)
            self._background_tasks.add(background_task)
            background_task.add_done_callback(partial(self._background_finished, priority, scope))
            return await asyncio.shield(background_task)
        finally:
            if background_task is None:
                self._release(priority, scope)
