from __future__ import annotations

import asyncio
import json
import logging
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from itertools import groupby
from pathlib import Path
from time import time

import discord

from NHCogs.messages import message as text

from ..command_overview import channel_is_private
from .role_audit_delivery import RoleAuditDelivery, RoleChange

log = logging.getLogger("red.NHModeration.audit")
MESSAGE_LIMIT = 2000
EMBED_DESCRIPTION_LIMIT = 4096
AUDIT_RECENCY = timedelta(seconds=30)
AUDIT_PAGE_SIZE = 5
RECENT_EVENTS_LIMIT = 256
INVITE_REFRESH_SECONDS = 300
MEMBER_LOCK_STRIPES = 64
EVENT_NAMES = ("message_edit", "message_delete", "user_change", "role_create", "role_change", "role_delete",
               "channel_create", "channel_change", "channel_delete", "user_join", "user_left",
               "invite_created", "invite_deleted", "emoji_change", "stickers_change", "voice_change",
               "thread_create", "thread_change", "thread_delete", "guild_change", "commands_used")
BOT_EVENTS = {"message_edit", "message_delete", "user_change", "voice_change"}
DEFAULT_COMMAND_LEVELS = ("MOD", "ADMIN", "BOT_OWNER", "GUILD_OWNER")
MEMBER_OPTIONS = {
    "nickname": ("nick", "Nickname", True),
    "flags": ("flags", "Flags", True),
    "timeout": ("timed_out_until", "Timeout expiration", True),
    "pending": ("pending", "Awaiting screening", False),
    "avatar": ("guild_avatar", "Server avatar", False),
    "boost": ("premium_since", "Boosting since", True),
    "roles": (None, "Roles", True),
}
DELETE_OPTIONS = {
    "cached_only": ("Only cached messages", True),
    "bulk": ("Bulk deletion summaries", False),
    "individual": ("Individual bulk records", False),
    "ignore_commands": ("Ignore recognized commands", False),
}


