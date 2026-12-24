"""Daily aggregation publication owned by Honeypot."""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta, timezone

import discord

from NHCogs.approved_guilds import approved_guilds
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as discord_text

from .detection_cases import DailyStatsSnapshot
from .settings import GuildSettings

log = logging.getLogger("red.Honeypot")

PUBLICATION_TIME_UTC = time(hour=0, minute=5, tzinfo=timezone.utc)
WAVE_GUEST_EMOJI_ID = 1136376151485468803
WAVE_GUEST_EMOJI_NAME = "boubs_ultra"


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("datetime must be timezone-aware")
    return value.astimezone(timezone.utc)


def publication_is_due(now: datetime) -> bool:
    current = _utc(now)
    return current.timetz() >= PUBLICATION_TIME_UTC


def completed_report_date(now: datetime) -> date:
    return _utc(now).date() - timedelta(days=1)


def next_publication_at(now: datetime) -> datetime:
    current = _utc(now)
    target = datetime.combine(current.date(), PUBLICATION_TIME_UTC)
    if current >= target:
        target += timedelta(days=1)
    return target


def _wave_guest_emoji(bot) -> str:
    get_emoji = getattr(bot, "get_emoji", None)
    emoji = get_emoji(WAVE_GUEST_EMOJI_ID) if callable(get_emoji) else None
    name = emoji.name if emoji is not None else WAVE_GUEST_EMOJI_NAME
    prefix = "a" if emoji is not None and emoji.animated else ""
    return f"<{prefix}:{name}:{WAVE_GUEST_EMOJI_ID}>"


def build_embed(
    report_date: date,
    stats: DailyStatsSnapshot,
    *,
    bot=None,
    preview: bool = False,
) -> discord.Embed:
    embed = discord.Embed(
        title=(
            discord_text("honeypot.daily_stats.daily_summary_preview_utc", isoformat=report_date.isoformat())
            if preview
            else discord_text("honeypot.daily_stats.honeypot_daily_summary_utc", isoformat=report_date.isoformat())
        ),
        color=discord.Color.blue(),
    )
    embed.add_field(
        name=discord_text("honeypot.daily_stats.honeypot"),
        value=(
            discord_text("honeypot.daily_stats.detections_automated_bans_manual_bans", detections=stats.detections, automated_bans=stats.automated_bans, manual_bans=stats.manual_bans)
        ),
        inline=False,
    )
    joinwatch_summary = discord_text("honeypot.daily_stats.shadowbans_bans", shadowbans=stats.shadowbans, joinwatch_bans=stats.joinwatch_bans)
    if preview or stats.wave_guests > 0:
        joinwatch_summary += discord_text("honeypot.daily_stats.extra_party_guests", wave_guest_emoji=_wave_guest_emoji(bot), wave_guests=stats.wave_guests)
    embed.add_field(
        name=discord_text("honeypot.daily_stats.joinwatch"),
        value=joinwatch_summary,
        inline=False,
    )
    return embed


async def build_preview_embed(cog, guild) -> discord.Embed:
    """Render today's public aggregates, including zero fields, without publishing."""
    report_date = datetime.now(timezone.utc).date()
    stats = await asyncio.to_thread(cog._case_store.get_daily_stats, guild.id, report_date)
    return build_embed(report_date, stats, bot=cog.bot, preview=True)


async def _publish_guild(
    cog,
    guild: discord.Guild,
    report_date: date,
    published_at: datetime,
) -> None:
    raw_config = await cog.config.guild(guild).all()
    settings = GuildSettings.from_mapping(raw_config)
    if settings.daily_stats_channel is None:
        return
    channel = cog._get_text_channel_or_thread(guild, settings.daily_stats_channel)
    if channel is None:
        raise RuntimeError(discord_text("honeypot.daily_stats.configured_daily_statistics_channel_is_unavailable"))
    stats = await asyncio.to_thread(
        cog._case_store.get_daily_stats,
        guild.id,
        report_date,
    )
    if not stats.observed:
        return
    if stats.publication_message_id is not None:
        return
    message = await for_bot(cog.bot).send_message(Priority.BACKGROUND, channel,
        embed=build_embed(report_date, stats, bot=cog.bot),
        allowed_mentions=discord.AllowedMentions.none(),
    )
    await asyncio.to_thread(
        cog._case_store.record_daily_stats_publication,
        guild.id,
        report_date,
        published_at,
        channel_id=channel.id,
        message_id=message.id,
    )


async def publish_completed_day(cog, now: datetime) -> None:
    if not publication_is_due(now):
        return
    published_at = _utc(now)
    report_date = completed_report_date(published_at)
    for guild in approved_guilds(cog.bot):
        try:
            await _publish_guild(cog, guild, report_date, published_at)
        except Exception as error:
            log.exception(
                "Failed to publish daily statistics for guild %s",
                guild.id,
            )
            try:
                await cog._record_operational_failure(
                    guild.id,
                    "daily_stats_publish",
                    discord_text("honeypot.daily_stats.could_not_publish_daily_statistics_for", isoformat=report_date.isoformat(), error=error),
                )
            except Exception:
                log.exception(
                    "Failed to record daily statistics publication error for guild %s",
                    guild.id,
                )


async def observe_current_day(cog, now: datetime) -> None:
    current_date = _utc(now).date()
    for guild in approved_guilds(cog.bot):
        try:
            await asyncio.to_thread(
                cog._case_store.observe_daily_stats_day,
                guild.id,
                current_date,
            )
        except Exception:
            log.exception(
                "Failed to observe daily statistics for guild %s",
                guild.id,
            )


async def publisher_loop(cog) -> None:
    await cog.bot.wait_until_red_ready()
    while True:
        now = datetime.now(timezone.utc)
        await observe_current_day(cog, now)
        await publish_completed_day(cog, now)
        target = next_publication_at(now)
        await asyncio.sleep(max(1.0, (target - now).total_seconds()))
