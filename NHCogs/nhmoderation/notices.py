"""Publish and refresh moderator-approved channel notices."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from weakref import WeakValueDictionary

import discord
from redbot.core import commands

from NHCogs.command_reply import INTERACTIVE_VIEW_TIMEOUT_SECONDS
from NHCogs.discord_admission import DeletionReason, Priority, for_bot
from NHCogs.messages import message as catalog_text

MAX_NOTICE_LENGTH = 2000
MAX_BUTTON_LABEL = 80
DEFAULT_REFRESH_DELAY_SECONDS = 30
DEFAULT_REFRESH_MESSAGE_COUNT = 5


@dataclass
class PendingRefresh:
    message_limit: int
    message_ids: set[int] = field(default_factory=set)
    ready: asyncio.Event = field(default_factory=asyncio.Event)


def require_notice_permissions(guild: discord.Guild, channel: discord.TextChannel, member: discord.Member) -> None:
    if channel.guild.id != guild.id or not channel.permissions_for(member).manage_messages:
        raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.require_notice_permissions.you_need_manage_messages_in_the_notice"))


class ChannelNotices:
    def __init__(self, bot, config):
        self.bot = bot
        self.config = config
        self.active = {}
        self.locks = WeakValueDictionary()
        self.pending: dict[int, PendingRefresh] = {}

    def load(self, guild_configs):
        self.active = {
            int(channel_id): {**notice, "guild": guild_id}
            for guild_id, settings in guild_configs.items()
            for channel_id, notice in settings.get("notices", {}).items()
        }

    def forget_guild(self, guild_id):
        for channel_id in [key for key, notice in self.active.items() if notice["guild"] == guild_id]:
            self._cancel_refresh(channel_id)
            del self.active[channel_id]

    def _cancel_refresh(self, channel_id: int) -> None:
        if batch := self.pending.pop(channel_id, None):
            batch.ready.set()

    def cancel_pending(self) -> None:
        for channel_id in tuple(self.pending):
            self._cancel_refresh(channel_id)

    def lock(self, channel_id: int) -> asyncio.Lock:
        return self.locks.setdefault(channel_id, asyncio.Lock())

    async def _save(self, channel, notice):
        scope = self.config.guild(channel.guild)
        if notice is None:
            await scope.clear_raw("notices", str(channel.id))
            self.active.pop(channel.id, None)
        else:
            await scope.set_raw("notices", str(channel.id), value=notice)
            self.active[channel.id] = {**notice, "guild": channel.guild.id}

    async def _remove_previous(self, channel, notice):
        if previous := notice.get("previous"):
            with suppress(discord.NotFound):
                await for_bot(self.bot).delete_message(
                    Priority.BACKGROUND, channel.get_partial_message(previous), reason=DeletionReason.OUTDATED,
                )
            notice = {key: value for key, value in notice.items() if key not in {"previous", "guild"}}
            await self._save(channel, notice)

    async def _publish(self, channel, text):
        current = self.active.get(channel.id)
        if current:
            await self._remove_previous(channel, current)
        sent = await for_bot(self.bot).send_message(Priority.BACKGROUND, channel, text, allowed_mentions=discord.AllowedMentions.none())
        notice = {"text": text, "message": sent.id}
        if current:
            notice["previous"] = current["message"]
        try:
            await self._save(channel, notice)
        except Exception:
            with suppress(discord.NotFound):
                await for_bot(self.bot).delete_message(Priority.BACKGROUND, sent, reason=DeletionReason.OUTDATED)
            raise
        self._cancel_refresh(channel.id)
        await self._remove_previous(channel, notice)

    async def approve(self, channel: discord.TextChannel, text: str) -> None:
        async with self.lock(channel.id):
            await self._publish(channel, text)

    async def is_current_post(self, message: discord.Message) -> bool:
        channel_id = message.channel.id
        if channel_id not in self.active and channel_id not in self.locks:
            return False
        # The gateway may deliver the post before the send request returns its ID
        async with self.lock(channel_id):
            notice = self.active.get(channel_id)
            return notice is not None and message.id == notice["message"]

    async def refresh_settings(self, channel: discord.TextChannel) -> tuple[int, int]:
        settings = await self.config.guild(channel.guild).get_raw("notice_refresh", str(channel.id), default={})
        return (settings.get("seconds", DEFAULT_REFRESH_DELAY_SECONDS),
                settings.get("messages", DEFAULT_REFRESH_MESSAGE_COUNT))

    async def set_refresh(self, channel: discord.TextChannel, seconds: int, messages: int) -> None:
        if seconds < 1 or messages < 1:
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.set_refresh.enter_at_least_1_second_and_1"))
        await self.config.guild(channel.guild).set_raw(
            "notice_refresh", str(channel.id), value={"seconds": seconds, "messages": messages}
        )

    async def refresh(self, channel: discord.TextChannel, message_id: int) -> None:
        async with self.lock(channel.id):
            notice = self.active.get(channel.id)
            if not notice or message_id <= notice["message"]:
                return
            if batch := self.pending.get(channel.id):
                if not batch.ready.is_set():
                    batch.message_ids.add(message_id)
                    if len(batch.message_ids) >= batch.message_limit:
                        batch.ready.set()
                return
            seconds, message_limit = await self.refresh_settings(channel)
            if message_limit == 1:
                await self._publish(channel, notice["text"])
                return
            batch = PendingRefresh(message_limit, {message_id})
            self.pending[channel.id] = batch

        # The first listener waits. Later messages can wake it but never restart its timer
        try:
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(batch.ready.wait(), seconds)
            async with self.lock(channel.id):
                if self.pending.get(channel.id) is batch:
                    await self._publish(channel, notice["text"])
        finally:
            if self.pending.get(channel.id) is batch:
                del self.pending[channel.id]

    async def reconcile(self, channel: discord.TextChannel) -> None:
        async with self.lock(channel.id):
            if notice := self.active.get(channel.id):
                await self._remove_previous(channel, notice)
                message = await for_bot(self.bot).run(Priority.BACKGROUND, anext, channel.history(limit=1), None)
                if message is None or message.id != notice["message"]:
                    await self._publish(channel, notice["text"])

    async def clear(self, channel, *, deleted=False):
        async with self.lock(channel.id):
            if deleted:
                await self.config.guild(channel.guild).clear_raw("notice_refresh", str(channel.id))
            if notice := self.active.get(channel.id):
                if not deleted:
                    await self._remove_previous(channel, notice)
                    with suppress(discord.NotFound):
                        await for_bot(self.bot).delete_message(
                            Priority.BACKGROUND, channel.get_partial_message(notice["message"]), reason=DeletionReason.OUTDATED,
                        )
                await self._save(channel, None)
                self._cancel_refresh(channel.id)


class NoticePreview(discord.ui.View):
    def __init__(self, cog, channel, author_id, text):
        super().__init__(timeout=INTERACTIVE_VIEW_TIMEOUT_SECONDS)
        self.cog = cog
        self.channel = channel
        self.author_id = author_id
        self.text = text
        self.message = None
        self.decided = False
        label = catalog_text("nhmoderation.notice_preview.channel_label", channel_name=channel.name)
        self.add_item(discord.ui.Button(label=label[:MAX_BUTTON_LABEL], disabled=True))

    async def interaction_check(self, interaction):
        if interaction.user.id == self.author_id:
            return True
        await interaction.response.send_message(catalog_text("nhmoderation.interaction_check.only_the_moderator_who_opened_this_preview"), ephemeral=True)
        return False

    async def _finish(self, interaction, *, approve):
        if self.decided:
            await interaction.response.defer()
            return
        member = interaction.user
        channel = self.channel.guild.get_channel(self.channel.id)
        if approve and (channel is None or not channel.permissions_for(member).manage_messages):
            await interaction.response.send_message(catalog_text("nhmoderation.require_notice_permissions.you_need_manage_messages_in_the_notice"), ephemeral=True)
            return
        self.decided = True
        try:
            await interaction.response.defer()
            if approve:
                await self.cog.notices.approve(channel, self.text)
        except Exception as error:
            self.decided = False
            await self.cog.report_operational_error(
                guild_id=self.channel.guild.id, action="publish channel notice",
                error=error, channel_id=self.channel.id,
            )
            await for_bot(self.cog.bot).run_interaction_reply(interaction.followup.send, catalog_text("nhmoderation.finish.could_not_publish_the_notice"), ephemeral=True)
            return
        self.stop()
        with suppress(discord.NotFound):
            await for_bot(self.cog.bot).delete_message(Priority.REPLY, self.message, reason=DeletionReason.TEMPORARY)

    @discord.ui.button(label=catalog_text("nhmoderation.approve.approve"), style=discord.ButtonStyle.success)
    async def approve(self, interaction, button):
        await self._finish(interaction, approve=True)

    @discord.ui.button(label=catalog_text("nhmoderation.reject.reject"), style=discord.ButtonStyle.secondary)
    async def reject(self, interaction, button):
        await self._finish(interaction, approve=False)

    async def on_timeout(self):
        if self.message is not None and not self.decided:
            self.decided = True
            with suppress(discord.NotFound):
                await for_bot(self.cog.bot).delete_message(
                    Priority.BACKGROUND, self.message, reason=DeletionReason.TEMPORARY,
                )
