from __future__ import annotations

import asyncio
import logging
import re
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from typing import Any, Literal
from urllib.parse import urlsplit

import discord
from redbot.core import Config, commands, modlog
from redbot.core.bot import Red
from redbot.core.data_manager import cog_data_path
from redbot.core.utils.chat_formatting import pagify

from NHCogs.command_reply import send_private_reply, send_reply
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as catalog_text
from NHCogs.messages import message_doc

from ..account_snapshot import account_snapshot
from ..command_feedback import respond_to_command_error, send_command_feedback
from ..command_overview import (
    MAX_FIELD_VALUE_LENGTH,
    channel_is_private,
    overview_embeds,
    public_usage,
    send_group_overview,
)
from ..gateway_capabilities import available
from ..operational_errors import OperationalFailure
from ..operational_support import stored_user_id
from ..ranked_donut_chart import render_ranked_donut_chart
from ..settings_store import GallerySettings, ReactionPresetSettings, resolve_settings_store
from . import case_messages
from .audit import (
    BOT_EVENTS,
    DEFAULT_COMMAND_LEVELS,
    DELETE_OPTIONS,
    EVENT_NAMES,
    MEMBER_OPTIONS,
    AuditLog,
)
from .case_messages import text as case_text
from .case_publications import CasePublications, DeleteCaseView
from .command_inputs import parse_banchart_arguments
from .history import CASE_FILTERS, NHModerationHistory
from .history_export import write_archive
from .models import BanChartQuery, ModerationObservation
from .notices import MAX_NOTICE_LENGTH, ChannelNotices, NoticePreview, require_notice_permissions
from .reactions import (
    add_preset_reactions,
    can_seed_reactions,
    emoji_key,
    parse_reaction_order,
    reached_alert_threshold,
)
from .synchronization import (
    ModerationSynchronizer,
    SyncMode,
    audit_observation,
    modlog_observation,
    next_weekly_reconciliation,
)

log = logging.getLogger("red.NHModeration")
SQLITE_INTEGER_BITS = 63
MAX_MENTION_LENGTH = 24
CASE_COMMANDS = {"case", "read", "delcase", "reason"}
UNKNOWN_EMOJI_ERROR = 10014
AUDIT_BATCH_SIZE = 100
# The phrase filter uses this exact title to exempt the bot's configuration output
FILTER_CONFIG_EMBED_TITLE = catalog_text("nhmoderation.nhmoderation.message_filter")
MAX_FILTER_GROUP_NAME_LENGTH = 64
MAX_GALLERY_DELAY_SECONDS = 3600
GALLERY_URL = re.compile(r"https?://\S+", re.IGNORECASE)
GALLERY_EXTENSIONS = {"jpg", "jpeg", "tiff", "png", "gif", "bmp", "mp4", "mov", "webm", "avi", "mkv", "webp"}


def has_gallery_link(content: str) -> bool:
    matches = list(GALLERY_URL.finditer(content))
    if len(matches) != 1:
        return False
    match = matches[0]
    if match.start() and not content[match.start() - 1].isspace():
        return False
    # Check the whole token before urlsplit separates the query and fragment
    token = match.group()
    if token.endswith(("||", ">", ")", ",", ".", "!", ";", ":")):
        return False
    try:
        url = urlsplit(token)
        _, dot, extension = url.path.rpartition(".")
        return bool(url.hostname and dot and extension.lower() in GALLERY_EXTENSIONS)
    except ValueError:
        return False


def gallery_message_text(message: discord.Message, bot_user: discord.ClientUser | None) -> str:
    content = message.content
    if bot_user is None or message.author.id != bot_user.id:
        return content
    if not content and len(message.components) == 1 and isinstance(message.components[0], discord.TextDisplay):
        return message.components[0].content
    return content


def _case_number(token: str) -> int:
    if token.isascii() and token.isdigit() and len(token) <= MAX_MENTION_LENGTH:
        number = int(token)
        if 0 < number < 1 << SQLITE_INTEGER_BITS:
            return number
    raise commands.BadArgument(case_text("invalid_number"))


def _require_private_audit_channel(ctx: commands.Context) -> bool:
    if not channel_is_private(ctx.guild, ctx.channel):
        raise commands.UserFeedbackCheckFailure(
            catalog_text("nhmoderation.require_private_channel.run_this_command_in_a_channel_hidden")
        )
    return True


