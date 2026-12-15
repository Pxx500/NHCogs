from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import discord

from NHCogs.discord_admission import Priority, for_bot
from NHCogs.discord_links import MESSAGE_LINK_PATTERN
from NHCogs.messages import message as discord_text

from .bot_proxy import (
    ActiveSession,
    BotProxyDraft,
    BotProxyPublisher,
    IdentityType,
    ProxyDestination,
    SessionRegistry,
    SessionStatus,
)
from .bot_proxy_store import ActiveSessionRecord, BotProxyStore, CharacterPreset
from .bot_proxy_workflow import (
    BotProxyWorkflowSession,
    WorkflowInputError,
    _get_channel_or_thread,
    _moderator_mention,
)

CHANNEL_MENTION_PATTERN = re.compile(r"^<#(\d+)>$")
LOG_CONTENT_PREVIEW_LENGTH = 300
log = logging.getLogger(__name__)


def _compact_content_preview(content: str) -> str:
    preview = " ".join(content.split())
    if len(preview) <= LOG_CONTENT_PREVIEW_LENGTH:
        return preview
    return f"{preview[: LOG_CONTENT_PREVIEW_LENGTH - 3]}..."

@dataclass(slots=True)
class AvatarData:
    data: bytes
    media_type: str
    sha256: str


_PRESET_ACTION_LABELS = {
    "created": discord_text("nhmisc_bot_proxy.bot_proxy_manager.preset_created"),
    "updated": discord_text("nhmisc_bot_proxy.bot_proxy_manager.preset_updated"),
    "deleted": discord_text("nhmisc_bot_proxy.bot_proxy_manager.preset_deleted"),
}


