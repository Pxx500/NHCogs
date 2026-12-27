"""Maintain the channel overrides for moderation roles and JoinWatch isolation."""

from __future__ import annotations

import asyncio

import aiohttp
import discord

from ..discord_admission import Priority, for_bot
from .models import ROLE_SANCTIONS
from .mute_commands import text

SYNC_KEYS = {"smute": "sync", "voiceban": "voicesync", "voicemute": "voicemutesync", "shadowban": "shadowsync"}
_VOICE_DENIES = {"voiceban": ("connect", "speak"), "voicemute": ("speak",)}
_BATCH = 32

_MUTE_DENIES = (
    "send_messages",
    "send_messages_in_threads",
    "create_public_threads",
    "create_private_threads",
    "use_application_commands",
    "add_reactions",
    "speak",
)


async def joinwatch_settings(bot, guild):
    honeypot = bot.get_cog("Honeypot")
    if honeypot is None:
        return None, None
    config = honeypot.config.guild(guild)
    return await config.joinwatch_auto_role_id(), await config.captcha_channel()


def _targets(guild, action, exceptions):
    if action in _VOICE_DENIES:
        return guild.voice_channels, {}
    categories = guild.categories
    category_ids = {channel.id for channel in categories}
    children = [channel for channel in guild.channels if channel.id not in category_ids]
    inherited = {
        channel.id: channel.category_id
        for channel in children
        if channel.category_id is not None and channel.permissions_synced
    }
    # Do not let a category change lock a synced verification channel out
    protected = {inherited[cid] for cid in exceptions if cid in inherited}
    return [*(cat for cat in categories if cat.id not in protected), *children], inherited


async def _shadow_conflicts(channel, role, held_roles):
    # A member allow or another role's allow wins over a role deny
    for target, overwrite in channel.overwrites.items():
        if target.id in (channel.guild.id, role.id) or overwrite.view_channel is not True:
            continue
        if isinstance(target, discord.Member) and target.get_role(role.id):
            return True
        if isinstance(target, discord.Role):
            if not held_roles:
                # Read cached membership at most once per sync, only if a role allows access
                held_roles.add(role.id)
                for index, member in enumerate(channel.guild.members):
                    if index and index % _BATCH == 0:
                        await asyncio.sleep(0)
                    if member.get_role(role.id):
                        held_roles.update(item.id for item in member.roles)
            if target.id in held_roles:
                return True
    return False


def _changes(action, channel, overwrite, exceptions):
    if action == "shadowban":
        if channel.id in exceptions:
            # Remove our deny without granting access to a private channel
            return {"view_channel": None} if overwrite.view_channel is False else {}
        return {"view_channel": False} if overwrite.view_channel is not False else {}
    denies = _MUTE_DENIES if action == "smute" else _VOICE_DENIES[action]
    return {flag: False for flag in denies if getattr(overwrite, flag) is not False}


async def sync_mute_overwrites(
    bot, guild, role, *, reason: str, action="smute", channel=None, exceptions=frozenset(),
) -> tuple[int, list[str]]:
    if channel is None:
        channels, inherited = _targets(guild, action, exceptions)
    else:
        if action in _VOICE_DENIES and not isinstance(channel, discord.VoiceChannel):
            return 0, []
        channels, inherited = [channel], {}
    gate = for_bot(bot)
    held_roles = set()
    compliant = set()
    updated = 0
    failed = []
    for index, target in enumerate(channels):
        if index and index % _BATCH == 0:
            await asyncio.sleep(0)
        if action == "shadowban" and target.id not in exceptions and await _shadow_conflicts(target, role, held_roles):
            failed.append(text("shadow_conflict", channel=target.name))
        if inherited.get(target.id) in compliant:
            continue
        overwrite = target.overwrites_for(role)
        changes = _changes(action, target, overwrite, exceptions)
        if not changes:
            compliant.add(target.id)
            continue
        if guild.me is None or not target.permissions_for(guild.me).manage_roles:
            failed.append(f"#{target.name}")
            continue
        overwrite.update(**changes)
        if changes.get("view_channel", False) is None and overwrite.is_empty():
            overwrite = None
        try:
            await gate.run_scoped(
                Priority.BACKGROUND, ("channel-permissions", target.id),
                target.set_permissions, role, overwrite=overwrite, reason=reason,
            )
        except (discord.HTTPException, discord.RateLimited, aiohttp.ClientError, OSError, asyncio.TimeoutError):
            failed.append(f"#{target.name}")
        else:
            compliant.add(target.id)
            updated += 1
    return updated, failed


async def configured_roles(cog, guild):
    config = cog.config.guild(guild)
    shadow_id, captcha_id = await joinwatch_settings(cog.bot, guild)
    roles = {"shadowban": shadow_id}
    for action, spec in ROLE_SANCTIONS.items():
        roles[action] = await config.get_raw(spec.setting, default=None)
    exceptions = set(await config.get_raw("shadowban_exceptions", default=[]))
    if captcha_id:
        exceptions.add(captcha_id)
    return roles, exceptions


async def maintain(cog, guild, channel=None, *, shadow_only=False):
    if guild.unavailable or await cog.bot.cog_disabled_in_guild(cog, guild):
        return
    roles, exceptions = await configured_roles(cog, guild)
    for action, role_id in roles.items():
        if role_id is None or (shadow_only and action != "shadowban"):
            continue
        role = guild.get_role(role_id)
        try:
            if not role or role.is_default() or role.managed or list(roles.values()).count(role_id) > 1:
                raise ValueError(f"Unavailable or conflicting {action} role")
            _, failed = await sync_mute_overwrites(
                cog.bot, guild, role, action=action, channel=channel,
                exceptions=exceptions if action == "shadowban" else frozenset(),
                reason=text(f"{SYNC_KEYS[action]}_audit"),
            )
            if failed:
                raise RuntimeError(f"Could not configure {len(failed)} channels: {', '.join(failed[:10])}")
        except Exception as error:
            await cog._report_background_error(guild, f"maintain {action} permissions", error)
