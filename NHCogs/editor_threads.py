"""Message-attached Discord threads for moderator editors."""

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

from NHCogs.discord_admission import DeletionReason, Priority, for_bot
from NHCogs.messages import message as discord_text

EDITOR_TIMEOUT_SECONDS = 30 * 60
INITIAL_ARCHIVE_MINUTES = 60
# Leave room for multipart headers and message content in Discord's 25 MiB request
MAX_RECORD_PART_BYTES = 24 * 1024 * 1024
DELIVERY_ERRORS = (discord.DiscordException, aiohttp.ClientError, OSError, asyncio.TimeoutError)
log = logging.getLogger("red.NHCogs.editor_threads")


class EditorThreadActivity:
    """Keep control-only sessions visible without posting messages to the thread."""

    def __init__(self, bot):
        self.bot = bot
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
            await for_bot(self.bot).run(Priority.BACKGROUND, thread.edit, auto_archive_duration=minutes)
        except DELIVERY_ERRORS:
            log.warning("Could not refresh activity for editor thread %s", thread.id, exc_info=True)
            self.refresh_at = monotonic() + 60
        else:
            self.duration_minutes = minutes
            self.refresh_at = monotonic() + minutes * 60 - EDITOR_TIMEOUT_SECONDS
        finally:
            self.task = None


async def _record_channel(support, guild_id, expected_id=None):
    guild = support.bot.get_guild(guild_id)
    if guild is None or getattr(guild, "unavailable", False):
        raise commands.UserFeedbackCheckFailure(discord_text("shared.editor_threads.configure_log"))
    channel = await support.require_private_log_channel(
        guild, "moderation_log_channel", discord_text("shared.editor_threads.moderation_log")
    )
    if channel.guild.id != guild_id or (expected_id is not None and channel.id != expected_id):
        raise commands.UserFeedbackCheckFailure(discord_text("shared.editor_threads.configure_log"))
    return channel


async def _send_record_part(support, destination, content, filename, chunk):
    async def publish():
        channel = await _record_channel(support, destination.guild.id, destination.id)
        with BytesIO(chunk) as data:
            return await channel.send(
                content, file=discord.File(data, filename=filename),
                allowed_mentions=discord.AllowedMentions.none(),
            )

    try:
        return await for_bot(support.bot).run_message(Priority.REPLY, destination.id, publish)
    except DELIVERY_ERRORS as error:
        raise commands.UserFeedbackCheckFailure(
            discord_text("shared.editor_threads.delivery_failed")
        ) from error


async def _remove_recovery_copy(bot, message, thread_id):
    try:
        await for_bot(bot).delete_message(Priority.BACKGROUND, message, reason=DeletionReason.TEMPORARY)
    except discord.NotFound:
        pass
    except DELIVERY_ERRORS:
        log.warning("Could not remove a redundant private edit record for thread %s", thread_id, exc_info=True)


@asynccontextmanager
async def record_editor_save(support, thread, actor_id, subject, *, before, after):
    """Deliver the evidence before admitting the write, including its original revision."""
    channel = await _record_channel(support, thread.guild.id)
    evidence = json.dumps(
        {"moderator_id": actor_id, "thread_id": thread.id, "before": before, "after": after},
        ensure_ascii=False, indent=2,
    ).encode("utf-8")
    action = (
        discord_text("shared.editor_threads.edit")
        if before is not None
        else discord_text("shared.editor_threads.create")
    )
    summary = discord_text(
        "shared.editor_threads.edit_summary", subject=subject, action=action, actor_id=actor_id
    )
    limit = min(thread.guild.filesize_limit, MAX_RECORD_PART_BYTES)
    count = (len(evidence) + limit - 1) // limit
    prefix = f"editor-change-{uuid4().hex}" if count > 1 else "editor-change"
    receipts = []
    recovery = []
    try:
        for index, offset in enumerate(range(0, len(evidence), limit), start=1):
            filename = f"{prefix}.json"
            label = summary
            if count > 1:
                filename += f".part{index:04d}"
                label = discord_text(
                    "shared.editor_threads.part", summary=summary, index=index, count=count
                )
            chunk = evidence[offset:offset + limit]
            receipt = await _send_record_part(
                support, channel, discord_text("shared.editor_threads.pending", label=label), filename, chunk
            )
            receipts.append(receipt)
            recovery.append(
                await _send_record_part(
                    support,
                    channel,
                    discord_text("shared.editor_threads.recovery", label=label),
                    filename,
                    chunk,
                )
            )
        yield receipts, recovery, channel
    except Exception:
        for index, receipt in enumerate(receipts):
            try:
                await _edit_record(
                    support, channel, receipt, discord_text("shared.editor_threads.unconfirmed", summary=summary)
                )
            except (*DELIVERY_ERRORS, commands.UserFeedbackCheckFailure):
                log.exception("Could not update unconfirmed edit record for thread %s", thread.id)
            else:
                if index < len(recovery):
                    await _remove_recovery_copy(support.bot, recovery[index], thread.id)
        raise


async def _edit_record(support, destination, receipt, content):
    async def update():
        await _record_channel(support, destination.guild.id, destination.id)
        await receipt.edit(content=content, allowed_mentions=discord.AllowedMentions.none())

    await for_bot(support.bot).run(Priority.REPLY, update)


async def complete_editor_save(thread, record, subject, actor_id, revision, *, support):
    """Only delete the thread owned by this session after confirming its saved revision."""
    receipts, recovery, channel = record
    try:
        for receipt in receipts:
            await _edit_record(
                support, channel, receipt, discord_text(
                    "shared.editor_threads.saved",
                    subject=subject,
                    revision=revision,
                    actor_id=actor_id,
                ),
            )
    except (*DELIVERY_ERRORS, commands.UserFeedbackCheckFailure):
        log.exception("Could not confirm the edit record for thread %s", thread.id)
        return discord_text("shared.editor_threads.log_unconfirmed")
    deleted = await delete_editor_thread(support.bot, thread, discord_text("shared.editor_threads.recorded_reason"))
    for copy in recovery:
        await _remove_recovery_copy(support.bot, copy, thread.id)
    if not deleted:
        return discord_text("shared.editor_threads.delete_failed")
    return None


async def delete_editor_thread(bot, thread, reason):
    try:
        await for_bot(bot).run(Priority.BACKGROUND, thread.delete, reason=reason)
    except discord.NotFound:
        pass
    except DELIVERY_ERRORS:
        log.exception("Could not delete the completed editor thread %s", thread.id)
        return False
    return True


@asynccontextmanager
async def open_editor_thread(ctx, name, *, report_cleanup_error):
    if ctx.channel.type != discord.ChannelType.text:
        raise commands.UserFeedbackCheckFailure(
            discord_text("shared.editor_threads.text_channel_required")
        )

    thread = None
    try:
        thread = await for_bot(ctx.bot).run(Priority.REPLY, ctx.message.create_thread,
            name=name,
            auto_archive_duration=INITIAL_ARCHIVE_MINUTES,
        )
        yield thread
    except Exception as error:
        if thread is not None:
            try:
                await for_bot(ctx.bot).run(Priority.BACKGROUND, thread.edit, archived=True, locked=True)
            except discord.HTTPException as cleanup_error:
                await report_cleanup_error(thread, cleanup_error)
        if isinstance(error, discord.HTTPException):
            raise commands.UserFeedbackCheckFailure(
                discord_text("shared.editor_threads.open_failed")
            ) from error
        raise
