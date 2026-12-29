from __future__ import annotations

import asyncio
import logging
import re
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from contextlib import closing
from copy import copy, deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import cached_property
from http import HTTPStatus
from time import time
from typing import Any, Literal
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

import discord
from redbot.core import Config, commands, modlog
from redbot.core.bot import Red
from redbot.core.data_manager import cog_data_path
from redbot.core.utils.chat_formatting import pagify

from NHCogs.approved_guilds import add_persistent_view, approved_guilds
from NHCogs.command_reply import expire_message, send_private_reply, send_reply
from NHCogs.discord_admission import DeletionReason, Priority, for_bot
from NHCogs.messages import count_message, message_doc, users_message, with_problem_counts
from NHCogs.messages import message as catalog_text
from NHCogs.storage import close_sqlite_async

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
from ..role_hierarchy import require_role_below_member
from ..settings_store import GallerySettings, ReactionPresetSettings, resolve_settings_store
from . import (
    case_messages,
    mute_commands,
    mute_roles,
    profiles,
    reaction_review,
    reactions,
    removal_commands,
)
from . import cleanup as cleanup_operations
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
from .cleanup_inputs import RawMessageId, parse_after_arguments, parse_before_arguments
from .command_inputs import parse_banchart_arguments
from .history import CASE_FILTERS, NHModerationHistory
from .history_export import write_archive
from .models import ROLE_SANCTIONS, BanChartQuery, ModerationObservation
from .notices import MAX_NOTICE_LENGTH, ChannelNotices, NoticePreview, require_notice_permissions
from .profile_store import ProfileStore
from .reactions import (
    add_preset_reactions,
    can_seed_reactions,
    emoji_key,
    parse_alert_emoji,
    parse_reaction_order,
    reached_alert_threshold,
)
from .reports import Reports, report_channel_private, report_channel_ready, report_text
from .sanctions import Sanctions, VoiceActionIncomplete, warning_arguments
from .synchronization import (
    ModerationSynchronizer,
    SyncMode,
    audit_observation,
    modlog_observation,
    next_weekly_reconciliation,
    snowflake_boundary,
)

log = logging.getLogger("red.NHModeration")
SQLITE_INTEGER_BITS = 63
MAX_MENTION_LENGTH = 24
CASE_COMMANDS = {
    "case", "read", "delcase", "reason", "warn", "warnflags", "masswarn", "unwarn", "mywarnings", "duration",
    "mute", "unmute", "voicemute", "voiceunmute", "voiceban", "voiceunban", "mutes", "userinfo", "names",
    *removal_commands.REMOVAL_COMMANDS,
}
UNKNOWN_EMOJI_ERROR = 10014
AUDIT_BATCH_SIZE = 100
# The phrase filter uses this exact title to exempt the bot's configuration output
FILTER_CONFIG_EMBED_TITLE = catalog_text("nhmoderation.nhmoderation.message_filter")
MAX_FILTER_GROUP_NAME_LENGTH = 64
MAX_GALLERY_DELAY_SECONDS = 3600
REACTION_ALERT_WINDOW = timedelta(days=3)
REACTION_ALERT_CLEANUP_SECONDS = 3600
GALLERY_URL = re.compile(r"https?://\S+", re.IGNORECASE)
GALLERY_EXTENSIONS = {"jpg", "jpeg", "tiff", "png", "gif", "bmp", "mp4", "mov", "webm", "avi", "mkv", "webp"}


