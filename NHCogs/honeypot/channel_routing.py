"""Canonical channel categories and shared configuration behavior.

Adding a channel category:
1. Reuse an existing semantic category when it fits.
2. Otherwise add one specification to ``CHANNEL_CATEGORIES``.
3. Route publication through that category instead of reading config directly.
4. Add the declared module-facing command alias when applicable.
5. Never add a private setter or cross-category fallback.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

import discord
from redbot.core import commands

from NHCogs.command_reply import send_private_reply, send_reply
from NHCogs.messages import message as discord_text

from .settings import GuildSettings


def channel_scope_id(channel: Any) -> int:
    """Return the configured parent-channel scope for a channel or thread."""

    return getattr(channel, "parent_id", None) or channel.id


@dataclass(frozen=True)
class ChannelCategory:
    key: str
    config_field: str
    label: str
    kind: Literal["destination", "scope"]
    cardinality: Literal["single", "multiple"] = "single"
    allow_threads: bool = True
    thread_scope: Literal["self", "parent"] = "self"
    default_to_current_channel: bool = False
    private: bool = False
    required_permissions: tuple[str, ...] = ("send_messages",)
    central_command: str | None = None
    module_command: str | None = None


CHANNEL_CATEGORIES = (
    ChannelCategory(
        "review",
        "review_channel",
        discord_text("honeypot.channels.review"),
        "destination",
        allow_threads=False,
        required_permissions=(
            "send_messages",
            "read_history",
            "create_public_threads",
            "send_in_threads",
            "embed_links",
            "attach_files",
            "manage_threads",
        ),
        central_command="review",
        module_command="review channel",
    ),
    ChannelCategory(
        "daily_stats",
        "daily_stats_channel",
        discord_text("honeypot.channels.daily_stats"),
        "destination",
        required_permissions=("send_messages", "embed_links"),
        central_command="daily-stats",
        module_command="stats channel",
    ),
    ChannelCategory(
        "manual_evidence",
        "manual_evidence_channel",
        discord_text("honeypot.channels.manual_evidence"),
        "destination",
        allow_threads=False,
        private=True,
        required_permissions=(
            "send_messages",
            "read_history",
            "embed_links",
            "attach_files",
        ),
        central_command="manual-evidence",
        module_command="evidence channel",
    ),
    ChannelCategory(
        "joinwatch",
        "joinwatch_channel",
        discord_text("honeypot.channels.joinwatch"),
        "destination",
        central_command="joinwatch",
        module_command="joinwatch channel",
    ),
    ChannelCategory(
        "bait_role",
        "baitrole_channel",
        discord_text("honeypot.channels.bait_role"),
        "destination",
        required_permissions=("send_messages", "embed_links"),
        central_command="bait-role",
        module_command="bait_role channel",
    ),
    ChannelCategory(
        "captcha",
        "captcha_channel",
        discord_text("honeypot.channels.captcha"),
        "destination",
        allow_threads=False,
        required_permissions=("send_messages", "read_history", "attach_files"),
        central_command="captcha",
        module_command="captcha channel",
    ),
    ChannelCategory(
        "captcha_log",
        "captcha_log_channel",
        discord_text("honeypot.channels.captcha_log"),
        "destination",
        private=True,
        required_permissions=("send_messages", "embed_links"),
        central_command="captcha-log",
        module_command="captcha logchannel",
    ),
    ChannelCategory(
        "gif_debug",
        "gif_detector_debug_channel",
        discord_text("honeypot.channels.gif_debug"),
        "destination",
        central_command="gif-debug",
        module_command="gifdetector debug channel",
    ),
    ChannelCategory(
        "honeypot_scope",
        "honeypot_channels",
        discord_text("honeypot.channels.honeypot_scope"),
        "scope",
        cardinality="multiple",
        required_permissions=("read_history", "manage_messages"),
        central_command="honeypot",
    ),
    ChannelCategory(
        "gif_detector_scope",
        "gif_detector_channels",
        discord_text("honeypot.channels.gif_detector_scope"),
        "scope",
        cardinality="multiple",
        thread_scope="parent",
        default_to_current_channel=True,
        required_permissions=("send_messages", "send_in_threads", "manage_messages"),
        central_command="gif-detector",
        module_command="gifdetector channel",
    ),
)

CATEGORIES_BY_KEY = {category.key: category for category in CHANNEL_CATEGORIES}


def category(key: str) -> ChannelCategory:
    try:
        return CATEGORIES_BY_KEY[key]
    except KeyError as error:
        raise ValueError(f"Unknown Honeypot channel category: {key}") from error


def _permission_arguments(spec: ChannelCategory) -> dict[str, bool]:
    arguments = dict.fromkeys(
        (
            "send_messages",
            "read_history",
            "manage_messages",
            "create_public_threads",
            "send_in_threads",
            "embed_links",
            "attach_files",
            "manage_threads",
        ),
        False,
    )
    arguments.update(dict.fromkeys(spec.required_permissions, True))
    return arguments


def _configuration_target(
    spec: ChannelCategory,
    target: discord.TextChannel | discord.Thread,
) -> tuple[int, discord.TextChannel | discord.Thread]:
    if spec.thread_scope == "parent":
        parent_id = getattr(target, "parent_id", None)
        if parent_id is not None:
            return parent_id, getattr(target, "parent", None) or target
    return target.id, target


def _validate_target(
    cog: Any,
    ctx: commands.Context,
    spec: ChannelCategory,
    target: discord.TextChannel | discord.Thread,
) -> None:
    if not spec.allow_threads and not isinstance(target, discord.TextChannel):
        raise commands.UserFeedbackCheckFailure(
            discord_text("honeypot.channels.must_be_a_normal_text_channel", label=spec.label)
        )
    if not isinstance(target, (discord.TextChannel, discord.Thread)):
        raise commands.UserFeedbackCheckFailure(
            discord_text("honeypot.channels.must_be_a_text_channel_or_thread", label=spec.label)
        )
    if spec.private and not cog._channel_is_private(ctx.guild, target):
        raise commands.UserFeedbackCheckFailure(
            discord_text("honeypot.channels.must_be_private", label=spec.label)
        )
    missing = cog._missing_channel_permissions(
        ctx.guild,
        target,
        **_permission_arguments(spec),
    )
    if missing is not None:
        raise commands.UserFeedbackCheckFailure(missing)


def _require_clear_channel(value: str) -> None:
    if value.casefold() != "clear":
        raise commands.UserFeedbackCheckFailure(
            discord_text("honeypot.channels.provide_a_or_use_clear", noun="channel")
        )


async def _set_destination(cog, guild, spec, accessor, channel_id):
    await accessor.set(channel_id)
    if spec.key == "captcha":
        moderation = cog.bot.get_cog("NHModeration")
        if moderation is not None:
            await moderation.refresh_shadowban(guild)


async def configure_single(
    cog: Any,
    ctx: commands.Context,
    key: str,
    target: discord.TextChannel | discord.Thread | str | None = None,
) -> None:
    spec = category(key)
    if spec.cardinality != "single":
        raise ValueError(f"Channel category {key} is not single-valued")
    config = cog.config.guild(ctx.guild)
    accessor = getattr(config, spec.config_field)
    if isinstance(target, str):
        _require_clear_channel(target)
        await _set_destination(cog, ctx.guild, spec, accessor, None)
        await send_reply(ctx,
            discord_text("honeypot.channels.channel_cleared", label=spec.label),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return
    if target is None:
        if not cog._channel_is_private(ctx.guild, ctx.channel):
            await send_reply(ctx, discord_text("honeypot.channels.run_this_command_in_a_private_moderator"))
            return
        channel_id = await accessor()
        await send_private_reply(ctx,
            discord_text("honeypot.channels.overview_single_channel",
                label=spec.label,
                channel=cog._format_channel_setting(ctx.guild, channel_id),
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return
    _validate_target(cog, ctx, spec, target)
    await _set_destination(cog, ctx.guild, spec, accessor, target.id)
    await send_reply(ctx,
        discord_text("honeypot.channels.channel_set_to",
            label=spec.label,
            channel_mention=target.mention,
        ),
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def list_multiple(cog: Any, ctx: commands.Context, key: str) -> None:
    spec = category(key)
    if spec.cardinality != "multiple":
        raise ValueError(f"Channel category {key} is not multi-valued")
    accessor = getattr(cog.config.guild(ctx.guild), spec.config_field)
    async with accessor() as configured_ids:
        channel_ids = list(configured_ids)
    rendered = ", ".join(
        cog._format_channel_setting(ctx.guild, channel_id)
        for channel_id in channel_ids
    ) or discord_text("honeypot.channels.not_configured")
    await send_reply(ctx, discord_text("honeypot.channels.overview_channel_list", label=spec.label, channels=rendered))


async def add_multiple(
    cog: Any,
    ctx: commands.Context,
    key: str,
    target: discord.TextChannel | discord.Thread | None = None,
) -> None:
    spec = category(key)
    if spec.cardinality != "multiple":
        raise ValueError(f"Channel category {key} is not multi-valued")
    target = target or ctx.channel
    channel_id, scope_channel = _configuration_target(spec, target)
    _validate_target(cog, ctx, spec, scope_channel)
    accessor = getattr(cog.config.guild(ctx.guild), spec.config_field)
    async with accessor() as channel_ids:
        if channel_id in channel_ids:
            raise commands.UserFeedbackCheckFailure(
                discord_text("honeypot.channels.already_includes_that_channel", label=spec.label)
            )
        channel_ids.append(channel_id)
    await send_reply(ctx,
        discord_text("honeypot.channels.channel_added",
            label=spec.label,
            channel_mention=scope_channel.mention,
        )
    )


async def remove_multiple(
    cog: Any,
    ctx: commands.Context,
    key: str,
    target: discord.TextChannel | discord.Thread | None = None,
) -> None:
    spec = category(key)
    if spec.cardinality != "multiple":
        raise ValueError(f"Channel category {key} is not multi-valued")
    target = target or ctx.channel
    channel_id, scope_channel = _configuration_target(spec, target)
    accessor = getattr(cog.config.guild(ctx.guild), spec.config_field)
    async with accessor() as channel_ids:
        if channel_id not in channel_ids:
            raise commands.UserFeedbackCheckFailure(
                discord_text("honeypot.channels.does_not_include_that_channel", label=spec.label)
            )
        channel_ids.remove(channel_id)
    await send_reply(ctx,
        discord_text("honeypot.channels.channel_removed",
            label=spec.label,
            channel_mention=scope_channel.mention,
        )
    )


async def clear_deleted_channel(cog: Any, channel: Any) -> None:
    guild_config = cog.config.guild(channel.guild)
    for spec in CHANNEL_CATEGORIES:
        accessor = getattr(guild_config, spec.config_field)
        if spec.cardinality == "single":
            if await accessor() == channel.id:
                await accessor.set(None)
            continue
        async with accessor() as channel_ids:
            while channel.id in channel_ids:
                channel_ids.remove(channel.id)


async def _send_channel_configuration(cog: Any, ctx: commands.Context) -> None:
    configured = GuildSettings.from_mapping(await cog.config.guild(ctx.guild).all())
    entries = []
    for section, heading in (
        ("destination", discord_text("honeypot.channels.destinations")),
        ("scope", discord_text("honeypot.channels.sources_and_scopes")),
    ):
        rows = []
        for spec in CHANNEL_CATEGORIES:
            if spec.kind != section:
                continue
            value = getattr(configured, spec.config_field)
            if spec.cardinality == "single":
                rendered = cog._format_channel_setting(ctx.guild, value)
            else:
                rendered = ", ".join(
                    cog._format_channel_setting(ctx.guild, channel_id)
                    for channel_id in value
                ) or discord_text("honeypot.channels.not_configured")
            rows.append(f"{spec.label}: {rendered}")
        if section == "destination":
            rows.append(
                discord_text("honeypot.channels.gif_debug_logging",
                    value=str(configured.gif_detector_debug_enabled).lower()
                )
            )
        entries.append((heading, "\n".join(rows)))
    await cog._send_config_dump(ctx, discord_text("honeypot.channels.honeypot_channels"), entries)


async def send_overview(cog: Any, ctx: commands.Context) -> None:
    await cog._send_group_overview(
        ctx,
        _send_channel_configuration,
        title=discord_text("honeypot.channels.honeypot_channels"),
    )
