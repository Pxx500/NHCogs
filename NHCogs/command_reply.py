"""Send Red command replies using the transport selected by the context."""

import asyncio
import typing

import discord
from redbot.core import commands

from .discord_admission import DeletionReason, Priority, for_bot
from .messages import message as discord_text

INTERACTIVE_VIEW_TIMEOUT_SECONDS = 10 * 60

_expirations: set[asyncio.Task] = set()


def expire_message(bot, message, delay: float):
    """Keep the wait outside admission and confirm the actual deletion for the audit log."""
    async def expire():
        await asyncio.sleep(delay)
        try:
            await for_bot(bot).delete_message(Priority.BACKGROUND, message, reason=DeletionReason.TEMPORARY)
        except discord.HTTPException:
            pass

    task = asyncio.create_task(expire())
    _expirations.add(task)
    task.add_done_callback(_expirations.discard)
    return task


def channel_is_private(guild: typing.Any, channel: typing.Any) -> bool:
    default_role = getattr(guild, "default_role", None)
    permissions_for = getattr(channel, "permissions_for", None)
    if default_role is None or not callable(permissions_for):
        return False
    try:
        permissions = permissions_for(default_role)
    except (AttributeError, TypeError):
        return False
    return not bool(getattr(permissions, "view_channel", True))


async def _check_private_reply(ctx, check_member):
    """Check the live destination and moderator after waiting for Discord capacity."""
    guild = ctx.bot.get_guild(ctx.guild.id)
    if guild is None or guild.unavailable:
        raise commands.UserFeedbackCheckFailure(discord_text("shared.command_feedback.denied"))
    member = guild.get_member(ctx.author.id)
    if member is None:
        raise commands.UserFeedbackCheckFailure(discord_text("shared.command_feedback.denied"))
    if check_member is not None:
        await check_member(member)
    channel = guild.get_channel_or_thread(ctx.channel.id)
    if channel is None or not (
        channel_is_private(guild, channel)
        or isinstance(channel, discord.Thread) and channel.is_private()
    ):
        raise commands.UserFeedbackCheckFailure(discord_text("shared.operational_support.private_only"))
    if check_member is None and not channel.permissions_for(member).manage_messages:
        raise commands.UserFeedbackCheckFailure(discord_text("shared.command_feedback.denied"))


async def send_private_reply(ctx, *args, check_member=None, **kwargs):
    async def publish():
        await _check_private_reply(ctx, check_member)
        return await ctx.send(*args, **kwargs)

    return await _dispatch_reply(ctx, publish)


async def edit_private_reply(ctx, message, **kwargs):
    async def publish():
        await _check_private_reply(ctx, None)
        return await message.edit(**kwargs)

    return await for_bot(ctx.bot).run_scoped(
        Priority.REPLY, ("edit-message", ctx.channel.id), publish,
    )


async def send_reply(ctx, *args, **kwargs):
    return await _dispatch_reply(ctx, ctx.send, *args, **kwargs)


async def _dispatch_reply(ctx, send, *args, **kwargs):
    interaction = getattr(ctx, "interaction", None)
    if interaction is not None and not interaction.is_expired():
        if not interaction.response.is_done():
            return await send(*args, **kwargs)
        return await for_bot(ctx.bot).run_interaction_reply(send, *args, **kwargs)
    channel_id = getattr(getattr(ctx, "channel", None), "id", None)
    return await for_bot(ctx.bot).run_message(Priority.REPLY, channel_id, send, *args, **kwargs)


async def send_followup(interaction, *args, **kwargs):
    return await for_bot(interaction.client).run_interaction_reply(interaction.followup.send, *args, **kwargs)


async def send_interaction_reply(interaction, *args, **kwargs):
    if interaction.response.is_done():
        return await send_followup(interaction, *args, **kwargs)
    return await interaction.response.send_message(*args, **kwargs)