def first_active_message_id() -> int:
    # All Discord IDs from the millisecond exactly 72 hours ago have expired
    return snowflake_boundary(datetime.now(timezone.utc) - REACTION_ALERT_WINDOW + timedelta(milliseconds=1))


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
                "report_channel_id": None,
                "repost_notice_channel": None,
                **{spec.setting: None for spec in ROLE_SANCTIONS.values()},
                "shadowban_exceptions": [],
                "shadowban_sync_role_id": None,
                "shadowban_view_allows": {},
                "mute_duration_seconds": mute_commands.DEFAULT_MUTE_DURATION_SECONDS,
                **removal_commands.SETTING_DEFAULTS,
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
        self.cases_active = False
        self.sanctions = Sanctions(self)
        self.profiles = ProfileStore(self.history.database)
        self.reports = Reports(self, self.history.database)
        self._mute_role_locks: dict[int, asyncio.Lock] = {}
        self._expiry_task: asyncio.Task | None = None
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
        self._repost_deadlines = self._settings_store.namespace("NHModeration.reposts")
        self._reaction_presets: dict[int, ReactionPresetSettings] = {}
        self._reaction_review_view = None
        self._reaction_cleanup_task: asyncio.Task[None] | None = None
        self._reaction_reviews = WeakValueDictionary()
        self._reaction_lock = asyncio.Lock()
        self._reaction_permission_notices: set[int] = set()
        self._pending_reaction_checks: dict[tuple[int, bool], bool] = {}
        self._message_filter_groups: dict[int, dict[str, dict]] = {}
        self._message_filter_lock = asyncio.Lock()
        self._history_export_lock = asyncio.Lock()

    async def cog_load(self) -> None:
        self.history.database.open()
        await self.history.initialize()
        # Red binds prefix commands after cog_load. Keep case activation atomic at cutover.
        imported = bool(self.history.imported_guilds)
        self.cases_active = imported and not any(self.bot.get_command(name) for name in CASE_COMMANDS)
        if imported and not self.cases_active:
            log.warning("Case commands unavailable until conflicting commands are unloaded and NHCogs reloads")
        reports_active = imported and not self.bot.get_command("report")
        hidden = set() if self.cases_active else set(CASE_COMMANDS)
        if not reports_active:
            hidden.add("report")
        self.__cog_commands__ = tuple(
            cmd for cmd in self._registered_commands if cmd.qualified_name not in hidden
        )
        await self._settings_store.initialize()
        await self._settings_store.prune_reaction_alerts(first_active_message_id())
        await self.config.migrate_from_red_config(self._legacy_config, merge_existing=True)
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
        self._reaction_cleanup_task = asyncio.create_task(
            self._prune_reaction_alerts(), name="nhmoderation-reaction-cleanup"
        )
        self._startup_task = asyncio.create_task(
            self._startup_catchup(), name="nhmoderation-startup-catchup"
        )
        self._audit_invites_task = asyncio.create_task(
            self.audit.refresh_invites(), name="nhmoderation-audit-invites"
        )
        await self.audit.start_delivery()
        if reports_active:
            await self.reports.start()
        if self.cases_active:
            self._reaction_review_view = reaction_review.ReactionAlertView()
            add_persistent_view(self.bot, self._reaction_review_view)
            self._expiry_task = asyncio.create_task(self.sanctions.run(), name="nhmoderation-expiry")
            self._publication_task = asyncio.create_task(
                self.case_publications.run(), name="nhmoderation-case-publications"
            )

    async def cog_unload(self) -> None:
        try:
            await self._stop_workers()
        finally:
            await close_sqlite_async(self.history.database.close)

    async def _stop_workers(self) -> None:
        self.cases_active = False
        if self._reaction_review_view:
            self._reaction_review_view.stop()
            self._reaction_review_view = None
        self.sanctions.events.clear()
        await self.reports.stop()
        await self.audit.stop_delivery()
        self.notices.cancel_pending()
        tasks = [
            task
            for task in (
                self._scheduler_task,
                self._reaction_cleanup_task,
                getattr(self, "_publication_task", None),
                self._expiry_task,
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
        self._reaction_cleanup_task = None
        self._publication_task = None
        self._expiry_task = None
        self._startup_task = None
        self._gateway_catchup_task = None
        self._audit_invites_task = None
        self._sync_tasks.clear()

    async def red_delete_data_for_user(self, *, requester: str, user_id: int) -> None:
        await self.history.delete_user_data(user_id, requester=requester)
        await self.reports.delete_user(user_id, requester=requester)
        await self.audit.outbox.io(self.audit.outbox.forget_user, user_id)
        if requester in {"owner", "discord_deleted_user"}:
            self.sanctions.forget_voice(target_id=user_id)
            for guild_id, settings in (await self.config.all_guilds()).items():
                for key in ("audit_ignored_users", "audit_ignored_moderators"):
                    if user_id in settings.get(key, ()):
                        scope = self.config.guild_from_id(int(guild_id))
                        async with getattr(scope, key)() as values:
                            values[:] = [item for item in values if item != user_id]

    @commands.Cog.listener("on_message")
    async def on_audit_delivery_receipt(self, message: discord.Message) -> None:
        if (self.cases_active and message.guild and self.bot.user and message.author.id == self.bot.user.id
                and str(message.nonce).startswith("nhc-")):
            await self.case_publications.receipt(message.guild.id, message.channel.id, str(message.nonce), message.id)
        if self.bot.user and await self.audit.outbox.confirm_message(message, self.bot.user.id):
            self.audit.publisher.wake()

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        self.sanctions.events.forget_guild(guild.id)
        self.sanctions.forget_voice(guild_id=guild.id)
        self.audit.forget_guild(guild.id)
        await self.audit.outbox.io(self.audit.outbox.forget_guild, guild.id)
        await self.history.delete_guild_data(guild.id)
        self.history.imported_guilds.discard(guild.id)
        await self.reports.delete_guild(guild.id)
        self._mute_role_locks.pop(guild.id, None)
        self.notices.forget_guild(guild.id)
        await self._update_gallery(guild.id, lambda _: GallerySettings())
        await self._clear_reaction_presets(guild.id)
        await self._settings_store.clear_reaction_alerts(guild.id)
        await self._repost_deadlines.guild(guild).clear()
        async with self._message_filter_lock:
            self._message_filter_groups.pop(guild.id, None)
            await self.config.guild(guild).clear()

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        await self.notices.clear(channel, deleted=True)
        scope = self.config.guild(channel.guild)
        if await scope.repost_notice_channel() == channel.id:
            await scope.repost_notice_channel.clear()
        await self.config.guild(channel.guild).clear_raw("shadowban_view_allows", channel.id)
        if channel.id in await self.config.guild(channel.guild).shadowban_exceptions():
            async with self.config.guild(channel.guild).shadowban_exceptions() as ids:
                if channel.id in ids:
                    ids.remove(channel.id)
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
        await self._delete_moderated_message(
            message, "delete message without gallery media", DeletionReason.GALLERY,
        )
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

    async def _prune_reaction_alerts(self) -> None:
        await self.bot.wait_until_red_ready()
        next_cleanup = time() + REACTION_ALERT_CLEANUP_SECONDS
        while True:
            try:
                await reactions.process_reposts(self, time())
                if time() >= next_cleanup:
                    await self._settings_store.prune_reaction_alerts(first_active_message_id())
                    next_cleanup = time() + REACTION_ALERT_CLEANUP_SECONDS
            except Exception:
                log.exception("Failed to process pending reaction alerts")
            await asyncio.sleep(15)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        settings = self._reaction_presets.get(payload.guild_id)
        if (not settings or not settings.enabled or payload.burst or payload.channel_id not in settings.channels
                or not settings.alert_channel or not (settings.alert_emoji or settings.repost_emoji)
                or (payload.member and payload.member.bot)):
            return
        token = emoji_key(str(payload.emoji))
        repost = settings.repost_emoji is not None and token == emoji_key(settings.repost_emoji)
        if not repost and (not settings.alert_emoji or token != emoji_key(settings.alert_emoji)):
            return
        if payload.message_id < first_active_message_id():
            return
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        # Coalesce simultaneous reactions only within the same alert type
        key = (payload.message_id, repost)
        if key in self._pending_reaction_checks:
            self._pending_reaction_checks[key] = True
            return
        try:
            while self._reaction_presets.get(guild.id) == settings:
                self._pending_reaction_checks[key] = False
                await self._check_reaction_alert(guild, payload, settings, repost=repost)
                if not self._pending_reaction_checks[key]:
                    break
        except discord.NotFound:
            pass
        except Exception as error:
            await self.report_operational_error(
                guild_id=guild.id, action="send reaction alert", error=error,
                channel_id=payload.channel_id, message_id=payload.message_id,
            )
        finally:
            self._pending_reaction_checks.pop(key, None)

    async def _check_reaction_alert(
        self, guild: discord.Guild, payload: discord.RawReactionActionEvent, settings: ReactionPresetSettings, *, repost: bool
    ) -> None:
        channel = guild.get_channel(payload.channel_id)
        if channel is None or await self._settings_store.has_reaction_alert(guild.id, payload.message_id, repost=repost):
            return
        if repost and await self._repost_deadlines.guild(guild).get_raw(payload.message_id, default=None):
            return
        message = await for_bot(self.bot).run(Priority.REPLY, channel.fetch_message, payload.message_id)
        threshold = settings.repost_threshold if repost else settings.alert_threshold
        if not reached_alert_threshold(message, str(payload.emoji), threshold):
            return
        if repost and await reactions.warn_repost_author(self, guild, settings, message):
            return
        await for_bot(self.bot).run_message(
            Priority.REPLY, settings.alert_channel, self._publish_reaction_alert,
            guild, settings, message, repost=repost,
        )

    async def _publish_reaction_alert(self, guild, settings, message, *, repost=False, delayed=None):
        def current():
            return self._reaction_presets.get(guild.id) == settings and (
                delayed is not None or message.id >= first_active_message_id()
            )

        if not current():
            return False
        destination = guild.get_channel(settings.alert_channel)
        if destination is None or not channel_is_private(guild, destination):
            return False
        counts = settings if delayed is None else replace(
            settings, repost_emoji=delayed["emoji"], repost_threshold=delayed["threshold"],
        )
        content = catalog_text(
            "nhmoderation.check_reaction_alert.repost" if repost else "nhmoderation.check_reaction_alert.flagged_a_message",
            alert_emoji=counts.repost_emoji if repost else counts.alert_emoji,
            alert_people=counts.repost_people if repost else counts.alert_people, jump_url=message.jump_url,
        )
        if not await self._settings_store.claim_reaction_alert(guild.id, message.id, repost=repost):
            return True
        if (not current()
                or guild.get_channel(settings.alert_channel) is not destination
                or not channel_is_private(guild, destination)):
            await self._settings_store.clear_reaction_alerts(guild.id, message.id, repost=repost)
            return False
        view = reaction_review.ReactionAlertView() if not repost and self.sanctions.enabled(guild.id) else None
        try:
            await destination.send(content, allowed_mentions=discord.AllowedMentions.none(), view=view)
            return True
        except discord.RateLimited:
            await self._settings_store.clear_reaction_alerts(guild.id, message.id, repost=repost)
            raise
        except discord.HTTPException as error:
            # A rejected request can be retried. An ambiguous delivery must not produce two alerts
            if HTTPStatus.BAD_REQUEST <= error.status < HTTPStatus.INTERNAL_SERVER_ERROR:
                await self._settings_store.clear_reaction_alerts(guild.id, message.id, repost=repost)
            raise
        finally:
            # One persistent view handles all flag alerts, including those sent before a restart
            if view:
                view.stop()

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
        if not self.reports.is_shortcut_source(after.id):
            await self.audit.message_edit(before, after)

    @commands.Cog.listener("on_raw_message_delete")
    async def on_audit_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        if not self.reports.is_shortcut_source(payload.message_id):
            await self.audit.message_delete(payload)

    @commands.Cog.listener("on_raw_bulk_message_delete")
    async def on_audit_bulk_delete(self, payload: discord.RawBulkMessageDeleteEvent) -> None:
        filtered = copy(payload)
        filtered.cached_messages = [
            message for message in payload.cached_messages if not self.reports.is_shortcut_source(message.id)
        ]
        await self.audit.bulk_delete(filtered)

    @commands.Cog.listener("on_audit_log_entry_create")
    async def on_case_entry(self, entry: discord.AuditLogEntry) -> None:
        await self.sanctions.events.observe_entry(entry)

    @commands.Cog.listener("on_member_update")
    async def on_case_member_update(self, before: discord.Member, after: discord.Member) -> None:
        await self.sanctions.events.member_update(before, after)

    @commands.Cog.listener("on_member_join")
    async def on_case_member_join(self, member: discord.Member) -> None:
        try:
            await self.sanctions.presence(member, joined=True)
        except Exception as error:
            await self._report_background_error(member.guild, "restore moderation roles", error)

    @commands.Cog.listener("on_member_remove")
    async def on_case_member_remove(self, member: discord.Member) -> None:
        await self.sanctions.presence(member, joined=False)

    @commands.Cog.listener("on_member_ban")
    async def on_case_member_ban(self, guild: discord.Guild, user: discord.User) -> None:
        await self.sanctions.events.member_ban(guild, user)

    @commands.Cog.listener("on_member_unban")
    async def on_case_member_unban(self, guild: discord.Guild, user: discord.User) -> None:
        await self.sanctions.events.member_unban(guild, user)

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
    async def protect_new_channel(self, channel: discord.abc.GuildChannel) -> None:
        await self._maintain_roles(channel.guild, channel)

    @commands.Cog.listener("on_cog_add")
    async def on_joinwatch_loaded(self, cog) -> None:
        if cog.qualified_name == "Honeypot" and self.bot.is_ready():
            for guild in approved_guilds(self.bot):
                await self.refresh_shadowban(guild)

    @commands.Cog.listener("on_guild_available")
    async def on_moderation_guild_available(self, guild: discord.Guild) -> None:
        if self.bot.is_ready():
            await self._reconcile_gateway_roles(guild)

    async def _reconcile_gateway_roles(self, guild):
        try:
            await self.sanctions.recover_returns(guild, "voicemute")
        except Exception as error:
            await self._report_background_error(guild, "recover voice mutes", error)
        await self._maintain_roles(guild)

    async def refresh_shadowban(self, guild) -> None:
        """Apply changes to the JoinWatch role or the CAPTCHA destination."""
        await self._maintain_roles(guild, shadow_only=True)

    async def _maintain_roles(self, guild, channel=None, *, shadow_only=False) -> None:
        try:
            if channel is None:
                async with self._mute_role_locks.setdefault(guild.id, asyncio.Lock()):
                    await mute_roles.maintain(self, guild, shadow_only=shadow_only)
            else:
                await mute_roles.maintain(self, guild, channel)
        except Exception as error:
            await self._report_background_error(guild, "maintain moderation permissions", error)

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
    async def on_voice_release(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState) -> None:
        if after.channel and before.channel != after.channel:
            await self.sanctions.resume_voice_release(member.guild, member.id)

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
        await self._delete_moderated_message(message, "delete filtered message", DeletionReason.FILTER)
        return True

    async def _delete_moderated_message(self, message: discord.Message, action: str, reason: DeletionReason) -> None:
        guild = message.guild
        if guild is None:
            return
        try:
            await for_bot(self.bot).delete_message(Priority.ENFORCEMENT, message, reason=reason)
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

    @cached_property
    def denial_cooldown(self) -> commands.CooldownMapping:
        return commands.CooldownMapping.from_cooldown(1, 10, commands.BucketType.user)

    async def cog_command_error(
        self, ctx: commands.Context, error: commands.CommandError
    ) -> None:
        command = ctx.command
        if command is not None and await removal_commands.reply_to_denied_command(self, ctx, error):
            return
        if (command is not None and command.qualified_name in removal_commands.REMOVAL_COMMANDS
                and isinstance(error, commands.UserInputError)):
            await removal_commands.send_command_usage(ctx, error)
            return
        if (
            command is not None
            and (
                command.qualified_name.startswith((
                    "nhmod audit ", "cleanup ", "nhmod reports ", "nhmod ban replies ", "nhmod mute voicereplies ",
                    "nhmod reactions alert ",
                ))
                or command.qualified_name in CASE_COMMANDS
                or command.qualified_name.startswith("nhmod shadowban ")
                or command.qualified_name == "nhmod mute makerole"
            )
            and isinstance(error, commands.MissingRequiredArgument)
        ):
            if command.qualified_name == "unwarn":
                await send_command_feedback(ctx, case_text("unwarn_usage", prefix=ctx.clean_prefix))
                return
            if command.qualified_name == "cleanup before":
                await send_command_feedback(ctx, catalog_text("cleanup.cog.before_usage", prefix=ctx.clean_prefix))
                return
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
        if guild.id in self.history.imported_guilds:
            # The frozen importer and live ledger already write observations atomically
            return []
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
        for guild in approved_guilds(self.bot):
            try:
                await self._claim_sticky_roles(guild)
            except Exception as error:
                await self._report_background_error(guild, "transfer sticky roles", error)
            await self._maintain_roles(guild)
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
        for guild in approved_guilds(self.bot):
            await self._reconcile_gateway_roles(guild)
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
            for guild in approved_guilds(self.bot):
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
        if guild is None or guild.id in self.history.imported_guilds:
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
            ctx, extra_fields=[
                (case_text("channel"), await self._transparency_name(ctx.guild)),
                *await removal_commands.setting_fields(self, ctx.guild, "ban_days", "invite_url"),
            ],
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
        if ctx.guild.id in self.history.imported_guilds:
            channel_id = await self.transparency_channel_id(ctx.guild)
            modlog_channel = ctx.guild.get_channel(channel_id) if channel_id else None
        else:
            try:
                modlog_channel = await modlog.get_modlog_channel(ctx.guild)
            except RuntimeError:
                modlog_channel = None
        lines = [
            catalog_text("audit.configuration.server", guild=discord.utils.escape_markdown(ctx.guild.name)),
            catalog_text("audit.configuration.transparency" if ctx.guild.id in self.history.imported_guilds
                         else "audit.configuration.modlog", channel=(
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
        fields = [
            (catalog_text("nhmoderation.reactions_alert.threshold"), settings.alert_people),
            (catalog_text("nhmoderation.reactions_alert.repost_threshold"), settings.repost_people),
        ]
        private = channel_is_private(ctx.guild, ctx.channel)
        if private:
            destination = ctx.guild.get_channel(settings.alert_channel) if settings.alert_channel else None
            unset = catalog_text("nhmoderation.reactions_alert.not_configured")
            fields += [
                (catalog_text("nhmoderation.reactions_alert.repost_channel"), await self._repost_channel_name(ctx.guild)),
                (catalog_text("nhmoderation.reactions_alert.alert_channel"),
                 catalog_text("nhmoderation.reactions_alert", name=destination.name) if destination else unset),
                (catalog_text("nhmoderation.reactions_alert.flag_emoji"), settings.alert_emoji or unset),
                (catalog_text("nhmoderation.reactions_alert.repost_emoji"), settings.repost_emoji or unset),
            ]
        await send_group_overview(ctx, extra_fields=fields, private_fields=private)

    @nhmod_reactions_alert.command(name="threshold", usage="[count]")
    @message_doc("nhmoderation.help.nhmod_reactions_alert_threshold")
    async def nhmod_reactions_alert_threshold(self, ctx: commands.Context, count: int | None = None) -> None:
        await self._alert_threshold(ctx, count, repost=False)

    @nhmod_reactions_alert.command(name="repost-threshold", usage="[count]")
    @message_doc("nhmoderation.help.nhmod_reactions_alert_repost_threshold")
    async def nhmod_reactions_alert_repost_threshold(self, ctx: commands.Context, count: int | None = None) -> None:
        await self._alert_threshold(ctx, count, repost=True)

    async def _alert_threshold(self, ctx, count: int | None, *, repost: bool) -> None:
        if count is not None:
            if count < 1:
                raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.reactions_alert_threshold.choose_a_threshold_of_at_least_1"))
            if count.bit_length() > SQLITE_INTEGER_BITS:
                raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.reactions_alert_threshold.that_threshold_is_too_large"))
            await self._update_reactions(
                ctx.guild.id, lambda settings: replace(settings, repost_threshold=count)
                if repost else replace(settings, alert_threshold=count),
            )
        current = self._reaction_presets.get(ctx.guild.id, ReactionPresetSettings())
        status = catalog_text(
            "nhmoderation.reactions_alert_threshold.repost" if repost else "nhmoderation.reactions_alert_threshold.flag",
            alert_people=current.repost_people if repost else current.alert_people,
        )
        if count is None:
            status = catalog_text(
                "nhmoderation.reactions_alert_threshold.usage", status=status, clean_prefix=ctx.clean_prefix,
                qualified_name=ctx.command.qualified_name, usage=public_usage(ctx.command),
            )
        await send_reply(ctx, status, allowed_mentions=discord.AllowedMentions.none())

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
        if channel.id == await self.config.guild(ctx.guild).repost_notice_channel():
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.repost_channel.invalid"))
        permissions = channel.permissions_for(ctx.guild.me)
        if not (permissions.view_channel and permissions.send_messages):
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.reactions_alert_channel.i_need_view_channel_and_send_messages"))
        await self._update_reactions(ctx.guild.id, lambda settings: replace(settings, alert_channel=channel.id))
        await send_private_reply(ctx, catalog_text("nhmoderation.reactions_alert_channel.alert_channel", mention=channel.mention), allowed_mentions=discord.AllowedMentions.none())

    @nhmod_reactions_alert.command(name="emoji", usage="<emoji>")
    @message_doc("nhmoderation.help.nhmod_reactions_alert_emoji")
    async def nhmod_reactions_alert_emoji(self, ctx: commands.Context, emoji: str) -> None:
        token = parse_alert_emoji(ctx.guild, emoji)
        await self._update_reactions(ctx.guild.id, lambda settings: replace(settings, alert_emoji=token))
        await send_reply(ctx, catalog_text("nhmoderation.reactions_alert_emoji.flag_emoji", emoji=token), allowed_mentions=discord.AllowedMentions.none())

    async def _repost_channel_name(self, guild):
        channel_id = await self.config.guild(guild).repost_notice_channel()
        channel = guild.get_channel(channel_id) if channel_id else None
        return (catalog_text("nhmoderation.reactions_alert", name=channel.name) if channel
                else catalog_text("nhmoderation.reactions_alert.not_configured"))

    @nhmod_reactions_alert.command(
        name="repost-channel", usage="<channel|clear>",
        extras={"read_help": catalog_text("nhmoderation.help.repost_channel_read")},
    )
    @message_doc("nhmoderation.help.repost_channel")
    async def nhmod_reactions_alert_repost_channel(
        self, ctx: commands.Context, *, channel: Literal["clear"] | discord.TextChannel = None,
    ) -> None:
        scope = self.config.guild(ctx.guild)
        if channel is None:
            reply = catalog_text(
                "nhmoderation.repost_channel.read", name=await self._repost_channel_name(ctx.guild),
                prefix=ctx.clean_prefix,
            )
        elif channel == "clear":
            await scope.repost_notice_channel.clear()
            reply = catalog_text("nhmoderation.repost_channel.off")
        else:
            settings = self._reaction_presets.get(ctx.guild.id, ReactionPresetSettings())
            if channel.guild.id != ctx.guild.id or channel.id == settings.alert_channel:
                raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.repost_channel.invalid"))
            permissions = channel.permissions_for(ctx.guild.me)
            if not (permissions.view_channel and permissions.send_messages):
                raise commands.UserFeedbackCheckFailure(
                    catalog_text("nhmoderation.reactions_alert_channel.i_need_view_channel_and_send_messages")
                )
            await scope.repost_notice_channel.set(channel.id)
            reply = catalog_text("nhmoderation.repost_channel.set", channel=channel.mention)
        await send_reply(ctx, reply, allowed_mentions=discord.AllowedMentions.none())

    @nhmod_reactions_alert.command(name="repost", usage="<emoji|clear>")
    @message_doc("nhmoderation.help.nhmod_reactions_alert_repost")
    async def nhmod_reactions_alert_repost(self, ctx: commands.Context, *, emoji: str) -> None:
        token = None if emoji == "clear" else parse_alert_emoji(ctx.guild, emoji)
        await self._update_reactions(ctx.guild.id, lambda settings: replace(settings, repost_emoji=token))
        reply = (catalog_text("nhmoderation.reactions_alert_repost.emoji", emoji=token)
                 if token else catalog_text("nhmoderation.reactions_alert_repost.off"))
        await send_reply(ctx, reply, allowed_mentions=discord.AllowedMentions.none())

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
            if (updated.alert_emoji and updated.repost_emoji
                    and emoji_key(updated.alert_emoji) == emoji_key(updated.repost_emoji)):
                raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.reactions_alert_emoji.conflict"))
            await self._settings_store.save_reaction_presets(guild_id, updated)
            if updated == ReactionPresetSettings():
                self._reaction_presets.pop(guild_id, None)
            else:
                self._reaction_presets[guild_id] = updated

    def disable_cleanup_commands(self) -> None:
        def without_cleanup(commands):
            return tuple(cmd for cmd in commands if cmd.qualified_name.split(" ", 1)[0] != "cleanup")

        self._registered_commands = without_cleanup(self._registered_commands)
        self.__cog_commands__ = without_cleanup(self.__cog_commands__)

    def enable_cleanup_commands(self) -> None:
        # Match Cog injection for the deferred group, including child checks and removal on unload.
        group = (self.cleanup, *self.cleanup.walk_commands())
        for command in group:
            command.cog = self
        self.bot.add_command(self.cleanup)
        self.__cog_commands__ += group
        self._registered_commands += group

    @commands.command(name="userinfo", usage="[member]", ignore_extra=False)
    @commands.guild_only()
    @commands.bot_has_permissions(embed_links=True)
    @message_doc("profiles.help.userinfo")
    async def userinfo(self, ctx: commands.Context, *, member: discord.Member | None = None) -> None:
        await send_reply(
            ctx, embed=profiles.userinfo_embed(ctx, member if member is not None else ctx.author),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @commands.command(name="names", usage="<member>", ignore_extra=False)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("profiles.help.names")
    async def names(self, ctx: commands.Context, *, member: discord.Member) -> None:
        histories = await self.profiles.histories(ctx.guild.id, member.id)
        await profiles.deliver_names(ctx, histories)

    @commands.Cog.listener()
    async def on_user_update(self, before: discord.User, after: discord.User) -> None:
        if not self.cases_active or (
            before.name == after.name and before.global_name == after.global_name
        ):
            return
        for guild in getattr(after, "mutual_guilds", ()):
            if self.sanctions.enabled(guild.id) and not await self.bot.cog_disabled_in_guild(self, guild):
                await self.profiles.record_user_update(before, after)
                return

    @commands.Cog.listener("on_member_update")
    async def on_profile_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if not self.cases_active or not before.nick or before.nick == after.nick:
            return
        guild = after.guild
        if self.sanctions.enabled(guild.id) and not await self.bot.cog_disabled_in_guild(self, guild):
            await self.profiles.record_member_update(before, after)

    @commands.group(name="cleanup", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("cleanup.help.cleanup")
    async def cleanup(self, ctx: commands.Context) -> None:
        await send_group_overview(ctx, title=catalog_text("cleanup.cog.overview"))

    @cleanup.command(name="messages", usage="<count>", ignore_extra=False)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("cleanup.help.cleanup_messages")
    async def cleanup_messages(self, ctx: commands.Context, count: int) -> None:
        await self._run_cleanup(ctx, cleanup_operations.cleanup_channel, count)

    @cleanup.command(name="user", usage="<user> <count>", ignore_extra=False)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("cleanup.help.cleanup_user")
    async def cleanup_user(
        self, ctx: commands.Context, user: discord.Member | commands.RawUserIdConverter, count: int
    ) -> None:
        await self._run_cleanup(ctx, cleanup_operations.cleanup_user, int(getattr(user, "id", user)), count)

    @cleanup.command(name="after", usage="[message_id] [delete_pinned]", ignore_extra=False)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("cleanup.help.cleanup_after")
    async def cleanup_after(self, ctx: commands.Context, *, arguments: str = "") -> None:
        boundary, delete_pinned = parse_after_arguments(ctx, arguments)
        await self._run_cleanup(ctx, cleanup_operations.cleanup_after, boundary, delete_pinned=delete_pinned)

    @cleanup.command(name="before", usage="[message_id] <count> [delete_pinned]", ignore_extra=False)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("cleanup.help.cleanup_before")
    async def cleanup_before(self, ctx: commands.Context, *, arguments: str) -> None:
        boundary, count, delete_pinned = parse_before_arguments(ctx, arguments)
        await self._run_cleanup(ctx, cleanup_operations.cleanup_before, boundary, count, delete_pinned=delete_pinned)

    @cleanup.command(name="between", usage="<older_id> <newer_id> [delete_pinned]", ignore_extra=False)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("cleanup.help.cleanup_between")
    async def cleanup_between(
        self, ctx: commands.Context, older_id: RawMessageId, newer_id: RawMessageId, delete_pinned: bool = False
    ) -> None:
        await self._run_cleanup(ctx, cleanup_operations.cleanup_between, older_id, newer_id, delete_pinned=delete_pinned)

    async def _run_cleanup(self, ctx: commands.Context, operation, *args, **kwargs) -> None:
        honeypot = self.bot.get_cog("Honeypot")
        if honeypot is None:
            raise commands.UserFeedbackCheckFailure(catalog_text("cleanup.cog.unavailable"))
        try:
            result = await operation(honeypot.message_registry, ctx, *args, **kwargs)
        except ValueError as error:
            raise commands.UserFeedbackCheckFailure(str(error)) from error
        confirmation = await send_reply(ctx, result.public_message, allowed_mentions=discord.AllowedMentions.none())
        expire_message(ctx.bot, confirmation, 10)

    @commands.command(name="report", ignore_extra=True)
    @commands.guild_only()
    @message_doc("nhmoderation_reports.help.report")
    async def report_shortcut(self, ctx: commands.Context) -> None:
        try:
            feedback = report_text(await self.reports.shortcut(ctx))
        except (discord.HTTPException, OSError, TimeoutError):
            feedback = report_text("dm_closed")
        await send_reply(ctx, feedback, allowed_mentions=discord.AllowedMentions.none())

    def _report_settings_channel(self, guild, channel, member):
        parent = channel.parent if isinstance(channel, discord.Thread) else channel
        if not report_channel_private(guild, parent):
            raise commands.UserFeedbackCheckFailure(report_text("config_private"))
        permissions = channel.permissions_for(member)
        if not permissions.view_channel or not permissions.manage_messages:
            raise commands.UserFeedbackCheckFailure(report_text("forbidden"))

    async def _reply_report_settings(self, ctx, content):
        async def live_member(member):
            channel = member.guild.get_channel_or_thread(ctx.channel.id)
            self._report_settings_channel(member.guild, channel, member)

        await send_private_reply(
            ctx, content, check_member=live_member, allowed_mentions=discord.AllowedMentions.none(),
        )

    @nhmod.group(name="reports", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_reports.help.reports")
    async def nhmod_reports(self, ctx: commands.Context) -> None:
        self._report_settings_channel(ctx.guild, ctx.channel, ctx.author)

        async def send_configuration():
            location = await self._report_channel_name(ctx.guild)
            blocked = await self.reports.store.io(self.reports.store.blocked, ctx.guild.id)
            content = f"**{report_text('config_destination')}**: {location}\n"
            content += f"**{report_text('config_count')}**: {len(blocked)}"
            await self._reply_report_settings(ctx, content)

        await send_group_overview(ctx, config_sender=send_configuration, private_fields=True)

    async def _report_channel_name(self, guild):
        channel_id = await self.config.guild(guild).report_channel_id()
        channel = guild.get_channel(channel_id) if channel_id is not None else None
        if channel is None:
            return report_text("config_unset")
        return f"#{discord.utils.escape_markdown(channel.name)}"

    @nhmod_reports.command(
        name="channel", usage="<channel|clear>", extras={"read_help": report_text("help.channel_read")},
    )
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_reports.help.channel")
    async def nhmod_reports_channel(
        self, ctx: commands.Context, *, channel: Literal["clear"] | discord.TextChannel = None,
    ) -> None:
        self._report_settings_channel(ctx.guild, ctx.channel, ctx.author)
        if channel is None:
            name = await self._report_channel_name(ctx.guild)
            content = f"**{report_text('config_destination')}** · {name}\n"
            content += report_text("channel_usage", prefix=ctx.clean_prefix)
        else:
            if channel != "clear" and (
                channel.guild.id != ctx.guild.id or not report_channel_ready(ctx.guild, channel)
            ):
                raise commands.UserFeedbackCheckFailure(report_text("bad_channel"))
            await self.config.guild(ctx.guild).report_channel_id.set(None if channel == "clear" else channel.id)
            content = (
                report_text("channel_cleared") if channel == "clear"
                else report_text("channel_set", channel=discord.utils.escape_markdown(channel.name))
            )
        await self._reply_report_settings(ctx, content)

    @staticmethod
    def _report_user_id(user):
        if len(user) > MAX_MENTION_LENGTH or not user.isascii():
            raise commands.UserFeedbackCheckFailure(report_text("invalid_user"))
        user_id = stored_user_id(user)
        if not 0 < user_id < 1 << SQLITE_INTEGER_BITS:
            raise commands.UserFeedbackCheckFailure(report_text("invalid_user"))
        return user_id

    @nhmod_reports.command(name="block", usage="<user> [reason]")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_reports.help.block")
    async def nhmod_reports_block(self, ctx: commands.Context, user: str, *, reason: str = "") -> None:
        self._report_settings_channel(ctx.guild, ctx.channel, ctx.author)
        user_id = self._report_user_id(user)
        changed = await self.reports.store.io(
            self.reports.store.set_block, ctx.guild.id, user_id, ctx.author.id,
            datetime.now(timezone.utc).timestamp(), block=True, reason=reason or None,
        )
        await self._reply_report_settings(ctx, report_text(
            "block_added" if changed else "block_exists", user=f"<@{user_id}>",
        ))

    @nhmod_reports.command(name="unblock", usage="<user>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_reports.help.unblock")
    async def nhmod_reports_unblock(self, ctx: commands.Context, user: str) -> None:
        self._report_settings_channel(ctx.guild, ctx.channel, ctx.author)
        user_id = self._report_user_id(user)
        changed = await self.reports.store.io(
            self.reports.store.set_block, ctx.guild.id, user_id, ctx.author.id,
            datetime.now(timezone.utc).timestamp(), block=False,
        )
        await self._reply_report_settings(ctx, report_text(
            "block_removed" if changed else "block_missing", user=f"<@{user_id}>",
        ))

    @nhmod_reports.command(name="blocked")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_reports.help.blocked")
    async def nhmod_reports_blocked(self, ctx: commands.Context) -> None:
        self._report_settings_channel(ctx.guild, ctx.channel, ctx.author)
        rows = await self.reports.store.io(self.reports.store.blocked, ctx.guild.id)
        if not rows:
            await self._reply_report_settings(ctx, report_text("block_empty"))
            return
        lines = (
            report_text("block_row", user=f"<@{row['user_id']}>", reason=row["reason"])
            if row["reason"] else f"<@{row['user_id']}>"
            for row in rows
        )
        for page in case_messages.pack(lines):
            await self._reply_report_settings(ctx, page)

    @commands.command(name="kick", usage="<member> [reason]")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("removal.help.kick")
    async def kick(self, ctx: commands.Context, member: str, *, reason: str = "") -> None:
        await removal_commands.run_removal(self, ctx, "kick", member, reason)

    @commands.command(name="ban", usage="<user> [days] [reason]")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("removal.help.ban")
    async def ban(self, ctx: commands.Context, user: str, *, arguments: str = "") -> None:
        await removal_commands.run_removal(self, ctx, "ban", user, arguments)

    @commands.command(name="massban", usage="<users...> [days] [reason]")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("removal.help.massban")
    async def massban(self, ctx: commands.Context, user: str, *, arguments: str = "") -> None:
        await removal_commands.run_massban(self, ctx, user, arguments)

    @commands.command(name="tempban", usage="<member> <duration> [days] [reason]")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("removal.help.tempban")
    async def tempban(self, ctx: commands.Context, member: str, duration: str, *, arguments: str = "") -> None:
        await removal_commands.run_removal(self, ctx, "tempban", member, arguments, duration=duration)

    @commands.command(name="unban", usage="<user_id> [reason]")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("removal.help.unban")
    async def unban(self, ctx: commands.Context, user_id: str, *, reason: str = "") -> None:
        await removal_commands.run_removal(self, ctx, "unban", user_id, reason)

    @nhmod.group(name="ban", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("removal.help.ban_group")
    async def nhmod_ban(self, ctx: commands.Context) -> None:
        self._require_private_channel(ctx)
        await send_group_overview(
            ctx, extra_fields=await removal_commands.setting_fields(self, ctx.guild, "ban_days", "ban_replies"),
            private_fields=True,
        )

    @nhmod_ban.command(
        name="days", usage="<days>", ignore_extra=False,
        extras={"read_help": catalog_text("removal.help.days_read")},
    )
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("removal.help.days_write")
    async def nhmod_ban_days(self, ctx: commands.Context, days: str = None) -> None:
        await removal_commands.configure_setting(self, ctx, "ban_days", days)

    @nhmod_ban.group(name="replies", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("removal.help.replies")
    async def nhmod_ban_replies(self, ctx: commands.Context) -> None:
        await removal_commands.show_replies(self, ctx, "ban")

    @nhmod_ban_replies.command(name="add", usage="<text>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("removal.help.replies_add")
    async def nhmod_ban_replies_add(self, ctx: commands.Context, *, text: str) -> None:
        await removal_commands.add_reply(self, ctx, "ban", text)

    @nhmod_ban_replies.command(name="remove", usage="<number>", ignore_extra=False)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("removal.help.replies_remove")
    async def nhmod_ban_replies_remove(self, ctx: commands.Context, number: int) -> None:
        await removal_commands.remove_reply(self, ctx, "ban", number)

    @nhmod.command(
        name="invite", usage="<url|clear>", ignore_extra=False,
        extras={"read_help": catalog_text("removal.help.invite_read")},
    )
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("removal.help.invite_write")
    async def nhmod_invite(self, ctx: commands.Context, url: str = None) -> None:
        await removal_commands.configure_setting(self, ctx, "invite_url", url)

    @nhmod.group(name="dm", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("removal.help.dm_group")
    async def nhmod_dm(self, ctx: commands.Context) -> None:
        self._require_private_channel(ctx)
        await send_group_overview(
            ctx, title=catalog_text("removal.dm_title"),
            extra_fields=await removal_commands.setting_fields(self, ctx.guild, "dm_enabled", "dm_showmoderator"),
            private_fields=True,
        )

    @nhmod_dm.command(
        name="enabled", usage="<true|false>", ignore_extra=False,
        extras={"read_help": catalog_text("removal.help.dm_enabled_read")},
    )
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("removal.help.dm_enabled_write")
    async def nhmod_dm_enabled(self, ctx: commands.Context, enabled: bool = None) -> None:
        await removal_commands.configure_setting(self, ctx, "dm_enabled", enabled)

    @nhmod_dm.command(
        name="showmoderator", usage="<true|false>", ignore_extra=False,
        extras={"read_help": catalog_text("removal.help.dm_showmoderator_read")},
    )
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("removal.help.dm_showmoderator_write")
    async def nhmod_dm_showmoderator(self, ctx: commands.Context, enabled: bool = None) -> None:
        await removal_commands.configure_setting(self, ctx, "dm_showmoderator", enabled)

    @commands.command(name="mute", usage="<users...> [time_and_reason]")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.mute")
    async def mute(
        self, ctx: commands.Context, first: mute_commands.MuteTarget,
        additional: commands.Greedy[commands.RawUserIdConverter], *, time_and_reason: str = "",
    ) -> None:
        try:
            duration, reason = mute_commands.parse_mute_arguments(time_and_reason)
            if duration is None:
                seconds = await self.config.guild(ctx.guild).get_raw(
                    "mute_duration_seconds", default=mute_commands.DEFAULT_MUTE_DURATION_SECONDS,
                )
                duration = timedelta(seconds=seconds)
        except (ValueError, OverflowError, OSError) as error:
            raise commands.BadArgument(mute_commands.text("invalid_duration")) from error
        await self._execute_role_sanctions(ctx, [first, *additional], "smute", reason=reason, duration=duration)

    @commands.command(name="unmute", usage="<users...> [reason]")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.unmute")
    async def unmute(
        self, ctx: commands.Context, first: mute_commands.MuteTarget,
        additional: commands.Greedy[commands.RawUserIdConverter], *, reason: str = "",
    ) -> None:
        await self._execute_role_sanctions(ctx, [first, *additional], "sunmute", reason=reason or None)

    @commands.command(name="voicemute", usage="<member> <duration> [reason]")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.voicemute")
    async def voicemute(
        self, ctx: commands.Context, member: mute_commands.MuteTarget, duration: str, *, reason: str = "",
    ) -> None:
        try:
            delay = mute_commands.parse_duration(duration)
        except (ValueError, OverflowError, OSError) as error:
            raise commands.BadArgument(mute_commands.text("invalid_duration")) from error
        await self._execute_voice_sanction(ctx, member, "voicemute", reason, duration=delay)

    @commands.command(name="voiceunmute", usage="<member> [reason]")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.voiceunmute")
    async def voiceunmute(self, ctx: commands.Context, member: mute_commands.MuteTarget, *, reason: str = "") -> None:
        await self._execute_voice_sanction(ctx, member, "voiceunmute", reason)

    @commands.command(name="voiceban", usage="<member> [reason]")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.voiceban")
    async def voiceban(self, ctx: commands.Context, member: mute_commands.MuteTarget, *, reason: str = "") -> None:
        await self._execute_voice_sanction(ctx, member, "voiceban", reason)

    @commands.command(name="voiceunban", usage="<member> [reason]")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.voiceunban")
    async def voiceunban(self, ctx: commands.Context, member: mute_commands.MuteTarget, *, reason: str = "") -> None:
        await self._execute_voice_sanction(ctx, member, "voiceunban", reason)

    async def _execute_voice_sanction(self, ctx, member, action, reason, *, duration=None) -> None:
        peers = await removal_commands.review_targets(self, ctx, (member.id,))
        if peers is None:
            return
        expires_at = mute_commands.deadline(duration, datetime.now(timezone.utc))
        try:
            await self.sanctions.execute(
                guild=ctx.guild, target=member, actor=ctx.author, action=action, reason=reason or None,
                expires_at=expires_at, confirmed_peers=peers, request_id=f"command:{ctx.message.id}:{member.id}",
            )
        except VoiceActionIncomplete as error:
            await send_reply(ctx, str(error), allowed_mentions=discord.AllowedMentions.none())
            return
        except commands.UserFeedbackCheckFailure as error:
            if channel_is_private(ctx.guild, ctx.channel):
                await self._send_case_lines(ctx, [str(error)])
            else:
                await send_reply(ctx, mute_commands.text("voice_failed"), allowed_mentions=discord.AllowedMentions.none())
            return
        await removal_commands.send_success(self, ctx, action)

    async def _execute_role_sanctions(self, ctx, users, action, *, reason, duration=None) -> None:
        private = channel_is_private(ctx.guild, ctx.channel)
        targets = {}
        for target in users:
            targets.setdefault(target if isinstance(target, int) else target.id, target)
        peers = await removal_commands.review_targets(self, ctx, targets)
        if peers is None:
            return
        start = datetime.now(timezone.utc) if peers else ctx.message.created_at
        expires_at = mute_commands.deadline(duration, start)
        details = []
        succeeded = 0
        for target_id, target in targets.items():
            try:
                member = await mute_commands.resolve_mute_target(ctx, target_id) if isinstance(target, int) else target
                case_number = await self.sanctions.execute(
                    guild=ctx.guild, target=member, actor=ctx.author, action=action, reason=reason,
                    expires_at=expires_at, confirmed_peers=peers, request_id=f"command:{ctx.message.id}:{member.id}",
                )
            except commands.UserFeedbackCheckFailure as error:
                if private:
                    details.append(mute_commands.text("target_failed", target=target, reason=str(error)))
                continue
            succeeded += 1
            if private:
                details.append(mute_commands.text("target_case", target=member, number=case_number))
        summary = users_message(f"nhmoderation_mutes.done.{action}", succeeded, len(targets))
        if private:
            await self._send_case_lines(ctx, [summary, *details])
        else:
            await send_reply(ctx, summary, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="mutes")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.mutes")
    async def mutes(self, ctx: commands.Context) -> None:
        self._require_private_channel(ctx)
        rows = await self.sanctions.active_mutes(ctx.guild.id)
        await self._send_case_lines(ctx, mute_commands.mute_lines(ctx, rows))

    @nhmod.group(name="mute", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.settings")
    async def nhmod_mute(self, ctx: commands.Context) -> None:
        self._require_private_channel(ctx)
        config = self.config.guild(ctx.guild)
        fields = [
            (mute_commands.text("role"), self._mute_role_name(ctx.guild, await config.get_raw("mute_role_id", default=None))),
            (mute_commands.text("voice_role"), self._mute_role_name(ctx.guild, await config.get_raw("voice_role_id", default=None))),
            (mute_commands.text("voice_mute_role"), self._mute_role_name(ctx.guild, await config.get_raw("voice_mute_role_id", default=None))),
            (mute_commands.text("duration"), mute_commands.duration_label(await config.get_raw(
                "mute_duration_seconds", default=mute_commands.DEFAULT_MUTE_DURATION_SECONDS,
            ))),
        ]
        await send_group_overview(ctx, extra_fields=fields, private_fields=True)

    @nhmod_mute.command(
        name="role", usage="<role>", extras={"read_usage": "", "read_help": mute_commands.text("help.read_role")},
        ignore_extra=False,
    )
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.role")
    async def nhmod_mute_role(self, ctx: commands.Context, role: discord.Role | None = None) -> None:
        self._require_private_channel(ctx)
        await self._mute_role_setting(ctx, "mute_role_id", "role", role)

    @nhmod_mute.command(
        name="voicerole", usage="<role|clear>",
        extras={"read_usage": "", "read_help": mute_commands.text("help.read_voice_role")},
        ignore_extra=False,
    )
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.voice_role")
    async def nhmod_mute_voicerole(
        self, ctx: commands.Context, role: Literal["clear"] | discord.Role | None = None,
    ) -> None:
        self._require_private_channel(ctx)
        await self._mute_role_setting(ctx, "voice_role_id", "voice_role", role)

    @nhmod_mute.command(
        name="voicemuterole", usage="<role|clear>",
        extras={"read_usage": "", "read_help": mute_commands.text("help.read_voice_mute_role")},
        ignore_extra=False,
    )
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.voice_mute_role")
    async def nhmod_mute_voicemuterole(
        self, ctx: commands.Context, role: Literal["clear"] | discord.Role | None = None,
    ) -> None:
        self._require_private_channel(ctx)
        await self._mute_role_setting(ctx, "voice_mute_role_id", "voice_mute_role", role)

    @nhmod_mute.group(name="voicereplies", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.voicereplies")
    async def nhmod_mute_voicereplies(self, ctx: commands.Context) -> None:
        await removal_commands.show_replies(self, ctx, "voiceban")

    @nhmod_mute_voicereplies.command(name="add", usage="<text>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.voicereplies_add")
    async def nhmod_mute_voicereplies_add(self, ctx: commands.Context, *, text: str) -> None:
        await removal_commands.add_reply(self, ctx, "voiceban", text)

    @nhmod_mute_voicereplies.command(name="remove", usage="<number>", ignore_extra=False)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("removal.help.replies_remove")
    async def nhmod_mute_voicereplies_remove(self, ctx: commands.Context, number: int) -> None:
        await removal_commands.remove_reply(self, ctx, "voiceban", number)

    async def sticky_role_ids(self, guild: discord.Guild, *, for_restore: bool = False) -> set[int]:
        """Reserve all moderation roles. Only untimed restores use NHMisc snapshots."""
        config = self.config.guild(guild)
        return {
            role_id for action, spec in ROLE_SANCTIONS.items()
            if not (for_restore and action == "voicemute")
            if (role_id := await config.get_raw(spec.setting, default=None)) is not None
        }

    async def _claim_sticky_roles(self, guild: discord.Guild) -> None:
        """Reconcile settings loaded from an offline import or an interrupted change."""
        misc = self.bot.get_cog("NHMisc")
        if misc is None or guild.unavailable or await self.bot.cog_disabled_in_guild(self, guild):
            return
        async with self._mute_role_locks.setdefault(guild.id, asyncio.Lock()):
            overlap = await self.sticky_role_ids(guild) & await misc.configured_sticky_role_ids(guild.id)
            moved = [role_id for role_id in sorted(overlap) if await misc.release_sticky_role(guild.id, role_id)]
        for role_id in moved:
            role = guild.get_role(role_id)
            name = discord.utils.escape_markdown(role.name) if role else str(role_id)
            await self._support.send_error_notice(guild.id, mute_commands.text("sticky_moved", role=name))

    async def _mute_role_setting(self, ctx, key, label, role) -> None:
        config = self.config.guild(ctx.guild)
        notice = None
        if role is None:
            value = self._mute_role_name(ctx.guild, await config.get_raw(key, default=None))
        else:
            if role != "clear" and (ctx.guild.me is None or not role.is_assignable()):
                raise commands.UserFeedbackCheckFailure(mute_commands.text("invalid_role"))
            if role != "clear":
                await require_role_below_member(self.bot, ctx.guild, ctx.author, role)
            role_id = None if role == "clear" else role.id
            async with self._mute_role_locks.setdefault(ctx.guild.id, asyncio.Lock()):
                if role_id is not None:
                    other_roles = {
                        await config.get_raw(spec.setting, default=None)
                        for spec in ROLE_SANCTIONS.values() if spec.setting != key
                    }
                    shadow, _ = await mute_roles.joinwatch_settings(self.bot, ctx.guild)
                    if role_id in other_roles or role_id == shadow:
                        raise commands.UserFeedbackCheckFailure(mute_commands.text("role_conflict"))
                await config.set_raw(key, value=role_id)
                value = self._mute_role_name(ctx.guild, role_id)
                if role_id is not None:
                    misc = self.bot.get_cog("NHMisc")
                    if misc is None and key != "voice_mute_role_id":
                        notice = mute_commands.text("sticky_unavailable")
                    elif misc is not None and await misc.release_sticky_role(ctx.guild.id, role_id):
                        notice = mute_commands.text("sticky_moved", role=value)
        await self._reply_mute_setting(ctx, label, value, changed=role is not None, notice=notice)

    @staticmethod
    def _mute_role_name(guild, role_id: int | None) -> str:
        role = guild.get_role(role_id) if role_id is not None else None
        if role is not None:
            return discord.utils.escape_markdown(role.name)
        return case_text("unset" if role_id is None else "unavailable")

    @nhmod_mute.command(
        name="duration", usage="<duration>",
        extras={"read_usage": "", "read_help": mute_commands.text("help.read_duration")},
    )
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.duration")
    async def nhmod_mute_duration(self, ctx: commands.Context, *, duration: str = "") -> None:
        self._require_private_channel(ctx)
        config = self.config.guild(ctx.guild)
        if duration:
            try:
                delta = mute_commands.parse_duration(duration)
                (ctx.message.created_at + delta).timestamp()
            except (ValueError, OverflowError) as error:
                raise commands.BadArgument(mute_commands.text("invalid_duration")) from error
            seconds = int(delta.total_seconds())
            await config.set_raw("mute_duration_seconds", value=seconds)
        else:
            seconds = await config.get_raw(
                "mute_duration_seconds", default=mute_commands.DEFAULT_MUTE_DURATION_SECONDS,
            )
        await self._reply_mute_setting(ctx, "duration", mute_commands.duration_label(seconds), changed=bool(duration))

    @staticmethod
    async def _reply_mute_setting(ctx, label, value, *, changed, notice=None) -> None:
        usage = f"{ctx.clean_prefix}{ctx.command.qualified_name} {public_usage(ctx.command)}"
        content = mute_commands.text(
            "setting_changed" if changed else "setting_read",
            label=mute_commands.text(label), value=value, usage=usage,
        )
        if notice:
            content += f"\n{notice}"
        await send_private_reply(ctx, content, allowed_mentions=discord.AllowedMentions.none())

    @nhmod_mute.command(name="makerole", usage="<name>")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.makerole")
    async def nhmod_mute_makerole(self, ctx: commands.Context, *, name: str) -> None:
        self._require_private_channel(ctx)
        name = name.strip()
        if not 1 <= len(name) <= mute_commands.MAX_ROLE_NAME_LENGTH:
            raise commands.BadArgument(
                mute_commands.text("role_name_length", maximum=mute_commands.MAX_ROLE_NAME_LENGTH),
            )
        guild = ctx.guild
        config = self.config.guild(guild)
        async with self._mute_role_locks.setdefault(guild.id, asyncio.Lock()):
            if await config.get_raw("mute_role_id", default=None) is not None:
                raise commands.UserFeedbackCheckFailure(mute_commands.text("makerole_guard"))
            role = await self._create_moderation_role(ctx, "smute", name)
            summary = mute_commands.text("role_created", role=discord.utils.escape_markdown(role.name))
            lines = await self._sync_mute_role(ctx, role, "smute")
        await self._send_case_lines(ctx, [summary, *lines])

    async def _create_moderation_role(self, ctx, action, name):
        guild = ctx.guild
        if guild.me is None or not guild.me.guild_permissions.manage_roles:
            raise commands.UserFeedbackCheckFailure(mute_commands.text("makerole_permission"))
        try:
            role = await for_bot(ctx.bot).run_scoped(
                Priority.REPLY, ("guild-roles", guild.id), guild.create_role,
                name=name, permissions=discord.Permissions.none(), reason=mute_commands.text("makerole_audit"),
            )
        except discord.HTTPException as error:
            raise commands.UserFeedbackCheckFailure(mute_commands.text("makerole_failed")) from error
        await self.config.guild(guild).set_raw(ROLE_SANCTIONS[action].setting, value=role.id)
        return role

    @nhmod_mute.command(name="setup", ignore_extra=False)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.setup")
    async def nhmod_mute_setup(self, ctx: commands.Context) -> None:
        self._require_private_channel(ctx)
        guild = ctx.guild
        lines = []
        async with self._mute_role_locks.setdefault(guild.id, asyncio.Lock()):
            roles, _, _ = await mute_roles.configured_roles(self, guild)
            for action in ROLE_SANCTIONS:
                role_id = roles[action]
                if role_id is None:
                    role = await self._create_moderation_role(ctx, action, mute_commands.text(f"name.{action}"))
                    lines.append(mute_commands.text("role_created", role=discord.utils.escape_markdown(role.name)))
                else:
                    role = guild.get_role(role_id)
                    if not role or not role.is_assignable() or list(roles.values()).count(role_id) > 1:
                        raise commands.UserFeedbackCheckFailure(mute_commands.text("invalid_role"))
                lines.extend(await self._sync_mute_role(ctx, role, action))
        await self._send_case_lines(ctx, lines)

    @nhmod_mute.command(name="sync", ignore_extra=False)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.sync")
    async def nhmod_mute_sync(self, ctx: commands.Context) -> None:
        await self._sync_configured_role(ctx, "smute")

    @nhmod_mute.command(name="voicesync", ignore_extra=False)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.voicesync")
    async def nhmod_mute_voicesync(self, ctx: commands.Context) -> None:
        await self._sync_configured_role(ctx, "voiceban")

    @nhmod_mute.command(name="voicemutesync", ignore_extra=False)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.voicemutesync")
    async def nhmod_mute_voicemutesync(self, ctx: commands.Context) -> None:
        await self._sync_configured_role(ctx, "voicemute")

    async def _sync_configured_role(self, ctx, action) -> None:
        self._require_private_channel(ctx)
        guild = ctx.guild
        key = ROLE_SANCTIONS[action].setting
        async with self._mute_role_locks.setdefault(guild.id, asyncio.Lock()):
            role_id = await self.config.guild(guild).get_raw(key, default=None)
            role = guild.get_role(role_id) if role_id is not None else None
            if role is None:
                error = {"smute": "missing_role", "voiceban": "missing_voice_role",
                         "voicemute": "missing_voice_mute_role"}[action]
                raise commands.UserFeedbackCheckFailure(mute_commands.text(error, prefix=ctx.clean_prefix))
            if role.is_default() or role.managed:
                raise commands.UserFeedbackCheckFailure(mute_commands.text("invalid_role"))
            lines = await self._sync_mute_role(ctx, role, action)
        await self._send_case_lines(ctx, lines)

    async def _sync_mute_role(self, ctx, role, action, *, exceptions=frozenset(), channel=None) -> list[str]:
        key = mute_roles.SYNC_KEYS[action]
        updated, failed = await mute_roles.sync_mute_overwrites(
            ctx.bot, ctx.guild, role, action=action, channel=channel, exceptions=exceptions,
            config=self.config.guild(ctx.guild), reason=mute_commands.text(f"{key}_audit"),
        )
        return [
            with_problem_counts(
                count_message(f"nhmoderation_mutes.{key}_result", updated),
                {"nhmoderation_mutes.sync_failures": len(failed)},
            ),
            *(mute_commands.text("sync_failed", channel=channel) for channel in failed),
        ]

    @nhmod.group(name="shadowban", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.shadowban")
    async def nhmod_shadowban(self, ctx: commands.Context) -> None:
        self._require_private_channel(ctx)
        role_id, captcha_id = await mute_roles.joinwatch_settings(self.bot, ctx.guild)
        captcha = ctx.guild.get_channel(captcha_id) if captcha_id else None
        exceptions = await self.config.guild(ctx.guild).shadowban_exceptions()
        fields = [
            (mute_commands.text("shadow_role"), self._mute_role_name(ctx.guild, role_id)),
            (mute_commands.text("captcha"), f"#{captcha.name}" if captcha else case_text("unset")),
            (mute_commands.text("exceptions"), str(len(exceptions))),
        ]
        if role_id and role_id != await self.config.guild(ctx.guild).shadowban_sync_role_id():
            fields.append((mute_commands.text("existing_channels"),
                           mute_commands.text("review_exceptions", prefix=ctx.clean_prefix)))
        await send_group_overview(ctx, extra_fields=fields, private_fields=True)

    @nhmod_shadowban.group(name="exceptions", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.exceptions")
    async def nhmod_shadowban_exceptions(self, ctx: commands.Context) -> None:
        self._require_private_channel(ctx)
        ids = await self.config.guild(ctx.guild).shadowban_exceptions()
        names = [f"#{channel.name}" for cid in ids if (channel := ctx.guild.get_channel(cid))]
        fields = [(mute_commands.text("exceptions"), name) for name in names or [case_text("unset")]]
        await send_group_overview(ctx, extra_fields=fields, private_fields=True)

    @nhmod_shadowban_exceptions.command(name="add", usage="<channel>", ignore_extra=False)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.exception_add")
    async def nhmod_shadowban_exceptions_add(self, ctx: commands.Context, channel: discord.abc.GuildChannel) -> None:
        await self._shadowban_exception(ctx, channel, add=True)

    @nhmod_shadowban_exceptions.command(name="remove", usage="<channel>", ignore_extra=False)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.exception_remove")
    async def nhmod_shadowban_exceptions_remove(self, ctx: commands.Context, channel: discord.abc.GuildChannel) -> None:
        await self._shadowban_exception(ctx, channel, add=False)

    async def _shadowban_exception(self, ctx, channel, *, add):
        self._require_private_channel(ctx)
        if (channel.guild.id != ctx.guild.id or isinstance(channel, discord.CategoryChannel)
                or not channel.permissions_for(ctx.author).view_channel):
            raise commands.BadArgument(mute_commands.text("invalid_exception"))
        async with self._mute_role_locks.setdefault(ctx.guild.id, asyncio.Lock()):
            role, captcha_id = await self._shadowban_role(ctx.guild)
            if add and channel.id == captcha_id:
                raise commands.BadArgument(mute_commands.text("captcha_automatic"))
            async with self.config.guild(ctx.guild).shadowban_exceptions() as ids:
                if add and channel.id not in ids:
                    ids.append(channel.id)
                elif not add and channel.id in ids:
                    ids.remove(channel.id)
            lines = await self._sync_mute_role(
                ctx, role, "shadowban", channel=channel, exceptions={channel.id} if add else {captcha_id},
            )
        label = "exception_added" if add else "exception_removed"
        await self._send_case_lines(ctx, [mute_commands.text(label, channel=channel.name), *lines])

    async def _shadowban_role(self, guild):
        role_id, captcha_id = await mute_roles.joinwatch_settings(self.bot, guild)
        role = guild.get_role(role_id) if role_id else None
        if not role or role.is_default() or role.managed:
            raise commands.UserFeedbackCheckFailure(mute_commands.text("missing_shadow_role"))
        if role.id in await self.sticky_role_ids(guild):
            raise commands.UserFeedbackCheckFailure(mute_commands.text("role_conflict"))
        return role, captcha_id

    @nhmod_shadowban.command(name="sync", ignore_extra=False)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation_mutes.help.shadowsync")
    async def nhmod_shadowban_sync(self, ctx: commands.Context) -> None:
        self._require_private_channel(ctx)
        async with self._mute_role_locks.setdefault(ctx.guild.id, asyncio.Lock()):
            role, captcha_id = await self._shadowban_role(ctx.guild)
            config = self.config.guild(ctx.guild)
            exceptions = await config.shadowban_exceptions()
            await config.shadowban_sync_role_id.set(role.id)
            lines = await self._sync_mute_role(ctx, role, "shadowban", exceptions={captcha_id, *exceptions})
        await self._send_case_lines(ctx, lines)

    @commands.command(name="warn", usage="<user> [points] [reason]")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation.help.warn")
    async def warn(self, ctx: commands.Context, user: str, *, arguments: str = "") -> None:
        points, reason = warning_arguments(arguments)
        user_id = removal_commands.parse_user_id(user)
        peers = await removal_commands.review_targets(self, ctx, (user_id,))
        if peers is None:
            return
        target = await removal_commands.resolve_target(ctx, user_id, "warning")
        number = await self.sanctions.execute(
            guild=ctx.guild, target=target, actor=ctx.author, action="warning", reason=reason,
            request_id=f"command:{ctx.message.id}:{user_id}", points=points, confirmed_peers=peers,
        )
        if channel_is_private(ctx.guild, ctx.channel):
            await send_private_reply(
                ctx, case_text("warned_private", number=number, points=points),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await send_reply(ctx, case_text("warned"), allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="masswarn", usage="<users...> [points] [reason]")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation.help.masswarn")
    async def masswarn(self, ctx: commands.Context, user: str, *, arguments: str = "") -> None:
        targets, arguments = removal_commands.parse_group_targets(user, arguments)
        points, reason = warning_arguments(arguments)
        peers = await removal_commands.review_targets(self, ctx, targets)
        if peers is None:
            return
        requests = {uid: f"command:{ctx.message.id}:{uid}" for uid in targets}
        number, count = await self.sanctions.warn_group(
            ctx.guild, ctx.author, requests, f"masswarn:{ctx.message.id}", reason, points=points,
            confirmed_peers=peers,
        )
        summary = users_message("nhmoderation.cases.group_result", count, len(targets))
        if number and channel_is_private(ctx.guild, ctx.channel):
            await send_private_reply(
                ctx, case_text("group_summary", number=number, summary=summary),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await send_reply(ctx, summary, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="warnflags", usage="[message_link] [reason]")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation.help.warnflags")
    async def warnflags(self, ctx: commands.Context, *, arguments: str = "") -> None:
        if not arguments.strip() and not ctx.message.reference:
            await send_command_feedback(ctx, reaction_review.text("usage", prefix=ctx.clean_prefix))
            return
        self._require_private_channel(ctx)
        await reaction_review.warnflags(self, ctx, arguments)

    @commands.command(name="unwarn", usage="<case_id> [user|all] [reason]")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation.help.unwarn")
    async def unwarn(self, ctx: commands.Context, case_id: str, *, reason: str = "") -> None:
        if not self.sanctions.enabled(ctx.guild.id):
            raise commands.UserFeedbackCheckFailure(case_text("not_ready"))
        number = _case_number(case_id)
        case = await self.history.case_detail(ctx.guild.id, number)
        if case and case.get("members"):
            if case["action"] != "warning":
                raise commands.UserFeedbackCheckFailure(case_text("not_warning"))
            if case["status"] != "active":
                raise commands.UserFeedbackCheckFailure(case_text("no_active"))
            parts = reason.split(maxsplit=1)
            if not parts:
                raise commands.UserFeedbackCheckFailure(case_text("group_unwarn", prefix=ctx.clean_prefix, number=number))
            if parts[0].lower() == "all":
                targets = [m["target_id"] for m in case["members"] if m["target_id"] and not m["lifted_event_id"]]
            else:
                targets = [removal_commands.parse_user_id(parts[0])]
            _, count = await self.sanctions.unwarn_group(ctx, number, targets, parts[1] if len(parts) > 1 else None)
        else:
            result = await self.sanctions.amend(ctx, number, "unwarned", reason.strip() or None)
            count = int(result is not None)
        if not count:
            return
        reply = case_text("revoked") if count == 1 else case_text("group_revoked", count=count)
        await send_reply(ctx, reply, allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="duration", usage="<case_id> <duration> [reason]")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation.help.duration")
    async def duration(self, ctx: commands.Context, case_id: str, duration: str, *, reason: str = "") -> None:
        self._require_private_channel(ctx)
        number = await self.sanctions.amend(ctx, _case_number(case_id), "duration", reason.strip() or None, duration)
        if number is None:
            return
        await send_private_reply(
            ctx, case_text("duration_saved", number=number), allowed_mentions=discord.AllowedMentions.none(),
        )

    @commands.command(name="mywarnings")
    @commands.guild_only()
    @message_doc("nhmoderation.help.mywarnings")
    async def mywarnings(self, ctx: commands.Context) -> None:
        if not self.sanctions.enabled(ctx.guild.id):
            raise commands.UserFeedbackCheckFailure(case_text("not_ready"))
        rows = await asyncio.to_thread(self.history.ledger.active, ctx.guild.id, "warning", ctx.author.id)
        gate = for_bot(self.bot)
        try:
            dm = await gate.run_scoped(Priority.REPLY, ("create-dm", ctx.author.id), ctx.author.create_dm)
            for page in case_messages.pack(case_messages.warning_lines(ctx.guild.name, rows)):
                await gate.send_message(
                    Priority.REPLY, dm, page, suppress_embeds=True, allowed_mentions=discord.AllowedMentions.none(),
                )
        except (discord.HTTPException, OSError, asyncio.TimeoutError):
            feedback = "my_failed"
        else:
            feedback = "my_sent"
        await send_reply(ctx, case_text(feedback), allowed_mentions=discord.AllowedMentions.none())

    @commands.command(name="case", usage="<case_id> [user]")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("nhmoderation.help.case")
    async def case(self, ctx: commands.Context, *, case_id: str) -> None:
        self._require_private_channel(ctx)
        parts = case_id.split(maxsplit=1)
        user_id = removal_commands.parse_user_id(parts[1]) if len(parts) > 1 else None
        await self._show_case(ctx, parts[0], deleted=False, user_id=user_id)

    async def _show_case(self, ctx, case_id: str, *, deleted: bool, user_id: int | None = None) -> None:
        detail = await self.history.case_detail(ctx.guild.id, _case_number(case_id), deleted=deleted)
        if not detail:
            raise commands.UserFeedbackCheckFailure(case_text("no_match" if deleted else "not_found"))
        if user_id is not None:
            detail = case_messages.for_member(detail, user_id)
            if detail is None:
                raise commands.UserFeedbackCheckFailure(case_text("not_found"))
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
        async with self.sanctions.lock(ctx.guild.id, case["target_id"]):
            if not await self.history.correct_reason(case, ctx.author.id, reason):
                raise commands.UserFeedbackCheckFailure(case_text("changed"))
        self.case_publications.wake()
        post = case_messages.original_post(case, number)
        pending_group = case.get("members") and post and post["state"] in ("creating", "sending", "uncertain")
        if not post or not post["channel_id"] or not (post["message_id"] or pending_group):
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
                "ban": "active_ban", "tempban": "active_ban", "hackban": "active_ban",
                "voiceban": "active_voiceban", "voicemute": "active_voicemute",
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
        embed.add_field(name=catalog_text("nhmoderation.status.sync_running"), value=catalog_text("nhmoderation.status.yes") if running else catalog_text("nhmoderation.status.no"), inline=False)
        for label, when in (
            (catalog_text("nhmoderation.status.last_sync"), state.last_sync_at),
            (catalog_text("nhmoderation.status.last_weekly_reconciliation"), state.last_reconciliation_at),
            (catalog_text("nhmoderation.status.next_weekly_reconciliation"), next_run),
        ):
            value = f"<t:{int(when.timestamp())}:f>" if when else catalog_text("nhmoderation.status.never")
            embed.add_field(name=label, value=value, inline=False)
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
