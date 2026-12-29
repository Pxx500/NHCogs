"""Configure and apply a channel's ordered preset reactions."""

from __future__ import annotations

import asyncio
import logging
import re
from http import HTTPStatus
from time import time

import aiohttp
import discord
from emoji import emoji_list
from redbot.core import commands

from NHCogs.command_reply import channel_is_private
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as catalog_text

from .removal_commands import resolve_member

log = logging.getLogger("red.NHModeration")
MAX_PRESET_REACTIONS = 20
REPOST_GRACE_SECONDS = 3600
REPOST_RETRY_SECONDS = 300
_UNKNOWN_EMOJI = 10014
_CUSTOM_EMOJI = re.compile(r"<a?:[A-Za-z0-9_]+:([0-9]+)>")


def emoji_key(token: str) -> int | str:
    match = _CUSTOM_EMOJI.fullmatch(token)
    return int(match[1]) if match else token.replace("\ufe0f", "")


def parse_reaction_order(guild: discord.Guild, text: str) -> tuple[str, ...]:
    spans = [(item["match_start"], item["match_end"], item["emoji"]) for item in emoji_list(text)]
    for match in _CUSTOM_EMOJI.finditer(text):
        emoji = guild.get_emoji(int(match[1]))
        if emoji is None:
            raise commands.UserFeedbackCheckFailure(
                catalog_text("nhmoderation.parse_reaction_order.choose_custom_emoji_from_this_server")
            )
        spans.append((match.start(), match.end(), str(emoji)))

    order = []
    end = 0
    for start, stop, token in sorted(spans):
        if text[end:start].strip():
            raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.parse_reaction_order.enter_only_emoji_together_or_separated_by"))
        order.append(token)
        end = stop
    if not order or text[end:].strip():
        raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.parse_reaction_order.enter_only_emoji_together_or_separated_by"))
    if len(order) > MAX_PRESET_REACTIONS:
        raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.parse_reaction_order.choose_up_to_emoji", max_preset_reactions=MAX_PRESET_REACTIONS))
    if len({emoji_key(token) for token in order}) != len(order):
        raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.parse_reaction_order.use_each_emoji_once"))
    return tuple(order)


def parse_alert_emoji(guild: discord.Guild, text: str) -> str:
    order = parse_reaction_order(guild, text)
    if len(order) != 1:
        raise commands.UserFeedbackCheckFailure(catalog_text("nhmoderation.reactions_alert_emoji.choose_one"))
    return order[0]


def can_seed_reactions(channel: discord.abc.GuildChannel, member: discord.Member | None) -> bool:
    if member is None:
        return False
    permissions = channel.permissions_for(member)
    return permissions.view_channel and permissions.read_message_history and permissions.add_reactions


async def add_preset_reactions(bot, message: discord.Message, emojis: tuple[str, ...], permission_notices: set[int]) -> None:
    channel_id = message.channel.id
    if can_seed_reactions(message.channel, message.guild.me):
        try:
            await _add_in_order(bot, message, emojis)
        except discord.Forbidden:
            pass
        else:
            permission_notices.discard(channel_id)
            return
    if channel_id not in permission_notices:
        permission_notices.add(channel_id)
        log.warning("Missing permission to add preset reactions in channel %s", channel_id)


async def _add_in_order(bot, message: discord.Message, emojis: tuple[str, ...]) -> None:
    channel_id = message.channel.id
    for token in emojis:
        try:
            key = emoji_key(token)
            reaction = message.guild.get_emoji(key) if isinstance(key, int) else token
            if reaction is None:
                continue
            await for_bot(bot).run_scoped(Priority.BACKGROUND, ("reactions", channel_id), message.add_reaction, reaction)
        except discord.NotFound as error:
            if error.code == _UNKNOWN_EMOJI:
                continue
            return
        except discord.RateLimited:
            log.warning("Rate limited while adding preset reactions in channel %s", channel_id)
            return
        except discord.HTTPException as error:
            if error.status == HTTPStatus.TOO_MANY_REQUESTS:
                log.warning("Rate limited while adding preset reactions in channel %s", channel_id)
                return
            if error.status != HTTPStatus.BAD_REQUEST:
                raise
            log.debug("Discord rejected preset %s in channel %s: %s", token, channel_id, error)


def reached_alert_threshold(message: discord.Message, token: str, threshold: int) -> bool:
    key = emoji_key(token)
    return any(
        emoji_key(str(reaction.emoji)) == key and reaction.normal_count >= threshold + int(reaction.me)
        for reaction in message.reactions
    )


