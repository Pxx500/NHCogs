"""Correlate Discord member changes with exact audit log evidence."""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from time import time
from uuid import uuid4

import discord

from .audit import AUDIT_RECENCY, audit_entry_matches, member_role_delta, role_entry_delta

_MEMBER_LIMIT = 1024
_EVENT_LIMIT = 32
_LOCK_STRIPES = 64
_WINDOW = AUDIT_RECENCY.total_seconds()
_ROLE_GRANTS = {"smute", "voiceban"}


def _active_timeout(deadline: datetime | None, received_at: float) -> float | None:
    if deadline is None:
        return None
    timestamp = deadline.timestamp()
    return timestamp if timestamp > received_at else None


@dataclass(frozen=True)
class _Action:
    name: str
    role_id: int | None = None
    expires_at: float | None = None


@dataclass
class _Observation:
    kind: discord.AuditLogAction
    received_at: float
    action: _Action
    role_delta: dict[str, list[int]] | None = None
    timeout: tuple[float | None, float | None] | None = None
    sticky_restore: bool = False
    request_id: str = field(default_factory=lambda: f"discord-event:{uuid4().hex}")
    entry_id: int | None = None

    def matches(self, entry, guild_id, target_id) -> bool:
        if not audit_entry_matches(entry, guild_id, self.kind, target_id, self.received_at):
            return False
        if self.role_delta is not None:
            audited = role_entry_delta(entry)
            direction = "added" if self.action.name in _ROLE_GRANTS else "removed"
            return self.action.role_id in audited[direction] and all(
                roles.issubset(self.role_delta[change]) for change, roles in audited.items()
            )
        if self.timeout is None:
            return True
        return (
            _active_timeout(getattr(entry.before, "timed_out_until", None), self.received_at),
            _active_timeout(getattr(entry.after, "timed_out_until", None), self.received_at),
        ) == self.timeout and (
            hasattr(entry.before, "timed_out_until") or hasattr(entry.after, "timed_out_until")
        )


@dataclass
class _MemberEvents:
    entries: deque = field(default_factory=lambda: deque(maxlen=_EVENT_LIMIT))
    observations: deque[_Observation] = field(default_factory=lambda: deque(maxlen=_EVENT_LIMIT))
    restoring_roles: dict[int, float] = field(default_factory=dict)


