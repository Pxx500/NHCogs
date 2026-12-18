"""Configure and apply a channel's ordered preset reactions."""

from __future__ import annotations

import logging
import re
from http import HTTPStatus

import discord
from emoji import emoji_list
from redbot.core import commands

from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as catalog_text

log = logging.getLogger("red.NHModeration")
MAX_PRESET_REACTIONS = 20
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


async def reached_alert_threshold(bot, message: discord.Message, token: str, threshold: int) -> bool:
    return len(await flaggers(bot, message, token, threshold=threshold)) >= threshold


async def flaggers(bot, message: discord.Message, token: str, *, threshold: int | None = None) -> set[int]:
    """Read distinct human flags, stopping early only for threshold checks."""
    key = emoji_key(token)
    voters: set[int] = set()
    for reaction in message.reactions:
        if emoji_key(str(reaction.emoji)) != key:
            continue
        # Skip the voter lookup when even the upper bound is below the threshold
        if threshold is not None and reaction.count - reaction.me - reaction.me_burst < threshold:
            continue
        for kind, count in ((discord.ReactionType.normal, reaction.normal_count),
                            (discord.ReactionType.burst, reaction.burst_count)):
            if not count:
                continue
            users = reaction.users(type=kind, limit=None)
            while True:
                has_more = await for_bot(bot).run(Priority.REPLY, _read_voter_page, users, voters, threshold)
                if len(voters) == threshold:
                    return voters
                if not has_more:
                    break
    return voters


async def _read_voter_page(users, voters, threshold):
    # discord.py fetches at most 100 voters per page
    for _ in range(100):
        user = await anext(users, None)
        if user is None:
            return False
        if not user.bot:
            voters.add(user.id)
            if len(voters) == threshold:
                return False
    return True