@dataclass(frozen=True)
class Destination:
    channel: discord.TextChannel
    permissions: discord.Permissions
    event: dict

    @property
    def embeds(self) -> bool:
        return self.event.get("embeds", True) and self.permissions.embed_links

    def title(self, title: str) -> str:
        emoji = self.event.get("emoji")
        return f"{emoji} {title}" if emoji else title

    async def send(self, title: str, description: str, fields: list[tuple[str, str]], *,
                   author: discord.abc.User | None = None, image_url: str | None = None,
                   nonce: str | None = None) -> None:
        mentions = discord.AllowedMentions.none()
        options = {"nonce": nonce} if nonce is not None else {}
        title = self.title(title)
        if self.embeds:
            embed = discord.Embed(
                description=_bounded(description, EMBED_DESCRIPTION_LIMIT),
                color=self.event.get("color") or None,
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
            await self.channel.send(embed=embed, allowed_mentions=mentions, **options)
        else:
            rendered = "\n".join((f"**{title}**", description, *(f"{name}: {value}" for name, value in fields)))
            await self.channel.send(_bounded(rendered, MESSAGE_LIMIT), allowed_mentions=mentions, **options)


class AuditLog:
    def __init__(self, cog, database_path: Path) -> None:
        self.cog = cog
        self._recent = defaultdict(lambda: deque(maxlen=RECENT_EVENTS_LIMIT))
        self._bans = defaultdict(lambda: deque(maxlen=RECENT_EVENTS_LIMIT))
        self._invites: dict[int, dict[str, int | None]] = {}
        self._invite_locks = defaultdict(asyncio.Lock)
        self._member_locks = tuple(asyncio.Lock() for _ in range(MEMBER_LOCK_STRIPES))
        self.role_delivery = RoleAuditDelivery(database_path, self._send_role_batch, self._report_role_failure)

    async def deliver_roles(self) -> None:
        await self.cog.bot.wait_until_red_ready()
        await self.role_delivery.run()

    async def _report_role_failure(self, guild_id: int, failure: str) -> None:
        await self.cog.report_operational_error(
            guild_id=guild_id, action="send member roles audit", error=RuntimeError(failure),
        )

    async def _send_role_batch(self, batch) -> None:
        guild = self.cog.bot.get_guild(batch["guild_id"])
        if guild is None:
            return
        settings = await self.event(guild, "user_change")
        if settings is None or settings[1].get("channel") != batch["channel_id"]:
            await self._report_role_failure(guild.id, "The configured member audit destination changed")
            return
        destination = await self.destination(guild, "user_change", settings[1])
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
        await destination.send(text("audit.member.updated"), "\n".join(lines), fields,
                               author=guild.get_member(member_id), nonce=batch["nonce"])

    def forget_guild(self, guild_id: int) -> None:
        self._recent.pop(guild_id, None)
        self._bans.pop(guild_id, None)
        self._invites.pop(guild_id, None)
        self._invite_locks.pop(guild_id, None)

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
                try:
                    async with self._invite_locks[guild_id]:
                        self._invites[guild_id] = _invite_counts(await guild.invites())
                except discord.HTTPException as error:
                    await self.cog.report_operational_error(
                        guild_id=guild_id, action="refresh audit invite counts", error=error,
                    )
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

    async def configured_destination(self, guild, name: str) -> Destination | None:
        settings = await self.event(guild, name)
        return await self.destination(guild, name, settings[1]) if settings else None

    async def destination(self, guild, name: str, event: dict) -> Destination | None:
        channel_id = event.get("channel")
        channel = guild.get_channel(channel_id) if channel_id is not None else None
        if channel is None or not channel_is_private(guild, channel):
            if name == "message_edit":
                log.warning("Skipped message edit audit in guild %s: private destination %s is unavailable",
                            guild.id, channel_id)
            else:
                await self.cog.report_operational_error(
                    guild_id=guild.id, action=f"route {name} audit",
                    error=RuntimeError("Private audit destination is unavailable"),
                    channel_id=channel_id,
                )
            return None
        permissions = channel.permissions_for(guild.me) if guild.me is not None else None
        if permissions is None or not permissions.view_channel or not permissions.send_messages:
            return None
        return Destination(channel, permissions, event)

    async def message_edit(self, before: discord.Message, after: discord.Message) -> None:
        guild = before.guild
        if guild is None or before.content == after.content:
            return
        settings = await self.event(guild, "message_edit")
        if settings is None:
            return
        config, event = settings
        if _ignored_source(config, before.channel) or _ignored_author(config, event, before.author):
            return
        destination = await self.destination(guild, "message_edit", event)
        if destination is not None:
            await _send_edit(destination, before, after)

    async def _ignore_delete(self, config: dict, event: dict, message: discord.Message) -> bool:
        if _ignored_author(config, event, message.author):
            return True
        return event.get("ignore_commands", False) and (
            await self.cog.bot.get_context(message)
        ).valid

    async def message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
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
        destination = await self.destination(guild, "message_delete", event)
        if destination is None:
            return
        entry = await self.deletion_entry(guild, destination, message) if message is not None else None
        if entry is not None and entry.user_id in config["audit_ignored_moderators"]:
            return
        await _send_deletion(destination, source, payload.message_id, message, entry)

    async def bulk_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        guild = self.cog.bot.get_guild(payload.guild_id) if payload.guild_id is not None else None
        if guild is None or (settings := await self.event(guild, "message_delete")) is None:
            return
        config, event = settings
        if not event.get("bulk"):
            return
        source = guild.get_channel_or_thread(payload.channel_id)
        if source is None or _ignored_source(config, source):
            return
        destination = await self.destination(guild, "message_delete", event)
        if destination is None:
            return
        await destination.send(
            text("audit.bulk.title"), text("audit.bulk.description"),
            [(text("audit.message_edit.channel"), source.mention),
             (text("audit.bulk.count"), str(len(payload.message_ids)))],
        )
        if event.get("individual"):
            for message in payload.cached_messages:
                if not await self._ignore_delete(config, event, message):
                    await _send_deletion(destination, source, message.id, message, None)

    async def deletion_entry(self, guild, destination: Destination, message) -> discord.AuditLogEntry | None:
        return await self.audit_entry(
            guild, destination, discord.AuditLogAction.message_delete, message.author.id, use_gateway=True,
        )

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

        if use_gateway:
            for entry in self._recent.get(guild.id, ()):
                if entry.action is action and matches(entry):
                    return entry
        async for entry in guild.audit_logs(action=action, limit=AUDIT_PAGE_SIZE):
            if matches(entry):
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
            fields += [(text("audit.resource.id"), str(after.id)), *_before_after(facets)]
            entry = await self.audit_entry(guild, destination, discord.AuditLogAction.member_update, after.id)
            fields += _actor_fields(entry)
        if added or removed:
            entry = await self.audit_entry(
                guild, destination, discord.AuditLogAction.member_role_update, after.id,
                use_gateway=True, matches_change=lambda candidate: _roles_match(candidate, added, removed),
            )
            await self.role_delivery.enqueue(RoleChange(
                guild_id=guild.id, member_id=after.id, channel_id=destination.channel.id, received_at=received_at,
                entry_id=entry.id if entry else None, actor_id=entry.user_id if entry else None,
                reason=entry.reason if entry else None, context=fields,
                changes=[*(("removed", role.id) for role in removed), *(("added", role.id) for role in added)],
            ))
        else:
            await destination.send(text("audit.member.updated"), after.mention, fields, author=after)

    async def role(self, action: str, role: discord.Role, before: discord.Role | None = None) -> None:
        name = f"role_{action}"
        changes = _resource_changes(before, role, ROLE_FIELDS)
        if before is not None and not changes:
            return
        destination = await self.configured_destination(role.guild, name)
        if destination is None:
            return
        action_name = "role_update" if action == "change" else name
        entry = await self.audit_entry(role.guild, destination, getattr(discord.AuditLogAction, action_name), role.id)
        fields = [(text("audit.resource.name"), role.name), (text("audit.resource.id"), str(role.id))]
        fields += _before_after(changes)
        if before is not None:
            fields.append((text("audit.resource.role_color"), str(role.color)))
        fields += _actor_fields(entry)
        await destination.send(text(f"audit.resource.{name}"), role.mention, fields)

    async def channel(self, action: str, channel: discord.abc.GuildChannel, before=None) -> None:
        name = f"channel_{action}"
        changes = _resource_changes(before, channel, CHANNEL_FIELDS)
        if before is not None and not changes:
            return
        settings = await self.event(channel.guild, name)
        if settings is None or _ignored_source(settings[0], channel):
            return
        destination = await self.destination(channel.guild, name, settings[1])
        if destination is None:
            return
        action_name = "channel_update" if action == "change" else name
        entry = await self.audit_entry(channel.guild, destination, getattr(discord.AuditLogAction, action_name), channel.id)
        fields = [(text("audit.resource.id"), str(channel.id))]
        if before is not None:
            fields += _before_after(changes)
        else:
            fields += [(text("audit.resource.name"), channel.name), (text("audit.resource.type"), str(channel.type))]
        fields += _actor_fields(entry)
        await destination.send(text(f"audit.resource.{name}"), channel.mention, fields)

    async def _join_invite(self, guild, destination: Destination):
        if not guild.me.guild_permissions.manage_guild:
            return None
        async with self._invite_locks[guild.id]:
            vanity = None
            if "VANITY_URL" in guild.features:
                try:
                    vanity = await guild.vanity_invite()
                except discord.Forbidden:
                    pass
            previous = self._invites.get(guild.id, {})
            current = await guild.invites()
            changed = [invite for invite in current if invite.code in previous and (
                invite.uses is not None and previous[invite.code] is not None
                and invite.uses > previous[invite.code]
            )]
            self._invites[guild.id] = _invite_counts(await guild.invites())
        if len(changed) == 1:
            return changed[0]
        if vanity is not None and not changed:
            return vanity
        if not changed and guild.me.guild_permissions.view_audit_log and destination.permissions.view_audit_log:
            # A recently created single-use invite may already be gone from the regular list
            since = discord.utils.utcnow() - AUDIT_RECENCY
            async for entry in guild.audit_logs(action=discord.AuditLogAction.invite_create, limit=AUDIT_PAGE_SIZE):
                invite = entry.target
                if entry.created_at >= since and getattr(invite, "max_uses", None) == 1:
                    return invite
        return None

    async def member_join(self, member: discord.Member) -> None:
        guild = member.guild
        settings = await self.event(guild, "user_join")
        if settings is None or member.id in settings[0]["audit_ignored_users"]:
            return
        destination = await self.destination(guild, "user_join", settings[1])
        if destination is None:
            return
        invite = await self._join_invite(guild, destination)
        fields = _member_snapshot(member)
        if invite is not None and destination.embeds:
            fields.append((text("audit.invite.code"), _invite_value(invite)))
        await destination.send(text("audit.member.joined"), member.mention, fields, author=member)

    async def member_ban(self, guild: discord.Guild, user: discord.User | discord.Member) -> None:
        if await self.event(guild, "user_left") is not None:
            self._bans[guild.id].appendleft((discord.utils.utcnow(), user.id))

    async def member_remove(self, member: discord.Member) -> None:
        guild = member.guild
        settings = await self.event(guild, "user_left")
        if settings is None or member.id in settings[0]["audit_ignored_users"]:
            return
        since = discord.utils.utcnow() - AUDIT_RECENCY
        bans = self._bans.get(guild.id, ())
        if matched := next((ban for ban in bans if ban[0] >= since and ban[1] == member.id), None):
            bans.remove(matched)
            return
        destination = await self.destination(guild, "user_left", settings[1])
        if destination is None:
            return
        entry = await self.audit_entry(guild, destination, discord.AuditLogAction.kick, member.id)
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
        destination = await self.configured_destination(guild, name)
        if destination is None:
            return
        source = invite.channel
        fields = [(text("audit.invite.code"), invite.code),
                  (text("audit.message_edit.channel"), source.mention if source else text("audit.configuration.unset")),
                  (text("audit.invite.inviter"), f"<@{invite.inviter.id}> ({invite.inviter.id})" if invite.inviter else text("audit.configuration.unset"))]
        if action == "deleted":
            entry = await self.audit_entry(guild, destination, discord.AuditLogAction.invite_delete, invite.code)
            fields += _actor_fields(entry)
            if not entry:
                fields.append((text("audit.resource.actor"), text("audit.configuration.unset")))
        await destination.send(text(f"audit.{name}.title"), invite.code, fields)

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
        destination = await self.destination(guild, "voice_change", event)
        if destination is not None:
            entry = await self.audit_entry(guild, destination, discord.AuditLogAction.member_update, member.id)
            await destination.send(text("audit.voice.title"), member.mention,
                                   _before_after(changes) + _actor_fields(entry), author=member)

    async def thread(self, action: str, thread: discord.Thread, before: discord.Thread | None = None) -> None:
        name = f"thread_{action}"
        changes = _resource_changes(before, thread, THREAD_FIELDS)
        if before is not None and not changes:
            return
        settings = await self.event(thread.guild, name)
        if settings is None or thread.parent_id in settings[0]["audit_ignored_channels"]:
            return
        destination = await self.destination(thread.guild, name, settings[1])
        if destination is None:
            return
        action_name = "thread_update" if action == "change" else name
        entry = await self.audit_entry(thread.guild, destination, getattr(discord.AuditLogAction, action_name), thread.id)
        fields = [(text("audit.resource.id"), str(thread.id)),
                  (text("audit.resource.type"), str(thread.type))]
        if before is None:
            fields.append((text("audit.thread.owner"), f"<@{thread.owner_id}> ({thread.owner_id})"))
        else:
            fields += _before_after(changes)
        await destination.send(text(f"audit.resource.{name}"), thread.mention, fields + _actor_fields(entry))

    async def thread_delete(self, payload: discord.RawThreadDeleteEvent) -> None:
        guild = self.cog.bot.get_guild(payload.guild_id)
        if guild is None or (settings := await self.event(guild, "thread_delete")) is None:
            return
        if payload.parent_id in settings[0]["audit_ignored_channels"]:
            return
        destination = await self.destination(guild, "thread_delete", settings[1])
        if destination is None:
            return
        entry = await self.audit_entry(guild, destination, discord.AuditLogAction.thread_delete, payload.thread_id)
        fields = [(text("audit.resource.id"), str(payload.thread_id)),
                  (text("audit.resource.type"), str(payload.thread_type)),
                  (text("audit.thread.parent"), f"<#{payload.parent_id}>")]
        await destination.send(text("audit.resource.thread_delete"), f"<#{payload.thread_id}>", fields + _actor_fields(entry))

    async def guild_update(self, before: discord.Guild, after: discord.Guild) -> None:
        changes = _resource_changes(before, after, GUILD_FIELDS)
        if not changes or (destination := await self.configured_destination(after, "guild_change")) is None:
            return
        entry = await self.audit_entry(after, destination, discord.AuditLogAction.guild_update, after.id)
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
        if action != "restrictions":
            audit_action = getattr(discord.AuditLogAction, f"{family}_{action}")
            entry = await self.audit_entry(guild, destination, audit_action, expression.id)
            if entry is not None and entry.user_id in settings[0]["audit_ignored_moderators"]:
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
        destination = await self.destination(ctx.guild, "commands_used", event)
        if destination is not None:
            await destination.send(text("audit.command.title"), ctx.message.content, [
                (text("audit.message_edit.channel"), ctx.channel.mention),
                (text("audit.command.required"), level),
                (text("audit.command.effective"), await _effective_privilege(self.cog.bot, ctx)),
            ], author=ctx.author)


ROLE_FIELDS = {
    "name": "Name", "colour": "Color", "hoist": "Shown separately", "mentionable": "Mentionable",
    "permissions": "Permissions", "display_icon": "Icon",
}
CHANNEL_FIELDS = {
    "name": "Name", "topic": "Topic", "category_id": "Category ID", "slowmode_delay": "Slowmode in seconds",
    "nsfw": "Age restricted", "bitrate": "Bitrate", "user_limit": "User limit", "overwrites": "Permissions",
}
VOICE_FIELDS = {"channel": "Voice channel", "mute": "Server mute", "deaf": "Server deafened"}
THREAD_FIELDS = {"name": "Name", "archived": "Archived", "locked": "Locked",
                 "auto_archive_duration": "Auto-archive in minutes"}
GUILD_FIELDS = {"name": "Name", "verification_level": "Verification level"}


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
        if item.name != previous.name:
            labels = {"name": "Name", "emoji": "Tags"} if family == "sticker" else {"name": "Name"}
            return item, "update", _resource_changes(previous, item, labels)
        if family == "emoji" and previous.roles != item.roles:
            return item, "restrictions", _resource_changes(previous, item, {"roles": "Roles"})
    return None


def _show(value) -> str:
    if value is None:
        return text("audit.configuration.unset")
    if isinstance(value, bool):
        return text("audit.configuration.on") if value else text("audit.configuration.off")
    if isinstance(value, discord.Permissions):
        return ", ".join(name.replace("_", " ") for name, enabled in value if enabled)
    if isinstance(value, discord.abc.GuildChannel):
        return value.mention
    return str(value)


def _resource_changes(before, after, attributes) -> list[tuple[str, str, str]]:
    changes = []
    if before is not None:
        for attribute, label in attributes.items():
            old, new = getattr(before, attribute, None), getattr(after, attribute, None)
            if old != new:
                changes.append((label, _show(old), _show(new)))
    return changes


def _member_facets(before, after, event) -> list[tuple[str, str, str]]:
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
        (text(f"audit.resource.{side}"), "\n".join(f"{label}: {values[index]}" for label, *values in changes))
        for index, side in enumerate(("before", "after"))
    ]


