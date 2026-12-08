from __future__ import annotations

import asyncio
import logging
import re
import tempfile
from collections.abc import Awaitable, Callable, Sequence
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

from ..account_snapshot import account_snapshot
from ..command_feedback import respond_to_command_error
from ..command_overview import (
    MAX_FIELD_VALUE_LENGTH,
    channel_is_private,
    overview_embeds,
    public_usage,
    send_group_overview,
)
from ..gateway_capabilities import available
from ..operational_errors import OperationalFailure
from ..ranked_donut_chart import render_ranked_donut_chart
from ..settings_store import GallerySettings, ReactionPresetSettings, resolve_settings_store
from .command_inputs import parse_banchart_arguments
from .history import NHModerationHistory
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
AUDIT_BATCH_SIZE = 100
FILTER_CONFIG_EMBED_TITLE = "Message filter"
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


class NHModeration(commands.Cog):
    """Store moderation history, render charts, enforce message rules, and add automatic reactions"""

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
            },
        )
        database_path = cog_data_path(self) / "moderation.sqlite"
        self.history = NHModerationHistory(database_path)
        self._operational_errors = support.operational_errors
        self._synchronizer: ModerationSynchronizer | None = None
        self._scheduler_task: asyncio.Task[None] | None = None
        self._startup_task: asyncio.Task[None] | None = None
        self._gateway_catchup_task: asyncio.Task[None] | None = None
        self._sync_tasks: dict[int, asyncio.Task[Any]] = {}
        self._galleries: dict[int, GallerySettings] = {}
        self._gallery_lock = asyncio.Lock()
        self._gallery_waiters: set[asyncio.Task] = set()
        self.notices = ChannelNotices(self.config)
        self._reaction_presets: dict[int, ReactionPresetSettings] = {}
        self._reaction_lock = asyncio.Lock()
        self._reaction_permission_notices: set[int] = set()
        self._pending_reaction_checks: dict[int, bool] = {}
        self._message_filter_groups: dict[int, dict[str, dict]] = {}
        self._message_filter_lock = asyncio.Lock()
        self._history_export_lock = asyncio.Lock()

    async def cog_load(self) -> None:
        await self.history.initialize()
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

    async def cog_unload(self) -> None:
        self.notices.cancel_pending()
        tasks = [
            task
            for task in (
                self._scheduler_task,
                self._startup_task,
                self._gateway_catchup_task,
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
        self._startup_task = None
        self._gateway_catchup_task = None
        self._sync_tasks.clear()

    async def red_delete_data_for_user(self, *, requester: str, user_id: int) -> None:
        await self.history.delete_user_data(user_id, requester=requester)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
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
            await add_preset_reactions(message, settings.emojis, self._reaction_permission_notices)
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
                await self._check_reaction_alert(guild, payload, settings)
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
        self, guild: discord.Guild, payload: discord.RawReactionActionEvent, settings: ReactionPresetSettings
    ) -> None:
        channel = guild.get_channel(payload.channel_id)
        if channel is None or await self._settings_store.has_reaction_alert(guild.id, payload.message_id):
            return
        message = await channel.fetch_message(payload.message_id)
        if not await reached_alert_threshold(message, settings.alert_emoji, settings.alert_threshold):
            return
        if self._reaction_presets.get(guild.id) != settings:
            return
        destination = guild.get_channel(settings.alert_channel)
        if destination is None or not channel_is_private(guild, destination):
            return
        if not await self._settings_store.claim_reaction_alert(guild.id, message.id):
            return
        try:
            await destination.send(
                f"{settings.alert_emoji} {settings.alert_people} flagged a message {message.jump_url}",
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
            await message.delete()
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
        async for entry in guild.audit_logs(
            limit=None,
            action=audit_action,
            after=after,
            oldest_first=True,
        ):
            pending.append(entry)
            if len(pending) >= AUDIT_BATCH_SIZE:
                await on_batch(tuple(pending))
                pending.clear()
        return pending

    async def _fetch_modlog_cases(
        self, guild: discord.Guild, *, after_case: int | None
    ) -> list[Any]:
        cases = await modlog.get_all_cases(guild, self.bot)
        if after_case is None:
            return list(cases)
        return [case for case in cases if int(case.case_number) > after_case]

    async def _fetch_ban_snapshot(self, guild: discord.Guild) -> list[discord.BanEntry]:
        return [entry async for entry in guild.bans(limit=None)]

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
        if not channel_is_private(ctx.guild, ctx.channel):
            raise commands.UserFeedbackCheckFailure(
                "Run this command in a channel hidden from `@everyone`"
            )

    @commands.command(
        name="banchart",
        usage="[days|all] [amount] [--automation]",
    )
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    async def banchart(self, ctx: commands.Context, *, arguments: str = "") -> None:
        """Render bans by credited moderator from local history"""
        state = await self.history.status(ctx.guild.id)
        if state.migration_state != "complete":
            message = (
                "Initial migration is running, try banchart again when it finishes"
                if state.migration_state == "running"
                else f"Run `{ctx.clean_prefix}nhmod migrate run` before using banchart"
            )
            await ctx.send(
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
            await ctx.send(
                "No retained bans match this chart",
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
        period = "all retained history" if parsed.days is None else f"last {parsed.days} days"
        try:
            chart = await asyncio.to_thread(
                render_ranked_donut_chart,
                rows,
                other_count=data.other_count,
                title=f"Bans by moderator - {period}",
                context_label=ctx.guild.name,
                center_unit="bans",
                donut_title="Share by moderator",
                filename="banchart.png",
            )
        except ImportError as error:
            raise commands.UserFeedbackCheckFailure(
                "Matplotlib is required for banchart but is not installed"
            ) from error
        await ctx.send(file=chart, allowed_mentions=discord.AllowedMentions.none())
        await self._mark_operational_recovered(ctx.guild, "banchart")

    @commands.group(name="nhmod", invoke_without_command=True)
    @commands.guild_only()
    async def nhmod(self, ctx: commands.Context) -> None:
        """Manage moderation history and message rules"""
        if not ctx.channel.permissions_for(ctx.author).manage_messages:
            raise commands.UserFeedbackCheckFailure("You need Manage Messages in this channel")
        self._require_private_channel(ctx)
        await send_group_overview(ctx)
        await self._mark_operational_recovered(ctx.guild, "nhmod")

    @nhmod.group(name="notice", invoke_without_command=True)
    async def nhmod_notice(self, ctx: commands.Context) -> None:
        """Keep a notice at the bottom of a text channel"""
        require_notice_permissions(ctx.guild, ctx.channel, ctx.author)
        await send_group_overview(ctx)

    @nhmod_notice.command(name="set", usage="<channel> <message>", rest_is_raw=True)
    async def nhmod_notice_set(self, ctx: commands.Context, channel: discord.TextChannel, *, message: str) -> None:
        """Preview a notice before publishing it"""
        require_notice_permissions(ctx.guild, channel, ctx.author)
        # rest_is_raw includes the whitespace separating the channel from the body
        if message.startswith("\r\n"):
            message = message[2:]
        elif message[:1].isspace():
            message = message[1:]
        if not message.strip() or len(message.encode("utf-16-le")) // 2 > MAX_NOTICE_LENGTH:
            raise commands.UserFeedbackCheckFailure("Enter a notice of 1 to 2000 characters")
        permissions = channel.permissions_for(ctx.guild.me)
        if not (permissions.view_channel and permissions.send_messages and permissions.read_message_history):
            raise commands.UserFeedbackCheckFailure("I need View Channel, Send Messages and Read Message History there")
        view = NoticePreview(self, channel, ctx.author.id, message)
        view.message = await ctx.message.reply(
            message, view=view, mention_author=False, allowed_mentions=discord.AllowedMentions.none(),
        )

    @nhmod_notice.command(name="refresh", usage="<channel> [seconds messages]")
    async def nhmod_notice_refresh(
        self, ctx: commands.Context, channel: discord.TextChannel, seconds: int = None, messages: int = None
    ) -> None:
        """Show the refresh settings or set both limits for a channel"""
        require_notice_permissions(ctx.guild, channel, ctx.author)
        syntax = f"`{ctx.clean_prefix}{ctx.command.qualified_name} <channel> <seconds> <messages>`"
        if seconds is None and messages is None:
            seconds, messages = await self.notices.refresh_settings(channel)
            suffix = f"\n{syntax}"
        else:
            if seconds is None or messages is None:
                raise commands.UserFeedbackCheckFailure(f"Enter both limits: {syntax}")
            await self.notices.set_refresh(channel, seconds, messages)
            suffix = ""
        unit = "message" if messages == 1 else "messages"
        await ctx.send(
            f"{channel.mention}: {seconds} s or {messages} {unit}, whichever comes first{suffix}",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @nhmod_notice.command(name="clear", usage="<channel>")
    async def nhmod_notice_clear(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        """Remove the notice from a channel"""
        require_notice_permissions(ctx.guild, channel, ctx.author)
        await self.notices.clear(channel)
        await ctx.send(f"Notice cleared in {channel.mention}", allowed_mentions=discord.AllowedMentions.none())

    @nhmod.group(name="gallery", invoke_without_command=True)
    @commands.has_permissions(manage_messages=True)
    async def nhmod_gallery(self, ctx: commands.Context) -> None:
        """Manage gallery channels, their exempt role, and deletion delay"""
        settings = self._galleries.get(ctx.guild.id, GallerySettings())
        listing = "\n".join(
            channel.mention if (channel := ctx.guild.get_channel(channel_id)) else f"Unavailable channel: {channel_id}"
            for channel_id in sorted(settings.channels)
        )
        role = settings.role_id
        fields = [
            ("Gallery channels", page)
            for page in pagify(listing or "No gallery channels configured", page_length=MAX_FIELD_VALUE_LENGTH)
        ]
        fields.extend(
            [("Exempt role", f"<@&{role}>" if role else "none"), ("Deletion delay", f"{settings.delay}s")]
        )
        await send_group_overview(ctx, extra_fields=fields)

    @nhmod_gallery.command(name="role", usage="[role|clear]")
    async def nhmod_gallery_role(
        self, ctx: commands.Context, *, role: Literal["clear"] | discord.Role = None
    ) -> None:
        """Show, set, or clear the role exempt from every gallery"""
        if role is None:
            role_id = self._galleries.get(ctx.guild.id, GallerySettings()).role_id
            current = f"<@&{role_id}>" if role_id else "none"
            await ctx.send(
                f"Exempt gallery role: {current}\n"
                f"`{ctx.clean_prefix}nhmod gallery role <role|clear>`",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if role != "clear" and role.guild.id != ctx.guild.id:
            raise commands.UserFeedbackCheckFailure("Choose a role in this server")
        role_id = None if role == "clear" else role.id
        await self._update_gallery(ctx.guild.id, lambda s: replace(s, role_id=role_id))
        await ctx.send(f"Exempt gallery role: {'none' if role == 'clear' else role.mention}", allowed_mentions=discord.AllowedMentions.none())

    @nhmod_gallery.command(name="time")
    async def nhmod_gallery_time(self, ctx: commands.Context, seconds: int) -> None:
        """Set a delay of 0 to 3600 seconds (0 deletes immediately)"""
        if not 0 <= seconds <= MAX_GALLERY_DELAY_SECONDS:
            raise commands.UserFeedbackCheckFailure(f"Use a delay between 0 and {MAX_GALLERY_DELAY_SECONDS} seconds")
        await self._update_gallery(ctx.guild.id, lambda s: replace(s, delay=seconds))
        await ctx.send(f"Gallery deletion delay: {seconds}s")

    @nhmod_gallery.command(name="add", usage="<channel or ID>")
    async def nhmod_gallery_add(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        """Require an attachment or a single media link in a text channel"""
        if channel.guild.id != ctx.guild.id:
            raise commands.UserFeedbackCheckFailure("Choose a text channel in this server")
        if not available(self.bot, "message_content"):
            raise commands.UserFeedbackCheckFailure("I need access to Message Content to check attachments")
        permissions = channel.permissions_for(ctx.guild.me)
        if not permissions.view_channel or not permissions.manage_messages:
            raise commands.UserFeedbackCheckFailure("I need View Channel and Manage Messages in that channel")
        await self._set_gallery_channel(ctx.guild, channel.id, enabled=True)
        await ctx.send(f"Gallery enabled in {channel.mention}", allowed_mentions=discord.AllowedMentions.none())

    @nhmod_gallery.command(name="remove", usage="<channel or ID>")
    async def nhmod_gallery_remove(self, ctx: commands.Context, channel: discord.TextChannel | int) -> None:
        """Remove a gallery by channel or by its saved ID"""
        if isinstance(channel, int):
            if channel not in self._galleries.get(ctx.guild.id, GallerySettings()).channels:
                raise commands.UserFeedbackCheckFailure("That ID is not a gallery in this server")
            channel_id, label = channel, str(channel)
        else:
            if channel.guild.id != ctx.guild.id:
                raise commands.UserFeedbackCheckFailure("Choose a text channel in this server")
            channel_id, label = channel.id, channel.mention
        await self._set_gallery_channel(ctx.guild, channel_id, enabled=False)
        await ctx.send(f"Gallery disabled in {label}", allowed_mentions=discord.AllowedMentions.none())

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
    async def nhmod_reactions(self, ctx: commands.Context) -> None:
        """Manage automatic reactions on new messages"""
        settings = self._reaction_presets.get(ctx.guild.id, ReactionPresetSettings())
        fields = [
            ("Status", "on" if settings.enabled else "off"),
            ("Channels", str(len(settings.channels))),
            ("Emojis", str(len(settings.emojis))),
        ]
        await send_group_overview(ctx, extra_fields=fields, include_descendants=True)

    @nhmod_reactions.command(name="toggle", usage="[on|off]")
    async def nhmod_reactions_toggle(self, ctx: commands.Context, enabled: bool | None = None) -> None:
        """Show or change whether automatic reactions are on"""
        if enabled is None:
            current = self._reaction_presets.get(ctx.guild.id, ReactionPresetSettings()).enabled
            state = "on" if current else "off"
            await ctx.send(
                f"Automatic reactions are {state}\n"
                f"`{ctx.clean_prefix}{ctx.command.qualified_name} {public_usage(ctx.command)}`",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await self._update_reactions(ctx.guild.id, lambda settings: replace(settings, enabled=enabled))
        settings = self._reaction_presets.get(ctx.guild.id, ReactionPresetSettings())
        if not enabled:
            await ctx.send("Automatic reactions are off")
            return
        missing = []
        if not settings.channels:
            missing.append("a channel")
        if not settings.emojis:
            missing.append("an emoji")
        suffix = f", but add {' and '.join(missing)} before messages receive reactions" if missing else ""
        await ctx.send(f"Automatic reactions are on{suffix}")

    @nhmod_reactions.group(name="channel", invoke_without_command=True)
    async def nhmod_reactions_channel(self, ctx: commands.Context) -> None:
        """List channels with automatic reactions"""
        listing = self._reaction_channel_listing(ctx.guild)
        fields = [
            ("Channels", page)
            for page in pagify(listing, page_length=MAX_FIELD_VALUE_LENGTH)
        ]
        await send_group_overview(ctx, extra_fields=fields)

    @nhmod_reactions_channel.command(name="add", usage="<channel or ID>")
    async def nhmod_reactions_channel_add(self, ctx: commands.Context, channel: discord.TextChannel) -> None:
        """Choose a channel for automatic reactions"""
        if channel.guild.id != ctx.guild.id:
            raise commands.UserFeedbackCheckFailure("Choose a text channel in this server")
        if not can_seed_reactions(channel, ctx.guild.me):
            raise commands.UserFeedbackCheckFailure(f"I need View Channel, Read Message History and Add Reactions in {channel.mention}")
        await self._set_reaction_channel(ctx.guild, channel.id, enabled=True)
        await ctx.send(
            f"Added {channel.mention}",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @nhmod_reactions_channel.command(name="remove", usage="<channel or ID>")
    async def nhmod_reactions_channel_remove(
        self, ctx: commands.Context, channel: discord.TextChannel | int
    ) -> None:
        """Remove a channel from automatic reactions"""
        if isinstance(channel, int):
            if channel not in self._reaction_presets.get(ctx.guild.id, ReactionPresetSettings()).channels:
                raise commands.UserFeedbackCheckFailure("That channel is not on the reaction list")
            channel_id, label = channel, str(channel)
        else:
            if channel.guild.id != ctx.guild.id:
                raise commands.UserFeedbackCheckFailure("Choose a text channel in this server")
            channel_id, label = channel.id, channel.mention
        await self._set_reaction_channel(ctx.guild, channel_id, enabled=False)
        await ctx.send(
            f"Removed {label}",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @nhmod_reactions.group(name="alert", invoke_without_command=True)
    async def nhmod_reactions_alert(self, ctx: commands.Context) -> None:
        """Notify moderators when enough people flag a message"""
        settings = self._reaction_presets.get(ctx.guild.id, ReactionPresetSettings())
        fields = [("Threshold", settings.alert_people)]
        if channel_is_private(ctx.guild, ctx.channel):
            destination = ctx.guild.get_channel(settings.alert_channel) if settings.alert_channel else None
            fields += [("Alert channel", f"#{destination.name}" if destination else "Not configured"),
                       ("Flag emoji", settings.alert_emoji or "Not configured")]
        await send_group_overview(ctx, extra_fields=fields)

    @nhmod_reactions_alert.command(name="threshold", usage="[count]")
    async def nhmod_reactions_alert_threshold(self, ctx: commands.Context, count: int | None = None) -> None:
        """Show or set how many people must flag a message"""
        if count is None:
            current = self._reaction_presets.get(ctx.guild.id, ReactionPresetSettings())
            await ctx.send(
                f"Alert threshold: {current.alert_people}\n"
                f"`{ctx.clean_prefix}{ctx.command.qualified_name} {public_usage(ctx.command)}`",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if count < 1:
            raise commands.UserFeedbackCheckFailure("Choose a threshold of at least 1")
        if count.bit_length() > SQLITE_INTEGER_BITS:
            raise commands.UserFeedbackCheckFailure("That threshold is too large")
        await self._update_reactions(ctx.guild.id, lambda settings: replace(settings, alert_threshold=count))
        current = self._reaction_presets.get(ctx.guild.id, ReactionPresetSettings())
        await ctx.send(f"Alert threshold: {current.alert_people}", allowed_mentions=discord.AllowedMentions.none())

    @nhmod_reactions_alert.command(name="channel", usage="<channel|clear>")
    async def nhmod_reactions_alert_channel(
        self, ctx: commands.Context, channel: Literal["clear"] | discord.TextChannel
    ) -> None:
        """Choose the private channel for alerts or clear it to turn alerts off"""
        self._require_private_channel(ctx)
        if channel == "clear":
            await self._update_reactions(ctx.guild.id, lambda settings: replace(settings, alert_channel=None))
            await ctx.send("Reaction alerts are off", allowed_mentions=discord.AllowedMentions.none())
            return
        if channel.guild.id != ctx.guild.id or not channel_is_private(ctx.guild, channel):
            raise commands.UserFeedbackCheckFailure("Choose a private text channel in this server")
        permissions = channel.permissions_for(ctx.guild.me)
        if not (permissions.view_channel and permissions.send_messages):
            raise commands.UserFeedbackCheckFailure("I need View Channel and Send Messages there")
        await self._update_reactions(ctx.guild.id, lambda settings: replace(settings, alert_channel=channel.id))
        await ctx.send(f"Alert channel: {channel.mention}", allowed_mentions=discord.AllowedMentions.none())

    @nhmod_reactions_alert.command(name="emoji", usage="<emoji>")
    async def nhmod_reactions_alert_emoji(self, ctx: commands.Context, emoji: str) -> None:
        """Choose the reaction that flags a message"""
        order = parse_reaction_order(ctx.guild, emoji)
        if len(order) != 1:
            raise commands.UserFeedbackCheckFailure("Choose one flag emoji")
        await self._update_reactions(ctx.guild.id, lambda settings: replace(settings, alert_emoji=order[0]))
        await ctx.send(f"Flag emoji: {order[0]}", allowed_mentions=discord.AllowedMentions.none())

    @nhmod_reactions.group(name="emoji", invoke_without_command=True)
    async def nhmod_reactions_emoji(self, ctx: commands.Context) -> None:
        """Show the reaction order and editing commands"""
        fields = [
            ("Emojis", page)
            for page in pagify(self._reaction_emoji_listing(ctx.guild.id), page_length=MAX_FIELD_VALUE_LENGTH)
        ]
        await send_group_overview(ctx, extra_fields=fields)

    @nhmod_reactions_emoji.command(name="set", usage="<emoji...>")
    async def nhmod_reactions_emoji_set(self, ctx: commands.Context, *, emojis: str) -> None:
        """Replace the reaction list in the order you enter it"""
        order = parse_reaction_order(ctx.guild, emojis)
        await self._update_reactions(ctx.guild.id, lambda settings: replace(settings, emojis=order))
        await ctx.send(f"Reaction order: {' '.join(order)}", allowed_mentions=discord.AllowedMentions.none())

    @nhmod_reactions_emoji.command(name="list")
    async def nhmod_reactions_emoji_list(self, ctx: commands.Context) -> None:
        """Show the emoji in reaction order"""
        await ctx.send(
            self._reaction_emoji_listing(ctx.guild.id),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @nhmod_reactions_emoji.command(name="clear")
    async def nhmod_reactions_emoji_clear(self, ctx: commands.Context) -> None:
        """Clear the reaction list"""
        await self._update_reactions(ctx.guild.id, lambda settings: replace(settings, emojis=()))
        await ctx.send("Reaction list cleared")

    def _reaction_channel_listing(self, guild: discord.Guild) -> str:
        channels = self._reaction_presets.get(guild.id, ReactionPresetSettings()).channels
        return "\n".join(
            f"#{channel.name}" if (channel := guild.get_channel(channel_id)) else "Unavailable channel"
            for channel_id in sorted(channels)
        ) or "Not configured"

    def _reaction_emoji_listing(self, guild_id: int) -> str:
        emojis = self._reaction_presets.get(guild_id, ReactionPresetSettings()).emojis
        if not emojis:
            return "No emoji configured"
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

    @nhmod.group(name="history", invoke_without_command=True)
    @commands.has_permissions(manage_messages=True)
    async def nhmod_history(self, ctx: commands.Context) -> None:
        """Export stored moderation and account verification history"""
        self._require_private_channel(ctx)
        await send_group_overview(ctx)

    @nhmod_history.command(name="export")
    async def nhmod_history_export(self, ctx: commands.Context) -> None:
        """Export private ban, detection, JoinWatch and retained join records"""
        self._require_private_channel(ctx)
        if not ctx.channel.permissions_for(ctx.guild.me).attach_files:
            raise commands.UserFeedbackCheckFailure("I need Attach Files in this channel")
        honeypot = self.bot.get_cog("Honeypot")
        if honeypot is None:
            raise commands.UserFeedbackCheckFailure("Load Honeypot to export the combined moderation and verification history")
        if self._history_export_lock.locked():
            raise commands.UserFeedbackCheckFailure("A history export is already running. Try again after it finishes")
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
                "consistency": "Independent owner snapshots, not an atomic cross-database snapshot",
                "labels": "CAPTCHA success is not a verified-human label. A ban is not a confirmed-scam label",
                "privacy": "Downloaded or published exports aren't erased by later database privacy deletion",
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
                await ctx.send(
                    file=discord.File(output, filename=f"moderation-history-{ctx.guild.id}.zip"),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        await self._mark_operational_recovered(ctx.guild, "nhmod history export")

    @nhmod.command(name="status")
    @commands.has_permissions(manage_messages=True)
    async def nhmod_status(self, ctx: commands.Context) -> None:
        """Show migration and synchronization health"""
        self._require_private_channel(ctx)
        state = await self.history.status(ctx.guild.id)
        next_run = next_weekly_reconciliation(datetime.now(timezone.utc))
        running = ctx.guild.id in self._sync_tasks
        embed = discord.Embed(title="NHModeration status")
        embed.add_field(name="Migration", value=state.migration_state, inline=False)
        embed.add_field(
            name="Historical coverage gap",
            value="possible" if state.historical_gap else "none detected",
            inline=False,
        )
        embed.add_field(name="Sync running", value="yes" if running else "no", inline=False)
        embed.add_field(
            name="Last sync",
            value=state.last_sync_at.isoformat() if state.last_sync_at else "never",
            inline=False,
        )
        embed.add_field(
            name="Last weekly reconciliation",
            value=(
                state.last_reconciliation_at.isoformat()
                if state.last_reconciliation_at
                else "never"
            ),
            inline=False,
        )
        embed.add_field(name="Next weekly reconciliation", value=next_run.isoformat(), inline=False)
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        await self._mark_operational_recovered(ctx.guild, "nhmod status")

    @nhmod.group(name="filter", invoke_without_command=True)
    @commands.has_permissions(manage_messages=True)
    async def nhmod_filter(self, ctx: commands.Context) -> None:
        """Manage filter groups, their phrases, and channel rules"""
        self._require_private_channel(ctx)
        await send_group_overview(
            ctx,
            lambda: self._send_filter_groups(ctx),
        )
        await self._mark_operational_recovered(ctx.guild, "nhmod filter")

    @nhmod_filter.command(name="add")
    async def nhmod_filter_add(self, ctx: commands.Context, group: str, *, phrase: str) -> None:
        """Add a case-insensitive substring to a filter group"""
        self._require_private_channel(ctx)
        normalized = phrase.strip().casefold()
        if not normalized:
            raise commands.UserFeedbackCheckFailure("Phrase cannot be empty")
        async with self._message_filter_lock:
            groups, name, settings = self._filter_group(ctx.guild.id, group)
            phrases = settings["phrases"]
            if normalized in phrases:
                raise commands.UserFeedbackCheckFailure("That phrase is already configured")
            phrases.append(normalized)
            await self._save_filter_groups(ctx.guild, groups)
        await self._send_filter_output(
            ctx,
            f"Phrase added to {name}: `{normalized}`",
            [],
        )
        await self._mark_operational_recovered(ctx.guild, "nhmod filter add")

    @nhmod_filter.command(name="remove")
    async def nhmod_filter_remove(self, ctx: commands.Context, group: str, *, phrase: str) -> None:
        """Remove a phrase from a filter group"""
        self._require_private_channel(ctx)
        normalized = phrase.strip().casefold()
        if not normalized:
            raise commands.UserFeedbackCheckFailure("Phrase cannot be empty")
        async with self._message_filter_lock:
            groups, name, settings = self._filter_group(ctx.guild.id, group)
            phrases = settings["phrases"]
            if normalized not in phrases:
                raise commands.UserFeedbackCheckFailure("Phrase is not configured")
            phrases.remove(normalized)
            await self._save_filter_groups(ctx.guild, groups)
        await self._send_filter_output(
            ctx,
            f"Phrase removed from {name}: `{normalized}`",
            [],
        )
        await self._mark_operational_recovered(ctx.guild, "nhmod filter remove")

    @nhmod_filter.command(name="list")
    async def nhmod_filter_list(self, ctx: commands.Context) -> None:
        """List filter groups, modes, and phrase counts"""
        self._require_private_channel(ctx)
        await self._send_filter_groups(ctx)
        await self._mark_operational_recovered(ctx.guild, "nhmod filter list")

    async def _send_filter_groups(self, ctx: commands.Context) -> None:
        groups = self._message_filter_groups.get(ctx.guild.id, {})
        if not groups:
            description = "No message filter groups are configured"
            fields = []
        else:
            description = "Each group controls its phrases and channels. Use show to inspect a group"
            content = "\n".join(
                f"{name}: {settings['mode']}, {len(settings['phrases'])} phrases"
                for name, settings in groups.items()
            )
            fields = [
                (
                    "Configured groups" if index == 0 else "Configured groups continued",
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
                "Group names must contain 1-64 letters, numbers, underscores, or hyphens"
            )
        return name

    def _filter_group(self, guild_id: int, group: str):
        name = self._filter_group_name(group)
        groups = deepcopy(self._message_filter_groups.get(guild_id, {}))
        if name not in groups:
            raise commands.UserFeedbackCheckFailure("Filter group does not exist")
        return groups, name, groups[name]

    async def _save_filter_groups(self, guild, groups) -> None:
        await self.config.guild(guild).set_raw("message_filter_groups", value=groups)
        self._message_filter_groups[guild.id] = groups

    @nhmod_filter.command(name="create")
    async def nhmod_filter_create(self, ctx: commands.Context, group: str) -> None:
        """Create an empty filter group that applies to all channels"""
        self._require_private_channel(ctx)
        name = self._filter_group_name(group)
        async with self._message_filter_lock:
            groups = deepcopy(self._message_filter_groups.get(ctx.guild.id, {}))
            if name in groups:
                raise commands.UserFeedbackCheckFailure("Filter group already exists")
            groups[name] = {"phrases": [], "mode": "all", "channels": []}
            await self._save_filter_groups(ctx.guild, groups)
        await self._send_filter_output(ctx, f"Group created: {name}. Mode: all", [])
        await self._mark_operational_recovered(ctx.guild, "nhmod filter create")

    @nhmod_filter.command(name="delete")
    async def nhmod_filter_delete(self, ctx: commands.Context, group: str) -> None:
        """Delete a group with all its phrases and channel settings"""
        self._require_private_channel(ctx)
        async with self._message_filter_lock:
            groups, name, _ = self._filter_group(ctx.guild.id, group)
            del groups[name]
            await self._save_filter_groups(ctx.guild, groups)
        await self._send_filter_output(ctx, f"Group deleted: {name}", [])
        await self._mark_operational_recovered(ctx.guild, "nhmod filter delete")

    @nhmod_filter.command(name="mode", usage="<group> <all|whitelist|blacklist>")
    async def nhmod_filter_mode(self, ctx: commands.Context, group: str, mode: str) -> None:
        """Apply a group everywhere, only on listed channels, or except listed channels"""
        self._require_private_channel(ctx)
        mode = mode.casefold()
        if mode not in {"all", "whitelist", "blacklist"}:
            raise commands.UserFeedbackCheckFailure("Mode must be all, whitelist, or blacklist")
        async with self._message_filter_lock:
            groups, name, settings = self._filter_group(ctx.guild.id, group)
            settings["mode"] = mode
            await self._save_filter_groups(ctx.guild, groups)
        await self._send_filter_output(ctx, f"Group {name} mode: {mode}", [])
        await self._mark_operational_recovered(ctx.guild, "nhmod filter mode")

    @nhmod_filter.command(name="show")
    async def nhmod_filter_show(self, ctx: commands.Context, group: str) -> None:
        """Show a group's phrases, mode, and channels, including thread inheritance"""
        self._require_private_channel(ctx)
        _, name, settings = self._filter_group(ctx.guild.id, group)
        channels = []
        for channel_id in settings["channels"]:
            channel = ctx.guild.get_channel_or_thread(channel_id)
            channels.append(f"#{channel.name}" if channel else "Unavailable channel")
        fields = []
        for title, content in (
            ("Phrases", "\n".join(settings["phrases"]) or "Not configured"),
            ("Channels", "\n".join(channels) or "Not configured"),
        ):
            fields.extend((title, page) for page in pagify(content, page_length=MAX_FIELD_VALUE_LENGTH))
        await self._send_filter_output(
            ctx,
            f"Group: {name}. Mode: {settings['mode']}\n"
            "Channel rules include threads and forum posts. An empty whitelist matches no channels. "
            "An empty blacklist matches all channels. The all mode ignores the channel list",
            fields,
        )

        await self._mark_operational_recovered(ctx.guild, "nhmod filter show")

    @nhmod_filter.group(name="channels", invoke_without_command=True)
    async def nhmod_filter_channels(self, ctx: commands.Context) -> None:
        """Manage group channel lists. Parent channels include their threads and forum posts"""
        self._require_private_channel(ctx)
        await send_group_overview(ctx, lambda: self._send_filter_groups(ctx))
        await self._mark_operational_recovered(ctx.guild, "nhmod filter channels")

    @nhmod_filter_channels.command(name="add", usage="<group> <channels...>")
    async def nhmod_filter_channels_add(
        self, ctx: commands.Context, group: str, *channels: discord.abc.GuildChannel | discord.Thread
    ) -> None:
        """Add channels to a group's whitelist or blacklist without changing its mode"""
        await self._change_filter_channels(ctx, group, channels, add=True)

    @nhmod_filter_channels.command(name="remove", usage="<group> <channels...>")
    async def nhmod_filter_channels_remove(
        self, ctx: commands.Context, group: str, *channels: discord.abc.GuildChannel | discord.Thread
    ) -> None:
        """Remove channels from a group's whitelist or blacklist"""
        await self._change_filter_channels(ctx, group, channels, add=False)

    async def _change_filter_channels(self, ctx, group, channels, *, add: bool) -> None:
        self._require_private_channel(ctx)
        if not channels:
            raise commands.UserFeedbackCheckFailure("Provide at least one channel")
        if any(channel.guild.id != ctx.guild.id or isinstance(channel, discord.CategoryChannel) for channel in channels):
            raise commands.UserFeedbackCheckFailure("Choose server channels or threads, not categories")
        async with self._message_filter_lock:
            groups, name, settings = self._filter_group(ctx.guild.id, group)
            ids = {channel.id for channel in channels}
            current = set(settings["channels"])
            settings["channels"] = sorted(current | ids if add else current - ids)
            await self._save_filter_groups(ctx.guild, groups)
        await self._send_filter_output(ctx, f"Channel list updated for {name}. Mode: {settings['mode']}", [])
        action = "add" if add else "remove"
        await self._mark_operational_recovered(ctx.guild, f"nhmod filter channels {action}")

    @staticmethod
    async def _send_filter_output(
        ctx: commands.Context,
        description: str,
        fields: list[tuple[str, str]],
    ) -> None:
        for embed in overview_embeds(FILTER_CONFIG_EMBED_TITLE, description, fields):
            await ctx.send(
                embed=embed,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    @nhmod.group(name="migrate", invoke_without_command=True)
    @commands.has_permissions(manage_messages=True)
    async def nhmod_migrate(self, ctx: commands.Context) -> None:
        """Plan or run the initial moderation history import"""
        self._require_private_channel(ctx)
        await send_group_overview(ctx)
        await self._mark_operational_recovered(ctx.guild, "nhmod migrate")

    @nhmod_migrate.command(name="plan")
    async def nhmod_migrate_plan(self, ctx: commands.Context) -> None:
        """Check readiness without importing Discord history"""
        self._require_private_channel(ctx)
        permissions = ctx.guild.me.guild_permissions
        state = await self.history.status(ctx.guild.id)
        command = self.bot.get_command("banchart")
        owner = getattr(command, "cog", None)
        if command is None:
            command_status = "not registered"
        elif owner is self:
            command_status = "ready"
        else:
            owner_name = getattr(owner, "qualified_name", None) or type(owner).__name__
            command_status = f"conflict with {owner_name}"
        lines = [
            f"Migration: {state.migration_state}",
            "Database: ready",
            (
                "Discord audit history: ready"
                if permissions.view_audit_log
                else "Discord audit history: missing View Audit Log"
            ),
            (
                "Active ban snapshot: ready"
                if permissions.ban_members
                else "Active ban snapshot: missing Ban Members"
            ),
            (
                "Red ModLog: ready"
                if callable(getattr(modlog, "get_all_cases", None))
                else "Red ModLog: unavailable"
            ),
            f"BanChart command: {command_status}",
        ]
        await ctx.send("\n".join(lines), allowed_mentions=discord.AllowedMentions.none())
        await self._mark_operational_recovered(ctx.guild, "nhmod migrate plan")

    @nhmod_migrate.command(name="run")
    async def nhmod_migrate_run(self, ctx: commands.Context) -> None:
        """Start or resume the initial moderation history import"""
        self._require_private_channel(ctx)
        state = await self.history.status(ctx.guild.id)
        if state.migration_state == "complete":
            await ctx.send(
                "Initial migration is already complete",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await self._mark_operational_recovered(ctx.guild, "nhmod migrate run")
            return
        await ctx.send(
            "Migration started, I'll post the result here when it's done",
            allowed_mentions=discord.AllowedMentions.none(),
        )
        log.info("NHModeration initial migration started for guild %s", ctx.guild.id)
        report = await self._run_sync(ctx.guild, SyncMode.INITIAL)
        log.info(
            "NHModeration initial migration completed for guild %s with %s new observations",
            ctx.guild.id,
            report.inserted_observations,
        )
        await ctx.send(
            f"Migration complete, imported {report.inserted_observations} new observations",
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await self._mark_operational_recovered(ctx.guild, "nhmod migrate run")

    @nhmod.command(name="sync")
    @commands.has_permissions(manage_messages=True)
    async def nhmod_sync(self, ctx: commands.Context) -> None:
        """Run a low-cost incremental synchronization"""
        self._require_private_channel(ctx)
        report = await self._run_sync(ctx.guild, SyncMode.INCREMENTAL)
        await ctx.send(
            f"Synchronization complete, imported {report.inserted_observations} new observations",
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await self._mark_operational_recovered(ctx.guild, "nhmod sync")

    @nhmod.command(name="repair", usage="[confirm]")
    @commands.has_permissions(manage_messages=True)
    async def nhmod_repair(
        self, ctx: commands.Context, confirmation: str | None = None
    ) -> None:
        """Re-import available sources and rebuild local history"""
        self._require_private_channel(ctx)
        if confirmation != "confirm":
            raise commands.UserFeedbackCheckFailure(
                f"Repair reads all available sources and the active ban list. Run `{ctx.clean_prefix}nhmod repair confirm` to continue"
            )
        report = await self._run_sync(ctx.guild, SyncMode.REPAIR)
        await ctx.send(
            f"Repair complete, imported {report.inserted_observations} new observations",
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await self._mark_operational_recovered(ctx.guild, "nhmod repair")
