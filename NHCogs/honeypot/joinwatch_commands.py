"""JoinWatch configuration commands and moderator-facing timer views."""

from __future__ import annotations

import asyncio
import io
import secrets
import time
import typing
from collections import Counter
from datetime import datetime, timezone

import discord
from redbot.core import commands
from redbot.core.utils.chat_formatting import box, pagify

from NHCogs.approved_guilds import approved_guilds, interaction_allowed
from NHCogs.command_reply import INTERACTIVE_VIEW_TIMEOUT_SECONDS, send_private_reply, send_reply
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as discord_text

from ..gateway_capabilities import (
    available,
    complete_guild_members,
    describe_incomplete_member_cache,
)
from ..role_hierarchy import require_role_below_member
from . import joinwatch_publication, joinwatch_state
from .captcha_commands import check_configuration
from .joinwatch_groups import (
    MAX_HISTORY_BYTES,
    MAX_JOIN_WINDOW_MINUTES,
    MAXIMUM_GROUP_ACCOUNTS,
    MINIMUM_GROUP_ACCOUNTS,
    GroupCriteria,
)
from .joinwatch_waves import RESTRICTION_OUTCOME_UNCERTAIN
from .settings import (
    BOOL_OPTIONS,
    JOINWATCH_AUTO_ROLE_ACTION_OPTIONS,
    GuildSettings,
)

JOINWATCH_MAX_ACCOUNT_AGE_HOURS = 1_000_000
JOINWATCH_MAX_TIMER_MINUTES = 10_080
WAVE_PROGRESS_INTERVAL_SECONDS = 10
WAVE_RESTORE_RETRY_DELAYS = (5, 30, 120)
UNKNOWN_MESSAGE_CODE = 10008


async def _reschedule_pending_roles(
    cog,
    guild: discord.Guild,
    old_timer_minutes: int,
    new_timer_minutes: int,
) -> int:
    alert_updates = await joinwatch_state.reschedule_pending_roles(
        cog,
        guild,
        old_timer_minutes,
        new_timer_minutes,
    )
    for data, role_id, expires_at in alert_updates:
        role = guild.get_role(role_id)
        if role is None:
            continue
        await joinwatch_publication.publish_joinwatch_incident(
            cog,
            guild,
            data,
            discord_text("honeypot_joinwatch.commands.applied_until",
                role=role.mention,
                time=discord.utils.format_dt(expires_at, style="R"),
            ),
        )
    return len(alert_updates)


async def joinwatch_toggle(cog, ctx: commands.Context, value: bool = None) -> None:
    if value is None:
        current = await cog.config.guild(ctx.guild).joinwatch_enabled()
        await send_reply(ctx,
            discord_text("honeypot_joinwatch.commands.current_choices",
                value=str(current).lower(),
                options=cog._format_options(BOOL_OPTIONS),
            )
        )
    else:
        await cog.config.guild(ctx.guild).joinwatch_enabled.set(value)
        await send_reply(ctx, discord_text("honeypot_joinwatch.commands.joinwatch_enabled_set_to", value=value))


async def joinwatch_alert_toggle(
    cog, ctx: commands.Context, value: bool = None
) -> None:
    if value is None:
        current = await cog.config.guild(ctx.guild).joinwatch_alert_enabled()
        await send_reply(ctx,
            discord_text("honeypot_joinwatch.commands.current_choices",
                value=str(current).lower(),
                options=cog._format_options(BOOL_OPTIONS),
            )
        )
    else:
        await cog.config.guild(ctx.guild).joinwatch_alert_enabled.set(value)
        await send_reply(ctx, discord_text("honeypot_joinwatch.commands.joinwatch_alerts_set_to", value=value))


async def max_age(cog, ctx: commands.Context, hours: int = None) -> None:
    if hours is None:
        current = await cog.config.guild(ctx.guild).joinwatch_min_age_hours()
        await send_reply(ctx, discord_text("honeypot_joinwatch.commands.joinwatch_max_age_hours", value=current))
    elif hours < 1 or hours > JOINWATCH_MAX_ACCOUNT_AGE_HOURS:
        await send_reply(ctx,
            discord_text("honeypot_joinwatch.commands.hours_must_be_between_1_and",
                maximum=JOINWATCH_MAX_ACCOUNT_AGE_HOURS
            )
        )
    else:
        await cog.config.guild(ctx.guild).joinwatch_min_age_hours.set(hours)
        await send_reply(ctx, discord_text("honeypot_joinwatch.commands.joinwatch_max_age_set_to_hours", value=hours))


async def joinwatch_autorole_toggle(
    cog, ctx: commands.Context, value: bool = None
) -> None:
    if value is None:
        current = await cog.config.guild(ctx.guild).joinwatch_auto_role_enabled()
        await send_reply(ctx,
            discord_text("honeypot_joinwatch.commands.current_choices",
                value=str(current).lower(),
                options=cog._format_options(BOOL_OPTIONS),
            )
        )
    else:
        await cog.config.guild(ctx.guild).joinwatch_auto_role_enabled.set(value)
        await send_reply(ctx, discord_text("honeypot_joinwatch.commands.joinwatch_auto_role_set_to", value=value))


