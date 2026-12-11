"""Send Red command replies using the transport selected by the context."""

from .discord_admission import Priority, for_bot


async def send_reply(ctx, *args, **kwargs):
    interaction = getattr(ctx, "interaction", None)
    if interaction is not None and not interaction.is_expired():
        if not interaction.response.is_done():
            return await ctx.send(*args, **kwargs)
        return await for_bot(ctx.bot).run_interaction_reply(ctx.send, *args, **kwargs)
    return await for_bot(ctx.bot).run(Priority.REPLY, ctx.send, *args, **kwargs)


async def send_followup(interaction, *args, **kwargs):
    return await for_bot(interaction.client).run_interaction_reply(interaction.followup.send, *args, **kwargs)


async def send_interaction_reply(interaction, *args, **kwargs):
    if interaction.response.is_done():
        return await send_followup(interaction, *args, **kwargs)
    return await interaction.response.send_message(*args, **kwargs)