async def flaggers(bot, message: discord.Message, token: str) -> set[int]:
    """Resolve individual accounts only for moderator warning reviews."""
    key = emoji_key(token)
    voters: set[int] = set()
    for reaction in message.reactions:
        if emoji_key(str(reaction.emoji)) != key:
            continue
        for kind, count in ((discord.ReactionType.normal, reaction.normal_count),
                            (discord.ReactionType.burst, reaction.burst_count)):
            if not count:
                continue
            users = reaction.users(type=kind, limit=None)
            while await for_bot(bot).run(Priority.REPLY, _read_voter_page, users, voters):
                pass
    return voters


async def _read_voter_page(users, voters):
    # discord.py fetches at most 100 voters per page
    for _ in range(100):
        user = await anext(users, None)
        if user is None:
            return False
        if not user.bot:
            voters.add(user.id)
    return True


async def warn_repost_author(cog, guild, settings, message):
    channel_id = await cog.config.guild(guild).repost_notice_channel()
    if not channel_id or channel_id == settings.alert_channel or message.author.bot or message.webhook_id:
        return False
    channel = guild.get_channel(channel_id)
    if channel is None or channel_is_private(guild, message.channel):
        return False
    try:
        author = await resolve_member(cog.bot, guild, message.author.id, priority=Priority.REPLY)
    except commands.UserFeedbackCheckFailure:
        return False
    if author is None:
        return False
    return await for_bot(cog.bot).run_message(
        Priority.REPLY, channel_id, _send_repost_notice, cog, guild, settings, message, channel, author=author,
    )


async def _send_repost_notice(cog, guild, settings, message, channel, *, author):
    pending = cog._repost_deadlines.guild(guild)
    if await pending.get_raw(message.id, default=None):
        return True
    # Reserve the deadline before the ping so a restart cannot repeat it
    record = {
        "channel": message.channel.id, "due": time() + REPOST_GRACE_SECONDS,
        "emoji": settings.repost_emoji, "threshold": settings.repost_threshold,
    }
    await pending.set_raw(message.id, value=record)
    author = guild.get_member(author.id) or author
    staff = guild.get_channel(settings.alert_channel)
    source = guild.get_channel(message.channel.id)
    if (cog._reaction_presets.get(guild.id) == settings
            and await cog.config.guild(guild).repost_notice_channel() == channel.id
            and guild.get_channel(channel.id) is channel
            and staff and channel_is_private(guild, staff)
            and source and not channel_is_private(guild, source)
            and source.permissions_for(author).view_channel and channel.permissions_for(author).view_channel
            and channel.permissions_for(guild.me).send_messages):
        content = catalog_text("nhmoderation.repost_notice", author=author.mention, jump_url=message.jump_url)
        try:
            sent = await channel.send(
                content, suppress_embeds=True,
                allowed_mentions=discord.AllowedMentions(users=[author], roles=False, everyone=False, replied_user=False),
            )
        except (discord.HTTPException, discord.RateLimited, OSError, aiohttp.ClientError, asyncio.TimeoutError):
            log.warning("Could not notify repost author for message %s", message.id)
        else:
            record["due"] = sent.created_at.timestamp() + REPOST_GRACE_SECONDS
            await pending.set_raw(message.id, value=record)
            return True
    await pending.clear_raw(message.id)
    return False


async def process_reposts(cog, now):
    """Check only the original post at expiry, regardless of its current reactions or age."""
    for guild_id, posts in (await cog._repost_deadlines.all_guilds()).items():
        guild = cog.bot.get_guild(guild_id)
        if not guild or guild.unavailable:
            continue
        pending = cog._repost_deadlines.guild(guild)
        for key, record in posts.items():
            if record["due"] > now:
                continue
            try:
                if await _deliver_repost(cog, guild, int(key), record):
                    await pending.clear_raw(key)
                    continue
            except Exception as error:
                await cog.report_operational_error(
                    guild_id=guild.id, action="send delayed repost alert", error=error,
                    channel_id=record["channel"], message_id=int(key),
                )
            if await pending.get_raw(key, default=None) == record:
                await pending.set_raw(key, "due", value=now + REPOST_RETRY_SECONDS)


async def _deliver_repost(cog, guild, message_id, record):
    settings = cog._reaction_presets.get(guild.id)
    if (not settings or not settings.enabled or not settings.repost_emoji or not settings.alert_channel
            or record["channel"] not in settings.channels or await cog.bot.cog_disabled_in_guild(cog, guild)):
        return True
    source = guild.get_channel(record["channel"])
    if source is None:
        return True
    gate = for_bot(cog.bot)
    try:
        message = await gate.run(Priority.BACKGROUND, source.fetch_message, message_id)
    except discord.NotFound:
        return True
    return await gate.run_message(
        Priority.REPLY, settings.alert_channel, cog._publish_reaction_alert,
        guild, settings, message, repost=True, delayed=record,
    )
