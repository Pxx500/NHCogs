from __future__ import annotations

import asyncio
import logging
import secrets
import sqlite3
from collections import OrderedDict, defaultdict, deque
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial, wraps
from itertools import groupby
from pathlib import Path
from time import monotonic, time
from typing import Generic, TypeVar

import discord

from NHCogs.approved_guilds import is_approved
from NHCogs.messages import message as text

from ..command_overview import channel_is_private
from ..discord_admission import Priority, for_bot
from .audit_outbox import (
    AuditEvent,
    AuditOutbox,
    AuditPreflightError,
    AuditPublisher,
    display_fields,
    render_descriptions,
)

log = logging.getLogger("red.NHModeration.audit")
MESSAGE_LIMIT = 2000
EMBED_DESCRIPTION_LIMIT = 4096
AUDIT_RECENCY = timedelta(seconds=30)
AUDIT_PAGE_SIZE = 5
RECENT_EVENTS_LIMIT = 256
INVITE_REFRESH_SECONDS = 300
AUDIT_ERROR_INTERVAL = 300
MEMBER_LOCK_STRIPES = 64
BAN_EVENT_GRACE_SECONDS = 0.25
MAX_INTAKE_HANDLERS = 256
_intake_token = ContextVar("audit_intake_token", default=None)
_event_time = ContextVar("audit_event_time", default=None)
EVENT_NAMES = (
    "message_edit", "message_delete", "user_change", "role_change", "role_create", "role_delete",
    "voice_change", "user_join", "user_left", "channel_change", "channel_create", "channel_delete",
    "guild_change", "emoji_change", "stickers_change", "commands_used", "invite_created",
    "invite_deleted", "thread_create", "thread_delete", "thread_change",
)
BOT_EVENTS = {"message_edit", "message_delete", "user_change", "voice_change"}
DEFAULT_COMMAND_LEVELS = ("MOD", "ADMIN", "BOT_OWNER", "GUILD_OWNER")
MEMBER_OPTIONS = {
    "nickname": ("nick", "audit.field.nickname", True),
    "flags": ("flags", "audit.field.flags", True),
    "timeout": ("timed_out_until", "audit.field.timeout", True),
    "pending": ("pending", "audit.field.pending", False),
    "avatar": ("guild_avatar", "audit.field.avatar", False),
    "boost": ("premium_since", "audit.field.boost", True),
    "roles": (None, "audit.field.roles", True),
}
DELETE_OPTIONS = {
    "cached_only": ("audit.field.cached_only", True),
    "bulk": ("audit.field.bulk", False),
    "individual": ("audit.field.individual", False),
    "ignore_commands": ("audit.field.ignore_commands", False),
}
ChangeValue_co = TypeVar("ChangeValue_co", covariant=True)
PermissionOverwrites = dict[discord.Role | discord.Member, discord.PermissionOverwrite]


@dataclass(frozen=True)
class ResourceChange(Generic[ChangeValue_co]):
    attribute: str
    label: str
    before: ChangeValue_co
    after: ChangeValue_co


@dataclass(frozen=True)
class Destination:
    channel: discord.TextChannel
    permissions: discord.Permissions | None
    event: dict
    private: bool
    audit: AuditLog
    guild: discord.Guild
    name: str
    sources: tuple
    received_at: float

    def allows_source(self, guild, source) -> bool:
        if self.private:
            return True
        return _source_is_public(guild, source)

    @property
    def embeds(self) -> bool:
        # Discord masks Embed Links during a send denial. Recheck it at publication.
        return self.event.get("embeds", True) and (
            self.permissions is None or not self.permissions.send_messages or self.permissions.embed_links
        )

    @property
    def can_read_audit_log(self) -> bool:
        return (self.guild.me is not None and self.guild.me.guild_permissions.view_audit_log
                and self.permissions is not None and self.permissions.view_audit_log)

    def with_emoji(self, value: str) -> str:
        emoji = self.event.get("emoji")
        return f"{emoji} {value}" if emoji else value

    async def send(self, title: str, description: str, fields: list[tuple[str, str]], *,
                   author: discord.abc.User | None = None, image_url: str | None = None,
                   subject_id=None, actor_id=None, batchable=True, entry_id=None, received_at=None,
                   extra=None, lookup=None, ignored_moderators=(), join_invite=False) -> None:
        member_label = None
        if author is not None and self.name in {"user_join", "user_left", "user_change", "voice_change"}:
            mention = f"<@{author.id}>"
            member_label = f"{mention} ({author.id})"
            if description == mention:
                description = member_label
            if description.split("\n", 1)[0] == member_label:
                fields = [(key, value) for key, value in fields
                          if not (key == text("audit.resource.id") and value == str(author.id))]
            else:
                member_label = None
        if not self.private:
            reasons = {text("audit.resource.reason"), text("audit.member.reason")}
            fields = [(name, value) for name, value in fields if name not in reasons]
        async def enrich():
            result = await lookup()
            if join_invite:
                additions = [(text("audit.invite.code"), _bounded(_invite_value(result), 120))] if result else []
                return {"fields": fields + additions, "inviter": getattr(getattr(result, "inviter", None), "id", None)}, False
            actor = getattr(result, "user_id", None)
            additions = _actor_fields(result)
            if not self.private:
                additions = [(label, value) for label, value in additions if label != text("audit.resource.reason")]
            suppress = actor in ignored_moderators or (
                self.name == "user_left" and self.audit._consume_ban(self.guild.id, author.id)
            )
            return {"actor": actor, "fields": fields + additions}, suppress

        avatar_url = getattr(getattr(author, "display_avatar", None), "url", None)
        await self.audit._collect_message(
            self, description, author, actor_id, received_at=self.received_at if received_at is None else received_at,
            subject_id=subject_id, batchable=batchable and not image_url, entry_id=entry_id,
            card={"title": self.with_emoji(title), "fields": fields, "image": str(image_url) if image_url else None,
                  "author_name": getattr(author, "display_name", None), "member_label": member_label,
                  "author_icon": str(avatar_url) if avatar_url else None,
                  **(extra or {})},
            enrich=enrich if lookup else None, reserve=(280 if join_invite else 1120 if self.private else 80),
        )


def _track_intake(handler):
    @wraps(handler)
    async def tracked(self, *args, **kwargs):
        if self._closing:
            return
        if _intake_token.get() is not None:
            await handler(self, *args, **kwargs)
            return
        if self._storage_offline:
            await self._reject_intake(args, text("audit.delivery.storage_unavailable"))
            return
        if len(self._intake) >= MAX_INTAKE_HANDLERS:
            await self._reject_intake(args, text("audit.delivery.capacity"))
            return
        task = asyncio.current_task()
        self._intake.add(task)
        original_time = _event_time.set(time())
        try:
            with self.outbox.track_intake() as token:
                previous = _intake_token.set(token)
                try:
                    await handler(self, *args, **kwargs)
                finally:
                    _intake_token.reset(previous)
        finally:
            _event_time.reset(original_time)
            self._intake.discard(task)

    return tracked


