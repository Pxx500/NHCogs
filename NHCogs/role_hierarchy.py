"""Check that a moderator may choose which role the bot assigns."""

from __future__ import annotations

import discord
from redbot.core import commands

from NHCogs.messages import message as discord_text


async def require_role_below_member(
    bot, guild: discord.Guild, member: discord.Member, role: discord.Role
) -> None:
    """Follow Discord's own rule, so the bot cannot hand out a role its moderator could not."""
    if member.id == guild.owner_id or member.top_role > role or await bot.is_owner(member):
        return
    raise commands.UserFeedbackCheckFailure(discord_text("shared.role_hierarchy.role_too_high"))
