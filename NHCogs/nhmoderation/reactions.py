"""Configure and apply a channel's ordered preset reactions."""

from __future__ import annotations

import logging
import re
from http import HTTPStatus

import discord
from emoji import emoji_list
from redbot.core import commands

log = logging.getLogger("red.NHModeration")
MAX_PRESET_REACTIONS = 20
ALERT_THRESHOLD = 11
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
            raise commands.UserFeedbackCheckFailure("Choose custom emoji from this server")
        spans.append((match.start(), match.end(), str(emoji)))

    order = []
    end = 0
    for start, stop, token in sorted(spans):
        if text[end:start].strip():
            raise commands.UserFeedbackCheckFailure("Enter only emoji, together or separated by spaces")
        order.append(token)
        end = stop
    if not order or text[end:].strip():
        raise commands.UserFeedbackCheckFailure("Enter only emoji, together or separated by spaces")
    if len(order) > MAX_PRESET_REACTIONS:
        raise commands.UserFeedbackCheckFailure(f"Choose up to {MAX_PRESET_REACTIONS} emoji")
    if len({emoji_key(token) for token in order}) != len(order):
        raise commands.UserFeedbackCheckFailure("Use each emoji once")
    return tuple(order)


def can_seed_reactions(channel: discord.abc.GuildChannel, member: discord.Member | None) -> bool:
    if member is None:
        return False
    permissions = channel.permissions_for(member)
    return permissions.view_channel and permissions.read_message_history and permissions.add_reactions


async def add_preset_reactions(message: discord.Message, emojis: tuple[str, ...], permission_notices: set[int]) -> None:
    channel_id = message.channel.id
    if can_seed_reactions(message.channel, message.guild.me):
        try:
            await _add_in_order(message, emojis)
        except discord.Forbidden:
            pass
        else:
            permission_notices.discard(channel_id)
            return
    if channel_id not in permission_notices:
        permission_notices.add(channel_id)
        log.warning("Missing permission to add preset reactions in channel %s", channel_id)


async def _add_in_order(message: discord.Message, emojis: tuple[str, ...]) -> None:
    channel_id = message.channel.id
    for token in emojis:
        try:
            key = emoji_key(token)
            reaction = message.guild.get_emoji(key) if isinstance(key, int) else token
            if reaction is None:
                continue
            await message.add_reaction(reaction)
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


async def reached_alert_threshold(message: discord.Message, token: str) -> bool:
    key = emoji_key(token)
    for reaction in message.reactions:
        if emoji_key(str(reaction.emoji)) != key or reaction.count < ALERT_THRESHOLD:
            continue
        voters = set()
        for kind, count in ((discord.ReactionType.normal, reaction.normal_count),
                            (discord.ReactionType.burst, reaction.burst_count)):
            if count:
                async for user in reaction.users(type=kind, limit=None):
                    if not user.bot:
                        voters.add(user.id)
                        if len(voters) == ALERT_THRESHOLD:
                            return True
    return False