class AuditLog:
    def __init__(self, cog, database_path: Path) -> None:
        self.cog = cog
        self._recent: dict[int, deque[discord.AuditLogEntry]] = defaultdict(lambda: deque(maxlen=RECENT_EVENTS_LIMIT))
        self._delete_counts: dict[int, OrderedDict[int, int]] = defaultdict(OrderedDict)
        self._bans: dict[int, deque[tuple[datetime, int]]] = defaultdict(lambda: deque(maxlen=RECENT_EVENTS_LIMIT))
        self._pending_leaves: dict[tuple[int, int], asyncio.Event] = {}
        self._invites: dict[int, dict[str, int | None]] = {}
        self._invite_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._active_errors: dict[tuple[int, str], float] = {}
        self._member_locks = tuple(asyncio.Lock() for _ in range(MEMBER_LOCK_STRIPES))
        self._old_role_batches: dict[int, int] = {}
        self.outbox = AuditOutbox(database_path.with_name("audit-delivery.sqlite"))
        self.publisher = AuditPublisher(self.outbox, self._dispatch_message, self._report_delivery)
        self._publishing: asyncio.Task | None = None
        self._ready_wait: asyncio.Task | None = None
        self._intake: set[asyncio.Task] = set()
        self.unaccepted: defaultdict[int, int] = defaultdict(int)
        self._closing = False
        self._storage_offline = False
        self._stop_requested = asyncio.Event()

    async def start_delivery(self):
        await self._open_storage()
        self._ready_wait = asyncio.create_task(self.cog.bot.wait_until_red_ready())
        self._publishing = asyncio.create_task(self._run_delivery(), name="nhmoderation-audit-outbox")

    async def _open_storage(self):
        try:
            self._old_role_batches = await self.cog.history.pending_role_batches()
            self.outbox.blocked_guilds = frozenset(self._old_role_batches)
            await self.outbox.io(self.outbox.open)
        except (sqlite3.Error, OSError, RuntimeError, ValueError) as error:
            if not self._storage_offline:
                log.warning("Audit storage unavailable on startup (%s)", type(error).__name__)
            self._storage_offline = True
        else:
            self._storage_offline = False

    async def _run_delivery(self):
        try:
            await self._ready_wait
            delay = 1
            while self._storage_offline and not self._closing:
                try:
                    await asyncio.wait_for(self._stop_requested.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    await self._open_storage()
                    delay = min(60, delay * 2)
            if self._closing:
                return
            for guild_id, count in self._old_role_batches.items():
                self.publisher.notice(guild_id, text("audit.delivery.paused", count=count))
            await self.publisher.run()
        finally:
            if self._intake:
                await asyncio.wait(self._intake.copy())
            await self.outbox.io(self.outbox.close)

    async def stop_delivery(self):
        self._closing = True
        self._stop_requested.set()
        if self._ready_wait is not None and not self._ready_wait.done():
            self._ready_wait.cancel()
        self.publisher.stop(for_bot(self.cog.bot))
        if self._publishing is not None:
            # A request already handed to discord.py can settle after cog unload.
            # A replacement publisher shares its route reservation.
            await asyncio.wait({self._publishing}, timeout=2)

    async def _report_delivery(self, guild_id, detail):
        await self.cog.report_operational_error(
            guild_id=guild_id, action=text("audit.delivery.publish"), error=RuntimeError(detail),
        )

    async def queue_summary(self, guild_id: int) -> str:
        refused = self.unaccepted.get(guild_id, 0)
        if not self._storage_offline:
            try:
                pending, held, age, size = await self.outbox.io(self.outbox.guild_status, guild_id)
            except (sqlite3.Error, OSError, RuntimeError):
                pass
            else:
                return text("audit.queue.status", pending=pending, held=held, age=age,
                            kib=(size + 1023) // 1024, refused=refused,
                            previous=self._old_role_batches.get(guild_id, 0))
        return text("audit.queue.unavailable", refused=refused)

    async def _reject_intake(self, args, reason):
        source = next((arg for arg in args if hasattr(arg, "guild") or hasattr(arg, "guild_id") or hasattr(arg, "id")), None)
        if hasattr(source, "guild"):
            guild_id = getattr(source.guild, "id", None)
        else:
            guild_id = getattr(source, "guild_id", getattr(source, "id", None))
        if guild_id is None:
            return
        self.unaccepted[guild_id] += 1
        guild = self.cog.bot.get_guild(guild_id)
        if guild is not None:
            await self._report_audit_error(
                guild, text("audit.delivery.accept"),
                text("audit.delivery.intake", reason=reason, count=self.unaccepted[guild_id]),
            )

    async def _dispatch_message(self, guild_id, channel_id, nonce):
        payload = await self.outbox.io(self.outbox.inspect, nonce)
        if payload is None:
            return
        await self.outbox.wait_for_lookups(payload["events"])
        if self._closing:
            return
        await self._resolve_role_records(guild_id, channel_id, nonce, payload)
        if self._closing:
            return
        await for_bot(self.cog.bot).run_message(
            Priority.AUDIT, channel_id, self._publish_message, guild_id, channel_id, nonce
        )

    async def _resolve_role_records(self, guild_id, channel_id, nonce, payload):
        records = [record for record in payload["events"] if record["details"].get("role_lookup")]
        if not records:
            return
        guild = self.cog.bot.get_guild(guild_id)
        if guild is None or getattr(guild, "unavailable", False):
            return
        channel = guild.get_channel(channel_id)
        permitted = (guild.me is not None and channel is not None and guild.me.guild_permissions.view_audit_log
                     and getattr(channel.permissions_for(guild.me), "view_audit_log", False))
        gateway = tuple(self._recent.get(guild_id, ()))
        page = None
        config = await self.cog.config.guild(guild).all()
        for record in records:
            details = record["details"]
            match_args = (guild_id, record["subject"], record["at"], details["role_lookup"])
            entry = None
            if permitted and abs(time() - record["at"]) <= AUDIT_RECENCY.total_seconds():
                entry = await self._match_role_entry(gateway, *match_args)
                if entry is None:
                    if page is None:
                        async def read_page():
                            return [item async for item in guild.audit_logs(
                                action=discord.AuditLogAction.member_role_update, limit=AUDIT_PAGE_SIZE)]
                        try:
                            page = await for_bot(self.cog.bot).run_scoped(Priority.AUDIT, ("audit-log", guild_id), read_page)
                        except (discord.HTTPException, OSError):
                            page = []
                    entry = await self._match_role_entry((*gateway, *page), *match_args)
            await self._share_sanction_attribution(entry)
            fields = _actor_fields(entry)
            if not payload["private"]:
                fields = [(key, value) for key, value in fields if key != text("audit.resource.reason")]
            resolved = await self.outbox.io(self.outbox.resolve_record, nonce, record["id"],
                                 {"fields": details["fields"] + fields, "actor": getattr(entry, "user_id", None),
                                  "role_lookup": None, "lookup_reserve": 0},
                                 _ignored_moderator(config, entry),
                                 getattr(entry, "id", None))
            if not resolved and entry is not None:
                # A concurrent record may have claimed this attribution first.
                await self.outbox.io(self.outbox.resolve_record, nonce, record["id"],
                                     {"role_lookup": None, "lookup_reserve": 0})

    async def _publish_message(self, guild_id, channel_id, nonce):
        payload = await self.outbox.io(self.outbox.inspect, nonce)
        if payload is None:
            return
        guild = self.cog.bot.get_guild(guild_id)
        if guild is None or getattr(guild, "unavailable", False):
            raise ConnectionError("Audit guild temporarily unavailable")
        channel = guild.get_channel(channel_id)
        config = await self.cog.config.guild(guild).all()
        enabled = not await self.cog.bot.cog_disabled_in_guild(self.cog, guild)
        eligible = set()
        def permits_sources(data, record):
            for source_id, public_at_intake in data["sources"]:
                source = guild.get_channel_or_thread(source_id)
                if source is not None and _ignored_source(config, source):
                    return False
                if not data["private"]:
                    deleted_subject = (source is None and record["kind"] == "channel_delete"
                                       and record["subject"] == source_id)
                    if not public_at_intake or not (deleted_subject or _source_is_public(guild, source)):
                        return False
            return True

        audience_matches = channel is not None and channel_is_private(guild, channel) == payload["private"]
        if enabled and audience_matches:
            for record in payload["events"]:
                event = config["audit_events"].get(record["kind"], {})
                details = record["details"]
                if (permits_sources(payload, record) and _policy_matches(record, event)
                        and event.get("enabled") and event.get("channel") == channel_id
                        and record["subject"] not in config["audit_ignored_users"]
                        and details.get("actor") not in config["audit_ignored_moderators"]
                        and not (record["kind"] in BOT_EVENTS and details["bot"]
                                 and not event.get("bots", record["kind"] == "user_change"))
                        and not set(details["source_ids"]).intersection(config["audit_ignored_channels"])):
                    eligible.add(record["id"])
        if len(eligible) != len(payload["events"]):
            await self.outbox.io(self.outbox.restrict, nonce, eligible)
            log.warning("Skipped restricted audit content in guild %s for destination %s", guild_id, channel_id)
            if not eligible:
                return
            payload["events"] = [record for record in payload["events"] if record["id"] in eligible]
        permissions = channel.permissions_for(guild.me) if guild.me is not None else None
        if not permissions or not permissions.view_channel or not permissions.send_messages:
            raise AuditPreflightError("The audit destination is unavailable")
        if payload["presentation"][0] and not permissions.embed_links:
            payload = await self.outbox.io(self.outbox.switch_to_text, nonce, payload)
            if payload is None:
                raise AuditPreflightError("The pending post requires Embed Links")

        async def send(part):
            live = guild.get_channel(channel_id)
            if live is None or channel_is_private(guild, live) != part.payload["private"]:
                raise AuditPreflightError("Audit destination visibility changed")
            if not all(permits_sources(part.payload, record) for record in part.payload["events"]):
                raise AuditPreflightError("The audit source visibility changed")
            permissions = live.permissions_for(guild.me) if guild.me is not None else None
            embeds = part.payload["presentation"][0]
            if not permissions or not permissions.view_channel or not permissions.send_messages or (
                embeds and not permissions.embed_links
            ):
                raise AuditPreflightError("The audit destination is unavailable")
            options = _post_options(part)
            if "content" in options:
                return await live.send(options.pop("content"), **options)
            return await live.send(**options)

        await self.outbox.deliver(nonce, send, payload)

    def forget_guild(self, guild_id: int) -> None:
        self._old_role_batches.pop(guild_id, None)
        self.outbox.blocked_guilds = frozenset(self._old_role_batches)
        self.unaccepted.pop(guild_id, None)
        self._recent.pop(guild_id, None)
        self._delete_counts.pop(guild_id, None)
        self._bans.pop(guild_id, None)
        self._invites.pop(guild_id, None)
        self._invite_locks.pop(guild_id, None)
        for key in [key for key in self._active_errors if key[0] == guild_id]:
            del self._active_errors[key]

    async def refresh_invites(self) -> None:
        bot = self.cog.bot
        await bot.wait_until_red_ready()
        while True:
            settings = await self.cog.config.all_guilds()
            for guild_id, config in settings.items():
                if not is_approved(guild_id):
                    continue
                if not config["audit_events"].get("user_join", {}).get("enabled"):
                    continue
                guild = bot.get_guild(guild_id)
                if guild is None or guild.me is None or not guild.me.guild_permissions.manage_guild:
                    continue
                if await bot.cog_disabled_in_guild(self.cog, guild):
                    continue
                async with self._invite_locks[guild_id]:
                    invites = await self._read_invites(guild)
                    if invites is not None:
                        self._invites[guild_id] = _invite_counts(invites)
            await asyncio.sleep(INVITE_REFRESH_SECONDS)

    async def observe_entry(self, entry: discord.AuditLogEntry) -> None:
        event = {
            discord.AuditLogAction.message_delete: "message_delete",
            discord.AuditLogAction.member_role_update: "user_change",
            discord.AuditLogAction.member_update: "user_change",
        }.get(entry.action)
        if event is not None and await self.event(entry.guild, event) is not None:
            self._recent[entry.guild.id].appendleft(entry)

    async def _share_sanction_attribution(self, entry):
        events = getattr(getattr(self.cog, "sanctions", None), "events", None)
        if entry is not None and events is not None:
            try:
                await events.observe_entry(entry)
            except Exception as error:
                await self.cog._report_background_error(entry.guild, "attribute moderation event", error)
        return entry

    async def event(self, guild, name: str) -> tuple[dict, dict] | None:
        if guild.id in self._old_role_batches:
            return None
        config = await self.cog.config.guild(guild).all()
        event = config["audit_events"].get(name, {})
        if not event.get("enabled") or await self.cog.bot.cog_disabled_in_guild(self.cog, guild):
            return None
        return config, event

    async def destination(self, guild, name: str, event: dict, *sources) -> Destination | None:
        channel_id = event.get("channel")
        channel = guild.get_channel(channel_id) if channel_id is not None else None
        action = text("audit.delivery.route", event=name)
        private = channel is not None and channel_is_private(guild, channel)
        permissions = channel.permissions_for(guild.me) if channel is not None and guild.me is not None else None
        can_send = permissions is not None and permissions.view_channel and permissions.send_messages
        if name == "message_edit" and not (private and can_send):
            log.warning("Skipped message edit audit in guild %s: private destination %s is unavailable",
                        guild.id, channel_id)
            return None
        if channel is None:
            await self._report_audit_error(
                guild, action, text("audit.delivery.unavailable"), channel_id=channel_id,
            )
            return None
        # Queue other events during temporary permission loss. The publisher
        # reports the denial and retries against the configured audience.
        if can_send:
            await self._recover_audit_error(guild, action)
        return Destination(channel, permissions, event, private, self, guild, name,
                           tuple(s for s in sources if s is not None), _event_time.get() or time())

    async def _report_audit_error(self, guild, action: str, message: str, *, channel_id: int | None = None) -> None:
        key = (guild.id, action)
        now = monotonic()
        if now - self._active_errors.get(key, float("-inf")) < AUDIT_ERROR_INTERVAL:
            return
        self._active_errors[key] = now
        await self.cog.report_operational_error(
            guild_id=guild.id, action=action, error=RuntimeError(message), channel_id=channel_id,
        )

    async def _recover_audit_error(self, guild, action: str) -> None:
        if self._active_errors.pop((guild.id, action), None) is not None:
            await self.cog._mark_operational_recovered(guild, action)

    @_track_intake
    async def message_edit(self, before: discord.Message, after: discord.Message) -> None:
        received_at = time()
        guild = before.guild
        if guild is None or before.content == after.content:
            return
        settings = await self.event(guild, "message_edit")
        if settings is None:
            return
        config, event = settings
        if _ignored_source(config, before.channel) or _ignored_author(config, event, before.author):
            return
        destination = await self.destination(guild, "message_edit", event, before.channel)
        if destination is not None:
            await self._collect_message(destination, _edit_description(destination, before, after),
                                        before.author, None, received_at=received_at)

    async def _collect_message(self, destination, description, author, actor_id, *, received_at,
                               subject_id=None, batchable=True, card=None, entry_id=None, enrich=None, reserve=0):
        source_ids = [value for source in destination.sources for value in (
                      source.id, getattr(source, "category_id", None), getattr(source, "parent_id", None),
                      getattr(getattr(source, "parent", None), "category_id", None))
                      if value is not None]
        event = destination.event
        record_id = secrets.token_hex(8) if enrich else None
        details = {"description": description, "bot": getattr(author, "bot", False), "settings": event,
                   "actor": actor_id, "source_ids": source_ids, **(card or {})}
        if enrich:
            details["lookup_reserve"] = reserve
        record = AuditEvent(destination.guild.id, destination.channel.id, author.id if author is not None else subject_id,
                            destination.name, received_at,
                            tuple((s.id, _source_is_public(destination.guild, s)) for s in destination.sources),
                            destination.private, (destination.embeds, event.get("color"), event.get("emoji") or ""),
                            details, batchable, record_id)
        with self.outbox.track_lookup(record_id) as lookup_reserved:
            try:
                nonce = await self.outbox.io(self.outbox.collect, record, entry_id, _intake_token.get())
            except (sqlite3.Error, OSError) as error:
                reason = (text("audit.delivery.storage_full") if "full" in str(error).lower()
                          else text("audit.delivery.storage_unavailable"))
                await self._reject_intake((destination.guild,), reason)
                return
            self.publisher.wake()
            remaining = AUDIT_RECENCY.total_seconds() - max(0, time() - received_at)
            if not nonce or not lookup_reserved or remaining <= 0:
                return
            try:
                updates, suppress = await asyncio.wait_for(enrich(), timeout=remaining)
                updates["lookup_reserve"] = 0
                await self.outbox.io(partial(self.outbox.resolve_record, intake=_intake_token.get()), nonce, record_id, updates, suppress)
            except (discord.HTTPException, OSError, sqlite3.Error, asyncio.TimeoutError) as exc:
                failure = type(exc).__name__
            else:
                return
        await self._report_audit_error(destination.guild, text("audit.delivery.lookup"), failure)

    async def _ignore_delete(self, config: dict, event: dict, message: discord.Message) -> bool:
        if _ignored_author(config, event, message.author):
            return True
        return event.get("ignore_commands", False) and (
            await self.cog.bot.get_context(message)
        ).valid

    @_track_intake
    async def message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        received_at = time()
        guild = self.cog.bot.get_guild(payload.guild_id) if payload.guild_id is not None else None
        if guild is None or (settings := await self.event(guild, "message_delete")) is None:
            return
        config, event = settings
        source = guild.get_channel_or_thread(payload.channel_id)
        if source is None or _ignored_source(config, source):
            return
        message = payload.cached_message
        if message is None and event.get("cached_only", True):
            return
        if message is not None and await self._ignore_delete(config, event, message):
            return
        destination = await self.destination(guild, "message_delete", event, source)
        if destination is None or not destination.allows_source(guild, source):
            return
        deletions = for_bot(self.cog.bot).deletions
        reason = await deletions.reason(payload.message_id)
        lookup = None
        if message is not None and not reason and not deletions.pending(payload.message_id):
            lookup = partial(self.deletion_entry, guild, destination, message)
        await _send_deletion(destination, source, payload.message_id, message, lookup, received_at=received_at,
                             reason=reason, ignored_moderators=config["audit_ignored_moderators"])

    @_track_intake
    async def bulk_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        received_at = time()
        guild = self.cog.bot.get_guild(payload.guild_id) if payload.guild_id is not None else None
        if guild is None or (settings := await self.event(guild, "message_delete")) is None:
            return
        config, event = settings
        if not event.get("bulk"):
            return
        source = guild.get_channel_or_thread(payload.channel_id)
        if source is None or _ignored_source(config, source):
            return
        destination = await self.destination(guild, "message_delete", event, source)
        if destination is None or not destination.allows_source(guild, source):
            return
        reason = await for_bot(self.cog.bot).deletions.reason(frozenset(payload.message_ids))
        actor = getattr(guild.me, "id", None) if reason else None
        if actor in config["audit_ignored_moderators"]:
            return
        await destination.send(
            text("audit.bulk.title"), text("audit.bulk.description") + _deleted_by(actor, reason),
            [(text("audit.message_edit.channel"), source.mention),
             (text("audit.bulk.count"), str(len(payload.message_ids)))],
            extra={"bulk_item": True}, actor_id=actor,
        )
        if event.get("individual"):
            for message in payload.cached_messages:
                if not await self._ignore_delete(config, event, message):
                    await _send_deletion(destination, source, message.id, message, None,
                                         received_at=received_at, bulk=True, reason=reason)

    async def deletion_entry(self, guild, destination: Destination, message) -> discord.AuditLogEntry | None:
        action = discord.AuditLogAction.message_delete

        def matches_source(entry):
            # Discord groups deletes by author and channel. Our own entries need an exact message ID.
            return (entry.user_id != getattr(guild.me, "id", None)
                    and getattr(getattr(entry.extra, "channel", None), "id", None) == message.channel.id)

        entry = await self.audit_entry(
            guild, destination, action, message.author.id, use_gateway=True, matches_change=matches_source,
        )
        if entry is None or self._claim_deletion(guild.id, entry):
            return entry
        latest_id = entry.id
        entry = await self.audit_entry(
            guild, destination, action, message.author.id,
            matches_change=lambda candidate: candidate.id >= latest_id and matches_source(candidate),
        )
        return entry if entry is not None and self._claim_deletion(guild.id, entry) else None

    def _claim_deletion(self, guild_id: int, entry: discord.AuditLogEntry) -> bool:
        counts = self._delete_counts[guild_id]
        count = entry.extra.count
        if count <= counts.get(entry.id, 0):
            return False
        counts[entry.id] = count
        counts.move_to_end(entry.id)
        if len(counts) > RECENT_EVENTS_LIMIT:
            counts.popitem(last=False)
        return True

    async def audit_entry(
        self, guild, destination: Destination, action: discord.AuditLogAction, target_id: int | str,
        *, use_gateway: bool = False, matches_change: Callable[[discord.AuditLogEntry], bool] | None = None,
    ) -> discord.AuditLogEntry | None:
        if not destination.can_read_audit_log:
            return None
        def unique_match(entries):
            matches = {
                entry.id: entry for entry in entries
                if audit_entry_matches(entry, guild.id, action, target_id, destination.received_at)
                and (matches_change is None or matches_change(entry))
            }
            return next(iter(matches.values())) if len(matches) == 1 else None

        if use_gateway:
            cached = unique_match(self._recent.get(guild.id, ()))
            if cached is not None:
                return cached
        async def read_page():
            if time() - destination.received_at > AUDIT_RECENCY.total_seconds():
                return []
            return [entry async for entry in guild.audit_logs(action=action, limit=AUDIT_PAGE_SIZE)]

        page = await for_bot(self.cog.bot).run_scoped(Priority.AUDIT, ("audit-log", guild.id), read_page)
        return unique_match(page)

    @_track_intake
    async def member_update(self, before: discord.Member, after: discord.Member) -> None:
        received_at = time()
        stripe = hash((after.guild.id, after.id)) % MEMBER_LOCK_STRIPES
        async with self._member_locks[stripe]:
            await self._member_update(before, after, received_at)

    async def _member_update(self, before: discord.Member, after: discord.Member, received_at: float) -> None:
        guild = after.guild
        settings = await self.event(guild, "user_change")
        if settings is None:
            return
        config, event = settings
        if _ignored_author(config, event, after, default_bots=True):
            return
        facets = _member_facets(before, after, event)
        delta = member_role_delta(before, after) if event.get("roles", True) else {}
        role_changed = any(delta.values())
        if not (facets or role_changed):
            return
        destination = await self.destination(guild, "user_change", event)
        if destination is None:
            return
        if role_changed:
            may_attribute = destination.can_read_audit_log
            candidates = self._recent.get(guild.id, ()) if may_attribute else ()
            entry = await self._match_role_entry(candidates, guild.id, after.id, received_at, delta)
            await self._share_sanction_attribution(entry)
            if entry is not None and _ignored_moderator(config, entry):
                await self.outbox.io(self.outbox.remember_role, guild.id, entry.id)
            else:
                sections = _role_descriptions(after.id, delta)
                extra = {"role_sections": sections} if len(sections) > 1 else {}
                if entry is None and may_attribute:
                    extra.update(role_lookup=delta, lookup_reserve=1100 if destination.private else 70)
                await destination.send(text("audit.member.updated"), sections[0], _actor_fields(entry),
                                       author=after, actor_id=getattr(entry, "user_id", None),
                                       entry_id=getattr(entry, "id", None), received_at=received_at, extra=extra)
        if facets:
            async def lookup():
                entry = await self.audit_entry(
                    guild, destination, discord.AuditLogAction.member_update, after.id,
                    use_gateway=True, matches_change=lambda candidate: _diff_matches(candidate, facets),
                )
                return await self._share_sanction_attribution(entry)
            extra = {}
            if len(facets) == 1 and facets[0].attribute == "flags":
                extra["flag_transition"] = (before.flags.value, after.flags.value)
            await destination.send(text("audit.member.updated"), after.mention, _before_after(facets), author=after,
                                   received_at=received_at, lookup=lookup, extra=extra,
                                   ignored_moderators=config["audit_ignored_moderators"])

    async def _match_role_entry(self, candidates, guild_id, member_id, received_at, delta):
        matches = {
            entry.id: entry for entry in candidates
            if role_entry_matches(entry, guild_id, member_id, received_at, delta)
        }
        if not matches:
            return None
        # An older matching entry cannot explain a new change after a consumed, newer entry.
        newest = matches[max(matches)]
        if await self.outbox.io(self.outbox.has_recorded, guild_id, newest.id):
            return None
        for entry in matches.values():
            if entry.id != newest.id and not await self.outbox.io(self.outbox.has_recorded, guild_id, entry.id):
                return None
        return newest

    @_track_intake
    async def role(self, action: str, role: discord.Role, before: discord.Role | None = None) -> None:
        name = f"role_{action}"
        changes = _resource_changes(before, role, ROLE_FIELDS)
        if before is not None and not changes:
            return
        settings = await self.event(role.guild, name)
        if settings is None:
            return
        destination = await self.destination(role.guild, name, settings[1])
        if destination is None:
            return
        action_name = "role_update" if action == "change" else name
        lookup = partial(self.audit_entry, role.guild, destination, getattr(discord.AuditLogAction, action_name), role.id)
        fields = [(text("audit.resource.name"), role.name), (text("audit.resource.id"), str(role.id))]
        fields += _before_after(changes)
        if before is not None:
            fields.append((text("audit.resource.role_color"), str(role.color)))
        await destination.send(text(f"audit.resource.{name}"), role.mention, fields,
                               subject_id=role.id, lookup=lookup, ignored_moderators=settings[0]["audit_ignored_moderators"])

    @_track_intake
    async def channel(self, action: str, channel: discord.abc.GuildChannel, before=None) -> None:
        name = f"channel_{action}"
        changes = _resource_changes(before, channel, CHANNEL_FIELDS)
        overwrites = _overwrite_change(before, channel)
        if overwrites is not None:
            changes.append(overwrites)
        if before is not None and not changes:
            return
        settings = await self.event(channel.guild, name)
        if settings is None or _ignored_source(settings[0], channel):
            return
        destination = await self.destination(channel.guild, name, settings[1], channel)
        if destination is None or not destination.allows_source(channel.guild, channel):
            return
        if before is not None and not destination.allows_source(channel.guild, before):
            return
        action_name = "channel_update" if action == "change" else name
        if overwrites is not None:
            lookup = partial(self._overwrite_entry, channel, destination, overwrites) if len(changes) == 1 else None
        else:
            lookup = partial(self.audit_entry,
                channel.guild, destination, getattr(discord.AuditLogAction, action_name), channel.id,
            )
        fields = [(text("audit.resource.id"), str(channel.id))]
        if before is not None:
            fields += _before_after(changes)
        else:
            fields += [(text("audit.resource.name"), channel.name), (text("audit.resource.type"), str(channel.type))]
        await destination.send(text(f"audit.resource.{name}"), channel.mention, fields,
                               subject_id=channel.id, lookup=lookup, ignored_moderators=settings[0]["audit_ignored_moderators"])

    async def _overwrite_entry(self, channel, destination, change: ResourceChange[PermissionOverwrites]):
        old = {target.id: overwrite for target, overwrite in change.before.items()}
        new = {target.id: overwrite for target, overwrite in change.after.items()}
        changed = old.keys() | new.keys()
        if len(changed) != 1:
            return None
        target = next(iter(changed))
        before, after = old.get(target), new.get(target)
        action = discord.AuditLogAction.overwrite_update
        if before is None:
            action = discord.AuditLogAction.overwrite_create
        elif after is None:
            action = discord.AuditLogAction.overwrite_delete
        return await self.audit_entry(
            channel.guild, destination, action, channel.id,
            matches_change=lambda entry: (
                getattr(entry.extra, "id", None) == target and _overwrite_matches(entry, before, after)
            ),
        )

    async def _read_invites(self, guild) -> list[discord.Invite] | None:
        action = text("audit.delivery.invites")
        try:
            invites = await for_bot(self.cog.bot).run_scoped(
                Priority.AUDIT, ("invites", guild.id), guild.invites,
            )
            if "VANITY_URL" in guild.features and (
                vanity := await for_bot(self.cog.bot).run_scoped(Priority.AUDIT, ("vanity", guild.id), guild.vanity_invite)
            ) is not None:
                invites.append(vanity)
        except Exception as error:
            self._invites.pop(guild.id, None)
            await self._report_audit_error(guild, action, type(error).__name__)
            return None
        await self._recover_audit_error(guild, action)
        return invites

    async def _join_invite(self, guild):
        if guild.me is None or not guild.me.guild_permissions.manage_guild:
            return None
        async with self._invite_locks[guild.id]:
            previous = self._invites.get(guild.id, {})
            current = await self._read_invites(guild)
            if current is None:
                return None
            self._invites[guild.id] = _invite_counts(current)
            changed = [invite for invite in current if (
                invite.uses is not None and previous.get(invite.code) is not None
                and invite.uses > previous[invite.code]
            )]
        if len(changed) == 1 and changed[0].uses == previous[changed[0].code] + 1:
            return changed[0]
        return None

    @_track_intake
    async def member_join(self, member: discord.Member) -> None:
        guild = member.guild
        self._consume_ban(guild.id, member.id)
        settings = await self.event(guild, "user_join")
        if settings is None or member.id in settings[0]["audit_ignored_users"]:
            return
        destination = await self.destination(guild, "user_join", settings[1])
        if destination is None:
            return
        fields = _member_snapshot(member)
        lookup = partial(self._join_invite, guild) if destination.embeds and destination.private else None
        await destination.send(text("audit.member.joined"), member.mention, fields, author=member,
                               lookup=lookup, join_invite=True)

    async def member_ban(self, guild: discord.Guild, user: discord.User | discord.Member) -> None:
        if await self.event(guild, "user_left") is not None:
            self._bans[guild.id].appendleft((discord.utils.utcnow(), user.id))
            if pending := self._pending_leaves.get((guild.id, user.id)):
                pending.set()

    def _consume_ban(self, guild_id: int, user_id: int) -> bool:
        since = discord.utils.utcnow() - AUDIT_RECENCY
        bans = self._bans.get(guild_id)
        if not bans:
            return False
        if matched := next((ban for ban in bans if ban[0] >= since and ban[1] == user_id), None):
            bans.remove(matched)
            return True
        return False

    @_track_intake
    async def member_remove(self, member: discord.Member) -> None:
        guild = member.guild
        settings = await self.event(guild, "user_left")
        if settings is None or member.id in settings[0]["audit_ignored_users"]:
            return
        if self._consume_ban(guild.id, member.id):
            return
        destination = await self.destination(guild, "user_left", settings[1])
        if destination is None:
            return
        pending = asyncio.Event()
        key = (guild.id, member.id)
        self._pending_leaves[key] = pending
        try:
            try:
                await asyncio.wait_for(pending.wait(), timeout=BAN_EVENT_GRACE_SECONDS)
            except asyncio.TimeoutError:
                pass
        finally:
            self._pending_leaves.pop(key, None)
        if self._consume_ban(*key):
            return
        await destination.send(text("audit.member.left"), member.mention, _member_snapshot(member), author=member,
                               lookup=partial(self.audit_entry, guild, destination, discord.AuditLogAction.kick, member.id),
                               ignored_moderators=settings[0]["audit_ignored_moderators"])

    @_track_intake
    async def invite(self, action: str, invite: discord.Invite) -> None:
        guild = invite.guild
        if not isinstance(guild, discord.Guild):
            return
        async with self._invite_locks[guild.id]:
            counts = self._invites.get(guild.id)
            if counts is not None:
                if action == "created":
                    counts[invite.code] = invite.uses
                else:
                    counts.pop(invite.code, None)
        name = f"invite_{action}"
        settings = await self.event(guild, name)
        if settings is None:
            return
        source = invite.channel
        if source is not None and _ignored_source(settings[0], source):
            return
        destination = await self.destination(guild, name, settings[1], source)
        if destination is None or not destination.allows_source(guild, source):
            return
        channel_label = source.mention if source else text("audit.configuration.unset")
        fields = [(text("audit.message_edit.channel"), channel_label),
                  (text("audit.invite.inviter"), f"<@{invite.inviter.id}> ({invite.inviter.id})" if invite.inviter else text("audit.configuration.unset"))]
        lookup = None
        if action == "deleted":
            lookup = partial(self.audit_entry, guild, destination, discord.AuditLogAction.invite_delete, invite.code)
        elif invite.inviter is not None and invite.inviter.id in settings[0]["audit_ignored_moderators"]:
            return
        if destination.private:
            fields.insert(0, (text("audit.invite.code"), invite.code))
        actor_id = None if action == "deleted" else getattr(invite.inviter, "id", None)
        await destination.send(text(f"audit.{name}.title"), invite.code if destination.private else channel_label, fields,
                               actor_id=actor_id, batchable=False, lookup=lookup,
                               ignored_moderators=settings[0]["audit_ignored_moderators"])

    @_track_intake
    async def voice(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState) -> None:
        guild = member.guild
        changes = _resource_changes(before, after, VOICE_FIELDS)
        if not changes or (settings := await self.event(guild, "voice_change")) is None:
            return
        config, event = settings
        if _ignored_author(config, event, member) or any(
            _ignored_source(config, channel) for channel in (before.channel, after.channel) if channel is not None
        ):
            return
        destination = await self.destination(guild, "voice_change", event, before.channel, after.channel)
        if destination is not None and all(
            destination.allows_source(guild, source) for source in (before.channel, after.channel) if source is not None
        ):
            moderated_changes = [change for change in changes if change.attribute in {"mute", "deaf"}]
            lookup = partial(self.audit_entry,
                guild, destination, discord.AuditLogAction.member_update, member.id,
                matches_change=lambda candidate: _diff_matches(candidate, moderated_changes),
            ) if moderated_changes else None
            await destination.send(text("audit.voice.title"), member.mention, _before_after(changes), author=member,
                                   lookup=lookup, ignored_moderators=config["audit_ignored_moderators"])

    @_track_intake
    async def thread(self, action: str, thread: discord.Thread, before: discord.Thread | None = None) -> None:
        name = f"thread_{action}"
        changes = _resource_changes(before, thread, THREAD_FIELDS)
        if before is not None and not changes:
            return
        settings = await self.event(thread.guild, name)
        if settings is None or _ignored_source(settings[0], thread):
            return
        destination = await self.destination(thread.guild, name, settings[1], thread)
        if destination is None or not destination.allows_source(thread.guild, thread):
            return
        action_name = "thread_update" if action == "change" else name
        lookup = partial(self.audit_entry, thread.guild, destination, getattr(discord.AuditLogAction, action_name), thread.id)
        fields = [(text("audit.resource.id"), str(thread.id)),
                  (text("audit.resource.type"), str(thread.type))]
        if before is None:
            owner = text("audit.configuration.unset") if thread.owner_id is None else f"<@{thread.owner_id}> ({thread.owner_id})"
            fields.append((text("audit.thread.owner"), owner))
        else:
            fields += _before_after(changes)
        await destination.send(text(f"audit.resource.{name}"), thread.mention, fields, subject_id=thread.id,
                               lookup=lookup, ignored_moderators=settings[0]["audit_ignored_moderators"])

    @_track_intake
    async def thread_delete(self, payload: discord.RawThreadDeleteEvent) -> None:
        guild = self.cog.bot.get_guild(payload.guild_id)
        if guild is None or (settings := await self.event(guild, "thread_delete")) is None:
            return
        ignored = settings[0]["audit_ignored_channels"]
        parent = guild.get_channel(payload.parent_id)
        if payload.thread_id in ignored or payload.parent_id in ignored or (
            parent is not None and _ignored_source(settings[0], parent)
        ):
            return
        destination = await self.destination(guild, "thread_delete", settings[1], parent)
        if destination is None or not destination.allows_source(guild, parent):
            return
        if not destination.private and payload.thread_type == discord.ChannelType.private_thread:
            return
        lookup = partial(self.audit_entry, guild, destination, discord.AuditLogAction.thread_delete, payload.thread_id)
        fields = [(text("audit.resource.id"), str(payload.thread_id)),
                  (text("audit.resource.type"), str(payload.thread_type)),
                  (text("audit.thread.parent"), f"<#{payload.parent_id}>")]
        await destination.send(text("audit.resource.thread_delete"), f"<#{payload.thread_id}>", fields,
                               subject_id=payload.thread_id, lookup=lookup, ignored_moderators=settings[0]["audit_ignored_moderators"])

    @_track_intake
    async def guild_update(self, before: discord.Guild, after: discord.Guild) -> None:
        changes = _resource_changes(before, after, GUILD_FIELDS)
        if not changes or (settings := await self.event(after, "guild_change")) is None:
            return
        destination = await self.destination(after, "guild_change", settings[1])
        if destination is None:
            return
        await destination.send(text("audit.guild.title"), after.name, _before_after(changes), subject_id=after.id,
                               lookup=partial(self.audit_entry, after, destination, discord.AuditLogAction.guild_update, after.id),
                               ignored_moderators=settings[0]["audit_ignored_moderators"])

    @_track_intake
    async def expressions(self, guild, family: str, before, after) -> None:
        changed = _expression_change(family, before, after)
        if changed is None:
            return
        name = "emoji_change" if family == "emoji" else "stickers_change"
        settings = await self.event(guild, name)
        if settings is None or (destination := await self.destination(guild, name, settings[1])) is None:
            return
        expression, action, changes = changed
        fields = [(text("audit.resource.id"), str(expression.id)), *(_before_after(changes) if changes else [])]
        audit_action = getattr(discord.AuditLogAction, f"{family}_{'update' if action == 'restrictions' else action}")
        lookup = partial(self.audit_entry,
            guild, destination, audit_action, expression.id,
            matches_change=(lambda candidate: _diff_matches(candidate, changes)) if changes else None,
        )
        await destination.send(
            text(f"audit.expression.{family}_{action}"), expression.name, fields,
            image_url=expression.url if family == "sticker" else None, subject_id=expression.id,
            lookup=lookup, ignored_moderators=settings[0]["audit_ignored_moderators"],
        )

    @_track_intake
    async def command(self, ctx) -> None:
        if ctx.guild is None or ctx.command is None or ctx.command.qualified_name == "report":
            return
        settings = await self.event(ctx.guild, "commands_used")
        if settings is None:
            return
        config, event = settings
        if (_ignored_source(config, ctx.channel) or ctx.author.id in config["audit_ignored_users"]
                or ctx.author.id in config["audit_ignored_moderators"]):
            return
        level = ctx.command.requires.privilege_level.name
        if level not in event.get("levels", DEFAULT_COMMAND_LEVELS):
            return
        destination = await self.destination(ctx.guild, "commands_used", event, ctx.channel)
        if destination is not None and destination.allows_source(ctx.guild, ctx.channel):
            invocation = ctx.message.content if destination.private else ctx.command.qualified_name
            await destination.send(text("audit.command.title"), invocation, [
                (text("audit.message_edit.channel"), ctx.channel.mention),
                (text("audit.command.required"), level),
                (text("audit.command.effective"), await _effective_privilege(self.cog.bot, ctx)),
            ], author=ctx.author, actor_id=ctx.author.id)


ROLE_FIELDS = {
    "name": "audit.resource.name", "colour": "audit.field.color", "hoist": "audit.field.hoist",
    "mentionable": "audit.field.mentionable", "permissions": "audit.field.permissions", "display_icon": "audit.field.icon",
}
CHANNEL_FIELDS = {
    "name": "audit.resource.name", "topic": "audit.field.topic", "category_id": "audit.field.category",
    "slowmode_delay": "audit.field.slowmode", "nsfw": "audit.field.nsfw", "bitrate": "audit.field.bitrate",
    "user_limit": "audit.field.user_limit",
}
VOICE_FIELDS = {"channel": "audit.field.voice_channel", "mute": "audit.field.mute", "deaf": "audit.field.deaf"}
THREAD_FIELDS = {
    "name": "audit.resource.name", "archived": "audit.field.archived", "locked": "audit.field.locked",
    "auto_archive_duration": "audit.field.auto_archive",
}
GUILD_FIELDS = {"name": "audit.resource.name", "verification_level": "audit.field.verification"}


async def _effective_privilege(bot, ctx) -> str:
    if await bot.is_owner(ctx.author):
        return "BOT_OWNER"
    if ctx.author.id == ctx.guild.owner_id:
        return "GUILD_OWNER"
    if await bot.is_admin(ctx.author):
        return "ADMIN"
    if await bot.is_mod(ctx.author):
        return "MOD"
    return "NONE"


def _member_snapshot(member) -> list[tuple[str, str]]:
    return [
        (text("audit.resource.name"), member.display_name),
        (text("audit.resource.id"), str(member.id)),
        (text("audit.member.created"), discord.utils.format_dt(member.created_at)),
        (text("audit.member.joined_at"), discord.utils.format_dt(member.joined_at)
         if member.joined_at else text("audit.configuration.unset")),
    ]


def _invite_counts(invites) -> dict[str, int | None]:
    return {invite.code: invite.uses for invite in invites}


def _invite_value(invite) -> str:
    return f"`{invite.code}` · <@{invite.inviter.id}> ({invite.inviter.id})" if invite.inviter else f"`{invite.code}`"


def _expression_change(family, before, after):
    old = {item.id: item for item in before}
    new = {item.id: item for item in after}
    for item in before:
        if item.id not in new:
            return item, "delete", []
    for item in after:
        if item.id not in old:
            return item, "create", []
    for item in after:
        previous = old[item.id]
        labels = {"name": "audit.resource.name"}
        if family == "sticker":
            labels.update(emoji="audit.field.tags", description="audit.field.description")
        if changes := _resource_changes(previous, item, labels):
            return item, "update", changes
        if family == "emoji" and previous.roles != item.roles:
            return item, "restrictions", _resource_changes(previous, item, {"roles": "audit.field.roles"})
    return None


def _show(value) -> str:
    if value is None:
        rendered = text("audit.configuration.unset")
    elif isinstance(value, bool):
        rendered = text("audit.configuration.on") if value else text("audit.configuration.off")
    elif isinstance(value, discord.Permissions | discord.MemberFlags):
        rendered = ", ".join(name.replace("_", " ") for name, enabled in value if enabled)
    elif isinstance(value, dict):
        rendered = "\n".join(f"{target.mention}: {_show(overwrite)}" for target, overwrite in value.items())
    elif isinstance(value, list):
        rendered = ", ".join(role.mention for role in value)
    elif isinstance(value, discord.PermissionOverwrite):
        allow, deny = value.pair()
        rendered = text("audit.field.allow_deny", allow=_show(allow), deny=_show(deny))
    elif isinstance(value, discord.abc.GuildChannel):
        rendered = value.mention
    else:
        return str(value)
    return rendered or text("audit.field.empty")


def _resource_changes(before, after, attributes) -> list[ResourceChange]:
    changes = []
    if before is not None:
        for attribute, label in attributes.items():
            old, new = getattr(before, attribute, None), getattr(after, attribute, None)
            if old != new:
                changes.append(ResourceChange(attribute, label, old, new))
    return changes


def _overwrite_change(before, after) -> ResourceChange[PermissionOverwrites] | None:
    if before is None:
        return None
    old, new = before.overwrites, after.overwrites
    changed = [target for target in dict.fromkeys((*old, *new)) if old.get(target) != new.get(target)]
    if not changed:
        return None
    return ResourceChange(
        "overwrites", "audit.field.permissions",
        {target: old[target] for target in changed if target in old},
        {target: new[target] for target in changed if target in new},
    )


def _member_facets(before, after, event) -> list[ResourceChange]:
    return _resource_changes(before, after, {
        attribute: label for option, (attribute, label, default) in MEMBER_OPTIONS.items()
        if attribute is not None and event.get(option, default)
    })


def member_role_delta(before, after) -> dict[str, list[int]]:
    old = {role.id for role in before.roles}
    new = {role.id for role in after.roles}
    return {
        "added": [role.id for role in after.roles if role.id not in old],
        "removed": [role.id for role in before.roles if role.id not in new],
    }


def audit_entry_matches(entry, guild_id, action, target_id, received_at) -> bool:
    return (
        entry.action is action
        and getattr(getattr(entry, "guild", None), "id", guild_id) == guild_id
        and getattr(entry.target, "id", None) == target_id
        and abs(entry.created_at.timestamp() - received_at) <= AUDIT_RECENCY.total_seconds()
    )


def role_entry_matches(entry, guild_id, target_id, received_at, delta) -> bool:
    return audit_entry_matches(
        entry, guild_id, discord.AuditLogAction.member_role_update, target_id, received_at,
    ) and role_entry_delta(entry) == {direction: set(roles) for direction, roles in delta.items()}


def role_entry_delta(entry) -> dict[str, set[int]]:
    return {
        direction: {role.id for role in getattr(source, "roles", ())}
        for source, direction in ((entry.before, "removed"), (entry.after, "added"))
    }


def _role_descriptions(member_id, delta):
    # Leave room for a full moderator reason and actor even with plain text.
    ordered = [(action, role) for action in ("removed", "added") for role in delta[action]]
    sections = []
    for offset in range(0, len(ordered), 30):
        lines = [f"<@{member_id}> ({member_id})"]
        for action, roles in groupby(ordered[offset:offset + 30], key=lambda item: item[0]):
            lines.append(text(f"audit.member.roles_{action}", roles=", ".join(f"<@&{role}>" for _, role in roles)))
        sections.append("\n".join(lines))
    return sections


def _before_after(changes):
    return [
        (text(f"audit.resource.{side}"), "\n".join(f"{text(change.label)}: {_show(getattr(change, side))}" for change in changes))
        for side in ("before", "after")
    ]


def _diff_matches(entry, changes: list[ResourceChange]) -> bool:
    return all(
        getattr(entry.before, change.attribute, None) == change.before
        and getattr(entry.after, change.attribute, None) == change.after
        for change in changes
    )


def _overwrite_matches(entry, before, after) -> bool:
    old_pair = before.pair() if before is not None else (None, None)
    new_pair = after.pair() if after is not None else (None, None)
    for key, old, new in zip(("allow", "deny"), old_pair, new_pair, strict=True):
        if old != new or hasattr(entry.before, key) or hasattr(entry.after, key):
            observed_old = getattr(entry.before, key, None)
            observed_new = getattr(entry.after, key, None)
            if getattr(old, "value", 0) != getattr(observed_old, "value", 0):
                return False
            if getattr(new, "value", 0) != getattr(observed_new, "value", 0):
                return False
    return True


def _ignored_moderator(config: dict, entry) -> bool:
    return entry is not None and entry.user_id in config["audit_ignored_moderators"]


def _actor_fields(entry, *, scope: str = "resource") -> list[tuple[str, str]]:
    if entry is None:
        return []
    fields = []
    if entry.user_id is not None:
        fields.append((text(f"audit.{scope}.actor"), f"<@{entry.user_id}> ({entry.user_id})"))
    if entry.reason:
        fields.append((text(f"audit.{scope}.reason"), entry.reason))
    return fields


def _ignored_source(config: dict, channel) -> bool:
    ignored = config["audit_ignored_channels"]
    parent = getattr(channel, "parent", None)
    return any(channel_id in ignored for channel_id in (
        channel.id, getattr(channel, "parent_id", None), getattr(channel, "category_id", None),
        getattr(parent, "category_id", None),
    ))


def _ignored_author(config: dict, event: dict, author, *, default_bots: bool = False) -> bool:
    return author.id in config["audit_ignored_users"] or (author.bot and not event.get("bots", default_bots))


def _source_is_public(guild, source):
    permissions_for = getattr(source, "permissions_for", None)
    if not permissions_for:
        return False
    return getattr(source, "type", None) != discord.ChannelType.private_thread and permissions_for(guild.default_role).view_channel


def _deleted_by(actor, reason):
    if actor is None:
        return ""
    if reason:
        return text("audit.message_delete.bot", user=f"<@{actor}>", reason=reason)
    return text("audit.message_delete.actor", user=f"<@{actor}>")


async def _send_deletion(destination: Destination, source, message_id: int, message, lookup, *, received_at,
                         ignored_moderators=(), bulk=False, reason=None) -> None:
    bot_id = getattr(destination.guild.me, "id", None) if reason else None
    if bot_id in ignored_moderators:
        return
    limit = EMBED_DESCRIPTION_LIMIT if destination.embeds else MESSAGE_LIMIT
    if message is None:
        uncached = text("audit.message_delete.uncached", channel=source.mention, id=message_id,
                        actor=_deleted_by(bot_id, reason))
        await destination.audit._collect_message(destination, destination.with_emoji(uncached),
                                                 None, bot_id, received_at=received_at)
        return
    header = text("audit.message_delete.heading", user=message.author.mention,
                  id=message.author.id, channel=source.mention)
    header = destination.with_emoji(header)
    content = message.content or text("audit.message_delete.empty")
    attachments = ""
    if message.attachments:
        names = ", ".join(discord.utils.escape_markdown(item.filename) for item in message.attachments)
        attachments = "\n" + text("audit.message_delete.files", names=_bounded(names, 1024))
    def description(actor):
        heading = header + _deleted_by(actor, reason)
        return heading + "\n" + _bounded(content, limit - _units(heading) - _units(attachments) - 1) + attachments

    async def enrich():
        actor = getattr(await lookup(), "user_id", None)
        return {"description": description(actor), "actor": actor}, actor in ignored_moderators

    await destination.audit._collect_message(destination, description(bot_id), message.author, bot_id, received_at=received_at,
                                             card={"bulk_item": True} if bulk else None,
                                             enrich=enrich if lookup else None, reserve=45)


def _edit_comparison(before: str, after: str, limit: int) -> str:
    previous = before or text("audit.message_edit.empty")
    current = after or text("audit.message_edit.empty")
    template = "audit.message_edit.comparison"
    available = limit - len(text(template, before="", after=""))
    # Share space between long versions and let either use the other's spare room
    previous_limit = max(available // 2, available - _units(current))
    previous = _bounded(previous, previous_limit)
    return text(template, before=previous, after=_bounded(current, available - _units(previous)))


def _edit_description(destination: Destination, before, after) -> str:
    channel = getattr(before.channel, "name", str(before.channel.id))
    label = channel.replace("\\", r"\\").replace("[", r"\[").replace("]", r"\]")
    header = text("audit.message_edit.heading", url=after.jump_url, user=before.author.mention,
                  id=before.author.id, channel=label)
    if before.reference is not None and isinstance(before.reference.resolved, discord.Message):
        header += text("audit.message_edit.reply_context", url=before.reference.resolved.jump_url)
    header = destination.with_emoji(header)
    limit = EMBED_DESCRIPTION_LIMIT if destination.embeds else MESSAGE_LIMIT
    comparison = _edit_comparison(before.content, after.content, limit - _units(header) - 1)
    return header + "\n" + comparison


def _policy_matches(record, current):
    previous = record["details"]["settings"]
    # Already accepted posts keep their appearance. The publisher separately
    # checks the live destination, enabled flag and bot-author policy.
    checked_elsewhere = {"color", "emoji", "embeds", "enabled", "channel", "bots"}
    if record["kind"] == "message_delete":
        if not record["details"].get("bulk_item"):
            checked_elsewhere.update(("bulk", "individual"))
        if record["subject"] is not None:
            checked_elsewhere.add("cached_only")
    return all(current.get(key) == previous.get(key) for key in (current.keys() | previous.keys()) - checked_elsewhere)


def _post_options(part):
    embeds, color, _emoji = part.payload["presentation"]
    description = render_descriptions(part.payload["events"])
    options = {"allowed_mentions": discord.AllowedMentions.none(), "nonce": part.nonce}
    if embeds:
        records = part.payload["events"]
        single = records[0]["details"] if len(records) == 1 else {}
        if "title" in single:
            embed = discord.Embed(description=_bounded(single["description"], EMBED_DESCRIPTION_LIMIT), color=color)
            name = single["title"]
            if single["author_name"] and not single.get("member_label"):
                name += f" · {single['author_name']} ({records[0]['subject']})"
            name = _bounded(name, 256)
            embed.set_author(name=name, icon_url=single["author_icon"])
            if single["image"]:
                embed.set_image(url=single["image"])
            fields = display_fields(records[0], single)
            if fields:
                used = _units(embed.description or "") + _units(name) + sum(_units(key) for key, _ in fields)
                allowance = max(1, (6000 - used) // len(fields))
                for key, value in fields:
                    embed.add_field(name=key, value=_bounded(value, min(1024, allowance)), inline=False)
        else:
            embed = discord.Embed(description=_bounded(description, EMBED_DESCRIPTION_LIMIT), color=color)
        return {"embed": embed, **options}
    return {"content": _bounded(description, MESSAGE_LIMIT), **options}


def _units(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def _bounded(value: str, limit: int) -> str:
    if limit <= 0:
        return ""
    encoded = value.encode("utf-16-le")
    if len(encoded) <= 2 * limit:
        return value
    return encoded[:2 * (limit - 1)].decode("utf-16-le", errors="ignore") + "…"
