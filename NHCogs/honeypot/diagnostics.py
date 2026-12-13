from __future__ import annotations

import asyncio
import logging
import sqlite3
import tempfile
import typing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path

import discord
from redbot.core import commands
from redbot.core.utils.chat_formatting import box, pagify

from NHCogs.command_reply import send_private_reply, send_reply
from NHCogs.messages import message as discord_text

from . import channel_routing, joinwatch_state
from .remote_media import media_decoder_support
from .settings import (
    CORE_ACTION_OPTIONS,
    DEFAULT_STATS,
    MAX_MANUAL_PUNISHMENT_ROLES_PER_CHANNEL,
    GuildSettings,
)

log = logging.getLogger("red.Honeypot")

@dataclass(frozen=True, slots=True)
class DoctorResult:
    name: str
    status: typing.Literal["healthy", "warning", "failed"]
    detail: str = ""


DoctorCheck = typing.Callable[[], typing.Awaitable[typing.Sequence[DoctorResult]]]


async def config_dump(
    cog,
    ctx: commands.Context,
    config_sender: typing.Callable[..., typing.Awaitable[None]],
) -> None:
    """Show current honeypot configuration by section."""
    return await cog._send_group_overview(ctx, config_sender)


async def honeypot_mod_stats(cog, ctx: commands.Context) -> None:
    """Show detailed moderation statistics."""
    stats = DEFAULT_STATS.copy()
    stats.update(await cog.config.guild(ctx.guild).stats())
    live_counts = await joinwatch_state.live_counts(cog, ctx.guild)
    now = datetime.now(timezone.utc)
    case_counts = await asyncio.to_thread(
        cog._case_store.operational_counts,
        ctx.guild.id,
        now,
        now - timedelta(minutes=5),
    )
    total_joins = stats["joinwatch_total_joins"]
    young_joins = stats["joinwatch_young_joins"]
    young_join_rate = (young_joins / total_joins * 100) if total_joins else 0
    sections = (
        (discord_text("honeypot.diagnostics.mod_stats.detection"), (
            (discord_text("honeypot.diagnostics.mod_stats.total_detections"), stats["detections"]),
            (discord_text("honeypot.diagnostics.mod_stats.suspicious_detections"), stats["suspicious"]),
            (discord_text("honeypot.diagnostics.mod_stats.whitelisted_users"), stats["whitelisted"]),
            (discord_text("honeypot.diagnostics.mod_stats.purged_messages"), stats["purged_messages"]),
            (discord_text("honeypot.diagnostics.mod_stats.cached_purge_deletes"), stats["cached_purge_deletes"]),
            (discord_text("honeypot.diagnostics.mod_stats.forward_purge_deletes"), stats["forward_purge_deletes"]),
            (discord_text("honeypot.diagnostics.mod_stats.forward_purge_delete_failures"), stats["forward_purge_delete_failures"]),
            (discord_text("honeypot.diagnostics.mod_stats.evidence_capture_failures"), stats["evidence_capture_failures"]),
            (discord_text("honeypot.diagnostics.mod_stats.active_detection_cases"), case_counts["active_cases"]),
            (discord_text("honeypot.diagnostics.mod_stats.due_detection_cases"), case_counts["due_cases"]),
            (discord_text("honeypot.diagnostics.mod_stats.stale_resolving_cases"), case_counts["stale_resolving_cases"]),
            (discord_text("honeypot.diagnostics.mod_stats.failed_containment_cases"), case_counts["failed_containment"]),
            (discord_text("honeypot.diagnostics.mod_stats.forbidden_message_deletes"), case_counts["forbidden_deletes"]),
            (discord_text("honeypot.diagnostics.mod_stats.outstanding_durable_operations"), case_counts["outstanding_operations"]),
            (discord_text("honeypot.diagnostics.mod_stats.queued_privacy_deletions"), case_counts["privacy_deletion_jobs"]),
        )),
        (discord_text("honeypot.diagnostics.mod_stats.honeypot"), (
            (discord_text("honeypot.diagnostics.mod_stats.honeypot_hits"), stats["honeypot_hits"]),
            (discord_text("honeypot.diagnostics.mod_stats.honeypot_reviews"), stats["honeypot_reviews"]),
            (discord_text("honeypot.diagnostics.mod_stats.honeypot_kicks"), stats["honeypot_kicks"]),
            (discord_text("honeypot.diagnostics.mod_stats.honeypot_bans"), stats["honeypot_bans"]),
            (discord_text("honeypot.diagnostics.mod_stats.honeypot_catches"), stats["honeypot_catches"]),
        )),
        (discord_text("honeypot.diagnostics.mod_stats.spam"), (
            (discord_text("honeypot.diagnostics.mod_stats.spam_hits"), stats["spam_hits"]),
            (discord_text("honeypot.diagnostics.mod_stats.spam_reviews"), stats["spam_reviews"]),
            (discord_text("honeypot.diagnostics.mod_stats.spam_kicks"), stats["spam_kicks"]),
            (discord_text("honeypot.diagnostics.mod_stats.spam_bans"), stats["spam_bans"]),
            (discord_text("honeypot.diagnostics.mod_stats.spam_catches"), stats["spam_catches"]),
        )),
        (discord_text("honeypot.diagnostics.mod_stats.image_detection"), (
            (discord_text("honeypot.diagnostics.mod_stats.image_hits"), stats["image_hits"]),
            (discord_text("honeypot.diagnostics.mod_stats.image_reviews"), stats["image_reviews"]),
            (discord_text("honeypot.diagnostics.mod_stats.image_kicks"), stats["image_kicks"]),
            (discord_text("honeypot.diagnostics.mod_stats.image_bans"), stats["image_bans"]),
            (discord_text("honeypot.diagnostics.mod_stats.image_catches"), stats["image_catches"]),
        )),
        (discord_text("honeypot.diagnostics.mod_stats.review"), (
            (discord_text("honeypot.diagnostics.mod_stats.reviews_sent"), stats["reviewed"]),
            (discord_text("honeypot.diagnostics.mod_stats.expired_reviews"), stats["review_expired"]),
            (discord_text("honeypot.diagnostics.mod_stats.ignored_reviews"), stats["ignored"]),
            (discord_text("honeypot.diagnostics.mod_stats.applied_temporary_mutes"), stats["pending_mutes"]),
            (discord_text("honeypot.diagnostics.mod_stats.failed_temporary_mutes"), stats["pending_mute_failures"]),
        )),
        (discord_text("honeypot.diagnostics.mod_stats.joinwatch"), (
            (discord_text("honeypot.diagnostics.mod_stats.total_joins"), total_joins),
            (discord_text("honeypot.diagnostics.mod_stats.young_joins"), young_joins),
            (discord_text("honeypot.diagnostics.mod_stats.young_join_rate"), f"{young_join_rate:.1f}%"),
            (discord_text("honeypot.diagnostics.mod_stats.auto_role_applications_scheduled"), stats["joinwatch_auto_roles_scheduled"]),
            (discord_text("honeypot.diagnostics.mod_stats.pending_role_applications"), live_counts["pending_assignment"]),
            (discord_text("honeypot.diagnostics.mod_stats.auto_roles_applied"), stats["joinwatch_auto_roles"]),
            (discord_text("honeypot.diagnostics.mod_stats.auto_role_failures"), stats["joinwatch_auto_role_failures"]),
            (discord_text("honeypot.diagnostics.mod_stats.auto_roles_cleared"), stats["joinwatch_auto_roles_cleared"]),
            (discord_text("honeypot.diagnostics.mod_stats.active_auto_role_timers"), live_counts["pending_role"]),
            (discord_text("honeypot.diagnostics.mod_stats.auto_role_punishments"), stats["joinwatch_auto_role_punishments"]),
        )),
        (discord_text("honeypot.diagnostics.mod_stats.actions"), (
            (discord_text("honeypot.diagnostics.mod_stats.kicked_users"), stats["kicked"]),
            (discord_text("honeypot.diagnostics.mod_stats.banned_users"), stats["banned"]),
            (discord_text("honeypot.diagnostics.mod_stats.failed_actions"), stats["failed_actions"]),
            (discord_text("honeypot.diagnostics.mod_stats.dry_run_actions"), stats["dry_run_actions"]),
        )),
    )
    lines = []
    for section, values in sections:
        if lines:
            lines.append("")
        lines.append(f"{section}:")
        lines.extend(f"  {label}: {value}" for label, value in values)
    await send_reply(ctx, discord_text("honeypot.diagnostics.honeypot_stats") + box("\n".join(lines)))


