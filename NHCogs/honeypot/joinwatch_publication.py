"""Discord message lifecycle for JoinWatch incidents."""

from __future__ import annotations

import logging
import typing
from datetime import datetime, timezone

import discord

from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as discord_text

from . import joinwatch_state

log = logging.getLogger("red.Honeypot")


def _incident_embed(
    member: discord.Member | None,
    incident: typing.Mapping[str, typing.Any],
    status: str | None,
) -> discord.Embed:
    member_id = member.id if member is not None else incident.get("member_id")
    member_mention = (
        member.mention
        if member is not None
        else incident.get("member_mention") or f"<@{member_id}>"
    )
    member_display_name = (
        member.display_name
        if member is not None
        else incident.get("member_display_name") or str(member_id)
    )
    member_avatar = (
        member.display_avatar
        if member is not None
        else incident.get("member_avatar_url")
    )
    try:
        timestamp = datetime.fromisoformat(
            typing.cast(str, incident["first_joined_at"])
        )
    except (KeyError, TypeError, ValueError):
        timestamp = (
            member.joined_at if member is not None else None
        ) or datetime.now(timezone.utc)
    embed = discord.Embed(
        title=discord_text("honeypot_joinwatch.incident.captcha_test") if incident.get("test") else discord_text("honeypot_joinwatch.incident.account_verification") if incident.get("source") in ("wave", "manual", "raid") else discord_text("honeypot_joinwatch.incident.new_account_joined"),
        description=discord_text("honeypot_joinwatch.incident.mention_id_account_is_hours_old",
            member=incident.get("member_label") or member_display_name,
            mention=member_mention,
            id=member_id,
            hours=incident.get("account_age_hours", 1),
        ),
        color=discord.Color.orange(),
        timestamp=timestamp,
    )
    embed.set_author(
        name=discord_text("honeypot_joinwatch.incident.incident_member_name", value=incident.get('member_display_name') or member_display_name, member_id=member_id),
        icon_url=incident.get("member_avatar_url") or member_avatar,
    )
    embed.set_thumbnail(
        url=incident.get("member_avatar_url") or member_avatar
    )
    try:
        join_count = max(1, int(incident.get("join_count", 1)))
    except (TypeError, ValueError):
        join_count = 1
    if join_count > 1:
        latest_join = incident.get("last_joined_at")
        deadline = incident.get("expires_at")
        try:
            latest_join = discord.utils.format_dt(
                datetime.fromisoformat(typing.cast(str, latest_join)),
                style="R",
            )
        except (TypeError, ValueError):
            latest_join = discord_text("honeypot_joinwatch.incident.unknown")
        try:
            deadline = discord.utils.format_dt(
                datetime.fromisoformat(typing.cast(str, deadline)),
                style="R",
            )
        except (TypeError, ValueError):
            deadline = discord_text("honeypot_joinwatch.incident.unknown")
        embed.add_field(
            name=discord_text("honeypot_joinwatch.incident.join_activity"),
            value=discord_text("honeypot_joinwatch.incident.joins_rejoins_latest_join_original_deadline",
                joins=join_count,
                rejoins=join_count - 1,
                latest=latest_join,
                deadline=deadline,
            ),
            inline=False,
        )
    if status is not None:
        embed.add_field(
            name=discord_text("honeypot_joinwatch.incident.auto_role"),
            value=status,
            inline=False,
        )
    if incident.get("captcha_status"):
        embed.add_field(name=discord_text("honeypot_joinwatch.incident.captcha"), value=incident["captcha_status"], inline=False)
        for key, label in (("enrollment_moderator", discord_text("honeypot_joinwatch.incident.started_by")), ("completion_moderator", discord_text("honeypot_joinwatch.incident.resolved_by"))):
            if incident.get(key) is not None:
                embed.add_field(name=label, value=f"<@{incident[key]}>", inline=True)
        if incident.get("completion_reason"):
            embed.add_field(name=discord_text("honeypot_joinwatch.incident.reason"), value=str(incident["completion_reason"])[:1024], inline=False)
    return embed


async def _record_update_failure(
    cog,
    guild: discord.Guild,
    message_id: typing.Any,
    error: BaseException,
) -> None:
    await cog._record_operational_failure(
        guild.id,
        "joinwatch_alert_update",
        discord_text("honeypot_joinwatch.incident.could_not_update_joinwatch_alert", message_id=message_id, error=error),
    )


