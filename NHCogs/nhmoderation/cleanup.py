"""Registry-backed Discord message deletion without history fetches."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import discord

from NHCogs.discord_admission import Priority, for_bot
from NHCogs.honeypot.message_registry import MESSAGE_REGISTRY_RETENTION_DAYS, MessageRecord
from NHCogs.messages import message as discord_text

DELETE_REASON = discord_text("cleanup.operations.nhcogs_managed_cleanup")
BULK_DELETE_LIMIT = 100
HTTP_BAD_REQUEST = 400
MIN_CLEANUP_COUNT = 1
MAX_CLEANUP_COUNT = 1000
RANGE_QUERY_LIMIT = MAX_CLEANUP_COUNT + 1


@dataclass(frozen=True, slots=True)
class CleanupResult:
    requested: int
    selected: int
    deleted: int
    already_missing: int
    failed: int
    public_message: str


def _result(
    requested: int,
    selected: int,
    deleted: int,
    missing: int,
    failed: int,
) -> CleanupResult:
    message = (
        discord_text("cleanup.operations.cleanup_complete_requested_selected_deleted_already_missing", requested=requested, selected=selected, deleted=deleted, missing=missing, failed=failed)
    )
    return CleanupResult(requested, selected, deleted, missing, failed, message)


def _can_delete(channel, guild) -> bool:
    permissions_for = getattr(channel, "permissions_for", None)
    if not callable(permissions_for):
        return False
    permissions = permissions_for(guild.me)
    return bool(
        getattr(permissions, "view_channel", False)
        and getattr(permissions, "manage_messages", False)
    )


def _is_stale_batch_error(error: discord.HTTPException) -> bool:
    return getattr(error, "status", None) == HTTP_BAD_REQUEST


async def _delete_if_allowed(allowed, operation, /, *args, **kwargs) -> bool:
    if allowed is not None and not allowed():
        return False
    await operation(*args, **kwargs)
    return True


async def _delete_individually(bot, registry, messages, allowed) -> tuple[int, int, int]:
    deleted = missing = failed = 0
    for record, partial in messages:
        try:
            if not await for_bot(bot).run_scoped(
                Priority.BACKGROUND, ("delete-message", record.channel_id),
                _delete_if_allowed, allowed, partial.delete,
            ):
                break
        except discord.NotFound:
            missing += 1
            await registry.forget(record.message_id)
        except (discord.Forbidden, discord.HTTPException):
            failed += 1
        else:
            deleted += 1
            await registry.forget(record.message_id)
    return deleted, missing, failed


async def _delete_channel_records(
    bot,
    registry,
    channel,
    records: Iterable[MessageRecord],
    *,
    allowed: Callable[[], bool] | None = None,
) -> tuple[int, int, int]:
    records = tuple(records)
    if not records or (allowed is not None and not allowed()):
        return 0, 0, 0
    if not _can_delete(channel, channel.guild):
        return 0, 0, len(records)
    get_partial_message = getattr(channel, "get_partial_message", None)
    delete_messages = getattr(channel, "delete_messages", None)
    if not callable(get_partial_message) or not callable(delete_messages):
        return 0, 0, len(records)

    totals = [0, 0, 0]
    for offset in range(0, len(records), BULK_DELETE_LIMIT):
        batch = records[offset : offset + BULK_DELETE_LIMIT]
        messages = tuple((record, get_partial_message(record.message_id)) for record in batch)
        try:
            if not await for_bot(bot).run_scoped(
                Priority.BACKGROUND, ("bulk-delete", channel.id),
                _delete_if_allowed, allowed, delete_messages,
                tuple(partial for _, partial in messages), reason=DELETE_REASON,
            ):
                break
        except discord.NotFound:
            await registry.forget_many(tuple(record.message_id for record in batch))
            outcomes = (0, len(batch), 0)
        except discord.Forbidden:
            outcomes = (0, 0, len(batch))
        except discord.HTTPException as error:
            outcomes = (
                await _delete_individually(bot, registry, messages, allowed)
                if _is_stale_batch_error(error)
                else (0, 0, len(batch))
            )
        else:
            await registry.forget_many(tuple(record.message_id for record in batch))
            outcomes = (len(batch), 0, 0)
        for index, value in enumerate(outcomes):
            totals[index] += value
    return totals[0], totals[1], totals[2]


async def _delete_invocation(bot, registry, message) -> None:
    try:
        await for_bot(bot).run(Priority.BACKGROUND, message.delete)
    except discord.NotFound:
        await registry.forget(message.id)
    except (discord.Forbidden, discord.HTTPException):
        return
    else:
        await registry.forget(message.id)


def _validate_count(count: int) -> None:
    if not MIN_CLEANUP_COUNT <= count <= MAX_CLEANUP_COUNT:
        raise ValueError(discord_text("cleanup.operations.count_must_be_between_1_and_1000"))


def _retention_cutoff() -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=MESSAGE_REGISTRY_RETENTION_DAYS)


async def _require_channel_boundary(registry, ctx, message_id: int) -> MessageRecord:
    if message_id >= ctx.message.id:
        raise ValueError(discord_text("cleanup.operations.boundary_must_be_older_than_the_cleanup"))
    record = await registry.get_in_channel(
        ctx.guild.id,
        ctx.channel.id,
        message_id,
        since_utc=_retention_cutoff(),
    )
    if record is None:
        raise ValueError(discord_text("cleanup.operations.boundary_is_not_retained_in_this_channel"))
    return record


def _reject_oversized_range(records: tuple[MessageRecord, ...]) -> None:
    if len(records) > MAX_CLEANUP_COUNT:
        raise ValueError(discord_text("cleanup.operations.cleanup_range_contains_more_than_1000_messages"))


async def _finish_channel_cleanup(
    registry,
    ctx,
    records: tuple[MessageRecord, ...],
    requested: int,
) -> CleanupResult:
    deleted, missing, failed = await _delete_channel_records(
        ctx.bot,
        registry,
        ctx.channel,
        records,
    )
    await _delete_invocation(ctx.bot, registry, ctx.message)
    return _result(requested, len(records), deleted, missing, failed)


async def cleanup_channel(registry, ctx, count: int) -> CleanupResult:
    _validate_count(count)
    records = await registry.recent_in_channel(
        ctx.guild.id,
        ctx.channel.id,
        limit=count,
        before_message_id=ctx.message.id,
        since_utc=_retention_cutoff(),
    )
    return await _finish_channel_cleanup(registry, ctx, records, count)


def _public_channel(guild, channel, *, when_unknown: bool = False) -> bool:
    if channel is None:
        return when_unknown
    if isinstance(channel, discord.Thread) and channel.is_private():
        return False
    try:
        return channel.permissions_for(guild.default_role).view_channel
    except discord.ClientException:
        return when_unknown


def _can_clean_user_in_channel(ctx, channel, *, public_only: bool) -> bool:
    if channel is None:
        return False
    guild = ctx.guild
    author = guild.get_member(ctx.author.id)
    if author is None:
        return False
    try:
        permissions = channel.permissions_for(author)
    except discord.ClientException:
        return False
    if not permissions.view_channel or not permissions.manage_messages:
        return False
    if (
        isinstance(channel, discord.Thread)
        and channel.is_private()
        and not permissions.manage_threads
        and not any(member.id == author.id for member in channel.members)
    ):
        return False
    return not public_only or _public_channel(guild, channel)


async def cleanup_user(registry, ctx, user_id: int, count: int) -> CleanupResult:
    _validate_count(count)
    guild = ctx.guild
    public_only = _public_channel(guild, ctx.channel, when_unknown=True)
    channel_ids = tuple(
        channel.id
        for channel in (*guild.channels, *guild.threads)
        if _can_clean_user_in_channel(ctx, channel, public_only=public_only)
    )
    records = await registry.recent_by_author(
        guild.id,
        user_id,
        limit=count,
        since_utc=_retention_cutoff(),
        before_message_id=ctx.message.id,
        channel_ids=channel_ids,
    )
    by_channel: dict[int, list[MessageRecord]] = defaultdict(list)
    for record in records:
        by_channel[record.channel_id].append(record)

    deleted = missing = failed = 0
    for channel_id, channel_records in by_channel.items():
        channel = guild.get_channel_or_thread(channel_id)

        def allowed(channel_id=channel_id):
            current_invocation = guild.get_channel_or_thread(ctx.channel.id)
            public_result = public_only or _public_channel(guild, current_invocation, when_unknown=True)
            return current_invocation is not None and _can_clean_user_in_channel(
                ctx, guild.get_channel_or_thread(channel_id), public_only=public_result,
            )

        outcomes = await _delete_channel_records(
            ctx.bot, registry, channel, channel_records, allowed=allowed,
        )
        deleted += outcomes[0]
        missing += outcomes[1]
        failed += outcomes[2]
    await _delete_invocation(ctx.bot, registry, ctx.message)
    return _result(count, deleted + missing + failed, deleted, missing, failed)


async def cleanup_after(
    registry,
    ctx,
    boundary_id: int,
    *,
    delete_pinned: bool = False,
) -> CleanupResult:
    await _require_channel_boundary(registry, ctx, boundary_id)
    records = await registry.recent_in_channel(
        ctx.guild.id,
        ctx.channel.id,
        limit=RANGE_QUERY_LIMIT,
        before_message_id=ctx.message.id,
        after_message_id=boundary_id,
        since_utc=_retention_cutoff(),
        exclude_pinned=not delete_pinned,
    )
    _reject_oversized_range(records)
    return await _finish_channel_cleanup(registry, ctx, records, len(records))


async def cleanup_before(
    registry,
    ctx,
    boundary_id: int,
    count: int,
    *,
    delete_pinned: bool = False,
) -> CleanupResult:
    _validate_count(count)
    await _require_channel_boundary(registry, ctx, boundary_id)
    records = await registry.recent_in_channel(
        ctx.guild.id,
        ctx.channel.id,
        limit=count,
        before_message_id=boundary_id,
        since_utc=_retention_cutoff(),
        exclude_pinned=not delete_pinned,
    )
    return await _finish_channel_cleanup(registry, ctx, records, count)


async def cleanup_between(
    registry,
    ctx,
    older_id: int,
    newer_id: int,
    *,
    delete_pinned: bool = False,
) -> CleanupResult:
    if older_id >= newer_id:
        raise ValueError(discord_text("cleanup.operations.older_boundary_must_precede_newer_boundary"))
    await _require_channel_boundary(registry, ctx, older_id)
    await _require_channel_boundary(registry, ctx, newer_id)
    records = await registry.recent_in_channel(
        ctx.guild.id,
        ctx.channel.id,
        limit=RANGE_QUERY_LIMIT,
        before_message_id=newer_id,
        after_message_id=older_id,
        since_utc=_retention_cutoff(),
        exclude_pinned=not delete_pinned,
    )
    _reject_oversized_range(records)
    return await _finish_channel_cleanup(registry, ctx, records, len(records))