async def honeypot_stats(cog, ctx: commands.Context) -> None:
    """Show public server safety statistics."""
    stats = DEFAULT_STATS.copy()
    stats.update(await cog.config.guild(ctx.guild).stats())
    detected_activity = stats["detections"]
    moderation_actions = stats["kicked"] + stats["banned"]
    automated_protections = stats["joinwatch_auto_roles"] + stats["joinwatch_auto_role_punishments"]
    lines = [
        discord_text("honeypot.diagnostics.detected_activity", detected_activity=detected_activity),
        discord_text("honeypot.diagnostics.moderation_actions", moderation_actions=moderation_actions),
        discord_text("honeypot.diagnostics.sent_for_review", reviewed=stats['reviewed']),
        discord_text("honeypot.diagnostics.automated_protections", automated_protections=automated_protections),
    ]
    await send_reply(ctx, discord_text("honeypot.diagnostics.server_safety_stats") + box("\n".join(lines)))


async def honeypot_reset_stats(cog, ctx: commands.Context) -> None:
    """Reset stored honeypot statistics."""
    await cog.config.guild(ctx.guild).stats.set(DEFAULT_STATS.copy())
    await send_reply(ctx, discord_text("honeypot.diagnostics.stats_reset"))


def _verify_detection_case_evidence_directory(cog) -> None:
    probe_path: Path | None = None
    probe_error: OSError | None = None
    try:
        cog._detection_case_files_path.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=cog._detection_case_files_path,
            prefix=".doctor-",
            delete=False,
        ) as probe:
            probe_path = Path(probe.name)
            probe.write(b"ok")
        if probe_path.read_bytes() != b"ok":
            raise OSError(discord_text("honeypot.diagnostics.evidence_directory_read_write_check_failed"))
    except OSError as error:
        probe_error = error
    finally:
        if probe_path is not None:
            try:
                probe_path.unlink(missing_ok=True)
            except OSError as cleanup_error:
                if probe_error is None:
                    probe_error = cleanup_error
    if probe_error is not None:
        raise probe_error


