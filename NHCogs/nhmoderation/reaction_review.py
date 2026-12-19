"""Moderator review of reaction alerts and confirmed zero-point warnings."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, replace

import discord
from redbot.core import commands

from ..command_reply import (
    INTERACTIVE_VIEW_TIMEOUT_SECONDS,
    channel_is_private,
    send_followup,
    send_private_reply,
)
from ..discord_admission import DeletionReason, Priority, for_bot
from ..discord_links import MESSAGE_LINK_PATTERN
from ..messages import message
from .case_messages import pack
from .case_messages import text as case_text
from .reactions import emoji_key, flaggers
from .removal_commands import SQLITE_ID_LIMIT, resolve_member
from .sanctions import SanctionRejected, check_hierarchy

NO_MENTIONS = discord.AllowedMentions.none()
DELIVERY_ERRORS = (discord.HTTPException, discord.RateLimited, OSError, asyncio.TimeoutError)


def text(key, **values):
    return message(f"nhmoderation.flags.{key}", **values)


def staff_channel(cog, guild, channel_id, actor_id, *, require_alert=False):
    if not guild or guild.unavailable or cog.bot.get_cog("NHModeration") is not cog:
        return False
    channel = guild.get_channel_or_thread(channel_id)
    member = guild.get_member(actor_id)
    if require_alert:
        settings = cog._reaction_presets.get(guild.id)
        if not settings or settings.alert_channel != channel_id:
            return False
    return bool(
        channel and member
        and channel_is_private(guild, channel) and channel.permissions_for(member).manage_messages
    )


@dataclass(frozen=True)
class FlaggedPost:
    channel_id: int
    message_id: int
    emoji: str
    alert_id: int | None = None

    def available(self, cog, guild):
        settings = cog._reaction_presets.get(guild.id)
        return bool(
            settings and settings.enabled and settings.alert_emoji
            and emoji_key(settings.alert_emoji) == emoji_key(self.emoji)
            and self.channel_id in settings.channels and guild.get_channel(self.channel_id)
        )

    async def voters(self, cog, guild):
        if not self.available(cog, guild):
            raise commands.UserFeedbackCheckFailure(text("unavailable"))
        channel = guild.get_channel(self.channel_id)
        try:
            post = await for_bot(cog.bot).run(Priority.REPLY, channel.fetch_message, self.message_id)
            return await flaggers(cog.bot, post, self.emoji)
        except (discord.HTTPException, discord.RateLimited) as error:
            raise commands.UserFeedbackCheckFailure(text("unreadable")) from error

    def request_id(self, member_id):
        return f"flag-warning:{self.message_id}:{member_id}"


async def eligible_members(cog, guild, actor, post):
    eligible = []
    for user_id in sorted(await post.voters(cog, guild)):
        member = await resolve_member(cog.bot, guild, user_id, priority=Priority.REPLY)
        if member is None:
            continue
        try:
            await check_hierarchy(cog.bot, guild, actor, member)
        except SanctionRejected:
            continue
        if await cog.sanctions.completed_case(guild.id, post.request_id(user_id), user_id) is None:
            eligible.append(user_id)
    return eligible


async def show_preview(cog, guild, actor, post, reason, *, ctx=None, interaction=None):
    if not cog.sanctions.enabled(guild.id):
        raise commands.UserFeedbackCheckFailure(message("nhmoderation.cases.not_ready"))
    members = await eligible_members(cog, guild, actor, post)
    channel_id = ctx.channel.id if ctx else interaction.channel_id
    if not members:
        raise commands.UserFeedbackCheckFailure(text("empty"))
    url = f"https://discord.com/channels/{guild.id}/{post.channel_id}/{post.message_id}"
    preview = text("preview", count=len(members), emoji=post.emoji, url=url, reason=reason)
    mentions = " ".join(f"<@{member_id}>" for member_id in members)
    pages = list(pack([f"{preview}\n{mentions}"]))
    require_alert = interaction is not None or post.alert_id is not None

    async def send_page(content, **kwargs):
        if not staff_channel(cog, guild, channel_id, actor.id, require_alert=require_alert):
            raise commands.UserFeedbackCheckFailure(text("denied"))
        if ctx:
            return await send_private_reply(ctx, content, allowed_mentions=NO_MENTIONS, suppress_embeds=True, **kwargs)
        return await send_followup(
            interaction, content, allowed_mentions=NO_MENTIONS, ephemeral=True, suppress_embeds=True, wait=True, **kwargs,
        )

    view = WarningPrompt(cog, post, reason, members, guild_id=guild.id, channel_id=channel_id,
                         actor_id=actor.id, ephemeral=interaction is not None)
    try:
        for content in pages[:-1]:
            view.earlier_pages.append(await send_page(content))
        view.prompt = await send_page(pages[-1], view=view)
    finally:
        if view.prompt is None:
            view.stop()


class WarningPrompt(discord.ui.View):
    def __init__(self, cog, post, reason, members, *, guild_id, channel_id, actor_id, ephemeral):
        super().__init__(timeout=INTERACTIVE_VIEW_TIMEOUT_SECONDS)
        self.cog = cog
        self.guild_id = guild_id
        self.channel_id = channel_id
        self.actor_id = actor_id
        self.ephemeral = ephemeral
        self.post = post
        self.reason = reason
        self.members = members
        self.earlier_pages = []
        self.prompt = None
        self.closed = False
        for label, style, callback in (
            ("warn", discord.ButtonStyle.danger, self.confirm),
            ("skip", discord.ButtonStyle.secondary, self.cancel),
        ):
            button = discord.ui.Button(label=text(label), style=style)
            button.callback = callback
            self.add_item(button)

    def authorized(self, interaction):
        guild = self.cog.bot.get_guild(self.guild_id)
        return (
            interaction.guild_id == self.guild_id and interaction.channel_id == self.channel_id
            and interaction.user.id == self.actor_id
            and staff_channel(self.cog, guild, self.channel_id, self.actor_id,
                              require_alert=self.ephemeral or self.post.alert_id is not None)
            and self.post.available(self.cog, guild)
        )

    async def cancel(self, interaction):
        if not await self.claim(interaction):
            return
        if self.ephemeral:
            await interaction.response.defer()
            await self.dismiss(interaction)
        else:
            await interaction.response.edit_message(content=text("cancelled"), view=None)

    async def dismiss(self, interaction):
        # A failed cleanup must not suggest that the moderator should repeat the action
        gate = for_bot(self.cog.bot)
        try:
            await gate.run_interaction_reply(interaction.delete_original_response)
        except DELIVERY_ERRORS:
            pass
        for page in self.earlier_pages:
            try:
                if self.ephemeral:
                    await gate.run_interaction_reply(page.delete)
                else:
                    await gate.delete_message(
                        Priority.REPLY, page, reason=DeletionReason.TEMPORARY, scope=("messages", self.channel_id),
                    )
            except DELIVERY_ERRORS:
                pass

    async def claim(self, interaction):
        if self.closed or not self.authorized(interaction):
            await interaction.response.send_message(message("nhmoderation.cases.denied"), ephemeral=True)
            return False
        self.closed = True
        self.stop()
        return True

    async def confirm(self, interaction):
        if not await self.claim(interaction):
            return
        await interaction.response.defer()
        try:
            key = self.post.alert_id or self.post.message_id
            async with self.cog._reaction_reviews.setdefault(key, asyncio.Lock()):
                result = await self.issue(interaction)
        except commands.UserFeedbackCheckFailure as error:
            result = str(error)
        if result is None or (not self.ephemeral and not self.authorized(interaction)):
            await self.dismiss(interaction)
            return
        await for_bot(self.cog.bot).run_interaction_reply(
            interaction.edit_original_response, content=result, view=None, allowed_mentions=NO_MENTIONS,
        )

    async def issue(self, interaction):
        guild = self.cog.bot.get_guild(self.guild_id)
        if not self.authorized(interaction) or await self.cog.bot.cog_disabled_in_guild(self.cog, guild):
            raise commands.UserFeedbackCheckFailure(text("denied"))
        alert = None
        if self.post.alert_id is not None:
            alert, current_post = await read_alert(self.cog, guild, guild.get_channel(self.channel_id), self.post.alert_id)
            if current_post != self.post:
                raise commands.UserFeedbackCheckFailure(text("unavailable"))
        current = await self.post.voters(self.cog, guild)
        if not self.authorized(interaction):
            return text("denied")
        requests = {uid: self.post.request_id(uid) for uid in self.members if uid in current}
        _, warned = await self.cog.sanctions.warn_group(
            guild, guild.get_member(self.actor_id), requests, f"warnflags:{interaction.id}", self.reason,
            members_only=True, authorized=lambda: self.authorized(interaction),
        )
        skipped = len(self.members) - warned
        if alert is None:
            return case_text("group_result", count=warned, skipped=skipped)
        if not warned:
            return text("empty")
        status = text("warned", count=warned)
        if skipped:
            status = text("partial", status=status, skipped=skipped)
        if alert.content.endswith("\n" + text("marked_false", moderator=self.actor_id)):
            content = text("with_warnings", alert=alert.content, status=status)
        else:
            content = text("warning_review", alert=alert.content, status=status, moderator=self.actor_id)
        try:
            await update_alert(self.cog, interaction, self.post, alert, content)
        except (*DELIVERY_ERRORS, commands.UserFeedbackCheckFailure):
            return text("update_failed", count=warned)
        return None

    async def on_timeout(self):
        self.closed = True
        if self.prompt is None:
            return
        gate = for_bot(self.cog.bot)
        try:
            if self.ephemeral:
                await gate.run_interaction_reply(self.prompt.edit, content=text("expired"), view=None)
            else:
                await gate.run_message(Priority.REPLY, self.channel_id, self.prompt.edit, content=text("expired"), view=None)
        except (discord.HTTPException, discord.RateLimited):
            # Controls have already expired even if Discord cannot update the message
            pass

    async def on_error(self, interaction, error, item):
        await self.cog._report_background_error(interaction.guild, "warn reaction flags", error)
        await send_followup(interaction, text("error"), ephemeral=True)


def parse_post(guild, link, emoji):
    match = MESSAGE_LINK_PATTERN.fullmatch(link)
    if not match or int(match[1]) != guild.id or not all(0 < int(part) < SQLITE_ID_LIMIT for part in match.groups()):
        raise commands.UserFeedbackCheckFailure(text("invalid"))
    if not emoji:
        raise commands.UserFeedbackCheckFailure(text("unavailable"))
    return FlaggedPost(int(match[2]), int(match[3]), emoji)


async def alert_post(cog, guild, alert):
    settings = cog._reaction_presets.get(guild.id)
    first_line, _, verdict = alert.content.partition("\n")
    token, _, rest = first_line.partition(" ")
    count = rest.partition(" ")[0]
    if alert.author.id != cog.bot.user.id or alert.webhook_id or not count.isdecimal():
        raise commands.UserFeedbackCheckFailure(text("invalid"))
    if not settings or not settings.alert_emoji or emoji_key(token) != emoji_key(settings.alert_emoji):
        raise commands.UserFeedbackCheckFailure(text("unavailable"))
    link = rest.rsplit(" ", 1)[-1]
    expected = message(
        "nhmoderation.check_reaction_alert.flagged_a_message", alert_emoji=token,
        alert_people=replace(settings, alert_threshold=int(count)).alert_people, jump_url=link,
    )
    if expected != first_line:
        raise commands.UserFeedbackCheckFailure(text("invalid"))
    if verdict:
        reviewer = re.search(r"<@([0-9]+)>", verdict)
        if not reviewer or verdict != text("marked_false", moderator=reviewer[1]):
            raise commands.UserFeedbackCheckFailure(text("reviewed"))
    post = parse_post(guild, link, settings.alert_emoji)
    if not await cog._settings_store.has_reaction_alert(guild.id, post.message_id):
        raise commands.UserFeedbackCheckFailure(text("alert_expired"))
    return replace(post, alert_id=alert.id)


async def read_alert(cog, guild, channel, alert_id):
    try:
        alert = await for_bot(cog.bot).run(Priority.REPLY, channel.fetch_message, alert_id)
    except (discord.HTTPException, discord.RateLimited) as error:
        raise commands.UserFeedbackCheckFailure(text("invalid")) from error
    return alert, await alert_post(cog, guild, alert)


async def update_alert(cog, interaction, post, alert, content):
    async def update():
        guild = cog.bot.get_guild(interaction.guild_id)
        if not (staff_channel(cog, guild, interaction.channel_id, interaction.user.id, require_alert=True)
                and post.available(cog, guild)):
            raise commands.UserFeedbackCheckFailure(text("denied"))
        await alert.edit(content=content, view=None, allowed_mentions=NO_MENTIONS)

    await for_bot(cog.bot).run_message(Priority.REPLY, interaction.channel_id, update)


async def warnflags(cog, ctx, arguments):
    guild = ctx.guild
    parts = arguments.split(maxsplit=1)
    if not staff_channel(cog, guild, ctx.channel.id, ctx.author.id):
        raise commands.UserFeedbackCheckFailure(text("denied"))
    settings = cog._reaction_presets.get(guild.id)
    if not settings:
        raise commands.UserFeedbackCheckFailure(text("unavailable"))
    if parts:
        link = parts[0]
        if link.startswith("<") and link.endswith(">"):
            link = link[1:-1]
        post = parse_post(guild, link, settings.alert_emoji)
    else:
        reference = ctx.message.reference
        if settings.alert_channel != ctx.channel.id or reference.channel_id != ctx.channel.id or not reference.message_id:
            raise commands.UserFeedbackCheckFailure(text("invalid"))
        _, post = await read_alert(cog, guild, ctx.channel, reference.message_id)
    reason = parts[1] if len(parts) > 1 else text("reason")
    await show_preview(cog, guild, ctx.author, post, reason, ctx=ctx)


class ReactionAlertView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        for label, style, callback in (
            ("valid", discord.ButtonStyle.success, self.valid),
            ("false", discord.ButtonStyle.secondary, self.false_positive),
        ):
            button = discord.ui.Button(label=text(label), style=style, custom_id=f"nhmod:flags:{label}")
            button.callback = callback
            self.add_item(button)

    async def valid(self, interaction):
        await self.review(interaction, valid=True)

    async def false_positive(self, interaction):
        await self.review(interaction, valid=False)

    async def review(self, interaction, *, valid):
        bot = interaction.client
        cog = bot.get_cog("NHModeration")
        guild = bot.get_guild(interaction.guild_id)
        actor = interaction.user
        channel_id = interaction.channel_id
        if not cog or not staff_channel(cog, guild, channel_id, actor.id, require_alert=True):
            await interaction.response.send_message(text("denied"), ephemeral=True)
            return
        await interaction.response.defer()
        try:
            if not cog.sanctions.enabled(guild.id) or await bot.cog_disabled_in_guild(cog, guild):
                raise commands.UserFeedbackCheckFailure(text("denied"))
            channel = guild.get_channel(channel_id)
            async with cog._reaction_reviews.setdefault(interaction.message.id, asyncio.Lock()):
                alert, post = await read_alert(cog, guild, channel, interaction.message.id)
                if "\n" in alert.content:
                    raise commands.UserFeedbackCheckFailure(text("reviewed"))
                mark = text("marked_valid" if valid else "marked_false", moderator=actor.id)

                await update_alert(cog, interaction, post, alert, f"{alert.content}\n{mark}")
            if not valid:
                await show_preview(cog, guild, actor, post, text("reason"), interaction=interaction)
        except commands.UserFeedbackCheckFailure as error:
            await send_followup(interaction, str(error), ephemeral=True, allowed_mentions=NO_MENTIONS)
        except (discord.HTTPException, discord.RateLimited):
            await send_followup(interaction, text("unreadable"), ephemeral=True)

    async def on_error(self, interaction, error, item):
        cog = interaction.client.get_cog("NHModeration")
        if cog:
            await cog._report_background_error(interaction.guild, "review reaction alert", error)
        await send_followup(interaction, text("error"), ephemeral=True)
