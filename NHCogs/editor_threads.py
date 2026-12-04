"""Private Discord threads for moderator editors."""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from io import BytesIO
from time import monotonic
from uuid import uuid4

import aiohttp
import discord
from redbot.core import commands

EDITOR_TIMEOUT_SECONDS = 30 * 60
INITIAL_ARCHIVE_MINUTES = 60
# Leave room for multipart headers and message content in Discord's 25 MiB request
MAX_RECORD_PART_BYTES = 24 * 1024 * 1024
DELIVERY_ERRORS = (discord.DiscordException, aiohttp.ClientError, OSError, asyncio.TimeoutError)
log = logging.getLogger("red.NHCogs.editor_threads")


class EditorThreadActivity:
    """Keep control-only sessions visible without posting messages to the thread."""

    def __init__(self):
        self.duration_minutes = INITIAL_ARCHIVE_MINUTES
        self.refresh_at = monotonic() + EDITOR_TIMEOUT_SECONDS
        self.task = None

    def touch(self, thread):
        if monotonic() < self.refresh_at or self.task is not None:
            return
        self.task = asyncio.create_task(self._refresh(thread))

    def stop(self):
        if self.task is not None:
            self.task.cancel()

    async def _refresh(self, thread):
        # Discord treats a change in archive duration as activity
        minutes = 1440 if self.duration_minutes == INITIAL_ARCHIVE_MINUTES else INITIAL_ARCHIVE_MINUTES
        try:
            await thread.edit(auto_archive_duration=minutes)
        except DELIVERY_ERRORS:
            log.warning("Could not refresh activity for editor thread %s", thread.id, exc_info=True)
            self.refresh_at = monotonic() + 60
        else:
            self.duration_minutes = minutes
            self.refresh_at = monotonic() + minutes * 60 - EDITOR_TIMEOUT_SECONDS
        finally:
            self.task = None


async def _send_record_part(destination, content, filename, chunk):
    try:
        with BytesIO(chunk) as data:
            return await destination.send(
                content, file=discord.File(data, filename=filename),
                allowed_mentions=discord.AllowedMentions.none(),
            )
    except DELIVERY_ERRORS as error:
        raise commands.UserFeedbackCheckFailure(
            "Could not deliver the edit record to the moderation log and editor thread. Your draft is still open"
        ) from error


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
    limit = min(thread.guild.filesize_limit, MAX_RECORD_PART_BYTES)
    count = (len(evidence) + limit - 1) // limit
    prefix = f"editor-change-{uuid4().hex}" if count > 1 else "editor-change"
    receipts = []
    try:
        for index, offset in enumerate(range(0, len(evidence), limit), start=1):
            filename = f"{prefix}.json"
            label = summary
            if count > 1:
                filename += f".part{index:04d}"
                label += f" · part {index}/{count}"
            chunk = evidence[offset:offset + limit]
            receipt = await _send_record_part(channel, f"Pending · {label}", filename, chunk)
            receipts.append(receipt)
            await _send_record_part(thread, f"Recovery copy · {label}", filename, chunk)
        yield receipts
    except Exception:
        for receipt in receipts:
            try:
                await receipt.edit(
                    content=f"Save not confirmed · {summary}",
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except DELIVERY_ERRORS:
                log.exception("Could not update unconfirmed edit record for thread %s", thread.id)
        raise


async def complete_editor_save(thread, receipts, subject, actor_id, revision):
    """Only delete the thread owned by this session after confirming its saved revision."""
    try:
        for receipt in receipts:
            await receipt.edit(
                content=f"Saved {subject} · revision {revision} · moderator <@{actor_id}>",
                allowed_mentions=discord.AllowedMentions.none(),
            )
    except DELIVERY_ERRORS:
        log.exception("Could not confirm the edit record for thread %s", thread.id)
        return "Saved, but the moderation log could not be confirmed"
    try:
        await thread.delete(reason="Editor changes saved and recorded in the moderation log")
    except discord.NotFound:
        pass
    except DELIVERY_ERRORS:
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
            auto_archive_duration=INITIAL_ARCHIVE_MINUTES,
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