async def _doctor_runtime_checks(cog, guild_id: int) -> tuple[DoctorResult, ...]:
    results: list[DoctorResult] = []
    case_database_ok = True
    try:
        await asyncio.to_thread(cog._case_store.verify_read_write)
    except (OSError, sqlite3.Error) as error:
        case_database_ok = False
        results.append(
            DoctorResult(
                discord_text("honeypot.diagnostics.detection_case_database"),
                "failed",
                discord_text("honeypot.diagnostics.read_write_check_failed", error=error),
            )
        )
    else:
        results.append(DoctorResult(discord_text("honeypot.diagnostics.detection_case_database"), "healthy"))
    try:
        await asyncio.to_thread(_verify_detection_case_evidence_directory, cog)
    except OSError as error:
        results.append(
            DoctorResult(
                discord_text("honeypot.diagnostics.detection_case_evidence_directory"),
                "failed",
                discord_text("honeypot.diagnostics.read_write_check_failed", error=error),
            )
        )
    else:
        results.append(DoctorResult(discord_text("honeypot.diagnostics.detection_case_evidence_directory"), "healthy"))
    if not case_database_ok:
        return tuple(results)

    now = datetime.now(timezone.utc)
    case_counts = await asyncio.to_thread(
        cog._case_store.operational_counts,
        guild_id,
        now,
        now - timedelta(minutes=5),
    )
    for name, count, detail in (
        (
            discord_text("honeypot.diagnostics.due_detection_cases"),
            case_counts["due_cases"],
            discord_text("honeypot.diagnostics.run_detection_case_reconciliation"),
        ),
        (
            discord_text("honeypot.diagnostics.stale_resolving_cases"),
            case_counts["stale_resolving_cases"],
            discord_text("honeypot.diagnostics.run_detection_case_reconciliation"),
        ),
        (
            discord_text("honeypot.diagnostics.failed_containment_cases"),
            case_counts["failed_containment"],
            discord_text("honeypot.diagnostics.inspect_moderation_case_delete_failures"),
        ),
    ):
        results.append(
            DoctorResult(
                f"{name}: {count}",
                "healthy" if count == 0 else "failed",
                detail,
            )
        )
    return tuple(results)


