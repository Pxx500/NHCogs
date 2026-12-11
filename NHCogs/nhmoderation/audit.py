from __future__ import annotations

import asyncio
import json
import logging
from collections import OrderedDict, defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import wraps
from itertools import groupby
from pathlib import Path
from time import monotonic, time
from typing import Generic, TypeVar

import discord

from NHCogs.messages import message as text

from ..command_overview import channel_is_private
from ..discord_admission import Priority, for_bot
from .audit_outbox import AuditEvent, AuditOutbox, AuditPublisher, render_descriptions
from .role_audit_delivery import RoleAuditDelivery, RoleChange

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
    permissions: discord.Permissions
    event: dict
    private: bool
    audit: AuditLog
    guild: discord.Guild
    name: str
    sources: tuple

    def allows_source(self, guild, source) -> bool:
        if self.private:
            return True
        return _source_is_public(guild, source)

    @property
    def embeds(self) -> bool:
        return self.event.get("embeds", True) and self.permissions.embed_links

    def with_emoji(self, value: str) -> str:
        emoji = self.event.get("emoji")
        return f"{emoji} {value}" if emoji else value

    async def post(self, *args, **kwargs):
        sent = await for_bot(self.audit.cog.bot).run_scoped(
            Priority.AUDIT, ("messages", self.channel.id), self._publish_if_allowed, *args, **kwargs
        )
        if not sent:
            if self.name == "message_edit":
                log.warning("Skipped queued message edit in guild %s: routing or permissions changed", self.guild.id)
            else:
                await self.audit._report_audit_error(
                    self.guild, f"route {self.name} audit", "Queued audit routing or permissions changed",
                    channel_id=self.channel.id,
                )

    async def _publish_if_allowed(self, *args, **kwargs):
        settings = await self.audit.event(self.guild, self.name)
        if settings is None or settings[1] != self.event:
            return False
        channel = self.guild.get_channel(self.channel.id)
        if channel is None or self.guild.me is None or channel_is_private(self.guild, channel) != self.private:
            return False
        permissions = channel.permissions_for(self.guild.me)
        if not permissions.view_channel or not permissions.send_messages or ("embed" in kwargs and not permissions.embed_links):
            return False
        for source in self.sources:
            if _ignored_source(settings[0], source):
                return False
            if not self.private:
                live = self.guild.get_channel_or_thread(source.id)
                if live is None and self.name == "channel_delete":
                    live = source
                if not self.allows_source(self.guild, live):
                    return False
        await channel.send(*args, **kwargs)
        return True

    async def send(self, title: str, description: str, fields: list[tuple[str, str]], *,
                   author: discord.abc.User | None = None, image_url: str | None = None,
                   nonce: str | None = None) -> None:
        mentions = discord.AllowedMentions.none()
        if not self.private:
            reasons = {text("audit.resource.reason"), text("audit.member.reason")}
            fields = [(name, value) for name, value in fields if name not in reasons]
        options = {"nonce": nonce} if nonce is not None else {}
        if self.embeds:
            embed = discord.Embed(
                description=_bounded(self.with_emoji(description), EMBED_DESCRIPTION_LIMIT),
                color=self.event.get("color"),
            )
            header = title if author is None else f"{title} · {author.display_name} ({author.id})"
            embed.set_author(name=header, icon_url=author.display_avatar.url if author else None)
            if image_url:
                embed.set_image(url=image_url)
            allowance = (
                (6000 - len(embed) - sum(len(label) for label, _ in fields)) // len(fields)
                if fields else 0
            )
            for name, value in fields:
                embed.add_field(name=name, value=_bounded(value, min(1024, allowance)), inline=False)
            await self.post(embed=embed, allowed_mentions=mentions, **options)
        else:
            rendered = "\n".join((f"**{self.with_emoji(title)}**", description, *(f"{name}: {value}" for name, value in fields)))
            await self.post(_bounded(rendered, MESSAGE_LIMIT), allowed_mentions=mentions, **options)