async def _update_current_incident(
    cog,
    guild: discord.Guild,
    incident: typing.Mapping[str, typing.Any],
    embed: discord.Embed,
) -> None:
    if incident.get("alert_updates_disabled"):
        return
    channel_id = incident.get("alert_channel_id")
    message_id = incident.get("alert_message_id")
    if channel_id is None or message_id is None:
        return
    channel = cog._get_text_channel_or_thread(guild, channel_id)
    if channel is None:
        member_id = incident.get("member_id")
        if member_id is not None:
            await joinwatch_state.disable_alert_updates(
                cog,
                guild,
                int(member_id),
                incident=incident if isinstance(incident, dict) else None,
            )
        await _record_update_failure(
            cog,
            guild,
            message_id,
            LookupError(discord_text("honeypot_joinwatch.incident.alert_channel_is_unavailable", channel_id=channel_id)),
        )
        return
    try:
        message = channel.get_partial_message(int(message_id))
        await for_bot(cog.bot).run(Priority.REPLY, message.edit, embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except (discord.NotFound, discord.Forbidden, TypeError, ValueError) as exc:
        member_id = incident.get("member_id")
        if member_id is not None:
            await joinwatch_state.disable_alert_updates(
                cog,
                guild,
                int(member_id),
                incident=incident if isinstance(incident, dict) else None,
            )
        await _record_update_failure(cog, guild, message_id, exc)
    except discord.HTTPException as exc:
        log.debug(
            "Failed to edit joinwatch alert message %s in guild %s",
            message_id,
            guild.id,
        )
        await _record_update_failure(cog, guild, message_id, exc)


async def _update_legacy_incident(
    cog,
    guild: discord.Guild,
    incident: typing.Mapping[str, typing.Any],
    status: str,
) -> None:
    channel_id = incident.get("alert_channel_id")
    message_id = incident.get("alert_message_id")
    if channel_id is None or message_id is None:
        return
    channel = cog._get_text_channel_or_thread(guild, channel_id)
    if channel is None:
        return
    try:
        message = await for_bot(cog.bot).run(Priority.REPLY, channel.fetch_message, int(message_id))
    except (discord.NotFound, TypeError, ValueError):
        return
    except (discord.Forbidden, discord.HTTPException) as exc:
        await _record_update_failure(cog, guild, message_id, exc)
        return
    if not message.embeds:
        return
    embed = discord.Embed.from_dict(message.embeds[0].to_dict())
    field_name = discord_text("honeypot_joinwatch.incident.auto_role")
    old_field_name = discord_text("honeypot_joinwatch.incident.auto_role_2")
    for index, field in enumerate(embed.fields):
        if field.name in (field_name, old_field_name):
            embed.set_field_at(
                index,
                name=field_name,
                value=status,
                inline=field.inline,
            )
            break
    else:
        embed.add_field(name=field_name, value=status, inline=False)
    try:
        await for_bot(cog.bot).run(Priority.REPLY, message.edit, embed=embed)
    except discord.HTTPException as exc:
        log.debug(
            "Failed to edit joinwatch alert message %s in guild %s",
            message_id,
            guild.id,
        )
        await _record_update_failure(cog, guild, message_id, exc)


async def publish_joinwatch_incident(
    cog,
    guild: discord.Guild,
    incident: dict[str, typing.Any],
    status: str | None = None,
    *,
    destination: discord.TextChannel | discord.Thread | None = None,
    member: discord.Member | None = None,
) -> None:
    """Create or update one current incident, with bounded legacy support."""
    if incident.get("member_id") is None:
        if status is not None:
            await _update_legacy_incident(cog, guild, incident, status)
        return

    embed = _incident_embed(member, incident, status)
    if incident.get("captcha_enabled") and not incident.get("captcha_status"):
        rows = await joinwatch_state.rows_for_member(cog, guild, int(incident["member_id"]))
        for kind in ("pending_role", "pending_assignment"):
            enrolled = rows.get(kind)
            if (enrolled is not None and enrolled.get("captcha_enabled")
                    and enrolled.get("incident_id") == incident.get("incident_id")):
                embed.add_field(name=discord_text("honeypot_joinwatch.incident.captcha"), value=discord_text("honeypot_joinwatch.incident.awaiting_verification"), inline=False)
                break
    if incident.get("alert_message_id") is not None:
        await _update_current_incident(cog, guild, incident, embed)
        return
    if destination is None:
        return
    try:
        alert_message = await for_bot(cog.bot).send_message(Priority.REPLY, destination, embed=embed, allowed_mentions=discord.AllowedMentions.none())
        incident.update(alert_channel_id=alert_message.channel.id, alert_message_id=alert_message.id)
        await joinwatch_state.store_alert_reference(
            cog,
            guild,
            int(typing.cast(typing.Any, incident["member_id"])),
            alert_message.channel.id,
            alert_message.id,
        )
    except discord.HTTPException as exc:
        member_id = incident.get("member_id")
        log.debug(
            "Failed to send joinwatch alert for user %s in guild %s",
            member_id,
            guild.id,
        )
        await cog._record_operational_failure(
            guild.id,
            "joinwatch_alert_publish",
            discord_text("honeypot_joinwatch.incident.could_not_publish_joinwatch_alert_for_user", member_id=member_id, exc=exc),
            terminal=True,
        )


async def publish_legacy_timer_result(
    cog,
    guild: discord.Guild,
    destination: discord.TextChannel | discord.Thread | None,
    *,
    member_id: int,
    title: str,
    description: str,
    action: str | None,
    failed: bool,
    occurred_at: datetime,
) -> None:
    """Preserve the additional result message used by pre-incident timers."""
    if destination is None:
        return
    embed = discord.Embed(
        title=title,
        description=description,
        color=discord.Color.dark_red() if failed else discord.Color.orange(),
        timestamp=occurred_at,
    )
    embed.add_field(
        name=discord_text("honeypot_joinwatch.incident.action"),
        value=action,
        inline=False,
    )
    try:
        await for_bot(cog.bot).send_message(Priority.REPLY, destination, embed=embed)
    except discord.HTTPException as exc:
        log.debug(
            "Failed to send legacy joinwatch timer result for user %s in guild %s",
            member_id,
            guild.id,
        )
        await cog._record_operational_failure(
            guild.id,
            "joinwatch_timer_alert",
            discord_text("honeypot_joinwatch.incident.could_not_publish_timer_result_for_user", member_id=member_id, exc=exc),
        )