async def _doctor_bait_role_collision_checks(
    cog,
    guild_id: int,
    guild_settings: GuildSettings,
) -> tuple[DoctorResult, ...]:
    bait_role_id = guild_settings.baitrole_id
    if bait_role_id is None:
        return ()

    results: list[DoctorResult] = []
    if bait_role_id == guild_settings.mute_role:
        results.append(
            DoctorResult(
                discord_text("honeypot.diagnostics.bait_role_reuses_the_mute_role"),
                "warning",
                discord_text("honeypot.diagnostics.configure_a_dedicated_bait_role"),
            )
        )
    if bait_role_id == guild_settings.joinwatch_auto_role_id:
        results.append(
            DoctorResult(
                discord_text("honeypot.diagnostics.bait_role_reuses_the_joinwatch_auto_role"),
                "warning",
                discord_text("honeypot.diagnostics.configure_a_dedicated_bait_role"),
            )
        )
    get_cog = getattr(cog.bot, "get_cog", None)
    nhmisc = get_cog("NHMisc") if callable(get_cog) else None
    configured_sticky_role_ids = getattr(nhmisc, "configured_sticky_role_ids", None)
    if callable(configured_sticky_role_ids):
        sticky_role_ids = await configured_sticky_role_ids(guild_id)
        if bait_role_id in sticky_role_ids:
            results.append(
                DoctorResult(
                    discord_text("honeypot.diagnostics.bait_role_reuses_an_nhmisc_sticky_role"),
                    "warning",
                    discord_text("honeypot.diagnostics.configure_a_dedicated_bait_role"),
                )
            )
    return tuple(results)


def _doctor_gif_detector_checks(
    cog,
    guild,
    me,
    guild_settings: GuildSettings,
) -> tuple[DoctorResult, ...]:
    if not guild_settings.gif_detector_enabled:
        return ()
    results: list[DoctorResult] = []
    for format_name, available in media_decoder_support().items():
        results.append(
            DoctorResult(
                discord_text("honeypot.diagnostics.decoder_available", format_name=format_name)
                if available
                else discord_text("honeypot.diagnostics.decoder_unavailable", format_name=format_name),
                "healthy" if available else "failed",
                discord_text("honeypot.diagnostics.reinstall_the_honeypot_requirements_and_reload_the")
                if not available
                else "",
            )
        )
    for channel_id in guild_settings.gif_detector_channels:
        channel = cog._get_text_channel_or_thread(guild, channel_id)
        if channel is None:
            results.append(
                DoctorResult(
                    discord_text("honeypot.diagnostics.gif_detector_channel_is_missing"),
                    "failed",
                    discord_text("honeypot.diagnostics.run_honeypot_gifdetector_channel_remove_and_add"),
                )
            )
            continue
        permissions = channel.permissions_for(me)
        if not getattr(permissions, "send_messages", False):
            results.append(
                DoctorResult(
                    discord_text("honeypot.diagnostics.gif_detector_cannot_send_messages_in", channel_mention=channel.mention),
                    "failed",
                    discord_text("honeypot.diagnostics.grant_send_messages"),
                )
            )
        if not getattr(permissions, "send_messages_in_threads", False):
            results.append(
                DoctorResult(
                    discord_text("honeypot.diagnostics.gif_detector_cannot_send_messages_in_threads", channel_mention=channel.mention),
                    "failed",
                    discord_text("honeypot.diagnostics.grant_send_messages_in_threads"),
                )
            )
        if not getattr(permissions, "manage_messages", False):
            results.append(
                DoctorResult(
                    discord_text("honeypot.diagnostics.gif_detector_cannot_manage_messages_in", channel_mention=channel.mention),
                    "failed",
                    discord_text("honeypot.diagnostics.grant_manage_messages"),
                )
            )
    return tuple(results)


