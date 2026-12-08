"""Configure and apply a channel's ordered preset reactions."""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from http import HTTPStatus

import discord
from emoji import is_emoji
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


def with_emoji(settings: ReactionPresetSettings, guild: discord.Guild, token: str) -> ReactionPresetSettings:
    key = _emoji_key(token)
    if isinstance(key, int):
        emoji = guild.get_emoji(key)
        if emoji is None:
            raise commands.UserFeedbackCheckFailure("Choose a custom emoji from this server")
        token = str(emoji)
    elif not is_emoji(token):
        raise commands.UserFeedbackCheckFailure("Choose a single Unicode emoji or a custom emoji from this server")
    if any(_emoji_key(item) == key for item in settings.emojis):
        raise commands.UserFeedbackCheckFailure("That emoji is already a preset")
    if len(settings.emojis) >= MAX_PRESET_REACTIONS:
        raise commands.UserFeedbackCheckFailure(f"A message can have at most {MAX_PRESET_REACTIONS} reactions")
    return replace(settings, emojis=(*settings.emojis, token))


def without_emoji(settings: ReactionPresetSettings, token: str) -> ReactionPresetSettings:
    key = _emoji_key(token)
    emojis = tuple(item for item in settings.emojis if _emoji_key(item) != key)
    if emojis == settings.emojis:
        raise commands.UserFeedbackCheckFailure("That emoji is not a preset")
    return replace(settings, emojis=emojis)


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