def _actor_fields(entry) -> list[tuple[str, str]]:
    if entry is None:
        return []
    fields = []
    if entry.user_id is not None:
        fields.append((text("audit.resource.actor"), f"<@{entry.user_id}> ({entry.user_id})"))
    if entry.reason:
        fields.append((text("audit.resource.reason"), entry.reason))
    return fields


def _ignored_source(config: dict, channel) -> bool:
    ignored = config["audit_ignored_channels"]
    return channel.id in ignored or getattr(channel, "parent_id", None) in ignored


def _ignored_author(config: dict, event: dict, author, *, default_bots: bool = False) -> bool:
    return author.id in config["audit_ignored_users"] or (author.bot and not event.get("bots", default_bots))


async def _send_deletion(destination: Destination, source, message_id: int, message, entry) -> None:
    description = message.content if message is not None else text("audit.message_delete.empty")
    fields = [
        (text("audit.message_edit.channel"), source.mention),
        (text("audit.message_edit.message_id"), str(message_id)),
    ]
    if message is not None:
        fields.append((text("audit.message_edit.author"), f"{message.author.mention} ({message.author.id})"))
        if message.attachments:
            names = "\n".join(discord.utils.escape_markdown(item.filename) for item in message.attachments)
            fields.append((text("audit.message_delete.attachments"), names))
    if entry is not None and entry.user_id is not None:
        fields.append((text("audit.message_delete.moderator"), f"<@{entry.user_id}> ({entry.user_id})"))
    await destination.send(
        text("audit.message_delete.title"), description,
        fields, author=message.author if message is not None else None,
    )