async def _doctor_sanction_checks(cog, guild, settings: GuildSettings) -> tuple[DoctorResult, ...]:
    has_mute_feature = settings.gif_detector_enabled or settings.manual_evidence_channel is not None
    if not any((has_mute_feature, settings.enabled, settings.spam_enabled, settings.imagescan_detector_enabled,
                settings.joinwatch_auto_role_enabled, settings.joinwatch_captcha_enabled, settings.baitrole_enabled)):
        return ()
    moderation = cog.bot.get_cog("NHModeration")
    sanctions = getattr(moderation, "sanctions", None)
    if sanctions is None or not sanctions.enabled(guild.id):
        return (DoctorResult(
            discord_text("honeypot.sanctions_unavailable"), "warning",
            discord_text("honeypot.diagnostics.activate_nhmoderation_cases"),
        ),)
    if not has_mute_feature:
        return ()
    role_id = await moderation.config.guild(guild).get_raw("mute_role_id", default=None)
    role = guild.get_role(role_id) if role_id else None
    if role is None or not role.is_assignable():
        return (DoctorResult(
            discord_text("honeypot.diagnostics.nhmoderation_mute_role_unavailable"), "warning",
            discord_text("honeypot.diagnostics.configure_nhmoderation_mute_role"),
        ),)
    return ()