def _track_intake(handler):
    @wraps(handler)
    async def tracked(self, *args, **kwargs):
        if self._closing:
            return
        task = asyncio.current_task()
        self._intake.add(task)
        try:
            await handler(self, *args, **kwargs)
        finally:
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
        self.role_delivery = RoleAuditDelivery(database_path, self._send_role_batch, self._report_role_failure)
        self.outbox = AuditOutbox(database_path.with_name("audit-delivery.sqlite"))
        self.publisher = AuditPublisher(self.outbox, self._dispatch_message, self._report_delivery)
        self._publishing: asyncio.Task | None = None
        self._ready_wait: asyncio.Task | None = None
        self._intake = set()
        self._closing = False

    async def start_delivery(self):
        await self.outbox.io(self.outbox.open)
        self._ready_wait = asyncio.create_task(self.cog.bot.wait_until_red_ready())
        self._publishing = asyncio.create_task(self._run_delivery(), name="nhmoderation-audit-outbox")

    async def _run_delivery(self):
        try:
            await self._ready_wait
            await self.publisher.run()
        finally:
            if self._intake:
                await asyncio.wait(self._intake.copy())
            await self.outbox.io(self.outbox.close)

    async def stop_delivery(self):
        self._closing = True
        if self._ready_wait is not None and not self._ready_wait.done():
            self._ready_wait.cancel()
        self.publisher.stop()
        if self._publishing is not None:
            # A request already handed to discord.py can settle after cog unload.
            # A replacement publisher shares its route reservation.
            await asyncio.wait({self._publishing}, timeout=2)

    async def _report_delivery(self, guild_id, detail):
        await self.cog.report_operational_error(guild_id=guild_id, action="deliver audit posts", error=RuntimeError(detail))

    async def _dispatch_message(self, guild_id, channel_id, nonce):
        await for_bot(self.cog.bot).run_scoped(
            Priority.AUDIT, ("messages", channel_id), self._publish_message, guild_id, channel_id, nonce
        )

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
        def permits_sources(data):
            for source_id, public_at_intake in data["sources"]:
                source = guild.get_channel_or_thread(source_id)
                if source is not None and _ignored_source(config, source):
                    return False
                if not data["private"] and not (public_at_intake and _source_is_public(guild, source)):
                    return False
            return True

        audience_matches = channel is not None and channel_is_private(guild, channel) == payload["private"]
        if enabled and audience_matches and permits_sources(payload):
            for record in payload["events"]:
                event = config["audit_events"].get(record["kind"], {})
                details = record["details"]
                if (event == details["settings"] and event.get("enabled") and event.get("channel") == channel_id
                        and record["subject"] not in config["audit_ignored_users"]
                        and details.get("actor") not in config["audit_ignored_moderators"]
                        and not (details["bot"] and not event.get("bots", False))
                        and not set(details["source_ids"]).intersection(config["audit_ignored_channels"])):
                    eligible.add(record["id"])
        if len(eligible) != len(payload["events"]):
            await self.outbox.io(self.outbox.restrict, nonce, eligible)
            log.warning("Skipped restricted audit content in guild %s for destination %s", guild_id, channel_id)
            if not eligible:
                return
        permissions = channel.permissions_for(guild.me) if guild.me is not None else None
        if not permissions or not permissions.view_channel or not permissions.send_messages or (
            payload["presentation"][0] and not permissions.embed_links
        ):
            raise PermissionError("The audit destination is unavailable")

        async def send(part):
            live = guild.get_channel(channel_id)
            if live is None or channel_is_private(guild, live) != part.payload["private"]:
                raise PermissionError("Audit destination visibility changed")
            if not permits_sources(part.payload):
                raise PermissionError("The audit source visibility changed")
            permissions = live.permissions_for(guild.me) if guild.me is not None else None
            embeds, color, _emoji = part.payload["presentation"]
            if not permissions or not permissions.view_channel or not permissions.send_messages or (
                embeds and not permissions.embed_links
            ):
                raise PermissionError("The audit destination is unavailable")
            description = render_descriptions(part.payload["events"])
            options = {"allowed_mentions": discord.AllowedMentions.none(), "nonce": part.nonce}
            if embeds:
                return await live.send(embed=discord.Embed(description=description, color=color), **options)
            return await live.send(description, **options)

        await self.outbox.deliver(nonce, send)

    async def deliver_roles(self) -> None:
        await self.cog.bot.wait_until_red_ready()
        await self.role_delivery.run()

    async def _report_role_failure(self, guild_id: int, failure: str) -> None:
        await self.cog.report_operational_error(
            guild_id=guild_id, action="send member roles audit", error=RuntimeError(failure),
        )

    async def _send_role_batch(self, batch) -> None:
        guild = self.cog.bot.get_guild(batch["guild_id"])
        if guild is None or getattr(guild, "unavailable", False):
            raise ConnectionError("The audit guild is temporarily unavailable")
        settings = await self.event(guild, "user_change")
        if settings is None or settings[1].get("channel") != batch["channel_id"]:
            await self._report_role_failure(guild.id, "The configured member audit destination changed")
            return
        destination = await self.destination(guild, "user_change", settings[1], pending_role=True)
        if destination is None:
            return
        actor_id = batch["actor_id"]
        fields = []
        if actor_id is not None:
            fields.append((text("audit.resource.actor"), f"<@{actor_id}> ({actor_id})"))
        if batch["reason"]:
            fields.append((text("audit.resource.reason"), batch["reason"]))
        fields.extend(json.loads(batch["context"]))
        member_id = batch["member_id"]
        lines = [f"<@{member_id}> ({member_id})"]
        for action, roles in groupby(json.loads(batch["changes"]), key=lambda item: item[0]):
            lines.append(text(f"audit.member.roles_{action}", roles=", ".join(f"<@&{role_id}>" for _, role_id in roles)))
        try:
            await destination.send(text("audit.member.updated"), "\n".join(lines), fields,
                                   author=guild.get_member(member_id), nonce=batch["nonce"])
        except discord.Forbidden as error:
            raise PermissionError("The bot cannot send to the audit destination") from error

    def forget_guild(self, guild_id: int) -> None:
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
        }.get(entry.action)
        if event is not None and await self.event(entry.guild, event) is not None:
            self._recent[entry.guild.id].appendleft(entry)

    async def event(self, guild, name: str) -> tuple[dict, dict] | None:
        config = await self.cog.config.guild(guild).all()
        event = config["audit_events"].get(name, {})
        if not event.get("enabled") or await self.cog.bot.cog_disabled_in_guild(self.cog, guild):
            return None
        return config, event

    async def destination(self, guild, name: str, event: dict, *sources, pending_role: bool = False) -> Destination | None:
        channel_id = event.get("channel")
        channel = guild.get_channel(channel_id) if channel_id is not None else None
        action = f"route {name} audit"
        private = channel is not None and channel_is_private(guild, channel)
        if channel is None or (name == "message_edit" and not private):
            if name == "message_edit":
                log.warning("Skipped message edit audit in guild %s: private destination %s is unavailable",
                            guild.id, channel_id)
            else:
                await self._report_audit_error(
                    guild, action, "Audit destination is unavailable", channel_id=channel_id,
                )
            return None
        permissions = channel.permissions_for(guild.me) if guild.me is not None else None
        if permissions is None or not permissions.view_channel or not permissions.send_messages:
            if pending_role:
                raise PermissionError("The bot cannot send to the audit destination")
            return None
        await self._recover_audit_error(guild, action)
        return Destination(channel, permissions, event, private, self, guild, name, tuple(s for s in sources if s is not None))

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
            await self._collect_message(destination, before.channel, _edit_description(destination, before, after),
                                        before.author, None, received_at=received_at)

    async def _collect_message(self, destination, source, description, author, actor_id, *, received_at):
        source_ids = [value for value in (source.id, getattr(source, "category_id", None),
                      getattr(source, "parent_id", None), getattr(getattr(source, "parent", None), "category_id", None))
                      if value is not None]
        event = destination.event
        record = AuditEvent(destination.guild.id, destination.channel.id, author.id if author is not None else None,
                            destination.name, received_at, ((source.id, _source_is_public(destination.guild, source)),),
                            destination.private, (destination.embeds, event.get("color"), event.get("emoji") or ""),
                            {"description": description, "bot": bool(author and author.bot), "settings": event,
                             "actor": actor_id, "source_ids": source_ids})
        await self.outbox.io(self.outbox.collect, record)
        self.publisher.wake()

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
        entry = await self.deletion_entry(guild, destination, message) if message is not None else None
        if _ignored_moderator(config, entry):
            return
        await _send_deletion(destination, source, payload.message_id, message, entry, received_at=received_at)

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
        await destination.send(
            text("audit.bulk.title"), text("audit.bulk.description"),
            [(text("audit.message_edit.channel"), source.mention),
             (text("audit.bulk.count"), str(len(payload.message_ids)))],
        )
        if event.get("individual"):
            for message in payload.cached_messages:
                if not await self._ignore_delete(config, event, message):
                    await _send_deletion(destination, source, message.id, message, None, received_at=received_at)

    async def deletion_entry(self, guild, destination: Destination, message) -> discord.AuditLogEntry | None:
        action = discord.AuditLogAction.message_delete

        def matches_source(entry):
            return getattr(getattr(entry.extra, "channel", None), "id", None) == message.channel.id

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
        if not (guild.me.guild_permissions.view_audit_log and destination.permissions.view_audit_log):
            return None
        since = discord.utils.utcnow() - AUDIT_RECENCY

        def matches(entry):
            return (
                entry.created_at >= since and getattr(entry.target, "id", None) == target_id
                and (matches_change is None or matches_change(entry))
            )

        matched_role = action is discord.AuditLogAction.member_role_update
        latest_recorded_id = 0
        if use_gateway:
            cached = max((entry for entry in self._recent.get(guild.id, ()) if entry.action is action and matches(entry)),
                         key=lambda entry: entry.id, default=None)
            if cached is not None:
                if not matched_role or not await self.role_delivery.has_recorded(guild.id, cached.id):
                    return cached
                latest_recorded_id = cached.id
        async def read_page():
            return [entry async for entry in guild.audit_logs(action=action, limit=AUDIT_PAGE_SIZE)]

        for entry in await for_bot(self.cog.bot).run_scoped(
            Priority.AUDIT, ("audit-log", guild.id), read_page,
        ):
            if matches(entry):
                if matched_role and (
                    entry.id <= latest_recorded_id or await self.role_delivery.has_recorded(guild.id, entry.id)
                ):
                    # The older matching entry cannot explain a fresh gateway update
                    return None
                return entry
        return None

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
        added, removed = _role_delta(before, after) if event.get("roles", True) else ((), ())
        if not (facets or added or removed):
            return
        destination = await self.destination(guild, "user_change", event)
        if destination is None:
            return
        fields = []
        if facets:
            entry = await self.audit_entry(
                guild, destination, discord.AuditLogAction.member_update, after.id,
                matches_change=lambda candidate: _diff_matches(candidate, facets),
            )
            if not _ignored_moderator(config, entry):
                fields += [(text("audit.resource.id"), str(after.id)), *_before_after(facets)]
                fields += _actor_fields(entry, scope="member" if added or removed else "resource")
        if added or removed:
            entry = await self.audit_entry(
                guild, destination, discord.AuditLogAction.member_role_update, after.id,
                use_gateway=True, matches_change=lambda candidate: _roles_match(candidate, added, removed),
            )
            if entry is not None and _ignored_moderator(config, entry):
                await self.role_delivery.remember(guild.id, entry.id)
            else:
                await self.role_delivery.enqueue(RoleChange(
                    guild_id=guild.id, member_id=after.id, channel_id=destination.channel.id, received_at=received_at,
                    entry_id=entry.id if entry else None, actor_id=entry.user_id if entry else None,
                    reason=entry.reason if entry else None, context=fields,
                    changes=[*(("removed", role.id) for role in removed), *(("added", role.id) for role in added)],
                ))
                return
        if fields:
            await destination.send(text("audit.member.updated"), after.mention, fields, author=after)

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
        entry = await self.audit_entry(role.guild, destination, getattr(discord.AuditLogAction, action_name), role.id)
        if _ignored_moderator(settings[0], entry):
            return
        fields = [(text("audit.resource.name"), role.name), (text("audit.resource.id"), str(role.id))]
        fields += _before_after(changes)
        if before is not None:
            fields.append((text("audit.resource.role_color"), str(role.color)))
        fields += _actor_fields(entry)
        await destination.send(text(f"audit.resource.{name}"), role.mention, fields)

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
            entry = await self._overwrite_entry(channel, destination, overwrites) if len(changes) == 1 else None
        else:
            entry = await self.audit_entry(
                channel.guild, destination, getattr(discord.AuditLogAction, action_name), channel.id,
            )
        if _ignored_moderator(settings[0], entry):
            return
        fields = [(text("audit.resource.id"), str(channel.id))]
        if before is not None:
            fields += _before_after(changes)
        else:
            fields += [(text("audit.resource.name"), channel.name), (text("audit.resource.type"), str(channel.type))]
        fields += _actor_fields(entry)
        await destination.send(text(f"audit.resource.{name}"), channel.mention, fields)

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
        action = "read audit invite counts"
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

    async def member_join(self, member: discord.Member) -> None:
        guild = member.guild
        self._consume_ban(guild.id, member.id)
        settings = await self.event(guild, "user_join")
        if settings is None or member.id in settings[0]["audit_ignored_users"]:
            return
        destination = await self.destination(guild, "user_join", settings[1])
        if destination is None:
            return
        invite = await self._join_invite(guild)
        fields = _member_snapshot(member)
        if invite is not None and destination.embeds and destination.private:
            fields.append((text("audit.invite.code"), _invite_value(invite)))
        await destination.send(text("audit.member.joined"), member.mention, fields, author=member)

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
        entry = await self.audit_entry(guild, destination, discord.AuditLogAction.kick, member.id)
        if self._consume_ban(*key) or _ignored_moderator(settings[0], entry):
            return
        await destination.send(text("audit.member.left"), member.mention,
                               _member_snapshot(member) + _actor_fields(entry), author=member)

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
        if action == "deleted":
            entry = await self.audit_entry(guild, destination, discord.AuditLogAction.invite_delete, invite.code)
            if _ignored_moderator(settings[0], entry):
                return
            fields += _actor_fields(entry)
            if not entry:
                fields.append((text("audit.resource.actor"), text("audit.configuration.unset")))
        elif invite.inviter is not None and invite.inviter.id in settings[0]["audit_ignored_moderators"]:
            return
        if destination.private:
            fields.insert(0, (text("audit.invite.code"), invite.code))
        await destination.send(text(f"audit.{name}.title"), invite.code if destination.private else channel_label, fields)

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
            entry = await self.audit_entry(
                guild, destination, discord.AuditLogAction.member_update, member.id,
                matches_change=lambda candidate: _diff_matches(candidate, moderated_changes),
            ) if moderated_changes else None
            if not _ignored_moderator(config, entry):
                await destination.send(text("audit.voice.title"), member.mention,
                                       _before_after(changes) + _actor_fields(entry), author=member)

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
        entry = await self.audit_entry(thread.guild, destination, getattr(discord.AuditLogAction, action_name), thread.id)
        if _ignored_moderator(settings[0], entry):
            return
        fields = [(text("audit.resource.id"), str(thread.id)),
                  (text("audit.resource.type"), str(thread.type))]
        if before is None:
            owner = text("audit.configuration.unset") if thread.owner_id is None else f"<@{thread.owner_id}> ({thread.owner_id})"
            fields.append((text("audit.thread.owner"), owner))
        else:
            fields += _before_after(changes)
        await destination.send(text(f"audit.resource.{name}"), thread.mention, fields + _actor_fields(entry))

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
        entry = await self.audit_entry(guild, destination, discord.AuditLogAction.thread_delete, payload.thread_id)
        if _ignored_moderator(settings[0], entry):
            return
        fields = [(text("audit.resource.id"), str(payload.thread_id)),
                  (text("audit.resource.type"), str(payload.thread_type)),
                  (text("audit.thread.parent"), f"<#{payload.parent_id}>")]
        await destination.send(text("audit.resource.thread_delete"), f"<#{payload.thread_id}>", fields + _actor_fields(entry))

    async def guild_update(self, before: discord.Guild, after: discord.Guild) -> None:
        changes = _resource_changes(before, after, GUILD_FIELDS)
        if not changes or (settings := await self.event(after, "guild_change")) is None:
            return
        destination = await self.destination(after, "guild_change", settings[1])
        if destination is None:
            return
        entry = await self.audit_entry(after, destination, discord.AuditLogAction.guild_update, after.id)
        if _ignored_moderator(settings[0], entry):
            return
        await destination.send(text("audit.guild.title"), after.name, _before_after(changes) + _actor_fields(entry))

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
        entry = await self.audit_entry(
            guild, destination, audit_action, expression.id,
            matches_change=(lambda candidate: _diff_matches(candidate, changes)) if changes else None,
        )
        if _ignored_moderator(settings[0], entry):
            return
        fields += _actor_fields(entry)
        await destination.send(
            text(f"audit.expression.{family}_{action}"), expression.name, fields,
            image_url=expression.url if family == "sticker" else None,
        )

    async def command(self, ctx) -> None:
        if ctx.guild is None or ctx.command is None:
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
            ], author=ctx.author)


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


