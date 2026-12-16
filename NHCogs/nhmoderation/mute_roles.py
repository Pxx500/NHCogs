"""Maintain channel overrides for server mutes and voice bans."""

from __future__ import annotations

import discord

from ..discord_admission import Priority, for_bot

_MUTE_DENIES = (
    "send_messages",
    "send_messages_in_threads",
    "create_public_threads",
    "create_private_threads",
    "use_application_commands",
    "add_reactions",
    "speak",
)


def _server_mute_channels(guild):
    categories = guild.categories
    category_ids = {channel.id for channel in categories}
    channels = [*categories, *(channel for channel in guild.channels if channel.id not in category_ids)]
    inherited = {
        channel.id: channel.category_id
        for channel in channels
        if channel.category_id is not None and channel.permissions_synced
    }
    return channels, inherited


async def sync_mute_overwrites(bot, guild, role, *, reason: str, voice_ban: bool = False) -> tuple[int, list[str]]:
    if voice_ban:
        # A category overwrite would also affect its non-voice children
        channels, inherited = guild.voice_channels, {}
        denies = ("connect", "speak")
    else:
        channels, inherited = _server_mute_channels(guild)
        denies = _MUTE_DENIES
    gate = for_bot(bot)
    compliant = set()
    updated = 0
    failed = []
    for channel in channels:
        # A category edit updates its synced children automatically
        if inherited.get(channel.id) in compliant:
            continue
        overwrite = channel.overwrites_for(role)
        missing = {flag: False for flag in denies if getattr(overwrite, flag) is not False}
        if not missing:
            compliant.add(channel.id)
            continue
        if guild.me is None or not channel.permissions_for(guild.me).manage_roles:
            failed.append(f"#{channel.name}")
            continue
        overwrite.update(**missing)
        try:
            await gate.run_scoped(
                Priority.BACKGROUND, ("channel-permissions", channel.id),
                channel.set_permissions, role, overwrite=overwrite, reason=reason,
            )
        except (discord.HTTPException, OSError):
            failed.append(f"#{channel.name}")
        else:
            compliant.add(channel.id)
            updated += 1
    return updated, failed