async def _doctor_configuration_checks(
    cog,
    guild,
    me,
    guild_settings: GuildSettings,
    honeypot_channels: typing.Sequence,
) -> tuple[DoctorResult, ...]:
    results: list[DoctorResult] = []
    if not guild_settings.enabled:
        results.append(DoctorResult(discord_text("honeypot.diagnostics.honeypot_is_disabled"), "warning"))
    if guild_settings.action is None:
        results.append(
            DoctorResult(
                discord_text("honeypot.diagnostics.honeypot_action_is_invalid"),
                "failed",
                discord_text("honeypot.diagnostics.run_honeypot_honeypot_action"),
            )
        )
    if guild_settings.spam_action.value not in CORE_ACTION_OPTIONS:
        results.append(
            DoctorResult(
                discord_text("honeypot.diagnostics.spam_action_is_invalid"),
                "failed",
                discord_text("honeypot.diagnostics.run_honeypot_spam_action"),
            )
        )
    if guild_settings.enabled and not honeypot_channels:
        results.append(
            DoctorResult(
                discord_text("honeypot.diagnostics.no_honeypot_channel_exists"),
                "failed",
                discord_text("honeypot.diagnostics.run_honeypot_channels_honeypot_add"),
            )
        )
    results.extend(await _doctor_bait_role_collision_checks(cog, guild.id, guild_settings))
    if guild_settings.mute_role:
        mute_role = guild.get_role(guild_settings.mute_role)
        if mute_role is None:
            results.append(
                DoctorResult(
                    discord_text("honeypot.diagnostics.mute_role_is_missing"),
                    "failed",
                    discord_text("honeypot.diagnostics.run_honeypot_punishment_mute_role"),
                )
            )
        elif not me.top_role > mute_role:
            results.append(
                DoctorResult(
                    discord_text("honeypot.diagnostics.bot_is_not_above_mute_role"),
                    "failed",
                    discord_text("honeypot.diagnostics.move_bot_role_above_mute_role"),
                )
            )
    role_nt_channel_counts: dict[int, int] = {}
    for entry in guild_settings.manual_punishment_roles.values():
        role = guild.get_role(entry.role_id)
        if role is None:
            results.append(
                DoctorResult(
                    discord_text("honeypot.diagnostics.role_n_t_role_is_missing", role_id=entry.role_id),
                    "failed",
                    discord_text("honeypot.diagnostics.remove_or_reconfigure_the_role_n_t"),
                )
            )
        elif getattr(role, "managed", False) or not me.top_role > role:
            results.append(
                DoctorResult(
                    discord_text("honeypot.diagnostics.role_n_t_role_is_not_manageable", getattr=getattr(role, 'name', entry.role_id)),
                    "failed",
                    discord_text("honeypot.diagnostics.use_a_role_below_the_bot_s"),
                )
            )
        for channel_id in entry.source_channel_ids:
            role_nt_channel_counts[channel_id] = (
                role_nt_channel_counts.get(channel_id, 0) + 1
            )
            if guild.get_channel(channel_id) is None:
                results.append(
                    DoctorResult(
                        discord_text("honeypot.diagnostics.role_n_t_source_channel_is_missing", channel_id=channel_id),
                        "failed",
                        discord_text("honeypot.diagnostics.remove_the_missing_source_channel_from_the"),
                    )
                )
        notification_channel_id = entry.notification_channel_id
        if (
            notification_channel_id is not None
            and guild.get_channel(notification_channel_id) is None
        ):
            results.append(
                DoctorResult(
                    discord_text("honeypot.diagnostics.role_n_t_notification_channel_is_missing", notification_channel_id=notification_channel_id),
                    "failed",
                    discord_text("honeypot.diagnostics.clear_or_replace_the_role_n_t"),
                )
            )
    for channel_id, role_count in role_nt_channel_counts.items():
        if role_count > MAX_MANUAL_PUNISHMENT_ROLES_PER_CHANNEL:
            results.append(
                DoctorResult(
                    discord_text("honeypot.diagnostics.role_n_t_source_channel_has_options", channel_id=channel_id, role_count=role_count),
                    "failed",
                    discord_text("honeypot.diagnostics.keep_at_most_25_role_n_t"),
                )
            )
    results.extend(await _doctor_sanction_checks(cog, guild, guild_settings))
    if guild_settings.joinwatch_auto_role_enabled:
        auto_role_id = guild_settings.joinwatch_auto_role_id
        auto_role = guild.get_role(auto_role_id) if auto_role_id else None
        if auto_role is None:
            results.append(
                DoctorResult(
                    discord_text("honeypot.diagnostics.joinwatch_auto_role_is_missing"),
                    "failed",
                    discord_text("honeypot.diagnostics.run_honeypot_joinwatch_autorole_role"),
                )
            )
        elif not me.top_role > auto_role:
            results.append(
                DoctorResult(
                    discord_text("honeypot.diagnostics.bot_is_not_above_joinwatch_auto_role"),
                    "failed",
                    discord_text("honeypot.diagnostics.move_bot_role_above_the_joinwatch_auto"),
                )
            )
    results.extend(_doctor_gif_detector_checks(cog, guild, me, guild_settings))
    if guild_settings.joinwatch_captcha_enabled or guild_settings.joinwatch_groups_enabled or guild_settings.captcha_panel_message_id:
        results.extend(DoctorResult(issue, "failed", discord_text("honeypot.diagnostics.check_honeypot_captcha_configuration")) for issue in await cog._joinwatch_verification.configuration_issues(guild))
    return tuple(results)


def _destination_is_required(key: str, settings: GuildSettings) -> bool:
    review_required = (
        settings.fallback_action.value == "review"
        or settings.review_enabled
        or settings.whitelist_mode.value == "review"
        or settings.spam_enabled
        and settings.spam_action.value == "review"
    )
    return {
        "errors": any(
            (
                settings.enabled,
                settings.spam_enabled,
                settings.imagescan_detector_enabled,
                settings.gif_detector_enabled,
                settings.joinwatch_enabled,
                settings.baitrole_enabled,
            )
        ),
        "review": review_required,
        "joinwatch": settings.joinwatch_enabled
        and settings.joinwatch_alert_enabled,
        "bait_role": settings.baitrole_enabled,
        "gif_debug": settings.gif_detector_debug_enabled,
        "captcha": settings.joinwatch_captcha_enabled or settings.joinwatch_groups_enabled,
        "captcha_log": settings.joinwatch_captcha_enabled or settings.joinwatch_groups_enabled,
    }.get(key, False)