async def joinwatch_autorole_role(
    cog, ctx: commands.Context, role: discord.Role | str | None = None
) -> None:
    if isinstance(role, str):
        if role.casefold() != "clear":
            raise commands.UserFeedbackCheckFailure(discord_text("honeypot_joinwatch.commands.provide_a_role_or_use_clear"))
        await cog.config.guild(ctx.guild).joinwatch_auto_role_id.set(None)
        await send_reply(ctx, discord_text("honeypot_joinwatch.commands.joinwatch_auto_role_cleared"))
        return
    if role is None:
        if not cog._channel_is_private(ctx.guild, ctx.channel):
            await send_reply(ctx, discord_text("honeypot_joinwatch.commands.run_this_command_in_a_private_moderator"))
            return
        role_id = await cog.config.guild(ctx.guild).joinwatch_auto_role_id()
        configured_role = ctx.guild.get_role(role_id) if role_id else None
        await send_private_reply(ctx,
            discord_text("honeypot_joinwatch.commands.joinwatch_auto_role",
                role=configured_role.mention if configured_role else discord_text("honeypot_joinwatch.commands.not_set"),
            )
        )
    else:
        role_permission_error = cog._missing_role_assignment_permission(ctx.guild, role)
        if role_permission_error is not None:
            raise commands.UserFeedbackCheckFailure(role_permission_error)
        await require_role_below_member(cog.bot, ctx.guild, ctx.author, role)
        moderation = cog.bot.get_cog("NHModeration")
        if moderation is not None and role.id in await moderation.sticky_role_ids(ctx.guild):
            raise commands.UserFeedbackCheckFailure(discord_text("nhmoderation_mutes.role_conflict"))
        await cog.config.guild(ctx.guild).joinwatch_auto_role_id.set(role.id)
        if moderation is not None:
            await moderation.refresh_shadowban(ctx.guild)
        await send_reply(ctx, discord_text("honeypot_joinwatch.commands.joinwatch_auto_role_set_to_2", role_mention=role.mention))


async def joinwatch_autorole_timer(
    cog, ctx: commands.Context, minutes: int = None
) -> None:
    if minutes is None:
        current = await cog.config.guild(ctx.guild).joinwatch_auto_role_timer_minutes()
        await send_reply(ctx,
            discord_text("honeypot_joinwatch.commands.joinwatch_auto_role_timer_minutes", value=current)
        )
    elif minutes < 1 or minutes > JOINWATCH_MAX_TIMER_MINUTES:
        await send_reply(ctx, discord_text("honeypot_joinwatch.commands.timer_must_be_between_1_and_10080"))
    else:
        old_minutes = await cog.config.guild(ctx.guild).joinwatch_auto_role_timer_minutes()
        await cog.config.guild(ctx.guild).joinwatch_auto_role_timer_minutes.set(minutes)
        updated = await _reschedule_pending_roles(
            cog,
            ctx.guild,
            old_minutes,
            minutes,
        )
        await send_reply(ctx,
            discord_text("honeypot_joinwatch.commands.joinwatch_auto_role_timer_set_to_minutes",
                value=minutes,
                count=updated,
            )
        )


async def joinwatch_autorole_action(
    cog, ctx: commands.Context, value: str = None
) -> None:
    if value is None:
        current = await cog.config.guild(ctx.guild).joinwatch_auto_role_action()
        await send_reply(ctx,
            discord_text("honeypot_joinwatch.commands.current_choices",
                value=current,
                options=cog._format_options(JOINWATCH_AUTO_ROLE_ACTION_OPTIONS),
            )
        )
    elif value not in JOINWATCH_AUTO_ROLE_ACTION_OPTIONS:
        await send_reply(ctx,
            discord_text("honeypot_joinwatch.commands.choose_one_of",
                options=cog._format_options(JOINWATCH_AUTO_ROLE_ACTION_OPTIONS)
            )
        )
    else:
        await cog.config.guild(ctx.guild).joinwatch_auto_role_action.set(value)
        await send_reply(ctx,
            discord_text("honeypot_joinwatch.commands.joinwatch_auto_role_action_set_to", value=value)
        )


async def joinwatch_bantimers(cog, ctx: commands.Context) -> None:
    if not cog._group_overview_is_private(ctx):
        await send_reply(ctx, discord_text("honeypot_joinwatch.commands.use_this_command_in_a_private_moderator"))
        return
    raw_config = await cog.config.guild(ctx.guild).all()
    guild_settings = GuildSettings.from_mapping(raw_config)
    pending_roles = (await joinwatch_state.open_maps(cog, ctx.guild))["pending_role"]
    role = ctx.guild.get_role(guild_settings.joinwatch_auto_role_id)
    role_members = role.members if role is not None else []
    without_timer = sorted(
        (member for member in role_members if str(member.id) not in pending_roles),
        key=lambda member: (member.display_name.casefold(), member.id),
    )

    now = datetime.now(timezone.utc)
    invalid = 0
    entries: list[tuple[datetime, str]] = []
    tests: list[str] = []
    for member_id_str, data in pending_roles.items():
        try:
            member_id = int(member_id_str)
            expires_at = datetime.fromisoformat(typing.cast(str, data["expires_at"]))
        except (KeyError, TypeError, ValueError):
            invalid += 1
            continue

        member = ctx.guild.get_member(member_id)
        member_label = (
            f"{member.display_name} ({member.id})"
            if member is not None
            else discord_text("honeypot_joinwatch.commands.unknown_member", id=member_id)
        )
        applied_at = None
        if data.get("applied_at") is not None:
            try:
                applied_at = datetime.fromisoformat(
                    typing.cast(str, data["applied_at"])
                )
            except (TypeError, ValueError):
                applied_at = None
        applied = (
            discord.utils.format_dt(applied_at, style="R")
            if applied_at is not None
            else discord_text("honeypot_joinwatch.commands.unknown")
        )
        if data.get("test"):
            tests.append(discord_text(
                "honeypot_joinwatch.commands.test_applied", member=member_label,
                deadline=discord.utils.format_dt(expires_at, style="R"), applied=applied,
            ))
            continue
        deadline = (
            discord_text("honeypot_joinwatch.commands.due_now")
            if expires_at <= now
            else discord.utils.format_dt(expires_at, style="R")
        )
        entries.append(
            (
                expires_at,
                discord_text("honeypot_joinwatch.commands.deadline_applied",
                    member=member_label,
                    deadline=deadline,
                    applied=applied,
                ),
            )
        )

    entries.sort(key=lambda item: item[0])
    lines = [discord_text("honeypot_joinwatch.commands.joinwatch_shadowbans")]
    if role is None:
        lines.append(discord_text("honeypot_joinwatch.commands.shadowban_role_not_configured_or_unavailable"))
    else:
        lines.append(discord_text("honeypot_joinwatch.commands.shadowban_role_holders", count=len(role_members)))
    if not ctx.guild.chunked:
        lines.append(discord_text("honeypot_joinwatch.commands.member_cache_is_incomplete_role_holders_may"))
    if invalid:
        lines.append(discord_text("honeypot_joinwatch.commands.skipped_invalid_timers", count=invalid))
    lines.extend(["", discord_text("honeypot_joinwatch.commands.with_timer", count=len(entries))])
    lines.extend(f"{index}. {entry}" for index, (_, entry) in enumerate(entries, 1))
    if tests:
        lines.extend(["", discord_text("honeypot_joinwatch.commands.captcha_tests", count=len(tests))])
        lines.extend(f"{index}. {entry}" for index, entry in enumerate(tests, 1))
    lines.extend(["", discord_text("honeypot_joinwatch.commands.without_joinwatch_timer", count=len(without_timer))])
    lines.extend(
        f"{index}. {member.display_name} ({member.id})"
        for index, member in enumerate(without_timer, 1)
    )
    for page in pagify("\n".join(lines), page_length=1900):
        await send_private_reply(ctx, page, allowed_mentions=discord.AllowedMentions.none())