async def _send_edit(destination: Destination, before, after) -> None:
    title = destination.title(text("audit.message_edit.title"))
    link = text("audit.message_edit.link", url=after.jump_url)
    author = f"{before.author.mention} ({before.author.id})"
    previous = before.content or text("audit.message_edit.empty")
    mentions = discord.AllowedMentions.none()
    if destination.embeds:
        embed = discord.Embed(
            description=_bounded(previous, EMBED_DESCRIPTION_LIMIT),
            color=destination.event.get("color") or None,
        )
        embed.set_author(
            name=text("audit.message_edit.author_line", title=title, name=before.author.display_name, id=before.author.id),
            icon_url=before.author.display_avatar.url,
        )
        embed.add_field(name=text("audit.message_edit.source"), value=link, inline=False)
        embed.add_field(name=text("audit.message_edit.channel"), value=before.channel.mention)
        if before.reference is not None and isinstance(before.reference.resolved, discord.Message):
            reply = before.reference.resolved
            embed.add_field(
                name=text("audit.message_edit.reply"),
                value=text("audit.message_edit.reply_link", name=discord.utils.escape_markdown(reply.author.display_name), url=reply.jump_url),
            )
        embed.add_field(name=text("audit.message_edit.author"), value=author)
        embed.add_field(name=text("audit.message_edit.message_id"), value=str(after.id))
        await destination.channel.send(embed=embed, allowed_mentions=mentions)
    else:
        context = text(
            "audit.message_edit.context",
            name=discord.utils.escape_markdown(before.author.display_name),
            user=before.author.id,
            channel=before.channel.mention,
            link=link,
        )
        heading = f"**{title}**\n{context}\n\n"
        await destination.channel.send(
            heading + _bounded(previous, MESSAGE_LIMIT - len(heading)),
            allowed_mentions=mentions,
        )


def _bounded(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit - 1] + "…"