async def _doctor_destination_checks(
    cog,
    guild,
    me,
    settings: GuildSettings,
) -> tuple[DoctorResult, ...]:
    permission_names = {
        "send_messages": ("send_messages", discord_text("honeypot.diagnostics.send_messages")),
        "read_history": ("read_message_history", discord_text("honeypot.diagnostics.read_message_history")),
        "create_public_threads": ("create_public_threads", discord_text("honeypot.diagnostics.create_public_threads")),
        "send_in_threads": ("send_messages_in_threads", discord_text("honeypot.diagnostics.send_messages_in_threads")),
        "embed_links": ("embed_links", discord_text("honeypot.diagnostics.embed_links")),
        "attach_files": ("attach_files", discord_text("honeypot.diagnostics.attach_files")),
        "manage_threads": ("manage_threads", discord_text("honeypot.diagnostics.manage_threads")),
    }
    results = []
    for spec in channel_routing.CHANNEL_CATEGORIES:
        if spec.kind != "destination":
            continue
        channel_id = getattr(settings, spec.config_field)
        channel = (
            cog._get_text_channel_or_thread(guild, channel_id)
            if channel_id is not None
            else None
        )
        if channel is None:
            if channel_id is not None or _destination_is_required(spec.key, settings):
                results.append(
                    DoctorResult(
                        discord_text("honeypot.diagnostics.channel_is_missing", label=spec.label),
                        "failed",
                        discord_text("honeypot.diagnostics.run_honeypot_channels", central_command=spec.central_command),
                    )
                )
            continue
        if not spec.allow_threads and not isinstance(channel, discord.TextChannel):
            results.append(
                DoctorResult(
                    discord_text("honeypot.diagnostics.must_be_a_normal_text_channel", label=spec.label),
                    "failed",
                    discord_text("honeypot.diagnostics.run_honeypot_channels", central_command=spec.central_command),
                )
            )
            continue
        permissions = channel.permissions_for(me)
        missing = []
        if not getattr(permissions, "view_channel", False):
            missing.append(discord_text("honeypot.diagnostics.view_channel"))
        for permission in spec.required_permissions:
            attribute, label = permission_names[permission]
            if permission == "send_messages" and isinstance(channel, discord.Thread):
                attribute, label = "send_messages_in_threads", discord_text("honeypot.diagnostics.send_messages_in_threads")
            if not getattr(permissions, attribute, False):
                missing.append(label)
        if missing:
            results.append(
                DoctorResult(
                    discord_text("honeypot.diagnostics.channel_permissions", label=spec.label),
                    "failed",
                    discord_text("honeypot.diagnostics.grant") + ", ".join(missing),
                )
            )
    return tuple(results)


async def _doctor_channel_permission_checks(
    cog,
    guild,
    me,
    honeypot_channels: typing.Sequence,
    *,
    missing_purge_permissions,
    is_purgeable_message_channel,
) -> tuple[DoctorResult, ...]:
    results: list[DoctorResult] = []
    for honeypot_channel in honeypot_channels:
        perms = honeypot_channel.permissions_for(me)
        missing_permissions = missing_purge_permissions(perms)
        if missing_permissions:
            results.append(
                DoctorResult(
                    discord_text("honeypot.diagnostics.scope_channel_permissions", channel=honeypot_channel),
                    "failed",
                    discord_text("honeypot.diagnostics.missing") + ", ".join(missing_permissions),
                )
            )
    skipped_channels = []
    purgeable_channels = [
        channel
        for channel in list(guild.channels) + list(guild.threads)
        if is_purgeable_message_channel(channel)
    ]
    for channel in purgeable_channels:
        perms = channel.permissions_for(me)
        if not perms.view_channel:
            continue
        if not perms.manage_messages:
            skipped_channels.append(channel.mention)
    if skipped_channels:
        results.append(
            DoctorResult(
                discord_text("honeypot.diagnostics.cached_purge_can_delete_visible_message_channels"),
                "failed",
                discord_text("honeypot.diagnostics.manage") + ", ".join(skipped_channels),
            )
        )
    return tuple(results)