class SanctionEvents:
    def __init__(self, sanctions):
        self.sanctions = sanctions
        self.cog = sanctions.cog
        self._members: OrderedDict[tuple[int, int], _MemberEvents] = OrderedDict()
        self._locks = tuple(asyncio.Lock() for _ in range(_LOCK_STRIPES))

    def clear(self) -> None:
        self._members.clear()

    def forget_guild(self, guild_id: int) -> None:
        for key in [key for key in self._members if key[0] == guild_id]:
            del self._members[key]

    def _state(self, guild_id, target_id) -> _MemberEvents:
        key = guild_id, target_id
        state = self._members.get(key)
        if state is None:
            state = self._members[key] = _MemberEvents()
            if len(self._members) > _MEMBER_LIMIT:
                self._members.popitem(last=False)
        else:
            self._members.move_to_end(key)
        return state

    def _lock(self, guild_id, target_id) -> asyncio.Lock:
        return self._locks[hash((guild_id, target_id)) % _LOCK_STRIPES]

    async def _enabled(self, guild) -> bool:
        return (
            self.sanctions.enabled(guild.id)
            and not await self.cog.bot.cog_disabled_in_guild(self.cog, guild)
        )

    @contextmanager
    def sticky_restore(self, member: discord.Member, role_id: int):
        """Match a role update during the request or shortly after Discord accepts it."""
        if not self.sanctions.enabled(member.guild.id):
            yield
            return
        restoring = self._state(member.guild.id, member.id).restoring_roles
        restoring[role_id] = float("inf")
        try:
            yield
        except BaseException:
            restoring.pop(role_id, None)
            raise
        if role_id in restoring:
            restoring[role_id] = time() + _WINDOW

    async def member_ban(self, guild, user) -> None:
        await self._member_ban_change(guild, user, discord.AuditLogAction.ban, "ban")

    async def member_unban(self, guild, user) -> None:
        await self._member_ban_change(guild, user, discord.AuditLogAction.unban, "unban")

    async def _member_ban_change(self, guild, user, kind, name) -> None:
        observation = _Observation(kind, time(), _Action(name))
        async with self._lock(guild.id, user.id):
            if await self._enabled(guild):
                await self._record(guild, user.id, observation)

    async def member_update(self, before: discord.Member, after: discord.Member) -> None:
        received_at = time()
        guild = after.guild
        if not self.sanctions.enabled(guild.id):
            return
        old_timeout = _active_timeout(before.timed_out_until, received_at)
        new_timeout = _active_timeout(after.timed_out_until, received_at)
        delta = member_role_delta(before, after)
        has_role_changes = any(delta.values())
        if not has_role_changes and old_timeout == new_timeout:
            return
        async with self._lock(guild.id, after.id):
            if not await self._enabled(guild):
                return
            if has_role_changes:
                await self._roles(guild, after.id, received_at, delta)
            if old_timeout != new_timeout:
                await self._timeout(guild, after.id, received_at, old_timeout, new_timeout)

    async def _roles(self, guild, target_id, received_at, delta) -> None:
        config = self.cog.config.guild(guild)
        mute_role_id = await config.get_raw("mute_role_id", default=None)
        voice_role_id = await config.get_raw("voice_role_id", default=None)
        removed = delta["removed"]
        mute_removed = await self._removed_role(guild.id, target_id, "smute", mute_role_id, removed)
        voice_removed = await self._removed_role(guild.id, target_id, "voiceban", voice_role_id, removed)
        actions = tuple(
            _Action(name, role_id=role_id) for name, direction, role_id in (
                ("smute", "added", mute_role_id), ("sunmute", "removed", mute_removed),
                ("voiceban", "added", voice_role_id), ("voiceunban", "removed", voice_removed),
            ) if role_id in delta[direction]
        )
        if not actions:
            return
        restoring = self._state(guild.id, target_id).restoring_roles
        for action in actions:
            deadline = restoring.pop(action.role_id, None)
            restore = deadline is not None and received_at <= deadline and action.name in _ROLE_GRANTS
            await self._record(
                guild, target_id,
                _Observation(
                    discord.AuditLogAction.member_role_update, received_at, action,
                    role_delta=delta, sticky_restore=restore,
                ),
            )

    async def _removed_role(self, guild_id, target_id, action, configured_id, removed) -> int | None:
        if not removed or configured_id in removed:
            return configured_id
        current = await self.sanctions.active_case(guild_id, target_id, action)
        return current["role_id"] if current else None

    async def _timeout(self, guild, target_id, received_at, before, after) -> None:
        action = _Action("timeout" if after is not None else "untimeout", expires_at=after)
        await self._record(
            guild, target_id, _Observation(discord.AuditLogAction.member_update, received_at, action,
                                          timeout=(before, after)),
        )

    async def observe_entry(self, entry: discord.AuditLogEntry) -> None:
        guild = entry.guild
        if not self.sanctions.enabled(guild.id):
            return
        if entry.action not in (
            discord.AuditLogAction.ban, discord.AuditLogAction.unban, discord.AuditLogAction.kick,
            discord.AuditLogAction.member_role_update, discord.AuditLogAction.member_update,
        ):
            return
        if entry.action is discord.AuditLogAction.member_update and not (
            hasattr(entry.before, "timed_out_until") or hasattr(entry.after, "timed_out_until")
        ):
            return
        target_id = getattr(entry.target, "id", None)
        if target_id is None or abs(entry.created_at.timestamp() - time()) > _WINDOW:
            return
        async with self._lock(guild.id, target_id):
            if not await self._enabled(guild):
                return
            state = self._state(guild.id, target_id)
            known = any(candidate.id == entry.id for candidate in state.entries)
            if entry.action is discord.AuditLogAction.kick:
                if not known:
                    await self._emit(
                        guild, target_id, _Action("kick"), f"discord-audit:{entry.id}:kick",
                        occurred_at=entry.created_at.timestamp(), entry=entry,
                    )
                    state.entries.append(entry)
                return
            if not known:
                state.entries.append(entry)
            for observation in state.observations:
                if observation.entry_id is None and observation.matches(entry, guild.id, target_id):
                    await self._correlate(guild, target_id, state, observation, record_unknown=False)

    async def _record(self, guild, target_id, observation) -> None:
        state = self._state(guild.id, target_id)
        family = (discord.AuditLogAction.ban, discord.AuditLogAction.unban)
        previous = next(
            (
                item for item in reversed(state.observations)
                if item.action.role_id == observation.action.role_id
                and (item.kind is observation.kind or (item.kind in family and observation.kind in family))
            ),
            None,
        )
        if (
            previous is not None and previous.kind is observation.kind
            and observation.received_at - previous.received_at <= _WINDOW
            and previous.role_delta == observation.role_delta and previous.timeout == observation.timeout
        ):
            return
        state.observations.append(observation)
        await self._correlate(guild, target_id, state, observation, record_unknown=True)

    async def _correlate(self, guild, target_id, state, observation, *, record_unknown) -> None:
        same_role = [
            seen for seen in state.observations if seen.action.role_id == observation.action.role_id
        ]
        claimed = {seen.entry_id for seen in same_role}
        candidates = [
            entry for entry in state.entries
            if entry.id not in claimed and observation.matches(entry, guild.id, target_id)
        ]
        entry = candidates[0] if len(candidates) == 1 else None
        if entry is not None and any(
            seen is not observation and seen.entry_id is None and seen.matches(entry, guild.id, target_id)
            for seen in same_role
        ):
            entry = None
        if entry is None and not record_unknown:
            return
        if entry is not None or not observation.sticky_restore:
            occurred_at = observation.received_at if entry is None else entry.created_at.timestamp()
            await self._emit(
                guild, target_id, observation.action, f"{observation.request_id}:{observation.action.name}",
                occurred_at=occurred_at, entry=entry,
            )
        if entry is not None:
            observation.entry_id = entry.id

    async def _emit(self, guild, target_id, action, request_id, *, occurred_at, entry) -> None:
        actor_id = getattr(entry, "user_id", None)
        if actor_id is not None and actor_id == getattr(getattr(guild, "me", None), "id", None):
            await self.sanctions.confirm_bot_event(guild, target_id, action.name, entry, action.role_id)
            return
        await self.sanctions.observe(
            guild, target_id=target_id, action=action.name, request_id=request_id, occurred_at=occurred_at,
            actor_id=actor_id, reason=getattr(entry, "reason", None), expires_at=action.expires_at, role_id=action.role_id,
        )