async def joinwatch_autorole_randomize_toggle(
    cog, ctx: commands.Context, value: bool = None
) -> None:
    if value is None:
        current = (
            await cog.config.guild(ctx.guild).joinwatch_auto_role_random_delay_enabled()
        )
        await send_reply(ctx,
            discord_text("honeypot_joinwatch.commands.current_choices",
                value=str(current).lower(),
                options=cog._format_options(BOOL_OPTIONS),
            )
        )
    else:
        await cog.config.guild(ctx.guild).joinwatch_auto_role_random_delay_enabled.set(
            value
        )
        await send_reply(ctx,
            discord_text("honeypot_joinwatch.commands.joinwatch_auto_role_randomized_delay_set_to",
                value=value
            )
        )


async def joinwatch_autorole_randomize_min_time(
    cog, ctx: commands.Context, minutes: int = None
) -> None:
    if minutes is None:
        current = (
            await cog.config.guild(ctx.guild).joinwatch_auto_role_random_delay_min_minutes()
        )
        await send_reply(ctx,
            discord_text("honeypot_joinwatch.commands.joinwatch_auto_role_randomized_minimum_minutes",
                value=current
            )
        )
    elif minutes < 1 or minutes > JOINWATCH_MAX_TIMER_MINUTES:
        await send_reply(ctx, discord_text("honeypot_joinwatch.commands.minimum_delay_must_be_between_1_and"))
    else:
        current_max = (
            await cog.config.guild(ctx.guild).joinwatch_auto_role_random_delay_max_minutes()
        )
        await cog.config.guild(ctx.guild).joinwatch_auto_role_random_delay_min_minutes.set(
            minutes
        )
        if minutes > current_max:
            await cog.config.guild(ctx.guild).joinwatch_auto_role_random_delay_max_minutes.set(
                minutes
            )
            await send_reply(ctx,
                discord_text("honeypot_joinwatch.commands.joinwatch_randomized_delay_minimum_and_maximum_set", value=minutes)
            )
        else:
            await send_reply(ctx,
                discord_text("honeypot_joinwatch.commands.joinwatch_randomized_delay_minimum_set_to_minutes", value=minutes)
            )


async def joinwatch_autorole_randomize_max_time(
    cog, ctx: commands.Context, minutes: int = None
) -> None:
    if minutes is None:
        current = (
            await cog.config.guild(ctx.guild).joinwatch_auto_role_random_delay_max_minutes()
        )
        await send_reply(ctx,
            discord_text("honeypot_joinwatch.commands.joinwatch_auto_role_randomized_maximum_minutes",
                value=current
            )
        )
    elif minutes < 1 or minutes > JOINWATCH_MAX_TIMER_MINUTES:
        await send_reply(ctx, discord_text("honeypot_joinwatch.commands.maximum_delay_must_be_between_1_and"))
    else:
        current_min = (
            await cog.config.guild(ctx.guild).joinwatch_auto_role_random_delay_min_minutes()
        )
        if minutes < current_min:
            await send_reply(ctx,
                discord_text("honeypot_joinwatch.commands.maximum_delay_must_be_greater_than_or", value=current_min)
            )
            return
        await cog.config.guild(ctx.guild).joinwatch_auto_role_random_delay_max_minutes.set(
            minutes
        )
        await send_reply(ctx,
            discord_text("honeypot_joinwatch.commands.joinwatch_randomized_delay_maximum_set_to_minutes",
                value=minutes
            )
        )