async def _doctor_guild_permission_checks(
    cog,
    me,
    guild_settings: GuildSettings,
) -> tuple[DoctorResult, ...]:
    results: list[DoctorResult] = []
    guild_perms = me.guild_permissions
    configured_actions = {
        guild_settings.action.value if guild_settings.action is not None else None,
        guild_settings.fallback_action.value,
        guild_settings.spam_action.value,
        guild_settings.imagescan_detector_action.value,
    }
    if "kick" in configured_actions and not guild_perms.kick_members:
        results.append(DoctorResult(discord_text("honeypot.diagnostics.cannot_kick_members"), "failed", discord_text("honeypot.diagnostics.grant_kick_members")))
    if "ban" in configured_actions and not guild_perms.ban_members:
        results.append(DoctorResult(discord_text("honeypot.diagnostics.cannot_ban_members"), "failed", discord_text("honeypot.diagnostics.grant_ban_members")))
    roles_configured = guild_settings.mute_role or guild_settings.joinwatch_auto_role_enabled
    if roles_configured and not guild_perms.manage_roles:
        results.append(
            DoctorResult(
                discord_text("honeypot.diagnostics.cannot_manage_configured_roles"),
                "failed",
                discord_text("honeypot.diagnostics.grant_manage_roles"),
            )
        )
    return tuple(results)


async def _run_doctor_checks(
    checks: typing.Sequence[DoctorCheck],
) -> tuple[DoctorResult, ...]:
    results: list[DoctorResult] = []
    for check in checks:
        results.extend(await check())
    return tuple(results)


def _render_doctor_results(
    results: typing.Sequence[DoctorResult],
) -> tuple[str, ...]:
    failed = [
        f"❌ {result.name}{result.detail}"
        if result.detail.startswith("\n")
        else f"❌ {result.name} - {result.detail}"
        for result in results
        if result.status == "failed"
    ]
    warnings = [
        f"⚠️ {result.name}" if not result.detail else f"⚠️ {result.name} - {result.detail}"
        for result in results
        if result.status == "warning"
    ]
    header = discord_text("honeypot.diagnostics.honeypot_doctor")
    findings = failed + warnings
    body = "\n".join(findings) if findings else discord_text("honeypot.diagnostics.no_configuration_or_runtime_problems_found")
    return tuple(header + page for page in pagify(body, page_length=2000 - len(header)))


async def honeypot_doctor(cog, ctx: commands.Context) -> None:
    """Check honeypot configuration and required permissions."""
    if not cog._channel_is_private(ctx.guild, ctx.channel):
        await send_reply(ctx, discord_text("honeypot.diagnostics.run_this_command_in_a_private_moderator"))
        return
    raw_config = await cog.config.guild(ctx.guild).all()
    guild_settings = GuildSettings.from_mapping(raw_config)
    results = list(
        await _run_doctor_checks([partial(_doctor_runtime_checks, cog, ctx.guild.id)])
    )
    me = ctx.guild.me
    if me is None:
        await send_reply(ctx, discord_text("honeypot.diagnostics.honeypot_doctor_i_couldn_t_check_my"))
        return

    honeypot_channels = tuple(
        channel
        for channel_id in guild_settings.honeypot_channels
        if (channel := cog._get_text_channel_or_thread(ctx.guild, channel_id)) is not None
    )
    checks: list[DoctorCheck] = [
        partial(
            _doctor_configuration_checks,
            cog,
            ctx.guild,
            me,
            guild_settings,
            honeypot_channels,
        ),
        partial(_doctor_destination_checks, cog, ctx.guild, me, guild_settings),
        partial(
            cog._doctor_channel_permission_checks,
            ctx.guild,
            me,
            honeypot_channels,
        ),
        partial(_doctor_guild_permission_checks, cog, me, guild_settings),
    ]
    results.extend(await _run_doctor_checks(checks))
    for page in _render_doctor_results(results):
        await send_private_reply(ctx, page)
