"""Public current profiles and private historical names."""

from __future__ import annotations

import discord
from redbot.core import commands
from redbot.core.utils.chat_formatting import pagify
from redbot.core.utils.common_filters import (
    filter_invites,
    filter_mass_mentions,
    filter_various_mentions,
)

from NHCogs.command_overview import MAX_FIELD_VALUE_LENGTH
from NHCogs.command_reply import send_reply
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.gateway_capabilities import available, complete_guild_members
from NHCogs.messages import message as msg

from .profile_store import DISPLAY_NAME, NICKNAME, USERNAME

STATUS_EMOJI = {"online": "🟢", "idle": "🟠", "dnd": "🔴", "offline": "⚪"}
ACTIVITY_ORDER = ("custom", "playing", "listening", "streaming", "watching", "competing")
HISTORY_FIELDS = {
    USERNAME: "profiles.names.usernames",
    DISPLAY_NAME: "profiles.names.display_names",
    NICKNAME: "profiles.names.nicknames",
}


def _safe(value: str) -> str:
    escaped = discord.utils.escape_markdown(filter_invites(value))
    return filter_various_mentions(filter_mass_mentions(escaped))


def _date(value) -> str:
    if value is None:
        return msg("profiles.userinfo.unknown")
    return f"{discord.utils.format_dt(value)}\n{discord.utils.format_dt(value, 'R')}"


def _activities(member) -> str:
    first_activity = {}
    for activity in member.activities:
        first_activity.setdefault(activity.type.name, activity)
    lines = []
    for kind in ACTIVITY_ORDER:
        activity = first_activity.get(kind)
        if activity is None:
            continue
        name = activity.name
        if kind == "custom":
            emoji = getattr(activity, "emoji", None)
            name = " ".join(str(item) for item in (emoji, name) if item)
        elif isinstance(activity, discord.Spotify):
            name = " | ".join(item for item in (activity.title, activity.artist) if item)
        elif isinstance(activity, discord.Streaming):
            name = " | ".join(item for item in (name, activity.game) if item)
        if name:
            lines.append(msg(f"profiles.activity.{kind}", name=_safe(name)))
    return "\n".join(lines)


def _role_mentions(member) -> str:
    roles = tuple(role.mention for role in reversed(member.roles) if not role.is_default())
    if not roles:
        return ""
    full = ", ".join(roles)
    if len(full) <= MAX_FIELD_VALUE_LENGTH:
        return full
    selected = []
    length = 0
    for role in roles:
        suffix = msg("profiles.userinfo.more_roles", count=len(roles) - len(selected))
        if length + len(role) + 2 + len(suffix) > MAX_FIELD_VALUE_LENGTH:
            return f"{', '.join(selected)} {suffix}"
        selected.append(role)
        length += len(role) + 2
    return full


def _join_position(member, members) -> int | None:
    if members is None or member.joined_at is None or any(other.joined_at is None for other in members):
        return None
    joined = (member.joined_at, member.id)
    return 1 + sum((other.joined_at, other.id) < joined for other in members)


def userinfo_embed(ctx, member) -> discord.Embed:
    presence_available = available(ctx.bot, "presences")
    status = member.status.name if presence_available else None
    status_icon = STATUS_EMOJI.get(status, "")
    if presence_available and any(activity.type is discord.ActivityType.streaming for activity in member.activities):
        status_icon = "🟣"
    status_label = msg(f"profiles.status.{status}") if status in STATUS_EMOJI else msg("profiles.userinfo.unknown")
    activity = _activities(member) if presence_available else ""
    description = f"{status_icon} {status_label}".strip()
    if activity:
        description = f"{description}\n{activity}"[:4096]
    data = discord.Embed(description=description, colour=member.colour)
    data.add_field(name=msg("profiles.userinfo.created"), value=_date(member.created_at))
    data.add_field(name=msg("profiles.userinfo.joined"), value=_date(member.joined_at))
    roles = _role_mentions(member)
    if roles:
        data.add_field(name=msg("profiles.userinfo.roles"), value=roles, inline=False)

    voice_channel = member.voice.channel if member.voice else None
    if (
        voice_channel
        and voice_channel.permissions_for(ctx.author).view_channel
        and voice_channel.permissions_for(ctx.guild.default_role).view_channel
    ):
        data.add_field(
            name=msg("profiles.userinfo.voice"),
            value=msg("profiles.userinfo.voice_location", channel=voice_channel.mention, id=voice_channel.id),
            inline=False,
        )

    display_name = member.display_name
    name = str(member)
    if display_name != member.name:
        name = f"{name} ~ {display_name}"
    avatar = member.display_avatar.replace(static_format="png")
    data.set_author(name=_safe(name)[:256], url=avatar)
    data.set_thumbnail(url=avatar)
    position = _join_position(member, complete_guild_members(ctx.guild))
    if position is None:
        data.set_footer(text=msg("profiles.userinfo.id", user_id=member.id))
    else:
        data.set_footer(text=msg("profiles.userinfo.position", position=position, user_id=member.id))
    return data


def name_pages(histories: dict[str, list[str]]) -> tuple[str, ...]:
    sections = [
        f"**{msg(key)}** {', '.join(map(_safe, histories[category]))}"
        for category, key in HISTORY_FIELDS.items()
        if histories[category]
    ]
    if not sections:
        return (msg("profiles.names.empty"),)
    return tuple(pagify("\n\n".join(sections), delims=["\n\n", ", ", " "], escape_mass_mentions=False))


def _verified_requester(ctx):
    """Check the invoking moderator's permissions after admission and before disclosure."""
    guild = ctx.bot.get_guild(ctx.guild.id)
    member = guild.get_member(ctx.author.id) if guild and not guild.unavailable else None
    channel = guild.get_channel_or_thread(ctx.channel.id) if member else None
    if channel is None or not channel.permissions_for(member).manage_messages:
        raise commands.UserFeedbackCheckFailure(msg("shared.command_feedback.denied"))
    return member


async def deliver_names(ctx, histories: dict[str, list[str]]) -> None:
    requester = _verified_requester(ctx)
    try:
        # Opening a DM and sending its messages are separately admitted requests.
        async def open_dm():
            return await _verified_requester(ctx).create_dm()

        admission = for_bot(ctx.bot)
        dm = await admission.run_scoped(Priority.REPLY, ("create-dm", requester.id), open_dm)

        async def publish(page):
            _verified_requester(ctx)
            return await dm.send(page, allowed_mentions=discord.AllowedMentions.none())

        for page in name_pages(histories):
            await admission.run_message(Priority.REPLY, dm.id, publish, page)
    except discord.HTTPException:
        await send_reply(ctx, msg("profiles.names.dm_failed"), allowed_mentions=discord.AllowedMentions.none())