def _role_delta(before, after):
    old = {role.id for role in before.roles}
    new = {role.id for role in after.roles}
    return (
        tuple(role for role in after.roles if role.id not in old),
        tuple(role for role in before.roles if role.id not in new),
    )


def _roles_match(entry, added, removed) -> bool:
    return (
        {role.id for role in getattr(entry.after, "roles", ())} == {role.id for role in added}
        and {role.id for role in getattr(entry.before, "roles", ())} == {role.id for role in removed}
    )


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


async def _send_deletion(destination: Destination, source, message_id: int, message, entry, *, received_at) -> None:
    limit = EMBED_DESCRIPTION_LIMIT if destination.embeds else MESSAGE_LIMIT
    if message is None:
        description = text("audit.message_delete.uncached", channel=source.mention, id=message_id)
        await destination.audit._collect_message(destination, source, destination.with_emoji(description),
                                                 None, None, received_at=received_at)
        return
    header = text("audit.message_delete.heading", user=message.author.mention,
                  id=message.author.id, channel=source.mention)
    if entry is not None and entry.user_id is not None:
        header += text("audit.message_delete.actor", user=f"<@{entry.user_id}>")
    header = destination.with_emoji(header)
    content = message.content or text("audit.message_delete.empty")
    attachments = ""
    if message.attachments:
        names = ", ".join(discord.utils.escape_markdown(item.filename) for item in message.attachments)
        attachments = "\n" + text("audit.message_delete.files", names=_bounded(names, 1024))
    description = header + "\n" + _bounded(content, limit - len(header) - len(attachments) - 1) + attachments
    await destination.audit._collect_message(destination, source, description, message.author,
                                             entry.user_id if entry is not None else None, received_at=received_at)


def _edit_comparison(before: str, after: str, limit: int) -> str:
    previous = before or text("audit.message_edit.empty")
    current = after or text("audit.message_edit.empty")
    template = "audit.message_edit.comparison"
    available = limit - len(text(template, before="", after=""))
    # Share space between long versions and let either use the other's spare room
    previous_limit = max(available // 2, available - len(current))
    previous = _bounded(previous, previous_limit)
    return text(template, before=previous, after=_bounded(current, available - len(previous)))


def _edit_description(destination: Destination, before, after) -> str:
    header = text("audit.message_edit.heading", url=after.jump_url, user=before.author.mention,
                  id=before.author.id, channel=before.channel.mention)
    if before.reference is not None and isinstance(before.reference.resolved, discord.Message):
        header += text("audit.message_edit.reply_context", url=before.reference.resolved.jump_url)
    header = destination.with_emoji(header)
    limit = EMBED_DESCRIPTION_LIMIT if destination.embeds else MESSAGE_LIMIT
    comparison = _edit_comparison(before.content, after.content, limit - len(header) - 1)
    return header + "\n" + comparison


def _bounded(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit - 1] + "…"
