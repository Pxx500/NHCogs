"""Keep every NHCogs feature inside the servers it was built for."""

from __future__ import annotations

import functools

import discord

APPROVED_GUILD_IDS = frozenset({181078474394566657})  # GTNH

# Data stored for a server is deleted when the bot leaves it, approved or not
_CLEANUP_EVENTS = frozenset({"on_guild_remove"})


def is_approved(guild_id: int | None) -> bool:
    """Direct messages have no server and stay available."""
    return guild_id is None or guild_id in APPROVED_GUILD_IDS


def approved_guilds(bot) -> tuple[discord.Guild, ...]:
    return tuple(guild for guild in bot.guilds if is_approved(guild.id))


async def command_allowed(ctx) -> bool:
    """Bot-wide check, because Red has no check that covers one package."""
    if not type(ctx.cog).__module__.startswith("NHCogs."):
        return True
    return ctx.guild is None or is_approved(ctx.guild.id)


async def interaction_allowed(interaction: discord.Interaction) -> bool:
    return is_approved(interaction.guild_id)


def add_persistent_view(bot, view: discord.ui.View, *, message_id: int | None = None) -> None:
    """Restore a view whose buttons may sit in a server that is no longer approved."""
    own_check = view.interaction_check

    async def interaction_check(interaction: discord.Interaction) -> bool:
        return await interaction_allowed(interaction) and await own_check(interaction)

    view.interaction_check = interaction_check  # type: ignore[method-assign]
    bot.add_view(view, message_id=message_id)


def _event_guild_id(source) -> int | None:
    if isinstance(source, discord.Guild):
        return source.id
    guild = getattr(source, "guild", None)
    return guild.id if guild is not None else getattr(source, "guild_id", None)


def _gate(listener):
    @functools.wraps(listener)
    async def gated(*args):
        if not args or is_approved(_event_guild_id(args[0])):
            await listener(*args)

    return gated


def gate_listeners(cog) -> None:
    """Drop events from other servers. Call before the cog is added to the bot."""
    for event, method_name in cog.__cog_listeners__:
        if event not in _CLEANUP_EVENTS:
            setattr(cog, method_name, _gate(getattr(cog, method_name)))
