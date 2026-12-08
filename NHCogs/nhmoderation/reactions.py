"""Configure and apply a channel's ordered preset reactions."""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from http import HTTPStatus

import discord
from emoji import emoji_list
from redbot.core import commands

from ..settings_store import ReactionPresetSettings

log = logging.getLogger("red.NHModeration")
MAX_PRESET_REACTIONS = 20
_UNKNOWN_EMOJI = 10014
_CUSTOM_EMOJI = re.compile(r"<a?:[A-Za-z0-9_]+:([0-9]+)>")
CHANNEL_PERMISSION_NOTE = (
    "Deny Add Reactions for @everyone so members can only click existing reactions. "
    "Allow View Channel, Read Message History and Add Reactions for the bot."
)


def _emoji_key(token: str) -> int | str:
    match = _CUSTOM_EMOJI.fullmatch(token)
    return int(match[1]) if match else token


def parse_reaction_order(guild: discord.Guild, text: str) -> tuple[str, ...]:
    spans = [(item["match_start"], item["match_end"], item["emoji"]) for item in emoji_list(text)]
    for match in _CUSTOM_EMOJI.finditer(text):
        emoji = guild.get_emoji(int(match[1]))
        if emoji is None:
            raise commands.UserFeedbackCheckFailure("Choose custom emoji from this server.")
        spans.append((match.start(), match.end(), str(emoji)))

    order = []
    end = 0
    for start, stop, token in sorted(spans):
        if text[end:start].strip():
            raise commands.UserFeedbackCheckFailure("Enter only emoji, together or separated by spaces.")
        order.append(token)
        end = stop
    if not order or text[end:].strip():
        raise commands.UserFeedbackCheckFailure("Enter only emoji, together or separated by spaces.")
    if len(order) > MAX_PRESET_REACTIONS:
        raise commands.UserFeedbackCheckFailure(f"Choose up to {MAX_PRESET_REACTIONS} emoji.")
    if len({_emoji_key(token.replace("\ufe0f", "")) for token in order}) != len(order):
        raise commands.UserFeedbackCheckFailure("Use each emoji once.")
    return tuple(order)


def move_reaction(settings: ReactionPresetSettings, source: int, destination: int) -> ReactionPresetSettings:
    order = list(settings.emojis)
    if not order:
        raise commands.UserFeedbackCheckFailure("Set the reaction list first.")
    if not (1 <= source <= len(order) and 1 <= destination <= len(order)):
        raise commands.UserFeedbackCheckFailure(f"Choose positions from 1 to {len(order)}.")
    order.insert(destination - 1, order.pop(source - 1))
    return replace(settings, emojis=tuple(order))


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
            key = _emoji_key(token)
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