class NHModeration(commands.Cog):
    __doc__ = catalog_text("nhmoderation.help.nhmoderation")

    CONFIG_IDENTIFIER = 205192943327321000143939875896557571751

    def __init__(self, bot: Red, support) -> None:
        self.bot = bot
        self._support = support
        self._settings_store = resolve_settings_store(support, cog_data_path(raw_name="NHCogs"))
        self._legacy_config = Config.get_conf(
            self,
            identifier=self.CONFIG_IDENTIFIER,
            force_registration=True,
        )
        self._legacy_config.register_guild(
            message_filter_phrases=[],
            message_filter_groups=None,
        )
        self.config = self._settings_store.namespace(
            "NHModeration",
            guild_defaults={
                "message_filter_phrases": [],
                "message_filter_groups": None,
                "transparency_channel_id": None,
                "audit_events": {},
                "audit_ignored_channels": [],
                "audit_ignored_users": [],
                "audit_ignored_moderators": [],
            },
        )
        database_path = cog_data_path(self) / "moderation.sqlite"
        self.history = NHModerationHistory(database_path)
        self._registered_commands = self.__cog_commands__
        self.case_publications = CasePublications(self)
        self._publication_task: asyncio.Task | None = None
        self.audit = AuditLog(self, database_path)
        self._operational_errors = support.operational_errors
        self._synchronizer: ModerationSynchronizer | None = None
        self._scheduler_task: asyncio.Task[None] | None = None
        self._startup_task: asyncio.Task[None] | None = None
        self._gateway_catchup_task: asyncio.Task[None] | None = None
        self._audit_invites_task: asyncio.Task[None] | None = None
        self._sync_tasks: dict[int, asyncio.Task[Any]] = {}
        self._galleries: dict[int, GallerySettings] = {}
        self._gallery_lock = asyncio.Lock()
        self._gallery_waiters: set[asyncio.Task] = set()
        self.notices = ChannelNotices(self.bot, self.config)
        self._reaction_presets: dict[int, ReactionPresetSettings] = {}
        self._reaction_lock = asyncio.Lock()
        self._reaction_permission_notices: set[int] = set()
        self._pending_reaction_checks: dict[int, bool] = {}
        self._message_filter_groups: dict[int, dict[str, dict]] = {}
        self._message_filter_lock = asyncio.Lock()
        self._history_export_lock = asyncio.Lock()

    async def cog_load(self) -> None:
        await self.history.initialize()
        # Red binds prefix commands after cog_load. Keep case activation atomic at cutover.
        imported = self.history.cases_imported
        self.__cog_commands__ = self._registered_commands
        if not imported or any(self.bot.get_command(name) for name in CASE_COMMANDS):
            if imported:
                log.warning("Case commands unavailable until conflicting commands are unloaded and NHCogs reloads")
            self.__cog_commands__ = tuple(
                cmd for cmd in self.__cog_commands__ if cmd.qualified_name not in CASE_COMMANDS
            )
        await self._settings_store.initialize()
        await self.config.migrate_from_red_config(self._legacy_config)
        self._galleries = await self._settings_store.load_galleries()
        self._reaction_presets = await self._settings_store.load_reaction_presets()
        guild_configs = await self.config.all_guilds()
        self.notices.load(guild_configs)
        self._message_filter_groups = {}
        for guild_id, settings in guild_configs.items():
            groups = settings.get("message_filter_groups")
            if groups is None:
                phrases = settings.get("message_filter_phrases", [])
                groups = {"default": {"phrases": phrases, "mode": "all", "channels": []}} if phrases else {}
                await self.config.guild_from_id(int(guild_id)).set_raw(
                    "message_filter_groups", value=groups
                )
            self._message_filter_groups[int(guild_id)] = groups
        self._synchronizer = ModerationSynchronizer(
            self.history,
            bot_user_id=lambda: getattr(getattr(self.bot, "user", None), "id", 0),
            audit_fetcher=self._fetch_audit_entries,
            modlog_fetcher=self._fetch_modlog_cases,
            snapshot_fetcher=self._fetch_ban_snapshot,
        )
        self._scheduler_task = asyncio.create_task(
            self._weekly_scheduler(), name="nhmoderation-weekly-reconciliation"
        )
        self._startup_task = asyncio.create_task(
            self._startup_catchup(), name="nhmoderation-startup-catchup"
        )
        self._audit_invites_task = asyncio.create_task(
            self.audit.refresh_invites(), name="nhmoderation-audit-invites"
        )
        await self.audit.start_delivery()
        if imported:
            self._publication_task = asyncio.create_task(
                self.case_publications.run(), name="nhmoderation-case-publications"
            )

    async def cog_unload(self) -> None:
        await self.audit.stop_delivery()
        self.notices.cancel_pending()
        tasks = [
            task
            for task in (
                self._scheduler_task,
                getattr(self, "_publication_task", None),
                self._startup_task,
                self._gateway_catchup_task,
                self._audit_invites_task,
                *self._sync_tasks.values(),
                *self._gallery_waiters,
            )
            if task is not None
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._scheduler_task = None
        self._publication_task = None
        self._startup_task = None
        self._gateway_catchup_task = None
        self._audit_invites_task = None
        self._sync_tasks.clear()

    async def red_delete_data_for_user(self, *, requester: str, user_id: int) -> None:
        await self.history.delete_user_data(user_id, requester=requester)
        await self.audit.outbox.io(self.audit.outbox.forget_user, user_id)

    @commands.Cog.listener("on_message")
    async def on_audit_delivery_receipt(self, message: discord.Message) -> None:
        if self.bot.user and await self.audit.outbox.confirm_message(message, self.bot.user.id):
            self.audit.publisher.wake()

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        self.audit.forget_guild(guild.id)
        await self.audit.outbox.io(self.audit.outbox.forget_guild, guild.id)
        await self.history.delete_guild_data(guild.id)
        await self._operational_errors.delete_guild(guild.id, source="NHModeration")
        self.notices.forget_guild(guild.id)
        await self._update_gallery(guild.id, lambda _: GallerySettings())
        await self._clear_reaction_presets(guild.id)
        await self._settings_store.clear_reaction_alerts(guild.id)
        async with self._message_filter_lock:
            self._message_filter_groups.pop(guild.id, None)
            await self.config.guild(guild).clear()

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        await self.notices.clear(channel, deleted=True)
        await self._set_gallery_channel(channel.guild, channel.id, enabled=False)
        await self._update_reactions(channel.guild.id, lambda settings: replace(
            settings,
            channels=settings.channels - {channel.id},
            alert_channel=None if settings.alert_channel == channel.id else settings.alert_channel,
        ))
        self._reaction_permission_notices.discard(channel.id)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if await self._filter_message(message):
            return
        if message.guild and await self.notices.is_current_post(message):
            return
        if not await self._filter_gallery_message(message):
            await self._add_preset_reactions(message)
            if message.guild and message.channel.id in self.notices.active:
                try:
                    await self.notices.refresh(message.channel, message.id)
                except Exception as error:
                    await self.report_operational_error(guild_id=message.guild.id, action="refresh channel notice",
                                                        error=error, channel_id=message.channel.id)

    async def _filter_gallery_message(self, message: discord.Message) -> bool:
        settings = self._galleries.get(message.guild.id) if message.guild else None
        if settings is None or message.channel.id not in settings.channels:
            return False
        if (message.attachments or message.is_system() or not available(self.bot, "message_content")
                or has_gallery_link(gallery_message_text(message, self.bot.user))):
            return False
        # Discord also empties these fields when it withholds attachments
        if not (message.content or message.embeds or message.components or message.poll is not None):
            return False
        role_id = settings.role_id
        if isinstance(message.author, discord.Member) and (
            message.channel.permissions_for(message.author).manage_messages
            or (role_id and message.author.get_role(role_id))
        ):
            return False
        if delay := settings.delay:
            waiter = asyncio.create_task(asyncio.sleep(delay))
            self._gallery_waiters.add(waiter)
            try:
                await waiter
            finally:
                self._gallery_waiters.discard(waiter)
            if not self._can_delete_after_gallery_delay(message):
                return False
        await self._delete_moderated_message(message, "delete message without gallery media")
        return True

    def _can_delete_after_gallery_delay(self, message: discord.Message) -> bool:
        settings = self._galleries.get(message.guild.id)
        if not settings or message.channel.id not in settings.channels or not available(self.bot, "message_content"):
            return False
        if isinstance(message.author, discord.Member):
            channel = message.guild.get_channel(message.channel.id)
            member = message.guild.get_member(message.author.id) or message.author
            return channel is not None and not channel.permissions_for(member).manage_messages
        return True

    async def _add_preset_reactions(self, message: discord.Message) -> None:
        if message.guild is None:
            return
        settings = self._reaction_presets.get(message.guild.id)
        if not settings or not settings.enabled or message.channel.id not in settings.channels or not settings.emojis:
            return
        if message.is_system() or message.author.bot:
            return
        try:
            await add_preset_reactions(self.bot, message, settings.emojis, self._reaction_permission_notices)
        except Exception as error:
            await self.report_operational_error(
                guild_id=message.guild.id,
                action="add preset reactions",
                error=error,
                channel_id=message.channel.id,
                message_id=message.id,
            )

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        settings = self._reaction_presets.get(payload.guild_id)
        if (not settings or not settings.enabled or payload.channel_id not in settings.channels
                or not settings.alert_channel or not settings.alert_emoji
                or emoji_key(str(payload.emoji)) != emoji_key(settings.alert_emoji)
                or (payload.member and payload.member.bot)):
            return
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        # Reactions arriving during a fetch need one fresh count for this message
        if payload.message_id in self._pending_reaction_checks:
            self._pending_reaction_checks[payload.message_id] = True
            return
        try:
            while self._reaction_presets.get(guild.id) == settings:
                self._pending_reaction_checks[payload.message_id] = False
                await self._check_reaction_alert(guild, payload, settings, settings.alert_emoji)
                if not self._pending_reaction_checks[payload.message_id]:
                    break
        except discord.NotFound:
            pass
        except Exception as error:
            await self.report_operational_error(
                guild_id=guild.id, action="send reaction alert", error=error,
                channel_id=payload.channel_id, message_id=payload.message_id,
            )
        finally:
            self._pending_reaction_checks.pop(payload.message_id, None)

    async def _check_reaction_alert(
        self, guild: discord.Guild, payload: discord.RawReactionActionEvent, settings: ReactionPresetSettings, emoji: str
    ) -> None:
        channel = guild.get_channel(payload.channel_id)
        if channel is None or await self._settings_store.has_reaction_alert(guild.id, payload.message_id):
            return
        message = await for_bot(self.bot).run(Priority.REPLY, channel.fetch_message, payload.message_id)
        if not await reached_alert_threshold(self.bot, message, emoji, settings.alert_threshold):
            return
        await for_bot(self.bot).run_message(
            Priority.REPLY, settings.alert_channel, self._publish_reaction_alert,
            guild, settings, message,
        )

    async def _publish_reaction_alert(self, guild, settings, message):
        if self._reaction_presets.get(guild.id) != settings:
            return
        destination = guild.get_channel(settings.alert_channel)
        if destination is None or not channel_is_private(guild, destination):
            return
        if not await self._settings_store.claim_reaction_alert(guild.id, message.id):
            return
        try:
            await destination.send(
                catalog_text("nhmoderation.check_reaction_alert.flagged_a_message", alert_emoji=settings.alert_emoji, alert_people=settings.alert_people, jump_url=message.jump_url),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.RateLimited:
            await self._settings_store.clear_reaction_alerts(guild.id, message.id)
            raise
        except discord.HTTPException as error:
            # A rejected request can be retried. An ambiguous delivery must not produce two alerts
            if HTTPStatus.BAD_REQUEST <= error.status < HTTPStatus.INTERNAL_SERVER_ERROR:
                await self._settings_store.clear_reaction_alerts(guild.id, message.id)
            raise

    @commands.Cog.listener()
    async def on_message_edit(
        self,
        before: discord.Message,
        after: discord.Message,
    ) -> None:
        del before
        await self._filter_message(after)

    @commands.Cog.listener("on_message_edit")
    async def on_audit_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        await self.audit.message_edit(before, after)

    @commands.Cog.listener("on_raw_message_delete")
    async def on_audit_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        await self.audit.message_delete(payload)

    @commands.Cog.listener("on_raw_bulk_message_delete")
    async def on_audit_bulk_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        await self.audit.bulk_delete(payload)

    @commands.Cog.listener("on_audit_log_entry_create")
    async def on_audit_observed_entry(self, entry: discord.AuditLogEntry) -> None:
        await self.audit.observe_entry(entry)

    @commands.Cog.listener("on_member_update")
    async def on_audit_member_update(self, before: discord.Member, after: discord.Member) -> None:
        await self.audit.member_update(before, after)

    @commands.Cog.listener("on_guild_role_create")
    async def on_audit_role_create(self, role: discord.Role) -> None:
        await self.audit.role("create", role)

    @commands.Cog.listener("on_guild_role_update")
    async def on_audit_role_update(self, before: discord.Role, after: discord.Role) -> None:
        await self.audit.role("change", after, before)

    @commands.Cog.listener("on_guild_role_delete")
    async def on_audit_role_delete(self, role: discord.Role) -> None:
        await self.audit.role("delete", role)

    @commands.Cog.listener("on_guild_channel_create")
    async def on_audit_channel_create(self, channel: discord.abc.GuildChannel) -> None:
        await self.audit.channel("create", channel)

    @commands.Cog.listener("on_guild_channel_update")
    async def on_audit_channel_update(self, before: discord.abc.GuildChannel, after: discord.abc.GuildChannel) -> None:
        await self.audit.channel("change", after, before)

    @commands.Cog.listener("on_guild_channel_delete")
    async def on_audit_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        await self.audit.channel("delete", channel)

    @commands.Cog.listener("on_member_join")
    async def on_audit_member_join(self, member: discord.Member) -> None:
        await self.audit.member_join(member)

    @commands.Cog.listener("on_member_remove")
    async def on_audit_member_remove(self, member: discord.Member) -> None:
        await self.audit.member_remove(member)

    @commands.Cog.listener("on_member_ban")
    async def on_audit_member_ban(self, guild: discord.Guild, user: discord.User | discord.Member) -> None:
        await self.audit.member_ban(guild, user)

    @commands.Cog.listener("on_invite_create")
    async def on_audit_invite_create(self, invite: discord.Invite) -> None:
        await self.audit.invite("created", invite)

    @commands.Cog.listener("on_invite_delete")
    async def on_audit_invite_delete(self, invite: discord.Invite) -> None:
        await self.audit.invite("deleted", invite)

    @commands.Cog.listener("on_guild_emojis_update")
    async def on_audit_emoji_update(self, guild: discord.Guild, before, after) -> None:
        await self.audit.expressions(guild, "emoji", before, after)

    @commands.Cog.listener("on_guild_stickers_update")
    async def on_audit_sticker_update(self, guild: discord.Guild, before, after) -> None:
        await self.audit.expressions(guild, "sticker", before, after)

    @commands.Cog.listener("on_voice_state_update")
    async def on_audit_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState) -> None:
        await self.audit.voice(member, before, after)

    @commands.Cog.listener("on_thread_create")
    async def on_audit_thread_create(self, thread: discord.Thread) -> None:
        await self.audit.thread("create", thread)

    @commands.Cog.listener("on_thread_update")
    async def on_audit_thread_update(self, before: discord.Thread, after: discord.Thread) -> None:
        await self.audit.thread("change", after, before)

    @commands.Cog.listener("on_raw_thread_delete")
    async def on_audit_thread_delete(self, payload: discord.RawThreadDeleteEvent) -> None:
        await self.audit.thread_delete(payload)

    @commands.Cog.listener("on_guild_update")
    async def on_audit_guild_update(self, before: discord.Guild, after: discord.Guild) -> None:
        await self.audit.guild_update(before, after)

    @commands.Cog.listener("on_command")
    async def on_audit_command(self, ctx: commands.Context) -> None:
        await self.audit.command(ctx)

    def blocks_trigger(self, message: discord.Message) -> bool:
        settings = self._galleries.get(message.guild.id)
        return bool(settings and message.channel.id in settings.channels) or self._matches_filter(message)

    def _matches_filter(self, message: discord.Message) -> bool:
        if message.guild is None:
            return False
        bot_user_id = getattr(getattr(self.bot, "user", None), "id", None)
        if bot_user_id is not None and message.author.id == bot_user_id and any(
            embed.title == FILTER_CONFIG_EMBED_TITLE for embed in message.embeds
        ):
            return False
        channel_ids = {message.channel.id, getattr(message.channel, "parent_id", None)}
        phrases = tuple(
            phrase
            for group in self._message_filter_groups.get(message.guild.id, {}).values()
            if group["mode"] == "all"
            or (bool(channel_ids.intersection(group["channels"])) == (group["mode"] == "whitelist"))
            for phrase in group["phrases"]
        )
        if not phrases:
            return False
        return self._message_matches_phrases(message, phrases)

    async def _filter_message(self, message: discord.Message) -> bool:
        if not self._matches_filter(message):
            return False
        await self._delete_moderated_message(message, "delete filtered message")
        return True

    async def _delete_moderated_message(self, message: discord.Message, action: str) -> None:
        guild = message.guild
        if guild is None:
            return
        try:
            await for_bot(self.bot).run(Priority.ENFORCEMENT, message.delete)
        except discord.NotFound:
            pass
        except (discord.Forbidden, discord.HTTPException) as error:
            await self.report_operational_error(
                guild_id=guild.id,
                action=action,
                error=error,
                channel_id=message.channel.id,
                message_id=message.id,
            )
            return
        await self._mark_operational_recovered(guild, action)

    @staticmethod
    def _message_matches_phrases(
        message: discord.Message,
        phrases: tuple[str, ...],
    ) -> bool:
        texts = [message.content]
        components = list(message.components)
        while components:
            component = components.pop()
            if isinstance(component, discord.TextDisplay):
                texts.append(component.content)
            else:
                components.extend(getattr(component, "children", ()))
        for embed in message.embeds:
            texts.extend((embed.title, embed.description))
            texts.extend(field.name for field in embed.fields)
            texts.extend(field.value for field in embed.fields)
            texts.extend((embed.author.name, embed.footer.text))
        return any(
            phrase in text.casefold()
            for text in texts
            if text
            for phrase in phrases
        )

    async def report_operational_error(
        self,
        *,
        guild_id: int,
        action: str,
        error: BaseException,
        channel_id: int | None = None,
        message_id: int | None = None,
    ) -> OperationalFailure | None:
        log.error(
            "NHModeration operational error during %s for guild %s",
            action,
            guild_id,
            exc_info=(type(error), error, error.__traceback__),
        )
        try:
            return await self._operational_errors.report(
                guild_id=guild_id,
                source="NHModeration",
                action=action,
                error=error,
                channel_id=channel_id,
                message_id=message_id,
            )
        except Exception:
            log.exception(
                "Failed to persist NHModeration operational error for guild %s",
                guild_id,
            )
            return None

    async def cog_command_error(
        self, ctx: commands.Context, error: commands.CommandError
    ) -> None:
        command = ctx.command
        if (
            command is not None
            and (command.qualified_name.startswith("nhmod audit ") or command.qualified_name in CASE_COMMANDS)
            and isinstance(error, commands.MissingRequiredArgument)
        ):
            prefix = f"{ctx.clean_prefix}{command.qualified_name}"
            usage = f"{prefix} {public_usage(command)}"
            read_usage = getattr(command, "extras", {}).get("read_usage")
            template = "shared.command_overview.invocation"
            replies = [catalog_text(template, usage=usage, description=command.short_doc)]
            if read_usage:
                replies.insert(0, catalog_text(template, usage=f"{prefix} {read_usage}",
                                               description=command.extras["read_help"]))
            await send_command_feedback(ctx, "\n".join(replies))
            return

        async def report(original: BaseException) -> None:
            guild = getattr(ctx, "guild", None)
            if guild is None:
                return
            command = getattr(ctx, "command", None)
            await self.report_operational_error(
                guild_id=guild.id,
                action=getattr(command, "qualified_name", None) or "unknown command",
                error=original,
                channel_id=getattr(getattr(ctx, "channel", None), "id", None),
                message_id=getattr(getattr(ctx, "message", None), "id", None),
            )

        await respond_to_command_error(ctx, error, report=report)

    async def _report_background_error(
        self, guild: discord.Guild, action: str, error: BaseException
    ) -> None:
        await self.report_operational_error(
            guild_id=guild.id,
            action=action,
            error=error,
        )

    async def _mark_operational_recovered(
        self, guild: discord.Guild, action: str
    ) -> None:
        try:
            await self._operational_errors.mark_action_recovered(
                guild_id=guild.id,
                source="NHModeration",
                action=action,
            )
        except Exception:
            log.exception(
                "Failed to mark NHModeration action recovered for guild %s",
                guild.id,
            )

    async def _history_pages(self, guild, route, entries):
        async def next_page():
            page = []
            async for entry in entries:
                page.append(entry)
                if len(page) == AUDIT_BATCH_SIZE:
                    break
            return page

        while page := await for_bot(self.bot).run_scoped(Priority.BACKGROUND, (route, guild.id), next_page):
            yield page
            if len(page) < AUDIT_BATCH_SIZE:
                break

    async def _fetch_audit_entries(
        self,
        guild: discord.Guild,
        *,
        action: str,
        after_id: int | None,
        on_batch: Callable[[Sequence[discord.AuditLogEntry]], Awaitable[None]],
    ) -> list[discord.AuditLogEntry]:
        audit_action = (
            discord.AuditLogAction.ban
            if action == "ban"
            else discord.AuditLogAction.unban
        )
        after = discord.Object(id=after_id) if after_id is not None else None
        pending: list[discord.AuditLogEntry] = []
        entries = guild.audit_logs(
            limit=None,
            action=audit_action,
            after=after,
            oldest_first=True,
        )
        async for page in self._history_pages(guild, "audit-log", entries):
            if len(page) == AUDIT_BATCH_SIZE:
                await on_batch(tuple(page))
            else:
                pending = page
        return pending

    async def _fetch_modlog_cases(
        self, guild: discord.Guild, *, after_case: int | None
    ) -> list[Any]:
        cases = await modlog.get_all_cases(guild, self.bot)
        if after_case is None:
            return list(cases)
        return [case for case in cases if int(case.case_number) > after_case]

    async def _fetch_ban_snapshot(self, guild: discord.Guild) -> list[discord.BanEntry]:
        return [entry async for page in self._history_pages(guild, "bans", guild.bans(limit=None)) for entry in page]

    async def _run_sync(self, guild: discord.Guild, mode: SyncMode):
        if self._synchronizer is None:
            raise RuntimeError("NHModeration is not initialized")
        existing = self._sync_tasks.get(guild.id)
        if existing is not None and not existing.done():
            previous = await existing
            if previous.mode is mode:
                return previous
            if self._sync_tasks.get(guild.id) is existing:
                self._sync_tasks.pop(guild.id, None)
        task = asyncio.create_task(
            self._synchronizer.synchronize(guild, mode),
            name=f"nhmoderation-{mode.value}-{guild.id}",
        )
        self._sync_tasks[guild.id] = task
        try:
            return await task
        finally:
            if self._sync_tasks.get(guild.id) is task:
                self._sync_tasks.pop(guild.id, None)

    async def _startup_catchup(self) -> None:
        await self.bot.wait_until_red_ready()
        for channel_id in tuple(self.notices.active):
            channel = self.bot.get_channel(channel_id)
            if channel:
                try:
                    await self.notices.reconcile(channel)
                except Exception as error:
                    await self.report_operational_error(guild_id=channel.guild.id, action="restore channel notice",
                                                        error=error, channel_id=channel_id)
        for guild in getattr(self.bot, "guilds", ()):
            try:
                state = await self.history.status(guild.id)
                if state.migration_state != "complete":
                    continue
                await self._run_sync(guild, SyncMode.INCREMENTAL)
                await self._mark_operational_recovered(guild, "startup sync")
            except asyncio.CancelledError:
                raise
            except Exception as error:
                await self._report_background_error(guild, "startup sync", error)

    async def _debounced_gateway_catchup(self) -> None:
        await asyncio.sleep(5)
        for guild in getattr(self.bot, "guilds", ()):
            try:
                state = await self.history.status(guild.id)
                if state.migration_state != "complete":
                    continue
                await self._run_sync(guild, SyncMode.INCREMENTAL)
                await self._mark_operational_recovered(guild, "gateway catch-up")
            except asyncio.CancelledError:
                raise
            except Exception as error:
                await self._report_background_error(
                    guild,
                    "gateway catch-up",
                    error,
                )

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        task = self._gateway_catchup_task
        if task is not None and not task.done():
            return
        self._gateway_catchup_task = asyncio.create_task(
            self._debounced_gateway_catchup(),
            name="nhmoderation-gateway-catchup",
        )

    async def _weekly_scheduler(self) -> None:
        await self.bot.wait_until_red_ready()
        while True:
            now = datetime.now(timezone.utc)
            due = next_weekly_reconciliation(now)
            await asyncio.sleep(max(0.0, (due - now).total_seconds()))
            for guild in getattr(self.bot, "guilds", ()):
                try:
                    state = await self.history.status(guild.id)
                    if state.migration_state != "complete":
                        continue
                    await self._run_sync(guild, SyncMode.WEEKLY)
                    await self._mark_operational_recovered(
                        guild, "weekly reconciliation"
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    await self._report_background_error(
                        guild, "weekly reconciliation", error
                    )

    async def _activity_summary(self, guild, user_id, observed_at) -> dict | None:
        if user_id is None:
            return None
        get_cog = getattr(self.bot, "get_cog", None)
        nhmisc = get_cog("NHMisc") if get_cog is not None else None
        if nhmisc is None:
            return None
        try:
            return await nhmisc.get_member_activity_summary(guild.id, user_id, now=observed_at)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self._report_background_error(guild, "activity snapshot", error)
            return None

    @commands.Cog.listener()
    async def on_member_ban(
        self, guild: discord.Guild, user: discord.User | discord.Member
    ) -> None:
        now = datetime.now(timezone.utc)
        try:
            await self.history.observe(
                ModerationObservation(
                    guild_id=guild.id,
                    source_kind="discord_gateway",
                    source_key=None,
                    action_hint="ban",
                    target_user_id=user.id,
                    occurred_at=now,
                    observed_at=now,
                    account_snapshot=account_snapshot(user),
                    activity_summary=await self._activity_summary(guild, user.id, now),
                )
            )
            await self._mark_operational_recovered(guild, "member ban event")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self._report_background_error(guild, "member ban event", error)

    @commands.Cog.listener()
    async def on_member_unban(
        self, guild: discord.Guild, user: discord.User | discord.Member
    ) -> None:
        now = datetime.now(timezone.utc)
        try:
            await self.history.observe(
                ModerationObservation(
                    guild_id=guild.id,
                    source_kind="discord_gateway",
                    source_key=None,
                    action_hint="unban",
                    target_user_id=user.id,
                    occurred_at=now,
                    observed_at=now,
                    account_snapshot=account_snapshot(user),
                )
            )
            await self._mark_operational_recovered(guild, "member unban event")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self._report_background_error(guild, "member unban event", error)

    @commands.Cog.listener()
    async def on_audit_log_entry_create(self, entry: discord.AuditLogEntry) -> None:
        action_name = getattr(getattr(entry, "action", None), "name", "")
        if action_name not in {"ban", "unban"}:
            return
        guild = entry.guild
        now = datetime.now(timezone.utc)
        try:
            item = audit_observation(
                    guild.id,
                    entry,
                    action_name,
                    getattr(getattr(self.bot, "user", None), "id", 0),
                    now,
                )
            if action_name == "ban":
                item = replace(item, activity_summary=await self._activity_summary(
                    guild, item.target_user_id, now,
                ))
            await self.history.observe(item)
            await self._mark_operational_recovered(guild, "audit event")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self._report_background_error(guild, "audit event", error)

    @commands.Cog.listener()
    async def on_modlog_case_create(self, case: Any) -> None:
        guild = getattr(case, "guild", None)
        if guild is None:
            return
        now = datetime.now(timezone.utc)
        item = modlog_observation(
            guild.id,
            case,
            getattr(getattr(self.bot, "user", None), "id", 0),
            now,
        )
        if item is None:
            return
        try:
            if item.action_hint != "unban":
                item = replace(item, activity_summary=await self._activity_summary(
                    guild, item.target_user_id, now,
                ))
            await self.history.observe(item)
            await self._mark_operational_recovered(guild, "modlog event")
        except asyncio.CancelledError:
            raise
        except Exception as error:
            await self._report_background_error(guild, "modlog event", error)

    def _require_private_channel(self, ctx: commands.Context) -> None:
        _require_private_audit_channel(ctx)

    @commands.command(
        name="banchart",
        usage="[days|all] [amount] [--automation]",
    )
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation.help.banchart")
    async def banchart(self, ctx: commands.Context, *, arguments: str = "") -> None:
        state = await self.history.status(ctx.guild.id)
        if state.migration_state != "complete":
            message = (
                catalog_text("nhmoderation.banchart.initial_migration_is_running_try_banchart_again")
                if state.migration_state == "running"
                else catalog_text("nhmoderation.banchart.run_nhmod_migrate_run_before_using_banchart", clean_prefix=ctx.clean_prefix)
            )
            await send_reply(ctx,
                message,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        try:
            parsed = parse_banchart_arguments(arguments)
        except ValueError as error:
            raise commands.UserFeedbackCheckFailure(str(error)) from error
        since = (
            datetime.now(timezone.utc) - timedelta(days=parsed.days)
            if parsed.days is not None
            else None
        )
        data = await self.history.get_ban_chart(
            BanChartQuery(
                guild_id=ctx.guild.id,
                since=since,
                amount=parsed.amount,
                include_automation=parsed.include_automation,
            )
        )
        if data.total_count == 0:
            await send_reply(ctx,
                catalog_text("nhmoderation.banchart.no_retained_bans_match_this_chart"),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await self._mark_operational_recovered(ctx.guild, "banchart")
            return
        rows = []
        for row in data.rows:
            if row.label is not None:
                label = row.label
            else:
                member = ctx.guild.get_member(row.moderator_user_id)
                label = (
                    member.display_name
                    if member is not None
                    else str(row.moderator_user_id)
                )
            rows.append((label, row.count))
        period = catalog_text("nhmoderation.banchart.all_retained_history") if parsed.days is None else catalog_text("nhmoderation.banchart.last_days", days=parsed.days)
        try:
            chart = await asyncio.to_thread(
                render_ranked_donut_chart,
                rows,
                other_count=data.other_count,
                title=catalog_text("nhmoderation.banchart.bans_by_moderator", period=period),
                context_label=ctx.guild.name,
                center_unit=catalog_text("nhmoderation.banchart.bans"),
                donut_title=catalog_text("nhmoderation.banchart.share_by_moderator"),
                filename="banchart.png",
            )
        except ImportError as error:
            raise commands.UserFeedbackCheckFailure(
                catalog_text("nhmoderation.banchart.matplotlib_is_required_for_banchart_but_is")
            ) from error
        await send_reply(ctx, file=chart, allowed_mentions=discord.AllowedMentions.none())
        await self._mark_operational_recovered(ctx.guild, "banchart")

    @commands.group(name="nhmod", invoke_without_command=True)
    @commands.guild_only()
    @message_doc("nhmoderation.help.nhmod")
    async def nhmod(self, ctx: commands.Context) -> None:
        if not ctx.channel.permissions_for(ctx.author).manage_messages:
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.nhmod.you_need_manage_messages_in_this_channel"))
        self._require_private_channel(ctx)
        await send_group_overview(
            ctx, extra_fields=[(case_text("channel"), await self._transparency_name(ctx.guild))],
            private_fields=True,
        )
        await self._mark_operational_recovered(ctx.guild, "nhmod")

    async def transparency_channel_id(self, guild: discord.Guild) -> int | None:
        return await self.config.guild(guild).get_raw("transparency_channel_id", default=None)

    async def _transparency_name(self, guild: discord.Guild) -> str:
        channel_id = await self.transparency_channel_id(guild)
        if channel_id is None:
            return case_text("unset")
        channel = guild.get_channel(channel_id)
        return f"#{channel.name}" if channel else case_text("unavailable")

    @nhmod.command(
        name="transparency", usage="<channel|clear>",
        extras={"read_help": catalog_text("nhmoderation.help.read_transparency")},
    )
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation.help.nhmod_transparency")
    async def nhmod_transparency(
        self, ctx: commands.Context, *, channel: Literal["clear"] | discord.TextChannel = None,
    ) -> None:
        self._require_private_channel(ctx)
        if channel is None:
            reply = case_text(
                "channel_read", channel=await self._transparency_name(ctx.guild),
                usage=f"{ctx.clean_prefix}{ctx.command.qualified_name} {public_usage(ctx.command)}",
            )
        else:
            channel_id = None
            if channel != "clear":
                permissions = channel.permissions_for(ctx.guild.me)
                if channel.guild.id != ctx.guild.id or not (
                    permissions.view_channel and permissions.send_messages and permissions.embed_links
                ):
                    raise commands.UserFeedbackCheckFailure(case_text("channel_permissions"))
                channel_id = channel.id
            await self.config.guild(ctx.guild).set_raw("transparency_channel_id", value=channel_id)
            self.case_publications.wake()
            reply = case_text("channel_set", channel=channel.name) if channel_id else case_text("channel_paused")
        await send_private_reply(ctx, reply, allowed_mentions=discord.AllowedMentions.none())

    @nhmod.group(name="audit", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.audit")
    async def nhmod_audit(self, ctx: commands.Context) -> None:
        await send_group_overview(ctx, lambda: self._send_audit_configuration(ctx))

    @nhmod_audit.command(name="queue")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.queue")
    async def nhmod_audit_queue(self, ctx: commands.Context) -> None:
        self._require_private_channel(ctx)
        reply = await self.audit.queue_summary(ctx.guild.id)
        await send_private_reply(ctx, reply, allowed_mentions=discord.AllowedMentions.none())

    async def _send_audit_configuration(self, ctx: commands.Context) -> None:
        config = await self.config.guild(ctx.guild).all()
        try:
            modlog_channel = await modlog.get_modlog_channel(ctx.guild)
        except RuntimeError:
            modlog_channel = None
        lines = [
            catalog_text("audit.configuration.server", guild=discord.utils.escape_markdown(ctx.guild.name)),
            catalog_text("audit.configuration.modlog", channel=(
                modlog_channel.mention if modlog_channel else catalog_text("audit.configuration.unset")
            )),
            "",
        ]
        for name in EVENT_NAMES:
            event = config["audit_events"].get(name, {})
            lines.append(self._audit_event_row(ctx.guild, name, event))
            if name == "commands_used":
                lines.append(", ".join(event.get("levels", DEFAULT_COMMAND_LEVELS)))
        for collection in ("channels", "users", "moderators"):
            ids = config[f"audit_ignored_{collection}"]
            if ids or collection == "channels":
                mentions = ", ".join(f"<#{item}>" if collection == "channels" else f"<@{item}>" for item in ids)
                lines.append(f"{catalog_text(f'audit.ignored.{collection}')}: {mentions or catalog_text('audit.field.empty')}")

        for page in pagify("\n".join(lines), delims=["\n", " "], page_length=4096, shorten_by=0):
            await send_private_reply(ctx, embed=discord.Embed(description=page), allowed_mentions=discord.AllowedMentions.none())

    @staticmethod
    def _audit_event_row(guild: discord.Guild, name: str, event: dict) -> str:
        channel_id = event.get("channel")
        channel = guild.get_channel(channel_id) if channel_id is not None else None
        enabled = event.get("enabled", False)
        label = catalog_text(f"audit.event.{name}")
        options = []
        if not event.get("embeds", True):
            options.append(catalog_text("audit.configuration.plain"))
        if name in BOT_EVENTS and "bots" in event and event["bots"] != (name == "user_change"):
            key = "audit.configuration.include_bots" if event["bots"] else "audit.configuration.exclude_bots"
            options.append(catalog_text(key))
        if event.get("color") is not None:
            options.append(f"#{event['color']:06x}")
        if event.get("emoji"):
            label = f"{event['emoji']} {label}"
        row = f"{label}: **{enabled}**"
        if channel and (name != "message_edit" or channel_is_private(guild, channel)):
            row += f" {channel.mention}"
        elif enabled or channel_id is not None:
            row += " " + catalog_text("audit.configuration.unset")
        if options:
            row += f" ({', '.join(options)})"
        return row

    @staticmethod
    def _audit_switch_label(value: bool) -> str:
        return catalog_text("audit.configuration.on") if value else catalog_text("audit.configuration.off")

    @staticmethod
    def _audit_event_name(event: str) -> str:
        event = event.casefold()
        if event not in EVENT_NAMES:
            raise commands.BadArgument(catalog_text("audit.configuration.unknown_event", events=", ".join(EVENT_NAMES)))
        return event

    @nhmod_audit.command(name="toggle", usage="<true|false> <events...>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.toggle")
    async def nhmod_audit_toggle(self, ctx: commands.Context, enabled: bool, event: str, *additional: str) -> None:
        await self._set_audit_events(ctx, (event, *additional), enabled=enabled)

    @nhmod_audit.command(name="all", usage="<true|false>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.all")
    async def nhmod_audit_all(self, ctx: commands.Context, enabled: bool) -> None:
        await self._set_audit_events(ctx, EVENT_NAMES, enabled=enabled)

    @nhmod_audit.command(name="embeds", usage="<true|false> <events...>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.embeds")
    async def nhmod_audit_embeds(self, ctx: commands.Context, enabled: bool, event: str, *additional: str) -> None:
        await self._set_audit_events(ctx, (event, *additional), embeds=enabled)

    @nhmod_audit.command(name="bots", usage="<event> <true|false>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.bots")
    async def nhmod_audit_bots(self, ctx: commands.Context, event: str, enabled: bool) -> None:
        name = self._audit_event_name(event)
        if name not in BOT_EVENTS:
            raise commands.BadArgument(catalog_text("audit.configuration.unknown_event", events=", ".join(sorted(BOT_EVENTS))))
        await self._set_audit_events(ctx, (name,), bots=enabled)

    @staticmethod
    def _active_public_audit(guild, event: dict) -> bool:
        channel_id = event.get("channel")
        channel = guild.get_channel(channel_id) if channel_id is not None else None
        return bool(event.get("enabled") and channel and not channel_is_private(guild, channel))

    async def _set_audit_events(self, ctx: commands.Context, events, **changes) -> None:
        names = tuple(self._audit_event_name(event) for event in events)
        reply = "audit.configuration.updated"
        async with self.config.guild(ctx.guild).audit_events() as stored:
            for name in names:
                event = stored.setdefault(name, {})
                changed = any(event.get(key) != value for key, value in changes.items())
                event.update(changes)
                if not changed:
                    continue
                if "channel" in changes:
                    channel = ctx.guild.get_channel(changes["channel"]) if changes["channel"] is not None else None
                    if channel and not channel_is_private(ctx.guild, channel):
                        reply = "audit.configuration.public_warning"
                elif (name != "message_edit" and changes.keys() - {"embeds", "emoji", "color"}
                      and self._active_public_audit(ctx.guild, event)):
                    reply = "audit.configuration.scope_warning"
        await send_reply(ctx, catalog_text(reply), allowed_mentions=discord.AllowedMentions.none())

    @nhmod_audit.command(
        name="channel", usage="<event> <channel|clear> [events...]",
        extras={"read_usage": "<event>", "read_help": catalog_text("audit.help.read_channel")},
    )
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @commands.check(_require_private_audit_channel)
    @message_doc("audit.help.channel")
    async def nhmod_audit_channel(
        self, ctx: commands.Context, event: str, channel: Literal["clear"] | discord.TextChannel | None = None,
        *additional: str,
    ) -> None:
        event = self._audit_event_name(event)
        config = self.config.guild(ctx.guild)
        if channel is None:
            channel_id = await config.get_raw("audit_events", event, "channel", default=None)
            destination = ctx.guild.get_channel(channel_id) if channel_id is not None else None
            channel_name = destination.name if destination and (event != "message_edit" or channel_is_private(ctx.guild, destination)) else catalog_text("audit.configuration.unset")
            usage = f"{ctx.clean_prefix}{ctx.command.qualified_name} {public_usage(ctx.command)}"
            await send_private_reply(ctx,
                catalog_text("audit.configuration.read_channel", channel=channel_name, usage=usage),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        names = (event, *(self._audit_event_name(name) for name in additional))
        public = channel != "clear" and not channel_is_private(ctx.guild, channel)
        if public and "message_edit" in names:
            raise commands.BadArgument(catalog_text("audit.configuration.private_destination"))
        await self._set_audit_events(ctx, names, channel=None if channel == "clear" else channel.id)

    @nhmod_audit.command(name="colour", usage="<color|default> <events...>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.colour")
    async def nhmod_audit_colour(
        self, ctx: commands.Context, color: Literal["default"] | discord.Colour, event: str, *additional: str,
    ) -> None:
        await self._set_audit_events(ctx, (event, *additional), color=None if color == "default" else color.value)

    @nhmod_audit.command(name="emoji", usage="<emoji|clear> <events...>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.emoji")
    async def nhmod_audit_emoji(self, ctx: commands.Context, emoji: str, event: str, *additional: str) -> None:
        events = tuple(self._audit_event_name(name) for name in (event, *additional))
        if emoji != "clear":
            permissions = ctx.channel.permissions_for(ctx.guild.me)
            missing = [name for name in ("add_reactions", "read_message_history") if not getattr(permissions, name)]
            if missing:
                raise commands.BotMissingPermissions(missing)
            try:
                await for_bot(self.bot).run(Priority.REPLY, ctx.message.add_reaction, emoji)
            except discord.HTTPException as error:
                if error.code == UNKNOWN_EMOJI_ERROR or error.status in (HTTPStatus.BAD_REQUEST, HTTPStatus.FORBIDDEN):
                    raise commands.BadArgument(catalog_text("audit.configuration.invalid_emoji")) from error
                raise
        await self._set_audit_events(ctx, events, emoji=None if emoji == "clear" else emoji)

    @nhmod_audit.command(name="commandlevel", usage="<levels...>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.commandlevel")
    async def nhmod_audit_commandlevel(self, ctx: commands.Context, level: str, *additional: str) -> None:
        allowed = (*DEFAULT_COMMAND_LEVELS, "NONE")
        levels = list(dict.fromkeys(value.upper() for value in (level, *additional)))
        if any(value not in allowed for value in levels):
            raise commands.BadArgument(catalog_text("audit.configuration.invalid_level", levels=", ".join(allowed)))
        await self._set_audit_events(ctx, ("commands_used",), levels=levels)

    async def _send_audit_options(self, ctx: commands.Context, name: str, options: dict) -> None:
        values = await self.config.guild(ctx.guild).get_raw("audit_events", name, default={})
        fields = [(catalog_text(label), self._audit_switch_label(values.get(option, default)))
                  for option, (*_, label, default) in options.items()]
        for embed in overview_embeds(catalog_text("audit.configuration.title"), "", fields):
            await send_private_reply(ctx, embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @nhmod_audit.group(name="delete", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.delete")
    async def nhmod_audit_delete(self, ctx: commands.Context) -> None:
        await send_group_overview(ctx, lambda: self._send_audit_options(ctx, "message_delete", DELETE_OPTIONS))

    @nhmod_audit.group(name="member", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.member")
    async def nhmod_audit_member(self, ctx: commands.Context) -> None:
        await send_group_overview(ctx, lambda: self._send_audit_options(ctx, "user_change", MEMBER_OPTIONS))

    @nhmod_audit_member.command(name="all", usage="<true|false>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.member_all")
    async def nhmod_audit_member_all(self, ctx: commands.Context, enabled: bool) -> None:
        await self._set_audit_events(ctx, ("user_change",), **dict.fromkeys(MEMBER_OPTIONS, enabled))

    @nhmod_audit_delete.command(name="cachedonly", usage="<true|false>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.delete_cachedonly")
    async def nhmod_audit_delete_cachedonly(self, ctx: commands.Context, enabled: bool) -> None:
        await self._set_audit_events(ctx, ("message_delete",), cached_only=enabled)

    @nhmod_audit_delete.command(name="bulk", usage="<true|false>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.delete_bulk")
    async def nhmod_audit_delete_bulk(self, ctx: commands.Context, enabled: bool) -> None:
        await self._set_audit_events(ctx, ("message_delete",), bulk=enabled)

    @nhmod_audit_delete.command(name="individual", usage="<true|false>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.delete_individual")
    async def nhmod_audit_delete_individual(self, ctx: commands.Context, enabled: bool) -> None:
        await self._set_audit_events(ctx, ("message_delete",), individual=enabled)

    @nhmod_audit_delete.command(name="ignorecommands", usage="<true|false>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.delete_ignorecommands")
    async def nhmod_audit_delete_ignorecommands(self, ctx: commands.Context, enabled: bool) -> None:
        await self._set_audit_events(ctx, ("message_delete",), ignore_commands=enabled)

    @nhmod_audit_member.command(name="nickname", usage="<true|false>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.member_nickname")
    async def nhmod_audit_member_nickname(self, ctx: commands.Context, enabled: bool) -> None:
        await self._set_audit_events(ctx, ("user_change",), nickname=enabled)

    @nhmod_audit_member.command(name="flags", usage="<true|false>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.member_flags")
    async def nhmod_audit_member_flags(self, ctx: commands.Context, enabled: bool) -> None:
        await self._set_audit_events(ctx, ("user_change",), flags=enabled)

    @nhmod_audit_member.command(name="timeout", usage="<true|false>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.member_timeout")
    async def nhmod_audit_member_timeout(self, ctx: commands.Context, enabled: bool) -> None:
        await self._set_audit_events(ctx, ("user_change",), timeout=enabled)

    @nhmod_audit_member.command(name="pending", usage="<true|false>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.member_pending")
    async def nhmod_audit_member_pending(self, ctx: commands.Context, enabled: bool) -> None:
        await self._set_audit_events(ctx, ("user_change",), pending=enabled)

    @nhmod_audit_member.command(name="avatar", usage="<true|false>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.member_avatar")
    async def nhmod_audit_member_avatar(self, ctx: commands.Context, enabled: bool) -> None:
        await self._set_audit_events(ctx, ("user_change",), avatar=enabled)

    @nhmod_audit_member.command(name="boost", usage="<true|false>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.member_boost")
    async def nhmod_audit_member_boost(self, ctx: commands.Context, enabled: bool) -> None:
        await self._set_audit_events(ctx, ("user_change",), boost=enabled)

    @nhmod_audit_member.command(name="roles", usage="<true|false>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.member_roles")
    async def nhmod_audit_member_roles(self, ctx: commands.Context, enabled: bool) -> None:
        await self._set_audit_events(ctx, ("user_change",), roles=enabled)

    @nhmod_audit.group(name="ignore", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.ignore")
    async def nhmod_audit_ignore(self, ctx: commands.Context) -> None:
        await send_group_overview(ctx, lambda: self._send_audit_ignore_counts(ctx))

    async def _send_audit_ignore_counts(self, ctx: commands.Context) -> None:
        config = await self.config.guild(ctx.guild).all()
        fields = [(catalog_text(f"audit.ignored.{name}"), str(len(config[f"audit_ignored_{name}"])))
                  for name in ("channels", "users", "moderators")]
        for embed in overview_embeds(catalog_text("audit.configuration.title"), "", fields):
            await send_private_reply(ctx, embed=embed, allowed_mentions=discord.AllowedMentions.none())

    async def _send_audit_ignored(self, ctx: commands.Context, name: str) -> None:
        ids = await self.config.guild(ctx.guild).get_raw(f"audit_ignored_{name}")
        if name == "channels":
            entries = [channel.name if (channel := ctx.guild.get_channel_or_thread(entry))
                       else catalog_text("audit.ignored.channel_id", id=entry) for entry in ids]
        else:
            entries = [member.display_name if (member := ctx.guild.get_member(entry))
                       else catalog_text("audit.ignored.user_id", id=entry) for entry in ids]
        labels = [(catalog_text(f"audit.ignored.{name}"), entry) for entry in entries]
        if not labels:
            labels.append((catalog_text(f"audit.ignored.{name}"), catalog_text("audit.ignored.empty")))
        for embed in overview_embeds(catalog_text("audit.configuration.title"), "", labels):
            await send_private_reply(ctx, embed=embed, allowed_mentions=discord.AllowedMentions.none())

    async def _set_audit_ignored(self, ctx: commands.Context, name: str, argument: str, *, add: bool) -> None:
        self._require_private_channel(ctx)
        channel = name == "channels"
        pattern = r"(?:<#([0-9]{1,20})>|([0-9]{1,20}))" if channel else r"(?:<@!?([0-9]{1,20})>|([0-9]{1,20}))"
        match = re.fullmatch(pattern, argument)
        entry = int(match.group(1) or match.group(2)) if match else 0
        if not 0 < entry < 2 ** 64:
            key = "audit.ignored.invalid_channel" if channel else "audit.ignored.invalid_user"
            raise commands.BadArgument(catalog_text(key))
        if add and channel and ctx.guild.get_channel_or_thread(entry) is None:
            raise commands.BadArgument(catalog_text("audit.ignored.unknown_channel"))
        scope = self.config.guild(ctx.guild)
        async with getattr(scope, f"audit_ignored_{name}")() as values:
            changed = (entry in values) != add
            if add and entry not in values:
                values.append(entry)
            if not add and entry in values:
                values.remove(entry)
        reply = "audit.configuration.updated"
        if changed:
            events = await scope.get_raw("audit_events")
            if any(self._active_public_audit(ctx.guild, event) for key, event in events.items() if key != "message_edit"):
                reply = "audit.configuration.scope_warning"
        await send_reply(ctx, catalog_text(reply), allowed_mentions=discord.AllowedMentions.none())

    @nhmod_audit_ignore.group(name="channels", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.ignore_channels")
    async def nhmod_audit_ignore_channels(self, ctx: commands.Context) -> None:
        await send_group_overview(ctx, lambda: self._send_audit_ignored(ctx, "channels"))

    @nhmod_audit_ignore_channels.command(name="add", usage="<channel>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.ignore_channels_add")
    async def nhmod_audit_ignore_channels_add(self, ctx: commands.Context, channel: str) -> None:
        await self._set_audit_ignored(ctx, "channels", channel, add=True)

    @nhmod_audit_ignore_channels.command(name="remove", usage="<channel>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.ignore_channels_remove")
    async def nhmod_audit_ignore_channels_remove(self, ctx: commands.Context, channel: str) -> None:
        await self._set_audit_ignored(ctx, "channels", channel, add=False)

    @nhmod_audit_ignore.group(name="users", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.ignore_users")
    async def nhmod_audit_ignore_users(self, ctx: commands.Context) -> None:
        await send_group_overview(ctx, lambda: self._send_audit_ignored(ctx, "users"))

    @nhmod_audit_ignore_users.command(name="add", usage="<user>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.ignore_users_add")
    async def nhmod_audit_ignore_users_add(self, ctx: commands.Context, user: str) -> None:
        await self._set_audit_ignored(ctx, "users", user, add=True)

    @nhmod_audit_ignore_users.command(name="remove", usage="<user>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.ignore_users_remove")
    async def nhmod_audit_ignore_users_remove(self, ctx: commands.Context, user: str) -> None:
        await self._set_audit_ignored(ctx, "users", user, add=False)

    @nhmod_audit_ignore.group(name="moderators", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.ignore_moderators")
    async def nhmod_audit_ignore_moderators(self, ctx: commands.Context) -> None:
        await send_group_overview(ctx, lambda: self._send_audit_ignored(ctx, "moderators"))

    @nhmod_audit_ignore_moderators.command(name="add", usage="<user>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.ignore_moderators_add")
    async def nhmod_audit_ignore_moderators_add(self, ctx: commands.Context, user: str) -> None:
        await self._set_audit_ignored(ctx, "moderators", user, add=True)

    @nhmod_audit_ignore_moderators.command(name="remove", usage="<user>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("audit.help.ignore_moderators_remove")
    async def nhmod_audit_ignore_moderators_remove(self, ctx: commands.Context, user: str) -> None:
        await self._set_audit_ignored(ctx, "moderators", user, add=False)

    @nhmod.group(name="notice", invoke_without_command=True)
    @message_doc("nhmoderation.help.nhmod_notice")
    async def nhmod_notice(self, ctx: commands.Context) -> None:
        require_notice_permissions(ctx.guild, ctx.channel, ctx.author)
        await send_group_overview(ctx)

    @nhmod_notice.command(name="set", usage="<channel> <message>", rest_is_raw=True)
    @message_doc("nhmoderation.help.nhmod_notice_set")
    async def nhmod_notice_set(self, ctx: commands.Context, channel: discord.TextChannel, *, message: str) -> None:
        require_notice_permissions(ctx.guild, channel, ctx.author)
        # rest_is_raw includes the whitespace separating the channel from the body
        if message.startswith("\r\n"):
            message = message[2:]
        elif message[:1].isspace():
            message = message[1:]
        if not message.strip() or len(message.encode("utf-16-le")) // 2 > MAX_NOTICE_LENGTH:
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.notice_set.enter_a_notice_of_1_to_2000"))
        permissions = channel.permissions_for(ctx.guild.me)
        if not (permissions.view_channel and permissions.send_messages and permissions.read_message_history):
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.notice_set.i_need_view_channel_send_messages_and"))
        view = NoticePreview(self, channel, ctx.author.id, message)
        view.message = await for_bot(self.bot).run_message(Priority.REPLY, ctx.message.channel.id, ctx.message.reply,
            message, view=view, mention_author=False, allowed_mentions=discord.AllowedMentions.none(),
        )

    @nhmod_notice.command(name="refresh", usage="<channel> [seconds messages]")
    @message_doc("nhmoderation.help.nhmod_notice_refresh")
    async def nhmod_notice_refresh(
        self, ctx: commands.Context, channel: discord.TextChannel, seconds: int = None, messages: int = None
    ) -> None:
        require_notice_permissions(ctx.guild, channel, ctx.author)
        syntax = catalog_text("nhmoderation.notice_refresh.channel_seconds_messages", clean_prefix=ctx.clean_prefix, qualified_name=ctx.command.qualified_name)
        if seconds is None and messages is None:
            seconds, messages = await self.notices.refresh_settings(channel)
            suffix = f"\n{syntax}"
        else:
            if seconds is None or messages is None:
                raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.notice_refresh.enter_both_limits", syntax=syntax))
            await self.notices.set_refresh(channel, seconds, messages)
            suffix = ""
        unit = catalog_text("nhmoderation.notice_refresh.message") if messages == 1 else catalog_text("nhmoderation.notice_refresh.messages")
        await send_reply(ctx,
            catalog_text("nhmoderation.notice_refresh.s_or_whichever_comes_first", mention=channel.mention, seconds=seconds, messages=messages, unit=unit, suffix=suffix),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @nhmod_notice.command(name="clear", usage="<channel>")
    @message_doc("nhmoderation.help.nhmod_notice_clear")
    async def nhmod_notice_clear(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        require_notice_permissions(ctx.guild, channel, ctx.author)
        await self.notices.clear(channel)
        await send_reply(ctx, catalog_text("nhmoderation.notice_clear.notice_cleared_in", mention=channel.mention), allowed_mentions=discord.AllowedMentions.none())

    @nhmod.group(name="gallery", invoke_without_command=True)
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation.help.nhmod_gallery")
    async def nhmod_gallery(self, ctx: commands.Context) -> None:
        settings = self._galleries.get(ctx.guild.id, GallerySettings())
        listing = "\n".join(
            channel.mention if (channel := ctx.guild.get_channel(channel_id)) else catalog_text("nhmoderation.gallery.unavailable_channel", channel_id=channel_id)
            for channel_id in sorted(settings.channels)
        )
        role = settings.role_id
        fields = [
            (catalog_text("nhmoderation.gallery.gallery_channels"), page)
            for page in pagify(listing or catalog_text("nhmoderation.gallery.no_gallery_channels_configured"), page_length=MAX_FIELD_VALUE_LENGTH)
        ]
        fields.extend(
            [(catalog_text("nhmoderation.gallery.exempt_role"), catalog_text("nhmoderation.gallery", role=role) if role else catalog_text("nhmoderation.gallery.none")), (catalog_text("nhmoderation.gallery.deletion_delay"), catalog_text("nhmoderation.gallery.s", delay=settings.delay))]
        )
        await send_group_overview(ctx, extra_fields=fields)

    @nhmod_gallery.command(name="role", usage="[role|clear]")
    @message_doc("nhmoderation.help.nhmod_gallery_role")
    async def nhmod_gallery_role(
        self, ctx: commands.Context, *, role: Literal["clear"] | discord.Role = None
    ) -> None:
        if role is None:
            role_id = self._galleries.get(ctx.guild.id, GallerySettings()).role_id
            current = catalog_text("nhmoderation.gallery_role", role_id=role_id) if role_id else catalog_text("nhmoderation.gallery.none")
            await send_reply(ctx,
                catalog_text("nhmoderation.gallery_role.exempt_gallery_role_nhmod_gallery_role_role", current=current, clean_prefix=ctx.clean_prefix),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if role != "clear" and role.guild.id != ctx.guild.id:
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.gallery_role.choose_a_role_in_this_server"))
        role_id = None if role == "clear" else role.id
        await self._update_gallery(ctx.guild.id, lambda s: replace(s, role_id=role_id))
        current = catalog_text("nhmoderation.gallery.none") if role == "clear" else role.mention
        await send_reply(ctx,
            catalog_text("nhmoderation.gallery_role.exempt_gallery_role", role=current),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @nhmod_gallery.command(name="time")
    @message_doc("nhmoderation.help.nhmod_gallery_time")
    async def nhmod_gallery_time(self, ctx: commands.Context, seconds: int) -> None:
        if not 0 <= seconds <= MAX_GALLERY_DELAY_SECONDS:
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.gallery_time.use_a_delay_between_0_and_seconds", max_gallery_delay_seconds=MAX_GALLERY_DELAY_SECONDS))
        await self._update_gallery(ctx.guild.id, lambda s: replace(s, delay=seconds))
        await send_reply(ctx, catalog_text("nhmoderation.gallery_time.gallery_deletion_delay_s", seconds=seconds))

    @nhmod_gallery.command(name="add", usage="<channel or ID>")
    @message_doc("nhmoderation.help.nhmod_gallery_add")
    async def nhmod_gallery_add(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        if channel.guild.id != ctx.guild.id:
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.gallery_add.choose_a_text_channel_in_this_server"))
        if not available(self.bot, "message_content"):
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.gallery_add.i_need_access_to_message_content_to"))
        permissions = channel.permissions_for(ctx.guild.me)
        if not permissions.view_channel or not permissions.manage_messages:
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.gallery_add.i_need_view_channel_and_manage_messages"))
        await self._set_gallery_channel(ctx.guild, channel.id, enabled=True)
        await send_reply(ctx, catalog_text("nhmoderation.gallery_add.gallery_enabled_in", mention=channel.mention), allowed_mentions=discord.AllowedMentions.none())

    @nhmod_gallery.command(name="remove", usage="<channel or ID>")
    @message_doc("nhmoderation.help.nhmod_gallery_remove")
    async def nhmod_gallery_remove(self, ctx: commands.Context, channel: discord.TextChannel | int) -> None:
        if isinstance(channel, int):
            if channel not in self._galleries.get(ctx.guild.id, GallerySettings()).channels:
                raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.gallery_remove.that_id_is_not_a_gallery_in"))
            channel_id, label = channel, str(channel)
        else:
            if channel.guild.id != ctx.guild.id:
                raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.gallery_add.choose_a_text_channel_in_this_server"))
            channel_id, label = channel.id, channel.mention
        await self._set_gallery_channel(ctx.guild, channel_id, enabled=False)
        await send_reply(ctx, catalog_text("nhmoderation.gallery_remove.gallery_disabled_in", label=label), allowed_mentions=discord.AllowedMentions.none())

    async def _set_gallery_channel(self, guild: discord.Guild, channel_id: int, *, enabled: bool) -> None:
        await self._update_gallery(
            guild.id,
            lambda s: replace(s, channels=s.channels | {channel_id} if enabled else s.channels - {channel_id}),
        )

    async def _update_gallery(self, guild_id: int, update: Callable[[GallerySettings], GallerySettings]) -> None:
        async with self._gallery_lock:
            current = self._galleries.get(guild_id, GallerySettings())
            updated = update(current)
            if updated == current:
                return
            await self._settings_store.save_gallery(guild_id, updated)
            if updated == GallerySettings():
                self._galleries.pop(guild_id, None)
            else:
                self._galleries[guild_id] = updated

    @nhmod.group(name="reactions", invoke_without_command=True)
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation.help.nhmod_reactions")
    async def nhmod_reactions(self, ctx: commands.Context) -> None:
        settings = self._reaction_presets.get(ctx.guild.id, ReactionPresetSettings())
        fields = [
            (catalog_text("nhmoderation.reactions.status"), catalog_text("nhmoderation.reactions.on") if settings.enabled else catalog_text("nhmoderation.reactions.off")),
            (catalog_text("nhmoderation.reactions.channels"), str(len(settings.channels))),
            (catalog_text("nhmoderation.reactions.emojis"), str(len(settings.emojis))),
        ]
        await send_group_overview(ctx, extra_fields=fields, include_descendants=True)

    @nhmod_reactions.command(name="toggle", usage="[on|off]")
    @message_doc("nhmoderation.help.nhmod_reactions_toggle")
    async def nhmod_reactions_toggle(self, ctx: commands.Context, enabled: bool | None = None) -> None:
        if enabled is None:
            current = self._reaction_presets.get(ctx.guild.id, ReactionPresetSettings()).enabled
            state = catalog_text("nhmoderation.reactions.on") if current else catalog_text("nhmoderation.reactions.off")
            await send_reply(ctx,
                catalog_text("nhmoderation.reactions_toggle.automatic_reactions_are", state=state, clean_prefix=ctx.clean_prefix, qualified_name=ctx.command.qualified_name, usage=public_usage(ctx.command)),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await self._update_reactions(ctx.guild.id, lambda settings: replace(settings, enabled=enabled))
        settings = self._reaction_presets.get(ctx.guild.id, ReactionPresetSettings())
        if not enabled:
            await send_reply(ctx, catalog_text("nhmoderation.reactions_toggle.automatic_reactions_are_off"))
            return
        missing = []
        if not settings.channels:
            missing.append(catalog_text("nhmoderation.reactions_toggle.a_channel"))
        if not settings.emojis:
            missing.append(catalog_text("nhmoderation.reactions_toggle.an_emoji"))
        suffix = catalog_text("nhmoderation.reactions_toggle.but_add_before_messages_receive_reactions", missing=' and '.join(missing)) if missing else ""
        await send_reply(ctx, catalog_text("nhmoderation.reactions_toggle.automatic_reactions_are_on", suffix=suffix))

    @nhmod_reactions.group(name="channel", invoke_without_command=True)
    @message_doc("nhmoderation.help.nhmod_reactions_channel")
    async def nhmod_reactions_channel(self, ctx: commands.Context) -> None:
        listing = self._reaction_channel_listing(ctx.guild)
        fields = [
            (catalog_text("nhmoderation.reactions.channels"), page)
            for page in pagify(listing, page_length=MAX_FIELD_VALUE_LENGTH)
        ]
        await send_group_overview(ctx, extra_fields=fields)

    @nhmod_reactions_channel.command(name="add", usage="<channel or ID>")
    @message_doc("nhmoderation.help.nhmod_reactions_channel_add")
    async def nhmod_reactions_channel_add(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        if channel.guild.id != ctx.guild.id:
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.gallery_add.choose_a_text_channel_in_this_server"))
        if not can_seed_reactions(channel, ctx.guild.me):
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.reactions_channel_add.i_need_view_channel_read_message_history", mention=channel.mention))
        await self._set_reaction_channel(ctx.guild, channel.id, enabled=True)
        await send_reply(ctx,
            catalog_text("nhmoderation.reactions_channel_add.added", mention=channel.mention),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @nhmod_reactions_channel.command(name="remove", usage="<channel or ID>")
    @message_doc("nhmoderation.help.nhmod_reactions_channel_remove")
    async def nhmod_reactions_channel_remove(
        self, ctx: commands.Context, channel: discord.TextChannel | int
    ) -> None:
        if isinstance(channel, int):
            if channel not in self._reaction_presets.get(ctx.guild.id, ReactionPresetSettings()).channels:
                raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.reactions_channel_remove.that_channel_is_not_on_the_reaction"))
            channel_id, label = channel, str(channel)
        else:
            if channel.guild.id != ctx.guild.id:
                raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.gallery_add.choose_a_text_channel_in_this_server"))
            channel_id, label = channel.id, channel.mention
        await self._set_reaction_channel(ctx.guild, channel_id, enabled=False)
        await send_reply(ctx,
            catalog_text("nhmoderation.reactions_channel_remove.removed", label=label),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @nhmod_reactions.group(name="alert", invoke_without_command=True)
    @message_doc("nhmoderation.help.nhmod_reactions_alert")
    async def nhmod_reactions_alert(self, ctx: commands.Context) -> None:
        settings = self._reaction_presets.get(ctx.guild.id, ReactionPresetSettings())
        fields = [(catalog_text("nhmoderation.reactions_alert.threshold"), settings.alert_people)]
        private = channel_is_private(ctx.guild, ctx.channel)
        if private:
            destination = ctx.guild.get_channel(settings.alert_channel) if settings.alert_channel else None
            fields += [(catalog_text("nhmoderation.reactions_alert.alert_channel"), catalog_text("nhmoderation.reactions_alert", name=destination.name) if destination else catalog_text("nhmoderation.reactions_alert.not_configured")),
                       (catalog_text("nhmoderation.reactions_alert.flag_emoji"), settings.alert_emoji or catalog_text("nhmoderation.reactions_alert.not_configured"))]
        await send_group_overview(ctx, extra_fields=fields, private_fields=private)

    @nhmod_reactions_alert.command(name="threshold", usage="[count]")
    @message_doc("nhmoderation.help.nhmod_reactions_alert_threshold")
    async def nhmod_reactions_alert_threshold(self, ctx: commands.Context, count: int | None = None) -> None:
        if count is None:
            current = self._reaction_presets.get(ctx.guild.id, ReactionPresetSettings())
            await send_reply(ctx,
                catalog_text("nhmoderation.reactions_alert_threshold.alert_threshold", alert_people=current.alert_people, clean_prefix=ctx.clean_prefix, qualified_name=ctx.command.qualified_name, usage=public_usage(ctx.command)),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if count < 1:
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.reactions_alert_threshold.choose_a_threshold_of_at_least_1"))
        if count.bit_length() > SQLITE_INTEGER_BITS:
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.reactions_alert_threshold.that_threshold_is_too_large"))
        await self._update_reactions(ctx.guild.id, lambda settings: replace(settings, alert_threshold=count))
        current = self._reaction_presets.get(ctx.guild.id, ReactionPresetSettings())
        await send_reply(ctx, catalog_text("nhmoderation.reactions_alert_threshold.alert_threshold_alert_threshold_alert_people", alert_people=current.alert_people), allowed_mentions=discord.AllowedMentions.none())

    @nhmod_reactions_alert.command(name="channel", usage="<channel|clear>")
    @message_doc("nhmoderation.help.nhmod_reactions_alert_channel")
    async def nhmod_reactions_alert_channel(
        self, ctx: commands.Context, channel: Literal["clear"] | discord.TextChannel
    ) -> None:
        self._require_private_channel(ctx)
        if channel == "clear":
            await self._update_reactions(ctx.guild.id, lambda settings: replace(settings, alert_channel=None))
            await send_reply(ctx, catalog_text("nhmoderation.reactions_alert_channel.reaction_alerts_are_off"), allowed_mentions=discord.AllowedMentions.none())
            return
        if channel.guild.id != ctx.guild.id or not channel_is_private(ctx.guild, channel):
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.reactions_alert_channel.choose_a_private_text_channel_in_this"))
        permissions = channel.permissions_for(ctx.guild.me)
        if not (permissions.view_channel and permissions.send_messages):
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.reactions_alert_channel.i_need_view_channel_and_send_messages"))
        await self._update_reactions(ctx.guild.id, lambda settings: replace(settings, alert_channel=channel.id))
        await send_private_reply(ctx, catalog_text("nhmoderation.reactions_alert_channel.alert_channel", mention=channel.mention), allowed_mentions=discord.AllowedMentions.none())

    @nhmod_reactions_alert.command(name="emoji", usage="<emoji>")
    @message_doc("nhmoderation.help.nhmod_reactions_alert_emoji")
    async def nhmod_reactions_alert_emoji(self, ctx: commands.Context, emoji: str) -> None:
        order = parse_reaction_order(ctx.guild, emoji)
        if len(order) != 1:
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.reactions_alert_emoji.choose_one_flag_emoji"))
        await self._update_reactions(ctx.guild.id, lambda settings: replace(settings, alert_emoji=order[0]))
        await send_reply(ctx, catalog_text("nhmoderation.reactions_alert_emoji.flag_emoji", emoji=order[0]), allowed_mentions=discord.AllowedMentions.none())

    @nhmod_reactions.group(name="emoji", invoke_without_command=True)
    @message_doc("nhmoderation.help.nhmod_reactions_emoji")
    async def nhmod_reactions_emoji(self, ctx: commands.Context) -> None:
        fields = [
            (catalog_text("nhmoderation.reactions.emojis"), page)
            for page in pagify(self._reaction_emoji_listing(ctx.guild.id), page_length=MAX_FIELD_VALUE_LENGTH)
        ]
        await send_group_overview(ctx, extra_fields=fields)

    @nhmod_reactions_emoji.command(name="set", usage="<emoji...>")
    @message_doc("nhmoderation.help.nhmod_reactions_emoji_set")
    async def nhmod_reactions_emoji_set(self, ctx: commands.Context, *, emojis: str) -> None:
        order = parse_reaction_order(ctx.guild, emojis)
        await self._update_reactions(ctx.guild.id, lambda settings: replace(settings, emojis=order))
        await send_reply(ctx, catalog_text("nhmoderation.reactions_emoji_set.reaction_order", emojis=' '.join(order)), allowed_mentions=discord.AllowedMentions.none())

    @nhmod_reactions_emoji.command(name="list")
    @message_doc("nhmoderation.help.nhmod_reactions_emoji_list")
    async def nhmod_reactions_emoji_list(self, ctx: commands.Context) -> None:
        await send_reply(ctx,
            self._reaction_emoji_listing(ctx.guild.id),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @nhmod_reactions_emoji.command(name="clear")
    @message_doc("nhmoderation.help.nhmod_reactions_emoji_clear")
    async def nhmod_reactions_emoji_clear(self, ctx: commands.Context) -> None:
        await self._update_reactions(ctx.guild.id, lambda settings: replace(settings, emojis=()))
        await send_reply(ctx, catalog_text("nhmoderation.reactions_emoji_clear.reaction_list_cleared"))

    def _reaction_channel_listing(self, guild: discord.Guild) -> str:
        channels = self._reaction_presets.get(guild.id, ReactionPresetSettings()).channels
        return "\n".join(
            catalog_text("nhmoderation.reactions_alert", name=channel.name) if (channel := guild.get_channel(channel_id)) else catalog_text("nhmoderation.reaction_channel_listing.unavailable_channel")
            for channel_id in sorted(channels)
        ) or catalog_text("nhmoderation.reactions_alert.not_configured")

    def _reaction_emoji_listing(self, guild_id: int) -> str:
        emojis = self._reaction_presets.get(guild_id, ReactionPresetSettings()).emojis
        if not emojis:
            return catalog_text("nhmoderation.reaction_emoji_listing.no_emoji_configured")
        return " ".join(emojis)

    async def _clear_reaction_presets(self, guild_id: int) -> None:
        settings = self._reaction_presets.get(guild_id, ReactionPresetSettings())
        for channel_id in settings.channels:
            self._reaction_permission_notices.discard(channel_id)
        await self._update_reactions(guild_id, lambda _: ReactionPresetSettings())

    async def _set_reaction_channel(self, guild: discord.Guild, channel_id: int, *, enabled: bool) -> None:
        await self._update_reactions(
            guild.id,
            lambda settings: replace(
                settings,
                channels=settings.channels | {channel_id} if enabled else settings.channels - {channel_id},
            ),
        )
        if not enabled:
            self._reaction_permission_notices.discard(channel_id)

    async def _update_reactions(
        self,
        guild_id: int,
        update: Callable[[ReactionPresetSettings], ReactionPresetSettings],
    ) -> None:
        async with self._reaction_lock:
            current = self._reaction_presets.get(guild_id, ReactionPresetSettings())
            updated = update(current)
            if updated == current:
                return
            await self._settings_store.save_reaction_presets(guild_id, updated)
            if updated == ReactionPresetSettings():
                self._reaction_presets.pop(guild_id, None)
            else:
                self._reaction_presets[guild_id] = updated

    @commands.command(name="case", usage="<case_id>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation.help.case")
    async def case(self, ctx: commands.Context, *, case_id: str) -> None:
        self._require_private_channel(ctx)
        await self._show_case(ctx, case_id, deleted=False)

    async def _show_case(self, ctx, case_id: str, *, deleted: bool) -> None:
        detail = await self.history.case_detail(ctx.guild.id, _case_number(case_id), deleted=deleted)
        if not detail:
            raise commands.UserFeedbackCheckFailure(case_text("no_match" if deleted else "not_found"))
        for embed in case_messages.case_embeds(ctx, detail):
            await send_private_reply(ctx, embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="reason", usage="<case_id> <reason>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation.help.reason")
    async def reason(self, ctx: commands.Context, case_id: str, *, reason: str) -> None:
        self._require_private_channel(ctx)
        number = _case_number(case_id)
        reason = reason.strip()
        if not reason:
            raise commands.BadArgument(case_text("empty_reason"))
        case = await self.history.case_detail(ctx.guild.id, number)
        if not case:
            raise commands.UserFeedbackCheckFailure(case_text("not_found"))
        if case["status"] == "unresolved":
            raise commands.UserFeedbackCheckFailure(case_text("unlinked"))
        if case["case_number"] != number:
            raise commands.UserFeedbackCheckFailure(case_text(
                "use_original", prefix=ctx.clean_prefix, number=case["case_number"],
            ))
        if case["reason"] == reason:
            raise commands.UserFeedbackCheckFailure(case_text("unchanged"))
        if not await self.history.correct_reason(case, ctx.author.id, reason):
            raise commands.UserFeedbackCheckFailure(case_text("changed"))
        self.case_publications.wake()
        post = next((p for p in case["publications"] if p["number"] == number), None)
        if not post or not post["channel_id"] or not post["message_id"]:
            status = "reason_missing"
        elif post["channel_id"] != await self.transparency_channel_id(ctx.guild):
            status = "reason_paused"
        else:
            status = "reason_queued"
        await send_private_reply(
            ctx, case_text(status, number=number, prefix=ctx.clean_prefix),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @commands.command(name="read", usage="<user> [action]")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation.help.read")
    async def read(self, ctx: commands.Context, user: str, *, action: str = "") -> None:
        self._require_private_channel(ctx)
        if not user.isascii() or len(user) > MAX_MENTION_LENGTH:
            raise commands.BadArgument(catalog_text("shared.operational_support.invalid_user"))
        user_id = stored_user_id(user)
        if not 0 < user_id < 1 << SQLITE_INTEGER_BITS:
            raise commands.BadArgument(catalog_text("shared.operational_support.invalid_user"))
        action = action.strip().casefold()
        if action and action not in CASE_FILTERS:
            raise commands.BadArgument(case_text("invalid_filter"))
        rows = await self.history.member_cases(ctx.guild.id, user_id, action or None)
        lines = case_messages.history_lines(rows) if rows else [case_text("empty")]
        await self._send_case_lines(ctx, lines)

    @staticmethod
    async def _send_case_lines(ctx: commands.Context, lines) -> None:
        for page in case_messages.pack(lines):
            await send_private_reply(
                ctx, page, suppress_embeds=True, allowed_mentions=discord.AllowedMentions.none()
            )

    @commands.command(name="delcase", usage="<case_id> [reason]")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation.help.delcase")
    async def delcase(self, ctx: commands.Context, case_id: str, *, reason: str = "") -> None:
        self._require_private_channel(ctx)
        detail = await self.history.case_detail(ctx.guild.id, _case_number(case_id))
        if not detail:
            raise commands.UserFeedbackCheckFailure(case_text("not_found"))
        if detail["status"] == "active":
            key = {
                "warning": "active_warning", "smute": "active_mute",
                "ban": "active_ban", "tempban": "active_ban",
            }.get(detail["action"], "active")
            raise commands.UserFeedbackCheckFailure(case_text(key, prefix=ctx.clean_prefix))
        if detail["status"] not in {"completed", "lifted", "inactive"}:
            raise commands.UserFeedbackCheckFailure(case_text("unsafe"))
        prompt = case_text("confirm", number=detail["case_number"])
        if reason:
            prompt += "\n" + case_text("confirm_reason", reason=reason)
        view = DeleteCaseView(self, ctx, detail, reason or None)
        previews = list(case_messages.case_embeds(ctx, detail))
        if len(prompt) > case_messages.MESSAGE_LIMIT:
            previews.append(discord.Embed(description=prompt))
            prompt = None
        for embed in previews[:-1]:
            await send_private_reply(ctx, embed=embed, allowed_mentions=discord.AllowedMentions.none())
        view.prompt = await send_private_reply(
            ctx, prompt, embed=previews[-1], view=view, allowed_mentions=discord.AllowedMentions.none(),
        )

    @nhmod.group(name="history", invoke_without_command=True)
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation.help.nhmod_history")
    async def nhmod_history(self, ctx: commands.Context) -> None:
        self._require_private_channel(ctx)
        await send_group_overview(ctx)

    @nhmod_history.command(
        name="deleted", usage="[case_id]",
    )
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation.help.history_deleted")
    async def nhmod_history_deleted(self, ctx: commands.Context, *, case_id: str = "") -> None:
        self._require_private_channel(ctx)
        if case_id:
            await self._show_case(ctx, case_id, deleted=True)
            return
        rows = await self.history.deleted_cases(ctx.guild.id)
        lines = case_messages.deleted_lines(ctx, rows) if rows else [case_text("none_deleted")]
        await self._send_case_lines(ctx, lines)

    @nhmod_history.command(name="export")
    @message_doc("nhmoderation.help.nhmod_history_export")
    async def nhmod_history_export(self, ctx: commands.Context) -> None:
        self._require_private_channel(ctx)
        if not ctx.channel.permissions_for(ctx.guild.me).attach_files:
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.history_export.i_need_attach_files_in_this_channel"))
        honeypot = self.bot.get_cog("Honeypot")
        if honeypot is None:
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.history_export.load_honeypot_to_export_the_combined_moderation"))
        if self._history_export_lock.locked():
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.history_export.a_history_export_is_already_running_try"))
        async with self._history_export_lock:
            started_at = datetime.now(timezone.utc).isoformat()
            moderation = await self.history.export_history(ctx.guild.id)
            verification = await honeypot._joinwatch_verification.export_history(ctx.guild.id)
            joins = await honeypot._joinwatch_groups.read_history(ctx.guild)
            joins_read_at = datetime.now(timezone.utc).isoformat()
            detections = await asyncio.to_thread(honeypot._case_store.export_detection_history, ctx.guild.id)
            detections_read_at = datetime.now(timezone.utc).isoformat()
            manifest = {
                "schema_version": 1,
                "guild_id": str(ctx.guild.id),
                "started_at": started_at,
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "coverage": {
                    "moderation": moderation["coverage"],
                    "joinwatch": verification["coverage"],
                    "first_joins": {"sources": joins.get("sources", []), "complete": False},
                },
                "read_at": {
                    "moderation": moderation["read_at"],
                    "joinwatch": verification["coverage"].get("read_at"),
                    "first_joins": joins_read_at,
                    "detection_cases": detections_read_at,
                },
                "consistency": catalog_text("nhmoderation.history_export.independent_owner_snapshots_not_an_atomic_cross"),
                "labels": catalog_text("nhmoderation.history_export.captcha_success_is_not_a_verified_human"),
                "privacy": catalog_text("nhmoderation.history_export.downloaded_or_published_exports_aren_t_erased"),
            }
            datasets = {
                "moderation_observations": moderation["observations"],
                "moderation_actions": moderation["actions"],
                "joinwatch_incidents": verification["incidents"],
                "joinwatch_events": verification["events"],
                "detection_cases": detections,
                "first_joins": ({"user_id": str(uid), **record} for uid, record in joins.get("observations", {}).items()),
            }
            with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b") as output:
                try:
                    await asyncio.to_thread(
                        write_archive, output, manifest=manifest, datasets=datasets,
                        max_bytes=ctx.guild.filesize_limit,
                    )
                except ValueError as error:
                    raise commands.UserFeedbackCheckFailure(str(error)) from error
                with closing(discord.File(output, filename=f"moderation-history-{ctx.guild.id}.zip")) as attachment:
                    await send_private_reply(ctx, file=attachment, allowed_mentions=discord.AllowedMentions.none())
        await self._mark_operational_recovered(ctx.guild, "nhmod history export")

    @nhmod.command(name="status")
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation.help.nhmod_status")
    async def nhmod_status(self, ctx: commands.Context) -> None:
        self._require_private_channel(ctx)
        state = await self.history.status(ctx.guild.id)
        next_run = next_weekly_reconciliation(datetime.now(timezone.utc))
        running = ctx.guild.id in self._sync_tasks
        embed = discord.Embed(title=catalog_text("nhmoderation.status.nhmoderation_status"))
        embed.add_field(name=catalog_text("nhmoderation.status.migration"), value=state.migration_state, inline=False)
        embed.add_field(
            name=catalog_text("nhmoderation.status.historical_coverage_gap"),
            value=catalog_text("nhmoderation.status.possible") if state.historical_gap else catalog_text("nhmoderation.status.none_detected"),
            inline=False,
        )
        embed.add_field(name=catalog_text("nhmoderation.status.sync_running"), value=catalog_text("nhmoderation.status.yes") if running else catalog_text("nhmoderation.status.no"), inline=False)
        embed.add_field(
            name=catalog_text("nhmoderation.status.last_sync"),
            value=state.last_sync_at.isoformat() if state.last_sync_at else catalog_text("nhmoderation.status.never"),
            inline=False,
        )
        embed.add_field(
            name=catalog_text("nhmoderation.status.last_weekly_reconciliation"),
            value=(
                state.last_reconciliation_at.isoformat()
                if state.last_reconciliation_at
                else catalog_text("nhmoderation.status.never")
            ),
            inline=False,
        )
        embed.add_field(name=catalog_text("nhmoderation.status.next_weekly_reconciliation"), value=next_run.isoformat(), inline=False)
        await send_private_reply(ctx, embed=embed, allowed_mentions=discord.AllowedMentions.none())
        await self._mark_operational_recovered(ctx.guild, "nhmod status")

    @nhmod.group(name="filter", invoke_without_command=True)
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation.help.nhmod_filter")
    async def nhmod_filter(self, ctx: commands.Context) -> None:
        self._require_private_channel(ctx)
        await send_group_overview(
            ctx,
            lambda: self._send_filter_groups(ctx),
        )
        await self._mark_operational_recovered(ctx.guild, "nhmod filter")

    @nhmod_filter.command(name="add")
    @message_doc("nhmoderation.help.nhmod_filter_add")
    async def nhmod_filter_add(self, ctx: commands.Context, group: str, *, phrase: str) -> None:
        self._require_private_channel(ctx)
        normalized = phrase.strip().casefold()
        if not normalized:
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.filter_add.phrase_cannot_be_empty"))
        async with self._message_filter_lock:
            groups, name, settings = self._filter_group(ctx.guild.id, group)
            phrases = settings["phrases"]
            if normalized in phrases:
                raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.filter_add.that_phrase_is_already_configured"))
            phrases.append(normalized)
            await self._save_filter_groups(ctx.guild, groups)
        await self._send_filter_output(
            ctx,
            catalog_text("nhmoderation.filter_add.phrase_added_to", name=name, normalized=normalized),
            [],
        )
        await self._mark_operational_recovered(ctx.guild, "nhmod filter add")

    @nhmod_filter.command(name="remove")
    @message_doc("nhmoderation.help.nhmod_filter_remove")
    async def nhmod_filter_remove(self, ctx: commands.Context, group: str, *, phrase: str) -> None:
        self._require_private_channel(ctx)
        normalized = phrase.strip().casefold()
        if not normalized:
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.filter_add.phrase_cannot_be_empty"))
        async with self._message_filter_lock:
            groups, name, settings = self._filter_group(ctx.guild.id, group)
            phrases = settings["phrases"]
            if normalized not in phrases:
                raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.filter_remove.phrase_is_not_configured"))
            phrases.remove(normalized)
            await self._save_filter_groups(ctx.guild, groups)
        await self._send_filter_output(
            ctx,
            catalog_text("nhmoderation.filter_remove.phrase_removed_from", name=name, normalized=normalized),
            [],
        )
        await self._mark_operational_recovered(ctx.guild, "nhmod filter remove")

    @nhmod_filter.command(name="list")
    @message_doc("nhmoderation.help.nhmod_filter_list")
    async def nhmod_filter_list(self, ctx: commands.Context) -> None:
        self._require_private_channel(ctx)
        await self._send_filter_groups(ctx)
        await self._mark_operational_recovered(ctx.guild, "nhmod filter list")

    async def _send_filter_groups(self, ctx: commands.Context) -> None:
        groups = self._message_filter_groups.get(ctx.guild.id, {})
        if not groups:
            description = catalog_text("nhmoderation.send_filter_groups.no_message_filter_groups_are_configured")
            fields = []
        else:
            description = catalog_text("nhmoderation.send_filter_groups.each_group_controls_its_phrases_and_channels")
            content = "\n".join(
                catalog_text("nhmoderation.send_filter_groups.phrases", name=name, mode=settings['mode'], phrase_count=len(settings['phrases']))
                for name, settings in groups.items()
            )
            fields = [
                (
                    catalog_text("nhmoderation.send_filter_groups.configured_groups") if index == 0 else catalog_text("nhmoderation.send_filter_groups.configured_groups_continued"),
                    page,
                )
                for index, page in enumerate(
                    pagify(
                        content,
                        page_length=MAX_FIELD_VALUE_LENGTH,
                        delims=["\n"],
                    )
                )
            ]
        await self._send_filter_output(ctx, description, fields)

    @staticmethod
    def _filter_group_name(group: str) -> str:
        name = group.strip().casefold()
        if not name or len(name) > MAX_FILTER_GROUP_NAME_LENGTH or not all(c.isalnum() or c in "_-" for c in name):
            raise commands.UserFeedbackCheckFailure(
                catalog_text("nhmoderation.filter_group_name.group_names_must_contain_1_64_letters")
            )
        return name

    def _filter_group(self, guild_id: int, group: str):
        name = self._filter_group_name(group)
        groups = deepcopy(self._message_filter_groups.get(guild_id, {}))
        if name not in groups:
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.filter_group.filter_group_does_not_exist"))
        return groups, name, groups[name]

    async def _save_filter_groups(self, guild, groups) -> None:
        await self.config.guild(guild).set_raw("message_filter_groups", value=groups)
        self._message_filter_groups[guild.id] = groups

    @nhmod_filter.command(name="create")
    @message_doc("nhmoderation.help.nhmod_filter_create")
    async def nhmod_filter_create(self, ctx: commands.Context, group: str) -> None:
        self._require_private_channel(ctx)
        name = self._filter_group_name(group)
        async with self._message_filter_lock:
            groups = deepcopy(self._message_filter_groups.get(ctx.guild.id, {}))
            if name in groups:
                raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.filter_create.filter_group_already_exists"))
            groups[name] = {"phrases": [], "mode": "all", "channels": []}
            await self._save_filter_groups(ctx.guild, groups)
        await self._send_filter_output(ctx, catalog_text("nhmoderation.filter_create.group_created_mode_all", name=name), [])
        await self._mark_operational_recovered(ctx.guild, "nhmod filter create")

    @nhmod_filter.command(name="delete")
    @message_doc("nhmoderation.help.nhmod_filter_delete")
    async def nhmod_filter_delete(self, ctx: commands.Context, group: str) -> None:
        self._require_private_channel(ctx)
        async with self._message_filter_lock:
            groups, name, _ = self._filter_group(ctx.guild.id, group)
            del groups[name]
            await self._save_filter_groups(ctx.guild, groups)
        await self._send_filter_output(ctx, catalog_text("nhmoderation.filter_delete.group_deleted", name=name), [])
        await self._mark_operational_recovered(ctx.guild, "nhmod filter delete")

    @nhmod_filter.command(name="mode", usage="<group> <all|whitelist|blacklist>")
    @message_doc("nhmoderation.help.nhmod_filter_mode")
    async def nhmod_filter_mode(self, ctx: commands.Context, group: str, mode: str) -> None:
        self._require_private_channel(ctx)
        mode = mode.casefold()
        if mode not in {"all", "whitelist", "blacklist"}:
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.filter_mode.mode_must_be_all_whitelist_or_blacklist"))
        async with self._message_filter_lock:
            groups, name, settings = self._filter_group(ctx.guild.id, group)
            settings["mode"] = mode
            await self._save_filter_groups(ctx.guild, groups)
        await self._send_filter_output(ctx, catalog_text("nhmoderation.filter_mode.group_mode", name=name, mode=mode), [])
        await self._mark_operational_recovered(ctx.guild, "nhmod filter mode")

    @nhmod_filter.command(name="show")
    @message_doc("nhmoderation.help.nhmod_filter_show")
    async def nhmod_filter_show(self, ctx: commands.Context, group: str) -> None:
        self._require_private_channel(ctx)
        _, name, settings = self._filter_group(ctx.guild.id, group)
        channels = []
        for channel_id in settings["channels"]:
            channel = ctx.guild.get_channel_or_thread(channel_id)
            channels.append(catalog_text("nhmoderation.reactions_alert", name=channel.name) if channel else catalog_text("nhmoderation.reaction_channel_listing.unavailable_channel"))
        fields = []
        for title, content in (
            (catalog_text("nhmoderation.filter_show.phrases"), "\n".join(settings["phrases"]) or catalog_text("nhmoderation.reactions_alert.not_configured")),
            (catalog_text("nhmoderation.reactions.channels"), "\n".join(channels) or catalog_text("nhmoderation.reactions_alert.not_configured")),
        ):
            fields.extend((title, page) for page in pagify(content, page_length=MAX_FIELD_VALUE_LENGTH))
        await self._send_filter_output(
            ctx,
            catalog_text("nhmoderation.filter_show.group_mode_channel_rules_include_threads_and", name=name, mode=settings['mode']),
            fields,
        )

        await self._mark_operational_recovered(ctx.guild, "nhmod filter show")

    @nhmod_filter.group(name="channels", invoke_without_command=True)
    @message_doc("nhmoderation.help.nhmod_filter_channels")
    async def nhmod_filter_channels(self, ctx: commands.Context) -> None:
        self._require_private_channel(ctx)
        await send_group_overview(ctx, lambda: self._send_filter_groups(ctx))
        await self._mark_operational_recovered(ctx.guild, "nhmod filter channels")

    @nhmod_filter_channels.command(name="add", usage="<group> <channels...>")
    @message_doc("nhmoderation.help.nhmod_filter_channels_add")
    async def nhmod_filter_channels_add(
        self, ctx: commands.Context, group: str, *channels: discord.abc.GuildChannel | discord.Thread
    ) -> None:
        await self._change_filter_channels(ctx, group, channels, add=True)

    @nhmod_filter_channels.command(name="remove", usage="<group> <channels...>")
    @message_doc("nhmoderation.help.nhmod_filter_channels_remove")
    async def nhmod_filter_channels_remove(
        self, ctx: commands.Context, group: str, *channels: discord.abc.GuildChannel | discord.Thread
    ) -> None:
        await self._change_filter_channels(ctx, group, channels, add=False)

    async def _change_filter_channels(self, ctx, group, channels, *, add: bool) -> None:
        self._require_private_channel(ctx)
        if not channels:
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.change_filter_channels.provide_at_least_one_channel"))
        if any(channel.guild.id != ctx.guild.id or isinstance(channel, discord.CategoryChannel) for channel in channels):
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.change_filter_channels.choose_server_channels_or_threads_not_categories"))
        async with self._message_filter_lock:
            groups, name, settings = self._filter_group(ctx.guild.id, group)
            ids = {channel.id for channel in channels}
            current = set(settings["channels"])
            settings["channels"] = sorted(current | ids if add else current - ids)
            await self._save_filter_groups(ctx.guild, groups)
        await self._send_filter_output(ctx, catalog_text("nhmoderation.change_filter_channels.channel_list_updated_for_mode", name=name, mode=settings['mode']), [])
        action = "add" if add else "remove"
        await self._mark_operational_recovered(ctx.guild, f"nhmod filter channels {action}")

    @staticmethod
    async def _send_filter_output(
        ctx: commands.Context,
        description: str,
        fields: list[tuple[str, str]],
    ) -> None:
        for embed in overview_embeds(FILTER_CONFIG_EMBED_TITLE, description, fields):
            await send_private_reply(ctx,
                embed=embed,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    @nhmod.group(name="migrate", invoke_without_command=True)
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation.help.nhmod_migrate")
    async def nhmod_migrate(self, ctx: commands.Context) -> None:
        self._require_private_channel(ctx)
        await send_group_overview(ctx)
        await self._mark_operational_recovered(ctx.guild, "nhmod migrate")

    @nhmod_migrate.command(name="plan")
    @message_doc("nhmoderation.help.nhmod_migrate_plan")
    async def nhmod_migrate_plan(self, ctx: commands.Context) -> None:
        self._require_private_channel(ctx)
        permissions = ctx.guild.me.guild_permissions
        state = await self.history.status(ctx.guild.id)
        command = self.bot.get_command("banchart")
        owner = getattr(command, "cog", None)
        if command is None:
            command_status = catalog_text("nhmoderation.migrate_plan.not_registered")
        elif owner is self:
            command_status = catalog_text("nhmoderation.migrate_plan.ready")
        else:
            owner_name = getattr(owner, "qualified_name", None) or type(owner).__name__
            command_status = catalog_text("nhmoderation.migrate_plan.conflict_with", owner_name=owner_name)
        lines = [
            catalog_text("nhmoderation.migrate_plan.migration", migration_state=state.migration_state),
            catalog_text("nhmoderation.migrate_plan.database_ready"),
            (
                catalog_text("nhmoderation.migrate_plan.discord_audit_history_ready")
                if permissions.view_audit_log
                else catalog_text("nhmoderation.migrate_plan.discord_audit_history_missing_view_audit_log")
            ),
            (
                catalog_text("nhmoderation.migrate_plan.active_ban_snapshot_ready")
                if permissions.ban_members
                else catalog_text("nhmoderation.migrate_plan.active_ban_snapshot_missing_ban_members")
            ),
            (
                catalog_text("nhmoderation.migrate_plan.red_modlog_ready")
                if callable(getattr(modlog, "get_all_cases", None))
                else catalog_text("nhmoderation.migrate_plan.red_modlog_unavailable")
            ),
            catalog_text("nhmoderation.migrate_plan.banchart_command", command_status=command_status),
        ]
        await send_private_reply(ctx, "\n".join(lines), allowed_mentions=discord.AllowedMentions.none())
        await self._mark_operational_recovered(ctx.guild, "nhmod migrate plan")

    @nhmod_migrate.command(name="run")
    @message_doc("nhmoderation.help.nhmod_migrate_run")
    async def nhmod_migrate_run(self, ctx: commands.Context) -> None:
        self._require_private_channel(ctx)
        state = await self.history.status(ctx.guild.id)
        if state.migration_state == "complete":
            await send_private_reply(ctx,
                catalog_text("nhmoderation.migrate_run.initial_migration_is_already_complete"),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await self._mark_operational_recovered(ctx.guild, "nhmod migrate run")
            return
        await send_private_reply(ctx,
            catalog_text("nhmoderation.migrate_run.migration_started_i_ll_post_the_result"),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        log.info("NHModeration initial migration started for guild %s", ctx.guild.id)
        report = await self._run_sync(ctx.guild, SyncMode.INITIAL)
        log.info(
            "NHModeration initial migration completed for guild %s with %s new observations",
            ctx.guild.id,
            report.inserted_observations,
        )
        await send_private_reply(ctx,
            catalog_text("nhmoderation.migrate_run.migration_complete_imported_new_observations", inserted_observations=report.inserted_observations),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await self._mark_operational_recovered(ctx.guild, "nhmod migrate run")

    @nhmod.command(name="sync")
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation.help.nhmod_sync")
    async def nhmod_sync(self, ctx: commands.Context) -> None:
        self._require_private_channel(ctx)
        report = await self._run_sync(ctx.guild, SyncMode.INCREMENTAL)
        await send_private_reply(ctx,
            catalog_text("nhmoderation.sync.synchronization_complete_imported_new_observations", inserted_observations=report.inserted_observations),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await self._mark_operational_recovered(ctx.guild, "nhmod sync")

    @nhmod.command(name="repair", usage="[confirm]")
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation.help.nhmod_repair")
    async def nhmod_repair(
        self, ctx: commands.Context, confirmation: str | None = None
    ) -> None:
        self._require_private_channel(ctx)
        if confirmation != "confirm":
            raise commands.UserFeedbackCheckFailure(
                catalog_text("nhmoderation.repair.repair_reads_all_available_sources_and_the", clean_prefix=ctx.clean_prefix)
            )
        report = await self._run_sync(ctx.guild, SyncMode.REPAIR)
        await send_private_reply(ctx,
            catalog_text("nhmoderation.repair.repair_complete_imported_new_observations", inserted_observations=report.inserted_observations),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await self._mark_operational_recovered(ctx.guild, "nhmod repair")