async def config_joinwatch(cog, ctx: commands.Context) -> None:
    if not cog._channel_is_private(ctx.guild, ctx.channel):
        await send_reply(ctx, discord_text("honeypot_joinwatch.commands.run_this_command_in_a_private_moderator"))
        return
    raw_config = await cog.config.guild(ctx.guild).all()
    guild_settings = GuildSettings.from_mapping(raw_config)
    live_counts = await joinwatch_state.live_counts(cog, ctx.guild)
    lines = [
        discord_text("honeypot_joinwatch.commands.joinwatch"),
        discord_text("honeypot_joinwatch.commands.enabled", bool_setting=cog._format_bool_setting(guild_settings.joinwatch_enabled)),
        discord_text("honeypot_joinwatch.commands.alerts", bool_setting=cog._format_bool_setting(guild_settings.joinwatch_alert_enabled)),
        discord_text("honeypot_joinwatch.commands.channel", channel_setting=cog._format_channel_setting(ctx.guild, guild_settings.joinwatch_channel)),
        discord_text("honeypot_joinwatch.commands.maximum_account_age_hours", hours=guild_settings.joinwatch_min_age_hours),
        "",
        discord_text("honeypot_joinwatch.commands.auto_role"),
        discord_text("honeypot_joinwatch.commands.enabled", bool_setting=cog._format_bool_setting(guild_settings.joinwatch_auto_role_enabled)),
        discord_text("honeypot_joinwatch.commands.role", role_setting=cog._format_role_setting(ctx.guild, guild_settings.joinwatch_auto_role_id)),
        discord_text("honeypot_joinwatch.commands.timer_minutes", minutes=guild_settings.joinwatch_auto_role_timer_minutes),
        discord_text("honeypot_joinwatch.commands.action", joinwatch_auto_role_action_value=guild_settings.joinwatch_auto_role_action.value),
        discord_text("honeypot_joinwatch.commands.randomized_delay", bool_setting=cog._format_bool_setting(guild_settings.joinwatch_auto_role_random_delay_enabled)),
        discord_text("honeypot_joinwatch.commands.delay_range_to_minutes", min=guild_settings.joinwatch_auto_role_random_delay_min_minutes, max=guild_settings.joinwatch_auto_role_random_delay_max_minutes),
        discord_text("honeypot_joinwatch.commands.pending_role_applications", pending_assignment=live_counts['pending_assignment']),
        discord_text("honeypot_joinwatch.commands.active_joinwatch_timers", pending_role=live_counts['pending_role']),
        discord_text("honeypot_joinwatch.commands.captcha_for_new_joins", lower=str(guild_settings.joinwatch_captcha_enabled).lower()),
        discord_text("honeypot_joinwatch.commands.group_rule", lower=str(guild_settings.joinwatch_groups_enabled).lower()),
        discord_text("honeypot_joinwatch.commands.raid_start_threshold_matching_accounts_2", joinwatch_raid_threshold=guild_settings.joinwatch_raid_threshold),
        discord_text("honeypot_joinwatch.commands.raid_join_window_minutes_2", joinwatch_raid_join_window_minutes=guild_settings.joinwatch_raid_join_window_minutes),
        discord_text("honeypot_joinwatch.commands.group_criteria_accounts_minutes_hours", joinwatch_groups_minimum_accounts=guild_settings.joinwatch_groups_minimum_accounts, joinwatch_groups_join_window_minutes=guild_settings.joinwatch_groups_join_window_minutes, joinwatch_groups_creation_distance_hours=guild_settings.joinwatch_groups_creation_distance_hours),
    ]
    await send_private_reply(ctx, discord_text("honeypot_joinwatch.commands.joinwatch_config") + box("\n".join(lines)))


async def _require_private(cog, ctx) -> bool:
    if cog._channel_is_private(ctx.guild, ctx.channel):
        return True
    await send_reply(ctx, discord_text("honeypot_joinwatch.commands.run_this_command_in_a_private_moderator"))
    return False


async def captcha_toggle(cog, ctx, value: bool) -> None:
    if not await _require_private(cog, ctx):
        return
    if value:
        await check_configuration(cog, ctx.guild)
    await cog.config.guild(ctx.guild).joinwatch_captcha_enabled.set(value)
    adopted = 0
    if value:
        adopted = await cog._joinwatch_verification.enable_existing(ctx.guild)
    await send_private_reply(ctx, discord_text("honeypot_joinwatch.commands.captcha_for_new_age_based_joinwatch_entries", lower=str(value).lower(), adopted=adopted), allowed_mentions=discord.AllowedMentions.none())


async def groups_toggle(cog, ctx, value: bool) -> None:
    if not await _require_private(cog, ctx):
        return
    if value:
        await check_configuration(cog, ctx.guild)
    await cog.config.guild(ctx.guild).joinwatch_groups_enabled.set(value)
    await send_private_reply(ctx, discord_text("honeypot_joinwatch.commands.group_rule_for_new_joins_no_historical", lower=str(value).lower()), allowed_mentions=discord.AllowedMentions.none())


async def raid_threshold(cog, ctx, accounts):
    if not await _require_private(cog, ctx):
        return
    setting = cog.config.guild(ctx.guild).joinwatch_raid_threshold
    if accounts is not None:
        if not MINIMUM_GROUP_ACCOUNTS <= accounts <= MAXIMUM_GROUP_ACCOUNTS:
            raise commands.UserFeedbackCheckFailure(
                discord_text("honeypot_joinwatch.commands.choose_between_and_accounts", minimum_group_accounts=MINIMUM_GROUP_ACCOUNTS, maximum_group_accounts=MAXIMUM_GROUP_ACCOUNTS)
            )
        await setting.set(accounts)
    message = discord_text("honeypot_joinwatch.commands.raid_start_threshold_matching_accounts", setting=await setting())
    if accounts is None:
        message += f"\n`{ctx.clean_prefix}{ctx.command.qualified_name} {ctx.command.usage}`"
    await send_private_reply(ctx, message, allowed_mentions=discord.AllowedMentions.none())


