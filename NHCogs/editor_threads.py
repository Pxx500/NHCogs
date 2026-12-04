"""Private Discord threads for moderator editors."""

import json
import logging
from contextlib import asynccontextmanager
from io import BytesIO

import discord
from redbot.core import commands

EDITOR_TIMEOUT_SECONDS = 30 * 60
log = logging.getLogger("red.NHCogs.editor_threads")


@asynccontextmanager
async def record_editor_save(support, thread, actor_id, subject, *, before, after):
    """Deliver the evidence before admitting the write, including its original revision."""
    channel = await support.require_private_log_channel(
        thread.guild, "moderation_log_channel", "moderation log"
    )
    if channel.guild.id != thread.guild.id:
        raise commands.UserFeedbackCheckFailure("Configure a moderation log in this server")
    evidence = json.dumps(
        {"moderator_id": actor_id, "thread_id": thread.id, "before": before, "after": after},
        ensure_ascii=False, indent=2,
    ).encode("utf-8")
    action = "edit" if before is not None else "create"
    summary = f"{subject} · {action} by <@{actor_id}>"
    try:
        with BytesIO(evidence) as data:
            receipt = await channel.send(
                f"Pending · {summary}",
                file=discord.File(data, filename="editor-change.json"),
                allowed_mentions=discord.AllowedMentions.none(),
            )
    except discord.HTTPException as error:
        raise commands.UserFeedbackCheckFailure(
            "Could not deliver the edit record to the private moderation log. Your draft is still open"
        ) from error
    try:
        yield receipt
    except Exception:
        try:
            await receipt.edit(
                content=f"Save not confirmed · {summary}",
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            log.exception("Could not update unconfirmed edit record for thread %s", thread.id)
        raise


async def complete_editor_save(thread, receipt, subject, actor_id, revision):
    """Only delete the thread owned by this session after confirming its saved revision."""
    try:
        await receipt.edit(
            content=f"Saved {subject} · revision {revision} · moderator <@{actor_id}>",
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException:
        log.exception("Could not confirm the edit record for thread %s", thread.id)
        return "Saved, but the moderation log could not be confirmed"
    try:
        await thread.delete(reason="Editor changes saved and recorded in the moderation log")
    except discord.NotFound:
        pass
    except discord.HTTPException:
        log.exception("Could not delete the completed editor thread %s", thread.id)
        return "Saved and logged, but the editor thread could not be deleted"
    return None


@asynccontextmanager
async def open_editor_thread(ctx, name, *, report_cleanup_error):
    if ctx.channel.type != discord.ChannelType.text:
        raise commands.UserFeedbackCheckFailure("Open the editor in a server text channel")

    thread = None
    try:
        thread = await ctx.channel.create_thread(
            name=name,
            type=discord.ChannelType.private_thread,
            invitable=False,
            auto_archive_duration=60,
        )
        await thread.add_user(ctx.author)
        yield thread
    except Exception as error:
        if thread is not None:
            try:
                await thread.edit(archived=True, locked=True)
            except discord.HTTPException as cleanup_error:
                await report_cleanup_error(thread, cleanup_error)
        if isinstance(error, discord.HTTPException):
            raise commands.UserFeedbackCheckFailure(
                "Could not open the editor. Check my thread permissions"
            ) from error
        raise
