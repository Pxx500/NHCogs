from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import math
import re
import time
from collections.abc import Awaitable, Collection, Iterable
from contextlib import AsyncExitStack, nullcontext
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from datetime import time as datetime_time
from typing import TypeVar
from uuid import uuid4

import aiohttp
import discord
from redbot.core import commands
from redbot.core.data_manager import cog_data_path

from NHCogs.approved_guilds import approved_guilds, interaction_allowed
from NHCogs.command_reply import send_followup, send_private_reply, send_reply
from NHCogs.discord_admission import DeletionReason, Priority, for_bot
from NHCogs.discord_links import MESSAGE_LINK_PATTERN
from NHCogs.gateway_capabilities import (
    GatewayCapabilityUnavailable,
    complete_guild_members,
    describe_incomplete_member_cache,
    require,
)
from NHCogs.messages import message as discord_text
from NHCogs.messages import message_doc
from NHCogs.storage import close_sqlite_async, finish_worker

from ..command_overview import send_group_overview
from ..operational_errors import OperationalFailure, server_notice
from ..operational_support import NHMISC_CONFIG_IDENTIFIER, OperationalSupport
from ..ranked_donut_chart import OTHER_COLOR, SERIES_COLORS, render_ranked_donut_chart
from ..role_hierarchy import require_role_below_member
from . import reminders
from .achievement_definitions import (
    SOLO_GATER_DEFINITION,
    SOLO_GATER_KEY,
    STARGATE_COMPLETED_KEY,
)
from .achievement_store import (
    AchievementDefinition,
    AchievementKind,
    AchievementProfile,
    AchievementStore,
    GateProofConflict,
    HistoricalGateRestore,
    StargateProof,
    StargateProofAssignment,
)
from .achievement_sync import (
    ACHIEVEMENT_SYNC_CONFIRMATION,
    DiscordRoleSnapshot,
    build_discord_priority_plan,
    build_discord_role_backup,
    build_discord_role_snapshot,
)
from .activity_storage import (
    ActivityConsistencyReport,
    ActivityDatabaseStats,
    ActivityLocation,
    ActivityStore,
    ChannelTimelineDay,
    ChannelUserCount,
    DailyDominantLocation,
    DailySummary,
    EmojiCount,
    EmojiInfo,
    TimelineDay,
    TopChannel,
    UserChannelDistribution,
    UserStats,
)
from .bot_proxy_store import BotProxyStore
from .dm_menu import PRIVACY_COMMAND, PRIVACY_POLICY_URL, DMMenu
from .forum_autopin import ForumAutopinService, ForumChannelConverter, is_forum_channel
from .gate_increment_store import (
    AchievementDefinitionConflict,
    GateIncrementAchievementPlan,
    GateIncrementBusy,
    GateIncrementMemberPlan,
    GateIncrementSnapshot,
    GateIncrementStore,
    GateProgressConflict,
    MemberState,
    OperationState,
    RecoveryAction,
    SourceMessageKey,
    classify_member_recovery,
)
from .gate_roles import (
    GATE_TIER_ROLE_IDS,
    SINGLEPLAYER_GATE_COMPLETED_ROLE_ID,
    plan_gate_transition,
)
from .role_analytics_service import (
    FullMemberRequestCooldownError,
    MemberCacheUnavailableError,
    MemberIntentRequiredError,
    RoleAnalyticsService,
    SyncAlreadyRunningError,
)
from .role_analytics_store import (
    AnalyticsUnavailableError,
    RoleAnalyticsStore,
    SyncStatus,
)
from .role_export import (
    ExportMember,
    ExportTooLarge,
    build_csv_export,
    build_role_export,
)
from .role_expression import (
    RoleExpressionSyntaxError,
    compile_role_expression,
    parse_role_expression,
    render_role_expression,
    role_ids,
)
from .runtime_health import task_health_issue
from .sticky_roles import StickyRoleStore
from .voice_activity import VoiceChannelVisitTracker

log = logging.getLogger("red.NHMisc")

_InteractionResult = TypeVar("_InteractionResult")

DEFAULT_VCJUMPING_VISIT_COUNT = 3
DEFAULT_VCJUMPING_WINDOW_SECONDS = 30
ACHIEVEMENT_INTERACTION_DB_TIMEOUT_SECONDS = 15
MEMBER_EXPORT_TIMEOUT_SECONDS = 120
MEMBER_BATCH_SIZE = 512
ROLESYNC_PROGRESS_UPDATE_SECONDS = 5.0
DEFAULT_ACTIVITY_DETAIL_RETENTION_DAYS = 31
DEFAULT_ACTIVITY_HISTORY_RETENTION_DAYS = -1
RETENTION_CONFIRMATION = "I understand"


def _parse_sticky_db_decision(content: str) -> tuple[str, int | None, str]:
    command, separator, remainder = content.strip().partition(" ")
    if not separator:
        return command.lower(), None, ""

    role_id_text, _, argument = remainder.strip().partition(" ")
    try:
        role_id = int(role_id_text)
    except ValueError:
        role_id = None
    return command.lower(), role_id, argument.strip()

DEFAULT_CHATCHART_USER_COUNT = 10
CUSTOM_EMOJI_PATTERN = re.compile(r"<a?:[^:>]+:(\d+)>")
MAX_EMOJI_ICON_BYTES = 128 * 1024
DISCORD_MESSAGE_CONTENT_LIMIT = 2_000
MAX_CHATCHART_USER_COUNT = 20
CHATCHART_SERIES_COLORS = SERIES_COLORS
CHATCHART_OTHER_COLOR = OTHER_COLOR
DISCORD_SNOWFLAKE_MIN_DIGITS = 15
STARGATE_EMOJI_NAME = "stargate"
STARGATE_EMOJI_ID = 769315278953381928
MAX_GATE_INCREMENT_CANDIDATES = 25
MAX_ACHIEVEMENT_RECIPIENTS = 25
ROLE_ANALYTICS_STATUS_LABELS = {
    SyncStatus.DISABLED.value: discord_text("nhmisc_role_analytics.analytics_status_disabled"),
    SyncStatus.NEEDS_RECONCILIATION.value: discord_text("nhmisc_role_analytics.analytics_status_needs_reconciliation"),
    SyncStatus.SYNCING.value: discord_text("nhmisc_role_analytics.analytics_status_syncing"),
    SyncStatus.READY.value: discord_text("nhmisc_role_analytics.analytics_status_ready"),
    SyncStatus.RETRYING.value: discord_text("nhmisc_role_analytics.analytics_status_retrying"),
    SyncStatus.FAILED.value: discord_text("nhmisc_role_analytics.analytics_status_failed"),
}
TIER_DISTRIBUTION_ROLES = (
    (discord_text("nhmisc_role_analytics.tier_name_stone"), "stoneTier", 757571320945967205, 757645112267243541),
    (discord_text("nhmisc_role_analytics.tier_name_steam"), "steamTier", 757571510880829540, 757643319265460224),
    (discord_text("nhmisc_role_analytics.tier_name_lv"), "lvTier", 757571726790885378, 630848584539045926),
    (discord_text("nhmisc_role_analytics.tier_name_mv"), "mvTier", 757571761159012383, 631180331839389738),
    (discord_text("nhmisc_role_analytics.tier_name_hv"), "hvTier", 757571801961201714, 631180321727184896),
    (discord_text("nhmisc_role_analytics.tier_name_ev"), "evTier", 757571842209873991, 631180312906563594),
    (discord_text("nhmisc_role_analytics.tier_name_iv"), "ivTier", 757571883268046908, 631180295252738099),
    (discord_text("nhmisc_role_analytics.tier_name_luv"), "luvTier", 757571961114066994, 631180266982866986),
    (discord_text("nhmisc_role_analytics.tier_name_zpm"), "zpmTier", 757571992500305962, 631180246837624852),
    (discord_text("nhmisc_role_analytics.tier_name_uv"), "uvTier", 757572023269720078, 631180223928336414),
    (discord_text("nhmisc_role_analytics.tier_name_uhv"), "uhvTier", 757572062058643467, 631180193960296478),
    (discord_text("nhmisc_role_analytics.tier_name_uev"), "uevTier", 888133083931476009, 631180158262575174),
    (discord_text("nhmisc_role_analytics.tier_name_uiv"), "uivTier", 888133292547772467, 631180143385247754),
    (discord_text("nhmisc_role_analytics.tier_name_umv"), "umvTier", 888133377620852776, 631180120782012426),
    (discord_text("nhmisc_role_analytics.tier_name_uxv"), "uxvTier", 888133463461494864, 631180089782042625),
)


async def _cached_role_holders(
    members: tuple[discord.Member, ...], role_ids: tuple[int, ...]
) -> tuple[tuple[int, ...], ...]:
    holders_by_role: dict[int, set[int]] = {role_id: set() for role_id in role_ids}
    for index, member in enumerate(members, 1):
        for role in member.roles:
            if role.id in holders_by_role:
                holders_by_role[role.id].add(member.id)
        if index % MEMBER_BATCH_SIZE == 0:
            await asyncio.sleep(0)
    return tuple(
        tuple(sorted(holders_by_role[role_id])) for role_id in role_ids
    )


def _require_guild_role(
    guild,
    role_id: int,
    *,
    report_name: str,
    role_label: str,
):
    role = guild.get_role(role_id)
    if role is None:
        raise commands.UserFeedbackCheckFailure(
            discord_text(
                'nhmisc.is_misconfigured_role_was_not_found_in',
                report_name=report_name,
                role_label=role_label,
                role_id=role_id,
            )
        )
    return role


@dataclass(frozen=True, slots=True)
class GateIncrementCandidate:
    user_id: int
    display_name: str
    current_gate_role_ids: tuple[int, ...]
    current_tier: int | None
    target_role_id: int | None
    target_ordinal: int | None = None
    highest_ordinal: int = 0
    previous_state: MemberState | None = None


ACHIEVEMENT_RETRY_SECONDS = 60 * 60


@dataclass
class _AchievementReconciliation:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    retry_at: int = 0
    task: asyncio.Task | None = None
    message: discord.Message | None = None
    notice_text: str = ""


@dataclass(frozen=True, slots=True)
class ReconciliationSkip:
    user_id: int
    subject: str
    error: str


def _exception_label(error: BaseException) -> str:
    name = type(error).__name__
    detail = str(error).strip()
    if not detail or detail == name:
        return name
    return f"{name}: {detail}"


def _format_reconciliation_report(
    *,
    aborted: bool,
    corrected: int | None,
    skips: tuple[ReconciliationSkip, ...] | None,
    status_line: str,
) -> str:
    """Build a reconciliation notice, keeping skip lines inside Discord's limit."""
    skipped = discord_text('nhmisc_achievements.unknown') if skips is None else str(len(skips))
    corrected_text = discord_text('nhmisc_achievements.unknown') if corrected is None else str(corrected)
    lines = [
        discord_text('nhmisc_achievements.achievement_role_reconciliation', aborted=discord_text("nhmisc_achievements.reconciliation_failed") if aborted else discord_text("nhmisc_achievements.reconciliation_complete")),
        discord_text('nhmisc_achievements.members_corrected', corrected_text=corrected_text),
        discord_text('nhmisc_achievements.members_skipped', skipped=skipped),
    ]
    if skips:
        lines.append(discord_text('nhmisc_achievements.skipped'))
        for shown, skip in enumerate(skips):
            line = discord_text("nhmisc_achievements.reconciliation_skip_line", user_id=skip.user_id, subject=skip.subject, error=skip.error)
            used = sum(len(item) + 1 for item in lines)
            if shown >= 20 or used + len(line) > 1700:
                lines.append(discord_text('nhmisc_achievements.and_more', skips_count=len(skips) - shown))
                break
            lines.append(line)
    if status_line:
        lines.append(status_line)
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class GateProofCandidate:
    member: discord.Member
    missing_ordinals: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class GateProofBatchEntry:
    user_id: int | None
    ordinal: int
    source_guild_id: int
    source_channel_id: int
    source_message_id: int

    @property
    def jump_url(self) -> str:
        return (
            "https://discord.com/channels/"
            f"{self.source_guild_id}/{self.source_channel_id}/"
            f"{self.source_message_id}"
        )


_GATE_PROOF_BATCH_LINE = re.compile(
    r"([1-9]\d*) (https://discord\.com/channels/(\d+)/(\d+)/(\d+))"
    r"(?:[ \t]+(.*))?"
)
_GATE_PROOF_BATCH_TARGET = re.compile(r"(?:<@!?([1-9]\d*)>|([1-9]\d*))")


def _parse_gate_proof_targets(targets: str, *, line_number: int) -> tuple[int, ...]:
    user_ids = []
    position = 0
    while position < len(targets):
        while position < len(targets) and targets[position] in " \t":
            position += 1
        if position == len(targets):
            break
        match = _GATE_PROOF_BATCH_TARGET.match(targets, position)
        if match is None:
            raise ValueError(
                discord_text('nhmisc_achievements.gate_proof_batch_line_must_use_number', line_number=line_number)
            )
        user_ids.append(int(match.group(1) or match.group(2)))
        position = match.end()
    if not user_ids:
        raise ValueError(
            discord_text('nhmisc_achievements.gate_proof_batch_line_must_use_number', line_number=line_number)
        )
    return tuple(user_ids)


def _historical_recipients(targets: str, members: Collection[int], line: int) -> tuple[int, ...]:
    if not targets:
        if len(members) != 1:
            raise ValueError(discord_text('nhmisc_achievements.total_needs_member', line=line))
        return tuple(members)
    try:
        recipients = _parse_gate_proof_targets(targets, line_number=line)
    except ValueError as error:
        raise ValueError(discord_text('nhmisc_achievements.invalid_total_line', line=line)) from error
    if len(set(recipients)) != len(recipients):
        raise ValueError(discord_text('nhmisc_achievements.duplicate_total_member', line=line))
    if any(user_id not in members for user_id in recipients):
        raise ValueError(discord_text('nhmisc_achievements.invalid_total_member', line=line))
    return recipients


def _parse_historical_batch(
    content: str, guild_id: int, definitions: tuple[AchievementDefinition, ...],
) -> tuple[dict[int, list[StargateProof]], dict[int, dict[AchievementDefinition, int]]]:
    lines = [(number, line) for number, line in enumerate(content.splitlines(), start=1) if line.strip()]
    gate_count = 0
    for _, line in lines:
        if not _GATE_PROOF_BATCH_LINE.fullmatch(line):
            break
        gate_count += 1
    entries = _parse_gate_proof_lines(lines[:gate_count], expected_guild_id=guild_id)
    if not entries or any(entry.user_id is None for entry in entries):
        raise ValueError(discord_text('nhmisc_achievements.use_one_line_per_gate_gate_number'))
    grouped = {}
    for entry in entries:
        grouped.setdefault(entry.user_id, []).append(
            StargateProof(entry.ordinal, entry.source_channel_id, entry.source_message_id)
        )

    grantable = {
        definition.key: definition
        for definition in definitions
        if definition.kind is AchievementKind.BOOLEAN and definition.grantable
    }
    totals = {}
    for number, line in lines[gate_count:]:
        tokens = line.split()
        awards = []
        for token in tokens:
            if token not in grantable:
                break
            awards.append(grantable[token])
        if not awards:
            raise ValueError(discord_text('nhmisc_achievements.invalid_total_line', line=number))
        targets = " ".join(tokens[len(awards):])
        for user_id in _historical_recipients(targets, grouped.keys(), number):
            selected = totals.setdefault(user_id, {})
            for definition in awards:
                selected[definition] = selected.get(definition, 0) + 1
    return grouped, totals


def _historical_total_lines(user_id: int, plan: HistoricalGateRestore) -> list[str]:
    return [
        discord_text(
            'nhmisc_achievements.historical_total_kept' if total.requested < total.before
            else 'nhmisc_achievements.historical_total',
            user_id=user_id, name=total.definition.display_name, before=total.before, after=total.after,
        )
        for total in plan.totals
    ]


def _parse_gate_proof_batch(
    content: str,
    *,
    expected_guild_id: int,
) -> tuple[GateProofBatchEntry, ...] | None:
    lines = content.splitlines()
    if not lines or re.match(r"\d+ ", lines[0]) is None:
        return None
    return _parse_gate_proof_lines(enumerate(lines, start=1), expected_guild_id=expected_guild_id)


def _parse_gate_proof_lines(
    lines: Iterable[tuple[int, str]], *, expected_guild_id: int,
) -> tuple[GateProofBatchEntry, ...]:
    entries = []
    assignments: set[tuple[int | None, int]] = set()
    for line_number, line in lines:
        match = _GATE_PROOF_BATCH_LINE.fullmatch(line)
        if match is None:
            raise ValueError(
                discord_text('nhmisc_achievements.gate_proof_batch_line_must_use_number', line_number=line_number)
            )
        ordinal = int(match.group(1))
        source_guild_id = int(match.group(3))
        if source_guild_id != expected_guild_id:
            raise ValueError(discord_text('nhmisc_achievements.gate_proof_links_must_point_to_the'))
        target_text = match.group(6)
        user_ids: tuple[int | None, ...] = (
            _parse_gate_proof_targets(target_text, line_number=line_number)
            if target_text is not None
            else (None,)
        )
        for user_id in user_ids:
            assignment = (user_id, ordinal)
            if assignment in assignments:
                target = discord_text('nhmisc_achievements.text', user_id=user_id) if user_id is not None else discord_text('nhmisc_achievements.the_author')
                raise ValueError(
                    discord_text('nhmisc_achievements.gate_appears_more_than_once_for', ordinal=ordinal, target=target)
                )
            assignments.add(assignment)
            entries.append(
                GateProofBatchEntry(
                    user_id=user_id,
                    ordinal=ordinal,
                    source_guild_id=source_guild_id,
                    source_channel_id=int(match.group(4)),
                    source_message_id=int(match.group(5)),
                )
            )
    return tuple(entries)


def _gate_increment_candidate_ids(source_message) -> tuple[int, ...]:
    ordered_user_ids = []
    if source_message.webhook_id is None:
        ordered_user_ids.append(source_message.author.id)
    ordered_user_ids.extend(source_message.raw_mentions)
    return tuple(dict.fromkeys(ordered_user_ids))


def _build_gate_increment_candidates(
    source_message,
) -> tuple[GateIncrementCandidate, ...]:
    guild = source_message.guild

    candidates = []
    for user_id in _gate_increment_candidate_ids(source_message):
        member = guild.get_member(user_id)
        if member is None or member.bot:
            continue
        candidates.append(_build_gate_increment_candidate(member))
    return tuple(candidates)


def _build_achievement_candidates(source_message) -> tuple:
    guild = source_message.guild
    candidates = []
    for user_id in _gate_increment_candidate_ids(source_message):
        member = guild.get_member(user_id)
        if member is None or member.bot:
            continue
        candidates.append(member)
    return tuple(candidates)


def _build_gate_proof_candidates(
    source_message,
    missing_by_user: dict[int, tuple[int, ...]],
) -> tuple[GateProofCandidate, ...]:
    return tuple(
        GateProofCandidate(member, missing_by_user.get(member.id, ()))
        for member in _build_achievement_candidates(source_message)
    )


def _build_gate_increment_candidate(member) -> GateIncrementCandidate:
    member_role_ids = tuple(role.id for role in member.roles)
    transition = plan_gate_transition(member_role_ids)
    target_role_id = (
        GATE_TIER_ROLE_IDS[transition.target_tier - 1]
        if transition.target_tier is not None
        else None
    )
    return GateIncrementCandidate(
        user_id=member.id,
        display_name=member.display_name,
        current_gate_role_ids=transition.current_role_ids,
        current_tier=transition.current_tier,
        target_role_id=target_role_id,
        target_ordinal=(transition.current_tier or 0) + 1,
        highest_ordinal=transition.current_tier or 0,
    )


def _build_gate_increment_member_plans(
    candidates: tuple[GateIncrementCandidate, ...],
    *,
    grant_solo: bool,
) -> tuple[GateIncrementMemberPlan, ...]:
    plans = []
    for candidate in candidates:
        target_role_id = candidate.target_role_id
        if target_role_id is None:
            raise RuntimeError("Selected Gate increment candidate has no target role")
        plans.append(
            GateIncrementMemberPlan(
                candidate.user_id,
                candidate.current_gate_role_ids,
                target_role_id,
                target_ordinal=candidate.target_ordinal,
                grant_solo=grant_solo,
            )
        )
    return tuple(plans)


def _gate_increment_custom_achievement_definitions(
    definitions,
) -> tuple[AchievementDefinition, ...]:
    eligible = tuple(
        definition
        for definition in definitions
        if definition.grantable
        and definition.key not in {STARGATE_COMPLETED_KEY, SOLO_GATER_KEY}
    )
    if len(eligible) > 25:
        raise commands.UserFeedbackCheckFailure(
            discord_text('nhmisc_achievements.gate_increment_supports_at_most_25_custom')
        )
    return eligible


def _gate_increment_custom_award_labels(
    snapshot: GateIncrementSnapshot,
    member,
) -> tuple[str, ...]:
    definitions_by_key = {
        achievement.key: achievement
        for achievement in snapshot.custom_achievements
    }
    labels = []
    for key in member.custom_achievement_keys:
        achievement = definitions_by_key.get(key)
        if achievement is None:
            continue
        labels.append(
            f"<@&{achievement.role_id}>"
            if achievement.role_id is not None
            else achievement.display_name
        )
    return tuple(labels)


def _validate_gate_increment_output_limits(
    source_message,
    moderator_id: int,
    plans: tuple[GateIncrementMemberPlan, ...],
    achievements: tuple[GateIncrementAchievementPlan, ...],
    *,
    snapshot: GateIncrementSnapshot | None = None,
) -> None:
    public_lines = []
    log_lines = []
    if snapshot is not None:
        for member in snapshot.members:
            if member.state is not MemberState.COMPLETED or member.user_id is None:
                continue
            awards = [f"<@&{member.target_role_id}>"]
            log_awards = []
            if member.solo_awarded:
                awards.append(f"<@&{SINGLEPLAYER_GATE_COMPLETED_ROLE_ID}>")
                log_awards.append(discord_text('nhmisc_achievements.solo_gater'))
            labels = _gate_increment_custom_award_labels(snapshot, member)
            awards.extend(labels)
            log_awards.extend(labels)
            public_lines.append(f"<@{member.user_id}> " + " ".join(awards))
            if not member.moderation_logged:
                gate_number = GATE_TIER_ROLE_IDS.index(member.target_role_id) + 1
                log_line = discord_text('nhmisc_achievements.gate', user_id=member.user_id, gate_number=gate_number)
                if log_awards:
                    log_line += " + " + " + ".join(log_awards)
                log_lines.append(log_line)
    for plan in plans:
        achievement_labels = tuple(
            f"<@&{achievement.role_id}>"
            if achievement.role_id is not None
            else achievement.display_name
            for achievement in achievements
        )
        awards = [f"<@&{plan.target_role_id}>"]
        log_awards = []
        if plan.grant_solo:
            awards.append(f"<@&{SINGLEPLAYER_GATE_COMPLETED_ROLE_ID}>")
            log_awards.append(discord_text('nhmisc_achievements.solo_gater'))
        awards.extend(achievement_labels)
        log_awards.extend(achievement_labels)
        public_lines.append(f"<@{plan.user_id}> " + " ".join(awards))
        gate_number = GATE_TIER_ROLE_IDS.index(plan.target_role_id) + 1
        log_line = discord_text('nhmisc_achievements.gate', user_id=plan.user_id, gate_number=gate_number)
        if log_awards:
            log_line += " + " + " + ".join(log_awards)
        log_lines.append(log_line)
    public_content = discord_text('nhmisc_achievements.congratulations') + "\n".join(public_lines)
    source_url = (
        "https://discord.com/channels/"
        f"{source_message.guild.id}/{source_message.channel.id}/{source_message.id}"
    )
    log_content = (
        discord_text(
            'nhmisc_achievements.gate_incremented_moderator_members_source',
            moderator_id=moderator_id,
            log_lines=', '.join(log_lines),
            source_url=source_url,
        )
    )
    if max(len(public_content), len(log_content)) > DISCORD_MESSAGE_CONTENT_LIMIT:
        raise commands.UserFeedbackCheckFailure(
            discord_text('nhmisc_achievements.the_combined_gate_increment_is_too_large')
        )


def _validate_gate_increment_configuration(guild) -> tuple:
    bot_member = guild.me
    permissions = getattr(bot_member, "guild_permissions", None)
    if bot_member is None or not permissions or not permissions.manage_roles:
        raise commands.UserFeedbackCheckFailure(discord_text('nhmisc_achievements.i_need_manage_roles_permission'))

    roles = []
    for role_id in GATE_TIER_ROLE_IDS:
        role = guild.get_role(role_id)
        if (
            role is None
            or role.managed
            or role.position >= bot_member.top_role.position
        ):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.gate_roles_are_configured_incorrectly')
            )
        roles.append(role)
    return tuple(roles)


def _plan_gate_revoke_roles(guild, member, current_count: int) -> tuple:
    if not 1 <= current_count <= len(GATE_TIER_ROLE_IDS):
        raise commands.UserFeedbackCheckFailure(discord_text('nhmisc_achievements.stored_gate_progress_is_invalid'))
    tiers = _validate_gate_increment_configuration(guild)
    current_role_ids = tuple(role.id for role in member.roles)
    current_gate_role_ids = {
        role_id for role_id in current_role_ids if role_id in GATE_TIER_ROLE_IDS
    }
    if current_gate_role_ids != {GATE_TIER_ROLE_IDS[current_count - 1]}:
        raise commands.UserFeedbackCheckFailure(
            discord_text('nhmisc_achievements.this_user_s_gate_role_is_out')
        )
    original = tiers[current_count - 1]
    replacement = tiers[current_count - 2] if current_count > 1 else None
    return original, replacement