async def raid_window(cog, ctx, minutes):
    if not await _require_private(cog, ctx):
        return
    setting = cog.config.guild(ctx.guild).joinwatch_raid_join_window_minutes
    if minutes is not None:
        if not 1 <= minutes <= MAX_JOIN_WINDOW_MINUTES:
            raise commands.UserFeedbackCheckFailure(discord_text("honeypot_joinwatch.commands.choose_between_1_and_minutes", max_join_window_minutes=MAX_JOIN_WINDOW_MINUTES))
        await setting.set(minutes)
    message = discord_text("honeypot_joinwatch.commands.raid_join_window_minutes", setting=await setting())
    if minutes is None:
        message += f"\n`{ctx.clean_prefix}{ctx.command.qualified_name} {ctx.command.usage}`"
    await send_private_reply(ctx, message, allowed_mentions=discord.AllowedMentions.none())


async def raid(cog, ctx, enabled):
    if not await _require_private(cog, ctx):
        return
    if enabled is not None:
        if enabled:
            await check_configuration(cog, ctx.guild)
            if missing := cog._missing_action_permission(ctx.guild, "ban"):
                raise commands.UserFeedbackCheckFailure(missing)
        await cog._joinwatch_groups.set_raid(ctx.guild, enabled)
    until = await asyncio.to_thread(cog._case_store.raid_until, ctx.guild.id)
    if until is None:
        message = discord_text("honeypot_joinwatch.commands.raid_verification_is_off")
    elif until > time.time():
        message = discord_text("honeypot_joinwatch.commands.raid_verification_ends_t_r_unless_another", until=until)
    else:
        message = discord_text("honeypot_joinwatch.commands.raid_verification_is_armed_and_waiting_for")
    if enabled is None:
        message += f"\n`{ctx.clean_prefix}{ctx.command.qualified_name} {ctx.command.usage}`"
    await send_private_reply(ctx, message, allowed_mentions=discord.AllowedMentions.none())


async def config_groups(cog, ctx) -> None:
    configured = GuildSettings.from_mapping(await cog.config.guild(ctx.guild).all())
    await cog._send_config_dump(ctx, discord_text("honeypot_joinwatch.commands.joinwatch_groups"), [(discord_text("honeypot_joinwatch.commands.configuration"), "\n".join((
        discord_text("honeypot_joinwatch.commands.enabled_2", lower=str(configured.joinwatch_groups_enabled).lower()),
        discord_text("honeypot_joinwatch.commands.minimum_accounts", joinwatch_groups_minimum_accounts=configured.joinwatch_groups_minimum_accounts),
        discord_text("honeypot_joinwatch.commands.join_window_minutes", joinwatch_groups_join_window_minutes=configured.joinwatch_groups_join_window_minutes),
        discord_text("honeypot_joinwatch.commands.creation_distance_hours", joinwatch_groups_creation_distance_hours=configured.joinwatch_groups_creation_distance_hours),
        discord_text("honeypot_joinwatch.commands.criteria_changes_affect_future_joins_only_while"),
    )))])


def _criteria(minimum_accounts, join_window_minutes, creation_distance_hours):
    try:
        return GroupCriteria(minimum_accounts, join_window_minutes, creation_distance_hours)
    except (ValueError, TypeError) as error:
        raise commands.UserFeedbackCheckFailure(str(error)) from error


def _criteria_text(values) -> str:
    return discord_text(
        "honeypot_joinwatch.commands.criteria_summary",
        minimum_accounts=values["minimum_accounts"],
        join_window_minutes=values["join_window_minutes"],
        creation_distance_hours=values["creation_distance_hours"],
    )