class BotProxyWorkflowManager:
    def __init__(
        self,
        *,
        bot,
        config: Any,
        store: BotProxyStore,
        moderation_log: Any,
        error_reporter: Any,
        avatar_loader: Any | None = None,
    ) -> None:
        self.bot = bot
        self.config = config
        self.store = store
        self.publisher = BotProxyPublisher(bot, store)
        self.registry = SessionRegistry()
        self.sessions: dict[str, BotProxyWorkflowSession] = {}
        self._state_locks: dict[int, asyncio.Lock] = {}
        self._disabled_guild_ids: set[int] = set()
        self._session_sequences: dict[tuple[int, int], int] = {}
        self._deleting_user_ids: set[int] = set()
        self._user_data_lock = asyncio.Lock()
        self._moderation_log = moderation_log
        self._error_reporter = error_reporter
        self._avatar_loader = avatar_loader

    async def shutdown(self) -> None:
        await asyncio.gather(
            *(session.finish(SessionStatus.RELOADED) for session in tuple(self.sessions.values())),
            return_exceptions=True,
        )

    async def delete_user_data(self, user_id: int) -> None:
        """Drain admitted writes and revoke old controls before erasing user data."""
        async with self._user_data_lock:
            self._deleting_user_ids.add(user_id)
            sessions = tuple(
                session for session in self.sessions.values()
                if session.opener_id == user_id
            )
            for session in sessions:
                session._data_deleted = True
            try:
                # All preset saves and publications use these locks. Do not hold
                # them while finishing sessions, which also takes a publish lock.
                async with AsyncExitStack() as stack:
                    for guild_id in sorted(self._state_locks):
                        await stack.enter_async_context(self._state_locks[guild_id])
                    await self.store.delete_user_data(user_id)
                for session in sessions:
                    try:
                        await session.finish(SessionStatus.CANCELLED)
                    except Exception as error:  # noqa: BLE001
                        await self.report_session_error(
                            session, error, action="close deleted-user Bot Proxy session",
                        )
                    finally:
                        self.sessions.pop(session.active.session_id, None)
                        self.registry.remove(session.active.session_id)
                        session.draft = BotProxyDraft()
                        session.input_mode = None
                        session._preview_draft = None
                self._session_sequences = {
                    key: value for key, value in self._session_sequences.items()
                    if key[1] != user_id
                }
            finally:
                self._deleting_user_ids.discard(user_id)

    def _require_user_available(self, user_id: int) -> None:
        if user_id in self._deleting_user_ids:
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.bot_proxy_user_data_is_being_deleted'))

    def _state_lock(self, guild_id: int) -> asyncio.Lock:
        return self._state_locks.setdefault(guild_id, asyncio.Lock())

    async def enabled(self, guild: discord.Guild) -> bool:
        async with self._state_lock(guild.id):
            return await self._enabled_locked(guild)

    async def _enabled_locked(self, guild: discord.Guild) -> bool:
        value = bool(await self.config.guild(guild).bot_proxy_enabled())
        if value:
            self._disabled_guild_ids.discard(guild.id)
        else:
            self._disabled_guild_ids.add(guild.id)
        return value

    async def require_enabled(self, guild: discord.Guild) -> None:
        if not await self.enabled(guild):
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.bot_proxy_is_disabled'))

    def require_enabled_now(self, guild_id: int) -> None:
        if guild_id in self._disabled_guild_ids:
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.bot_proxy_is_disabled'))

    @asynccontextmanager
    async def enabled_operation(
        self,
        guild: discord.Guild,
    ) -> AsyncIterator[None]:
        async with self._state_lock(guild.id):
            self.require_enabled_now(guild.id)
            yield

    async def set_enabled(self, guild: discord.Guild, enabled: bool) -> None:
        async with self._state_lock(guild.id):
            await self.config.guild(guild).bot_proxy_enabled.set(enabled)
            if enabled:
                self._disabled_guild_ids.discard(guild.id)
                return
            self._disabled_guild_ids.add(guild.id)
            sessions = tuple(
                session
                for session in self.sessions.values()
                if session.guild.id == guild.id
            )
        for session in sessions:
            try:
                await session.finish(SessionStatus.DISABLED)
            except Exception as error:  # noqa: BLE001
                await self.report_session_error(
                    session,
                    error,
                    action="close disabled Bot Proxy session",
                )

    async def create_session(
        self,
        guild: discord.Guild,
        moderator: discord.Member,
        *,
        destination: ProxyDestination | None = None,
    ) -> BotProxyWorkflowSession:
        self._require_user_available(moderator.id)
        async with self._state_lock(guild.id):
            self._require_user_available(moderator.id)
            if not await self._enabled_locked(guild):
                raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.bot_proxy_is_disabled'))
            return await self._create_session(
                guild,
                moderator,
                destination=destination,
            )

    async def _create_session(
        self,
        guild: discord.Guild,
        moderator: discord.Member,
        *,
        destination: ProxyDestination | None = None,
    ) -> BotProxyWorkflowSession:
        workspace = await self.workspace_channel(guild)
        sequence_key = (guild.id, moderator.id)
        session_number = self._session_sequences.get(sequence_key, 0) + 1
        self._session_sequences[sequence_key] = session_number
        launcher = await for_bot(self.bot).send_message(Priority.REPLY, workspace,
            discord_text('nhmisc_bot_proxy.bot_proxy_manager.opened_a_bot_proxy_session', moderator_mention=moderator.mention),
            allowed_mentions=_moderator_mention(moderator),
        )
        thread = await for_bot(self.bot).run(Priority.REPLY, launcher.create_thread,
            name=f"bot-proxy-{moderator.display_name}-{session_number}"[:100],
            auto_archive_duration=60,
        )
        placeholder = await for_bot(self.bot).send_message(Priority.REPLY, thread, discord_text('nhmisc_bot_proxy.bot_proxy_manager.opening_bot_proxy_session'))
        active = ActiveSession(uuid4().hex, guild.id, moderator.id, thread.id)
        session = BotProxyWorkflowSession(
            self,
            active=active,
            guild=guild,
            moderator=moderator,
            launcher=launcher,
            thread=thread,
            dashboard=placeholder,
            draft=BotProxyDraft(destination=destination),
        )
        recorded = False
        try:
            self._require_user_available(moderator.id)
            await self.store.record_active_session(
                ActiveSessionRecord(
                    session_id=active.session_id,
                    guild_id=guild.id,
                    moderator_id=moderator.id,
                    launcher_channel_id=workspace.id,
                    launcher_message_id=launcher.id,
                    thread_id=thread.id,
                    dashboard_message_id=placeholder.id,
                )
            )
            recorded = True
            self._require_user_available(moderator.id)
            self.registry.add(active)
            self.sessions[active.session_id] = session
            await session.refresh()
        except Exception:
            self.registry.remove(active.session_id)
            self.sessions.pop(active.session_id, None)
            try:
                await for_bot(self.bot).run(Priority.BACKGROUND, thread.edit, archived=True, locked=True)
                if recorded:
                    await self.store.remove_active_session(active.session_id)
            except Exception as cleanup_error:
                await self._error_reporter(
                    guild_id=guild.id,
                    source="NHMisc",
                    action="roll back Bot Proxy session creation",
                    error=cleanup_error,
                    channel_id=workspace.id,
                    thread_id=thread.id,
                    message_id=placeholder.id,
                )
            raise
        return session

    async def workspace_channel(self, guild: discord.Guild) -> discord.TextChannel:
        channel_id = await self.config.guild(guild).bot_proxy_channel()
        if channel_id is None:
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.bot_proxy_channel_is_not_configured'))
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.configured_bot_proxy_channel_is_unavailable'))
        if channel.permissions_for(guild.default_role).view_channel:
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.configured_bot_proxy_channel_is_visible_to'))
        permissions = channel.permissions_for(guild.me)
        required = (
            ("view_channel", discord_text('nhmisc_bot_proxy.bot_proxy_manager.view_channel')),
            ("send_messages", discord_text('nhmisc_bot_proxy.bot_proxy_manager.send_messages')),
            ("create_public_threads", discord_text('nhmisc_bot_proxy.bot_proxy_manager.create_public_threads')),
            ("send_messages_in_threads", discord_text('nhmisc_bot_proxy.bot_proxy_manager.send_messages_in_threads')),
            ("manage_threads", discord_text('nhmisc_bot_proxy.bot_proxy_manager.manage_threads')),
            ("manage_messages", discord_text('nhmisc_bot_proxy.bot_proxy_manager.manage_messages')),
            ("manage_webhooks", discord_text('nhmisc_bot_proxy.bot_proxy_manager.manage_webhooks')),
        )
        missing = [label for attr, label in required if not getattr(permissions, attr)]
        if missing:
            raise WorkflowInputError(
                discord_text(
                    'nhmisc_bot_proxy.bot_proxy_manager.bot_is_missing_in',
                    missing=', '.join(missing),
                    channel_mention=channel.mention,
                )
            )
        return channel

    async def delete_closed_sessions(self, guild: discord.Guild) -> bool:
        guild_config_factory = getattr(self.config, "guild", None)
        if guild_config_factory is None:
            return False
        setting = getattr(
            guild_config_factory(guild),
            "bot_proxy_delete_closed_sessions",
            None,
        )
        if setting is None:
            return False
        value = await setting()
        return bool(value)

    async def resolve_destination(
        self, guild: discord.Guild, value: str
    ) -> ProxyDestination:
        channel_match = CHANNEL_MENTION_PATTERN.fullmatch(value)
        if channel_match is not None:
            channel_id = int(channel_match.group(1))
        elif value.isdigit():
            channel_id = int(value)
        else:
            channel_id = None
        if channel_id is not None:
            channel = _get_channel_or_thread(guild, channel_id)
            if channel is None:
                raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.channel_is_unavailable'))
            forum_or_media = tuple(
                channel_type
                for name in ("ForumChannel", "MediaChannel")
                if (channel_type := getattr(discord, name, None)) is not None
            )
            if forum_or_media and isinstance(channel, forum_or_media):
                raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.choose_an_existing_forum_or_media_post'))
            if not isinstance(channel, (discord.TextChannel, discord.Thread)):
                raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.choose_a_text_channel_or_thread'))
            return ProxyDestination(guild.id, channel.id)
        message_match = MESSAGE_LINK_PATTERN.fullmatch(value)
        if message_match is None or int(message_match.group(1)) != guild.id:
            raise WorkflowInputError(
                discord_text('nhmisc_bot_proxy.bot_proxy_manager.send_a_channel_mention_channel_id_or')
            )
        channel_id = int(message_match.group(2))
        message_id = int(message_match.group(3))
        channel = _get_channel_or_thread(guild, channel_id)
        if channel is None:
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.message_channel_is_unavailable'))
        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.choose_a_message_in_a_text_channel'))
        try:
            await for_bot(self.bot).run(Priority.REPLY, channel.fetch_message, message_id)
        except discord.NotFound as error:
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.reply_target_no_longer_exists')) from error
        return ProxyDestination(guild.id, channel_id, message_id)

    async def resolve_publish_channel(
        self,
        guild: discord.Guild,
        destination: ProxyDestination | None,
        moderator: discord.Member,
        *,
        identity_type: IdentityType = IdentityType.BOT,
    ) -> Any:
        if destination is None:
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.destination_is_not_set'))
        channel = _get_channel_or_thread(guild, destination.channel_id)
        if channel is None:
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.destination_is_unavailable'))
        moderator_permissions = channel.permissions_for(moderator)
        if not moderator_permissions.manage_messages:
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.you_need_manage_messages_in_the_destination'))
        bot_permissions = channel.permissions_for(guild.me)
        if not bot_permissions.view_channel:
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.bot_cannot_send_messages_in_the_destination'))
        if isinstance(channel, discord.Thread):
            if not bot_permissions.send_messages_in_threads:
                raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.bot_cannot_send_messages_in_this_thread'))
        elif not bot_permissions.send_messages:
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.bot_cannot_send_messages_in_the_destination'))
        if destination.message_id is not None and not bot_permissions.read_message_history:
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.bot_needs_read_message_history_for_replies'))
        parent_channel = getattr(channel, "parent", None) or channel
        if (
            identity_type is IdentityType.CHARACTER
            and not parent_channel.permissions_for(guild.me).manage_webhooks
        ):
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.bot_needs_manage_webhooks_for_character_messages'))
        return channel

    async def load_avatar_url(self, value: str) -> AvatarData | None:
        if not value:
            return None
        if self._avatar_loader is None:
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.avatar_loading_is_unavailable'))
        loaded = await self._avatar_loader.from_url(value)
        return AvatarData(
            loaded.avatar_bytes,
            loaded.avatar_media_type,
            loaded.avatar_sha256,
        )

    async def load_avatar_attachment(self, attachment: Any) -> AvatarData:
        if self._avatar_loader is None:
            raise WorkflowInputError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.avatar_loading_is_unavailable'))
        loaded = await self._avatar_loader.from_attachment(attachment)
        return AvatarData(
            loaded.avatar_bytes,
            loaded.avatar_media_type,
            loaded.avatar_sha256,
        )

    async def handle_message(self, message: discord.Message) -> bool:
        session = next(
            (
                item
                for item in self.sessions.values()
                if item.thread.id == message.channel.id
            ),
            None,
        )
        if session is None:
            return False
        if not await self.enabled(session.guild):
            await for_bot(self.bot).send_message(Priority.REPLY, session.thread,
                discord_text('nhmisc_bot_proxy.bot_proxy_manager.bot_proxy_is_disabled'),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return True
        return await session.handle_message(message)

    async def log_publication(
        self,
        session: BotProxyWorkflowSession,
        moderator: discord.Member,
        message: discord.Message,
        *,
        draft: BotProxyDraft | None = None,
    ) -> None:
        published_draft = session.draft if draft is None else draft
        identity = published_draft.identity
        identity_suffix = ""
        if identity.kind is IdentityType.CHARACTER:
            identity_suffix = discord_text('nhmisc_bot_proxy.bot_proxy_manager.as', value=identity.display_name or 'character')
        content_preview = _compact_content_preview(published_draft.content or "")
        notification = (
            discord_text(
                'nhmisc_bot_proxy.bot_proxy_manager.sent_bot_proxy',
                moderator_mention=moderator.mention,
                identity_suffix=identity_suffix,
                jump_url=message.jump_url,
            )
        )
        if content_preview:
            notification = f"{notification}\n{content_preview}"
        try:
            await self._write_moderation_log(session.guild, notification)
        except Exception as error:  # noqa: BLE001
            await self.report_session_error(
                session,
                error,
                action="audit Bot Proxy publication",
            )

    async def log_preset_change(
        self,
        guild: discord.Guild,
        moderator: discord.Member,
        action: str,
        preset: CharacterPreset,
    ) -> None:
        action_label = _PRESET_ACTION_LABELS[action]
        try:
            await self._write_moderation_log(
                guild,
                discord_text(
                    'nhmisc_bot_proxy.bot_proxy_manager.bot_proxy_character_as',
                    moderator_mention=moderator.mention,
                    action=action_label,
                    preset_name=preset.preset_name,
                    preset_display_name=preset.display_name,
                ),
            )
        except Exception as error:  # noqa: BLE001
            await self._error_reporter(
                guild_id=guild.id,
                source="NHMisc",
                action=f"audit Bot Proxy character {action}",
                error=error,
            )

    async def _write_moderation_log(
        self, guild: discord.Guild, content: str
    ) -> None:
        result = await self._moderation_log(guild, content)
        if result is False:
            raise RuntimeError(discord_text('nhmisc_bot_proxy.bot_proxy_manager.bot_proxy_moderation_log_was_not_delivered'))

    async def report_session_error(
        self,
        session: BotProxyWorkflowSession,
        error: Exception,
        *,
        action: str,
    ) -> None:
        await self._error_reporter(
            guild_id=session.guild.id,
            source="NHMisc",
            action=action,
            error=error,
            channel_id=session.thread.id,
            thread_id=session.thread.id,
            message_id=session.dashboard.id,
        )

    async def handle_expected_or_reported_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        *,
        action: str,
        session: BotProxyWorkflowSession,
    ) -> None:
        if isinstance(error, (WorkflowInputError, ValueError)):
            await self.private_feedback(interaction, str(error))
            return
        await self._error_reporter(
            guild_id=session.guild.id,
            source="NHMisc",
            action=action,
            error=error,
            channel_id=session.thread.id,
            thread_id=session.thread.id,
            message_id=session.dashboard.id,
        )
        await self.private_feedback(interaction, discord_text('nhmisc_bot_proxy.bot_proxy_manager.bot_proxy_failed'))

    async def private_feedback(
        self,
        interaction: discord.Interaction,
        content: str,
    ) -> None:
        try:
            if interaction.response.is_done():
                await interaction.edit_original_response(content=content, view=None)
            else:
                await interaction.response.send_message(content, ephemeral=True)
        except discord.HTTPException as error:
            guild = interaction.guild
            if guild is None:
                log.exception("Failed to deliver Bot Proxy private feedback")
                return
            try:
                await self._error_reporter(
                    guild_id=guild.id,
                    source="NHMisc",
                    action="deliver Bot Proxy private feedback",
                    error=error,
                    channel_id=getattr(interaction.channel, "id", None),
                )
            except Exception:
                log.exception("Failed to report undelivered Bot Proxy feedback")