class NHMisc(commands.Cog):
    __doc__ = discord_text('nhmisc.help.NHMisc')

    CONFIG_IDENTIFIER = NHMISC_CONFIG_IDENTIFIER
    QUIESCENT_UNLOAD_VERSION = 1
    RUNTIME_HEALTH_VERSION = 1

    def __init__(self, bot, support):
        super().__init__()
        self.bot = bot
        self._support: OperationalSupport = support
        self.config = support.log_config
        self.config.register_guild(
            bot_proxy_channel=None,
            bot_proxy_delete_closed_sessions=False,
            bot_proxy_enabled=True,
            vcjumping_visit_count=DEFAULT_VCJUMPING_VISIT_COUNT,
            vcjumping_window_seconds=DEFAULT_VCJUMPING_WINDOW_SECONDS,
            activity_channel=None,
            activity_detail_retention_days=DEFAULT_ACTIVITY_DETAIL_RETENTION_DAYS,
            activity_history_retention_days=DEFAULT_ACTIVITY_HISTORY_RETENTION_DAYS,
            sticky_debug_logging_enabled=False,
            forum_autopin_channel_ids=[],
        )
        self._operational_errors = support.operational_errors
        self._reminders = reminders.ReminderQueue(cog_data_path(self) / "reminders.sqlite")
        self._reminder_task: asyncio.Task | None = None
        self._bot_proxy_store = BotProxyStore(cog_data_path(self) / "bot_proxy.sqlite")
        self._bot_proxy = None
        self._voice_visits = VoiceChannelVisitTracker()
        self._audit_log_tasks: set[asyncio.Task] = set()
        self._forum_autopin = ForumAutopinService(
            self.config, bot=self.bot, alert_sender=self._send_forum_autopin_alert, logger=log
        )
        self._activity_store = ActivityStore(cog_data_path(self) / "activity.sqlite")
        self._init_activity_coordination()
        self._sticky_roles = StickyRoleStore(cog_data_path(self) / "sticky_roles.sqlite")
        self._role_analytics_store = RoleAnalyticsStore(
            cog_data_path(self) / "role_analytics.sqlite"
        )
        self._role_analytics = RoleAnalyticsService(
            self.bot,
            self._role_analytics_store,
            logger=log,
            chunk_failure_notifier=self._notify_role_analytics_chunk_failure,
        )
        achievements_path = cog_data_path(self) / "achievements.sqlite"
        self._achievement_store = AchievementStore(achievements_path)
        self._achievement_syncing_guilds: set[int] = set()
        self._activity_task: asyncio.Task | None = None
        self._role_analytics_startup_task: asyncio.Task | None = None
        self._role_analytics_daily_task: asyncio.Task | None = None
        self._achievement_reconciliations: dict[int, _AchievementReconciliation] = {}
        self._achievement_reconciliation_runs: set[asyncio.Task] = set()
        self._achievement_reconciliation_closing = False
        self._gate_increment_store = GateIncrementStore(
            achievements_path
        )
        self._gate_increment_recovery_task: asyncio.Task | None = None
        self._gate_revoke_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self._authorized_gate_role_edits: dict[
            tuple[int, int], frozenset[int]
        ] = {}
        self._init_gate_commands()

    def _init_gate_commands(self) -> None:
        self._gate_revoke_slash_command = discord.app_commands.Command(
            name="gaterevoke",
            description=discord_text('nhmisc_achievements.revoke_one_of_a_member_s_gates'),
            callback=self._gate_revoke_slash,
        )
        self._gate_revoke_slash_command.default_permissions = discord.Permissions(
            manage_messages=True
        )
        self._gate_revoke_slash_command.guild_only = True
        self._gate_revoke_user_context_menu = discord.app_commands.ContextMenu(
            name="Revoke Gate",
            callback=self._gate_revoke_user_context_action,
        )
        self._gate_revoke_user_context_menu.default_permissions = (
            discord.Permissions(manage_messages=True)
        )
        self._gate_revoke_user_context_menu.guild_only = True
        self._achievements_slash_command = discord.app_commands.Command(
            name="achievements",
            description=discord_text('nhmisc_achievements.show_a_member_s_achievements'),
            callback=self._achievements_slash,
        )
        self._achievements_slash_command.guild_only = True
        self._achievements_user_context_menu = discord.app_commands.ContextMenu(
            name="View achievements",
            callback=self._achievements_user_context_action,
        )
        self._achievements_user_context_menu.guild_only = True
        self._achievements_message_context_menu = discord.app_commands.ContextMenu(
            name="Achievements",
            callback=self._achievements_message_context_action,
        )
        self._achievements_message_context_menu.default_permissions = discord.Permissions(manage_messages=True)
        self._achievements_message_context_menu.guild_only = True
        for command in (
            self._gate_revoke_slash_command,
            self._gate_revoke_user_context_menu,
            self._achievements_slash_command,
            self._achievements_user_context_menu,
            self._achievements_message_context_menu,
        ):
            command.add_check(interaction_allowed)
        self._achievement_commands_registered = False

    def _init_activity_coordination(self) -> None:
        self._activity_checked_day: dict[int, date] = {}
        self._activity_guild_locks: dict[int, asyncio.Lock] = {}

    async def cog_load(self) -> None:
        self._store_cleanup = AsyncExitStack()
        for buffered, interval in ((self._activity_store, 1.5), (self._role_analytics_store, 1.0)):
            buffered.open(flush_interval=interval)
            self._store_cleanup.push_async_callback(buffered.close)
            await buffered.initialize()
        for store in (
            self._sticky_roles,
            self._achievement_store,
            self._gate_increment_store,
            self._bot_proxy_store,
            self._reminders,
        ):
            store.open()
            self._store_cleanup.push_async_callback(close_sqlite_async, store.close)
            await store.initialize()
        await self._recover_bot_proxy_sessions()
        self._register_achievement_commands()
        self._reminder_task = asyncio.create_task(self._reminders.run(self), name="nhmisc-reminders")
        self._activity_task = asyncio.create_task(self._activity_midnight_loop())
        self._role_analytics_startup_task = asyncio.create_task(
            self._role_analytics_startup_reconcile()
        )
        self._role_analytics_daily_task = asyncio.create_task(
            self._role_analytics_daily_loop()
        )
        self._gate_increment_recovery_task = asyncio.create_task(
            self._recover_interrupted_gate_increments()
        )

    async def report_operational_error(
        self,
        *,
        guild_id: int,
        source: str,
        action: str,
        error: BaseException,
        channel_id: int | None = None,
        thread_id: int | None = None,
        message_id: int | None = None,
    ) -> OperationalFailure | None:
        return await self._support.report_operational_error(
            guild_id=guild_id,
            source=source,
            action=action,
            error=error,
            channel_id=channel_id,
            thread_id=thread_id,
            message_id=message_id,
        )

    async def cog_command_error(
        self,
        ctx: commands.Context,
        error: commands.CommandError,
    ) -> None:
        await self._support.handle_command_error(ctx, error, source="NHMisc")

    async def _report_operational_error_for_guilds(self, action: str, error: BaseException) -> None:
        """Keep each server's failure history and publish only one shared alert."""
        publish = True
        for guild in approved_guilds(self.bot):
            failure = await self._support.report_operational_error(
                guild_id=guild.id, source="NHMisc", action=action, error=error, publish=publish, bot_wide=True,
            )
            if failure is not None:
                publish = False

    def _ensure_bot_proxy(self):
        if self._bot_proxy is None:
            from .bot_proxy_avatar import AvatarLoader
            from .bot_proxy_manager import BotProxyWorkflowManager

            self._bot_proxy = BotProxyWorkflowManager(
                bot=self.bot,
                config=self.config,
                store=self._bot_proxy_store,
                moderation_log=self._support.send_moderation_log,
                error_reporter=self.report_operational_error,
                avatar_loader=AvatarLoader(),
            )
        return self._bot_proxy

    async def _recover_bot_proxy_sessions(self) -> None:
        for record in await self._bot_proxy_store.list_active_sessions():
            try:
                thread = self.bot.get_channel(record.thread_id)
                if thread is None:
                    thread = await for_bot(self.bot).run(Priority.BACKGROUND, self.bot.fetch_channel, record.thread_id)
                delete_closed = await self.config.guild_from_id(
                    record.guild_id
                ).bot_proxy_delete_closed_sessions()
                if delete_closed:
                    await self._delete_recovered_bot_proxy_session(record, thread)
                else:
                    await self._archive_recovered_bot_proxy_session(record, thread)
            except Exception as error:
                await self.report_operational_error(
                    guild_id=record.guild_id,
                    source="NHMisc",
                    action="recover Bot Proxy session",
                    error=error,
                    channel_id=record.launcher_channel_id,
                    thread_id=record.thread_id,
                    message_id=record.dashboard_message_id,
                )
            else:
                await self._bot_proxy_store.remove_active_session(record.session_id)

    async def _archive_recovered_bot_proxy_session(self, record, thread) -> None:
        try:
            dashboard = await for_bot(self.bot).run(Priority.BACKGROUND, thread.fetch_message, record.dashboard_message_id)
            await for_bot(self.bot).run(Priority.BACKGROUND, dashboard.edit,
                content=discord_text('nhmisc_bot_proxy.bot_proxy_session_interrupted'),
                view=None,
            )
        finally:
            await for_bot(self.bot).run(Priority.BACKGROUND, thread.edit, archived=True, locked=True)

    async def _delete_recovered_bot_proxy_session(self, record, thread) -> None:
        failure: Exception | None = None
        try:
            await for_bot(self.bot).run(Priority.BACKGROUND, thread.delete)
        except discord.NotFound:
            pass
        except Exception as error:  # noqa: BLE001
            failure = error

        try:
            channel = self.bot.get_channel(record.launcher_channel_id)
            if channel is None:
                channel = await for_bot(self.bot).run(Priority.BACKGROUND, self.bot.fetch_channel, record.launcher_channel_id)
            launcher = await for_bot(self.bot).run(Priority.BACKGROUND, channel.fetch_message, record.launcher_message_id)
            await for_bot(self.bot).delete_message(Priority.BACKGROUND, launcher, reason=DeletionReason.TEMPORARY)
        except discord.NotFound:
            pass
        except Exception as error:  # noqa: BLE001
            if failure is None:
                failure = error
        if failure is not None:
            raise failure

    def runtime_health_issues(self) -> tuple[str, ...]:
        required_tasks = (
            (self._reminder_task, discord_text("nhmisc.reminder_task")),
            (self._activity_task, discord_text('nhmisc.activity_midnight_task')),
            (self._role_analytics_daily_task, discord_text('nhmisc.role_analytics_daily_task')),
        )
        return tuple(
            issue
            for task, label in required_tasks
            if (issue := task_health_issue(task, label)) is not None
        )

    async def cog_unload(self) -> None:
        try:
            await self._stop_workers()
        finally:
            if cleanup := getattr(self, "_store_cleanup", None):
                await cleanup.aclose()

    async def _stop_workers(self) -> None:
        menu = getattr(self, "_dm_menu", None)
        if menu is not None:
            await menu.stop()
        self._achievement_reconciliation_closing = True
        tasks = {
            task
            for task in (
                *self._audit_log_tasks,
                *self._achievement_reconciliation_runs,
                self._reminder_task,
                self._activity_task,
                self._role_analytics_startup_task,
                self._role_analytics_daily_task,
                self._gate_increment_recovery_task,
                *(state.task for state in self._achievement_reconciliations.values()),
            )
            if task is not None
        }
        self._unregister_achievement_commands()
        for task in tasks:
            task.cancel()
        analytics_shutdown = asyncio.create_task(self._role_analytics.shutdown())
        bot_proxy = getattr(self, "_bot_proxy", None)
        bot_proxy_shutdown = (
            asyncio.create_task(bot_proxy.shutdown()) if bot_proxy is not None else None
        )
        try:
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            for guild_id, state in tuple(self._achievement_reconciliations.items()):
                guild = self.bot.get_guild(guild_id)
                if guild is not None and state.task is not None and state.message is not None:
                    content = state.notice_text.rsplit("\n", 1)[0] + discord_text('nhmisc.retry_cancelled')
                    await self._publish_achievement_reconciliation(guild, state, content)
            self._achievement_reconciliations.clear()
            await analytics_shutdown
            if bot_proxy_shutdown is not None:
                await bot_proxy_shutdown
        finally:
            self._audit_log_tasks.clear()
            self._reminder_task = None
            self._activity_task = None
            self._role_analytics_startup_task = None
            self._role_analytics_daily_task = None
            self._gate_increment_recovery_task = None

    def _register_achievement_commands(self) -> None:
        for command in (
            self._gate_revoke_slash_command,
            self._gate_revoke_user_context_menu,
            self._achievements_slash_command,
            self._achievements_user_context_menu,
            self._achievements_message_context_menu,
        ):
            self.bot.tree.add_command(command, override=True)
        self._achievement_commands_registered = True

    def _unregister_achievement_commands(self) -> None:
        if not self._achievement_commands_registered:
            return
        self.bot.tree.remove_command(
            self._gate_revoke_slash_command.name,
            type=discord.AppCommandType.chat_input,
        )
        self.bot.tree.remove_command(
            self._gate_revoke_user_context_menu.name,
            type=discord.AppCommandType.user,
        )
        self.bot.tree.remove_command(
            self._achievements_slash_command.name,
            type=discord.AppCommandType.chat_input,
        )
        self.bot.tree.remove_command(
            self._achievements_user_context_menu.name,
            type=discord.AppCommandType.user,
        )
        self.bot.tree.remove_command(
            self._achievements_message_context_menu.name,
            type=discord.AppCommandType.message,
        )
        self._achievement_commands_registered = False

    async def configured_sticky_role_ids(self, guild_id: int) -> frozenset[int]:
        return frozenset(await self._sticky_roles.get_sticky_roles(guild_id))

    async def release_sticky_role(self, guild_id: int, role_id: int) -> bool:
        """Transfer configuration to NHModeration while retaining member snapshots."""
        moved = await self._sticky_roles.unconfigure_sticky_role(guild_id, role_id)
        if moved:
            log.info("Moved sticky role %s in guild %s from NHMisc to NHModeration", role_id, guild_id)
        return moved

    async def _moderation_sticky_roles(self, guild: discord.Guild, *, for_restore: bool = False) -> set[int]:
        moderation = self.bot.get_cog("NHModeration")
        if moderation is None or await self.bot.cog_disabled_in_guild(moderation, guild):
            return set()
        return await moderation.sticky_role_ids(guild, for_restore=for_restore)

    async def _manual_sticky_roles(self, guild: discord.Guild) -> set[int]:
        configured = await self._sticky_roles.get_sticky_roles(guild.id)
        return configured - await self._moderation_sticky_roles(guild)

    @staticmethod
    async def _resolve_guild_members(
        guild: discord.Guild,
        *,
        timeout_message: str = discord_text('nhmisc.fetching_the_member_list_timed_out_try'),
    ) -> tuple[tuple[discord.Member, ...] | None, str | None]:
        chunked_members = None
        if (
            not getattr(guild, "unavailable", False)
            and not bool(guild.chunked)
            and callable(getattr(guild, "chunk", None))
        ):
            try:
                chunked_members = await asyncio.wait_for(
                    guild.chunk(cache=True),
                    timeout=MEMBER_EXPORT_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError as error:
                raise commands.UserFeedbackCheckFailure(timeout_message) from error
        members = complete_guild_members(guild, chunked_members)
        if members is None:
            return None, describe_incomplete_member_cache(guild, chunked_members)
        return members, None

    async def _achievement_discord_snapshot(
        self, guild: discord.Guild
    ) -> DiscordRoleSnapshot | None:
        require(self.bot, "members")
        members, member_issue = await self._resolve_guild_members(guild)
        reported_member_count = guild.member_count
        if members is None or reported_member_count is None:
            detail = member_issue or describe_incomplete_member_cache(guild)
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.discord_member_cache_is_incomplete_run_p', detail=detail)
            )
        cached_member_count = len(members)

        guild_id = guild.id
        state = await self._role_analytics_store.get_state(guild_id)
        if state.status is not SyncStatus.READY or state.last_completed_at is None:
            return None
        cached_non_bot_members = tuple(member for member in members if not member.bot)
        try:
            analytics_member_count = await self._role_analytics_store.count_matching(
                guild_id,
                "1 = 1",
                (),
            )
        except AnalyticsUnavailableError:
            return None
        if analytics_member_count != len(cached_non_bot_members):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.role_analytics_member_count_does_not_match')
            )
        if await self._achievement_store.is_bootstrapped(guild_id):
            definitions = await self._achievement_store.list_definitions(guild_id)
        else:
            definitions = (SOLO_GATER_DEFINITION,)
        bound_definitions = tuple(
            definition for definition in definitions if definition.role_id is not None
        )
        role_ids = (
            *GATE_TIER_ROLE_IDS,
            *(definition.role_id for definition in bound_definitions),
        )
        if any(guild.get_role(role_id) is None for role_id in role_ids):
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc_achievements.achievement_roles_are_configured_incorrectly'))
        users_by_role = await self._role_analytics_users_with_roles(
            guild_id,
            role_ids,
        )
        if users_by_role is None:
            return None
        cached_users_by_role = await _cached_role_holders(cached_non_bot_members, role_ids)
        if users_by_role != cached_users_by_role:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.role_analytics_role_holders_do_not_match')
            )
        gate_role_count = len(GATE_TIER_ROLE_IDS)
        return await asyncio.to_thread(
            build_discord_role_snapshot,
            snapshot_at=state.last_completed_at,
            users_by_gate_role=users_by_role[:gate_role_count],
            boolean_users={
                definition.key: holders
                for definition, holders in zip(
                    bound_definitions,
                    users_by_role[gate_role_count:],
                    strict=True,
                )
            },
            role_holders=dict(zip(role_ids, cached_users_by_role, strict=True)),
            cached_member_count=cached_member_count,
            reported_member_count=reported_member_count,
        )

    async def _role_analytics_users_with_roles(
        self,
        guild_id: int,
        role_ids_to_query: tuple[int, ...],
    ) -> tuple[tuple[int, ...], ...] | None:
        predicate_sql = """
            EXISTS (
                SELECT 1
                FROM role_analytics_memberships AS membership
                WHERE membership.guild_id = member.guild_id
                    AND membership.generation = member.generation
                    AND membership.user_id = member.user_id
                    AND membership.role_id = ?
            )
        """
        try:
            users_by_role = []
            for role_id in role_ids_to_query:
                users_by_role.append(
                    await self._role_analytics_store.matching_user_ids(
                        guild_id,
                        predicate_sql,
                        (role_id,),
                    )
                )
        except AnalyticsUnavailableError:
            return None
        return tuple(users_by_role)

    async def _reconcile_achievement_roles_for_guild(
        self, guild: discord.Guild, *, retry: bool = False,
    ) -> None:
        if self._achievement_reconciliation_closing or self.bot.get_guild(guild.id) is not guild:
            return
        task = asyncio.current_task()
        self._achievement_reconciliation_runs.add(task)
        try:
            await self._run_achievement_reconciliation(guild, retry=retry)
        finally:
            self._achievement_reconciliation_runs.discard(task)

    async def _attempt_achievement_reconciliation(
        self, guild: discord.Guild,
    ) -> tuple[int | None, tuple[ReconciliationSkip, ...] | None, bool]:
        """Return corrections, skips and whether to wait for member data."""
        try:
            corrected, skips = await self._reconcile_achievement_roles_once(guild)
        except (GatewayCapabilityUnavailable, AnalyticsUnavailableError):
            return None, None, True
        except Exception as error:
            log.exception("Achievement role reconciliation failed for guild %s", guild.id)
            if self.bot.get_guild(guild.id) is guild:
                await self._support.report_operational_error(
                    guild_id=guild.id, source="NHMisc",
                    action="reconcile achievement roles", error=error,
                )
            return None, None, False
        return corrected, skips, False

    async def _run_achievement_reconciliation(self, guild, *, retry: bool) -> None:
        state = self._achievement_reconciliations.setdefault(guild.id, _AchievementReconciliation())
        async with state.lock:
            if self.bot.get_guild(guild.id) is not guild:
                return
            corrected, skips, capability_wait = await self._attempt_achievement_reconciliation(guild)
            if self.bot.get_guild(guild.id) is not guild:
                return
            aborted = corrected is None
            unsuccessful = aborted or bool(skips)
            pending = state.task is not None
            if unsuccessful and not retry and not pending:
                state.retry_at = int(time.time()) + (30 if capability_wait else ACHIEVEMENT_RETRY_SECONDS)
                state.task = asyncio.create_task(self._retry_achievement_roles(guild.id, state))
            if retry or (pending and not unsuccessful):
                status_line = discord_text('nhmisc_achievements.retry_failed') if unsuccessful else discord_text('nhmisc_achievements.retry_completed')
            elif unsuccessful:
                status_line = discord_text('nhmisc_achievements.retrying_t_r', retry_at=state.retry_at)
            else:
                status_line = ""
            content = _format_reconciliation_report(
                aborted=aborted,
                corrected=corrected,
                skips=skips,
                status_line=status_line,
            )
            if capability_wait:
                content = (
                    discord_text('nhmisc_achievements.achievement_role_reconciliation_paused_member_data_is')
                )
            # A crash already pings through the operational error report.
            # Skip-only retries ping with a new message; edits never ping.
            ping = bool(retry and unsuccessful and not aborted)
            if corrected or unsuccessful or pending or retry:
                await self._publish_achievement_reconciliation(
                    guild, state, content, ping=ping
                )
            if retry and capability_wait:
                state.retry_at = int(time.time()) + 30
            elif retry or not unsuccessful:
                if state.task is not None and state.task is not asyncio.current_task():
                    state.task.cancel()
                state.task = None
                state.message = None
                state.notice_text = ""
                state.retry_at = 0

    async def _retry_achievement_roles(self, guild_id, state) -> None:
        while not self._achievement_reconciliation_closing:
            await asyncio.sleep(max(0, state.retry_at - time.time()))
            if self._achievement_reconciliations.get(guild_id) is not state:
                return
            guild = self.bot.get_guild(guild_id)
            if guild is None:
                self._achievement_reconciliations.pop(guild_id)
                return
            await self._reconcile_achievement_roles_for_guild(guild, retry=True)
            if state.task is not asyncio.current_task():
                return

    async def _publish_achievement_reconciliation(
        self, guild, state, content, *, ping: bool = False
    ) -> None:
        if self._achievement_reconciliations.get(guild.id) is not state:
            return
        state.notice_text = content
        try:
            if ping or state.message is None:
                message = await self._send_error_notice(
                    guild,
                    content,
                    ping=ping,
                    failure_action="publish achievement reconciliation retry",
                )
                if ping and state.message is not None:
                    await self._quietly_finalize_reconciliation_message(guild, state, content)
                if not ping:
                    state.message = message
                return
            state.message = await self._edit_reconciliation_notice(
                guild, state, content, Priority.REPLY
            )
        except Exception as error:
            await self._support.report_operational_error(
                guild_id=guild.id, source="NHMisc",
                action="update achievement reconciliation log", error=error,
            )

    async def _edit_reconciliation_notice(self, guild, state, content, priority):
        message = state.message

        async def publish(edit):
            current = await self._support.private_error_channel()
            if (
                current is None
                or current.id != message.channel.id
                or self.bot.get_guild(guild.id) is not guild
                or self._achievement_reconciliations.get(guild.id) is not state
            ):
                return None
            return await edit(content=server_notice(guild, content), allowed_mentions=discord.AllowedMentions.none())

        return await for_bot(self.bot).run_scoped(
            priority, ("edit-message", message.channel.id), publish, message.edit
        )

    async def _quietly_finalize_reconciliation_message(self, guild, state, content) -> None:
        """Leave the earlier retry notice in its final state without a ping."""
        try:
            await self._edit_reconciliation_notice(guild, state, content, Priority.BACKGROUND)
        except Exception:
            log.exception(
                "Could not update the earlier achievement reconciliation notice for guild %s",
                guild.id,
            )

    async def _reconcile_achievement_roles_once(  # noqa: PLR0912
        self, guild: discord.Guild
    ) -> tuple[int, tuple[ReconciliationSkip, ...]]:
        require(self.bot, "members")
        definitions = tuple(
            definition
            for definition in await self._achievement_store.list_definitions(guild.id)
            if definition.role_id is not None
        )
        member_ids, users_by_role = await self._role_analytics_store.ready_role_roster(
            guild.id,
            (
                *GATE_TIER_ROLE_IDS,
                *(definition.role_id for definition in definitions),
            ),
        )
        actual_gate_roles: dict[int, set[int]] = {}
        for role_id in GATE_TIER_ROLE_IDS:
            for user_id in users_by_role[role_id]:
                actual_gate_roles.setdefault(user_id, set()).add(role_id)
        projections = await self._achievement_store.list_gate_projections(guild.id)
        corrected = 0
        skips: list[ReconciliationSkip] = []
        for user_id in (actual_gate_roles.keys() | projections.keys()) & member_ids:
            completed_count = projections.get(user_id, 0)
            expected = (
                {GATE_TIER_ROLE_IDS[completed_count - 1]}
                if 0 < completed_count <= len(GATE_TIER_ROLE_IDS)
                else set()
            )
            if actual_gate_roles.get(user_id, set()) == expected:
                continue
            try:
                member = await for_bot(self.bot).run(Priority.BACKGROUND, guild.fetch_member, user_id)
                if await self._restore_gate_projection(
                    guild,
                    member,
                    completed_count,
                    reason=discord_text('nhmisc_achievements.achievement_database_reconciliation'),
                ):
                    corrected += 1
            except discord.NotFound:
                continue
            except (
                commands.UserFeedbackCheckFailure,
                discord.Forbidden,
                discord.HTTPException,
            ) as error:
                log.exception(
                    "Failed to reconcile Gate projection for guild %s member %s",
                    guild.id,
                    user_id,
                )
                skips.append(
                    ReconciliationSkip(
                        user_id=user_id,
                        subject=discord_text("nhmisc_achievements.gate_reconciliation_subject"),
                        error=_exception_label(error),
                    )
                )

        for definition in definitions:
            actual_users = users_by_role[definition.role_id]
            stored_users = set(
                await self._achievement_store.projected_users_for_boolean(
                    guild.id,
                    definition.key,
                )
            )
            for user_id in (actual_users ^ stored_users) & member_ids:
                should_have_role = user_id in stored_users
                try:
                    member = await for_bot(self.bot).run(Priority.BACKGROUND, guild.fetch_member, user_id)
                    await self._edit_achievement_roles(
                        guild,
                        member,
                        add_role_ids=(definition.role_id,) if should_have_role else (),
                        remove_role_ids=() if should_have_role else (definition.role_id,),
                        reason=discord_text('nhmisc_achievements.achievement_database_reconciliation'),
                    )
                    corrected += 1
                except discord.NotFound:
                    continue
                except (
                    commands.UserFeedbackCheckFailure,
                    discord.Forbidden,
                    discord.HTTPException,
                ) as error:
                    log.exception(
                        "Failed to reconcile achievement %s for guild %s member %s",
                        definition.key,
                        guild.id,
                        user_id,
                    )
                    subject = (
                        discord_text('nhmisc_achievements.solo_gater')
                        if definition.key == SOLO_GATER_KEY
                        else definition.display_name
                    )
                    skips.append(
                        ReconciliationSkip(
                            user_id=user_id,
                            subject=subject,
                            error=_exception_label(error),
                        )
                    )
        return corrected, tuple(skips)

    async def _restore_gate_projection(
        self,
        guild: discord.Guild,
        member: discord.Member,
        completed_count: int,
        *,
        reason: str,
        extra_role_ids: tuple[int, ...] = (),
    ) -> bool:
        if not 0 <= completed_count <= len(GATE_TIER_ROLE_IDS):
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc_achievements.gate_projection_exceeds_configured_tiers'))
        _validate_gate_increment_configuration(guild)
        target = GATE_TIER_ROLE_IDS[completed_count - 1] if completed_count else None
        return await self._set_gate_roles(guild, member, target, reason=reason, extra_role_ids=extra_role_ids)

    async def _set_gate_roles(self, guild, member, target, *, reason, extra_role_ids=()):
        # Add the target before removing old tiers, so a failed grant keeps the current tier.
        tiers = tuple(role.id for role in member.roles if role.id in GATE_TIER_ROLE_IDS)
        desired = (target,) if target is not None else ()
        additions = (*desired, *extra_role_ids)
        removals = tuple(role_id for role_id in tiers if role_id != target)
        key = (guild.id, member.id)
        changing_tier = len(removals) > 1 or bool(removals and desired and target not in tiers)
        if changing_tier:
            self._authorized_gate_role_edits[key] = frozenset(desired)
        try:
            return await self._edit_achievement_roles(
                guild, member, add_role_ids=additions, remove_role_ids=removals, reason=reason,
            )
        finally:
            if changing_tier:
                self._authorized_gate_role_edits.pop(key, None)

    async def _role_analytics_startup_reconcile(self) -> None:
        await self.bot.wait_until_ready()
        try:
            await self._role_analytics.reconcile_enabled_guilds(approved_guilds(self.bot))
            for guild in approved_guilds(self.bot):
                if await self._achievement_store.is_bootstrapped(guild.id):
                    await self._reconcile_achievement_roles_for_guild(guild)
                elif await self._rolesync_channel_id(guild) is not None:
                    await self._send_error_notice(
                        guild,
                        discord_text('nhmisc.achievement_initialization_is_required_the_achievement_database'),
                        ping=False,
                    )
        except Exception as error:
            log.exception("Failed to reconcile role analytics on startup")
            await self._report_operational_error_for_guilds(
                action=discord_text('nhmisc.startup_role_reconciliation'), error=error,
            )

    async def _role_analytics_daily_loop(self) -> None:
        await self.bot.wait_until_ready()
        while True:
            await asyncio.sleep(24 * 60 * 60)
            try:
                await self._role_analytics.run_daily_reconciliation(
                    approved_guilds(self.bot)
                )
                for guild in approved_guilds(self.bot):
                    if await self._achievement_store.is_bootstrapped(guild.id):
                        await self._reconcile_achievement_roles_for_guild(guild)
            except Exception as error:
                log.exception("Failed to run daily role analytics reconciliation")
                await self._report_operational_error_for_guilds(
                    action=discord_text('nhmisc.daily_role_reconciliation'), error=error,
                )

    @commands.Cog.listener()
    async def on_resumed(self) -> None:
        lock = getattr(self, "_resume_reconcile_lock", None)
        if lock is None:
            lock = asyncio.Lock()
            self._resume_reconcile_lock = lock
        if lock.locked():
            self._resume_reconcile_pending = True
            return
        async with lock:
            while True:
                self._resume_reconcile_pending = False
                try:
                    await self._role_analytics.reconcile_enabled_guilds(
                        approved_guilds(self.bot)
                    )
                    for guild in approved_guilds(self.bot):
                        if await self._achievement_store.is_bootstrapped(guild.id):
                            await self._reconcile_achievement_roles_for_guild(guild)
                except Exception as error:
                    log.exception("Failed to reconcile achievement roles after resume")
                    await self._report_operational_error_for_guilds(
                        action=discord_text('nhmisc.resume_role_reconciliation'), error=error,
                    )
                if not getattr(self, "_resume_reconcile_pending", False):
                    return

    async def red_delete_data_for_user(self, *, requester, user_id: int) -> None:
        menu = getattr(self, "_dm_menu", None)
        if menu is not None:
            menu.forget(user_id)
        if self._bot_proxy is None:
            await self._bot_proxy_store.delete_user_data(user_id)
        else:
            await self._bot_proxy.delete_user_data(user_id)
        await self._activity_store.delete_user_everywhere(user_id)
        await self._reminders.forget_user(user_id)
        await self._sticky_roles.delete_user_everywhere(user_id)
        await self._role_analytics_store.delete_user_everywhere(user_id)
        await self._achievement_store.delete_user_everywhere(user_id)
        await self._gate_increment_store.redact_user_data(user_id)

    @staticmethod
    async def _defer_achievement_interaction(
        interaction: discord.Interaction,
        *,
        update_panel: bool = False,
    ) -> bool:
        try:
            await interaction.response.defer(
                ephemeral=True,
                thinking=not update_panel,
            )
        except discord.NotFound as error:
            if error.code != 10062:
                raise
            created_at = getattr(interaction, "created_at", None)
            if isinstance(created_at, datetime):
                age_ms = (datetime.now(timezone.utc) - created_at).total_seconds() * 1000
                log.warning(
                    "Achievement interaction expired before defer (code=10062, age=%.0fms)",
                    age_ms,
                )
            else:
                log.warning("Achievement interaction expired before defer (code=10062)")
            return False
        return True

    @staticmethod
    async def _await_achievement_interaction_data(
        awaitable: Awaitable[_InteractionResult],
    ) -> _InteractionResult:
        return await asyncio.wait_for(
            awaitable,
            timeout=ACHIEVEMENT_INTERACTION_DB_TIMEOUT_SECONDS,
        )

    @staticmethod
    async def _send_achievement_interaction_error(
        interaction: discord.Interaction,
        message: str,
        *,
        public_defer: bool,
    ) -> None:
        if public_defer:
            await interaction.delete_original_response()
            await send_followup(interaction, message, ephemeral=True)
            return
        await interaction.edit_original_response(content=message)

    async def _handle_achievement_interaction_failure(
        self,
        interaction: discord.Interaction,
        action: str,
        error: Exception,
        *,
        public_defer: bool,
    ) -> None:
        if isinstance(error, asyncio.TimeoutError):
            message = discord_text('nhmisc_achievements.achievement_data_is_busy_try_again_in')
        else:
            message = discord_text('nhmisc_achievements.achievement_data_could_not_be_loaded_try')
        try:
            await self._send_achievement_interaction_error(
                interaction,
                message,
                public_defer=public_defer,
            )
        except Exception as feedback_error:
            log.exception(
                "Achievement interaction failed and its Discord error could not be "
                "sent: action=%s guild=%s user=%s original_error=%r",
                action,
                getattr(interaction.guild, "id", None),
                getattr(interaction.user, "id", None),
                error,
            )
            guild_id = getattr(interaction.guild, "id", None)
            if guild_id is not None:
                await self.report_operational_error(
                    guild_id=guild_id,
                    source="NHMisc",
                    action=f"send failure feedback for {action}",
                    error=feedback_error,
                    channel_id=getattr(interaction, "channel_id", None),
                )
        guild_id = getattr(interaction.guild, "id", None)
        if guild_id is not None:
            await self.report_operational_error(
                guild_id=guild_id,
                source="NHMisc",
                action=action,
                error=error,
                channel_id=getattr(interaction, "channel_id", None),
            )

    @staticmethod
    async def _finish_action_interaction(interaction, view, *failures: str) -> None:
        view.stop()
        visible_failures = tuple(failure for failure in failures if failure)
        if not visible_failures:
            await interaction.delete_original_response()
            return
        await interaction.edit_original_response(
            content="; ".join(visible_failures),
            embed=None,
            view=None,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _achievements_slash(
        self,
        interaction: discord.Interaction,
        user: discord.Member | None = None,
    ) -> None:
        action = "achievements slash"
        if interaction.guild is None:
            await interaction.response.send_message(
                discord_text('nhmisc_achievements.this_command_can_only_be_used_in'),
                ephemeral=True,
            )
            return
        if not await self._defer_achievement_interaction(interaction):
            return
        try:
            target = user or interaction.user
            interaction_data = getattr(interaction, "data", None) or {}
            command_id = interaction_data.get("id")
            command_mention = (
                f"</achievements:{command_id}>"
                if command_id is not None
                else "`/achievements`"
            )
            await self._respond_with_achievement_profile(
                interaction,
                target,
                command_mention=command_mention,
            )
        except Exception as error:
            await self._handle_achievement_interaction_failure(
                interaction,
                action,
                error,
                public_defer=False,
            )

    async def _achievements_user_context_action(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
    ) -> None:
        action = "view achievements context action"
        if interaction.guild is None:
            await interaction.response.send_message(
                discord_text('nhmisc_achievements.this_action_can_only_be_used_in'),
                ephemeral=True,
            )
            return
        if not await self._defer_achievement_interaction(interaction):
            return
        try:
            await self._respond_with_achievement_profile(
                interaction,
                user,
                command_mention="`/achievements`",
            )
        except Exception as error:
            await self._handle_achievement_interaction_failure(
                interaction,
                action,
                error,
                public_defer=False,
            )

    async def _respond_with_achievement_profile(
        self,
        interaction: discord.Interaction,
        target: discord.User | discord.Member,
        *,
        command_mention: str,
    ) -> None:
        is_bootstrapped = await self._await_achievement_interaction_data(
            self._achievement_store.is_bootstrapped(interaction.guild.id)
        )
        if not is_bootstrapped:
            await self._send_achievement_interaction_error(
                interaction,
                discord_text('nhmisc_achievements.achievement_data_is_still_initializing'),
                public_defer=False,
            )
            return
        profile = await self._await_achievement_interaction_data(
            self._achievement_store.get_profile(
                interaction.guild.id,
                target.id,
            )
        )
        definitions = await self._await_achievement_interaction_data(
            self._achievement_store.list_definitions(interaction.guild.id)
        )
        embed = self._build_achievements_embed(
            interaction.guild.id,
            target,
            profile,
            definitions,
        )
        from .achievement_views import AchievementProfileView

        await interaction.edit_original_response(
            embed=embed,
            view=AchievementProfileView(
                embed,
                requester_id=interaction.user.id,
                command_mention=command_mention,
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @staticmethod
    def _build_achievements_embed(
        guild_id: int,
        user: discord.User | discord.Member,
        profile: AchievementProfile,
        definitions,
    ) -> discord.Embed:
        embed = discord.Embed(title=discord_text('nhmisc_achievements.achievements', user_display_name=user.display_name))
        stargate_lines = [discord_text('nhmisc_achievements.stargates', stargate_count=profile.stargate_count)]
        if profile.stargate_proofs:
            proof_links = [
                (
                    discord_text(
                        'nhmisc_achievements.stargate_https_discord_com_channels',
                        ordinal=proof.ordinal,
                        guild_id=guild_id,
                        source_channel_id=proof.source_channel_id,
                        source_message_id=proof.source_message_id,
                    )
                )
                for proof in profile.stargate_proofs
            ]
            stargate_lines.append(" · ".join(proof_links))
        embed.description = "\n".join(stargate_lines)
        fields = []
        for definition in definitions:
            count = profile.award_counts.get(definition.key, 0)
            if not count:
                continue
            line = definition.display_name
            if count > 1:
                line = discord_text('nhmisc_achievements.repeated_achievement', name=line, count=count)
            if fields and len(fields[-1]) + 1 + len(line) <= 1024:
                fields[-1] += "\n" + line
            else:
                fields.append(line)
        for value in fields:
            embed.add_field(
                name=discord_text('nhmisc_achievements.achievements_2'),
                value=value,
                inline=False,
            )
        if profile.stargate_count == 0 and not fields:
            embed.description = discord_text('nhmisc_achievements.no_achievements_recorded')
        return embed

    @staticmethod
    def _build_gate_revoke_embed(
        guild_id: int,
        member: discord.Member,
        awards,
        selected_award,
        *,
        notice: str | None = None,
    ) -> discord.Embed:
        lines = [
            discord_text('nhmisc_achievements.target', member_id=member.id),
            discord_text('nhmisc_achievements.gate_role', awards_count=len(awards), awards_count_2=len(awards) - 1),
            "",
        ]
        for award in awards:
            proof = discord_text('nhmisc_achievements.no_proof_stored')
            if (
                award.source_channel_id is not None
                and award.source_message_id is not None
            ):
                proof = (
                    discord_text(
                        'nhmisc_achievements.open_proof_https_discord_com_channels',
                        guild_id=guild_id,
                        source_channel_id=award.source_channel_id,
                        source_message_id=award.source_message_id,
                    )
                )
            marker = "▶ " if award is selected_award else ""
            lines.append(discord_text('nhmisc_achievements.stargate', marker=marker, ordinal=award.ordinal, proof=proof))
        if selected_award is None:
            lines.extend(("", discord_text('nhmisc_achievements.choose_a_stargate_to_revoke')))
        elif selected_award is awards[-1]:
            lines.extend(("", discord_text('nhmisc_achievements.stargate_will_be_removed', ordinal=selected_award.ordinal)))
        else:
            lines.extend(
                (
                    "",
                    discord_text('nhmisc_achievements.selected_stargate', ordinal=selected_award.ordinal),
                    discord_text('nhmisc_achievements.choose_whether_to_compact_the_remaining_stargate'),
                )
            )
        if notice:
            lines.extend(("", notice))
        return discord.Embed(
            title=discord_text('nhmisc_achievements.revoke_gate'),
            description="\n".join(lines),
            color=discord.Color.blue(),
        )

    async def _gate_revoke_slash(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
    ) -> None:
        await self._start_gate_revoke(interaction, user)

    async def _gate_revoke_user_context_action(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
    ) -> None:
        await self._start_gate_revoke(interaction, user)

    async def _start_gate_revoke(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
    ) -> None:
        action = "revoke Gate"
        permissions = interaction.permissions
        if (
            interaction.guild is None
            or permissions is None
            or not permissions.manage_messages
        ):
            await interaction.response.send_message(
                discord_text('nhmisc_achievements.you_need_manage_messages_permission'),
                ephemeral=True,
            )
            return
        if not await self._defer_achievement_interaction(interaction):
            return
        try:
            guild = interaction.guild
            is_bootstrapped = await self._await_achievement_interaction_data(
                self._achievement_store.is_bootstrapped(guild.id)
            )
            if not is_bootstrapped:
                await interaction.edit_original_response(
                    content=discord_text('nhmisc_achievements.achievement_data_is_still_initializing_run_rolesync')
                )
                return
            awards = await self._await_achievement_interaction_data(
                self._achievement_store.get_active_stargates(guild.id, member.id)
            )
            if not awards:
                await interaction.edit_original_response(
                    content=discord_text('nhmisc_achievements.this_user_has_no_gate_to_revoke')
                )
                return
            _plan_gate_revoke_roles(guild, member, len(awards))
            await self._require_private_moderation_log_channel(guild)

            from .achievement_views import GateRevokeView

            view = GateRevokeView(
                self,
                interaction.user.id,
                member,
                awards,
            )
            await interaction.edit_original_response(
                embed=view.render_embed(),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            view.message = await interaction.original_response()
        except commands.UserFeedbackCheckFailure as error:
            await interaction.edit_original_response(content=str(error))
        except Exception as error:
            await self._handle_achievement_interaction_failure(
                interaction,
                action,
                error,
                public_defer=False,
            )

    async def _confirm_gate_revoke(self, interaction, view, *, compact: bool) -> None:
        await interaction.response.defer()
        guild = interaction.guild
        member = view.member
        reviewed_awards = view.awards
        reviewed_award = view.selected_award
        if reviewed_award is None:
            await interaction.edit_original_response(
                embed=view.render_embed(notice=discord_text('nhmisc_achievements.choose_a_stargate_to_revoke')),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        key = (guild.id, member.id)
        lock = self._gate_revoke_locks.setdefault(key, asyncio.Lock())
        async with lock:
            live_awards = await self._achievement_store.get_active_stargates(
                guild.id,
                member.id,
            )
            if live_awards != reviewed_awards:
                await interaction.edit_original_response(
                    embed=view.render_embed(
                        notice=discord_text('nhmisc_achievements.gate_progress_changed_start_the_action_again')
                    ),
                    view=view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            try:
                await self._require_private_moderation_log_channel(guild)
                result = await self._apply_gate_revoke(
                    guild, member, reviewed_awards, reviewed_award, interaction.user.id, compact=compact,
                )
            except commands.UserFeedbackCheckFailure as error:
                await interaction.edit_original_response(
                    embed=view.render_embed(notice=str(error)),
                    view=view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

            await self._finish_gate_revoke(
                interaction,
                view,
                member,
                reviewed_awards,
                reviewed_award,
                result,
                compact=compact,
            )

    async def _apply_gate_revoke(self, guild, member, awards, selected, moderator_id, *, compact):
        original, replacement = _plan_gate_revoke_roles(guild, member, len(awards))
        gate = for_bot(self.bot)
        reason = discord_text(
            'nhmisc_achievements.revoke_stargate_through_nhmisc_by_moderator',
            ordinal=selected.ordinal,
            id=moderator_id,
        )
        submitted = False

        async def write(operation, role):
            nonlocal submitted
            submitted = True
            # Settle an admitted request before checking live roles on cancellation.
            await finish_worker(asyncio.create_task(operation(role, reason=reason)))

        async def repair():
            return await finish_worker(asyncio.create_task(self._repair_gate_revoke(guild, member.id)))

        key = (guild.id, member.id)
        self._authorized_gate_role_edits[key] = frozenset({replacement.id} if replacement else ())
        try:
            try:
                if replacement is not None:
                    await gate.run(Priority.REPLY, write, member.add_roles, replacement)
                await gate.run(Priority.REPLY, write, member.remove_roles, original)
            except (Exception, asyncio.CancelledError) as error:
                if submitted:
                    await repair()
                if isinstance(error, asyncio.CancelledError):
                    raise
                raise commands.UserFeedbackCheckFailure(
                    discord_text('nhmisc_achievements.the_gate_role_could_not_be_changed')
                ) from error

            commit = asyncio.create_task(self._achievement_store.revoke_stargate(
                guild.id,
                member.id,
                expected_awards=awards,
                selected_award_id=selected.award_id,
                compact=compact,
            ))
            try:
                result = await finish_worker(commit)
            except (Exception, asyncio.CancelledError):
                await repair()
                raise
            if result is None:
                restored = await repair()
                raise commands.UserFeedbackCheckFailure(
                    discord_text('nhmisc_achievements.gate_progress_changed_the_revoke_was_cancelled')
                    if restored else discord_text('nhmisc_achievements.gate_progress_changed_and_the_original_gate')
                )
            return result
        finally:
            self._authorized_gate_role_edits.pop(key, None)

    async def _repair_gate_revoke(self, guild, member_id) -> bool:
        # Either Discord write may have succeeded without a reply, and the database
        # can commit while cancellation is pending. Reconcile from both live states.
        try:
            member = await for_bot(self.bot).run(Priority.REPLY, guild.fetch_member, member_id)
            count = await self._achievement_store.get_gate_projection(guild.id, member_id)
            await self._restore_gate_projection(
                guild, member, count,
                reason=discord_text('nhmisc_achievements.restore_gate_role_after_stale_revoke'),
            )
        except Exception:
            log.exception("Failed to reconcile Gate revoke for member %s", member_id)
            return False
        return True

    async def _finish_gate_revoke(
        self,
        interaction,
        view,
        member,
        reviewed_awards,
        reviewed_award,
        result,
        *,
        compact: bool,
    ) -> None:
        view.stop()
        guild = interaction.guild
        proof = discord_text('nhmisc_achievements.no_proof_stored')
        if (
            reviewed_award.source_channel_id is not None
            and reviewed_award.source_message_id is not None
        ):
            proof = (
                "https://discord.com/channels/"
                f"{guild.id}/{reviewed_award.source_channel_id}/"
                f"{reviewed_award.source_message_id}"
            )
        mode = discord_text('nhmisc_achievements.shift_to_fill_gap') if compact else discord_text('nhmisc_achievements.leave_gap')
        ordinal_changes = ", ".join(
            discord_text('nhmisc_achievements.stargate_stargate', old=old, new=new)
            for _award_id, old, new in result.ordinal_changes
        ) or discord_text('nhmisc.none')
        try:
            delivered = await self._send_moderation_log(
                guild,
                discord_text(
                    'nhmisc_achievements.gate_revoked_moderator_member_gate_role_removed',
                    id=interaction.user.id,
                    member_id=member.id,
                    reviewed_awards_count=len(reviewed_awards),
                    remaining_count=len(result.remaining),
                    ordinal=reviewed_award.ordinal,
                    proof=proof,
                    mode=mode,
                    ordinal_changes=ordinal_changes,
                ),
                log_failure=False,
            )
        except Exception:
            delivered = False
        if not delivered:
            try:
                await interaction.edit_original_response(
                    content=discord_text('nhmisc_achievements.the_gate_was_revoked_but_the_moderation'),
                    embed=None,
                    view=None,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                log.exception(
                    "Gate revoke audit and Discord error could not be delivered "
                    "for guild %s member %s",
                    guild.id,
                    member.id,
                )
            return
        try:
            await interaction.delete_original_response()
        except discord.HTTPException:
            log.exception(
                "Gate revoke review could not be removed for guild %s member %s",
                guild.id,
                member.id,
            )

    async def _grant_achievements_context_action(
        self,
        interaction: discord.Interaction,
        source_message: discord.Message,
    ) -> None:
        action = "grant achievements context action"
        permissions = interaction.permissions
        if (
            interaction.guild is None
            or permissions is None
            or not permissions.manage_messages
        ):
            await interaction.response.send_message(
                discord_text('nhmisc_achievements.you_need_manage_messages_permission'),
                ephemeral=True,
            )
            return
        if not await self._defer_achievement_interaction(interaction, update_panel=True):
            return
        try:
            is_bootstrapped = await self._await_achievement_interaction_data(
                self._achievement_store.is_bootstrapped(interaction.guild.id)
            )
            if not is_bootstrapped:
                await interaction.edit_original_response(
                    content=(
                        discord_text('nhmisc_achievements.achievement_data_is_still_initializing_run_rolesync')
                    )
                )
                return
            candidates = _build_achievement_candidates(source_message)
            if not candidates:
                await interaction.edit_original_response(
                    content=discord_text('nhmisc_achievements.this_message_has_no_eligible_recipients')
                )
                return
            if len(candidates) > MAX_ACHIEVEMENT_RECIPIENTS:
                await interaction.edit_original_response(
                    content=(
                        discord_text(
                            'nhmisc_achievements.this_action_supports_at_most_users',
                            MAX_ACHIEVEMENT_RECIPIENTS=MAX_ACHIEVEMENT_RECIPIENTS,
                        )
                    )
                )
                return
            all_definitions = await self._await_achievement_interaction_data(
                self._achievement_store.list_definitions(interaction.guild.id)
            )
            definitions = tuple(
                definition
                for definition in all_definitions
                if definition.grantable
            )
            if not definitions:
                await interaction.edit_original_response(
                    content=discord_text('nhmisc_achievements.no_achievements_are_available_for_manual_grants')
                )
                return
            from .achievement_views import AchievementGrantView

            view = AchievementGrantView(
                self,
                source_message,
                interaction.user.id,
                candidates,
                definitions,
            )
            view.message = await interaction.edit_original_response(
                content=None,
                embed=view.render_embed(),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as error:
            await self._handle_achievement_interaction_failure(
                interaction,
                action,
                error,
                public_defer=False,
            )

    async def _achievements_message_context_action(
        self, interaction: discord.Interaction, source_message: discord.Message
    ) -> None:
        if interaction.guild is None or not interaction.permissions.manage_messages:
            await interaction.response.send_message(discord_text('nhmisc_achievements.you_need_manage_messages_permission'), ephemeral=True)
            return
        from .achievement_views import AchievementActionsView

        await interaction.response.send_message(
            discord_text(
                'nhmisc_achievements.message_actions',
                jump_url=source_message.jump_url,
                author_id=source_message.author.id,
            ),
            allowed_mentions=discord.AllowedMentions.none(),
            view=AchievementActionsView(self, interaction.user.id, source_message),
            ephemeral=True,
        )

    async def _restore_historical_gates_action(
        self, interaction: discord.Interaction, source_message: discord.Message
    ) -> None:
        if not interaction.guild or not interaction.permissions.manage_messages:
            await interaction.response.send_message(discord_text('nhmisc_achievements.you_need_manage_messages_permission'), ephemeral=True)
            return
        if not await self._defer_achievement_interaction(interaction, update_panel=True):
            return
        guild = interaction.guild
        try:
            await self._require_private_moderation_log_channel(guild)
            if not await self._achievement_store.is_bootstrapped(guild.id):
                raise ValueError(discord_text('nhmisc_achievements.achievement_data_is_still_initializing_run_rolesync'))
            _validate_gate_increment_configuration(guild)
            grouped, totals = _parse_historical_batch(
                source_message.content, guild.id, await self._achievement_store.list_definitions(guild.id)
            )
            reviews = {}
            skipped = []
            lines = []
            for user_id, proofs in grouped.items():
                try:
                    member = guild.get_member(user_id) or await for_bot(self.bot).run(Priority.REPLY, guild.fetch_member, user_id)
                    if member.bot:
                        raise ValueError(discord_text('nhmisc_achievements.bot_account'))
                    plan = await self._achievement_store.review_gate_restore(
                        guild.id, user_id, tuple(proofs), len(GATE_TIER_ROLE_IDS), totals=totals.get(user_id)
                    )
                    self._validate_achievement_role_projection(guild, tuple(t.definition for t in plan.totals))
                    if (plan_gate_transition(tuple(r.id for r in member.roles)).current_tier or 0) > plan.after:
                        raise ValueError(discord_text('nhmisc_achievements.current_discord_gate_role_is_higher_than'))
                except (ValueError, GateProofConflict, discord.NotFound, commands.UserFeedbackCheckFailure) as error:
                    skipped.append(discord_text('nhmisc_achievements.skipped_2', user_id=user_id, error=error))
                    continue
                reviews[user_id] = plan
                lines.append(discord_text(
                    'nhmisc_achievements.gate_proofs_to_attach',
                    user_id=user_id,
                    before=plan.before,
                    after=plan.after,
                    missing_proofs_count=len(plan.missing_proofs),
                ))
                lines.extend(_historical_total_lines(user_id, plan))
            from .achievement_views import HistoricalGateRestoreView

            view = HistoricalGateRestoreView(self, interaction.user.id, source_message, reviews, skipped) if reviews else None
            await self._show_gate_restore_report(interaction, discord_text('nhmisc_achievements.review_historical_gates'), lines + skipped, view)
        except (ValueError, commands.UserFeedbackCheckFailure) as error:
            await interaction.edit_original_response(content=str(error))
        except Exception as error:
            await self._handle_achievement_interaction_failure(interaction, "review historical Gates", error, public_defer=False)

    @staticmethod
    async def _show_gate_restore_report(interaction, title, lines, view):
        report = "\n".join(lines)
        content = f"{title}\n{report}"
        attachments = []
        if len(content) > 1900:
            content = title
            attachments.append(discord.File(io.BytesIO(report.encode()), filename="historical-gates.txt"))
        await interaction.edit_original_response(
            content=content, attachments=attachments, view=view, allowed_mentions=discord.AllowedMentions.none()
        )

    async def _confirm_historical_gates(self, interaction, view):
        await interaction.response.defer()
        guild = interaction.guild
        try:
            message = await self._fetch_gate_increment_source(self._gate_increment_key(view.source_message))
            if message.content != view.reviewed_content:
                raise ValueError(discord_text('nhmisc_achievements.the_batch_message_changed_open_a_fresh'))
            await self._require_private_moderation_log_channel(guild)
            _validate_gate_increment_configuration(guild)
            results = list(view.skipped)
            for user_id, plan in view.reviews.items():
                saved = False
                lock = self._gate_revoke_locks.setdefault((guild.id, user_id), asyncio.Lock())
                try:
                    async with lock:
                        member = await for_bot(self.bot).run(Priority.REPLY, guild.fetch_member, user_id)
                        if member.bot or (plan_gate_transition(tuple(r.id for r in member.roles)).current_tier or 0) > plan.after:
                            raise GateProofConflict(discord_text('nhmisc_achievements.member_or_gate_role_changed'))
                        roles = self._validate_achievement_role_projection(guild, tuple(t.definition for t in plan.totals))
                        await self._achievement_store.apply_gate_restore(guild.id, user_id, plan, len(GATE_TIER_ROLE_IDS))
                        saved = True
                        await self._restore_gate_projection(
                            guild, member, plan.after, reason=discord_text('nhmisc_achievements.historical_gate_restoration'),
                            extra_role_ids=tuple(role.id for role in roles),
                        )
                    results.append(discord_text('nhmisc_achievements.gate_confirmed', user_id=user_id, after=plan.after))
                except (GateProofConflict, discord.HTTPException, commands.UserFeedbackCheckFailure) as error:
                    status = discord_text('nhmisc_achievements.history_saved_reopen_to_retry_role') if saved else discord_text('nhmisc_achievements.skipped_3')
                    results.append(f"{user_id}: {status} ({error})")
                if saved:
                    results.extend(_historical_total_lines(user_id, plan))
            header = discord_text(
                'nhmisc_achievements.historical_gate_restoration_by',
                id=interaction.user.id,
                jump_url=message.jump_url,
            )
            logged = True
            page = header
            for result in results:
                if len(page) + len(result) >= 1950:
                    logged = await self._send_moderation_log(guild, page, log_failure=False) and logged
                    page = header
                page += "\n" + result[:1500]
            logged = await self._send_moderation_log(guild, page, log_failure=False) and logged
            title = discord_text('nhmisc_achievements.historical_gate_restoration_results') if logged else discord_text('nhmisc_achievements.restoration_results_moderation_log_unavailable')
            await self._show_gate_restore_report(interaction, title, results, None)
        except (ValueError, commands.UserFeedbackCheckFailure) as error:
            await interaction.edit_original_response(content=str(error), attachments=[], view=None)
        except Exception as error:
            await self._handle_achievement_interaction_failure(interaction, "restore historical Gates", error, public_defer=False)

    async def _add_gate_proof_context_action(
        self,
        interaction: discord.Interaction,
        source_message: discord.Message,
    ) -> None:
        action = "add gate proof context action"
        permissions = interaction.permissions
        if (
            interaction.guild is None
            or permissions is None
            or not permissions.manage_messages
        ):
            await interaction.response.send_message(
                discord_text('nhmisc_achievements.you_need_manage_messages_permission'),
                ephemeral=True,
            )
            return
        if not await self._defer_achievement_interaction(interaction, update_panel=True):
            return
        try:
            is_bootstrapped = await self._await_achievement_interaction_data(
                self._achievement_store.is_bootstrapped(interaction.guild.id)
            )
            if not is_bootstrapped:
                await interaction.edit_original_response(
                    content=(
                        discord_text('nhmisc_achievements.achievement_data_is_still_initializing_run_rolesync')
                    )
                )
                return
            if await self._maybe_open_gate_proof_batch(
                interaction,
                source_message,
            ):
                return
            try:
                view = await self._build_normal_gate_proof_view(
                    interaction.guild,
                    source_message,
                    interaction.user.id,
                )
            except ValueError as error:
                await interaction.edit_original_response(content=str(error))
                return
            view.message = await interaction.edit_original_response(
                content=None,
                embed=view.render_embed(),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as error:
            await self._handle_achievement_interaction_failure(
                interaction,
                action,
                error,
                public_defer=False,
            )

    async def _build_normal_gate_proof_view(
        self,
        guild: discord.Guild,
        source_message: discord.Message,
        opener_id: int,
    ):
        members = _build_achievement_candidates(source_message)
        if not members:
            raise ValueError(discord_text('nhmisc_achievements.this_message_has_no_eligible_recipients'))
        missing_by_user = await self._await_achievement_interaction_data(
            self._achievement_store.missing_stargate_proofs(
                guild.id,
                tuple(member.id for member in members),
            )
        )
        candidates = _build_gate_proof_candidates(
            source_message,
            missing_by_user,
        )
        from .achievement_views import GateProofView

        return GateProofView(
            self,
            source_message,
            opener_id,
            candidates,
        )

    async def _open_normal_gate_proof_fallback(
        self,
        interaction: discord.Interaction,
        fallback_view,
    ) -> None:
        await interaction.response.defer()
        try:
            view = await self._build_normal_gate_proof_view(
                interaction.guild,
                fallback_view.source_message,
                fallback_view.opener_id,
            )
        except ValueError as error:
            await interaction.edit_original_response(
                content=str(error),
                embed=None,
                view=fallback_view,
            )
            return
        except Exception as error:
            await self._handle_achievement_interaction_failure(
                interaction,
                "open normal gate proof fallback",
                error,
                public_defer=False,
            )
            return
        fallback_view.stop()
        await interaction.edit_original_response(
            content=None,
            embed=view.render_embed(),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        view.message = interaction.message

    async def _show_gate_proof_batch_fallback(
        self,
        interaction: discord.Interaction,
        source_message: discord.Message,
        error_message: str,
    ) -> None:
        from .achievement_views import GateProofBatchFallbackView

        view = GateProofBatchFallbackView(
            self,
            source_message,
            interaction.user.id,
            error_message,
        )
        view.message = await interaction.edit_original_response(
            content=discord_text('nhmisc_achievements.gate_proof_batch_failed', error_message=error_message),
            embed=None,
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _maybe_open_gate_proof_batch(
        self,
        interaction: discord.Interaction,
        source_message: discord.Message,
    ) -> bool:
        try:
            view = await self._build_gate_proof_batch_view(
                interaction.guild,
                source_message,
                interaction.user.id,
            )
        except ValueError as error:
            await self._show_gate_proof_batch_fallback(
                interaction,
                source_message,
                str(error),
            )
            return True
        if view is None:
            return False

        view.message = await interaction.edit_original_response(
            content=None,
            embed=view.render_embed(),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return True

    async def _build_gate_proof_batch_view(
        self,
        guild: discord.Guild,
        source_message: discord.Message,
        opener_id: int,
    ):
        entries = _parse_gate_proof_batch(
            source_message.content,
            expected_guild_id=guild.id,
        )
        if entries is None:
            return None
        entries, members = await self._resolve_gate_proof_batch_members(
            guild,
            source_message,
            entries,
        )
        profiles = {}
        for member in members.values():
            profile = await self._await_achievement_interaction_data(
                self._achievement_store.get_profile(
                    guild.id,
                    member.id,
                )
            )
            profiles[member.id] = profile
        for entry in entries:
            profile = profiles[entry.user_id]
            if entry.ordinal > profile.stargate_count:
                raise ValueError(
                    discord_text(
                        'nhmisc_achievements.gate_does_not_exist_for',
                        ordinal=entry.ordinal,
                        user_id=entry.user_id,
                    )
                )

        from .achievement_views import GateProofBatchView

        requested_keys = {(entry.user_id, entry.ordinal) for entry in entries}
        return GateProofBatchView(
            self,
            source_message,
            opener_id,
            members,
            entries,
            existing_proofs={
                (user_id, proof.ordinal): proof
                for user_id, profile in profiles.items()
                for proof in profile.stargate_proofs
                if (user_id, proof.ordinal) in requested_keys
            },
        )

    async def _resolve_gate_proof_batch_members(
        self,
        guild: discord.Guild,
        source_message: discord.Message,
        entries: tuple[GateProofBatchEntry, ...],
    ) -> tuple[tuple[GateProofBatchEntry, ...], dict[int, discord.Member]]:
        normalized_entries = []
        for entry in entries:
            user_id = (
                entry.user_id
                if entry.user_id is not None
                else source_message.author.id
            )
            normalized_entries.append(
                GateProofBatchEntry(
                    user_id,
                    entry.ordinal,
                    entry.source_guild_id,
                    entry.source_channel_id,
                    entry.source_message_id,
                )
            )
        normalized = tuple(normalized_entries)
        if source_message.webhook_id is not None and any(
            entry.user_id is None for entry in entries
        ):
            raise ValueError(
                discord_text('nhmisc_achievements.a_gate_proof_batch_without_user_targets')
            )

        members = {}
        for entry in normalized:
            user_id = entry.user_id
            assert user_id is not None
            if user_id in members:
                continue
            member = guild.get_member(user_id)
            if member is None:
                try:
                    member = await for_bot(self.bot).run(Priority.REPLY, guild.fetch_member, user_id)
                except discord.NotFound:
                    member = None
            if member is None or member.bot:
                raise ValueError(
                    discord_text('nhmisc_achievements.is_not_an_eligible_current_server_member', user_id=user_id)
                )
            members[user_id] = member
        return normalized, members

    async def _confirm_gate_proofs(self, interaction, view) -> None:
        await interaction.response.defer()
        assignments = dict(view.selected_assignments)
        if not assignments:
            await interaction.edit_original_response(
                embed=view.render_embed(notice=discord_text('nhmisc_achievements.select_at_least_one_gate_proof')),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        try:
            source_message = await self._fetch_gate_increment_source(
                self._gate_increment_key(view.source_message)
            )
            await self._require_private_moderation_log_channel(
                source_message.guild
            )
        except commands.UserFeedbackCheckFailure as error:
            await interaction.edit_original_response(
                embed=view.render_embed(notice=str(error)),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        except Exception as error:
            await self._handle_achievement_interaction_failure(
                interaction,
                "confirm gate proofs",
                error,
                public_defer=False,
            )
            return
        current_candidate_ids = tuple(
            member.id for member in _build_achievement_candidates(source_message)
        )
        if current_candidate_ids != view.candidate_ids:
            view.stop()
            await interaction.edit_original_response(
                content=discord_text('nhmisc_achievements.the_source_message_changed_start_again'),
                embed=None,
                view=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        try:
            await self._achievement_store.attach_stargate_proofs(
                source_message.guild.id,
                assignments,
                source_channel_id=source_message.channel.id,
                source_message_id=source_message.id,
            )
        except GateProofConflict:
            view.stop()
            await interaction.edit_original_response(
                content=discord_text('nhmisc_achievements.gate_proof_data_changed_start_again'),
                embed=None,
                view=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        assignment_lines = "\n".join(
            discord_text('nhmisc_achievements.gate_2', user_id=user_id, ordinal=ordinal)
            for user_id, ordinal in assignments.items()
        )
        source_url = (
            "https://discord.com/channels/"
            f"{source_message.guild.id}/{source_message.channel.id}/"
            f"{source_message.id}"
        )
        log_delivered = await self._send_moderation_log(
            source_message.guild,
            discord_text(
                'nhmisc_achievements.gate_proofs_attached_moderator_source',
                id=interaction.user.id,
                assignment_lines=assignment_lines,
                source_url=source_url,
            ),
            log_failure=False,
        )
        await self._finish_action_interaction(
            interaction,
            view,
            discord_text('nhmisc_achievements.gate_proofs_were_attached_but_the_moderation')
            if not log_delivered
            else "",
        )

    async def _confirm_gate_proof_batch(
        self,
        interaction,
        view,
        *,
        replace_existing: bool,
    ) -> None:
        await interaction.response.defer()
        try:
            source_message = await self._fetch_gate_increment_source(
                self._gate_increment_key(view.source_message)
            )
            await self._require_private_moderation_log_channel(
                source_message.guild
            )
        except commands.UserFeedbackCheckFailure as error:
            await interaction.edit_original_response(
                embed=view.render_embed(notice=str(error)),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        except Exception as error:
            await self._handle_achievement_interaction_failure(
                interaction,
                "confirm gate proof batch",
                error,
                public_defer=False,
            )
            return
        current_members: dict[int, discord.Member] = {}
        try:
            current_entries = _parse_gate_proof_batch(
                source_message.content,
                expected_guild_id=source_message.guild.id,
            )
            if current_entries is not None:
                current_entries, current_members = (
                    await self._resolve_gate_proof_batch_members(
                        source_message.guild,
                        source_message,
                        current_entries,
                    )
                )
        except ValueError:
            current_entries = None
        except Exception as error:
            await self._handle_achievement_interaction_failure(
                interaction,
                "confirm gate proof batch",
                error,
                public_defer=False,
            )
            return
        if (
            current_entries != view.entries
            or set(current_members) != set(view.members)
        ):
            view.stop()
            await interaction.edit_original_response(
                content=discord_text('nhmisc_achievements.the_source_message_changed_start_again'),
                embed=None,
                view=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        selected_entries = tuple(
            entry
            for entry in view.entries
            if replace_existing
            or (entry.user_id, entry.ordinal) not in view.existing_proofs
        )
        assignments = tuple(
            StargateProofAssignment(
                entry.user_id,
                StargateProof(
                    entry.ordinal,
                    entry.source_channel_id,
                    entry.source_message_id,
                ),
            )
            for entry in view.entries
        )
        try:
            await self._achievement_store.apply_stargate_proof_batch(
                source_message.guild.id,
                assignments,
                expected_proofs={
                    (assignment.user_id, assignment.proof.ordinal): (
                        view.existing_proofs.get(
                            (assignment.user_id, assignment.proof.ordinal)
                        )
                    )
                    for assignment in assignments
                },
                replace_existing=replace_existing,
            )
        except GateProofConflict:
            view.stop()
            await interaction.edit_original_response(
                content=discord_text('nhmisc_achievements.gate_proof_data_changed_start_again'),
                embed=None,
                view=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        proof_lines = "\n".join(
            discord_text(
                'nhmisc_achievements.gate_3',
                user_id=entry.user_id,
                ordinal=entry.ordinal,
                jump_url=entry.jump_url,
            )
            for entry in selected_entries
        )
        log_action = (
            discord_text('nhmisc_achievements.batch_gate_proofs_updated')
            if replace_existing
            else discord_text('nhmisc_achievements.batch_gate_proofs_attached')
        )
        log_delivered = await self._send_moderation_log(
            source_message.guild,
            discord_text(
                'nhmisc_achievements.moderator_request',
                log_action=log_action,
                id=interaction.user.id,
                proof_lines=proof_lines,
                jump_url=source_message.jump_url,
            ),
            log_failure=False,
        )
        await self._finish_action_interaction(
            interaction,
            view,
            discord_text('nhmisc_achievements.gate_proofs_were_updated_but_the_moderation')
            if not log_delivered
            else "",
        )

    async def _confirm_achievement_grant(self, interaction, view) -> None:
        await interaction.response.defer()
        if not view.selected_user_ids or not view.selected_keys:
            await interaction.edit_original_response(
                embed=view.render_embed(
                    notice=discord_text('nhmisc_achievements.select_at_least_one_recipient_and_achievement')
                ),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        try:
            source_message = await self._fetch_gate_increment_source(
                self._gate_increment_key(view.source_message)
            )
        except commands.UserFeedbackCheckFailure as error:
            await interaction.edit_original_response(
                embed=view.render_embed(notice=str(error)),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        except Exception as error:
            await self._handle_achievement_interaction_failure(
                interaction,
                "confirm achievement grant",
                error,
                public_defer=False,
            )
            return
        candidates = _build_achievement_candidates(source_message)
        if tuple(member.id for member in candidates) != view.candidate_ids:
            view.source_message = source_message
            view.replace_candidates(candidates)
            await interaction.edit_original_response(
                embed=view.render_embed(
                    notice=discord_text('nhmisc_achievements.the_source_message_changed_review_the_recipients')
                ),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        selected_members = tuple(
            member for member in candidates if member.id in view.selected_user_ids
        )
        selected_definitions = tuple(
            definition
            for definition in view.definitions
            if definition.key in view.selected_keys
        )
        current_definitions = {
            definition.key: definition
            for definition in await self._achievement_store.list_definitions(
                source_message.guild.id
            )
        }
        if any(
            current_definitions.get(definition.key) != definition
            for definition in selected_definitions
        ):
            await interaction.edit_original_response(
                embed=view.render_embed(
                    notice=discord_text('nhmisc_achievements.achievement_configuration_changed_start_again')
                ),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        try:
            projected_roles = self._validate_achievement_role_projection(
                source_message.guild,
                selected_definitions,
            )
        except commands.UserFeedbackCheckFailure as error:
            await interaction.edit_original_response(
                embed=view.render_embed(notice=str(error)),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        created_grants: list[tuple[int, tuple[str, ...]]] = []
        already_count = 0
        failed_members = 0
        for member in selected_members:
            created_keys, already, failed = await self._grant_achievements_to_member(
                source_message,
                member,
                selected_definitions,
                projected_roles,
            )
            if created_keys:
                created_grants.append((member.id, created_keys))
            already_count += already
            failed_members += int(failed)
        created_count = sum(len(keys) for _, keys in created_grants)
        moderation_log_delivered = True
        if created_count:
            achievements = ", ".join(
                f"{definition.display_name} (`{definition.key}`)"
                for definition in selected_definitions
            )
            recipients = ", ".join(
                f"<@{member.id}>" for member in selected_members
            )
            source_url = (
                "https://discord.com/channels/"
                f"{source_message.guild.id}/{source_message.channel.id}/"
                f"{source_message.id}"
            )
            moderation_log_delivered = await self._send_moderation_log(
                source_message.guild,
                discord_text(
                    'nhmisc_achievements.achievements_granted_moderator_recipients_achievements_awards_created',
                    id=interaction.user.id,
                    recipients=recipients,
                    achievements=achievements,
                    created_count=created_count,
                    source_url=source_url,
                ),
                log_failure=False,
            )
        congratulations_published = await self._publish_achievement_grant_result(
            source_message,
            tuple(created_grants),
            current_definitions,
        )
        if failed_members:
            await self._send_error_notice(
                source_message.guild,
                discord_text(
                    'nhmisc_achievements.achievement_grant_partially_failed_moderator_members_skipped',
                    id=interaction.user.id,
                    failed_members=failed_members,
                ),
                ping=False,
            )
        await self._finish_action_interaction(
            interaction,
            view,
            discord_text('nhmisc_achievements.users_could_not_be_updated', failed_members=failed_members) if failed_members else "",
            discord_text('nhmisc_achievements.the_moderation_log_could_not_be_sent')
            if not moderation_log_delivered
            else "",
            discord_text('nhmisc_achievements.the_congratulations_message_could_not_be_sent')
            if not congratulations_published
            else "",
        )

    @commands.group(name="achievement", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc_achievements.help.achievement')
    async def achievement(self, ctx: commands.Context) -> None:
        embed = discord.Embed(
            title=discord_text('nhmisc_achievements.achievements_2'),
            description=(
                discord_text(
                    'nhmisc_achievements.view_profiles_with_achievements_or_apps_view',
                    clean_prefix=ctx.clean_prefix,
                )
            ),
        )
        embed.add_field(
            name=discord_text('nhmisc.commands'),
            value=self._format_direct_commands(ctx),
            inline=False,
        )
        await send_reply(
            ctx, embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @achievement.command(name="proof")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc_achievements.help.achievement_proof')
    async def achievement_proof(
        self,
        ctx: commands.Context,
        message_link: str,
    ) -> None:
        self._require_private_achievement_channel(ctx)
        if not await self._achievement_store.is_bootstrapped(ctx.guild.id):
            raise commands.UserFeedbackCheckFailure(
                discord_text(
                    'nhmisc_achievements.achievement_data_is_still_initializing_run_rolesync_2',
                    clean_prefix=ctx.clean_prefix,
                )
            )
        source_message = await self._resolve_gate_proof_message_link(
            ctx,
            message_link,
        )

        try:
            view = await self._build_gate_proof_batch_view(
                ctx.guild,
                source_message,
                ctx.author.id,
            )
        except ValueError as error:
            from .achievement_views import GateProofBatchFallbackView

            view = GateProofBatchFallbackView(
                self,
                source_message,
                ctx.author.id,
                str(error),
            )
            view.message = await send_private_reply(
                ctx, content=discord_text('nhmisc_achievements.gate_proof_batch_failed_2', error=error),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        if view is None:
            try:
                view = await self._build_normal_gate_proof_view(
                    ctx.guild,
                    source_message,
                    ctx.author.id,
                )
            except ValueError as error:
                raise commands.UserFeedbackCheckFailure(str(error)) from error
        view.message = await send_private_reply(
            ctx, embed=view.render_embed(),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _resolve_gate_proof_message_link(
        self,
        ctx: commands.Context,
        value: str,
    ) -> discord.Message:
        match = MESSAGE_LINK_PATTERN.fullmatch(value)
        if match is None or int(match.group(1)) != ctx.guild.id:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.the_proof_message_link_must_be_from')
            )
        channel_id = int(match.group(2))
        message_id = int(match.group(3))
        channel = ctx.guild.get_channel_or_thread(channel_id)
        if channel is None:
            try:
                channel = await for_bot(ctx.bot).run(Priority.REPLY, ctx.guild.fetch_channel, channel_id)
            except (discord.NotFound, discord.Forbidden) as error:
                raise commands.UserFeedbackCheckFailure(
                    discord_text('nhmisc_achievements.the_proof_message_channel_is_unavailable')
                ) from error
        fetch_message = getattr(channel, "fetch_message", None)
        if not callable(fetch_message):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.the_proof_message_channel_is_unavailable')
            )
        try:
            return await for_bot(ctx.bot).run(Priority.REPLY, fetch_message, message_id)
        except (discord.NotFound, discord.Forbidden) as error:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.the_proof_message_is_unavailable')
            ) from error

    @achievement.command(name="create")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc_achievements.help.achievement_create')
    async def achievement_create(
        self, ctx: commands.Context, *, display_name: str
    ) -> None:
        if not await self._achievement_store.is_bootstrapped(ctx.guild.id):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.achievement_data_is_still_initializing_run_p')
            )
        try:
            definition = await self._achievement_store.create_boolean_definition(
                ctx.guild.id,
                display_name,
            )
        except ValueError as error:
            raise commands.UserFeedbackCheckFailure(str(error)) from error
        await send_reply(ctx, discord_text('nhmisc_achievements.created_achievement', definition_display_name=definition.display_name))
        await self._send_moderation_log(
            ctx.guild,
            discord_text(
                'nhmisc_achievements.achievement_created_moderator_achievement_key',
                id=ctx.author.id,
                definition_display_name=definition.display_name,
                key=definition.key,
            ),
        )

    def _require_private_achievement_channel(self, ctx: commands.Context) -> None:
        if self._channel_is_public(ctx):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.achievement_administration_is_unavailable_in_this_channel')
            )

    @achievement.command(name="list")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc_achievements.help.achievement_list')
    async def achievement_list(self, ctx: commands.Context) -> None:
        self._require_private_achievement_channel(ctx)
        if not await self._achievement_store.is_bootstrapped(ctx.guild.id):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.achievement_data_is_still_initializing_run_p')
            )
        definitions = await self._achievement_store.list_definitions(ctx.guild.id)
        if not definitions:
            await send_private_reply(ctx, discord_text('nhmisc_achievements.no_achievements_are_configured'))
            return
        embed = discord.Embed(title=discord_text('nhmisc_achievements.achievements_2'))
        for definition in definitions:
            role = (
                f"<@&{definition.role_id}>"
                if definition.role_id is not None
                else discord_text('nhmisc_achievements.no_discord_role')
            )
            embed.add_field(
                name=definition.display_name,
                value=discord_text('nhmisc_achievements.key_role', key=definition.key, role=role),
                inline=False,
            )
        await send_private_reply(
            ctx, embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @achievement.command(name="missingproofs")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc_achievements.help.achievement_missingproofs')
    async def achievement_missingproofs(self, ctx: commands.Context) -> None:
        self._require_private_achievement_export_channel(ctx)
        if not await self._achievement_store.is_bootstrapped(ctx.guild.id):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.achievement_data_is_still_initializing_run_p')
            )
        try:
            require(self.bot, "members")
        except GatewayCapabilityUnavailable as error:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.missing_proofs_export_requires_the_server_members')
            ) from error
        members, member_issue = await self._resolve_guild_members(ctx.guild)
        if members is None:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.the_member_cache_is_incomplete_run_p', member_issue=member_issue)
            )

        missing_by_user = (
            await self._achievement_store.list_missing_stargate_proofs(ctx.guild.id)
        )
        affected = []
        for index, member in enumerate(members, 1):
            if not member.bot and member.id in missing_by_user:
                user = ExportMember(member.id, member.name, member.display_name)
                affected.append((user, missing_by_user[member.id]))
            if index % MEMBER_BATCH_SIZE == 0:
                await asyncio.sleep(0)
        if not affected:
            await send_private_reply(ctx, discord_text('nhmisc_achievements.all_current_gate_holders_have_proofs_for'))
            return

        await asyncio.to_thread(
            affected.sort,
            key=lambda item: (-len(item[1]), item[0].display_name.casefold(), item[0].user_id),
        )
        try:
            payload = await asyncio.to_thread(
                build_csv_export,
                ("user_id", "username", "display_name", "missing_gates"),
                (
                    (user.user_id, user.username, user.display_name, ", ".join(map(str, gates)))
                    for user, gates in affected
                ),
                ctx.guild.filesize_limit,
                "missing-stargate-proofs",
            )
        except ExportTooLarge:
            await send_reply(ctx, discord_text('nhmisc.export_is_too_large_to_upload'))
            return

        preview = affected[:20]
        embed = discord.Embed(
            title=discord_text('nhmisc_achievements.missing_stargate_proofs'),
            description="\n".join(
                discord_text('nhmisc_achievements.gates', member_id=user.user_id, map=', '.join(map(str, missing_gates)))
                for user, missing_gates in preview
            ),
        )
        embed.add_field(
            name=discord_text('nhmisc_achievements.summary'),
            value=(
                discord_text(
                    'nhmisc_achievements.affected_members_missing_proofs',
                    affected_count=len(affected),
                    sum=sum((len(gates) for _, gates in affected)),
                )
            ),
            inline=False,
        )
        embed.set_footer(text=discord_text('nhmisc_achievements.complete_report_attached'))
        await send_private_reply(
            ctx, embed=embed,
            file=discord.File(io.BytesIO(payload.data), filename=payload.filename),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @achievement.command(name="rename")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc_achievements.help.achievement_rename')
    async def achievement_rename(
        self,
        ctx: commands.Context,
        achievement_key: str,
        *,
        display_name: str,
    ) -> None:
        self._require_private_achievement_channel(ctx)
        if not await self._achievement_store.is_bootstrapped(ctx.guild.id):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.achievement_data_is_still_initializing_run_p')
            )
        try:
            definition = await self._achievement_store.rename_definition(
                ctx.guild.id,
                achievement_key,
                display_name,
            )
        except (LookupError, ValueError) as error:
            raise commands.UserFeedbackCheckFailure(str(error)) from error
        await send_private_reply(
            ctx, discord_text(
                'nhmisc_achievements.renamed_achievement_to',
                key=definition.key,
                definition_display_name=definition.display_name,
            )
        )
        await self._send_moderation_log(
            ctx.guild,
            discord_text(
                'nhmisc_achievements.achievement_renamed_moderator_key_new_name',
                id=ctx.author.id,
                key=definition.key,
                definition_display_name=definition.display_name,
            ),
        )

    @achievement.command(name="delete", aliases=("del",))
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc_achievements.help.achievement_delete')
    async def achievement_delete(
        self,
        ctx: commands.Context,
        achievement_key: str,
    ) -> None:
        self._require_private_achievement_channel(ctx)
        if not await self._achievement_store.is_bootstrapped(ctx.guild.id):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.achievement_data_is_still_initializing_run_p')
            )
        try:
            preview = await self._achievement_store.prepare_definition_deletion(
                ctx.guild.id,
                achievement_key,
            )
        except (LookupError, ValueError) as error:
            raise commands.UserFeedbackCheckFailure(str(error)) from error
        from .achievement_views import AchievementDeleteView

        view = AchievementDeleteView(self, ctx.author.id, preview)
        view.message = await send_private_reply(
            ctx, embed=view.render_embed(),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _confirm_achievement_delete(
        self,
        interaction: discord.Interaction,
        view,
    ) -> None:
        await interaction.response.defer()
        try:
            deleted = await self._achievement_store.delete_definition(
                interaction.guild.id,
                view.preview.definition.key,
                expected_award_count=view.preview.award_count,
            )
        except (LookupError, RuntimeError, ValueError) as error:
            await interaction.edit_original_response(
                embed=view.render_embed(notice=str(error)),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        log_delivered = await self._send_moderation_log(
            interaction.guild,
            discord_text(
                'nhmisc_achievements.achievement_deleted_moderator_achievement_key_awards_deleted',
                id=interaction.user.id,
                display_name=deleted.definition.display_name,
                key=deleted.definition.key,
                award_count=deleted.award_count,
            ),
            log_failure=False,
        )
        await self._finish_action_interaction(
            interaction,
            view,
            discord_text('nhmisc_achievements.the_achievement_was_deleted_but_the_moderation')
            if not log_delivered
            else "",
        )

    @achievement.group(name="role", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc_achievements.help.achievement_role')
    async def achievement_role(self, ctx: commands.Context) -> None:
        embed = discord.Embed(
            title=discord_text('nhmisc_achievements.achievement_roles'),
            description=discord_text('nhmisc_achievements.manage_optional_discord_role_bindings_for_achievements'),
        )
        embed.add_field(
            name=discord_text('nhmisc.commands'),
            value=self._format_direct_commands(
                ctx,
                preferred_order=("bind", "unbind", "replace", "list"),
            ),
            inline=False,
        )
        await send_reply(
            ctx, embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @achievement_role.command(name="bind")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc_achievements.help.achievement_role_bind')
    async def achievement_role_bind(
        self, ctx: commands.Context, role: discord.Role
    ) -> None:
        if not await self._achievement_store.is_bootstrapped(ctx.guild.id):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.achievement_data_is_still_initializing_run_p')
            )
        if role.id in GATE_TIER_ROLE_IDS:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.gate_progression_roles_cannot_be_bound_as')
            )
        await require_role_below_member(self.bot, ctx.guild, ctx.author, role)
        definitions = await self._achievement_store.list_definitions(ctx.guild.id)
        if any(definition.role_id == role.id for definition in definitions):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.this_role_is_already_bound_to_an')
            )
        unbound = tuple(
            definition for definition in definitions if definition.role_id is None
        )
        if not unbound:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.there_are_no_unbound_achievements')
            )
        if len(unbound) > 25:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.there_are_too_many_unbound_achievements_for')
            )
        users_by_role = await self._role_analytics_users_with_roles(
            ctx.guild.id,
            (role.id,),
        )
        if users_by_role is None:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.role_analytics_is_not_ready_run_p')
            )
        from .achievement_views import AchievementRoleBindView

        view = AchievementRoleBindView(
            self,
            ctx.author.id,
            role,
            users_by_role[0],
            unbound,
        )
        view.message = await send_reply(
            ctx, embed=view.render_embed(),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _grant_achievements_to_member(
        self,
        source_message: discord.Message,
        member: discord.Member,
        definitions: tuple,
        projected_roles: tuple,
    ) -> tuple[tuple[str, ...], int, bool]:
        created_keys = []
        already_count = 0
        for definition in definitions:
            result = await self._achievement_store.grant_boolean(
                source_message.guild.id,
                member.id,
                definition.key,
                source_channel_id=source_message.channel.id,
                source_message_id=source_message.id,
            )
            if result.created:
                created_keys.append(definition.key)
            else:
                already_count += 1
        if not projected_roles:
            return tuple(created_keys), already_count, False
        new_roles = {definition.role_id for definition in definitions if definition.key in created_keys}
        added = []
        reason = discord_text('nhmisc_achievements.achievement_grant_from_message', source_message_id=source_message.id)
        try:
            for role in projected_roles:
                changed = await self._edit_achievement_roles(
                    source_message.guild, member, add_role_ids=(role.id,), reason=reason,
                )
                if changed and role.id in new_roles:
                    added.append(role)
        except (commands.UserFeedbackCheckFailure, discord.HTTPException):
            await self._achievement_store.revoke_booleans(
                source_message.guild.id,
                (member.id,),
                tuple(created_keys),
                source_message_id=source_message.id,
            )
            if not added:
                return (), already_count, True
            retained = await self._achievement_store.projected_role_ids(source_message.guild.id, member.id)
            for role in added:
                if role.id in retained:
                    continue
                try:
                    await for_bot(self.bot).run(Priority.BACKGROUND, member.remove_roles, role, reason=reason)
                except discord.HTTPException:
                    log.exception("Failed to undo achievement role %s for member %s", role.id, member.id)
            return (), already_count, True
        return tuple(created_keys), already_count, False

    async def _publish_achievement_grant_result(
        self,
        source_message: discord.Message,
        created_grants: tuple[tuple[int, tuple[str, ...]], ...],
        definitions: dict[str, AchievementDefinition],
    ) -> bool:
        lines = []
        for user_id, keys in created_grants:
            labels = []
            for key in keys:
                definition = definitions[key]
                labels.append(
                    f"<@&{definition.role_id}>"
                    if definition.role_id is not None
                    else definition.display_name
                )
            lines.append(f"<@{user_id}> {', '.join(labels)}")
        if not lines:
            return True
        try:
            await for_bot(self.bot).run_message(
                Priority.REPLY, source_message.channel.id, source_message.reply,
                discord_text('nhmisc_achievements.congratulations') + "\n".join(lines),
                allowed_mentions=discord.AllowedMentions(
                    users=True,
                    roles=False,
                    everyone=False,
                    replied_user=False,
                ),
            )
        except discord.HTTPException:
            log.exception(
                "Failed to publish achievement grant result for message %s",
                source_message.id,
            )
            return False
        return True

    async def _confirm_achievement_role_bind(self, interaction, view) -> None:
        await interaction.response.defer()
        definitions = await self._achievement_store.list_definitions(
            interaction.guild.id
        )
        selected = next(
            (
                definition
                for definition in definitions
                if definition.key == view.selected_key
                and definition.role_id is None
            ),
            None,
        )
        role_is_bound = any(
            definition.role_id == view.role.id for definition in definitions
        )
        if selected is None or role_is_bound:
            await interaction.edit_original_response(
                embed=view.render_embed(
                    notice=discord_text('nhmisc_achievements.achievement_configuration_changed_start_again')
                ),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        users_by_role = await self._role_analytics_users_with_roles(
            interaction.guild.id,
            (view.role.id,),
        )
        if users_by_role is None:
            await interaction.edit_original_response(
                embed=view.render_embed(notice=discord_text('nhmisc_achievements.role_analytics_is_not_ready')),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if users_by_role[0] != view.holder_ids:
            view.holder_ids = users_by_role[0]
            await interaction.edit_original_response(
                embed=view.render_embed(
                    notice=discord_text('nhmisc_achievements.role_holders_changed_review_the_plan_again')
                ),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        # The moderator's roles can change while the review is open
        try:
            await require_role_below_member(
                self.bot, interaction.guild, interaction.user, view.role
            )
        except commands.UserFeedbackCheckFailure as error:
            await interaction.edit_original_response(
                embed=view.render_embed(notice=str(error)),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        result = await self._achievement_store.bind_role(
            interaction.guild.id,
            selected.key,
            role_id=view.role.id,
            user_ids=view.holder_ids,
        )
        log_delivered = await self._send_moderation_log(
            interaction.guild,
            discord_text(
                'nhmisc_achievements.achievement_role_bound_moderator_achievement_role_imported',
                id=interaction.user.id,
                display_name=result.definition.display_name,
                key=result.definition.key,
                mention=view.role.mention,
                imported_count=result.imported_count,
            ),
            log_failure=False,
        )
        await self._finish_action_interaction(
            interaction,
            view,
            discord_text('nhmisc_achievements.the_role_was_bound_but_the_moderation')
            if not log_delivered
            else "",
        )
        await self._reconcile_achievement_roles_for_guild(interaction.guild)

    @achievement_role.command(name="unbind")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc_achievements.help.achievement_role_unbind')
    async def achievement_role_unbind(
        self, ctx: commands.Context, role: discord.Role
    ) -> None:
        if not await self._achievement_store.is_bootstrapped(ctx.guild.id):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.achievement_data_is_still_initializing_run_p')
            )
        try:
            definition = await self._achievement_store.unbind_role(
                ctx.guild.id,
                role.id,
            )
        except LookupError as error:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.this_role_is_not_bound_to_an')
            ) from error
        await send_reply(
            ctx, discord_text(
                'nhmisc_achievements.stopped_tracking_for',
                role_mention=role.mention,
                definition_display_name=definition.display_name,
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await self._send_moderation_log(
            ctx.guild,
            discord_text(
                'nhmisc_achievements.achievement_role_unbound_moderator_achievement_role',
                id=ctx.author.id,
                definition_display_name=definition.display_name,
                key=definition.key,
                role_mention=role.mention,
            ),
        )

    @achievement_role.command(name="replace")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc_achievements.help.achievement_role_replace')
    async def achievement_role_replace(
        self,
        ctx: commands.Context,
        old_role: discord.Role,
        new_role: discord.Role,
    ) -> None:
        if not await self._achievement_store.is_bootstrapped(ctx.guild.id):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.achievement_data_is_still_initializing_run_p')
            )
        if old_role.id == new_role.id:
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc_achievements.choose_two_different_roles'))
        if new_role.id in GATE_TIER_ROLE_IDS:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.gate_progression_roles_cannot_be_bound_as')
            )
        await require_role_below_member(self.bot, ctx.guild, ctx.author, new_role)
        definitions = await self._achievement_store.list_definitions(ctx.guild.id)
        definition = next(
            (
                item for item in definitions if item.role_id == old_role.id
            ),
            None,
        )
        if definition is None:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.the_old_role_is_not_bound_to')
            )
        if any(item.role_id == new_role.id for item in definitions):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.the_new_role_is_already_bound_to')
            )
        users_by_role = await self._role_analytics_users_with_roles(
            ctx.guild.id,
            (old_role.id, new_role.id),
        )
        if users_by_role is None:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.role_analytics_is_not_ready_run_p')
            )
        stored_holder_ids = tuple(
            await self._achievement_store.projected_users_for_boolean(
                ctx.guild.id,
                definition.key,
            )
        )
        from .achievement_views import AchievementRoleReplaceView

        view = AchievementRoleReplaceView(
            self,
            ctx.author.id,
            definition,
            old_role,
            new_role,
            stored_holder_ids=stored_holder_ids,
            old_holder_ids=users_by_role[0],
            new_holder_ids=users_by_role[1],
        )
        view.message = await send_reply(
            ctx, embed=view.render_embed(),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _confirm_achievement_role_replace(
        self,
        interaction: discord.Interaction,
        view,
        *,
        remove_old: bool,
    ) -> None:
        await interaction.response.defer()
        definitions = await self._achievement_store.list_definitions(
            interaction.guild.id
        )
        current_definition = next(
            (
                definition
                for definition in definitions
                if definition.key == view.definition.key
            ),
            None,
        )
        new_role_is_bound = any(
            definition.role_id == view.new_role.id for definition in definitions
        )
        if current_definition != view.definition or new_role_is_bound:
            await interaction.edit_original_response(
                embed=view.render_embed(
                    notice=discord_text('nhmisc_achievements.achievement_configuration_changed_start_again')
                ),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        users_by_role = await self._role_analytics_users_with_roles(
            interaction.guild.id,
            (view.old_role.id, view.new_role.id),
        )
        if users_by_role is None:
            await interaction.edit_original_response(
                embed=view.render_embed(notice=discord_text('nhmisc_achievements.role_analytics_is_not_ready')),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if users_by_role != (view.old_holder_ids, view.new_holder_ids):
            view.old_holder_ids, view.new_holder_ids = users_by_role
            await interaction.edit_original_response(
                embed=view.render_embed(
                    notice=discord_text('nhmisc_achievements.role_holders_changed_review_the_plan_again')
                ),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        if (
            interaction.guild.get_role(view.old_role.id) is None
            or interaction.guild.get_role(view.new_role.id) is None
        ):
            await interaction.edit_original_response(
                embed=view.render_embed(
                    notice=discord_text('nhmisc_achievements.a_reviewed_role_no_longer_exists_start')
                ),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        # The moderator's roles can change while the review is open
        try:
            await require_role_below_member(
                self.bot, interaction.guild, interaction.user, view.new_role
            )
        except commands.UserFeedbackCheckFailure as error:
            await interaction.edit_original_response(
                embed=view.render_embed(notice=str(error)),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        replacement_holder_ids = tuple(
            sorted(set(view.old_holder_ids) | set(view.new_holder_ids))
        )
        try:
            result = await self._achievement_store.replace_role(
                interaction.guild.id,
                achievement_key=view.definition.key,
                old_role_id=view.old_role.id,
                new_role_id=view.new_role.id,
                user_ids=replacement_holder_ids,
            )
        except (LookupError, ValueError):
            await interaction.edit_original_response(
                embed=view.render_embed(
                    notice=discord_text('nhmisc_achievements.achievement_configuration_changed_start_again')
                ),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        projected_user_ids = set(
            await self._achievement_store.projected_users_for_boolean(
                interaction.guild.id,
                result.definition.key,
            )
        )
        old_holder_ids = set(view.old_holder_ids)
        new_holder_ids = set(view.new_holder_ids)
        affected_user_ids = projected_user_ids | (
            old_holder_ids if remove_old else set()
        )
        changed_members = 0
        skipped_members = 0
        for user_id in sorted(affected_user_ids):
            add_role_ids = (
                (view.new_role.id,)
                if user_id in projected_user_ids and user_id not in new_holder_ids
                else ()
            )
            remove_role_ids = (
                (view.old_role.id,)
                if remove_old and user_id in old_holder_ids
                else ()
            )
            if not add_role_ids and not remove_role_ids:
                continue
            member = interaction.guild.get_member(user_id)
            try:
                if member is None:
                    member = await for_bot(self.bot).run(
                        Priority.BACKGROUND, interaction.guild.fetch_member, user_id,
                    )
                await self._edit_achievement_roles(
                    interaction.guild,
                    member,
                    add_role_ids=add_role_ids,
                    remove_role_ids=remove_role_ids,
                    reason=discord_text('nhmisc_achievements.replace_achievement_role_by', id=interaction.user.id),
                )
                changed_members += 1
            except commands.UserFeedbackCheckFailure:
                skipped_members += 1
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                skipped_members += 1

        mode = discord_text('nhmisc_achievements.move_members') if remove_old else discord_text('nhmisc_achievements.keep_old_role')
        moderation_log_delivered = await self._send_moderation_log(
            interaction.guild,
            discord_text(
                'nhmisc_achievements.achievement_role_replaced_moderator_achievement_old_role',
                id=interaction.user.id,
                display_name=result.definition.display_name,
                key=result.definition.key,
                mention=view.old_role.mention,
                mention_2=view.new_role.mention,
                mode=mode,
                imported_count=result.imported_count,
                changed_members=changed_members,
                skipped_members=skipped_members,
            ),
            log_failure=False,
        )
        if skipped_members:
            await self._send_error_notice(
                interaction.guild,
                discord_text(
                    'nhmisc_achievements.achievement_role_replacement_partially_failed_achievement_members',
                    key=result.definition.key,
                    skipped_members=skipped_members,
                ),
                ping=False,
            )
        await self._finish_action_interaction(
            interaction,
            view,
            discord_text('nhmisc_achievements.members_could_not_be_updated', skipped_members=skipped_members)
            if skipped_members
            else "",
            discord_text('nhmisc_achievements.the_moderation_log_could_not_be_sent')
            if not moderation_log_delivered
            else "",
        )

    @achievement_role.command(name="list")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc_achievements.help.achievement_role_list')
    async def achievement_role_list(self, ctx: commands.Context) -> None:
        if not await self._achievement_store.is_bootstrapped(ctx.guild.id):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.achievement_data_is_still_initializing_run_p')
            )
        definitions = await self._achievement_store.list_definitions(ctx.guild.id)
        lines = [
            f"<@&{definition.role_id}> {definition.display_name}"
            for definition in definitions
            if definition.role_id is not None
        ]
        await send_reply(
            ctx, "\n".join(lines) if lines else discord_text('nhmisc_achievements.no_achievement_roles_are_configured'),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @achievement.command(name="revoke")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc_achievements.help.achievement_revoke')
    async def achievement_revoke(
        self,
        ctx: commands.Context,
        *members: discord.Member,
    ) -> None:
        unique_members = tuple({member.id: member for member in members}.values())
        if not unique_members:
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc_achievements.mention_at_least_one_user'))
        if len(unique_members) > MAX_ACHIEVEMENT_RECIPIENTS:
            raise commands.UserFeedbackCheckFailure(
                discord_text(
                    'nhmisc_achievements.select_at_most_users',
                    MAX_ACHIEVEMENT_RECIPIENTS=MAX_ACHIEVEMENT_RECIPIENTS,
                )
            )
        if not await self._achievement_store.is_bootstrapped(ctx.guild.id):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.achievement_data_is_still_initializing_run_rolesync')
            )
        shared_keys = set(
            await self._achievement_store.shared_boolean_keys(
                ctx.guild.id,
                tuple(member.id for member in unique_members),
            )
        )
        catalog = await self._achievement_store.list_definitions(ctx.guild.id)
        definitions = tuple(
            definition
            for definition in catalog
            if definition.revocable and definition.key in shared_keys
        )
        if not definitions:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.the_selected_users_have_no_shared_revocable')
            )
        from .achievement_views import AchievementRevokeView

        view = AchievementRevokeView(
            self,
            ctx.author.id,
            unique_members,
            definitions,
        )
        view.message = await send_reply(
            ctx, embed=view.render_embed(),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _confirm_achievement_revoke(self, interaction, view) -> None:
        await interaction.response.defer()
        shared_keys = set(
            await self._achievement_store.shared_boolean_keys(
                interaction.guild.id,
                tuple(member.id for member in view.members),
            )
        )
        if not view.selected_keys or not view.selected_keys <= shared_keys:
            await interaction.edit_original_response(
                embed=view.render_embed(
                    notice=discord_text('nhmisc_achievements.achievement_ownership_changed_start_the_command_again')
                ),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        selected_definitions = tuple(
            definition
            for definition in view.definitions
            if definition.key in view.selected_keys
        )
        current_definitions = {
            definition.key: definition
            for definition in await self._achievement_store.list_definitions(
                interaction.guild.id
            )
        }
        if any(
            current_definitions.get(definition.key) != definition
            for definition in selected_definitions
        ):
            await interaction.edit_original_response(
                embed=view.render_embed(
                    notice=discord_text('nhmisc_achievements.achievement_configuration_changed_start_again')
                ),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        try:
            projected_roles = self._validate_achievement_role_projection(
                interaction.guild,
                selected_definitions,
            )
        except commands.UserFeedbackCheckFailure as error:
            await interaction.edit_original_response(
                embed=view.render_embed(notice=str(error)),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        achievement_keys = tuple(
            definition.key for definition in selected_definitions
        )
        revoked_count = 0
        failed_members = 0
        for member in view.members:
            revoked_count += await self._achievement_store.revoke_booleans(
                interaction.guild.id,
                (member.id,),
                achievement_keys,
            )
            if not projected_roles:
                continue
            retained = await self._achievement_store.projected_role_ids(interaction.guild.id, member.id)
            role_ids = tuple(role.id for role in projected_roles if role.id not in retained)
            try:
                if role_ids:
                    await self._edit_achievement_roles(
                        interaction.guild,
                        member,
                        remove_role_ids=role_ids,
                        reason=discord_text('nhmisc_achievements.achievement_revocation_by', id=interaction.user.id),
                    )
            except (discord.Forbidden, discord.HTTPException):
                failed_members += 1
                continue
        moderation_log_delivered = True
        if revoked_count:
            achievements = ", ".join(
                f"{definition.display_name} (`{definition.key}`)"
                for definition in selected_definitions
            )
            members = ", ".join(f"<@{member.id}>" for member in view.members)
            moderation_log_delivered = await self._send_moderation_log(
                interaction.guild,
                discord_text(
                    'nhmisc_achievements.achievements_revoked_moderator_members_achievements_awards_revoked',
                    id=interaction.user.id,
                    members=members,
                    achievements=achievements,
                    revoked_count=revoked_count,
                ),
                log_failure=False,
            )
        if failed_members:
            await self._send_error_notice(
                interaction.guild,
                discord_text(
                    'nhmisc_achievements.achievement_revoke_partially_failed_moderator_members_with',
                    id=interaction.user.id,
                    failed_members=failed_members,
                ),
                ping=False,
            )
        await self._finish_action_interaction(
            interaction,
            view,
            discord_text('nhmisc_achievements.users_could_not_be_updated', failed_members=failed_members) if failed_members else "",
            discord_text('nhmisc_achievements.the_moderation_log_could_not_be_sent')
            if not moderation_log_delivered
            else "",
        )

    @staticmethod
    def _validate_achievement_role_projection(
        guild: discord.Guild,
        definitions: tuple,
    ) -> tuple:
        role_ids = tuple(
            definition.role_id
            for definition in definitions
            if definition.role_id is not None
        )
        if not role_ids:
            return ()
        bot_member = guild.me
        permissions = getattr(bot_member, "guild_permissions", None)
        if bot_member is None or not permissions or not permissions.manage_roles:
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc_achievements.i_need_manage_roles_permission'))
        roles = tuple(guild.get_role(role_id) for role_id in role_ids)
        if any(
            role is None
            or role.managed
            or role.position >= bot_member.top_role.position
            for role in roles
        ):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.achievement_roles_are_configured_incorrectly')
            )
        return roles

    async def _edit_achievement_roles(
        self,
        guild: discord.Guild,
        member: discord.Member,
        *,
        add_role_ids: tuple[int, ...] = (),
        remove_role_ids: tuple[int, ...] = (),
        reason: str,
    ) -> bool:
        # REST member snapshots may be stale by the time the scheduler admits the write.
        # Only send one targeted change per request, never a replacement role list.
        current = {role.id for role in member.roles}
        remove_ids = set(remove_role_ids)
        additions = [
            guild.get_role(role_id) for role_id in dict.fromkeys(add_role_ids)
            if role_id not in current and role_id not in remove_ids
        ]
        removals = [guild.get_role(role_id) for role_id in sorted(remove_ids & current)]
        if any(role is None or role.id == guild.default_role.id for role in additions + removals):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.achievement_roles_are_configured_incorrectly')
            )
        gate = for_bot(self.bot)
        for role in additions:
            await gate.run(Priority.BACKGROUND, member.add_roles, role, reason=reason)
        for role in removals:
            await gate.run(Priority.BACKGROUND, member.remove_roles, role, reason=reason)
        return bool(additions or removals)

    def _format_active_rolesync(self, guild_id: int) -> str | None:
        service = getattr(self, "_role_analytics", None)
        formatter = getattr(service, "format_sync_progress", None)
        if not callable(formatter):
            return None
        progress = formatter(guild_id)
        return progress if isinstance(progress, str) and progress else None

    async def _watch_rolesync_progress(
        self, guild_id: int, status_message: object
    ) -> None:
        edit = getattr(status_message, "edit", None)
        if not callable(edit):
            return
        last_rendered: str | None = None
        while True:
            await asyncio.sleep(ROLESYNC_PROGRESS_UPDATE_SECONDS)
            progress = self._format_active_rolesync(guild_id)
            if not progress:
                continue
            rendered = discord_text('nhmisc_role_analytics.role_synchronization_in_progress', progress=progress)
            if rendered == last_rendered:
                continue
            try:
                await for_bot(self.bot).run(Priority.BACKGROUND, edit, content=rendered)
            except discord.HTTPException:
                return
            last_rendered = rendered

    @commands.group(name="rolesync", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc_role_analytics.help.rolesync')
    async def rolesync(self, ctx: commands.Context) -> None:
        if self._role_analytics.is_syncing(ctx.guild.id):
            progress = self._format_active_rolesync(ctx.guild.id)
            detail = f": {progress}" if progress else ""
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_role_analytics.role_synchronization_is_already_running', detail=detail)
            )
        status_message = await send_reply(ctx, discord_text('nhmisc_role_analytics.role_synchronization_started'))
        progress_task = asyncio.create_task(
            self._watch_rolesync_progress(ctx.guild.id, status_message)
        )
        try:
            result = await self._role_analytics.sync_guild(ctx.guild, manual=True)
        except SyncAlreadyRunningError as error:
            progress = self._format_active_rolesync(ctx.guild.id)
            detail = f": {progress}" if progress else ""
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_role_analytics.role_synchronization_is_already_running', detail=detail)
            ) from error
        except MemberIntentRequiredError as error:
            log.warning("Role synchronization unavailable for guild %s: %s", ctx.guild.id, error)
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_role_analytics.role_synchronization_cannot_run_because', error=error)
            ) from error
        except MemberCacheUnavailableError as error:
            log.warning("Role synchronization unavailable for guild %s: %s", ctx.guild.id, error)
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_role_analytics.role_synchronization_failed', error=error)
            ) from error
        except FullMemberRequestCooldownError as error:
            log.warning("Role synchronization unavailable for guild %s: %s", ctx.guild.id, error)
            retry_seconds = max(1, math.ceil(error.retry_after))
            raise commands.UserFeedbackCheckFailure(
                discord_text(
                    'nhmisc_role_analytics.role_synchronization_is_on_cooldown_try_again',
                    retry_seconds=retry_seconds,
                )
            ) from error
        except Exception as error:
            log.exception("Role synchronization failed for guild %s", ctx.guild.id)
            await self.report_operational_error(
                guild_id=ctx.guild.id,
                source="NHMisc",
                action="synchronize role analytics",
                error=error,
                channel_id=ctx.channel.id,
                message_id=ctx.message.id,
            )
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_role_analytics.role_synchronization_failed_2')
            ) from error
        finally:
            progress_task.cancel()
            await asyncio.gather(progress_task, return_exceptions=True)

        if await self._achievement_store.is_bootstrapped(ctx.guild.id):
            await self._reconcile_achievement_roles_for_guild(ctx.guild)

        await send_reply(
            ctx, discord_text(
                'nhmisc_role_analytics.role_synchronization_complete_members_role_memberships_in',
                member_count=result.member_count,
                membership_count=result.membership_count,
                elapsed_seconds=result.elapsed_seconds,
            )
        )

    async def _send_rolesync_reply(self, ctx, *args, **kwargs):
        async def check_owner(_member):
            await self._require_rolesync_error_channel(ctx)

        await send_private_reply(ctx, *args, check_member=check_owner, **kwargs)

    async def _upload_achievement_sync_backup(
        self,
        ctx: commands.Context,
        snapshot: DiscordRoleSnapshot,
    ) -> None:
        guild = ctx.guild
        database_bytes = await self._achievement_store.backup_database()
        holder_ids = {
            user_id for user_ids in snapshot.role_holders.values() for user_id in user_ids
        }
        user_names = {}
        for index, user_id in enumerate(holder_ids, 1):
            member = guild.get_member(user_id)
            if member is None:
                raise commands.UserFeedbackCheckFailure(
                    discord_text('nhmisc_role_analytics.discord_member_cache_changed_run_p_rolesync')
                )
            user_names[user_id] = (member.name, member.display_name)
            if index % MEMBER_BATCH_SIZE == 0:
                await asyncio.sleep(0)
        discord_roles_bytes = await asyncio.to_thread(
            build_discord_role_backup,
            guild_id=guild.id,
            snapshot_at=snapshot.snapshot_at,
            cached_member_count=snapshot.cached_member_count,
            reported_member_count=snapshot.reported_member_count,
            role_holders=snapshot.role_holders,
            user_names=user_names,
        )
        artifacts = (
            ("database.sqlite3", database_bytes),
            ("discord-roles.jsonl.gz", discord_roles_bytes),
        )
        if any(len(data) > guild.filesize_limit for _name, data in artifacts):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_role_analytics.achievement_synchronization_backup_is_too_large_to')
            )

        backup_id = uuid4().hex
        database_hash = (await asyncio.to_thread(hashlib.sha256, database_bytes)).hexdigest()
        discord_roles_hash = (await asyncio.to_thread(hashlib.sha256, discord_roles_bytes)).hexdigest()
        files = [
            discord.File(
                io.BytesIO(data),
                filename=f"achievement-sync-{backup_id}-{name}",
            )
            for name, data in artifacts
        ]
        try:
            await self._send_rolesync_reply(
                ctx,
                discord_text(
                    'nhmisc_role_analytics.achievement_synchronization_backup_database_sha_256_discord',
                    database_hash=database_hash,
                    discord_roles_hash=discord_roles_hash,
                ),
                files=files,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.Forbidden, discord.HTTPException) as error:
            log.exception(
                "Failed to upload achievement synchronization backup for guild %s",
                guild.id,
            )
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_role_analytics.could_not_upload_the_achievement_synchronization_backup')
            ) from error

    async def _achievement_discord_sync_summary(
        self,
        guild_id: int,
        snapshot: DiscordRoleSnapshot,
        *,
        bootstrapped: bool,
    ) -> str:
        if not bootstrapped:
            return snapshot.render_initialization_summary()
        stored_gate_tiers = await self._achievement_store.list_gate_projections(
            guild_id
        )
        stored_boolean_users = {
            key: await self._achievement_store.active_users_for_boolean(
                guild_id, key
            )
            for key in snapshot.boolean_users
        }
        plan = await asyncio.to_thread(
            build_discord_priority_plan,
            snapshot,
            stored_gate_tiers=stored_gate_tiers,
            stored_boolean_users=stored_boolean_users,
        )
        return plan.render_summary()

    async def _wait_for_achievement_sync_confirmation(
        self,
        *,
        guild_id: int,
        channel: discord.TextChannel,
        moderator_id: int,
    ) -> bool:
        def confirmation_check(message: discord.Message) -> bool:
            return (
                message.guild is not None
                and message.guild.id == guild_id
                and message.channel.id == channel.id
                and message.author.id == moderator_id
                and message.content.strip().lower() == ACHIEVEMENT_SYNC_CONFIRMATION
            )

        try:
            await self.bot.wait_for(
                "message",
                check=confirmation_check,
                timeout=300,
            )
        except TimeoutError:
            await self._support.send_log_message(
                channel,
                discord_text('nhmisc_achievements.achievement_synchronization_confirmation_expired'),
            )
            return False
        return True

    async def _apply_achievement_discord_snapshot(
        self,
        guild_id: int,
        snapshot: DiscordRoleSnapshot,
        *,
        bootstrapped: bool,
    ) -> str | None:
        if bootstrapped:
            result = await self._achievement_store.apply_discord_snapshot(
                guild_id,
                gate_tiers=snapshot.gate_tiers,
                boolean_users=snapshot.boolean_users,
            )
            return (
                discord_text(
                    'nhmisc_achievements.achievement_synchronization_complete_users_changed_gate_users',
                    changed_users=result.changed_users,
                    gate_users_changed=result.gate_users_changed,
                    boolean_grants=result.boolean_grants,
                    boolean_revocations=result.boolean_revocations,
                )
            )

        created = await self._achievement_store.bootstrap_guild(
            guild_id,
            gate_tiers=snapshot.gate_tiers,
            boolean_definitions=(SOLO_GATER_DEFINITION,),
            boolean_users=snapshot.boolean_users,
        )
        if not created:
            return None
        return (
            discord_text(
                'nhmisc_achievements.achievement_initialization_complete_gate_holders_solo_gater',
                gate_tiers_count=len(snapshot.gate_tiers),
                get_count=len(snapshot.boolean_users.get(SOLO_GATER_KEY, ())),
            )
        )

    @rolesync.command(name="discord")
    @commands.guild_only()
    @commands.is_owner()
    @message_doc('nhmisc_achievements.help.rolesync_discord')
    async def rolesync_discord(self, ctx: commands.Context) -> None:
        guild_id = ctx.guild.id
        if guild_id in self._achievement_syncing_guilds:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.achievement_synchronization_is_already_awaiting_confirmation')
            )
        error_channel = await self._require_rolesync_error_channel(ctx)
        self._achievement_syncing_guilds.add(guild_id)
        try:
            snapshot = await self._achievement_discord_snapshot(ctx.guild)
            if snapshot is None:
                await send_reply(
                    ctx, discord_text('nhmisc_achievements.role_analytics_is_not_ready_run_p_2')
                )
                return

            bootstrapped = await self._achievement_store.is_bootstrapped(guild_id)
            summary = await self._achievement_discord_sync_summary(
                guild_id,
                snapshot,
                bootstrapped=bootstrapped,
            )
            await self._upload_achievement_sync_backup(ctx, snapshot)
            try:
                await self._send_rolesync_reply(ctx, summary, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException as error:
                raise commands.UserFeedbackCheckFailure(
                    discord_text('nhmisc_achievements.could_not_publish_the_synchronization_plan')
                ) from error

            confirmed = await self._wait_for_achievement_sync_confirmation(
                guild_id=guild_id,
                channel=error_channel,
                moderator_id=ctx.author.id,
            )
            if not confirmed:
                return

            await self._require_rolesync_error_channel(ctx)
            fresh_snapshot = await self._achievement_discord_snapshot(ctx.guild)
            if fresh_snapshot != snapshot:
                await self._support.send_log_message(
                    error_channel,
                    discord_text('nhmisc_achievements.role_analytics_changed_run_p_rolesync_discord'),
                )
                return

            fresh_bootstrapped = await self._achievement_store.is_bootstrapped(guild_id)
            fresh_summary = await self._achievement_discord_sync_summary(
                guild_id,
                fresh_snapshot,
                bootstrapped=fresh_bootstrapped,
            )
            if fresh_bootstrapped != bootstrapped or fresh_summary != summary:
                await self._support.send_log_message(
                    error_channel,
                    discord_text('nhmisc_achievements.achievement_data_changed_run_p_rolesync_discord'),
                )
                return

            await self._require_rolesync_error_channel(ctx)
            completion = await self._apply_achievement_discord_snapshot(
                guild_id,
                snapshot,
                bootstrapped=bootstrapped,
            )
            if completion is None:
                await self._support.send_log_message(
                    error_channel,
                    discord_text('nhmisc_achievements.achievement_initialization_was_already_completed'),
                )
                return
            await self._send_rolesync_reply(ctx, completion, allowed_mentions=discord.AllowedMentions.none())
        finally:
            self._achievement_syncing_guilds.discard(guild_id)

    def _error_channel_label(self, guild: discord.Guild, channel_id: int) -> str:
        channel = self._support.get_log_channel(guild, channel_id)
        if channel is None:
            return discord_text('nhmisc_achievements.the_configured_error_channel', channel_id=channel_id)
        mention = getattr(channel, "mention", None)
        if mention:
            return str(mention)
        name = getattr(channel, "name", None)
        if name:
            return f"#{name}"
        return discord_text('nhmisc_achievements.the_configured_error_channel', channel_id=channel_id)

    async def _rolesync_channel_id(self, guild: discord.Guild) -> int | None:
        destination = await self._support.config.error_destination()
        if destination is None or destination["guild_id"] != guild.id:
            return None
        return destination["channel_id"]

    async def _require_rolesync_error_channel(self, ctx: commands.Context) -> discord.TextChannel:
        """Recheck bot ownership and the live destination before each sensitive step."""
        if not await ctx.bot.is_owner(ctx.author):
            raise commands.UserFeedbackCheckFailure(discord_text("shared.command_feedback.denied"))
        channel_id = await self._rolesync_channel_id(ctx.guild)
        channel = ctx.guild.get_channel(ctx.channel.id)
        if channel_id is None:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_role_analytics.configure_the_shared_error_channel_before_running')
            )
        if getattr(channel, "id", None) != channel_id:
            raise commands.UserFeedbackCheckFailure(
                discord_text(
                    'nhmisc_role_analytics.run_this_command_in',
                    error_channel_label=self._error_channel_label(ctx.guild, channel_id),
                )
            )
        if self._channel_allows_everyone(channel, ctx.guild):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_role_analytics.the_operational_error_channel_must_be_hidden')
            )
        missing_permissions = self._support.missing_log_permissions(
            ctx.guild,
            channel,
            require_attach_files=True,
        )
        if missing_permissions is not None:
            raise commands.UserFeedbackCheckFailure(missing_permissions)
        return channel

    @commands.command(name="rolestats")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @commands.cooldown(1, 5, commands.BucketType.user)
    @message_doc('nhmisc_role_analytics.help.rolestats')
    async def rolestats(self, ctx: commands.Context, *, expression: str) -> None:
        parsed, predicate_sql, parameters = self._prepare_role_expression(
            ctx.guild, expression
        )
        try:
            count = await self._role_analytics_store.count_matching(
                ctx.guild.id, predicate_sql, parameters
            )
        except AnalyticsUnavailableError as error:
            raise commands.UserFeedbackCheckFailure(
                await self._role_analytics_unavailable_message(ctx.guild.id)
            ) from error

        await send_reply(
            ctx, discord_text(
                'nhmisc_role_analytics.users_match',
                count=count,
                render_role_expression=render_role_expression(parsed),
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @commands.command(name="roleusers")
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @commands.cooldown(1, 10, commands.BucketType.guild)
    @message_doc('nhmisc_role_analytics.help.roleusers')
    async def roleusers(self, ctx: commands.Context, *, expression: str) -> None:
        self._require_private_role_export_channel(ctx)
        parsed, predicate_sql, parameters = self._prepare_role_expression(
            ctx.guild, expression
        )
        if self._role_analytics.is_syncing(ctx.guild.id):
            progress = self._format_active_rolesync(ctx.guild.id)
            detail = f": {progress}" if progress else ""
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_role_analytics.cannot_export_role_users_while_role_synchronization', detail=detail)
            )
        if not self._role_analytics.has_verified_member_cache(ctx.guild):
            issue = describe_incomplete_member_cache(ctx.guild)
            log.warning("Role export refused for guild %s: %s", ctx.guild.id, issue)
            await self._repair_role_analytics_cache(ctx.guild)
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_role_analytics.cannot_export_role_users_background_sync_scheduled', issue=issue)
            )

        try:
            user_ids = await self._role_analytics_store.matching_user_ids(
                ctx.guild.id, predicate_sql, parameters
            )
        except AnalyticsUnavailableError as error:
            raise commands.UserFeedbackCheckFailure(
                await self._role_analytics_unavailable_message(ctx.guild.id)
            ) from error
        if not user_ids:
            await send_private_reply(ctx, discord_text('nhmisc_role_analytics.no_users_match_this_expression'))
            return

        export_members = []
        missing_count = 0
        for index, user_id in enumerate(user_ids, 1):
            member = ctx.guild.get_member(user_id)
            if member is None:
                missing_count += 1
            else:
                export_members.append(ExportMember(member.id, member.name, member.display_name))
            if index % MEMBER_BATCH_SIZE == 0:
                await asyncio.sleep(0)
        if missing_count:
            cache_summary = describe_incomplete_member_cache(ctx.guild)
            log.warning(
                "Role export refused for guild %s: %d of %d matching users missing from member cache (%s)",
                ctx.guild.id,
                missing_count,
                len(user_ids),
                cache_summary,
            )
            await self._repair_role_analytics_cache(ctx.guild)
            raise commands.UserFeedbackCheckFailure(
                discord_text(
                    'nhmisc_role_analytics.cannot_export_role_users_of_matching_users',
                    missing_count=missing_count,
                    user_ids_count=len(user_ids),
                    cache_summary=cache_summary,
                )
            )

        try:
            payload = await asyncio.to_thread(
                build_role_export, export_members, ctx.guild.filesize_limit
            )
        except ExportTooLarge:
            await send_reply(ctx, discord_text('nhmisc.export_is_too_large_to_upload'))
            return

        await send_private_reply(
            ctx, discord_text(
                'nhmisc_role_analytics.users_match_2',
                user_ids_count=len(user_ids),
                render_role_expression=render_role_expression(parsed),
            ),
            file=discord.File(io.BytesIO(payload.data), filename=payload.filename),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _send_nhmisc_overview(
        self,
        ctx: commands.Context,
        *,
        title: str,
        current: tuple[str, ...] | None = None,
        check_member=None,
    ) -> None:
        async def send_configuration() -> None:
            if not current:
                return
            embed = discord.Embed(title=title)
            embed.add_field(
                name=discord_text('nhmisc.current_configuration'),
                value="\n".join(current),
                inline=False,
            )
            await send_private_reply(ctx, embed=embed, check_member=check_member, allowed_mentions=discord.AllowedMentions.none())

        await send_group_overview(
            ctx,
            send_configuration if current else None,
            title=title,
        )

    @staticmethod
    def _channel_allows_everyone(
        channel: discord.abc.GuildChannel,
        guild: discord.Guild,
    ) -> bool:
        permissions = channel.permissions_for(guild.default_role)
        return bool(permissions.view_channel)

    @staticmethod
    def _channel_is_public(ctx: commands.Context) -> bool:
        return NHMisc._channel_allows_everyone(ctx.channel, ctx.guild)

    @staticmethod
    def _format_direct_commands(
        ctx: commands.Context,
        *,
        preferred_order: tuple[str, ...] = (),
        expand_singletons: bool = False,
    ) -> str:
        order = {name: index for index, name in enumerate(preferred_order)}
        commands_to_render = sorted(
            ctx.command.commands,
            key=lambda command: order.get(
                command.qualified_name.rsplit(" ", 1)[-1],
                len(order),
            ),
        )
        lines = []
        for command in commands_to_render:
            if command.hidden:
                continue
            rendered_command = command
            visible_children = tuple(
                child
                for child in getattr(rendered_command, "commands", ())
                if not child.hidden
            )
            while (
                expand_singletons
                and not rendered_command.signature.strip()
                and len(visible_children) == 1
            ):
                rendered_command = visible_children[0]
                visible_children = tuple(
                    child
                    for child in getattr(rendered_command, "commands", ())
                    if not child.hidden
                )
            signature = rendered_command.signature.strip()
            usage = f"{ctx.clean_prefix}{rendered_command.qualified_name}"
            if signature:
                usage = f"{usage} {signature}"
            description = rendered_command.short_doc.strip()
            line = f"`{usage}`"
            if description:
                line = f"{line} - {description}"
            lines.append(line)
        return "\n".join(lines) or discord_text('nhmisc.no_subcommands_available')

    @staticmethod
    def _configured_channel_label(
        guild: discord.Guild, channel_id: int | None
    ) -> str:
        if channel_id is None:
            return discord_text('nhmisc.not_configured')
        channel = guild.get_channel(channel_id)
        if channel is None:
            return discord_text('nhmisc.configured_channel_is_missing')
        return channel.mention

    @commands.group(name="botproxy", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc_bot_proxy.help.botproxy')
    async def botproxy(self, ctx: commands.Context) -> None:
        from .bot_proxy_workflow import BOT_PROXY_WORKFLOW_BUTTONS

        embed = discord.Embed(
            title=discord_text('nhmisc_bot_proxy.bot_proxy'),
            description=discord_text('nhmisc_bot_proxy.private_moderator_workflows_for_messages_sent_by'),
        )
        embed.add_field(
            name=discord_text('nhmisc.commands'),
            value=self._format_direct_commands(
                ctx,
                preferred_order=("toggle", "create", "channel", "deleteclosed"),
            ),
            inline=False,
        )
        embed.add_field(
            name=discord_text('nhmisc_bot_proxy.workflow_buttons'),
            value=BOT_PROXY_WORKFLOW_BUTTONS,
            inline=False,
        )
        await send_reply(ctx, embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @botproxy.command(
        name="toggle",
        usage="[true|false]",
    )
    @message_doc('nhmisc_bot_proxy.help.botproxy_toggle')
    async def botproxy_toggle(
        self,
        ctx: commands.Context,
        enabled: bool | None = None,
    ) -> None:
        if self._channel_allows_everyone(ctx.channel, ctx.guild):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_bot_proxy.run_this_command_in_a_private_moderator')
            )
        manager = self._ensure_bot_proxy()
        if enabled is None:
            current = await manager.enabled(ctx.guild)
            await send_private_reply(
                ctx, discord_text('nhmisc_bot_proxy.bot_proxy_2', current=discord_text("nhmisc_bot_proxy.option_enabled") if current else discord_text("nhmisc_bot_proxy.option_disabled")),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await manager.set_enabled(ctx.guild, enabled)

    @botproxy.command(name="create")
    @message_doc('nhmisc_bot_proxy.help.botproxy_create')
    async def botproxy_create(self, ctx: commands.Context) -> None:
        if self._channel_allows_everyone(ctx.channel, ctx.guild):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_bot_proxy.run_this_command_in_a_private_moderator')
            )
        manager = self._ensure_bot_proxy()
        try:
            workspace = await manager.workspace_channel(ctx.guild)
        except ValueError as error:
            await send_private_reply(
                ctx, str(error),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if ctx.channel.id != workspace.id:
            await send_private_reply(
                ctx, discord_text('nhmisc_bot_proxy.run_this_command_in_the_configured_private'),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        try:
            await manager.require_enabled(ctx.guild)
        except ValueError as error:
            await send_private_reply(
                ctx, str(error),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        try:
            await manager.create_session(ctx.guild, ctx.author)
        except ValueError as error:
            await send_private_reply(
                ctx, str(error),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        except Exception as error:
            await self.report_operational_error(
                guild_id=ctx.guild.id,
                source="NHMisc",
                action="create Bot Proxy session",
                error=error,
                channel_id=ctx.channel.id,
            )
            await send_private_reply(
                ctx, discord_text('nhmisc_bot_proxy.bot_proxy_failed'),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        try:
            await for_bot(ctx.bot).delete_message(Priority.REPLY, ctx.message, reason=DeletionReason.COMMAND)
        except discord.HTTPException as error:
            await self.report_operational_error(
                guild_id=ctx.guild.id,
                source="NHMisc",
                action="delete Bot Proxy create command",
                error=error,
                channel_id=ctx.channel.id,
                message_id=ctx.message.id,
            )

    @botproxy.command(
        name="channel",
        usage="[channel|clear]",
    )
    @message_doc('nhmisc_bot_proxy.help.botproxy_channel')
    async def botproxy_channel(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | str | None = None,
    ) -> None:
        if self._channel_allows_everyone(ctx.channel, ctx.guild):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_bot_proxy.run_this_command_in_a_private_moderator')
            )
        if isinstance(channel, str):
            if channel.casefold() != "clear":
                raise commands.UserFeedbackCheckFailure(
                    discord_text('nhmisc.provide_a_channel_or_use_clear')
                )
            await self.config.guild(ctx.guild).bot_proxy_channel.clear()
            await send_reply(ctx, discord_text('nhmisc_bot_proxy.bot_proxy_channel_cleared'))
            return
        if channel is None:
            channel_id = await self.config.guild(ctx.guild).bot_proxy_channel()
            await send_private_reply(
                ctx, discord_text(
                    'nhmisc_bot_proxy.bot_proxy_channel',
                    configured_channel_label=self._configured_channel_label(ctx.guild, channel_id),
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if self._channel_allows_everyone(channel, ctx.guild):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc.configure_a_channel_that_is_private_from')
            )
        permissions = channel.permissions_for(ctx.guild.me)
        required = (
            ("view_channel", discord_text('nhmisc_bot_proxy.view_channel')),
            ("send_messages", discord_text('nhmisc_bot_proxy.send_messages')),
            ("create_public_threads", discord_text('nhmisc_bot_proxy.create_public_threads')),
            ("send_messages_in_threads", discord_text('nhmisc_bot_proxy.send_messages_in_threads')),
            ("manage_threads", discord_text('nhmisc_bot_proxy.manage_threads')),
            ("manage_messages", discord_text('nhmisc_bot_proxy.manage_messages')),
            ("manage_webhooks", discord_text('nhmisc_bot_proxy.manage_webhooks')),
        )
        missing = [label for attr, label in required if not getattr(permissions, attr)]
        if missing:
            raise commands.UserFeedbackCheckFailure(
                discord_text(
                    'nhmisc_bot_proxy.bot_is_missing_in',
                    missing=', '.join(missing),
                    channel_mention=channel.mention,
                )
            )
        await self.config.guild(ctx.guild).bot_proxy_channel.set(channel.id)
        await send_private_reply(ctx, discord_text('nhmisc_bot_proxy.bot_proxy_channel_set_to', channel_mention=channel.mention))

    @botproxy.command(
        name="deleteclosed",
        usage="[true|false]",
    )
    @message_doc('nhmisc_bot_proxy.help.botproxy_deleteclosed')
    async def botproxy_deleteclosed(
        self,
        ctx: commands.Context,
        enabled: bool | None = None,
    ) -> None:
        if self._channel_allows_everyone(ctx.channel, ctx.guild):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_bot_proxy.run_this_command_in_a_private_moderator')
            )
        setting = self.config.guild(ctx.guild).bot_proxy_delete_closed_sessions
        if enabled is None:
            current = await setting()
            await send_private_reply(
                ctx, discord_text(
                    'nhmisc_bot_proxy.delete_closed_bot_proxy_sessions',
                    current=discord_text("nhmisc_bot_proxy.option_enabled") if current else discord_text("nhmisc_bot_proxy.option_disabled"),
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await setting.set(enabled)
        await send_private_reply(
            ctx, discord_text(
                'nhmisc_bot_proxy.delete_closed_bot_proxy_sessions_2',
                enabled=discord_text("nhmisc_bot_proxy.option_enabled") if enabled else discord_text("nhmisc_bot_proxy.option_disabled"),
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @commands.Cog.listener("on_guild_remove")
    async def on_reminder_guild_remove(self, guild: discord.Guild) -> None:
        await self._reminders.forget_guild(guild.id)

    @commands.command(usage="<duration>")
    @commands.guild_only()
    @message_doc("nhmisc.help.remindme")
    async def remindme(self, ctx: commands.Context, *, duration: str = "") -> None:
        await reminders.schedule(ctx, self._reminders, duration)

    @commands.command(name=PRIVACY_COMMAND)
    @message_doc("nhmisc.help.privacy")
    async def privacy(self, ctx: commands.Context) -> None:
        await send_reply(
            ctx,
            discord_text("nhmisc.privacy_policy", url=PRIVACY_POLICY_URL),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @commands.group(name="nhmisc", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc.help.nhmisc')
    async def nhmisc(self, ctx: commands.Context) -> None:
        await send_group_overview(ctx, title=discord_text('nhmisc.nhmisc'))

    @nhmisc.group(name="roleanalytics", invoke_without_command=True)
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc_role_analytics.help.nhmisc_roleanalytics')
    async def nhmisc_roleanalytics(self, ctx: commands.Context) -> None:
        state = await self._role_analytics_store.get_state(ctx.guild.id)
        member_count = (
            f"{state.source_member_count:,}"
            if state.source_member_count is not None
            else discord_text('nhmisc_role_analytics.not_available')
        )
        current = [
            discord_text('nhmisc_role_analytics.enabled', enabled=discord_text("nhmisc.yes") if state.enabled else discord_text("nhmisc.no")),
            discord_text('nhmisc_role_analytics.status', title=ROLE_ANALYTICS_STATUS_LABELS[state.status.value]),
            discord_text('nhmisc_role_analytics.members_in_snapshot', member_count=member_count),
        ]
        last_error = getattr(state, "last_error_code", None)
        if last_error:
            current.append(discord_text('nhmisc_role_analytics.last_error', last_error=last_error))
        active_sync = self._format_active_rolesync(ctx.guild.id)
        if active_sync:
            current.append(discord_text('nhmisc_role_analytics.active_sync', active_sync=active_sync))
        guild_members = getattr(ctx.guild, "members", None)
        if guild_members is not None:
            reported = getattr(ctx.guild, "member_count", None)
            chunked = discord_text('nhmisc.yes') if bool(getattr(ctx.guild, "chunked", False)) else discord_text('nhmisc.no')
            ratio = (
                f"{len(guild_members):,}/{reported:,}"
                if reported is not None
                else f"{len(guild_members):,}"
            )
            current.append(discord_text('nhmisc_role_analytics.member_cache_chunked', ratio=ratio, chunked=chunked))
        await self._send_nhmisc_overview(
            ctx,
            title=discord_text('nhmisc_role_analytics.role_analytics'),
            current=tuple(current),
        )

    @nhmisc_roleanalytics.command(name="disable")
    @message_doc('nhmisc_role_analytics.help.nhmisc_roleanalytics_disable')
    async def nhmisc_roleanalytics_disable(self, ctx: commands.Context) -> None:
        await self._role_analytics.disable_guild(ctx.guild.id)
        await send_reply(ctx, discord_text('nhmisc_role_analytics.role_analytics_disabled'))

    @nhmisc.group(name="log", invoke_without_command=True)
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc.help.nhmisc_log')
    async def nhmisc_log(self, ctx: commands.Context) -> None:
        config = await self.config.guild(ctx.guild).all()
        await self._send_nhmisc_overview(
            ctx,
            title=discord_text('nhmisc.logging'),
            current=(
                discord_text('nhmisc.voice')
                + self._configured_channel_label(ctx.guild, config["voice_log_channel"]),
                discord_text('nhmisc.alert')
                + self._configured_channel_label(ctx.guild, config["alert_channel"]),
                discord_text('nhmisc.moderation')
                + self._configured_channel_label(
                    ctx.guild, config["moderation_log_channel"]
                ),
            ),
        )

    async def _show_log_destination(
        self,
        ctx: commands.Context,
        *,
        title: str,
        config_key: str,
    ) -> None:
        channel_id = await getattr(self.config.guild(ctx.guild), config_key)()
        embed = discord.Embed(title=title)
        public = self._channel_is_public(ctx)
        current = (
            discord_text('nhmisc.run_this_command_in_a_channel_hidden')
            if public
            else discord_text(
                'nhmisc.channel',
                configured_channel_label=self._configured_channel_label(ctx.guild, channel_id),
            )
        )
        embed.add_field(name=discord_text('nhmisc.current_configuration'), value=current, inline=False)
        if public:
            await send_reply(ctx, embed=embed)
        else:
            check = self._check_activity_staff if config_key == "activity_channel" else None
            await send_private_reply(ctx, embed=embed, check_member=check)

    async def _handle_log_channel_word_or_show(
        self,
        ctx: commands.Context,
        channel: str | None,
        *,
        title: str,
        config_key: str,
        cleared: str,
    ) -> None:
        if isinstance(channel, str):
            if channel.casefold() != "clear":
                raise commands.UserFeedbackCheckFailure(discord_text('nhmisc.provide_a_channel_or_use_clear'))
            await getattr(self.config.guild(ctx.guild), config_key).set(None)
            await send_reply(ctx, cleared, allowed_mentions=discord.AllowedMentions.none())
            return
        await self._show_log_destination(ctx, title=title, config_key=config_key)

    @nhmisc_log.command(name="voice", usage="[channel|clear]")
    @message_doc('nhmisc.help.nhmisc_log_voice')
    async def nhmisc_log_voice(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | str | None = None,
    ) -> None:
        if channel is None or isinstance(channel, str):
            await self._handle_log_channel_word_or_show(
                ctx,
                channel,
                title=discord_text('nhmisc.voice_logging'),
                config_key="voice_log_channel",
                cleared=discord_text('nhmisc.voice_log_channel_cleared'),
            )
            return
        missing_permissions = self._support.missing_log_permissions(ctx.guild, channel)
        if missing_permissions is not None:
            raise commands.UserFeedbackCheckFailure(missing_permissions)
        await self.config.guild(ctx.guild).voice_log_channel.set(channel.id)
        await send_reply(ctx, discord_text('nhmisc.voice_log_channel_set_to', channel_mention=channel.mention))

    @nhmisc_log.command(name="alert", usage="[channel|clear]")
    @message_doc('nhmisc.help.nhmisc_log_alert')
    async def nhmisc_log_alert(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | str | None = None,
    ) -> None:
        if channel is None or isinstance(channel, str):
            await self._handle_log_channel_word_or_show(
                ctx,
                channel,
                title=discord_text('nhmisc.alert_logging'),
                config_key="alert_channel",
                cleared=discord_text('nhmisc.alert_channel_cleared'),
            )
            return
        missing_permissions = self._support.missing_log_permissions(ctx.guild, channel)
        if missing_permissions is not None:
            raise commands.UserFeedbackCheckFailure(missing_permissions)
        await self.config.guild(ctx.guild).alert_channel.set(channel.id)
        await send_reply(ctx, discord_text('nhmisc.alert_channel_set_to', channel_mention=channel.mention))

    @nhmisc_log.command(name="moderation", usage="[channel|clear]")
    @message_doc('nhmisc.help.nhmisc_log_moderation')
    async def nhmisc_log_moderation(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | str | None = None,
    ) -> None:
        if channel is None or isinstance(channel, str):
            await self._handle_log_channel_word_or_show(
                ctx,
                channel,
                title=discord_text('nhmisc.moderator_action_logging'),
                config_key="moderation_log_channel",
                cleared=discord_text('nhmisc.moderator_action_channel_cleared'),
            )
            return
        missing_permissions = self._support.missing_log_permissions(ctx.guild, channel)
        if missing_permissions is not None:
            raise commands.UserFeedbackCheckFailure(missing_permissions)
        if self._channel_allows_everyone(channel, ctx.guild):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc.configure_a_channel_that_is_private_from')
            )

        await self.config.guild(ctx.guild).moderation_log_channel.set(channel.id)
        await send_reply(ctx, discord_text('nhmisc.moderator_action_channel_set_to', channel_mention=channel.mention))

    @nhmisc.group(name="vcjumping", invoke_without_command=True)
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc.help.nhmisc_vcjumping')
    async def nhmisc_vcjumping(self, ctx: commands.Context) -> None:
        config = await self.config.guild(ctx.guild).all()
        await self._send_nhmisc_overview(
            ctx,
            title=discord_text('nhmisc.vc_jumping_detection'),
            current=(
                discord_text('nhmisc.channel_entries', vcjumping_visit_count=config['vcjumping_visit_count']),
                discord_text(
                    'nhmisc.time_window_seconds',
                    vcjumping_window_seconds=config['vcjumping_window_seconds'],
                ),
            ),
        )

    @nhmisc_vcjumping.command(name="visits")
    @message_doc('nhmisc.help.nhmisc_vcjumping_visits')
    async def nhmisc_vcjumping_visits(self, ctx: commands.Context, count: int) -> None:
        if count < 2:
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc.vc_jumping_visit_count_must_be_at'))

        await self.config.guild(ctx.guild).vcjumping_visit_count.set(count)
        await send_reply(ctx, discord_text('nhmisc.vc_jumping_alerts_will_trigger_after_channel', count=count))

    @nhmisc_vcjumping.command(name="seconds")
    @message_doc('nhmisc.help.nhmisc_vcjumping_seconds')
    async def nhmisc_vcjumping_seconds(self, ctx: commands.Context, seconds: int) -> None:
        if seconds < 1:
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc.vc_jumping_window_must_be_at_least'))

        await self.config.guild(ctx.guild).vcjumping_window_seconds.set(seconds)
        await send_reply(ctx, discord_text('nhmisc.vc_jumping_window_set_to_seconds', seconds=seconds))

    @nhmisc.group(name="forumautopin", invoke_without_command=True)
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc_forum_autopin.help.nhmisc_forumautopin')
    async def nhmisc_forumautopin(self, ctx: commands.Context) -> None:
        configured = await self._forum_autopin.get_forum_ids(ctx.guild)
        forum_lines = [discord_text('nhmisc_forum_autopin.configured_forums', configured_count=len(configured))]
        for channel_id in configured[:10]:
            channel = ctx.guild.get_channel(channel_id)
            forum_lines.append(
                channel.mention if channel is not None else discord_text('nhmisc_forum_autopin.configured_forum_is_missing')
            )
        if len(configured) > 10:
            forum_lines.append(discord_text('nhmisc_forum_autopin.and_more_2', configured_count=len(configured) - 10))

        await self._send_nhmisc_overview(
            ctx,
            title=discord_text('nhmisc_forum_autopin.forum_autopin'),
            current=tuple(forum_lines),
        )

    @nhmisc_forumautopin.command(name="add")
    @message_doc('nhmisc_forum_autopin.help.nhmisc_forumautopin_add')
    async def nhmisc_forumautopin_add(
        self,
        ctx: commands.Context,
        channel: ForumChannelConverter,
    ) -> None:
        missing_permission = self._forum_autopin.missing_permissions(ctx.guild, channel)
        if missing_permission is not None:
            raise commands.UserFeedbackCheckFailure(missing_permission)

        enabled = await self._forum_autopin.enable(ctx.guild, channel.id)
        state = discord_text('nhmisc_forum_autopin.is_now_enabled') if enabled else discord_text('nhmisc_forum_autopin.is_already_enabled')
        await send_reply(
            ctx, discord_text('nhmisc_forum_autopin.forum_autopin_for', state=state, channel_mention=channel.mention),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @nhmisc_forumautopin.command(name="remove")
    @message_doc('nhmisc_forum_autopin.help.nhmisc_forumautopin_remove')
    async def nhmisc_forumautopin_remove(
        self,
        ctx: commands.Context,
        channel: ForumChannelConverter,
    ) -> None:
        disabled = await self._forum_autopin.disable(ctx.guild, channel.id)
        state = discord_text('nhmisc_forum_autopin.is_disabled') if disabled else discord_text('nhmisc_forum_autopin.is_not_enabled')
        await send_reply(
            ctx, discord_text('nhmisc_forum_autopin.forum_autopin_for', state=state, channel_mention=channel.mention),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @nhmisc_forumautopin.command(name="list")
    @message_doc('nhmisc_forum_autopin.help.nhmisc_forumautopin_list')
    async def nhmisc_forumautopin_list(self, ctx: commands.Context) -> None:
        configured = await self._forum_autopin.get_forum_ids(ctx.guild)
        if not configured:
            await send_reply(
                ctx, discord_text('nhmisc_forum_autopin.no_forums_are_configured_for_automatic_starter')
            )
            return

        lines = [discord_text('nhmisc_forum_autopin.forums_with_starter_message_autopinning')]
        for channel_id in configured:
            channel = ctx.guild.get_channel(channel_id) or self.bot.get_channel(channel_id)
            if is_forum_channel(channel):
                lines.append(f"- {channel.mention} (`{channel_id}`)")
            else:
                lines.append(discord_text('nhmisc_forum_autopin.missing_forum', channel_id=channel_id))
        await self._send_paginated_text(ctx, "\n".join(lines))

    @commands.command(name="gatecount")
    @commands.guild_only()
    @message_doc('nhmisc_achievements.help.gatecount')
    async def gatecount(self, ctx: commands.Context) -> None:
        _require_guild_role(
            ctx.guild,
            SINGLEPLAYER_GATE_COMPLETED_ROLE_ID,
            report_name=discord_text('nhmisc.gatecount'),
            role_label=discord_text('nhmisc.singleplayer_completed'),
        )
        for tier, role_id in enumerate(GATE_TIER_ROLE_IDS, start=1):
            _require_guild_role(
                ctx.guild,
                role_id,
                report_name=discord_text('nhmisc.gatecount'),
                role_label=discord_text('nhmisc.tier', tier=tier),
            )
        singleplayer_count = await self._count_role_expression(
            ctx.guild, str(SINGLEPLAYER_GATE_COMPLETED_ROLE_ID)
        )
        tier_counts = await self._count_highest_role_buckets(
            ctx.guild, GATE_TIER_ROLE_IDS
        )
        total_gates = sum(
            tier * count for tier, count in enumerate(tier_counts, start=1)
        )

        def format_role_count(role_id: int, count: int) -> str:
            player_label = discord_text('nhmisc_achievements.player') if count == 1 else discord_text('nhmisc_achievements.players')
            return discord_text("nhmisc_achievements.gate_count_line", role_id=role_id, count=count, player_label=player_label)

        lines = [
            format_role_count(
                SINGLEPLAYER_GATE_COMPLETED_ROLE_ID, singleplayer_count
            )
        ]
        lines.extend(
            format_role_count(role_id, count)
            for role_id, count in zip(GATE_TIER_ROLE_IDS, tier_counts, strict=True)
        )
        lines.extend(("", discord_text('nhmisc.total_gates', total_gates=total_gates)))
        embed = discord.Embed(
            title=discord_text('nhmisc.current_gatecount'),
            description="\n".join(lines),
            color=discord.Color.blue(),
        )
        await send_reply(
            ctx, embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _gate_increment_context_action(
        self,
        interaction: discord.Interaction,
        source_message: discord.Message,
    ) -> None:
        action = "increment gate roles context action"
        permissions = interaction.permissions
        if (
            interaction.guild is None
            or permissions is None
            or not permissions.manage_messages
        ):
            await interaction.response.send_message(
                discord_text('nhmisc_achievements.you_need_manage_messages_permission'),
                ephemeral=True,
            )
            return
        if not await self._defer_achievement_interaction(interaction, update_panel=True):
            return
        try:
            is_bootstrapped = await self._await_achievement_interaction_data(
                self._achievement_store.is_bootstrapped(interaction.guild.id)
            )
            if not is_bootstrapped:
                await interaction.edit_original_response(
                    content=(
                        discord_text('nhmisc_achievements.achievement_data_is_still_initializing_run_rolesync')
                    )
                )
                return
            await self._gate_increment_context_action_after_defer(
                interaction,
                source_message,
            )
        except Exception as error:
            await self._handle_achievement_interaction_failure(
                interaction,
                action,
                error,
                public_defer=False,
            )

    async def _gate_increment_context_action_after_defer(
        self,
        interaction: discord.Interaction,
        source_message: discord.Message,
    ) -> None:
        existing = await self._await_achievement_interaction_data(
            self._gate_increment_store.get_operation(
                self._gate_increment_key(source_message)
            )
        )
        if existing is not None:
            existing = await self._retry_gate_increment_publication(
                source_message, existing
            )

        try:
            view = await self._create_gate_increment_review(
                source_message,
                interaction.user.id,
                snapshot=existing,
                ephemeral=True,
            )
        except commands.UserFeedbackCheckFailure as error:
            await interaction.edit_original_response(content=str(error))
            return
        view.message = await interaction.edit_original_response(
            content=None,
            embed=view.render_embed(),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _create_gate_increment_review(
        self,
        source_message: discord.Message,
        opener_id: int,
        *,
        snapshot: GateIncrementSnapshot | None = None,
        ephemeral: bool,
    ):
        _validate_gate_increment_configuration(source_message.guild)
        candidates = await self._fetch_gate_increment_candidates(source_message, snapshot)
        self._validate_gate_increment_candidate_count(candidates)
        definitions = _gate_increment_custom_achievement_definitions(
            await self._achievement_store.list_definitions(source_message.guild.id)
        )
        from .gate_increment_views import GateIncrementReviewView

        return GateIncrementReviewView(
            self,
            source_message,
            opener_id,
            candidates,
            custom_achievements=definitions,
            snapshot=snapshot,
            ephemeral=ephemeral,
        )

    @staticmethod
    def _gate_increment_key(source_message: discord.Message) -> SourceMessageKey:
        return SourceMessageKey(
            source_message.guild.id,
            source_message.channel.id,
            source_message.id,
        )

    @staticmethod
    def _format_gate_increment_operation(snapshot: GateIncrementSnapshot) -> str:
        operation = snapshot.operation
        if operation.state is OperationState.APPLYING:
            return (
                discord_text('nhmisc_achievements.gate_increment_in_progress_this_message_is')
            )
        if operation.state is OperationState.COMPLETED:
            return (
                discord_text(
                    'nhmisc_achievements.gate_increment_recorded_users_already_received_a',
                    completed_count=operation.completed_count,
                )
            )
        return (
            discord_text(
                'nhmisc_achievements.gate_increment_partially_completed_users_were_updated',
                completed_count=operation.completed_count,
                failed_count=operation.failed_count + operation.conflict_count,
            )
        )

    async def _retry_gate_increment_publication(
        self,
        source_message: discord.Message,
        snapshot: GateIncrementSnapshot,
    ) -> GateIncrementSnapshot:
        operation = snapshot.operation
        if operation.completed_count:
            await self._publish_gate_increment_moderation_log(
                source_message,
                operation.moderator_id or self.bot.user.id,
                snapshot,
            )
            await self._publish_gate_increment_result(source_message, snapshot)
            refreshed = await self._gate_increment_store.get_operation(operation.key)
            if refreshed is not None:
                return refreshed
        return snapshot

    async def _resume_gate_increment_review(self, interaction, view) -> None:
        await interaction.response.defer()
        try:
            source_message = await self._fetch_gate_increment_source(
                view.snapshot.operation.key
            )
            snapshot = await self._execute_gate_increment_operation(
                source_message,
                interaction.user.id,
            )
            if snapshot.operation.state is OperationState.APPLYING:
                await self._finish_gate_increment_review(
                    interaction,
                    view,
                    self._format_gate_increment_operation(snapshot),
                )
                return
            await self._publish_gate_increment_moderation_log(
                source_message,
                  interaction.user.id,
                snapshot,
            )
            published = await self._publish_gate_increment_result(
                source_message,
                snapshot,
            )
        except commands.UserFeedbackCheckFailure as error:
            await interaction.edit_original_response(
                content=str(error),
                embed=view.render_embed(),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        except Exception as error:
            await self._handle_achievement_interaction_failure(
                interaction,
                "resume gate increment review",
                error,
                public_defer=False,
            )
            return
        await self._finish_gate_increment_review(
            interaction,
            view,
            self._format_gate_increment_completion(snapshot, published),
        )

    async def _refresh_gate_increment_review(self, interaction, view) -> None:
        await interaction.response.defer()
        try:
            source_message = await self._fetch_gate_increment_source(
                self._gate_increment_key(view.source_message)
            )
            _validate_gate_increment_configuration(source_message.guild)
            snapshot = await self._gate_increment_store.get_operation(
                self._gate_increment_key(source_message)
            )
            candidates = await self._fetch_gate_increment_candidates(source_message, snapshot)
            self._validate_gate_increment_candidate_count(candidates)
            definitions = _gate_increment_custom_achievement_definitions(
                await self._achievement_store.list_definitions(source_message.guild.id)
            )
        except commands.UserFeedbackCheckFailure as error:
            await interaction.edit_original_response(
                content=None,
                embed=view.render_embed(notice=str(error)),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        except Exception as error:
            await self._handle_achievement_interaction_failure(
                interaction,
                "refresh gate increment review",
                error,
                public_defer=False,
            )
            return
        view.source_message = source_message
        view.replace_snapshot(snapshot)
        view.replace_candidates(candidates)
        view.replace_custom_achievements(definitions)
        await interaction.edit_original_response(
            content=None,
            embed=view.render_embed(),
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _prepare_gate_increment_confirmation(self, interaction, view):
        try:
            source_message = await self._fetch_gate_increment_source(
                self._gate_increment_key(view.source_message)
            )
            _validate_gate_increment_configuration(source_message.guild)
            snapshot = await self._gate_increment_store.get_operation(
                self._gate_increment_key(source_message)
            )
            view.replace_snapshot(snapshot)
            live_candidates = await self._fetch_gate_increment_candidates(
                source_message, snapshot
            )
            self._validate_gate_increment_candidate_count(live_candidates)
            live_achievements = _gate_increment_custom_achievement_definitions(
                await self._achievement_store.list_definitions(
                    source_message.guild.id
                )
            )
            await self._require_private_moderation_log_channel(source_message.guild)
        except commands.UserFeedbackCheckFailure as error:
            await interaction.edit_original_response(
                content=None,
                embed=view.render_embed(notice=str(error)),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return None
        except Exception as error:
            await self._handle_achievement_interaction_failure(
                interaction,
                "confirm gate increment review",
                error,
                public_defer=False,
            )
            return None
        return (
            source_message,
            live_candidates,
            live_achievements,
        )

    async def _prepare_gate_increment_claim(self, interaction, view):
        if not await self._achievement_store.is_bootstrapped(
            view.source_message.guild.id
        ):
            await interaction.edit_original_response(
                content=None,
                embed=view.render_embed(
                    notice=discord_text('nhmisc_achievements.achievement_data_is_still_initializing_run_rolesync')
                ),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return None
        if not view.selected_user_ids:
            await interaction.edit_original_response(
                embed=view.render_embed(notice=discord_text('nhmisc_achievements.select_at_least_one_user')),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return None
        prepared = await self._prepare_gate_increment_confirmation(interaction, view)
        if prepared is None:
            return None
        (
            source_message,
            live_candidates,
            live_achievements,
        ) = prepared

        if self._gate_increment_review_is_stale(
            view, live_candidates
        ) or self._gate_increment_achievement_selection_is_stale(
            view, live_achievements
        ):
            view.source_message = source_message
            view.replace_candidates(live_candidates)
            view.replace_custom_achievements(live_achievements)
            await interaction.edit_original_response(
                content=None,
                embed=view.render_embed(
                    notice=(
                        discord_text('nhmisc_achievements.the_source_message_or_member_roles_changed')
                    )
                ),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return None

        selected_candidates = tuple(
            candidate
            for candidate in live_candidates
            if candidate.user_id in view.selected_user_ids
            and candidate.target_role_id is not None
        )
        plans = _build_gate_increment_member_plans(
            selected_candidates,
            grant_solo=(
                view.solo_gater_enabled and len(selected_candidates) == 1
            ),
        )
        selected_achievements = tuple(
            GateIncrementAchievementPlan(
                definition.key,
                definition.display_name,
                definition.role_id,
            )
            for definition in live_achievements
            if definition.key in view.selected_custom_achievement_keys
        )
        try:
            _validate_gate_increment_output_limits(
                source_message,
                interaction.user.id,
                plans,
                selected_achievements,
                snapshot=view.snapshot,
            )
        except commands.UserFeedbackCheckFailure as error:
            await interaction.edit_original_response(
                content=None,
                embed=view.render_embed(notice=str(error)),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return None
        return source_message, plans, selected_achievements

    async def _confirm_gate_increment_review(self, interaction, view) -> None:
        await interaction.response.defer()
        prepared = await self._prepare_gate_increment_claim(interaction, view)
        if prepared is None:
            return
        source_message, plans, selected_achievements = prepared
        key = self._gate_increment_key(source_message)
        try:
            claim = await self._gate_increment_store.claim(
                key,
                interaction.user.id,
                plans,
                selected_achievements,
            )
        except GateProgressConflict:
            await interaction.edit_original_response(
                content=None,
                embed=view.render_embed(
                    notice=(
                        discord_text('nhmisc_achievements.a_selected_user_s_gate_progress_changed')
                    )
                ),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        except AchievementDefinitionConflict:
            await interaction.edit_original_response(
                content=None,
                embed=view.render_embed(
                    notice=(
                        discord_text('nhmisc_achievements.a_selected_achievement_changed_refresh_and_review')
                    )
                ),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        except GateIncrementBusy:
            await interaction.edit_original_response(
                content=None,
                embed=view.render_embed(notice=discord_text('nhmisc_achievements.this_message_is_being_processed_try_again')),
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if not claim.created:
            existing = await self._gate_increment_store.get_operation(key)
            await self._finish_gate_increment_review(
                interaction,
                view,
                self._format_gate_increment_operation(existing),
            )
            return

        snapshot = await self._execute_gate_increment_operation(
            source_message,
            interaction.user.id,
            selected_user_ids={plan.user_id for plan in plans},
        )
        selected_members = tuple(
            member for member in snapshot.members if member.user_id in view.selected_user_ids
        )
        completed_members = tuple(
            member_plan
            for member_plan in selected_members
            if member_plan.state is MemberState.COMPLETED
        )
        moderation_log_delivered = await self._publish_gate_increment_moderation_log(
            source_message,
            interaction.user.id,
            snapshot,
        )
        skipped_members = len(selected_members) - len(completed_members)
        if skipped_members:
            await self._send_error_notice(
                source_message.guild,
                discord_text(
                    'nhmisc_achievements.gate_increment_partially_failed_moderator_members_skipped',
                    id=interaction.user.id,
                    skipped_members=skipped_members,
                ),
                ping=False,
            )
        published = await self._publish_gate_increment_result(
            source_message,
            snapshot,
        )
        status = self._format_gate_increment_completion(snapshot, published)
        if not moderation_log_delivered:
            status += discord_text('nhmisc_achievements.roles_changed_but_the_moderation_log_could')
        await self._finish_gate_increment_review(
            interaction,
            view,
            status,
            success=(
                skipped_members == 0
                and published
                and moderation_log_delivered
            ),
        )

    async def _publish_gate_increment_moderation_log(
        self,
        source_message,
        moderator_id: int,
        snapshot: GateIncrementSnapshot,
    ) -> bool:
        completed_members = tuple(
            member
            for member in snapshot.members
            if member.state is MemberState.COMPLETED
            and not member.moderation_logged
        )
        if not completed_members:
            return True
        increment_lines = []
        for member_plan in completed_members:
            if member_plan.target_role_id not in GATE_TIER_ROLE_IDS:
                continue
            awards = []
            if member_plan.solo_awarded:
                awards.append(discord_text('nhmisc_achievements.solo_gater'))
            awards.extend(_gate_increment_custom_award_labels(snapshot, member_plan))
            increment = (
                discord_text(
                    'nhmisc_achievements.gate_4',
                    user_id=member_plan.user_id,
                    index=GATE_TIER_ROLE_IDS.index(member_plan.target_role_id) + 1,
                )
            )
            if awards:
                increment += " + " + " + ".join(awards)
            increment_lines.append(increment)
        source_url = (
            "https://discord.com/channels/"
            f"{source_message.guild.id}/{source_message.channel.id}/"
            f"{source_message.id}"
        )
        try:
            delivered = await self._send_moderation_log(
                source_message.guild,
                discord_text(
                    'nhmisc_achievements.gate_incremented_moderator_members_source_2',
                    moderator_id=moderator_id,
                    increment_lines=', '.join(increment_lines),
                    source_url=source_url,
                ),
                log_failure=False,
            )
        except Exception:
            return False
        if not delivered:
            return False
        await self._gate_increment_store.mark_moderation_logged(
            snapshot.operation.key,
            tuple(member.position for member in completed_members),
        )
        return True

    async def _fetch_gate_increment_candidates(
        self, source_message: discord.Message, snapshot: GateIncrementSnapshot | None = None,
    ) -> tuple[GateIncrementCandidate, ...]:
        candidates = []
        previous_members = {
            member.user_id: member for member in snapshot.members
        } if snapshot is not None else {}
        for user_id in _gate_increment_candidate_ids(source_message):
            previous = previous_members.get(user_id)
            if previous is not None:
                candidates.append(GateIncrementCandidate(
                    user_id=user_id,
                    display_name="",
                    current_gate_role_ids=(),
                    current_tier=None,
                    target_role_id=None,
                    previous_state=previous.state,
                ))
                continue
            try:
                member = await for_bot(self.bot).run(Priority.REPLY, source_message.guild.fetch_member, user_id)
            except discord.NotFound:
                continue
            except discord.HTTPException as error:
                raise commands.UserFeedbackCheckFailure(
                    discord_text('nhmisc_achievements.could_not_refresh_the_users_in_this')
                ) from error
            if member.bot:
                continue
            member_role_ids = tuple(role.id for role in member.roles)
            transition = plan_gate_transition(member_role_ids)
            awards = await self._achievement_store.get_active_stargates(
                source_message.guild.id,
                member.id,
            )
            if any(award.source_message_id == source_message.id for award in awards):
                candidates.append(GateIncrementCandidate(
                    user_id=member.id, display_name=member.display_name,
                    current_gate_role_ids=transition.current_role_ids,
                    current_tier=transition.current_tier, target_role_id=None,
                    previous_state=MemberState.COMPLETED,
                ))
                continue
            completed_count = len(awards)
            expected_gate_role_ids = (
                (GATE_TIER_ROLE_IDS[completed_count - 1],)
                if completed_count
                else ()
            )
            if transition.current_role_ids != expected_gate_role_ids:
                raise commands.UserFeedbackCheckFailure(
                    discord_text('nhmisc_achievements.s_gate_role_is_out_of_sync', member_id=member.id)
                )
            used_ordinals = {
                award.ordinal for award in awards if award.ordinal is not None
            }
            target_ordinal = 1
            while target_ordinal in used_ordinals:
                target_ordinal += 1
            target_role_id = (
                GATE_TIER_ROLE_IDS[completed_count]
                if completed_count < len(GATE_TIER_ROLE_IDS)
                else None
            )
            candidates.append(
                GateIncrementCandidate(
                    user_id=member.id,
                    display_name=member.display_name,
                    current_gate_role_ids=transition.current_role_ids,
                    current_tier=completed_count or None,
                    target_role_id=target_role_id,
                    target_ordinal=(target_ordinal if target_role_id else None),
                    highest_ordinal=max(used_ordinals, default=0),
                )
            )
            if sum(candidate.target_role_id is not None for candidate in candidates) > MAX_GATE_INCREMENT_CANDIDATES:
                break
        return tuple(candidates)

    @staticmethod
    def _validate_gate_increment_candidate_count(
        candidates: tuple[GateIncrementCandidate, ...],
    ) -> None:
        if not candidates:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.this_message_has_no_eligible_users_to')
            )
        if sum(candidate.target_role_id is not None for candidate in candidates) > MAX_GATE_INCREMENT_CANDIDATES:
            raise commands.UserFeedbackCheckFailure(
                discord_text(
                    'nhmisc_achievements.this_message_contains_more_than_users_gate',
                    MAX_GATE_INCREMENT_CANDIDATES=MAX_GATE_INCREMENT_CANDIDATES,
                    MAX_GATE_INCREMENT_CANDIDATES_2=MAX_GATE_INCREMENT_CANDIDATES,
                )
            )

    @staticmethod
    def _gate_increment_review_is_stale(view, live_candidates) -> bool:
        if tuple(candidate.user_id for candidate in live_candidates) != view.candidate_ids:
            return True
        preview_by_user_id = {
            candidate.user_id: candidate for candidate in view.candidates
        }
        return any(
            (
                candidate.current_gate_role_ids
                != preview_by_user_id[candidate.user_id].current_gate_role_ids
                or candidate.target_role_id
                != preview_by_user_id[candidate.user_id].target_role_id
                or candidate.target_ordinal
                != preview_by_user_id[candidate.user_id].target_ordinal
                or candidate.highest_ordinal
                != preview_by_user_id[candidate.user_id].highest_ordinal
            )
            for candidate in live_candidates
            if candidate.user_id in view.selected_user_ids
        )

    @staticmethod
    def _gate_increment_achievement_selection_is_stale(
        view, live_achievements
    ) -> bool:
        selected_keys = view.selected_custom_achievement_keys
        preview_by_key = {
            achievement.key: achievement
            for achievement in view.custom_achievements
            if achievement.key in selected_keys
        }
        live_by_key = {
            achievement.key: achievement
            for achievement in live_achievements
            if achievement.key in selected_keys
        }
        if preview_by_key.keys() != live_by_key.keys():
            return True
        return any(
            (
                preview_by_key[key].display_name != live_by_key[key].display_name
                or preview_by_key[key].role_id != live_by_key[key].role_id
            )
            for key in selected_keys
        )

    async def _execute_gate_increment_operation(
        self,
        source_message: discord.Message,
        moderator_id: int,
        *,
        selected_user_ids: set[int] | None = None,
    ) -> GateIncrementSnapshot:
        key = self._gate_increment_key(source_message)
        token = uuid4().hex
        if not await self._gate_increment_store.acquire_execution_lease(key, token):
            snapshot = await self._gate_increment_store.get_operation(key)
            if snapshot is None:
                raise RuntimeError("Gate increment operation disappeared")
            return snapshot

        try:
            _validate_gate_increment_configuration(source_message.guild)
            snapshot = await self._gate_increment_store.get_operation(key)
            if snapshot is None:
                raise RuntimeError("Gate increment operation disappeared")
            for member_plan in snapshot.members:
                if member_plan.state is MemberState.COMPLETED:
                    continue
                if selected_user_ids is not None and member_plan.user_id not in selected_user_ids:
                    continue
                await self._recover_gate_increment_member(
                    source_message.guild,
                    key,
                    member_plan,
                    moderator_id,
                    snapshot.custom_achievements,
                )
            return await self._gate_increment_store.finalize_operation(key)
        except Exception:
            await self._gate_increment_store.release_execution_lease(key, token)
            raise

    async def _recover_gate_increment_member(
        self,
        guild: discord.Guild,
        key: SourceMessageKey,
        member_plan,
        moderator_id: int,
        custom_achievements: tuple[GateIncrementAchievementPlan, ...] = (),
    ) -> None:
        await self._gate_increment_store.mark_member_in_progress(
            key, member_plan.position
        )
        if member_plan.user_id is None or member_plan.target_role_id is None:
            await self._gate_increment_store.mark_member_conflict(
                key, member_plan.position, "redacted"
            )
            return
        completed = False
        conflict_code = None
        failure_code = None
        try:
            member = await for_bot(self.bot).run(Priority.BACKGROUND, guild.fetch_member, member_plan.user_id)
            transition = plan_gate_transition(role.id for role in member.roles)
            recovery = classify_member_recovery(
                member_plan,
                transition.current_role_ids,
            )
            custom_keys = set(member_plan.custom_achievement_keys)
            extra_role_ids = tuple(
                achievement.role_id
                for achievement in custom_achievements
                if achievement.key in custom_keys and achievement.role_id is not None
            )
            required_role_ids = set(extra_role_ids)
            if member_plan.solo_awarded:
                required_role_ids.add(SINGLEPLAYER_GATE_COMPLETED_ROLE_ID)
            current_role_ids = {role.id for role in member.roles}
            if recovery is RecoveryAction.COMPLETE and required_role_ids.issubset(
                current_role_ids
            ):
                completed = True
            elif recovery is RecoveryAction.CONFLICT:
                conflict_code = "roles_changed"
            else:
                failure_code = await self._apply_fixed_gate_target(
                    guild,
                    member,
                    member_plan.target_role_id,
                    key,
                    moderator_id,
                    grant_solo=member_plan.solo_awarded,
                    extra_role_ids=extra_role_ids,
                )
                completed = failure_code is None
        except discord.NotFound:
            failure_code = "member_missing"
        except discord.Forbidden:
            failure_code = "forbidden"
        except discord.HTTPException:
            failure_code = "discord_error"

        if completed:
            await self._gate_increment_store.mark_member_completed(
                key, member_plan.position
            )
        elif conflict_code is not None:
            await self._gate_increment_store.mark_member_conflict(
                key, member_plan.position, conflict_code
            )
        else:
            await self._gate_increment_store.mark_member_failed(
                key, member_plan.position, failure_code or "unknown"
            )

    async def _apply_fixed_gate_target(
        self,
        guild: discord.Guild,
        member: discord.Member,
        target_role_id: int,
        key: SourceMessageKey,
        moderator_id: int,
        *,
        grant_solo: bool = False,
        extra_role_ids: tuple[int, ...] = (),
    ) -> str | None:
        if grant_solo:
            extra_role_ids = (*extra_role_ids, SINGLEPLAYER_GATE_COMPLETED_ROLE_ID)
        try:
            await self._set_gate_roles(
                guild, member, target_role_id, extra_role_ids=extra_role_ids,
                reason=discord_text(
                    'nhmisc_achievements.gate_increment_for_message_moderator',
                    message_id=key.message_id,
                    moderator_id=moderator_id,
                ),
            )
        except commands.UserFeedbackCheckFailure:
            return "role_missing"
        return None

    async def _publish_gate_increment_result(
        self,
        source_message: discord.Message,
        snapshot: GateIncrementSnapshot,
    ) -> bool:
        if (
            snapshot.operation.published_completed_count
            >= snapshot.operation.completed_count
        ):
            return True
        publication_token = uuid4().hex
        if not await self._gate_increment_store.acquire_publication_lease(
            snapshot.operation.key,
            publication_token,
        ):
            return True
        refreshed = await self._gate_increment_store.get_operation(
            snapshot.operation.key
        )
        if refreshed is None:
            await self._gate_increment_store.release_publication_lease(
                snapshot.operation.key,
                publication_token,
            )
            raise RuntimeError("Gate increment operation disappeared")
        snapshot = refreshed
        lines = []
        recipient_ids = []
        for member in snapshot.members:
            if (
                member.state is not MemberState.COMPLETED
                or member.user_id is None
                or member.target_role_id is None
            ):
                continue
            awards = [f"<@&{member.target_role_id}>"]
            if member.solo_awarded:
                awards.append(f"<@&{SINGLEPLAYER_GATE_COMPLETED_ROLE_ID}>")
            awards.extend(_gate_increment_custom_award_labels(snapshot, member))
            lines.append(f"<@{member.user_id}> " + " ".join(awards))
            recipient_ids.append(member.user_id)
        if not lines:
            await self._gate_increment_store.release_publication_lease(
                snapshot.operation.key,
                publication_token,
            )
            return True
        content = discord_text('nhmisc_achievements.congratulations') + "\n".join(lines)
        if len(content) > DISCORD_MESSAGE_CONTENT_LIMIT:
            await self._gate_increment_store.release_publication_lease(
                snapshot.operation.key,
                publication_token,
            )
            log.error(
                "Gate increment result exceeds Discord limit for message %s",
                source_message.id,
            )
            return False
        allowed_mentions = discord.AllowedMentions(
            users=[discord.Object(id=user_id) for user_id in recipient_ids],
            roles=False,
            everyone=False,
            replied_user=False,
        )
        return await self._deliver_gate_increment_result(
            source_message,
            snapshot,
            publication_token,
            content,
            allowed_mentions,
        )

    async def _deliver_gate_increment_result(
        self,
        source_message,
        snapshot: GateIncrementSnapshot,
        publication_token: str,
        content: str,
        allowed_mentions,
    ) -> bool:
        if snapshot.operation.result_message_id is not None:
            try:
                result_message = source_message.channel.get_partial_message(
                    snapshot.operation.result_message_id
                )
                await for_bot(self.bot).run(Priority.REPLY, result_message.edit,
                    content=content,
                    allowed_mentions=allowed_mentions,
                )
            except discord.HTTPException:
                await self._gate_increment_store.release_publication_lease(
                    snapshot.operation.key,
                    publication_token,
                )
                log.exception(
                    "Failed to update Gate increment result for message %s",
                    source_message.id,
                )
                return False
            await self._gate_increment_store.record_result_message(
                snapshot.operation.key,
                publication_token,
                snapshot.operation.result_channel_id or source_message.channel.id,
                snapshot.operation.result_message_id,
                snapshot.operation.completed_count,
            )
            return True
        try:
            result_message = await for_bot(self.bot).run_message(Priority.REPLY, source_message.channel.id, source_message.reply,
                content,
                allowed_mentions=allowed_mentions,
                nonce=f"gate-{snapshot.operation.operation_id}",
            )
        except discord.HTTPException:
            await self._gate_increment_store.release_publication_lease(
                snapshot.operation.key,
                publication_token,
            )
            log.exception(
                "Failed to publish Gate increment result for message %s",
                source_message.id,
            )
            return False
        await self._gate_increment_store.record_result_message(
            snapshot.operation.key,
            publication_token,
            result_message.channel.id,
            result_message.id,
            snapshot.operation.completed_count,
        )
        return True

    @staticmethod
    def _format_gate_increment_completion(
        snapshot: GateIncrementSnapshot,
        published: bool,
    ) -> str:
        operation = snapshot.operation
        if operation.state is OperationState.COMPLETED:
            status = discord_text('nhmisc_achievements.updated_users', completed_count=operation.completed_count)
        else:
            status = (
                discord_text(
                    'nhmisc_achievements.updated_users_changes_require_attention',
                    completed_count=operation.completed_count,
                    failed_count=operation.failed_count + operation.conflict_count,
                )
            )
        if operation.completed_count and not published:
            status += discord_text('nhmisc_achievements.roles_changed_but_congratulations_could_not_be')
        return status

    async def _finish_gate_increment_review(
        self,
        interaction,
        view,
        status: str,
        *,
        success: bool = False,
    ) -> None:
        view.stop()
        if success:
            await interaction.delete_original_response()
            return
        if view.ephemeral:
            await interaction.edit_original_response(
                content=status,
                embed=None,
                view=None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if view.message is not None:
            try:
                await for_bot(self.bot).delete_message(Priority.REPLY, view.message, reason=DeletionReason.TEMPORARY)
            except discord.HTTPException:
                pass
        await send_followup(
            interaction,
            status,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _fetch_gate_increment_source(
        self, key: SourceMessageKey
    ) -> discord.Message:
        guild = self.bot.get_guild(key.guild_id)
        if guild is None:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.the_source_server_is_unavailable')
            )
        channel = guild.get_channel(key.channel_id) or self.bot.get_channel(
            key.channel_id
        )
        if channel is None:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.the_source_channel_is_unavailable')
            )
        try:
            return await for_bot(self.bot).run(Priority.BACKGROUND, channel.fetch_message, key.message_id)
        except (discord.NotFound, discord.Forbidden) as error:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_achievements.the_source_message_is_unavailable')
            ) from error

    async def _recover_interrupted_gate_increments(self) -> None:
        try:
            interrupted = await self._gate_increment_store.list_interrupted_operations()
        except Exception as error:
            log.exception("Failed to read interrupted Gate increments")
            guilds = approved_guilds(self.bot)
            if guilds:
                await self.report_operational_error(
                    guild_id=guilds[0].id,
                    source="NHMisc",
                    action="read interrupted Gate increments",
                    error=error,
                )
            return
        for snapshot in interrupted:
            try:
                source_message = await self._fetch_gate_increment_source(
                    snapshot.operation.key
                )
                recovered = await self._execute_gate_increment_operation(
                    source_message,
                    snapshot.operation.moderator_id or self.bot.user.id,
                )
                await self._publish_gate_increment_moderation_log(
                    source_message,
                    recovered.operation.moderator_id or self.bot.user.id,
                    recovered,
                )
                await self._publish_gate_increment_result(
                    source_message,
                    recovered,
                )
            except Exception as error:
                log.exception(
                    "Failed to recover Gate increment for message %s",
                    snapshot.operation.key.message_id,
                )
                await self.report_operational_error(
                    guild_id=snapshot.operation.key.guild_id,
                    source="NHMisc",
                    action="recover interrupted Gate increment",
                    error=error,
                    channel_id=snapshot.operation.key.channel_id,
                    message_id=snapshot.operation.key.message_id,
                )

    @commands.command(name="tierdistribution")
    @commands.guild_only()
    @message_doc('nhmisc_achievements.help.tierdistribution')
    async def tierdistribution(self, ctx: commands.Context) -> None:
        resolved_tiers = []
        for label, emoji_name, emoji_id, role_id in TIER_DISTRIBUTION_ROLES:
            role = _require_guild_role(
                ctx.guild,
                role_id,
                report_name=discord_text('nhmisc_achievements.tier_distribution'),
                role_label=label,
            )
            resolved_tiers.append((emoji_name, emoji_id, role))

        resolved_gate_roles = [
            _require_guild_role(
                ctx.guild,
                role_id,
                report_name=discord_text('nhmisc_achievements.tier_distribution'),
                role_label=discord_text('nhmisc_achievements.gate_tier', tier=tier),
            )
            for tier, role_id in enumerate(GATE_TIER_ROLE_IDS, start=1)
        ]

        tier_bucket_counts = await self._count_highest_role_buckets(
            ctx.guild,
            tuple(role.id for _, _, role in resolved_tiers),
        )
        tier_counts = [
            (emoji_name, emoji_id, count)
            for (emoji_name, emoji_id, _), count in zip(
                resolved_tiers, tier_bucket_counts, strict=True
            )
        ]
        gate_count = await self._count_role_expression(
            ctx.guild,
            " OR ".join(str(role.id) for role in resolved_gate_roles),
        )
        total_count = sum(count for _, _, count in tier_counts) + gate_count

        def format_count(count: int) -> str:
            player_label = discord_text('nhmisc.player_2') if count == 1 else discord_text('nhmisc.players_2')
            percentage = count / total_count * 100 if total_count else 0.0
            return discord_text("nhmisc.tier_count", count=count, player_label=player_label, percentage=percentage)

        lines = [
            f"<:{emoji_name}:{emoji_id}> — {format_count(count)}"
            for emoji_name, emoji_id, count in tier_counts
        ]
        lines.append(
            f"<:{STARGATE_EMOJI_NAME}:{STARGATE_EMOJI_ID}> — "
            f"{format_count(gate_count)}"
        )

        embed = discord.Embed(
            title=discord_text('nhmisc_achievements.current_tier_distribution'),
            description="\n".join(lines),
            color=discord.Color.blue(),
        )
        await send_reply(ctx, embed=embed)

    @nhmisc.group(name="stickyroles", invoke_without_command=True)
    @message_doc('nhmisc.help.nhmisc_stickyroles')
    async def nhmisc_stickyroles(self, ctx: commands.Context) -> None:
        await self._require_manage_guild(ctx)
        role_ids = sorted(await self._manual_sticky_roles(ctx.guild))
        role_lines = [discord_text('nhmisc.configured_roles', role_ids_count=len(role_ids))]
        for role_id in role_ids[:10]:
            role = ctx.guild.get_role(role_id)
            role_lines.append(
                role.mention if role is not None else discord_text('nhmisc.configured_role_is_missing')
            )
        if len(role_ids) > 10:
            role_lines.append(discord_text('nhmisc.and_more_3', role_ids_count=len(role_ids) - 10))

        await self._send_nhmisc_overview(
            ctx,
            title=discord_text('nhmisc.sticky_roles'),
            check_member=self._check_manage_guild,
            current=tuple(role_lines),
        )

    @nhmisc_stickyroles.command(name="add")
    @message_doc('nhmisc.help.nhmisc_stickyroles_add')
    async def nhmisc_stickyroles_add(self, ctx: commands.Context, role: str) -> None:
        await self._require_manage_guild(ctx)
        role_id = self._parse_role_id(role)
        if role_id in await self._moderation_sticky_roles(ctx.guild):
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc.sticky_role_managed'))
        discord_role = ctx.guild.get_role(role_id)
        if discord_role is None:
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc.that_role_does_not_exist_on_this'))
        if not self._can_restore_role(ctx.guild, discord_role):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc.i_cannot_restore_that_role_check_manage')
            )
        await require_role_below_member(self.bot, ctx.guild, ctx.author, discord_role)

        added = await self._sticky_roles.add_sticky_role(ctx.guild.id, role_id)
        if added:
            await send_reply(
                ctx, discord_text('nhmisc.is_now_sticky', discord_role_mention=discord_role.mention),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await send_reply(
                ctx, discord_text('nhmisc.is_already_sticky', discord_role_mention=discord_role.mention),
                allowed_mentions=discord.AllowedMentions.none(),
            )

    @nhmisc_stickyroles.command(name="remove")
    @message_doc('nhmisc.help.nhmisc_stickyroles_remove')
    async def nhmisc_stickyroles_remove(self, ctx: commands.Context, role: str) -> None:
        await self._require_manage_guild(ctx)
        role_id = self._parse_role_id(role)
        if role_id in await self._moderation_sticky_roles(ctx.guild):
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc.sticky_role_managed'))
        config_exists, saved_rows = await self._sticky_roles.get_role_state(
            ctx.guild.id, role_id
        )
        if not config_exists and saved_rows == 0:
            await send_reply(
                ctx, discord_text(
                    'nhmisc.is_not_present_in_the_sticky_role',
                    format_role_reference=self._format_role_reference(ctx.guild, role_id),
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await self._prompt_sticky_role_db_action(
            guild=ctx.guild,
            channel=ctx.channel,
            role_id=role_id,
            role_name=self._role_name_for_prompt(ctx.guild, role_id),
            config_exists=config_exists,
            saved_rows=saved_rows,
            reason=discord_text('nhmisc.manual_remove_command'),
            requester=ctx.author,
        )

    @nhmisc_stickyroles.command(name="list")
    @message_doc('nhmisc.help.nhmisc_stickyroles_list')
    async def nhmisc_stickyroles_list(self, ctx: commands.Context) -> None:
        await self._require_manage_guild(ctx)
        role_ids = await self._manual_sticky_roles(ctx.guild)
        if not role_ids:
            await send_reply(ctx, discord_text('nhmisc.no_sticky_roles_are_configured_on_this'))
            return

        lines = [discord_text('nhmisc.sticky_roles_2')]
        for role_id in sorted(role_ids):
            lines.append(f"- {self._format_role_reference(ctx.guild, role_id)}")
        await self._send_paginated_text(ctx, "\n".join(lines))

    @nhmisc_stickyroles.command(name="scan")
    @message_doc('nhmisc.help.nhmisc_stickyroles_scan')
    async def nhmisc_stickyroles_scan(self, ctx: commands.Context) -> None:
        await self._require_manage_guild(ctx)
        existing_role_ids = {role.id for role in ctx.guild.roles}
        orphaned_roles = await self._sticky_roles.get_orphaned_roles(
            ctx.guild.id, existing_role_ids
        )
        managed = await self._moderation_sticky_roles(ctx.guild)
        orphaned_roles = [row for row in orphaned_roles if row[0] not in managed]
        if not orphaned_roles:
            await send_reply(ctx, discord_text('nhmisc.no_sticky_role_db_entries_need_review'))
            return

        await send_reply(
            ctx, discord_text(
                'nhmisc.found_sticky_role_db_entries_that_need',
                orphaned_roles_count=len(orphaned_roles),
            )
        )
        for role_id, config_exists, saved_rows in orphaned_roles:
            await self._prompt_sticky_role_db_action(
                guild=ctx.guild,
                channel=ctx.channel,
                role_id=role_id,
                role_name=None,
                config_exists=config_exists,
                saved_rows=saved_rows,
                reason=discord_text('nhmisc.manual_orphan_scan'),
                requester=ctx.author,
            )

    @nhmisc_stickyroles.group(name="debuglogging", invoke_without_command=True)
    @message_doc('nhmisc.help.nhmisc_stickyroles_debuglogging')
    async def nhmisc_stickyroles_debuglogging(self, ctx: commands.Context) -> None:
        await self._require_manage_guild(ctx)
        config = await self.config.guild(ctx.guild).all()
        await self._send_nhmisc_overview(
            ctx,
            title=discord_text('nhmisc.sticky_role_debug_logging'),
            check_member=self._check_manage_guild,
            current=(
                discord_text('nhmisc.enabled_2')
                + (discord_text('nhmisc.yes') if config["sticky_debug_logging_enabled"] else discord_text('nhmisc.no')),
                discord_text('nhmisc.destination_process_log'),
            ),
        )

    @nhmisc_stickyroles_debuglogging.command(name="toggle")
    @message_doc('nhmisc.help.nhmisc_stickyroles_debuglogging_toggle')
    async def nhmisc_stickyroles_debuglogging_toggle(
        self, ctx: commands.Context, enabled: bool
    ) -> None:
        await self._require_manage_guild(ctx)
        await self.config.guild(ctx.guild).sticky_debug_logging_enabled.set(enabled)
        state = discord_text('nhmisc.enabled_3') if enabled else discord_text('nhmisc.disabled')
        await send_reply(ctx, discord_text('nhmisc.sticky_role_debug_logging_2', state=state))

    @nhmisc.group(name="activity", invoke_without_command=True)
    @message_doc('nhmisc_activity.help.nhmisc_activity')
    async def nhmisc_activity(self, ctx: commands.Context) -> None:
        await self._require_activity_staff(ctx)
        config = await self.config.guild(ctx.guild).all()
        history_days = config["activity_history_retention_days"]
        if history_days < 0:
            history_label = discord_text('nhmisc.unlimited')
        elif history_days == 0:
            history_label = discord_text('nhmisc.disabled_2')
        else:
            history_label = discord_text('nhmisc.days', history_days=history_days)

        await self._send_nhmisc_overview(
            ctx,
            title=discord_text('nhmisc.activity_tracking'),
            check_member=self._check_activity_staff,
            current=(
                discord_text(
                    'nhmisc.summary_channel',
                    configured_channel_label=self._configured_channel_label(ctx.guild, config['activity_channel']),
                ),
                discord_text(
                    'nhmisc.detail_retention_days',
                    activity_detail_retention_days=config['activity_detail_retention_days'],
                ),
                discord_text('nhmisc.history_retention', history_label=history_label),
            ),
        )

    @nhmisc_activity.command(name="channel", usage="[channel|clear]")
    @message_doc('nhmisc_activity.help.nhmisc_activity_channel')
    async def nhmisc_activity_channel(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | str | None = None,
    ) -> None:
        if isinstance(channel, str):
            await self._require_manage_guild(ctx)
            if channel.casefold() != "clear":
                raise commands.UserFeedbackCheckFailure(discord_text('nhmisc.provide_a_channel_or_use_clear'))
            await self.config.guild(ctx.guild).activity_channel.set(None)
            await send_reply(ctx, discord_text('nhmisc_activity.activity_summary_channel_cleared'))
            return
        if channel is None:
            await self._require_activity_staff(ctx)
            await self._show_log_destination(
                ctx, title=discord_text('nhmisc_activity.activity_summary'), config_key="activity_channel"
            )
            return
        await self._require_manage_guild(ctx)
        missing_permissions = self._support.missing_log_permissions(ctx.guild, channel)
        if missing_permissions is not None:
            raise commands.UserFeedbackCheckFailure(missing_permissions)

        await self.config.guild(ctx.guild).activity_channel.set(channel.id)
        await send_reply(ctx, discord_text('nhmisc_activity.activity_summary_channel_set_to', channel_mention=channel.mention))

    @nhmisc_activity.command(name="current")
    @message_doc('nhmisc_activity.help.nhmisc_activity_current')
    async def nhmisc_activity_current(self, ctx: commands.Context) -> None:
        await self._require_activity_staff(ctx)
        await self._close_stale_activity_days_for_guild(ctx.guild, send_reports=True)
        today = self._utc_today()
        summary = await self._activity_store.build_current_summary(
            ctx.guild.id, today, ctx.guild.member_count or 0
        )
        if summary is None:
            await send_reply(ctx, discord_text('nhmisc_activity.no_activity_data_has_been_collected_for'))
            return

        await send_reply(ctx, embed=self._build_daily_summary_embed(summary, title_prefix=discord_text('nhmisc_activity.current_day')))

    @nhmisc_activity.command(name="latest")
    @message_doc('nhmisc_activity.help.nhmisc_activity_latest')
    async def nhmisc_activity_latest(self, ctx: commands.Context) -> None:
        await self._require_activity_staff(ctx)
        await self._close_stale_activity_days_for_guild(ctx.guild, send_reports=True)
        summary = await self._activity_store.get_latest_summary(ctx.guild.id)
        if summary is None:
            await send_reply(ctx, discord_text('nhmisc_activity.no_retained_daily_activity_summary_is_available'))
            return

        await send_reply(ctx, embed=self._build_daily_summary_embed(summary, title_prefix=discord_text('nhmisc_activity.latest_day')))

    @nhmisc_activity.command(name="timeline")
    @message_doc('nhmisc_activity.help.nhmisc_activity_timeline')
    async def nhmisc_activity_timeline(self, ctx: commands.Context, days: int) -> None:
        await self._require_activity_staff(ctx)
        await self._close_stale_activity_days_for_guild(ctx.guild, send_reports=True)
        if days < 1:
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc.days_must_be_at_least_1'))

        config = await self.config.guild(ctx.guild).all()
        history_retention = int(config["activity_history_retention_days"])
        if history_retention == 0:
            await send_reply(ctx, discord_text('nhmisc_activity.historical_activity_summaries_are_not_retained_on'))
            return
        if history_retention > 0 and days > history_retention:
            days = history_retention

        end_date = self._utc_today() - timedelta(days=1)
        timeline = await self._activity_store.get_timeline(ctx.guild.id, end_date, days)
        top_channels = await self._activity_store.get_timeline_top_channels(
            ctx.guild.id, end_date, days
        )
        await send_reply(ctx, embed=self._build_timeline_embed(timeline, top_channels, days))

    @nhmisc_activity.command(name="channelstats")
    @message_doc('nhmisc_activity.help.nhmisc_activity_channelstats')
    async def nhmisc_activity_channelstats(
        self, ctx: commands.Context, channel: discord.TextChannel, days: int
    ) -> None:
        await self._require_activity_staff(ctx)
        await self._close_stale_activity_days_for_guild(ctx.guild, send_reports=True)
        if days < 1:
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc.days_must_be_at_least_1'))

        config = await self.config.guild(ctx.guild).all()
        history_retention = int(config["activity_history_retention_days"])
        detail_retention = max(1, int(config["activity_detail_retention_days"]))
        if history_retention == 0:
            days = min(days, detail_retention)
        elif history_retention > 0:
            days = min(days, max(history_retention, detail_retention))

        timeline = await self._activity_store.get_channel_timeline(
            ctx.guild.id,
            channel.id,
            None,
            self._utc_today(),
            days,
        )
        await send_reply(ctx, embed=self._build_channel_timeline_embed(channel, timeline, days))

    @nhmisc_activity.command(name="verify")
    @message_doc('nhmisc_activity.help.nhmisc_activity_verify')
    async def nhmisc_activity_verify(self, ctx: commands.Context) -> None:
        await self._require_activity_staff(ctx)
        today = self._utc_today()
        report = await self._activity_store.verify_open_day_consistency(ctx.guild.id, today)
        await send_reply(ctx, embed=self._build_activity_consistency_embed(report, today))

    @nhmisc_activity.command(name="dbsize")
    @message_doc('nhmisc_activity.help.nhmisc_activity_dbsize')
    async def nhmisc_activity_dbsize(self, ctx: commands.Context) -> None:
        await self._require_activity_staff(ctx)
        stats = await self._activity_store.get_database_stats()
        await send_reply(ctx, embed=self._build_activity_database_stats_embed(stats))

    @nhmisc_activity.command(name="retention")
    @message_doc('nhmisc_activity.help.nhmisc_activity_retention')
    async def nhmisc_activity_retention(self, ctx: commands.Context, days: int) -> None:
        await self._require_manage_guild(ctx)
        if days < 1:
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc_activity.detail_retention_must_be_at_least_1'))

        cutoff = self._utc_today() - timedelta(days=days - 1)
        rows_to_delete = await self._activity_store.count_detail_rows_older_than(
            ctx.guild.id, cutoff
        )
        if rows_to_delete:
            confirmed = await self._confirm_retention_delete(
                ctx,
                (
                    discord_text(
                        'nhmisc_activity.changing_detail_retention_to_days_will_permanently',
                        days=days,
                        rows_to_delete=rows_to_delete,
                        isoformat=cutoff.isoformat(),
                        RETENTION_CONFIRMATION=RETENTION_CONFIRMATION,
                    )
                ),
            )
            if not confirmed:
                return
            deleted = await self._activity_store.prune_detail_rows_older_than(ctx.guild.id, cutoff)
            await send_reply(ctx, discord_text('nhmisc_activity.deleted_detail_rows', deleted=deleted))

        await self.config.guild(ctx.guild).activity_detail_retention_days.set(days)
        await send_reply(ctx, discord_text('nhmisc_activity.activity_detail_retention_set_to_days', days=days))

    @nhmisc_activity.command(name="historyretention")
    @message_doc('nhmisc_activity.help.nhmisc_activity_history_retention')
    async def nhmisc_activity_history_retention(self, ctx: commands.Context, days: int) -> None:
        await self._require_manage_guild(ctx)
        if days < -1:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_activity.history_retention_must_be_1_0_or')
            )

        cutoff = self._history_retention_cutoff(days, self._utc_today())
        summary_rows = top_rows = channel_rows = 0
        if cutoff is not None:
            (
                summary_rows,
                top_rows,
                channel_rows,
            ) = await self._activity_store.count_history_rows_older_than(ctx.guild.id, cutoff)
        if summary_rows or top_rows or channel_rows:
            confirmed = await self._confirm_retention_delete(
                ctx,
                (
                    discord_text(
                        'nhmisc_activity.changing_history_retention_to_will_permanently_delete',
                        days=days,
                        summary_rows=summary_rows,
                        top_rows=top_rows,
                        channel_rows=channel_rows,
                        isoformat=cutoff.isoformat(),
                        RETENTION_CONFIRMATION=RETENTION_CONFIRMATION,
                    )
                ),
            )
            if not confirmed:
                return
            (
                deleted_summary,
                deleted_top,
                deleted_channel,
            ) = await self._activity_store.prune_history_rows_older_than(ctx.guild.id, cutoff)
            await send_reply(
                ctx, discord_text(
                    'nhmisc_activity.deleted_daily_summary_rows_top_channel_rows',
                    deleted_summary=deleted_summary,
                    deleted_top=deleted_top,
                    deleted_channel=deleted_channel,
                )
            )

        await self.config.guild(ctx.guild).activity_history_retention_days.set(days)
        await send_reply(ctx, discord_text('nhmisc_activity.activity_history_retention_set_to', days=days))

    @nhmisc.group(
        name="usermodstats",
        invoke_without_command=True,
        usage="<target> <range>",
        brief=discord_text('nhmisc_activity.show_activity_for_a_user_and_range'),
        extras={"read_help": discord_text('nhmisc_activity.list_user_activity_reports')},
    )
    @message_doc('nhmisc_activity.help.nhmisc_usermodstats')
    async def nhmisc_usermodstats(
        self,
        ctx: commands.Context,
        target: str | None = None,
        range_text: str | None = None,
    ) -> None:
        await self._require_activity_staff(ctx)
        if target is None and range_text is None:
            await self._send_nhmisc_overview(ctx, title=discord_text('nhmisc_activity.user_activity_reports'))
            return
        if target is None or range_text is None:
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc_activity.pass_a_user_and_a_range'))
        await self._report_user_modstats(ctx, target, range_text)

    @nhmisc_usermodstats.command(name="user", usage="<target> <range>")
    @message_doc('nhmisc_activity.help.nhmisc_usermodstats_user')
    async def nhmisc_usermodstats_user(
        self, ctx: commands.Context, target: str, range_text: str
    ) -> None:
        await self._report_user_modstats(ctx, target, range_text)

    async def _report_user_modstats(
        self, ctx: commands.Context, target: str, range_text: str
    ) -> None:
        await self._require_activity_staff(ctx)
        await self._close_stale_activity_days_for_guild(ctx.guild, send_reports=True)
        user_id = self._parse_user_id(target)
        days = self._parse_range_days(range_text)
        days = await self._cap_detail_days(ctx.guild, days)
        end_date = self._utc_today()
        stats = await self._activity_store.get_user_stats(ctx.guild.id, user_id, end_date, days)

        title = discord_text(
            'nhmisc_activity.user_activity',
            format_user_reference=self._format_user_reference(ctx.guild, user_id),
        )
        await send_reply(ctx, embed=self._build_user_stats_embed(title, stats, days))

    @nhmisc_usermodstats.command(name="channel")
    @message_doc('nhmisc_activity.help.nhmisc_usermodstats_channel')
    async def nhmisc_usermodstats_channel(
        self,
        ctx: commands.Context,
        target: str,
        channel_text: str,
        range_text: str,
    ) -> None:
        await self._require_activity_staff(ctx)
        await self._close_stale_activity_days_for_guild(ctx.guild, send_reports=True)
        user_id = self._parse_user_id(target)
        days = self._parse_range_days(range_text)
        days = await self._cap_detail_days(ctx.guild, days)
        end_date = self._utc_today()
        channel = self._resolve_text_channel_or_thread(ctx.guild, channel_text)
        parent_channel_id = self._activity_parent_channel_id(channel)
        thread_id = self._activity_thread_id(channel)
        stats = await self._activity_store.get_user_channel_stats(
            ctx.guild.id,
            user_id,
            parent_channel_id,
            thread_id,
            thread_id is None,
            end_date,
            days,
        )

        title = (
            discord_text(
                'nhmisc_activity.user_channel_activity',
                format_user_reference=self._format_user_reference(ctx.guild, user_id),
                format_activity_location=self._format_activity_location(ctx.guild, parent_channel_id, thread_id),
            )
        )
        await send_reply(ctx, embed=self._build_user_channel_stats_embed(title, stats, days))

    @nhmisc_usermodstats.command(name="channels")
    @message_doc('nhmisc_activity.help.nhmisc_usermodstats_channels')
    async def nhmisc_usermodstats_channels(
        self, ctx: commands.Context, target: str, range_text: str
    ) -> None:
        await self._require_activity_staff(ctx)
        await self._close_stale_activity_days_for_guild(ctx.guild, send_reports=True)
        user_id = self._parse_user_id(target)
        days = self._parse_range_days(range_text)
        days = await self._cap_detail_days(ctx.guild, days)
        end_date = self._utc_today()
        distribution = await self._activity_store.get_user_channel_distribution(
            ctx.guild.id, user_id, end_date, days
        )

        title = discord_text(
            'nhmisc_activity.user_channel_distribution',
            format_user_reference=self._format_user_reference(ctx.guild, user_id),
        )
        await send_reply(
            ctx, embed=self._build_user_channel_distribution_embed(ctx.guild, title, distribution, days)
        )

    @commands.command(name="emojireport", ignore_extra=False)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc_activity.help.nhmisc_emojireport')
    async def nhmisc_emojireport(self, ctx: commands.Context) -> None:
        self._require_emoji_intents("all")
        catalog = [
            (EmojiInfo(emoji.id, emoji.name, emoji.animated), emoji.created_at.date())
            for emoji in ctx.guild.emojis
        ]
        if not catalog:
            await send_reply(ctx, discord_text('nhmisc_activity.this_server_has_no_custom_emoji'))
            return
        rows = await self._activity_store.get_emoji_report(ctx.guild.id, self._utc_today(), catalog)
        try:
            export = await asyncio.to_thread(
                build_csv_export,
                [discord_text("nhmisc_activity.emoji_export_emoji"), discord_text('nhmisc_activity.emoji_id'), discord_text("nhmisc_activity.emoji_export_animated"), discord_text("nhmisc_activity.emoji_export_messages"), discord_text('nhmisc_activity.reaction_balance'), discord_text('nhmisc_activity.total_uses'),
                 discord_text('nhmisc_activity.tracking_since_utc'), discord_text('nhmisc_activity.tracking_days'), discord_text('nhmisc_activity.uses_per_day')],
                ((row.usage.emoji.name, str(row.usage.emoji_id), row.usage.emoji.animated,
                  row.usage.message_uses, row.usage.reaction_uses, row.usage.total,
                  row.tracked_since.isoformat(), row.tracked_days, f"{row.uses_per_day:.4f}")
                 for row in rows),
                ctx.guild.filesize_limit,
                "emoji-report",
            )
        except ExportTooLarge as error:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_activity.the_emoji_report_exceeds_this_server_s')
            ) from error
        unused = [row for row in rows if row.usage.total == 0]
        used = [row for row in rows if row.usage.total > 0]
        embed = discord.Embed(
            title=discord_text('nhmisc_activity.emoji_usage_report', name=ctx.guild.name),
            description=(
                discord_text(
                    'nhmisc_activity.current_server_emoji_zero_recorded_uses_csv',
                    rows_count=len(rows),
                    unused_count=len(unused),
                )
            ),
            color=discord.Color.blue(),
        )
        embed.add_field(
            name=discord_text('nhmisc_activity.zero_use_examples'),
            value=" ".join(row.usage.emoji.mention for row in unused[:10]) or discord_text('nhmisc_activity.none_2'),
            inline=False,
        )
        embed.add_field(
            name=discord_text('nhmisc_activity.lowest_nonzero_use_rates'),
            value="\n".join(
                discord_text('nhmisc_activity.day', mention=row.usage.emoji.mention, uses_per_day=row.uses_per_day)
                for row in used[:10]
            ) or discord_text('nhmisc_activity.no_recorded_usage'),
            inline=False,
        )
        await send_reply(
            ctx, embed=embed, file=discord.File(io.BytesIO(export.data), filename=export.filename),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @commands.command(
        name="emojichart",
        usage="[channel_or_thread] <all|days> [amount] [messages|reactions|all]",
    )
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc_activity.help.nhmisc_emojichart')
    async def nhmisc_emojichart(self, ctx: commands.Context, *, arguments: str = "") -> None:
        tokens = arguments.split()
        if not tokens:
            await ctx.send_help(ctx.command)
            return
        target = None
        if tokens and (
            tokens[0].startswith("<#")
            or (tokens[0].isdigit() and len(tokens[0]) >= DISCORD_SNOWFLAKE_MIN_DIGITS)
        ):
            target = self._resolve_text_channel_or_thread(ctx.guild, tokens.pop(0))
            if not target.permissions_for(ctx.author).view_channel:
                raise commands.UserFeedbackCheckFailure(discord_text('nhmisc_activity.you_cannot_view_that_channel_or_thread'))
        mode = "all"
        if tokens and tokens[-1].lower() in {"all", "messages", "reactions"}:
            mode = tokens.pop().lower()
        period = tokens.pop(0).lower() if tokens else "all"
        if period in {"all", "summary"}:
            days = None
        elif period.isdecimal() and 1 <= int(period) <= 30:
            days = int(period)
        else:
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc_activity.use_all_for_the_full_history_or'))
        amount = DEFAULT_CHATCHART_USER_COUNT
        if tokens:
            amount_text = tokens.pop(0)
            if not amount_text.isdecimal() or not 1 <= int(amount_text) <= MAX_CHATCHART_USER_COUNT:
                raise commands.UserFeedbackCheckFailure(discord_text('nhmisc_activity.use_an_amount_from_1_through_20'))
            amount = int(amount_text)
        if tokens:
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc_activity.use_all_messages_or_reactions_as_the'))
        self._require_emoji_intents(mode)
        await self._close_stale_activity_days_for_guild(ctx.guild, send_reports=True)
        counts = await self._activity_store.get_emoji_counts(
            ctx.guild.id, self._utc_today(), days, target.id if target is not None else None
        )
        counts = sorted(counts, key=lambda row: (-self._emoji_chart_value(row, mode), row.emoji_id))
        counts = [row for row in counts if self._emoji_chart_value(row, mode) > 0]
        if not counts:
            scope = discord_text('nhmisc_activity.in', target_name=target.name) if target is not None else discord_text('nhmisc_activity.on_this_server')
            await send_reply(ctx, discord_text('nhmisc_activity.no_emoji_usage_recorded_for_this_period', scope=scope), allowed_mentions=discord.AllowedMentions.none())
            return
        period_label = discord_text('nhmisc_activity.all_time') if days is None else discord_text('nhmisc_activity.last_days_utc', days=days)
        location = f"#{target.name}" if target is not None else ctx.guild.name
        selected = counts[:amount]
        row_icons = await self._load_emoji_chart_icons(selected)
        file = await asyncio.to_thread(
            render_ranked_donut_chart,
            [(f":{row.emoji.name}:", self._emoji_chart_value(row, mode)) for row in selected],
            other_count=sum(self._emoji_chart_value(row, mode) for row in counts[amount:]),
            title=discord_text(
                'nhmisc_activity.emoji_usage',
                target=location if target is not None else discord_text("nhmisc_activity.emoji_chart_server"),
                period_label=period_label,
            ),
            context_label=ctx.guild.name,
            center_unit=discord_text('nhmisc_activity.uses'),
            donut_title=discord_text('nhmisc_activity.emoji_share', mode=mode),
            filename="emojichart.png",
            row_icons=row_icons,
        )
        ranking = "\n".join(
            discord_text(
                'nhmisc_activity.messages_reactions_total',
                index=index,
                mention=row.emoji.mention,
                message_uses=row.message_uses,
                reaction_uses=row.reaction_uses,
                total=row.total,
            )
            for index, row in enumerate(selected, start=1)
        )
        embed = discord.Embed(
            title=discord_text('nhmisc_activity.emoji_usage_2', location=location),
            description=discord_text("nhmisc_activity.emoji_chart_description", period_label=period_label, ranking=ranking),
            color=discord.Color.blue(),
        )
        await send_reply(ctx, embed=embed, file=file, allowed_mentions=discord.AllowedMentions.none())

    async def _load_emoji_chart_icons(self, rows: list[EmojiCount]) -> list[bytes | None]:
        timeout = aiohttp.ClientTimeout(total=6, connect=3)
        async with aiohttp.ClientSession(
            timeout=timeout, connector=aiohttp.TCPConnector(limit=4),
        ) as session:
            async def read_icon(row: EmojiCount) -> bytes | None:
                url = (
                    f"https://cdn.discordapp.com/emojis/{row.emoji_id}.webp"
                    "?size=64&quality=lossless"
                )
                try:
                    async with session.get(url, allow_redirects=False) as response:
                        if response.status != 200:
                            return None
                        data = bytearray()
                        async for chunk in response.content.iter_chunked(16 * 1024):
                            data.extend(chunk)
                            if len(data) > MAX_EMOJI_ICON_BYTES:
                                return None
                        return bytes(data)
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    return None

            return list(await asyncio.gather(*(read_icon(row) for row in rows)))

    @staticmethod
    def _emoji_chart_value(row: EmojiCount, mode: str) -> int:
        if mode == "messages":
            return row.message_uses
        if mode == "reactions":
            return row.reaction_uses
        return row.total

    def _require_emoji_intents(self, mode: str) -> None:
        intents = self.bot.intents
        if not intents.emojis_and_stickers:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_activity.guild_expressions_intent_is_required_to_keep')
            )
        if mode in {"all", "messages"} and not (intents.guild_messages and intents.message_content):
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_activity.guild_messages_and_message_content_intents_are')
            )
        if mode in {"all", "reactions"} and not intents.guild_reactions:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_activity.guild_message_reactions_intent_is_required_to')
            )

    @commands.command(
        name="chatchart",
        usage="[channel_or_thread] <days> [amount]",
    )
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc('nhmisc_activity.help.nhmisc_chatchart')
    async def nhmisc_chatchart(
        self,
        ctx: commands.Context,
        target_or_days: str | None = None,
        days_or_amount: int | None = None,
        amount: int | None = None,
    ) -> None:
        if target_or_days is None:
            await ctx.send_help(ctx.command)
            return
        await self._require_activity_staff(ctx)
        target, days, amount = self._resolve_chatchart_request(
            ctx,
            target_or_days,
            days_or_amount,
            amount,
        )
        if target is not ctx.channel and not target.permissions_for(ctx.author).view_channel:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_activity.you_cannot_view_that_channel_or_thread')
            )
        await self._close_stale_activity_days_for_guild(ctx.guild, send_reports=True)
        if days < 1:
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc.days_must_be_at_least_1'))
        if not 1 <= amount <= MAX_CHATCHART_USER_COUNT:
            raise commands.UserFeedbackCheckFailure(
                discord_text(
                    'nhmisc_activity.amount_must_be_between_1_and',
                    MAX_CHATCHART_USER_COUNT=MAX_CHATCHART_USER_COUNT,
                )
            )

        days = await self._cap_detail_days(ctx.guild, days)
        channel_id = self._activity_parent_channel_id(target)
        counts = await self._activity_store.get_channel_user_counts(
            ctx.guild.id,
            channel_id,
            self._activity_thread_id(target),
            self._utc_today(),
            days,
        )
        if not counts:
            await send_reply(ctx, discord_text('nhmisc_activity.no_retained_activity_data_for_this_channel', days=days))
            return

        file = await self._build_chatchart_file(
            ctx.guild,
            counts,
            days,
            self._chatchart_location_label(target),
            amount,
        )
        content = discord_text('nhmisc_activity.one_is_a_bit_low_no') if amount == 1 else None
        await send_reply(
            ctx, content,
            file=file,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @nhmisc.command(name="topyapper")
    @message_doc('nhmisc_activity.help.nhmisc_topyapper')
    async def nhmisc_topyapper(
        self, ctx: commands.Context, days: int, amount: int
    ) -> None:
        await self._send_yapper_ranking(ctx, days, amount)

    @commands.command(name="selfchart")
    @commands.guild_only()
    @message_doc('nhmisc_activity.help.selfchart')
    async def selfchart(self, ctx: commands.Context) -> None:
        days = await self._cap_detail_days(ctx.guild, 7)
        stats = await self._activity_store.get_user_stats(
            ctx.guild.id, ctx.author.id, self._utc_today(), days
        )
        embed = self._build_selfchart_embed(ctx.author, stats, days)
        await send_reply(ctx, embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @commands.Cog.listener()
    async def on_thread_create(self, thread: discord.Thread) -> None:
        """Pin the starter message for a new post in a configured forum."""
        await self._forum_autopin.handle_thread_create(thread)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: discord.abc.GuildChannel) -> None:
        """Drop autopin configuration for a deleted forum."""
        await self._forum_autopin.handle_channel_delete(channel)

    @commands.Cog.listener()
    async def on_member_remove(self, member: discord.Member) -> None:
        """Snapshot configured sticky roles when a member leaves."""
        configured_roles = await self._sticky_roles.get_sticky_roles(member.guild.id)
        configured_roles = configured_roles | await self._moderation_sticky_roles(member.guild)
        if not configured_roles:
            await self._send_sticky_debug_log(
                member.guild,
                (
                    discord_text(
                        'nhmisc.sticky_role_snapshot_write_skipped_user_reason',
                        member_mention=member.mention,
                        member_id=member.id,
                    )
                ),
            )
            return

        current_role_ids = {role.id for role in member.roles}
        saved_role_ids = configured_roles & current_role_ids
        await self._sticky_roles.replace_member_roles(
            member.guild.id,
            member.id,
            saved_role_ids,
        )
        await self._send_sticky_debug_log(
            member.guild,
            (
                discord_text(
                    'nhmisc.sticky_role_snapshot_written_user_saved_roles',
                    member_mention=member.mention,
                    member_id=member.id,
                    format_role_id_set=self._format_role_id_set(member.guild, saved_role_ids),
                )
            ),
        )

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        """Restore saved sticky roles when a member rejoins."""
        saved_role_ids = await self._sticky_roles.get_member_roles(member.guild.id, member.id)
        if not saved_role_ids:
            await self._send_sticky_debug_log(
                member.guild,
                (
                    discord_text(
                        'nhmisc.sticky_role_snapshot_read_user_saved_roles',
                        member_mention=member.mention,
                        member_id=member.id,
                    )
                ),
            )
            return

        configured = await self._manual_sticky_roles(member.guild)
        managed = await self._moderation_sticky_roles(member.guild, for_restore=True)
        current_role_ids = {role.id for role in member.roles}
        pending = (saved_role_ids & (configured | managed)) - current_role_ids
        roles: list[discord.Role] = []
        for role_id in sorted(pending, key=lambda rid: (rid not in managed, rid)):
            role = member.guild.get_role(role_id)
            if role is not None and self._can_restore_role(member.guild, role):
                roles.append(role)

        restorable_role_ids = {role.id for role in roles}
        skipped_role_ids = saved_role_ids - restorable_role_ids
        if not roles:
            await self._send_sticky_debug_log(
                member.guild,
                (
                    discord_text(
                        'nhmisc.sticky_role_snapshot_read_user_saved_roles_2',
                        member_mention=member.mention,
                        member_id=member.id,
                        format_role_id_set=self._format_role_id_set(member.guild, saved_role_ids),
                        format_role_id_set_2=self._format_role_id_set(member.guild, skipped_role_ids),
                    )
                ),
            )
            return

        result = "restored"
        for role in roles:
            try:
                await self._restore_sticky_role(member, role, managed=role.id in managed)
            except discord.Forbidden:
                result = discord_text('nhmisc.failed_missing_permissions')
                log.warning("Missing permissions to restore role %s for member %s in guild %s",
                            role.id, member.id, member.guild.id)
            except discord.HTTPException:
                result = discord_text('nhmisc.failed_discord_api_error')
                log.exception("Failed to restore role %s for member %s in guild %s",
                              role.id, member.id, member.guild.id)
        await self._send_sticky_debug_log(
            member.guild,
            (
                discord_text(
                    'nhmisc.sticky_role_snapshot_read_user_saved_roles_3',
                    member_mention=member.mention,
                    member_id=member.id,
                    format_role_id_set=self._format_role_id_set(member.guild, saved_role_ids),
                    format_role_id_set_2=self._format_role_id_set(member.guild, restorable_role_ids),
                    format_role_id_set_3=self._format_role_id_set(member.guild, skipped_role_ids),
                    result=result,
                )
            ),
        )

    async def _restore_sticky_role(self, member: discord.Member, role: discord.Role, *, managed: bool) -> None:
        restore = nullcontext()
        if managed:
            moderation = self.bot.get_cog("NHModeration")
            if moderation is None or await self.bot.cog_disabled_in_guild(moderation, member.guild):
                return
            restore = moderation.sanctions.events.sticky_restore(member, role.id)
        with restore:
            await for_bot(self.bot).run(
                Priority.ENFORCEMENT if managed else Priority.BACKGROUND,
                member.add_roles, role, reason=discord_text('nhmisc.restoring_sticky_roles'),
            )
        if managed:
            try:
                await moderation.sanctions.presence(member, joined=True, restored_role_id=role.id)
            except Exception:
                # A ledger error after a successful grant must not block the remaining roles
                log.exception("Failed to record restored role %s for member %s in guild %s",
                              role.id, member.id, member.guild.id)

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: discord.Role) -> None:
        """Clean up role-backed state when a Discord role is deleted."""
        definition = next(
            (
                definition
                for definition in await self._achievement_store.list_definitions(
                    role.guild.id
                )
                if definition.role_id == role.id
            ),
            None,
        )
        if definition is not None:
            await self._achievement_store.unbind_role(role.guild.id, role.id)
            await self._send_error_notice(
                role.guild,
                discord_text(
                    'nhmisc.stopped_tracking_deleted_role_for',
                    role_name=role.name,
                    definition_display_name=definition.display_name,
                ),
                ping=True,
                failure_action="publish deleted achievement role notice",
            )

        config_exists, saved_rows = await self._sticky_roles.get_role_state(
            role.guild.id, role.id
        )
        if not config_exists and saved_rows == 0:
            return
        if role.id in await self._moderation_sticky_roles(role.guild):
            return

        channel = await self._support.private_error_channel()
        if channel is None:
            log.warning(
                "Sticky role %s was deleted in guild %s but the error channel is unavailable",
                role.id,
                role.guild.id,
            )
            await self.report_operational_error(
                guild_id=role.guild.id,
                source="NHMisc",
                action="prompt deleted sticky role decision",
                error=RuntimeError("The error channel is unavailable"),
            )
            return

        await self._prompt_sticky_role_db_action(
            guild=role.guild,
            channel=channel,
            role_id=role.id,
            role_name=role.name,
            config_exists=config_exists,
            saved_rows=saved_rows,
            reason=discord_text('nhmisc.discord_role_deletion_event'),
            requester=None,
            ping=True,
        )

    @commands.Cog.listener("on_member_join")
    async def on_role_analytics_member_join(self, member: discord.Member) -> None:
        await self._role_analytics.member_joined(
            member.guild.id,
            member,
            member.guild.default_role.id,
        )

    @commands.Cog.listener("on_member_update")
    async def on_role_analytics_member_update(
        self, before: discord.Member, after: discord.Member
    ) -> None:
        before_role_ids = {role.id for role in before.roles}
        after_role_ids = {role.id for role in after.roles}
        if before_role_ids == after_role_ids:
            return
        await self._role_analytics.member_roles_changed(
            after.guild.id,
            after,
            after.guild.default_role.id,
        )

    @commands.Cog.listener("on_member_update")
    async def on_achievement_member_update(
        self, before: discord.Member, after: discord.Member
    ) -> None:
        before_role_ids = {role.id for role in before.roles}
        after_role_ids = {role.id for role in after.roles}
        changed_role_ids = before_role_ids ^ after_role_ids
        authorized_gate_roles = self._authorized_gate_role_edits.get((after.guild.id, after.id))
        if (
            after.bot
            or not changed_role_ids
            or not await self._achievement_store.is_bootstrapped(after.guild.id)
        ):
            return
        definitions = tuple(
            definition
            for definition in await self._achievement_store.list_definitions(
                after.guild.id
            )
            if definition.role_id is not None
        )
        protected_role_ids = set(GATE_TIER_ROLE_IDS) | {
            definition.role_id for definition in definitions
        }
        if not changed_role_ids & protected_role_ids:
            return

        corrected_roles: list[int] = []
        before_gate_roles = before_role_ids & set(GATE_TIER_ROLE_IDS)
        after_gate_roles = after_role_ids & set(GATE_TIER_ROLE_IDS)
        # Discord emits a separate event for each added and removed tier.
        authorized_gate_change = authorized_gate_roles is not None and (
            after_gate_roles == authorized_gate_roles
            or after_gate_roles == before_gate_roles | authorized_gate_roles
            or authorized_gate_roles <= after_gate_roles < before_gate_roles
        )
        restored_gate = False
        if before_gate_roles != after_gate_roles and not authorized_gate_change:
            completed_count = await self._achievement_store.get_gate_projection(
                after.guild.id,
                after.id,
            )
            expected_gate_roles = (
                {GATE_TIER_ROLE_IDS[completed_count - 1]}
                if 0 < completed_count <= len(GATE_TIER_ROLE_IDS)
                else set()
            )
            if after_gate_roles != expected_gate_roles:
                try:
                    restored_gate = await self._restore_gate_projection(
                        after.guild,
                        after,
                        completed_count,
                        reason=discord_text('nhmisc.revert_unauthorized_gate_role_change'),
                    )
                except (
                    commands.UserFeedbackCheckFailure,
                    discord.Forbidden,
                    discord.HTTPException,
                ):
                    log.exception(
                        "Failed to revert Gate role change for guild %s member %s",
                        after.guild.id,
                        after.id,
                    )
                    await self._send_guild_alert(
                        after.guild,
                        discord_text('nhmisc.failed_to_restore_gate_roles_for', after_id=after.id),
                    )
                    return
                if restored_gate:
                    corrected_roles.extend(after_gate_roles ^ expected_gate_roles)

        for definition in definitions:
            role_id = definition.role_id
            if role_id is None or role_id not in changed_role_ids:
                continue
            should_have_role = after.id in set(
                await self._achievement_store.projected_users_for_boolean(
                    after.guild.id,
                    definition.key,
                )
            )
            if (role_id in after_role_ids) == should_have_role:
                continue
            try:
                await self._edit_achievement_roles(
                    after.guild,
                    after,
                    add_role_ids=(role_id,) if should_have_role else (),
                    remove_role_ids=() if should_have_role else (role_id,),
                    reason=discord_text('nhmisc.revert_unauthorized_achievement_role_change'),
                )
            except (
                commands.UserFeedbackCheckFailure,
                discord.Forbidden,
                discord.HTTPException,
            ):
                log.exception(
                    "Failed to restore achievement role %s for guild %s member %s",
                    role_id,
                    after.guild.id,
                    after.id,
                )
                await self._send_guild_alert(
                    after.guild,
                    discord_text('nhmisc.failed_to_restore_for', role_id=role_id, after_id=after.id),
                )
                return
            corrected_roles.append(role_id)

        if corrected_roles:
            rendered_roles = ", ".join(
                f"<@&{role_id}>" for role_id in sorted(set(corrected_roles))
            )
            await self._send_guild_alert(
                after.guild,
                discord_text(
                    'nhmisc.restored_achievement_roles_for',
                    after_id=after.id,
                    rendered_roles=rendered_roles,
                ),
            )
        if restored_gate:
            task = asyncio.create_task(
                self._notify_unauthorized_gate_actor(after.guild, after.id)
            )
            self._audit_log_tasks.add(task)
            task.add_done_callback(self._audit_log_tasks.discard)

    async def _recent_audit_entries(self, guild, action, limit):
        async def read_page():
            return [entry async for entry in guild.audit_logs(limit=limit, action=action)]

        return await for_bot(self.bot).run_scoped(Priority.AUDIT, ("audit-log", guild.id), read_page)

    async def _notify_unauthorized_gate_actor(
        self, guild: discord.Guild, member_id: int
    ) -> None:
        permissions = getattr(guild.me, "guild_permissions", None)
        if permissions is None or not permissions.view_audit_log:
            log.warning(
                "Cannot attribute unauthorized Gate change in guild %s: "
                "View Audit Log is missing",
                guild.id,
            )
            return
        await asyncio.sleep(2)
        try:
            for entry in await self._recent_audit_entries(guild, discord.AuditLogAction.member_role_update, 8):
                target = getattr(entry, "target", None)
                if target is None or target.id != member_id:
                    continue
                created_at = getattr(entry, "created_at", None)
                if created_at is None or (
                    datetime.now(timezone.utc) - created_at
                ).total_seconds() > 30:
                    continue
                actor = getattr(entry, "user", None)
                if actor is None or actor.bot:
                    continue
                delivered = await self._send_guild_alert(
                    guild,
                    discord_text('nhmisc_achievements.gate_roles_must_be_changed_through_the', actor_id=actor.id),
                    ping_user=actor,
                )
                if not delivered:
                    log.warning(
                        "Could not notify the moderator about a reverted Gate "
                        "change in guild %s because the alert channel is unavailable",
                        guild.id,
                    )
                return
        except (discord.Forbidden, discord.HTTPException):
            log.warning(
                "Could not notify the moderator about a reverted Gate change "
                "in guild %s",
                guild.id,
            )

    @commands.Cog.listener("on_member_remove")
    async def on_role_analytics_member_remove(self, member: discord.Member) -> None:
        await self._role_analytics.member_removed(member.guild.id, member.id)

    @commands.Cog.listener("on_guild_role_delete")
    async def on_role_analytics_role_delete(self, role: discord.Role) -> None:
        await self._role_analytics.role_deleted(role.guild.id, role.id)

    @commands.Cog.listener("on_guild_unavailable")
    async def on_role_analytics_guild_unavailable(self, guild: discord.Guild) -> None:
        self._role_analytics.invalidate_verified_member_cache(guild.id)

    @commands.Cog.listener("on_guild_available")
    async def on_role_analytics_guild_available(self, guild: discord.Guild) -> None:
        self._role_analytics.invalidate_verified_member_cache(guild.id)
        is_ready = getattr(self.bot, "is_ready", None)
        if callable(is_ready) and is_ready():
            await self._role_analytics.reconcile_enabled_guilds((guild,))

    @commands.Cog.listener("on_guild_remove")
    async def on_role_analytics_guild_remove(self, guild: discord.Guild) -> None:
        self._role_analytics.invalidate_verified_member_cache(guild.id)
        state = self._achievement_reconciliations.pop(guild.id, None)
        if state is not None and state.task is not None:
            state.task.cancel()

    @commands.Cog.listener("on_ready")
    async def on_role_analytics_ready(self) -> None:
        self._role_analytics.invalidate_all_verified_member_caches()

    async def _receive_private_message(self, message: discord.Message) -> None:
        menu = getattr(self, "_dm_menu", None)
        if menu is None:
            menu = self._dm_menu = DMMenu(self.bot)
        await menu.on_message(message)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """Route direct messages and collect server message activity."""
        if message.author.bot or message.webhook_id is not None:
            return
        guild = message.guild
        if guild is None:
            if isinstance(message.channel, discord.DMChannel) and message.type in {
                discord.MessageType.default, discord.MessageType.reply,
            }:
                await self._receive_private_message(message)
            return
        try:
            if self._bot_proxy is not None:
                await self._bot_proxy.handle_message(message)
        except Exception as error:
            await self.report_operational_error(
                guild_id=guild.id,
                source="NHMisc",
                action="process Bot Proxy workflow input",
                error=error,
                channel_id=message.channel.id,
                thread_id=(
                    message.channel.id
                    if isinstance(message.channel, discord.Thread)
                    else None
                ),
                message_id=message.id,
            )
        if message.type not in {discord.MessageType.default, discord.MessageType.reply}:
            return

        emoji_ids = {int(value) for value in CUSTOM_EMOJI_PATTERN.findall(message.content)}
        emojis = tuple(
            EmojiInfo(emoji.id, emoji.name, emoji.animated)
            for emoji in guild.emojis if emoji.id in emoji_ids
        ) if emoji_ids else ()
        async with self._activity_guild_locks.setdefault(guild.id, asyncio.Lock()):
            now = datetime.now(timezone.utc)
            today = now.date()
            if self._activity_checked_day.get(guild.id) != today:
                await self._close_stale_activity_days_for_guild(guild, send_reports=True)
                if self.bot.get_guild(guild.id) is guild:
                    self._activity_checked_day[guild.id] = today
            await self._activity_store.record_message(
                guild.id,
                today,
                now.hour,
                message.author.id,
                self._activity_parent_channel_id(message.channel),
                self._activity_thread_id(message.channel),
                now,
                emojis=emojis,
            )

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        await self._record_emoji_reaction_event(payload, 1)

    @commands.Cog.listener()
    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        await self._record_emoji_reaction_event(payload, -1)

    async def _record_emoji_reaction_event(
        self, payload: discord.RawReactionActionEvent, delta: int,
    ) -> None:
        if payload.guild_id is None or payload.emoji.id is None:
            return
        guild = self.bot.get_guild(payload.guild_id)
        if guild is None:
            return
        emoji = next((emoji for emoji in guild.emojis if emoji.id == payload.emoji.id), None)
        if emoji is None:
            return
        user = payload.member if delta > 0 else guild.get_member(payload.user_id)
        if user is None:
            user = self.bot.get_user(payload.user_id)
        if user is None:
            try:
                user = await for_bot(self.bot).run(Priority.BACKGROUND, self.bot.fetch_user, payload.user_id)
            except discord.HTTPException:
                return
        if user.bot:
            return
        async with self._activity_guild_locks.setdefault(guild.id, asyncio.Lock()):
            today = self._utc_today()
            if self._activity_checked_day.get(guild.id) != today:
                await self._close_stale_activity_days_for_guild(guild, send_reports=True)
                if self.bot.get_guild(guild.id) is guild:
                    self._activity_checked_day[guild.id] = today
            await self._activity_store.record_emoji_reaction(
                guild.id, self._utc_today(), payload.channel_id,
                EmojiInfo(emoji.id, emoji.name, emoji.animated), delta,
            )

    @commands.Cog.listener("on_guild_remove")
    async def on_emoji_guild_remove(self, guild: discord.Guild) -> None:
        lock = self._activity_guild_locks.get(guild.id)
        if lock is not None:
            async with lock:
                self._activity_checked_day.pop(guild.id, None)
                await self._activity_store.delete_emoji_guild(guild.id)
                if self.bot.get_guild(guild.id) is not guild:
                    self._activity_guild_locks.pop(guild.id, None)
        else:
            self._activity_checked_day.pop(guild.id, None)
            await self._activity_store.delete_emoji_guild(guild.id)

    @commands.Cog.listener("on_guild_join")
    async def on_emoji_guild_join(self, guild: discord.Guild) -> None:
        await self._activity_store.begin_emoji_tracking(guild.id, self._utc_today())

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """Log voice channel joins, leaves, moves, and VC jumping."""
        if before.channel == after.channel:
            return

        guild = member.guild
        config = await self.config.guild(guild).all()
        log_channel = self._support.get_log_channel(guild, config["voice_log_channel"])
        event_timestamp = int(time.time())

        if log_channel is not None:
            if before.channel is None and after.channel is not None:
                await self._support.send_log_message(
                    log_channel,
                    (
                        discord_text(
                            'nhmisc.has_joined_a_channel_at_t_f',
                            member_mention=member.mention,
                            member_id=member.id,
                            mention=after.channel.mention,
                            event_timestamp=event_timestamp,
                        )
                    ),
                )
            elif before.channel is not None and after.channel is None:
                await self._support.send_log_message(
                    log_channel,
                    (
                        discord_text(
                            'nhmisc.has_left_a_channel_at_t_f',
                            member_mention=member.mention,
                            member_id=member.id,
                            mention=before.channel.mention,
                            event_timestamp=event_timestamp,
                        )
                    ),
                )
            elif before.channel is not None and after.channel is not None:
                move_log_content = (
                    discord_text(
                        'nhmisc.has_moved_from_to_at_t_f',
                        member_mention=member.mention,
                        member_id=member.id,
                        mention=before.channel.mention,
                        mention_2=after.channel.mention,
                        event_timestamp=event_timestamp,
                    )
                )
                move_log_message = await self._support.send_log_message(
                    log_channel,
                    move_log_content,
                )
                if move_log_message is not None:
                    self._schedule_audit_log_edit(
                        move_log_message,
                        move_log_content,
                        guild,
                        member,
                        after.channel,
                        event_timestamp,
                    )

        if after.channel is None:
            return

        is_vcjumping = self._voice_visits.record_visit(
            (guild.id, member.id),
            after.channel.id,
            timestamp=time.monotonic(),
            visit_count=config["vcjumping_visit_count"],
            window_seconds=config["vcjumping_window_seconds"],
        )
        if is_vcjumping:
            alert_channel = self._support.get_log_channel(guild, config["alert_channel"])
            if alert_channel is None:
                return

            await self._support.send_log_message(
                alert_channel,
                (
                    discord_text(
                        'nhmisc.is_vc_jumping_channel_entries_in_seconds',
                        member_mention=member.mention,
                        vcjumping_visit_count=config['vcjumping_visit_count'],
                        vcjumping_window_seconds=config['vcjumping_window_seconds'],
                    )
                ),
            )

    async def _require_private_alert_channel(
        self,
        guild: discord.Guild,
    ) -> discord.TextChannel:
        return await self._support.require_private_log_channel(
            guild,
            "alert_channel",
            "alert",
        )

    async def _require_private_moderation_log_channel(
        self,
        guild: discord.Guild,
    ) -> discord.TextChannel:
        return await self._support.require_private_log_channel(
            guild,
            "moderation_log_channel",
            discord_text('nhmisc.moderator_action'),
        )


    async def _send_guild_alert(
        self,
        guild: discord.Guild,
        content: str,
        *,
        ping_user: discord.abc.Snowflake | None = None,
    ) -> bool:
        """Send to the configured enforcement alert channel."""
        return await self._support.send_configured_log(
            guild,
            "alert_channel",
            content,
            priority=Priority.REPLY,
            ping_user=ping_user,
        )

    async def _send_error_notice(
        self,
        guild: discord.Guild,
        content: str,
        *,
        ping: bool = False,
        channel: discord.abc.Messageable | None = None,
        failure_action: str = "publish error-channel notice",
    ) -> discord.Message | None:
        """Post a former maintenance notice to the shared error channel."""
        return await self._support.send_error_notice(
            guild.id,
            content,
            ping=ping,
            channel=channel,
            failure_action=failure_action,
        )

    async def _send_forum_autopin_alert(
        self,
        guild: discord.Guild,
        content: str,
        *,
        ping: bool = False,
    ) -> bool:
        return await self._send_error_notice(guild, content, ping=ping) is not None

    async def _notify_role_analytics_chunk_failure(
        self,
        guild: discord.Guild,
        detail: str,
    ) -> None:
        await self._send_error_notice(
            guild,
            discord_text('nhmisc_role_analytics.role_analytics_gateway_chunking_failed', detail=detail),
            ping=True,
            failure_action="report role analytics chunk failure",
        )

    async def _send_moderation_log(
        self,
        guild: discord.Guild,
        content: str,
        *,
        log_failure: bool = True,
    ) -> bool:
        return await self._support.send_moderation_log(
            guild, content, log_failure=log_failure
        )

    def _schedule_audit_log_edit(
        self,
        message: discord.Message,
        base_content: str,
        guild: discord.Guild,
        member: discord.Member,
        after_channel: discord.VoiceChannel | discord.StageChannel,
        event_timestamp: int,
    ) -> None:
        task = asyncio.create_task(
            self._edit_move_log_with_moderator(
                message,
                base_content,
                guild,
                member,
                after_channel,
                event_timestamp,
            )
        )
        self._audit_log_tasks.add(task)
        task.add_done_callback(self._audit_log_tasks.discard)

    async def _edit_move_log_with_moderator(
        self,
        message: discord.Message,
        base_content: str,
        guild: discord.Guild,
        member: discord.Member,
        after_channel: discord.VoiceChannel | discord.StageChannel,
        event_timestamp: int,
    ) -> None:
        for attempt in range(5):
            if attempt > 0:
                await asyncio.sleep(2)

            moved_by = await self._get_voice_move_moderator(
                guild, member, after_channel, event_timestamp
            )
            if moved_by is None:
                continue

            try:
                timestamp_suffix = discord_text('nhmisc.at_t_f', event_timestamp=event_timestamp)
                edited_content = base_content.replace(
                    timestamp_suffix,
                    discord_text(
                        'nhmisc.moved_by',
                        format_user_label=self._format_user_label(moved_by),
                        timestamp_suffix=timestamp_suffix,
                    ),
                    1,
                )
                await for_bot(self.bot).run(Priority.AUDIT, message.edit,
                    content=edited_content,
                )
            except discord.HTTPException as error:
                log.exception("Failed to edit voice move log message %s", message.id)
                await self.report_operational_error(
                    guild_id=guild.id,
                    source="NHMisc",
                    action="edit voice move log",
                    error=error,
                    channel_id=getattr(message.channel, "id", None),
                    message_id=message.id,
                )
            return

    async def _get_voice_move_moderator(
        self,
        guild: discord.Guild,
        member: discord.Member,
        after_channel: discord.VoiceChannel | discord.StageChannel,
        event_timestamp: int,
    ) -> discord.User | discord.Member | None:
        me = guild.me
        if me is None or not me.guild_permissions.view_audit_log:
            return None

        event_time = datetime.fromtimestamp(event_timestamp, timezone.utc)
        try:
            for entry in await self._recent_audit_entries(guild, discord.AuditLogAction.member_move, 5):
                created_at = entry.created_at
                if created_at.tzinfo is None:
                    created_at = created_at.replace(tzinfo=timezone.utc)

                if abs((created_at - event_time).total_seconds()) > 15:
                    continue

                target_id = getattr(entry.target, "id", None)
                if target_id == member.id:
                    return entry.user

                extra = getattr(entry, "extra", None)
                extra_channel = getattr(extra, "channel", None)
                extra_count = getattr(extra, "count", None)
                if (
                    target_id is None
                    and getattr(extra_channel, "id", None) == after_channel.id
                    and str(extra_count) == "1"
                ):
                    return entry.user
        except discord.Forbidden:
            return None
        except discord.HTTPException as error:
            log.exception("Failed to read audit log for voice move in guild %s", guild.id)
            await self.report_operational_error(
                guild_id=guild.id,
                source="NHMisc",
                action="read voice move audit log",
                error=error,
            )
        return None

    def _format_user_label(self, user: discord.User | discord.Member) -> str:
        name = getattr(user, "display_name", None) or str(user)
        return f"{name} ({user.id})"


    async def _activity_midnight_loop(self) -> None:
        await self.bot.wait_until_ready()
        while True:
            try:
                await self._close_stale_activity_days_for_all_guilds(send_reports=True)
            except Exception as error:
                log.exception("Failed to close stale activity days")
                await self._report_operational_error_for_guilds(
                    action=discord_text('nhmisc.close_stale_activity_days'), error=error,
                )
            try:
                now = datetime.now(timezone.utc)
                next_midnight = datetime.combine(
                    now.date() + timedelta(days=1),
                    datetime_time.min,
                    tzinfo=timezone.utc,
                ) + timedelta(seconds=5)
                await asyncio.sleep(max(1.0, (next_midnight - now).total_seconds()))
            except asyncio.CancelledError:
                raise

    async def _close_stale_activity_days_for_all_guilds(self, send_reports: bool) -> None:
        for guild in approved_guilds(self.bot):
            await self._activity_store.begin_emoji_tracking(guild.id, self._utc_today())
            await self._close_stale_activity_days_for_guild(
                guild, send_reports=send_reports, prune_when_idle=True
            )

    async def _close_stale_activity_days_for_guild(
        self, guild: discord.Guild, send_reports: bool, *, prune_when_idle: bool = False
    ) -> None:
        today = self._utc_today()
        summaries = await self._activity_store.close_stale_days(
            guild.id, today, guild.member_count or 0
        )
        if not summaries and not prune_when_idle:
            return

        config = await self.config.guild(guild).all()
        if summaries and send_reports:
            channel = self._support.get_log_channel(guild, config["activity_channel"])
            if channel is not None:
                for summary in summaries:
                    await self._send_activity_summary(channel, summary)

        history_cutoff = self._history_retention_cutoff(
            int(config["activity_history_retention_days"]), today
        )
        if history_cutoff is not None:
            await self._activity_store.prune_history_rows_older_than(guild.id, history_cutoff)
        detail_days = int(config["activity_detail_retention_days"])
        if detail_days >= 1:
            await self._activity_store.prune_detail_rows_older_than(
                guild.id, today - timedelta(days=detail_days - 1)
            )
        await self._activity_store.prune_emoji_history(guild.id, today)

    async def _send_activity_summary(
        self, channel: discord.TextChannel, summary: DailySummary
    ) -> None:
        try:
            await for_bot(self.bot).send_message(
                Priority.BACKGROUND, channel,
                embed=self._build_daily_summary_embed(summary, title_prefix=discord_text('nhmisc_activity.daily')),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            log.exception("Failed to send activity summary to channel %s", channel.id)

    async def get_member_activity_summary(
        self, guild_id: int, user_id: int, *, now: datetime | None = None
    ) -> dict:
        """Return observed counts within the configured UTC detail-retention window.

        The current day is partial. Collection gaps are unknown and missing
        user detail is not evidence of zero activity. Channels count parent
        channels, including any activity in their threads. No Discord history
        is fetched and the daily report channel does not control collection.
        """
        captured_at = now or datetime.now(timezone.utc)
        if captured_at.tzinfo is None:
            captured_at = captured_at.replace(tzinfo=timezone.utc)
        captured_at = captured_at.astimezone(timezone.utc)
        days = max(
            1, int(await self.config.guild_from_id(guild_id).activity_detail_retention_days())
        )
        start_date = captured_at.date() - timedelta(days=days - 1)
        summary = await self._activity_store.get_member_activity_summary(
            guild_id,
            user_id,
            start_date_utc=start_date,
            end_date_utc=captured_at.date(),
        )
        return {
            **summary,
            "window_start": datetime.combine(
                start_date, datetime_time.min, tzinfo=timezone.utc
            ).isoformat(),
            "window_end": captured_at.isoformat(),
            "captured_at": captured_at.isoformat(),
        }

    async def _require_manage_guild(self, ctx: commands.Context) -> None:
        await self._check_manage_guild(ctx.author)

    async def _check_manage_guild(self, member: discord.Member) -> None:
        permissions = getattr(member, "guild_permissions", None)
        has_permission = bool(permissions and permissions.manage_guild)
        if has_permission or await self.bot.is_admin(member):
            return
        raise commands.UserFeedbackCheckFailure(discord_text('nhmisc_activity.you_need_manage_server_permission'))

    async def _require_activity_staff(self, ctx: commands.Context) -> None:
        await self._check_activity_staff(ctx.author)

    async def _check_activity_staff(self, member: discord.Member) -> None:
        permissions = getattr(member, "guild_permissions", None)
        has_permission = bool(
            permissions and (permissions.manage_messages or permissions.manage_guild)
        )
        if has_permission or await self.bot.is_admin(member):
            return
        raise commands.UserFeedbackCheckFailure(
            discord_text('nhmisc_activity.you_need_manage_messages_or_manage_server')
        )

    def _prepare_role_expression(
        self, guild: discord.Guild, expression: str
    ) -> tuple[object, str, tuple[int, ...]]:
        try:
            parsed = parse_role_expression(expression)
        except RoleExpressionSyntaxError as error:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_activity.invalid_role_expression')
            ) from error

        for role_id in role_ids(parsed):
            role = guild.get_role(role_id)
            if role is None:
                raise commands.UserFeedbackCheckFailure(
                    discord_text('nhmisc_activity.role_expression_contains_an_unknown_role')
                )
            if role_id == guild.default_role.id or role.is_default():
                raise commands.UserFeedbackCheckFailure(
                    discord_text('nhmisc_activity.the_everyone_role_cannot_be_used_in')
                )

        predicate_sql, parameters = compile_role_expression(parsed)
        return parsed, predicate_sql, parameters

    async def _role_analytics_unavailable_message(self, guild_id: int) -> str:
        state = await self._role_analytics_store.get_state(guild_id)
        status = getattr(state, "status", None)
        if status is SyncStatus.SYNCING:
            return discord_text('nhmisc_role_analytics.role_data_is_still_syncing_try_again')
        return discord_text('nhmisc_role_analytics.role_data_is_unavailable_run_p_rolesync')

    async def _count_role_expression(
        self, guild: discord.Guild, expression: str
    ) -> int:
        _, predicate_sql, parameters = self._prepare_role_expression(
            guild, expression
        )
        try:
            return await self._role_analytics_store.count_matching(
                guild.id, predicate_sql, parameters
            )
        except AnalyticsUnavailableError as error:
            raise commands.UserFeedbackCheckFailure(
                await self._role_analytics_unavailable_message(guild.id)
            ) from error

    async def _count_highest_role_buckets(
        self, guild: discord.Guild, ordered_role_ids: tuple[int, ...]
    ) -> list[int]:
        counts = []
        for index, role_id in enumerate(ordered_role_ids):
            higher_role_ids = ordered_role_ids[index + 1 :]
            expression = str(role_id)
            if higher_role_ids:
                higher_roles = " OR ".join(
                    str(higher_role_id) for higher_role_id in higher_role_ids
                )
                expression = discord_text('nhmisc_role_analytics.and_not', expression=expression, higher_roles=higher_roles)
            counts.append(await self._count_role_expression(guild, expression))
        return counts

    def _require_private_role_export_channel(self, ctx: commands.Context) -> None:
        self._require_private_export_channel(
            ctx,
            export_name=discord_text('nhmisc_role_analytics.role_export'),
            feedback=discord_text('nhmisc_role_analytics.role_export_is_unavailable_in_this_channel'),
        )

    def _require_private_achievement_export_channel(
        self, ctx: commands.Context
    ) -> None:
        self._require_private_export_channel(
            ctx,
            export_name=discord_text('nhmisc_achievements.achievement_proof_export'),
            feedback=discord_text('nhmisc_achievements.achievement_proof_export_is_unavailable_in_this'),
        )

    def _require_private_export_channel(
        self,
        ctx: commands.Context,
        *,
        export_name: str,
        feedback: str,
    ) -> None:
        thread = ctx.channel if isinstance(ctx.channel, discord.Thread) else None
        if not (thread and thread.is_private()) and self._channel_is_public(ctx):
            log.info(
                "%s refused in public channel %s for guild %s",
                export_name,
                getattr(ctx.channel, "id", "unknown"),
                ctx.guild.id,
            )
            raise commands.UserFeedbackCheckFailure(feedback)

        missing_permissions: tuple[str, ...]
        if ctx.guild.me is None:
            missing_permissions = ("bot_member",)
        else:
            bot_permissions = ctx.channel.permissions_for(ctx.guild.me)
            missing_permissions = tuple(
                name
                for name in ("view_channel", "send_messages_in_threads" if thread else "send_messages", "attach_files")
                if not bool(getattr(bot_permissions, name, False))
            )
        if missing_permissions:
            log.warning(
                "%s refused in channel %s for guild %s; missing bot permissions: %s",
                export_name,
                getattr(ctx.channel, "id", "unknown"),
                ctx.guild.id,
                ", ".join(missing_permissions),
            )
            raise commands.UserFeedbackCheckFailure(feedback)

    async def _repair_role_analytics_cache(self, guild: discord.Guild) -> None:
        if self._role_analytics.is_syncing(guild.id):
            return
        self._role_analytics.invalidate_verified_member_cache(guild.id)
        await self._role_analytics_store.set_status(
            guild.id,
            SyncStatus.NEEDS_RECONCILIATION,
            "member_cache_mismatch",
        )
        self._role_analytics.schedule_guild_retry(guild, 0)

    def _parse_role_id(self, value: str) -> int:
        stripped = value.strip()
        if stripped.startswith("<@&") and stripped.endswith(">"):
            stripped = stripped[3:-1]
        if not stripped.isdigit():
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc.pass_a_role_mention_or_raw_discord'))
        return int(stripped)

    def _can_restore_role(self, guild: discord.Guild, role: discord.Role) -> bool:
        me = guild.me
        if me is None:
            return False
        if role.is_default() or role.managed:
            return False
        if not me.guild_permissions.manage_roles:
            return False
        return role < me.top_role

    def _format_role_reference(self, guild: discord.Guild, role_id: int) -> str:
        role = guild.get_role(role_id)
        if role is None:
            return discord_text('nhmisc.missing', role_id=role_id)
        return f"{role.mention} (`{role_id}`)"

    def _format_role_id_set(self, guild: discord.Guild, role_ids: set[int]) -> str:
        if not role_ids:
            return discord_text('nhmisc.none')
        return ", ".join(
            self._format_role_reference(guild, role_id) for role_id in sorted(role_ids)
        )

    def _role_name_for_prompt(self, guild: discord.Guild, role_id: int) -> str | None:
        role = guild.get_role(role_id)
        if role is None:
            return None
        return role.name

    async def _prompt_sticky_role_db_action(
        self,
        *,
        guild: discord.Guild,
        channel: discord.abc.Messageable,
        role_id: int,
        role_name: str | None,
        config_exists: bool,
        saved_rows: int,
        reason: str,
        requester: discord.Member | discord.User | None,
        ping: bool = False,
    ) -> None:
        role_label = f"{role_name} (`{role_id}`)" if role_name else f"`{role_id}`"
        prompt = (
            discord_text(
                'nhmisc.sticky_role_db_entry_needs_a_decision',
                role_label=role_label,
                reason=reason,
                config_exists=discord_text("nhmisc.sticky_role_yes") if config_exists else discord_text("nhmisc.sticky_role_no"),
                saved_rows=saved_rows,
                role_id=role_id,
                role_id_2=role_id,
                role_id_3=role_id,
            )
        )
        if ping:
            delivered = await self._send_error_notice(
                guild,
                prompt,
                ping=True,
                channel=channel,
                failure_action="prompt deleted sticky role decision",
            )
            if delivered is None:
                log.warning(
                    "Sticky role decision prompt was not delivered for role %s in guild %s",
                    role_id,
                    guild.id,
                )
                return
        else:
            await for_bot(self.bot).send_message(Priority.REPLY, channel, prompt, allowed_mentions=discord.AllowedMentions.none())

        async def reply(content):
            if ping:
                await self._send_error_notice(guild, content, channel=channel)
            else:
                await for_bot(self.bot).send_message(
                    Priority.REPLY, channel, content, allowed_mentions=discord.AllowedMentions.none()
                )

        deadline = time.monotonic() + 300
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                await reply(discord_text('nhmisc.sticky_role_db_decision_timed_out_no'))
                return

            def check(message: discord.Message) -> bool:
                _, target_role_id, _ = _parse_sticky_db_decision(message.content)
                return (
                    message.channel.id == channel.id
                    and not message.author.bot
                    and target_role_id == role_id
                )

            try:
                message = await self.bot.wait_for("message", check=check, timeout=remaining)
            except asyncio.TimeoutError:
                await reply(discord_text('nhmisc.sticky_role_db_decision_timed_out_no'))
                return

            moderator = await self._sticky_prompt_moderator(message, guild, requester)
            if moderator is None:
                continue

            command, _, argument = _parse_sticky_db_decision(message.content)
            if role_id in await self._moderation_sticky_roles(guild):
                await reply(discord_text('nhmisc.sticky_role_managed'))
                break
            if command == "remove" and not argument:
                config_removed, rows_removed = await self._sticky_roles.remove_sticky_role(
                    guild.id, role_id
                )
                await reply(
                    discord_text(
                        'nhmisc.sticky_role_db_entry_removed_config_row',
                        config_removed=discord_text("nhmisc.sticky_role_yes") if config_removed else discord_text("nhmisc.sticky_role_no"),
                        rows_removed=rows_removed,
                    )
                )
                return
            if command == "keep" and not argument:
                config_removed = await self._sticky_roles.unconfigure_sticky_role(
                    guild.id, role_id
                )
                await reply(
                    discord_text(
                        'nhmisc.sticky_role_config_removed_saved_user_role',
                        config_removed=discord_text("nhmisc.sticky_role_yes") if config_removed else discord_text("nhmisc.sticky_role_no"),
                        saved_rows=saved_rows,
                    )
                )
                return
            if command == "change" and argument:
                await reply(await self._sticky_role_db_change(moderator, role_id, argument))
                return

            await reply(
                discord_text(
                    'nhmisc.invalid_response_use_remove_keep_or_change',
                    role_id=role_id,
                    role_id_2=role_id,
                    role_id_3=role_id,
                )
            )

    async def _sticky_prompt_moderator(self, message, guild, requester) -> discord.Member | None:
        if requester is not None:
            return message.author if message.author.id == requester.id else None

        # A global channel can belong to a different guild than the deleted role.
        current = await self._support.private_error_channel()
        if current is None or current.id != message.channel.id or self.bot.get_guild(guild.id) is not guild:
            return None
        member = message.author
        if getattr(member, "guild", None) is not guild or not isinstance(member, discord.Member):
            member = guild.get_member(member.id)
        if member is None:
            return None
        try:
            await self._check_manage_guild(member)
        except commands.UserFeedbackCheckFailure:
            return None
        return member

    async def _sticky_role_db_change(
        self,
        moderator: discord.Member,
        old_role_id: int,
        role_argument: str,
    ) -> str:
        guild = moderator.guild
        try:
            new_role_id = self._parse_role_id(role_argument)

            if new_role_id == old_role_id:
                return discord_text('nhmisc.replacement_role_has_the_same_id_no')

            if new_role_id in await self._moderation_sticky_roles(guild):
                return discord_text('nhmisc.sticky_role_managed')
            new_role = guild.get_role(new_role_id)
            if new_role is None:
                return discord_text('nhmisc.replacement_role_does_not_exist_on_this')
            if not self._can_restore_role(guild, new_role):
                return discord_text('nhmisc.i_cannot_restore_the_replacement_role_check')
            await require_role_below_member(self.bot, guild, moderator, new_role)
        except commands.UserFeedbackCheckFailure as exc:
            return discord_text('nhmisc.no_changes_were_made', exc=exc)

        config_moved, old_rows_removed, new_rows_inserted = await self._sticky_roles.replace_sticky_role(
            guild.id, old_role_id, new_role_id
        )
        return discord_text(
            'nhmisc.sticky_role_db_entry_changed_replacement_role',
            new_role_mention=new_role.mention,
            new_role_id=new_role.id,
            config_moved=discord_text("nhmisc.sticky_role_yes") if config_moved else discord_text("nhmisc.sticky_role_no"),
            old_rows_removed=old_rows_removed,
            new_rows_inserted=new_rows_inserted,
        )

    async def _send_sticky_debug_log(self, guild: discord.Guild, content: str) -> None:
        config = await self.config.guild(guild).all()
        if not config["sticky_debug_logging_enabled"]:
            return
        log.info("Sticky role debug for guild %s\n%s", guild.id, content)

    async def _send_paginated_text(self, ctx: commands.Context, content: str) -> None:
        page = ""
        for line in content.splitlines():
            candidate = f"{page}\n{line}" if page else line
            if len(candidate) > 1900:
                await send_reply(ctx, page, allowed_mentions=discord.AllowedMentions.none())
                page = line
            else:
                page = candidate
        if page:
            await send_reply(ctx, page, allowed_mentions=discord.AllowedMentions.none())

    async def _send_yapper_ranking(
        self,
        ctx: commands.Context,
        days: int,
        amount: int,
    ) -> None:
        await self._require_activity_staff(ctx)
        if days < 1:
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc.days_must_be_at_least_1'))
        if not 1 <= amount <= 20:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc.amount_must_be_between_1_and_20')
            )

        await self._close_stale_activity_days_for_guild(ctx.guild, send_reports=True)
        days = await self._cap_detail_days(ctx.guild, days)
        end_date_utc = self._utc_today()
        counts = await self._activity_store.get_guild_user_counts(
            ctx.guild.id,
            end_date_utc,
            days,
            amount,
        )
        scope = discord_text('nhmisc.server')

        if not counts:
            await send_reply(
                ctx, discord_text('nhmisc.no_retained_activity_data_for_this_in', scope=scope, days=days),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        lines = [discord_text('nhmisc.top_yappers_in_this_last_days', counts_count=len(counts), scope=scope, days=days)]
        for rank, count in enumerate(counts, start=1):
            member = ctx.guild.get_member(count.user_id)
            user = (
                f"{member.display_name} ({count.user_id})"
                if member is not None
                else str(count.user_id)
            )
            lines.append(discord_text('nhmisc.messages', rank=rank, user=user, message_count=count.message_count))
        await self._send_paginated_text(ctx, "\n".join(lines))

    async def _confirm_retention_delete(self, ctx: commands.Context, warning: str) -> bool:
        await send_reply(ctx, warning)

        def check(message: discord.Message) -> bool:
            return (
                message.author.id == ctx.author.id
                and message.channel.id == ctx.channel.id
                and message.content == RETENTION_CONFIRMATION
            )

        try:
            await self.bot.wait_for("message", check=check, timeout=60)
        except asyncio.TimeoutError:
            await send_reply(ctx, discord_text('nhmisc_activity.retention_change_cancelled'))
            return False
        return True

    def _utc_today(self) -> date:
        return datetime.now(timezone.utc).date()

    @staticmethod
    def _history_retention_cutoff(days: int, today: date) -> date | None:
        if days == -1:
            return None
        if days == 0:
            return today + timedelta(days=1)
        return today - timedelta(days=days)

    async def _cap_detail_days(self, guild: discord.Guild, days: int) -> int:
        config = await self.config.guild(guild).all()
        retention = max(1, int(config["activity_detail_retention_days"]))
        return min(days, retention)

    def _parse_range_days(self, value: str) -> int:
        normalized = value.strip().lower()
        if not normalized.isdigit():
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc_activity.range_must_be_a_positive_number_of'))
        days = int(normalized)
        if days < 1:
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc_activity.range_must_be_at_least_1_day'))
        return days

    def _parse_user_id(self, value: str) -> int:
        stripped = value.strip()
        if stripped.startswith("<@") and stripped.endswith(">"):
            stripped = stripped[2:-1]
            if stripped.startswith("!"):
                stripped = stripped[1:]
        if not stripped.isdigit():
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc_activity.pass_a_user_mention_or_raw_discord'))
        return int(stripped)

    def _resolve_text_channel_or_thread(
        self, guild: discord.Guild, value: str
    ) -> discord.TextChannel | discord.Thread:
        stripped = value.strip()
        if stripped.startswith("<#") and stripped.endswith(">"):
            stripped = stripped[2:-1]
        if not stripped.isdigit():
            raise commands.UserFeedbackCheckFailure(discord_text('nhmisc_activity.pass_a_channel_thread_mention_or_raw'))

        channel_id = int(stripped)
        channel = guild.get_channel_or_thread(channel_id)
        if isinstance(channel, (discord.TextChannel, discord.Thread)):
            return channel
        raise commands.UserFeedbackCheckFailure(discord_text('nhmisc_activity.channel_or_thread_was_not_found_in'))

    def _resolve_chatchart_request(
        self,
        ctx: commands.Context,
        target_or_days: str,
        days_or_amount: int | None,
        amount: int | None,
    ) -> tuple[discord.TextChannel | discord.Thread, int, int]:
        token = str(target_or_days).strip()
        resolved_channel = None
        if token.isdigit() and len(token) >= DISCORD_SNOWFLAKE_MIN_DIGITS:
            resolved_channel = ctx.guild.get_channel_or_thread(int(token))

        is_channel_reference = (
            token.startswith("<#")
            or (token.isdigit() and len(token) >= DISCORD_SNOWFLAKE_MIN_DIGITS)
            or isinstance(resolved_channel, (discord.TextChannel, discord.Thread))
        )
        if is_channel_reference:
            target = self._resolve_text_channel_or_thread(ctx.guild, token)
            if days_or_amount is None:
                raise commands.UserFeedbackCheckFailure(
                    discord_text('nhmisc_activity.days_must_follow_the_channel_or_thread')
                )
            return (
                target,
                days_or_amount,
                amount if amount is not None else DEFAULT_CHATCHART_USER_COUNT,
            )

        if not token.isdigit():
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_activity.pass_a_channel_thread_mention_raw_channel')
            )
        if amount is not None:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_activity.too_many_arguments_for_current_channel_chatchart')
            )
        return (
            ctx.channel,
            int(token),
            days_or_amount if days_or_amount is not None else DEFAULT_CHATCHART_USER_COUNT,
        )

    def _activity_parent_channel_id(self, channel: object) -> int:
        parent = getattr(channel, "parent", None)
        if isinstance(channel, discord.Thread) and parent is not None:
            return parent.id
        return channel.id

    def _activity_thread_id(self, channel: object) -> int | None:
        if isinstance(channel, discord.Thread):
            return channel.id
        return None

    def _format_channel(self, channel_id: int) -> str:
        return f"<#{channel_id}>"

    def _format_activity_location(
        self, guild: discord.Guild, channel_id: int, thread_id: int | None
    ) -> str:
        if thread_id is None:
            return self._format_channel(channel_id)
        return f"{self._format_channel(channel_id)} / {self._format_channel(thread_id)}"

    def _format_user_reference(self, guild: discord.Guild, user_id: int) -> str:
        member = guild.get_member(user_id)
        if member is not None:
            return f"{member.display_name} ({user_id})"
        return f"<@{user_id}> ({user_id})"

    def _format_int(self, value: int) -> str:
        return f"{value:,}"

    def _format_percent_of_server(self, active_users: int, member_count: int) -> str:
        if member_count <= 0:
            return "n/d"
        return f"{(active_users / member_count) * 100:.1f}%"

    def _format_top_channels(self, top_channels: list[TopChannel]) -> str:
        if not top_channels:
            return "n/d"
        return "\n".join(
            (
                discord_text(
                    'nhmisc_activity.messages_2',
                    rank=top.rank,
                    format_channel=self._format_channel(top.channel_id),
                    format_int=self._format_int(top.message_count),
                )
            )
            for top in top_channels
        )

    def _format_activity_locations(
        self, guild: discord.Guild, locations: list[ActivityLocation], total_messages: int
    ) -> str:
        if not locations:
            return "n/d"
        lines: list[str] = []
        listed_total = 0
        for location in locations:
            listed_total += location.message_count
            percent = (
                (location.message_count / total_messages) * 100.0
                if total_messages
                else 0.0
            )
            lines.append(
                f"{location.rank}. "
                f"{self._format_activity_location(guild, location.channel_id, location.thread_id)} - "
                f"{self._format_int(location.message_count)} ({percent:.1f}%)"
            )
        other_count = total_messages - listed_total
        if other_count > 0:
            percent = (other_count / total_messages) * 100.0 if total_messages else 0.0
            lines.append(discord_text('nhmisc_activity.other', format_int=self._format_int(other_count), percent=percent))
        return "\n".join(lines)

    def _build_daily_summary_embed(
        self, summary: DailySummary, title_prefix: str
    ) -> discord.Embed:
        embed = discord.Embed(
            title=discord_text(
                'nhmisc_activity.activity_summary_utc',
                title_prefix=title_prefix,
                isoformat=summary.date_utc.isoformat(),
            ),
            color=discord.Color.blue(),
        )
        embed.add_field(
            name=discord_text('nhmisc_activity.messages_3'),
            value=self._format_int(summary.total_messages),
            inline=True,
        )
        embed.add_field(
            name=discord_text('nhmisc_activity.active_users'),
            value=(
                discord_text(
                    "nhmisc_activity.active_users_share",
                    users=self._format_int(summary.active_users),
                    share=self._format_percent_of_server(summary.active_users, summary.member_count_at_close),
                )
            ),
            inline=True,
        )
        embed.add_field(
            name=discord_text('nhmisc_activity.thresholds'),
            value=(
                discord_text(
                    "nhmisc_activity.activity_threshold_counts",
                    users_10_plus=self._format_int(summary.users_10_plus),
                    users_50_plus=self._format_int(summary.users_50_plus),
                    users_100_plus=self._format_int(summary.users_100_plus),
                )
            ),
            inline=True,
        )
        peak_hour = self._format_peak_hour(summary)
        embed.add_field(
            name=discord_text('nhmisc_activity.channels'),
            value=(
                discord_text(
                    'nhmisc_activity.active_peak_hour_avg_user',
                    format_int=self._format_int(summary.channels_with_activity),
                    peak_hour=peak_hour,
                    messages_per_active_user=summary.messages_per_active_user,
                )
            ),
            inline=False,
        )
        embed.add_field(
            name=discord_text('nhmisc_activity.top_channels'),
            value=self._format_top_channels(summary.top_channels),
            inline=False,
        )
        embed.add_field(
            name=discord_text('nhmisc_activity.emoji_of_the_day'),
            value=(summary.emoji_of_day.mention if summary.emoji_of_day is not None
                   else discord_text('nhmisc_activity.no_recorded_usage')),
            inline=False,
        )
        return embed

    def _format_peak_hour(self, summary: DailySummary) -> str:
        if summary.peak_hour_utc is None:
            return "n/d"
        peak_time = datetime(
            summary.date_utc.year,
            summary.date_utc.month,
            summary.date_utc.day,
            summary.peak_hour_utc,
            tzinfo=timezone.utc,
        )
        return discord_text('nhmisc_activity.t_t', int=int(peak_time.timestamp()))

    def _build_timeline_embed(
        self, timeline: list[TimelineDay], top_channels: list[TopChannel], days: int
    ) -> discord.Embed:
        include_percent = days <= 7
        header = discord_text('nhmisc_activity.date_msgs_users_srv_10_50_100') if include_percent else discord_text('nhmisc_activity.date_msgs_users_10_50_100')
        lines = [header]
        summaries: list[DailySummary] = []
        for day in timeline:
            summary = day.summary
            if summary is None:
                if include_percent:
                    lines.append(discord_text('nhmisc_activity.n_d_n_d_n_d_n', isoformat=day.date_utc.isoformat()))
                else:
                    lines.append(discord_text('nhmisc_activity.n_d_n_d_n_d_n_2', isoformat=day.date_utc.isoformat()))
                continue
            summaries.append(summary)
            if include_percent:
                lines.append(
                    f"{day.date_utc.isoformat()} "
                    f"{summary.total_messages:<5} {summary.active_users:<6} "
                    f"{self._format_percent_of_server(summary.active_users, summary.member_count_at_close):<5} "
                    f"{summary.users_10_plus:<3} {summary.users_50_plus:<3} {summary.users_100_plus:<4}"
                )
            else:
                lines.append(
                    f"{day.date_utc.isoformat()} "
                    f"{summary.total_messages:<5} {summary.active_users:<6} "
                    f"{summary.users_10_plus:<3} {summary.users_50_plus:<3} {summary.users_100_plus:<4}"
                )

        table = "\n".join(lines)
        if len(table) > 3900:
            visible_lines = lines[:120]
            visible_lines.append("...")
            table = "\n".join(visible_lines)

        embed = discord.Embed(
            title=discord_text('nhmisc_activity.activity_timeline_last_closed_days', days=days),
            color=discord.Color.blue(),
            description=discord_text('nhmisc_activity.text_2', table=table),
        )
        if summaries:
            avg_messages = sum(summary.total_messages for summary in summaries) / len(summaries)
            avg_users = sum(summary.active_users for summary in summaries) / len(summaries)
            best = max(summaries, key=lambda summary: summary.total_messages)
            embed.add_field(
                name=discord_text('nhmisc_activity.range'),
                value=(
                    discord_text(
                        'nhmisc_activity.avg_day_msgs_avg_active_users_best',
                        avg_messages=avg_messages,
                        avg_users=avg_users,
                        isoformat=best.date_utc.isoformat(),
                        format_int=self._format_int(best.total_messages),
                    )
                ),
                inline=False,
            )
        else:
            embed.add_field(name=discord_text('nhmisc_activity.range'), value=discord_text('nhmisc_activity.n_d'), inline=False)
        embed.add_field(
            name=discord_text('nhmisc_activity.top_channels_in_range'),
            value=self._format_top_channels(top_channels),
            inline=False,
        )
        return embed

    def _build_channel_timeline_embed(
        self, channel: discord.TextChannel, timeline: list[ChannelTimelineDay], days: int
    ) -> discord.Embed:
        lines = [discord_text('nhmisc_activity.date_msgs')]
        numeric_counts: list[int] = []
        for day in timeline:
            if day.message_count is None:
                value = "n/d"
            else:
                numeric_counts.append(day.message_count)
                value = str(day.message_count)
            lines.append(f"{day.date_utc.isoformat()} {value}")

        table = "\n".join(lines)
        if len(table) > 3900:
            visible_lines = lines[:120]
            visible_lines.append("...")
            table = "\n".join(visible_lines)

        embed = discord.Embed(
            title=discord_text('nhmisc_activity.channel_activity_last_days', channel_name=channel.name, days=days),
            color=discord.Color.blue(),
            description=discord_text('nhmisc_activity.text_2', table=table),
        )
        if numeric_counts:
            total = sum(numeric_counts)
            active_days = sum(1 for value in numeric_counts if value > 0)
            embed.add_field(name=discord_text('nhmisc_activity.total_messages'), value=self._format_int(total), inline=True)
            embed.add_field(name=discord_text('nhmisc_activity.active_days'), value=self._format_int(active_days), inline=True)
            embed.add_field(
                name=discord_text('nhmisc_activity.average_per_active_day'),
                value=f"{(total / active_days) if active_days else 0.0:.1f}",
                inline=True,
            )
        else:
            embed.add_field(name=discord_text('nhmisc_activity.total_messages'), value=discord_text('nhmisc_activity.n_d'), inline=True)
        return embed

    def _build_activity_consistency_embed(
        self, report: ActivityConsistencyReport, day: date
    ) -> discord.Embed:
        ok = report.user_day_mismatches == 0 and report.channel_day_mismatches == 0
        embed = discord.Embed(
            title=discord_text('nhmisc_activity.activity_consistency_utc', isoformat=day.isoformat()),
            color=discord.Color.green() if ok else discord.Color.red(),
        )
        embed.add_field(
            name=discord_text('nhmisc_activity.canonical_rows'),
            value=self._format_int(report.canonical_rows),
            inline=True,
        )
        embed.add_field(
            name=discord_text('nhmisc_activity.canonical_messages'),
            value=self._format_int(report.canonical_messages),
            inline=True,
        )
        embed.add_field(
            name=discord_text('nhmisc_activity.user_cache_mismatches'),
            value=self._format_int(report.user_day_mismatches),
            inline=True,
        )
        embed.add_field(
            name=discord_text('nhmisc_activity.channel_cache_mismatches'),
            value=self._format_int(report.channel_day_mismatches),
            inline=True,
        )
        embed.add_field(name=discord_text('nhmisc_activity.status_2'), value=discord_text('nhmisc_activity.ok') if ok else discord_text('nhmisc_activity.mismatch_detected'), inline=False)
        return embed

    def _build_activity_database_stats_embed(
        self, stats: ActivityDatabaseStats
    ) -> discord.Embed:
        file_mib = stats.file_size_bytes / 1024 / 1024
        sqlite_mib = stats.sqlite_size_bytes / 1024 / 1024
        lines = [f"{name} {self._format_int(count)}" for name, count in stats.table_rows]
        table = "\n".join(lines)
        if len(table) > 1000:
            table = "\n".join(lines[:18] + ["..."])

        embed = discord.Embed(title=discord_text('nhmisc_activity.activity_database_size'), color=discord.Color.blue())
        embed.add_field(
            name=discord_text('nhmisc_activity.file_size'),
            value=discord_text(
                'nhmisc_activity.bytes_mib',
                format_int=self._format_int(stats.file_size_bytes),
                file_mib=file_mib,
            ),
            inline=False,
        )
        embed.add_field(
            name=discord_text('nhmisc_activity.sqlite_pages'),
            value=(
                discord_text(
                    'nhmisc_activity.pages_x_bytes_mib',
                    format_int=self._format_int(stats.page_count),
                    format_int_2=self._format_int(stats.page_size),
                    sqlite_mib=sqlite_mib,
                )
            ),
            inline=False,
        )
        embed.add_field(name=discord_text('nhmisc_activity.rows'), value=discord_text('nhmisc_activity.text_2', table=table), inline=False)
        embed.set_footer(text=stats.path)
        return embed

    def _build_user_stats_embed(self, title: str, stats: UserStats, days: int) -> discord.Embed:
        embed = discord.Embed(title=title, color=discord.Color.blue())
        embed.add_field(name=discord_text('nhmisc_activity.range'), value=discord_text('nhmisc_activity.last_days', days=days), inline=True)
        embed.add_field(name=discord_text('nhmisc_activity.total_messages'), value=self._format_int(stats.total_messages), inline=True)
        embed.add_field(name=discord_text('nhmisc_activity.active_days'), value=self._format_int(stats.active_days), inline=True)
        embed.add_field(
            name=discord_text('nhmisc_activity.average_per_active_day'),
            value=f"{stats.average_per_active_day:.1f}",
            inline=True,
        )
        embed.add_field(
            name=discord_text('nhmisc_activity.top_channels'),
            value=self._format_top_channels(stats.top_channels),
            inline=False,
        )
        embed.add_field(
            name=discord_text('nhmisc_activity.daily_breakdown'),
            value=discord_text('nhmisc_activity.text_3', format_daily_rows=self._format_daily_rows(stats.date_rows)),
            inline=False,
        )
        return embed

    def _build_user_channel_stats_embed(
        self, title: str, stats: UserStats, days: int
    ) -> discord.Embed:
        embed = discord.Embed(title=title, color=discord.Color.blue())
        embed.add_field(name=discord_text('nhmisc_activity.range'), value=discord_text('nhmisc_activity.last_days', days=days), inline=True)
        embed.add_field(name=discord_text('nhmisc_activity.total_messages'), value=self._format_int(stats.total_messages), inline=True)
        embed.add_field(name=discord_text('nhmisc_activity.active_days'), value=self._format_int(stats.active_days), inline=True)
        embed.add_field(
            name=discord_text('nhmisc_activity.average_per_active_day'),
            value=f"{stats.average_per_active_day:.1f}",
            inline=True,
        )
        embed.add_field(
            name=discord_text('nhmisc_activity.daily_breakdown'),
            value=discord_text('nhmisc_activity.text_3', format_daily_rows=self._format_daily_rows(stats.date_rows)),
            inline=False,
        )
        return embed

    def _build_user_channel_distribution_embed(
        self,
        guild: discord.Guild,
        title: str,
        distribution: UserChannelDistribution,
        days: int,
    ) -> discord.Embed:
        embed = discord.Embed(title=title, color=discord.Color.blue())
        embed.add_field(name=discord_text('nhmisc_activity.range'), value=discord_text('nhmisc_activity.last_days', days=days), inline=True)
        embed.add_field(
            name=discord_text('nhmisc_activity.total_messages'),
            value=self._format_int(distribution.total_messages),
            inline=True,
        )
        embed.add_field(
            name=discord_text('nhmisc_activity.active_days'),
            value=self._format_int(distribution.active_days),
            inline=True,
        )
        embed.add_field(
            name=discord_text('nhmisc_activity.locations_used'),
            value=self._format_int(distribution.locations_used),
            inline=True,
        )
        top_location = distribution.top_locations[0] if distribution.top_locations else None
        embed.add_field(
            name=discord_text('nhmisc_activity.top_location'),
            value=(
                self._format_activity_location(guild, top_location.channel_id, top_location.thread_id)
                if top_location
                else discord_text('nhmisc_activity.n_d')
            ),
            inline=True,
        )
        embed.add_field(
            name=discord_text('nhmisc_activity.top_locations_in_range'),
            value=self._format_activity_locations(
                guild, distribution.top_locations, distribution.total_messages
            ),
            inline=False,
        )
        embed.add_field(
            name=discord_text('nhmisc_activity.daily_dominant_location'),
            value=self._format_daily_dominant_location_rows(guild, distribution.date_rows),
            inline=False,
        )
        return embed

    def _build_selfchart_embed(
        self, member: discord.Member | discord.User, stats: UserStats, days: int
    ) -> discord.Embed:
        embed = discord.Embed(
            title=discord_text('nhmisc_activity.your_activity_last_days', days=days),
            color=discord.Color.blue(),
        )
        embed.add_field(name=discord_text('nhmisc_activity.total_messages'), value=self._format_int(stats.total_messages), inline=True)
        top_channel = stats.top_channels[0] if stats.top_channels else None
        embed.add_field(
            name=discord_text('nhmisc_activity.top_channel'),
            value=(
                discord_text(
                    'nhmisc_activity.messages_4',
                    format_channel=self._format_channel(top_channel.channel_id),
                    format_int=self._format_int(top_channel.message_count),
                )
                if top_channel
                else discord_text('nhmisc_activity.n_d')
            ),
            inline=True,
        )
        embed.add_field(
            name=discord_text('nhmisc_activity.daily_messages'),
            value=discord_text('nhmisc_activity.text_3', format_daily_rows=self._format_daily_rows(stats.date_rows)),
            inline=False,
        )
        return embed

    def _format_daily_rows(self, rows: list[tuple[date, int | None]]) -> str:
        lines = [discord_text('nhmisc_activity.date_msgs')]
        for day, count in rows:
            value = discord_text("nhmisc_activity.missing_daily_data") if count is None else str(count)
            lines.append(f"{day.isoformat()} {value}")
        return "\n".join(lines)

    def _format_daily_dominant_location_rows(
        self, guild: discord.Guild, rows: list[DailyDominantLocation]
    ) -> str:
        lines: list[str] = []
        for row in rows:
            if row.total_messages is None:
                lines.append(discord_text('nhmisc_activity.n_d_2', isoformat=row.date_utc.isoformat()))
            elif row.total_messages == 0:
                lines.append(f"{row.date_utc.isoformat()}: 0")
            elif row.channel_id is not None and row.location_messages is not None:
                percent = (row.location_messages / row.total_messages) * 100.0
                lines.append(
                    discord_text(
                        'nhmisc_activity.msgs',
                        isoformat=row.date_utc.isoformat(),
                        format_int=self._format_int(row.total_messages),
                        format_activity_location=self._format_activity_location(guild, row.channel_id, row.thread_id),
                        format_int_2=self._format_int(row.location_messages),
                        percent=percent,
                    )
                )
            else:
                lines.append(discord_text(
                    'nhmisc_activity.msgs_2',
                    isoformat=row.date_utc.isoformat(),
                    format_int=self._format_int(row.total_messages),
                ))
        return self._join_limited_lines(lines)

    def _join_limited_lines(self, lines: list[str], limit: int = 1000) -> str:
        output: list[str] = []
        current_length = 0
        for line in lines:
            extra_length = len(line) + (1 if output else 0)
            if current_length + extra_length > limit:
                output.append("...")
                break
            output.append(line)
            current_length += extra_length
        return "\n".join(output) if output else discord_text("nhmisc_activity.missing_daily_data")

    def _chatchart_location_label(self, channel: object) -> str:
        """Name the charted channel or thread for display inside the image."""
        name = getattr(channel, "name", None) or discord_text('nhmisc_activity.unknown_channel')
        if self._activity_thread_id(channel) is None:
            return f"#{name}"
        parent_name = getattr(getattr(channel, "parent", None), "name", None)
        return f"#{parent_name} / {name}" if parent_name else name

    async def _build_chatchart_file(
        self,
        guild: discord.Guild,
        counts: list[ChannelUserCount],
        days: int,
        location_label: str,
        amount: int,
    ) -> discord.File:
        top_counts = counts[:amount]
        other_count = sum(count.message_count for count in counts[len(top_counts):])
        rows: list[tuple[str, int]] = []
        for count in top_counts:
            member = guild.get_member(count.user_id)
            name = member.display_name if member is not None else str(count.user_id)
            rows.append((name, count.message_count))
        try:
            return await asyncio.to_thread(
                render_ranked_donut_chart,
                rows,
                other_count=other_count,
                title=discord_text('nhmisc_activity.messages_by_user_last_days', days=days),
                context_label=location_label,
                center_unit=discord_text('nhmisc_activity.messages_5'),
                donut_title=discord_text('nhmisc_activity.share_by_user'),
                filename="chatchart.png",
            )
        except ImportError as exc:
            raise commands.UserFeedbackCheckFailure(
                discord_text('nhmisc_activity.matplotlib_is_required_for_chatchart_but_is')
            ) from exc