def wave_embed(record, *, criteria_change=False):
    title = discord_text("honeypot_joinwatch.commands.group_criteria_preview") if criteria_change else discord_text("honeypot_joinwatch.commands.historical_wave")
    embed = discord.Embed(title=title, description=discord_text("honeypot_joinwatch.commands.new_accounts_state", new=record.get('new', 0), status=record.get('status', 'preview')))
    rows = [
        discord_text("honeypot_joinwatch.commands.criteria", criteria_text=_criteria_text(record['criteria'])),
        discord_text("honeypot_joinwatch.commands.matching_present", matching_present=record.get('matching_present', 0)),
        discord_text("honeypot_joinwatch.commands.already_verified_or_enrolled", already=record.get('already', 0)),
        discord_text("honeypot_joinwatch.commands.excluded", excluded=record.get('excluded', 0)),
        discord_text("honeypot_joinwatch.commands.calculated", created_at=record.get('created_at', discord_text("honeypot_joinwatch.commands.calculation_unavailable"))),
        discord_text("honeypot_joinwatch.commands.data", value=discord_text("honeypot_joinwatch.commands.data_complete") if record.get('complete') else discord_text("honeypot_joinwatch.commands.data_incomplete")),
    ]
    if criteria_change:
        rows.insert(0, discord_text("honeypot_joinwatch.commands.previous", criteria_text=_criteria_text(record['previous'])))
        if record.get("status") == "confirmed":
            rows.append(discord_text("honeypot_joinwatch.commands.criteria_saved_for_future_joins_no_historical"))
        elif record.get("status") == "cancelled":
            rows.append(discord_text("honeypot_joinwatch.commands.criteria_change_cancelled_settings_unchanged"))
        else:
            rows.append(discord_text("honeypot_joinwatch.commands.confirm_changes_the_criteria_for_future_joins"))
    else:
        notification = record.get('notifications', {})
        rows.append(discord_text("honeypot_joinwatch.commands.invitations_people_every_seconds_about_seconds", batch_size=notification.get('batch_size', 5), interval_seconds=notification.get('interval_seconds', 10), estimated_seconds=notification.get('estimated_seconds', 0)))
        rows.append(discord_text("honeypot_joinwatch.commands.start_applies_restrictions_to_this_saved_candidate"))
        rows.append(discord_text("honeypot_joinwatch.commands.pause_stops_new_restrictions_and_invitations_but"))
    embed.add_field(name=discord_text("honeypot_joinwatch.commands.scope"), value="\n".join(rows)[:1024], inline=False)
    if record.get("entries"):
        counts = Counter(entry["status"] for entry in record["entries"].values())
        applied = sum(counts[status] for status in ("enrolled", "notifying", "notified", "notification_unknown", "released"))
        notified = sum("notification_message_id" in entry for entry in record["entries"].values())
        pending = sum(counts[status] for status in ("queued", "preparing", "enrolling", "enrolled"))
        rows = [
            discord_text("honeypot_joinwatch.commands.prepared", applied=applied),
            discord_text("honeypot_joinwatch.commands.restrictions_applied", applied=applied),
            discord_text("honeypot_joinwatch.commands.invitations_sent", notified=notified),
            discord_text("honeypot_joinwatch.commands.pending", sum=0 if record["status"] == "rolled_back" else pending),
            discord_text("honeypot_joinwatch.commands.errors_or_uncertain", sum=sum(counts[status] for status in ("error", "uncertain", "notification_unknown"))),
            discord_text("honeypot_joinwatch.commands.skipped", skipped=counts["skipped"]),
        ]
        if counts['notification_unknown']:
            rows.append(discord_text("honeypot_joinwatch.commands.some_invitations_may_or_may_not_have"))
        if record.get("error"):
            error = record["error"]
            if error == RESTRICTION_OUTCOME_UNCERTAIN:
                error = discord_text("honeypot_joinwatch.waves.restriction_outcome_needs_moderator_reconciliation")
            rows.append(discord_text("honeypot_joinwatch.commands.attention", error=error))
        embed.add_field(name=discord_text("honeypot_joinwatch.commands.progress"), value="\n".join(rows)[:1024], inline=False)
    return embed


def _can_manage(interaction, owner_id, cog) -> bool:
    return (
        interaction.guild is not None
        and interaction.user.id == owner_id
        and interaction.permissions.manage_messages
        and cog._channel_is_private(interaction.guild, interaction.channel)
    )


