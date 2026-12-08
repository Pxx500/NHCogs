"""Add a configured set of reactions to new messages.

The channel should deny Add Reactions for @everyone and allow it for the bot.
Members can still click reactions that are already on a message. Moderators may
keep Add Reactions so they can add other emojis themselves.

This feature never removes reactions, reads message text, or punishes anyone.
If the bot is offline, new messages simply have no preset reactions.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from http import HTTPStatus

import discord

from ..settings_store import ReactionPresetSettings

log = logging.getLogger("red.NHModeration")
MAX_PRESET_REACTIONS = 20
_MAX_EMOJI_LENGTH = 32
_IGNORED_EMOJI_CHARS = frozenset("\u200d\ufe0f\ufe0e\u20e3")
_SKIN_TONE_START = 0x1F3FB
_SKIN_TONE_STOP = 0x1F400
_SKIN_TONES = frozenset(chr(code) for code in range(_SKIN_TONE_START, _SKIN_TONE_STOP))
_KEYCAP_BASES = frozenset("0123456789#*")
_CUSTOM_EMOJI = re.compile(
    r"^<(?P<animated>a)?:(?P<name>[A-Za-z0-9_]{1,32}):(?P<id>[0-9]{1,20})>$"
)
_EMOJI_NAME = re.compile(r"[A-Za-z0-9_]{1,32}")
CHOOSE_EMOJI = "Choose a unicode emoji or a custom emoji from this server"
CHANNEL_PERMISSION_NOTE = (
    "Deny Add Reactions for @everyone in these channels and allow it for the bot. "
    "Moderators can keep Add Reactions so they can add other emojis. "
    "Members can still click the preset reactions. "
    "Preset reactions are never removed."
)


class PresetEmojiRejected(Exception):
    """The moderator's emoji cannot be stored as a preset."""


def is_unicode_emoji(text: str) -> bool:
    if not text or len(text) > _MAX_EMOJI_LENGTH:
        return False
    if any(char.isspace() or char in "<>:@" for char in text):
        return False
    meaningful = [
        char
        for char in text
        if char not in _IGNORED_EMOJI_CHARS and char not in _SKIN_TONES
    ]
    if not meaningful:
        return False
    keycap = "\u20e3" in text
    return all(
        not char.isascii() or (keycap and char in _KEYCAP_BASES) for char in meaningful
    )


def emoji_key(token: str) -> str:
    match = _CUSTOM_EMOJI.fullmatch(token)
    if match is not None:
        return f"custom:{match.group('id')}"
    return f"unicode:{token}"


def contains_emoji(emojis: tuple[str, ...], token: str) -> bool:
    key = emoji_key(token)
    return any(emoji_key(item) == key for item in emojis)


def without_emoji(emojis: tuple[str, ...], token: str) -> tuple[str, ...]:
    key = emoji_key(token)
    return tuple(item for item in emojis if emoji_key(item) != key)


def _guild_emoji(guild: object, emoji_id: int) -> object | None:
    getter = getattr(guild, "get_emoji", None)
    if callable(getter):
        found = getter(emoji_id)
        if found is not None:
            return found
    for item in getattr(guild, "emojis", ()) or ():
        if getattr(item, "id", None) == emoji_id:
            return item
    return None


def _custom_token(name: object, emoji_id: int, *, animated: bool) -> str:
    safe = name if isinstance(name, str) and _EMOJI_NAME.fullmatch(name) else "emoji"
    marker = "a" if animated else ""
    return f"<{marker}:{safe}:{emoji_id}>"


def _custom_from_guild(guild: object, emoji_id: int) -> str:
    found = _guild_emoji(guild, emoji_id)
    if found is None:
        raise PresetEmojiRejected(CHOOSE_EMOJI)
    return _custom_token(
        getattr(found, "name", None),
        emoji_id,
        animated=bool(getattr(found, "animated", False)),
    )


def preset_token(guild: object, emoji: object) -> str:
    """Return the reaction string stored and later passed to add_reaction."""
    if isinstance(emoji, str):
        text = emoji.strip()
        match = _CUSTOM_EMOJI.fullmatch(text)
        if match is not None:
            return _custom_from_guild(guild, int(match.group("id")))
        if is_unicode_emoji(text):
            return text
        raise PresetEmojiRejected(CHOOSE_EMOJI)
    emoji_id = getattr(emoji, "id", None)
    if isinstance(emoji_id, int):
        return _custom_from_guild(guild, emoji_id)
    name = getattr(emoji, "name", None)
    if isinstance(name, str):
        return preset_token(guild, name)
    raise PresetEmojiRejected(CHOOSE_EMOJI)


def preset_emojis_for(
    message: discord.Message,
    settings: ReactionPresetSettings | None,
    bot_id: int | None,
) -> tuple[str, ...] | None:
    """Emojis to add, or None when this message is outside the feature."""
    if settings is None or not settings.enabled or not settings.emojis:
        return None
    channel_id = getattr(getattr(message, "channel", None), "id", None)
    if channel_id not in settings.channels:
        return None
    is_system = getattr(message, "is_system", None)
    if callable(is_system) and is_system():
        return None
    author_id = getattr(getattr(message, "author", None), "id", None)
    if bot_id is not None and author_id == bot_id:
        return None
    return settings.emojis


def _is_rate_limited(error: BaseException) -> bool:
    return type(error).__name__ == "RateLimited" or getattr(error, "status", None) == HTTPStatus.TOO_MANY_REQUESTS


def _cached_add_reactions(message: discord.Message) -> bool | None:
    me = getattr(getattr(message, "guild", None), "me", None)
    permissions_for = getattr(getattr(message, "channel", None), "permissions_for", None)
    if me is None or not callable(permissions_for):
        return None
    permissions = permissions_for(me)
    denied = (
        getattr(permissions, "view_channel", None) is False
        or getattr(permissions, "add_reactions", None) is False
    )
    return not denied


def _stop_for_http_error(error: discord.HTTPException, channel_id: int) -> bool:
    if _is_rate_limited(error):
        log.warning("Preset reactions hit a rate limit in channel %s", channel_id)
        return True
    status = getattr(error, "status", None)
    if status is not None and status < HTTPStatus.INTERNAL_SERVER_ERROR:
        log.debug(
            "Skipping one preset reaction in channel %s after Discord status %s",
            channel_id,
            status,
        )
        return False
    log.warning("Preset reactions stopped after a Discord error in channel %s", channel_id)
    return True


async def add_preset_reactions(
    message: discord.Message,
    emojis: tuple[str, ...],
    *,
    note_missing_permission: Callable[[int], None],
    clear_permission_notice: Callable[[int], None],
) -> None:
    """Add each preset. Missing permissions and rate limits stop the rest."""
    channel_id = message.channel.id
    if _cached_add_reactions(message) is False:
        note_missing_permission(channel_id)
        return
    reached_discord = False
    for emoji in emojis:
        try:
            await message.add_reaction(emoji)
        except discord.NotFound:
            return
        except discord.Forbidden:
            note_missing_permission(channel_id)
            return
        except discord.HTTPException as error:
            if _stop_for_http_error(error, channel_id):
                return
            reached_discord = True
        except Exception as error:
            if _is_rate_limited(error):
                log.warning("Preset reactions hit a rate limit in channel %s", channel_id)
                return
            raise
        else:
            reached_discord = True
    if reached_discord:
        clear_permission_notice(channel_id)