class ModeratorConfirmationView(discord.ui.View):
    async def on_error(self, interaction, error, item) -> None:
        self.cog._support.schedule_error(source="Honeypot", action="JoinWatch confirmation", error=error)
        await for_bot(self.cog.bot).run_interaction_reply(interaction.followup.send, content=discord_text("honeypot_joinwatch.commands.the_operation_couldn_t_be_completed_check"), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


class CriteriaConfirmationView(ModeratorConfirmationView):
    def __init__(self, cog, preview, owner_id):
        super().__init__(timeout=INTERACTIVE_VIEW_TIMEOUT_SECONDS)
        self.cog, self.preview, self.owner_id = cog, preview, owner_id
        self._used = False
        for label, style, confirm in (
            (discord_text("honeypot_joinwatch.commands.confirm_criteria_button"), discord.ButtonStyle.success, True),
            (discord_text("honeypot_joinwatch.commands.cancel"), discord.ButtonStyle.secondary, False),
        ):
            button = discord.ui.Button(label=label, style=style, custom_id=secrets.token_urlsafe(24))

            async def callback(interaction, confirmed=confirm):
                await interaction.response.defer()
                if not _can_manage(interaction, self.owner_id, self.cog):
                    await for_bot(self.cog.bot).run_interaction_reply(interaction.followup.send, content=discord_text("honeypot_joinwatch.commands.only_the_moderator_who_opened_this_preview"), ephemeral=True)
                    return
                if self._used:
                    await for_bot(self.cog.bot).run_interaction_reply(interaction.followup.send, content=discord_text("honeypot_joinwatch.commands.this_preview_is_already_closed"), ephemeral=True)
                    return
                if confirmed:
                    try:
                        await self.cog._joinwatch_groups.confirm_criteria(interaction.guild, self.preview, interaction.user.id, True)
                    except ValueError as error:
                        await for_bot(self.cog.bot).run_interaction_reply(interaction.followup.send, content=str(error), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                        return
                self._used = True
                record = {**self.preview, "status": "confirmed" if confirmed else "cancelled"}
                await for_bot(self.cog.bot).run(Priority.REPLY, interaction.message.edit, embed=wave_embed(record, criteria_change=True), view=None, allowed_mentions=discord.AllowedMentions.none())

            button.callback = callback
            self.add_item(button)


async def _reply_to_rollback(cog, interaction, wave_id, progress_message, content, *, view=None):
    try:
        await interaction.edit_original_response(content=content, view=view, allowed_mentions=discord.AllowedMentions.none())
    finally:
        # The wave has already changed even if the private interaction expired
        await _edit_wave_message(cog, interaction.guild, wave_id, progress_message, Priority.REPLY)


class WaveControlView(ModeratorConfirmationView):
    """Persistent, owner-bound controls resolving the saved wave each time."""

    def __init__(self, cog, record):
        super().__init__(timeout=None)
        self.cog, self.wave_id = cog, record["id"]
        self.wave_status = record["status"]
        self.owner_id = record["moderator_id"]
        labels = {
            "preview": [(discord_text("honeypot_joinwatch.commands.start_wave", new=record.get('new', 0)), "confirm"), (discord_text("honeypot_joinwatch.commands.cancel"), "cancel")],
            "running": [(discord_text("honeypot_joinwatch.commands.pause"), "pause"), (discord_text("honeypot_joinwatch.commands.rollback"), "rollback")],
            "paused": [(discord_text("honeypot_joinwatch.commands.resume"), "resume"), (discord_text("honeypot_joinwatch.commands.rollback"), "rollback")],
            "completed": [(discord_text("honeypot_joinwatch.commands.rollback"), "rollback"), (discord_text("honeypot_joinwatch.commands.mark_finished"), "finish")],
        }.get(record.get("status"), [])
        for label, action in labels:
            button = discord.ui.Button(label=label, style=discord.ButtonStyle.danger if action == "rollback" else discord.ButtonStyle.secondary, custom_id=f"honeypot:wave:{self.wave_id}:{action}")

            async def callback(interaction, selected=action):
                await self.control(interaction, selected)

            button.callback = callback
            self.add_item(button)

    async def control(self, interaction, action):
        await interaction.response.defer(ephemeral=True, thinking=action == "rollback")
        if not _can_manage(interaction, self.owner_id, self.cog):
            await for_bot(self.cog.bot).run_interaction_reply(interaction.followup.send, content=discord_text("honeypot_joinwatch.commands.only_the_moderator_who_opened_this_wave"), ephemeral=True)
            return
        owner = self.cog._joinwatch_waves
        operation = owner.rollback_preview if action == "rollback" else getattr(owner, action)
        try:
            result = await operation(interaction.guild, self.wave_id, interaction.user.id, True)
        except ValueError as error:
            await for_bot(self.cog.bot).run_interaction_reply(interaction.followup.send, content=str(error), ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            return
        if action == "rollback":
            await _reply_to_rollback(
                self.cog, interaction, self.wave_id, interaction.message,
                discord_text("honeypot_joinwatch.commands.rollback_will_settle_this_wave_s_own", rollback_count=result["rollback_count"]),
                view=WaveRollbackView(self.cog, self.wave_id, self.owner_id, result["confirmation_token"], interaction.message),
            )
        else:
            await _edit_wave_message(self.cog, interaction.guild, self.wave_id, interaction.message, Priority.REPLY)


class WaveRollbackView(ModeratorConfirmationView):
    def __init__(self, cog, wave_id, owner_id, confirmation_token, progress_message):
        super().__init__(timeout=INTERACTIVE_VIEW_TIMEOUT_SECONDS)
        self.cog, self.wave_id, self.owner_id = cog, wave_id, owner_id
        for label, style, confirm in (
            (discord_text("honeypot_joinwatch.commands.confirm_rollback_button"), discord.ButtonStyle.danger, True),
            (discord_text("honeypot_joinwatch.commands.cancel_rollback_button"), discord.ButtonStyle.secondary, False),
        ):
            button = discord.ui.Button(label=label, style=style, custom_id=secrets.token_urlsafe(24))

            async def callback(interaction, confirmed=confirm):
                await interaction.response.defer(ephemeral=True)
                if not _can_manage(interaction, self.owner_id, self.cog):
                    return
                owner = self.cog._joinwatch_waves
                action = owner.rollback if confirmed else owner.cancel_rollback
                try:
                    record = await action(
                        interaction.guild, self.wave_id, interaction.user.id, True,
                        confirmation_token=confirmation_token,
                    )
                except ValueError as error:
                    await interaction.edit_original_response(content=str(error), view=None, allowed_mentions=discord.AllowedMentions.none())
                    return
                content = (discord_text("honeypot_joinwatch.commands.wave_state", status=record["status"])
                           if confirmed else discord_text("honeypot_joinwatch.commands.rollback_cancelled"))
                await _reply_to_rollback(self.cog, interaction, self.wave_id, progress_message, content)

            button.callback = callback
            self.add_item(button)


async def groups_criteria(cog, ctx, minimum_accounts, join_window_minutes, creation_distance_hours):
    if not await _require_private(cog, ctx):
        return
    criteria = _criteria(minimum_accounts, join_window_minutes, creation_distance_hours)
    preview = await cog._joinwatch_groups.criteria_preview(ctx.guild, criteria, ctx.author.id)
    await send_private_reply(ctx, embed=wave_embed(preview, criteria_change=True), view=CriteriaConfirmationView(cog, preview, ctx.author.id), allowed_mentions=discord.AllowedMentions.none())


async def wave(cog, ctx, minimum_accounts, join_window_minutes, creation_distance_hours):
    if not await _require_private(cog, ctx):
        return
    criteria = _criteria(minimum_accounts, join_window_minutes, creation_distance_hours)
    preview = await cog._joinwatch_waves.preview(ctx.guild, criteria, ctx.author.id)
    candidates = "\n".join(discord_text("honeypot_joinwatch.commands.wave_candidate_row", uid=uid, getattr=getattr(ctx.guild.get_member(int(uid)), 'display_name', discord_text("honeypot_joinwatch.commands.member_not_cached"))) for uid in preview['targets'])
    message = await send_private_reply(ctx, embed=wave_embed(preview), view=WaveControlView(cog, preview), file=discord.File(io.BytesIO(candidates.encode('utf-8')), filename="wave-candidates.txt"), allowed_mentions=discord.AllowedMentions.none())
    await cog._joinwatch_waves.attach_message(ctx.guild, preview['id'], ctx.channel.id, message.id)


async def history_rebuild(cog, ctx):
    if not await _require_private(cog, ctx):
        return
    if not available(ctx.bot, "members"):
        raise commands.UserFeedbackCheckFailure(discord_text("honeypot_joinwatch.commands.rebuilding_join_history_requires_the_server_members"))
    guild = ctx.guild
    chunked_members = None
    if not guild.unavailable and not guild.chunked:
        try:
            chunked_members = await asyncio.wait_for(guild.chunk(cache=True), timeout=120)
        except asyncio.TimeoutError as error:
            raise commands.UserFeedbackCheckFailure(discord_text("honeypot_joinwatch.commands.fetching_members_timed_out_try_again_later")) from error
    members = complete_guild_members(guild, chunked_members)
    if members is None:
        issue = describe_incomplete_member_cache(guild, chunked_members)
        raise commands.UserFeedbackCheckFailure(
            discord_text("honeypot_joinwatch.commands.discord_s_member_list_is_incomplete_try", issue=issue)
        )
    try:
        added, known, undated = await cog._joinwatch_groups.rebuild_history(guild, members)
    except ValueError as error:
        raise commands.UserFeedbackCheckFailure(str(error)) from error
    await send_private_reply(ctx,
        discord_text("honeypot_joinwatch.commands.joinwatch_history_added_from_current_join_dates", added=added, known=known, undated=undated)
    )


async def history_import(cog, ctx):
    if not await _require_private(cog, ctx):
        return
    attachments = ctx.message.attachments
    if len(attachments) != 1 or not attachments[0].filename.lower().endswith('.json'):
        raise commands.UserFeedbackCheckFailure(discord_text("honeypot_joinwatch.commands.attach_one_normalized_history_json_file"))
    if attachments[0].size > MAX_HISTORY_BYTES:
        raise commands.UserFeedbackCheckFailure(discord_text("honeypot_joinwatch.commands.history_files_must_be_no_larger_than"))
    payload = await attachments[0].read()
    try:
        result = await cog._joinwatch_groups.import_history(ctx.guild, payload)
    except (ValueError, TypeError) as error:
        raise commands.UserFeedbackCheckFailure(str(error)) from error
    await send_private_reply(ctx, discord_text("honeypot_joinwatch.commands.history_imported_observations_total_no_roles_were", imported=result['imported'], total=result['total']), allowed_mentions=discord.AllowedMentions.none())


def _private_wave_channel(cog, guild, channel_id, *, restoring):
    channel = cog._get_text_channel_or_thread(guild, channel_id)
    if channel is None and restoring:
        # Restored waves have no progress tick to retry a startup cache miss
        raise LookupError("JoinWatch wave channel is unavailable")
    if channel is None or not cog._channel_is_private(guild, channel):
        return None
    return channel


async def _edit_wave_message(cog, guild, wave_id, message, priority, *, restored_view=None):
    async def publish(edit):
        # A queued progress update may have been overtaken by a moderator action
        record = await cog._joinwatch_waves.status(guild, wave_id)
        if priority == Priority.BACKGROUND and (
            record.get("channel_id") != message.channel.id or record.get("message_id") != message.id
        ):
            return
        if _private_wave_channel(cog, guild, message.channel.id, restoring=restored_view is not None) is None:
            return
        # Discord registers the edited view, so retain the restored view's guild check
        view = restored_view
        if view is None or record["status"] != view.wave_status or view.owner_id != record["moderator_id"]:
            view = WaveControlView(cog, record)
            if restored_view is not None:
                view.interaction_check = interaction_allowed
        await edit(embed=wave_embed(record), view=view, allowed_mentions=discord.AllowedMentions.none())
        cog._wave_render_state[guild.id, wave_id] = time.monotonic(), record["status"]

    try:
        await for_bot(cog.bot).run_scoped(priority, ("edit-message", message.channel.id), publish, message.edit)
    except discord.NotFound as error:
        if error.code != UNKNOWN_MESSAGE_CODE:
            raise
        await cog._joinwatch_waves.detach_message(guild, wave_id, message.channel.id, message.id)
        if restored_view is not None:
            restored_view.stop()


async def update_wave_message(cog, guild, record, *, restored_view=None):
    """Throttle routine progress updates while letting state changes through."""
    if not record.get("message_id"):
        return
    key = guild.id, record["id"]
    observed = time.monotonic()
    last_time, last_status = cog._wave_render_state.get(key, (0.0, ""))
    if restored_view is None and observed - last_time < WAVE_PROGRESS_INTERVAL_SECONDS and record["status"] == last_status:
        return
    channel = _private_wave_channel(cog, guild, record.get("channel_id"), restoring=restored_view is not None)
    if channel is None:
        return
    message = channel.get_partial_message(record["message_id"])
    await _edit_wave_message(cog, guild, record["id"], message, Priority.BACKGROUND, restored_view=restored_view)


def queue_wave_refresh(cog, guild_id, record, view=None):
    """Paused and completed waves have no further ticks to retry their controls."""
    if not record.get("message_id"):
        return
    if view is None:
        view = WaveControlView(cog, record)
        view.interaction_check = interaction_allowed
    task = asyncio.create_task(restore_wave_message(cog, guild_id, record, view))
    cog._joinwatch_wave_edits.add(task)
    task.add_done_callback(cog._joinwatch_wave_edits.discard)


async def restore_wave_message(cog, guild_id, record, view):
    """Retry the control edit without replaying wave recovery or member actions."""
    for attempt, delay in enumerate((0, *WAVE_RESTORE_RETRY_DELAYS)):
        if delay:
            await asyncio.sleep(delay)
        guild = next((g for g in approved_guilds(cog.bot) if g.id == guild_id), None)
        if guild is None:
            return
        try:
            await update_wave_message(cog, guild, record, restored_view=view)
            return
        except Exception as error:
            if attempt in (0, len(WAVE_RESTORE_RETRY_DELAYS)):
                cog._support.schedule_error(
                    guild_id=guild_id, source="Honeypot", action="Restore JoinWatch wave controls", error=error,
                )
