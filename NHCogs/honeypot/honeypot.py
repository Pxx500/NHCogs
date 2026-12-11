import asyncio
import logging
import typing
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path

import discord
from discord.ext import tasks
from redbot.core import Config, commands, modlog
from redbot.core.bot import Red
from redbot.core.data_manager import cog_data_path

from NHCogs.command_reply import send_reply
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as discord_text
from NHCogs.messages import message_doc
from NHCogs.storage import close_sqlite_async

from .. import command_overview
from ..settings_store import resolve_settings_store
from . import (
    captcha_commands,
    channel_routing,
    cleanup,
    daily_stats,
    detection,
    detection_runtime,
    diagnostics,
    gif_detector,
    imagescan,
    intent_backlog,
    joinwatch,
    joinwatch_commands,
    joinwatch_state,
    manual_punishment,
    review_publication,
    settings,
)
from .case_review import (
    CaseFeedbackItem,  # noqa: F401 - public module re-export
    CaseReviewService,
    case_feedback_items,  # noqa: F401 - public module re-export
    render_case,
    render_timeline,  # noqa: F401 - public module re-export
)
from .cleanup import CleanupResult
from .detection_cases import (
    ActionIntent,
    AttachmentKey,
    CaseStatus,  # noqa: F401 - public module re-export
    DeleteStatus,  # noqa: F401 - public module re-export
    DetectionCaseStore,
    DetectionSignal,
    NewAttachment,  # noqa: F401 - public module re-export
    NewMessage,  # noqa: F401 - public module re-export
    OperationStatus,  # noqa: F401 - public module re-export
    OperationType,
)
from .effects import ModerationEffectResult, ModerationOrigin, punitive_effect_allowed
from .image_detector import ImageSample
from .imagescan_store import ImageScanStore
from .joinwatch_groups import JoinwatchGroups
from .joinwatch_verification import JoinwatchVerification
from .joinwatch_waves import JoinwatchWaves
from .message_registry import (
    MessageRecord,  # noqa: F401 - public module re-export
    MessageRegistry,
)
from .operations import OperationHandlerRegistry
from .operations.context import (
    DETECTION_FAST_RETRY_LIMIT,
    DETECTION_FAST_RETRY_SECONDS,
    OperationContext,  # noqa: F401 - public module re-export
    OperationLease,  # noqa: F401 - public module re-export
    OperationOutcome,  # noqa: F401 - public module re-export
)
from .remote_media import RemoteMediaInspector
from .runtime_health import task_health_issue
from .settings import (
    BAIT_ACTION_OPTIONS,  # noqa: F401 - public module re-export
    CORE_ACTION_OPTIONS,  # noqa: F401 - public module re-export
    FALLBACK_ACTION_OPTIONS,  # noqa: F401 - public module re-export
    IMAGE_SCAN_DETECTOR_ACTION_OPTIONS,  # noqa: F401 - public module re-export
    JOINWATCH_AUTO_ROLE_ACTION_OPTIONS,  # noqa: F401 - public module re-export
    REVIEW_KICK_FAIL_WARNING_MODES,  # noqa: F401 - public module re-export
    WHITELIST_MODE_OPTIONS,  # noqa: F401 - public module re-export
    BaitActionOption,  # noqa: F401 - public module re-export
    CoreActionOption,  # noqa: F401 - public module re-export
    FallbackActionOption,  # noqa: F401 - public module re-export
    GuildSettings,
    ImageScanDetectorActionOption,  # noqa: F401 - public module re-export
    JoinwatchAutoRoleActionOption,  # noqa: F401 - public module re-export
    ReviewKickFailWarningMode,  # noqa: F401 - public module re-export
    WhitelistModeOption,  # noqa: F401 - public module re-export
)
from .views import (
    DetectionBulkConfirmationView,  # noqa: F401 - public module re-export
    DetectionCaseView,
    DetectionIndividualView,  # noqa: F401 - public module re-export
)

log = logging.getLogger("red.Honeypot")
COG_AUTHOR = "Pxx500"
COG_REPO_NAME = "NHCogs"
COG_REPO_URL = "https://github.com/Pxx500/NHCogs"
JOINWATCH_RETRY_DELAY_MINUTES = joinwatch_state.JOINWATCH_RETRY_DELAY_MINUTES
JOINWATCH_MAX_RETRIES = joinwatch_state.JOINWATCH_MAX_RETRIES
IMAGE_SCAN_EXTENSIONS = imagescan.IMAGE_SCAN_EXTENSIONS
IMAGE_SCAN_MAX_ATTACHMENTS = imagescan.IMAGE_SCAN_MAX_ATTACHMENTS
DETECTION_ATTACHMENT_TIMEOUT_SECONDS = detection_runtime.DETECTION_ATTACHMENT_TIMEOUT_SECONDS
DETECTION_HEARTBEAT_INTERVAL_SECONDS = 60.0
JOINWATCH_PRUNE_INTERVAL_SECONDS = 24 * 60 * 60


DoctorResult = diagnostics.DoctorResult
DoctorCheck = diagnostics.DoctorCheck


KICK_FAIL_WARNING_REASON = discord_text("honeypot.suspicious_activity_target_left_before_the_kick")




joinwatch_channel_id = joinwatch.joinwatch_channel_id


plan_imagescan_event_cache_cleanup = imagescan.plan_imagescan_event_cache_cleanup
match_imagescan_sample_identifier = imagescan.match_imagescan_sample_identifier
is_imagescan_sample_path_safe = imagescan.is_imagescan_sample_path_safe
summarize_imagescan_sample_storage = imagescan.summarize_imagescan_sample_storage


case_evidence_root = review_publication.case_evidence_root


IMAGE_ATTACHMENT_EXTENSIONS = imagescan.IMAGE_ATTACHMENT_EXTENSIONS


class Honeypot(commands.Cog):
    __doc__ = discord_text("honeypot.help.detect_and_review_suspicious_activity_with_honeypot")

    __version__ = "1.0.0"
    CONFIG_IDENTIFIER = 205192943327321000143939875896557571750
    QUIESCENT_UNLOAD_VERSION = 1
    RUNTIME_HEALTH_VERSION = 1

    def format_help_for_context(self, ctx: commands.Context) -> str:
        help_text = commands.Cog.format_help_for_context(self, ctx)
        return (
            discord_text("honeypot.author_cog_version_repo_name_repository", help_text=help_text, cog_author=COG_AUTHOR, version=self.__version__, cog_repo_name=COG_REPO_NAME, cog_repo_url=COG_REPO_URL)
        )

    def __init__(self, bot: Red, support) -> None:
        super().__init__()
        self.bot = bot
        self._support = support
        self._unloading = False
        self._settings_store = resolve_settings_store(
            support, cog_data_path(raw_name="NHCogs")
        )
        self._legacy_config = Config.get_conf(
            self,
            identifier=self.CONFIG_IDENTIFIER,
            force_registration=True,
        )
        self._legacy_config.register_guild(**settings.DEFAULTS)
        self.config: typing.Any = self._settings_store.namespace(
            "Honeypot",
            guild_defaults=settings.DEFAULTS,
        )
        self._manual_punishment = manual_punishment.ManualPunishmentController(self)
        self._joinwatch_verification = JoinwatchVerification(self)
        self._joinwatch_groups = JoinwatchGroups(self)
        self._joinwatch_waves = JoinwatchWaves(self)
        self._joinwatch_restore_task: asyncio.Task | None = None
        self._wave_render_state: dict[tuple[int, str], tuple[float, str]] = {}
        self._joinwatch_last_prune: dict[int, datetime] = {}

        self._post_ban_sweep_tasks: set[asyncio.Task] = set()
        self._case_review_tasks: set[asyncio.Task] = set()
        self._gif_detector_tasks: set[asyncio.Task] = set()
        self._gif_detector_seen_messages: dict[tuple[int, int], None] = {}
        self._gif_detector_animated_guilds: set[int] = set()
        self._gif_detector_hits: dict[tuple[int, int], deque[float]] = {}
        self._gif_detector_active_mutes: dict[tuple[int, int], float] = {}
        self._gif_detector_mutes_in_flight: set[tuple[int, int]] = set()
        self._gif_detector_remote_media_in_flight: set[tuple[int, int]] = set()
        self._gif_detector_rate_lock = asyncio.Lock()
        self._gif_detector_remote_inspector = RemoteMediaInspector()
        self._hot_purge_users: dict[int, dict[int, datetime]] = defaultdict(dict)
        self._message_registry = MessageRegistry(
            cog_data_path(self) / "message_registry.sqlite"
        )
        self._intent_backlog = intent_backlog.IntentBacklog(cog_data_path(self) / "intent_backlog.sqlite")
        self._intent_backlog_task: asyncio.Task | None = None
        self._imagescan_db_path = cog_data_path(self) / "imagescan.sqlite"
        self._imagescan_files_path = cog_data_path(self) / "imagescan_files"
        self._imagescan_store = ImageScanStore(
            self._imagescan_db_path,
            self._imagescan_files_path,
        )
        self._imagescan_db_lock: asyncio.Lock = asyncio.Lock()
        self._detection_case_db_path = cog_data_path(self) / "detection_cases.sqlite"
        self._detection_case_files_path = cog_data_path(self) / "detection_case_files"
        self._case_store = DetectionCaseStore(self._detection_case_db_path)
        self._case_review_service = CaseReviewService(self._case_store)
        self._case_views: dict[str, object] = {}
        self._case_restore_task: asyncio.Task | None = None
        self._daily_stats_task: asyncio.Task | None = None
        self._initial_image_scan_tasks: set[asyncio.Task] = set()
        self._initial_image_scan_batches: dict[
            tuple[int, int], dict[int, asyncio.Task]
        ] = {}
        self._detection_case_evidence_lock: asyncio.Lock = asyncio.Lock()
        # Read through the module so this semaphore and the deletion barrier in
        # review_publication.py can never be sized from two separate bindings.
        self._detection_case_capture_slots = asyncio.Semaphore(
            review_publication.DETECTION_CAPTURE_CONCURRENCY
        )
        self._detection_admission_locks = tuple(asyncio.Lock() for _ in range(64))
        self._detection_publication_locks = tuple(asyncio.Lock() for _ in range(64))
        self._detection_heartbeat_interval_seconds = DETECTION_HEARTBEAT_INTERVAL_SECONDS
        self._detection_operation_handlers = OperationHandlerRegistry()

    async def red_delete_data_for_user(
        self, *, requester: typing.Any, user_id: int
    ) -> None:
        """Remove optional context or run Red's stronger explicit deletion scope."""
        if requester not in {"user", "user_strict", "owner", "discord_deleted_user"}:
            raise ValueError("Unsupported user-data deletion requester")
        if requester in {"user", "user_strict"}:
            await asyncio.to_thread(self._case_store.redact_user_case_context, user_id)
            await self._joinwatch_verification.redact_user_context(user_id)
            return
        await self._delete_retained_data_scope(
            self._message_registry.forget_user,
            self._case_store.plan_user_case_deletion,
            user_id,
        )
        await self._joinwatch_verification.delete_user_data(user_id)
        for guild in self.bot.guilds:
            await self._joinwatch_groups.delete_user(guild, user_id)
            await self._joinwatch_waves.delete_user(guild, user_id)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild) -> None:
        """Delete retained message and detection-case data when Red leaves a guild."""
        await self._delete_retained_data_scope(
            self._message_registry.forget_guild,
            self._case_store.plan_guild_case_deletion,
            guild.id,
        )
        await self._joinwatch_verification.delete_guild_data(guild)
        await self._joinwatch_groups.delete_guild(guild)
        await self._joinwatch_waves.delete_guild(guild)
        self._joinwatch_last_prune.pop(guild.id, None)
        config = self.config.guild(guild)
        await config.set_raw("captcha_panel_channel_id", value=None)
        await config.set_raw("captcha_panel_message_id", value=None)

    async def _delete_retained_data_scope(
        self,
        forget_scope: typing.Callable[[int], typing.Awaitable[typing.Any]],
        plan_scope: typing.Callable[[int], typing.Any],
        scope_id: int,
    ) -> None:
        failures: list[Exception] = []
        try:
            await forget_scope(scope_id)
        except Exception as error:
            failures.append(error)
        try:
            await review_publication._delete_detection_case_scope(
                self,
                plan_scope,
                scope_id,
            )
        except Exception as error:
            failures.append(error)
        if not failures:
            return
        if len(failures) > 1:
            log.error(
                "Multiple retained-data deletion operations failed",
                exc_info=(
                    type(failures[1]),
                    failures[1],
                    failures[1].__traceback__,
                ),
            )
        raise failures[0]

    @commands.Cog.listener()
    async def on_raw_message_delete(self, payload: typing.Any) -> None:
        await asyncio.to_thread(
            self._case_store.invalidate_timeline_publications,
            payload.channel_id,
            (payload.message_id,),
        )
        await self._message_registry.forget(payload.message_id)

    @commands.Cog.listener()
    async def on_raw_bulk_message_delete(self, payload: typing.Any) -> None:
        await asyncio.to_thread(
            self._case_store.invalidate_timeline_publications,
            payload.channel_id,
            payload.message_ids,
        )
        await self._message_registry.forget_many(payload.message_ids)

    @commands.Cog.listener()
    async def on_raw_message_edit(self, payload: typing.Any) -> None:
        if "pinned" in payload.data:
            await self._message_registry.set_pinned(
                payload.message_id,
                bool(payload.data["pinned"]),
            )
        await gif_detector.on_raw_message_edit(self, payload)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel: typing.Any) -> None:
        await self._message_registry.forget_channel(channel.guild.id, channel.id)
        await channel_routing.clear_deleted_channel(self, channel)
        await manual_punishment.clear_deleted_channel(self, channel)

    @commands.Cog.listener()
    async def on_thread_delete(self, thread: typing.Any) -> None:
        await self._message_registry.forget_channel(thread.guild.id, thread.id)
        await channel_routing.clear_deleted_channel(self, thread)
        await manual_punishment.clear_deleted_channel(self, thread)

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: typing.Any) -> None:
        await manual_punishment.clear_deleted_role(self, role)

    async def cleanup_channel(
        self, ctx: commands.Context, count: int
    ) -> CleanupResult:
        return await cleanup.cleanup_channel(self, ctx, count)

    async def cleanup_user(
        self, ctx: commands.Context, user_id: int, count: int
    ) -> CleanupResult:
        return await cleanup.cleanup_user(self, ctx, user_id, count)

    async def cleanup_after(
        self,
        ctx: commands.Context,
        boundary_id: int,
        *,
        delete_pinned: bool = False,
    ) -> CleanupResult:
        return await cleanup.cleanup_after(
            self,
            ctx,
            boundary_id,
            delete_pinned=delete_pinned,
        )

    async def cleanup_before(
        self,
        ctx: commands.Context,
        boundary_id: int,
        count: int,
        *,
        delete_pinned: bool = False,
    ) -> CleanupResult:
        return await cleanup.cleanup_before(
            self,
            ctx,
            boundary_id,
            count,
            delete_pinned=delete_pinned,
        )

    async def cleanup_between(
        self,
        ctx: commands.Context,
        older_id: int,
        newer_id: int,
        *,
        delete_pinned: bool = False,
    ) -> CleanupResult:
        return await cleanup.cleanup_between(
            self,
            ctx,
            older_id,
            newer_id,
            delete_pinned=delete_pinned,
        )

    async def _increment_stat(self, guild: discord.Guild, key: str, amount: int = 1) -> None:
        guild_config = getattr(self.config, "guild", None)
        if not callable(guild_config):
            return
        async with guild_config(guild).stats() as stats:
            stats.setdefault(key, 0)
            stats[key] += amount

    async def _record_daily_stat(
        self,
        guild: discord.Guild,
        occurred_at: datetime,
        metric: str,
    ) -> None:
        try:
            await asyncio.to_thread(
                self._case_store.record_daily_stat,
                guild.id,
                occurred_at,
                metric,
            )
        except Exception as error:
            log.exception(
                "Failed to record daily statistic %s for guild %s",
                metric,
                guild.id,
            )
            await self._support.report_operational_error(
                guild_id=guild.id, source="Honeypot", action="record daily statistic", error=error
            )

    # Detection seam: another cog module or a test reaches these through
    # `self`, so the cog keeps a one-line delegation while the implementation
    # lives in `detection.py`. The four static re-exports below were
    # `@staticmethod`s that never touched `self`, so their twins take no cog.
    _ban_delete_message_seconds = staticmethod(detection._ban_delete_message_seconds)
    _persisted_capture_results = staticmethod(detection._persisted_capture_results)
    _signal_action = staticmethod(detection._signal_action)
    _public_moderation_reason = staticmethod(detection._public_moderation_reason)

    async def _remove_review_mute_role(
        self,
        member: discord.Member,
        role: discord.Role,
        reason: str,
    ) -> bool:
        return await detection._remove_review_mute_role(self, member, role, reason)

    async def _send_config_dump(
        self,
        ctx: commands.Context,
        title: str,
        entries: list[tuple[str, typing.Any]],
    ) -> None:
        return await detection._send_config_dump(self, ctx, title, entries)

    def _dry_run_label(self, action: str) -> str:
        return detection._dry_run_label(self, action)

    def _missing_action_permission(self, guild: discord.Guild, action: str) -> str | None:
        return detection._missing_action_permission(self, guild, action)

    def _missing_role_assignment_permission(self, guild: discord.Guild, role: discord.Role) -> str | None:
        return detection._missing_role_assignment_permission(self, guild, role)

    async def _run_detection_reconciliation(
        self, *, now: datetime | None = None
    ) -> None:
        return await detection._run_detection_reconciliation(self, now=now)

    async def resolve_detection_case(
        self,
        case_id: str,
        resolution: str,
        moderator_id: int | None = None,
        *,
        now: datetime | None = None,
        defer_final_operations: bool = False,
    ) -> bool:
        return await detection.resolve_detection_case(
            self,
            case_id,
            resolution,
            moderator_id,
            now=now,
            defer_final_operations=defer_final_operations,
        )

    async def _execute_case_final_operations(
        self,
        case_id: str,
        now: datetime,
    ) -> None:
        return await detection._execute_case_final_operations(self, case_id, now)

    async def _execute_detection_message_child(
        self,
        snapshot,
        operation_type: OperationType,
        sequence: int,
        now: datetime,
    ) -> bool:
        return await detection._execute_detection_message_child(
            self, snapshot, operation_type, sequence, now
        )

    async def _release_detection_case_roles(
        self, case_id: str, now: datetime
    ) -> None:
        return await detection._release_detection_case_roles(self, case_id, now)

    async def _execute_detection_case_operation(
        self,
        operation,
        now: datetime,
        *,
        live_message=None,
        timings: dict[str, float] | None = None,
    ) -> None:
        return await detection._execute_detection_case_operation(
            self,
            operation,
            now,
            live_message=live_message,
            timings=timings,
        )

    async def _renew_detection_operation(self, operation) -> None:
        return await detection._renew_detection_operation(self, operation)

    def _detection_admission_lock(self, guild_id: int, user_id: int) -> asyncio.Lock:
        index = (guild_id * 31 + user_id) % len(self._detection_admission_locks)
        return self._detection_admission_locks[index]

    async def _wait_for_detection_admission(self, guild_id: int, user_id: int) -> None:
        lock = self._detection_admission_lock(guild_id, user_id)
        await lock.acquire()
        lock.release()

    async def _collect_detection_signals(
        self, message: discord.Message, guild_settings: GuildSettings
    ) -> tuple[DetectionSignal, ...]:
        return await detection._collect_detection_signals(self, message, guild_settings)

    async def _process_detected_message(
        self,
        message: discord.Message,
        guild_settings: GuildSettings,
        signals: tuple[DetectionSignal, ...],
        *,
        timings: dict[str, float] | None = None,
        admission_lock: detection._AdmissionLease | None = None,
    ) -> None:
        return await detection._process_detected_message(
            self,
            message,
            guild_settings,
            signals,
            timings=timings,
            admission_lock=admission_lock,
        )

    async def _suspicion_reasons(
        self, message: discord.Message, guild_settings: GuildSettings
    ) -> list[str]:
        return await detection._suspicion_reasons(self, message, guild_settings)

    async def _observe_message(self, message: discord.Message) -> None:
        return await detection._observe_message(self, message)

    def _deactivate_forward_purge(self, guild_id: int, user_id: int) -> None:
        return detection._deactivate_forward_purge(self, guild_id, user_id)

    def _is_forward_purge_active(self, guild_id: int, user_id: int) -> bool:
        return detection._is_forward_purge_active(self, guild_id, user_id)

    def _get_cached_message_channel(
        self, guild: discord.Guild, channel_id: int
    ) -> typing.Any | None:
        return detection._get_cached_message_channel(self, guild, channel_id)

    async def _cached_purge_user_messages(
        self,
        guild: discord.Guild,
        user_id: int,
        guild_settings: GuildSettings,
        *,
        exclude_message_id: int | None = None,
    ) -> int:
        return await detection._cached_purge_user_messages(
            self, guild, user_id, guild_settings, exclude_message_id=exclude_message_id
        )

    def _schedule_post_ban_sweep(self, guild: discord.Guild, user_id: int) -> None:
        return detection._schedule_post_ban_sweep(self, guild, user_id)

    async def _purge_detection_case_cached_messages(
        self,
        guild: discord.Guild,
        user_id: int,
        guild_settings: GuildSettings,
        case_id: str,
        message_sequence: int,
        *,
        exclude_message_id: int | None = None,
    ) -> int:
        return await detection._purge_detection_case_cached_messages(
            self,
            guild,
            user_id,
            guild_settings,
            case_id=case_id,
            message_sequence=message_sequence,
            exclude_message_id=exclude_message_id,
        )

    async def _spam_suspicion_reasons(
        self, message: discord.Message, guild_settings: GuildSettings
    ) -> list[str]:
        return await detection._spam_suspicion_reasons(self, message, guild_settings)

    async def _punitive_effect_allowed(self, guild: discord.Guild) -> bool:
        return await punitive_effect_allowed(self, guild)

    async def _execute_action(
        self,
        guild: discord.Guild,
        member: discord.Member | discord.User | discord.Object,
        created_at: datetime,
        settings: GuildSettings,
        *,
        reason: str,
        origin: ModerationOrigin,
        action: str | None = None,
        moderator: discord.Member | discord.User | discord.Object | None = None,
    ) -> ModerationEffectResult:
        return await detection._execute_action(
            self,
            guild,
            member,
            created_at,
            settings,
            reason=reason,
            origin=origin,
            action=action,
            moderator=moderator,
        )

    # Imagescan seam: `detection.py` and its tests reach these through `self`,
    # so the cog keeps a one-line delegation while the implementation lives in
    # `imagescan.py`. `detection.py` has landed and still calls them on the cog,
    # because the detection tests stub them as cog attributes.
    async def _init_imagescan_store(self) -> None:
        return await imagescan._init_imagescan_store(self)

    async def _imagescan_load_samples(self, guild_id: int) -> list[ImageSample]:
        return await imagescan._imagescan_load_samples(self, guild_id)

    async def _imagescan_model_state(self, guild_id: int, configured_threshold: int) -> dict[str, typing.Any]:
        return await imagescan._imagescan_model_state(self, guild_id, configured_threshold)

    async def _imagescan_profile(self, guild_id: int) -> dict[str, int]:
        return await imagescan._imagescan_profile(self, guild_id)

    async def _imagescan_increment_profile(self, guild_id: int, increments: dict[str, int]) -> None:
        return await imagescan._imagescan_increment_profile(self, guild_id, increments)

    async def _imagescan_add_file_sample(
        self,
        guild_id: int,
        source_path: Path,
        decision: str,
        moderator_id: int | None,
    ) -> tuple[str, dict[str, typing.Any] | None]:
        return await imagescan._imagescan_add_file_sample(
            self, guild_id, source_path, decision, moderator_id
        )

    async def _is_joinwatch_active_role(
        self,
        guild: discord.Guild,
        member_id: int,
        role_id: int,
    ) -> bool:
        pending_role = await joinwatch_state.read_row(self, guild, member_id, "pending_role")
        if pending_role is None:
            return False
        try:
            return int(pending_role["role_id"]) == role_id
        except (KeyError, TypeError, ValueError):
            return False

    async def _get_member_or_fetch(self, guild: discord.Guild, member_id: int) -> discord.Member | None:
        member = guild.get_member(member_id)
        if member is not None:
            return member
        try:
            return await for_bot(self.bot).run(Priority.ENFORCEMENT, guild.fetch_member, member_id)
        except (discord.HTTPException, discord.NotFound, discord.Forbidden):
            return None

    async def _get_user_or_object(self, user_id: int) -> discord.User | discord.Object:
        try:
            return await for_bot(self.bot).run(Priority.ENFORCEMENT, self.bot.fetch_user, user_id)
        except (discord.HTTPException, discord.NotFound, discord.Forbidden):
            return discord.Object(id=user_id)

    def _automated_kick_fail_warning_enabled(self, enabled: bool) -> bool:
        return enabled

    async def _create_kick_fail_warning(
        self,
        guild: discord.Guild,
        user_id: int,
        *,
        moderator: typing.Any = None,
    ) -> tuple[str | None, str | None]:
        user = await self._get_user_or_object(user_id)
        try:
            await modlog.create_case(
                self.bot,
                guild,
                datetime.now(timezone.utc),
                action_type="warning",
                user=user,
                moderator=moderator or guild.me,
                reason=KICK_FAIL_WARNING_REASON,
            )
        except Exception as error:
            log.exception("Failed to create kick-fail warning case for user %s in guild %s", user_id, guild.id)
            await self._support.report_operational_error(
                guild_id=guild.id, source="Honeypot", action="record kick-fail warning", error=error
            )
            return (None, discord_text("honeypot.i_couldn_t_create_a_warning_case"))
        return (discord_text("honeypot.warning_applied_suspicious_kick_avoidance"), None)

    def _format_options(self, options: tuple[str, ...]) -> str:
        return ", ".join(f"`{option}`" for option in options)

    def _get_text_channel_or_thread(
        self, guild: discord.Guild, channel_id: int | None
    ) -> discord.TextChannel | discord.Thread | None:
        if channel_id is None:
            return None
        channel = guild.get_channel(channel_id)
        if channel is None and hasattr(guild, "get_thread"):
            channel = guild.get_thread(channel_id)
        if channel is None:
            channel = self.bot.get_channel(channel_id)
        if isinstance(channel, (discord.TextChannel, discord.Thread)):
            return channel
        return None

    async def _fetch_text_channel_or_thread(
        self, guild: discord.Guild, channel_id: int | None
    ) -> discord.TextChannel | discord.Thread | None:
        channel = self._get_text_channel_or_thread(guild, channel_id)
        if channel is not None or channel_id is None:
            return channel
        fetch_channel = getattr(guild, "fetch_channel", None)
        if not callable(fetch_channel):
            return None
        try:
            channel = await for_bot(self.bot).run(Priority.BACKGROUND, fetch_channel, channel_id)
        except discord.NotFound:
            return None
        if isinstance(channel, (discord.TextChannel, discord.Thread)):
            return channel
        return None

    async def _fetch_message_channel(
        self, guild: discord.Guild, channel_id: int | None, *, priority=Priority.ENFORCEMENT
    ) -> typing.Any | None:
        if channel_id is None:
            return None
        channel = guild.get_channel(channel_id)
        if channel is None and hasattr(guild, "get_thread"):
            channel = guild.get_thread(channel_id)
        if channel is None:
            channel = self.bot.get_channel(channel_id)
        if channel is None:
            fetch_channel = getattr(guild, "fetch_channel", None)
            if not callable(fetch_channel):
                raise RuntimeError("detection source channel cannot be fetched")
            try:
                channel = await for_bot(self.bot).run(priority, fetch_channel, channel_id)
            except discord.NotFound:
                return None
        if not callable(getattr(channel, "fetch_message", None)):
            raise RuntimeError("detection source channel cannot resolve messages")
        return channel

    def _missing_channel_permissions(
        self,
        guild: discord.Guild,
        channel: discord.TextChannel | discord.Thread,
        *,
        send_messages: bool = True,
        read_history: bool = False,
        manage_messages: bool = False,
        create_public_threads: bool = False,
        send_in_threads: bool = False,
        embed_links: bool = False,
        attach_files: bool = False,
        manage_threads: bool = False,
    ) -> str | None:
        me = guild.me
        if me is None:
            return discord_text("honeypot.i_couldn_t_check_my_permissions_in")
        perms = channel.permissions_for(me)
        if not perms.view_channel:
            return discord_text("honeypot.i_need_view_channel_in", channel=channel.mention)
        if send_messages and not perms.send_messages:
            return discord_text("honeypot.i_need_send_messages_in", channel=channel.mention)
        if read_history and not perms.read_message_history:
            return discord_text("honeypot.i_need_read_message_history_in", channel=channel.mention)
        if manage_messages and not perms.manage_messages:
            return discord_text("honeypot.i_need_manage_messages_in", channel=channel.mention)
        if create_public_threads and not perms.create_public_threads:
            return discord_text("honeypot.i_need_create_public_threads_in",
                channel=channel.mention
            )
        if send_in_threads and not perms.send_messages_in_threads:
            return discord_text("honeypot.i_need_send_messages_in_threads_in",
                channel=channel.mention
            )
        if embed_links and not perms.embed_links:
            return discord_text("honeypot.i_need_embed_links_in",
                channel=channel.mention
            )
        if attach_files and not perms.attach_files:
            return discord_text("honeypot.i_need_attach_files_in",
                channel=channel.mention
            )
        if manage_threads and not perms.manage_threads:
            return discord_text("honeypot.i_need_manage_threads_in",
                channel=channel.mention
            )
        return None

    def _format_channel_setting(self, guild: discord.Guild, channel_id: int | None) -> str:
        channel = self._get_text_channel_or_thread(guild, channel_id)
        if channel is not None:
            return f"#{channel.name}"
        return (
            discord_text("honeypot.not_set")
            if channel_id is None
            else discord_text("honeypot.missing_channel", id=channel_id)
        )

    def _format_role_setting(self, guild: discord.Guild, role_id: int | None) -> str:
        role = guild.get_role(role_id) if role_id else None
        if role is not None:
            return f"{role.mention} ({role.id})"
        return discord_text("honeypot.not_set") if role_id is None else discord_text("honeypot.missing", id=role_id)

    def _format_bool_setting(self, value: bool) -> str:
        return discord_text("honeypot.enabled") if value else discord_text("honeypot.disabled")

    @staticmethod
    def _group_overview_is_private(ctx: commands.Context) -> bool:
        return command_overview.group_overview_is_private(ctx)

    @staticmethod
    def _channel_is_private(guild: typing.Any, channel: typing.Any) -> bool:
        return command_overview.channel_is_private(guild, channel)

    @staticmethod
    def _group_overview_embeds(
        title: str,
        description: str,
        fields: list[tuple[str, str]],
    ) -> list[discord.Embed]:
        return command_overview.overview_embeds(title, description, fields)

    async def _send_group_overview(
        self,
        ctx: commands.Context,
        config_sender: typing.Callable[..., typing.Awaitable[None]] | None = None,
        *,
        title: str | None = None,
    ) -> None:
        config_callback = (
            None
            if config_sender is None
            else lambda: config_sender(self, ctx)
        )
        await command_overview.send_group_overview(
            ctx,
            config_callback,
            title=title,
        )

    async def _is_protected_member(
        self,
        member: discord.Member | discord.User,
        guild: discord.Guild | None = None,
    ) -> bool:
        if member.id in getattr(self.bot, "owner_ids", ()):
            return True
        member_guild = getattr(member, "guild", None)
        guild = member_guild or guild
        if guild is None:
            return True
        if member_guild is None or not hasattr(member, "guild_permissions"):
            resolved_member = guild.get_member(member.id)
            if resolved_member is None:
                fetch_member = getattr(guild, "fetch_member", None)
                if not callable(fetch_member):
                    await self._record_operational_failure(
                        guild.id,
                        "member_resolution",
                        discord_text("honeypot.could_not_resolve_guild_member_lookup_unavailable", member_id=member.id),
                    )
                    return True
                try:
                    resolved_member = await for_bot(self.bot).run(Priority.ENFORCEMENT, fetch_member, member.id)
                except discord.NotFound:
                    return False
                except discord.HTTPException as error:
                    await self._record_operational_failure(
                        guild.id,
                        "member_resolution",
                        discord_text("honeypot.could_not_resolve_guild_member", member_id=member.id, error=error),
                    )
                    return True
            member = resolved_member
        me = guild.me
        if me is None:
            return True
        return (
            await self.bot.is_mod(member)
            or await self.bot.is_admin(member)
            or member.guild_permissions.manage_guild
            or member.top_role >= me.top_role
        )

    def _format_bytes(self, size: int) -> str:
        if size >= 1024 * 1024:
            return discord_text("honeypot.bytes.megabytes", size=size / (1024 * 1024))
        if size >= 1024:
            return discord_text("honeypot.bytes.kilobytes", size=size / 1024)
        return discord_text("honeypot.bytes.bytes", size=size)

    async def _prune_unknown_guild_config(self) -> None:
        registered_keys = settings.DEFAULTS.keys()
        for guild_id, values in (await self.config.all_guilds()).items():
            unknown_keys = sorted(set(values).difference(registered_keys))
            if not unknown_keys:
                continue
            guild_config = self.config.guild_from_id(guild_id)
            for key in unknown_keys:
                await guild_config.clear_raw(key)
            log.info(
                "Removed unknown Honeypot config keys for guild %s: %s",
                guild_id,
                ", ".join(unknown_keys),
            )

    async def _close_stores(self) -> None:
        first_error: BaseException | None = None
        try:
            await self._message_registry.close()
        except BaseException as error:
            first_error = error
            if not isinstance(error, asyncio.CancelledError):
                log.exception("Failed to close Honeypot message registry")
        try:
            await close_sqlite_async(self._intent_backlog.close)
        except BaseException as error:
            if first_error is None:
                first_error = error
            if not isinstance(error, asyncio.CancelledError):
                log.exception("Failed to close Honeypot intent backlog")
        close_case_store = getattr(self._case_store, "close", None)
        if callable(close_case_store):
            try:
                await close_sqlite_async(close_case_store)
            except BaseException as error:
                if first_error is None:
                    first_error = error
                if not isinstance(error, asyncio.CancelledError):
                    log.exception("Failed to close Honeypot detection case store")
        if first_error is not None:
            raise first_error

    async def cog_load(self) -> None:
        await super().cog_load()
        self._unloading = False
        try:
            await self._settings_store.initialize()
            migrate = getattr(self.config, "migrate_from_red_config", None)
            if callable(migrate):
                await migrate(self._legacy_config)
            await self._init_imagescan_store()
            self._message_registry.open(flush_interval=1.0)
            await self._message_registry.initialize()
            self._intent_backlog.open()
            await self._intent_backlog.initialize()
            self._detection_case_files_path.mkdir(parents=True, exist_ok=True)
            open_case_store = getattr(self._case_store, "open", None)
            if callable(open_case_store):
                open_case_store()
            await asyncio.to_thread(self._case_store.initialize, startup=True)
            await self._prune_unknown_guild_config()
        except BaseException:
            try:
                await self._close_stores()
            except BaseException as close_error:
                if not isinstance(close_error, asyncio.CancelledError):
                    log.exception("Failed to close Honeypot stores after startup error")
            raise
        await self._run_detection_reconciliation()
        await captcha_commands.restore_panels(self)
        self._joinwatch_restore_task = asyncio.create_task(self._restore_joinwatch())
        self._joinwatch_restore_task.add_done_callback(lambda task: self._observe_background_task(task, discord_text("honeypot.joinwatch_restoration")))
        self.joinwatch_auto_role_loop.start()
        self.joinwatch_wave_loop.start()
        self.joinwatch_raid_loop.start()
        self.joinwatch_raid_notice_loop.start()
        self.purge_cache_cleanup_loop.start()
        self.detection_case_loop.start()
        self.detection_reconciliation_loop.start()
        self._case_restore_task = asyncio.create_task(self._restore_detection_case_views())
        self._case_restore_task.add_done_callback(
            lambda task: self._observe_background_task(task, discord_text("honeypot.detection_case_view_restoration"))
        )
        self._daily_stats_task = asyncio.create_task(daily_stats.publisher_loop(self))
        self._daily_stats_task.add_done_callback(
            lambda task: self._observe_background_task(task, discord_text("honeypot.daily_statistics_publisher"))
        )
        self._manual_punishment.register()
        self._intent_backlog_task = asyncio.create_task(intent_backlog.worker(self))
        self._intent_backlog_task.add_done_callback(
            lambda task: self._observe_background_task(task, discord_text("honeypot.deferred_message_processing"))
        )

    def runtime_health_issues(self) -> tuple[str, ...]:
        issues = []
        loops = (
            (self.joinwatch_auto_role_loop, discord_text("honeypot.joinwatch_auto_role_loop")),
            (self.joinwatch_wave_loop, discord_text("honeypot.joinwatch_wave_loop")),
            (self.joinwatch_raid_loop, discord_text("honeypot.joinwatch_raid_loop")),
            (self.joinwatch_raid_notice_loop, discord_text("honeypot.joinwatch_raid_notice_loop")),
            (self.purge_cache_cleanup_loop, discord_text("honeypot.purge_cache_cleanup_loop")),
            (self.detection_case_loop, discord_text("honeypot.detection_case_loop")),
            (self.detection_reconciliation_loop, discord_text("honeypot.detection_reconciliation_loop")),
        )
        for loop, label in loops:
            task = loop.get_task()
            if not loop.is_running() or loop.failed():
                issues.append(discord_text("honeypot.is_not_running", label=label))
            elif (issue := task_health_issue(task, label)) is not None:
                issues.append(issue)
        daily_issue = task_health_issue(
            self._daily_stats_task,
            discord_text("honeypot.daily_statistics_publisher"),
        )
        if daily_issue is not None:
            issues.append(daily_issue)
        return tuple(issues)

    def _observe_background_task(self, task: asyncio.Task, label: str) -> None:
        if task.cancelled():
            return
        try:
            error = task.exception()
        except asyncio.CancelledError:
            return
        if error is not None:
            self._support.schedule_error(source="Honeypot", action=label, error=error)
            log.error(
                "%s failed",
                label,
                exc_info=(type(error), error, error.__traceback__),
            )

    async def _cancel_owned_task(self, task: asyncio.Task | None) -> None:
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:
            # The done callback observes and logs task failures.
            pass

    async def _cancel_task_group(self, tasks_set: set[asyncio.Task]) -> None:
        pending = tuple(tasks_set)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        tasks_set.clear()

    def _cancel_all_background_work(self) -> list[asyncio.Task[typing.Any]]:
        tasks_to_await: list[asyncio.Task[typing.Any]] = []
        seen: set[int] = set()

        def register(
            task: asyncio.Task[typing.Any] | None
        ) -> None:
            if task is None or id(task) in seen:
                return
            seen.add(id(task))
            if not task.done():
                task.cancel()
            tasks_to_await.append(task)

        for attr in (
            "_intent_backlog_task",
            "_joinwatch_restore_task",
            "_case_restore_task",
            "_daily_stats_task",
        ):
            register(getattr(self, attr))
            setattr(self, attr, None)

        loops = (
            self.joinwatch_auto_role_loop,
            self.joinwatch_wave_loop,
            self.joinwatch_raid_loop,
            self.joinwatch_raid_notice_loop,
            self.purge_cache_cleanup_loop,
            self.detection_case_loop,
            self.detection_reconciliation_loop,
        )
        for loop in loops:
            loop_task = loop.get_task()
            loop.cancel()
            register(loop_task)

        for task_group in (
            self._gif_detector_tasks,
            self._post_ban_sweep_tasks,
            self._case_review_tasks,
            self._initial_image_scan_tasks,
        ):
            for task in tuple(task_group):
                register(task)
            task_group.clear()

        self._gif_detector_animated_guilds.clear()
        self._gif_detector_hits.clear()
        self._gif_detector_active_mutes.clear()
        self._gif_detector_mutes_in_flight.clear()
        self._gif_detector_remote_media_in_flight.clear()
        self._initial_image_scan_batches.clear()
        return tasks_to_await

    async def _await_cancelled_tasks(
        self, tasks_to_await: list[asyncio.Task[typing.Any]]
    ) -> asyncio.CancelledError | None:
        cancellation: asyncio.CancelledError | None = None
        for task in tasks_to_await:
            while not task.done():
                try:
                    await asyncio.wait({task})
                except asyncio.CancelledError as error:
                    cancellation = error
            if not task.cancelled():
                task.exception()
        return cancellation

    async def _stop_background_work(self) -> asyncio.CancelledError | None:
        tasks_to_await = self._cancel_all_background_work()
        cancellation = await self._await_cancelled_tasks(tasks_to_await)
        first_error: Exception | None = None
        for closer in (
            self._joinwatch_verification.close,
            self._manual_punishment.shutdown,
        ):
            shutdown_task = asyncio.ensure_future(closer())
            while not shutdown_task.done():
                try:
                    await asyncio.wait({shutdown_task})
                except asyncio.CancelledError as error:
                    cancellation = error
            if not shutdown_task.cancelled():
                error = shutdown_task.exception()
                if isinstance(error, Exception) and first_error is None:
                    first_error = error
        if first_error is not None:
            raise first_error
        return cancellation

    async def cog_unload(self) -> None:
        self._unloading = True
        cancellation: asyncio.CancelledError | None = None
        try:
            cancellation = await self._stop_background_work()
        finally:
            try:
                await self._close_stores()
            finally:
                await super().cog_unload()
        if cancellation is not None:
            raise cancellation

    @tasks.loop(minutes=1)
    async def purge_cache_cleanup_loop(self) -> None:
        return await detection.purge_cache_cleanup_loop(self)

    @tasks.loop(minutes=1)
    async def detection_case_loop(self) -> None:
        should_run = getattr(self._case_store, "should_run_reconciliation", None)
        if callable(should_run) and not should_run():
            return None
        return await detection.detection_case_loop(self)

    @detection_case_loop.before_loop
    async def before_detection_case_loop(self) -> None:
        await self.bot.wait_until_red_ready()

    @tasks.loop(seconds=DETECTION_FAST_RETRY_SECONDS)
    async def detection_reconciliation_loop(self) -> None:
        should_run = getattr(self._case_store, "should_run_reconciliation", None)
        if callable(should_run) and not should_run():
            return
        await self._run_detection_reconciliation()

    @detection_reconciliation_loop.before_loop
    async def before_detection_reconciliation_loop(self) -> None:
        await self.bot.wait_until_red_ready()

    async def _send_operational_alert(self, guild_id: int, content: str) -> None:
        await self._support.send_technical_alert(guild_id, content)

    async def cog_command_error(self, ctx, error) -> None:
        await self._support.handle_command_error(ctx, error, source="Honeypot")

    async def _record_operational_failure(
        self,
        guild_id: int,
        source: OperationType | str,
        summary: str,
        *,
        case_id: str | None = None,
        operation_id: str | None = None,
        attempts: int = 1,
        terminal: bool = False,
    ) -> None:
        source_value = source.value if isinstance(source, OperationType) else source
        try:
            failure = await asyncio.to_thread(
                self._case_store.record_operational_failure,
                guild_id=guild_id,
                source=source,
                summary=summary,
                occurred_at=datetime.now(timezone.utc),
                case_id=case_id,
                operation_id=operation_id,
            )
        except Exception as error:
            log.exception("Could not persist Honeypot operational failure")
            await self._support.report_operational_error(
                guild_id=guild_id, source="Honeypot", action="record operational failure", error=error
            )
            return
        slow_retry_started = (
            not terminal and attempts == DETECTION_FAST_RETRY_LIMIT + 1
        )
        if failure.occurrences == 1 or slow_retry_started:
            if terminal:
                state = "terminal"
            elif slow_retry_started:
                state = discord_text("honeypot.fast_retries_exhausted_slow_retry_scheduled")
            else:
                state = discord_text("honeypot.will_retry")
            await self._send_operational_alert(
                guild_id,
                discord_text("honeypot.honeypot_operation_failed_attempt", source_value=source_value, attempts=attempts, state=state, summary=summary[:500]),
            )

    async def _restore_detection_case_views(self) -> None:
        await self.bot.wait_until_red_ready()
        snapshots = await asyncio.to_thread(self._case_store.list_open_cases)
        for snapshot in snapshots:
            message_id = snapshot.case.review_message_id
            if message_id is None:
                continue
            projection = render_case(snapshot)
            pending_feedback = review_publication._pending_feedback_items(
                projection.feedback_items
            )
            view = DetectionCaseView(
                self,
                snapshot.case.case_id,
                has_image_feedback=bool(pending_feedback),
                feedback_items=pending_feedback,
                moderation_actions=projection.moderation_actions,
            )
            self._case_views[snapshot.case.case_id] = view
            self.bot.add_view(view, message_id=message_id)
            await asyncio.to_thread(
                self._case_store.invalidate_case_timeline_renders,
                snapshot.case.case_id,
            )
            await self._case_review_rerender(snapshot.case.case_id)

    # ─── Detection ────────────────────────────────────────────────────────

    # Imagescan seam - see `_init_imagescan_store`.
    async def _initial_image_signal(
        self,
        message: discord.Message,
        guild_settings: GuildSettings,
        *,
        action_override: ActionIntent | None = None,
    ) -> DetectionSignal | None:
        return await imagescan._initial_image_signal(
            self, message, guild_settings, action_override=action_override
        )

    # Imagescan seam - see `_init_imagescan_store`.
    async def _scan_image_attachments(
        self,
        message: discord.Message,
        samples,
        threshold: int,
        *,
        capture_results: tuple[detection_runtime.CaptureResult, ...] = (),
        limit: int | None = None,
        stop_after_match: bool = False,
        batch_key: tuple[int, int] | None = None,
        skip_positions: frozenset[int] = frozenset(),
    ) -> tuple[dict[str, object], ...]:
        return await imagescan._scan_image_attachments(
            self,
            message,
            samples,
            threshold,
            capture_results=capture_results,
            limit=limit,
            stop_after_match=stop_after_match,
            batch_key=batch_key,
            skip_positions=skip_positions,
        )

    # Imagescan seam - see `_init_imagescan_store`.
    async def _scan_all_case_message_images(
        self,
        message: discord.Message,
        guild_settings: GuildSettings,
        case_id: str,
        sequence: int,
        capture_results: tuple[detection_runtime.CaptureResult, ...],
    ) -> None:
        return await imagescan._scan_all_case_message_images(
            self,
            message,
            guild_settings,
            case_id,
            sequence,
            capture_results=capture_results,
        )

    # Imagescan seam - see `_init_imagescan_store`.
    async def _scan_case_message_images(
        self,
        guild_id: int,
        attachments: tuple,
        guild_settings: GuildSettings,
        case_id: str,
        sequence: int,
        capture_results: tuple[detection_runtime.CaptureResult, ...],
        initial_scan_key: tuple[int, int] | None = None,
    ) -> None:
        return await imagescan._scan_case_message_images(
            self,
            guild_id,
            attachments,
            guild_settings,
            case_id=case_id,
            sequence=sequence,
            capture_results=capture_results,
            initial_scan_key=initial_scan_key,
        )

    # Review publication seam: `views.py`, the detection operation handlers and
    # the detection tests reach these through `self`, so the cog keeps a one-line
    # delegation while the implementation lives in `review_publication.py`.
    # `detection.py` has landed; it imports `review_publication` directly and
    # only these `self`-reached entry points still need the seam.
    _case_timeline_attachment_line = staticmethod(
        review_publication._case_timeline_attachment_line
    )
    _case_timeline_message_content = staticmethod(
        review_publication._case_timeline_message_content
    )

    async def _capture_case_attachments(
        self,
        message: discord.Message,
        case_id: str,
        sequence: int,
        *,
        started_event: asyncio.Event | None = None,
    ) -> tuple[detection_runtime.CaptureResult, ...]:
        return await review_publication._capture_case_attachments(
            self, message, case_id, sequence, started_event=started_event
        )

    async def _publish_detection_case(
        self,
        case_id: str,
        review_channel_id: int | None,
        *,
        message_sequence: int | None = None,
        skip_if_done: asyncio.Task | None = None,
    ) -> bool:
        return await review_publication._publish_detection_case(
            self,
            case_id,
            review_channel_id,
            message_sequence=message_sequence,
            skip_if_done=skip_if_done,
        )

    async def _publish_detection_case_serial(
        self,
        case_id: str,
        review_channel_id: int | None,
        *,
        message_sequence: int | None = None,
    ) -> None:
        return await review_publication._publish_detection_case_serial(
            self, case_id, review_channel_id, message_sequence=message_sequence
        )

    async def _dismiss_case_review_prompt(
        self, interaction: discord.Interaction
    ) -> None:
        return await review_publication._dismiss_case_review_prompt(self, interaction)

    async def _case_review_rerender(self, case_id: str) -> None:
        return await review_publication._case_review_rerender(self, case_id)

    async def _case_review_rerender_if_open(self, case_id: str) -> None:
        return await review_publication._case_review_rerender_if_open(self, case_id)

    def _schedule_case_review_followup(self, case_id: str) -> None:
        return review_publication._schedule_case_review_followup(self, case_id)

    async def _finish_case_review_if_ready(
        self,
        case_id: str,
        moderator_id: int | None,
        *,
        defer_final_operations: bool = False,
    ) -> bool:
        return await review_publication._finish_case_review_if_ready(
            self, case_id, moderator_id, defer_final_operations=defer_final_operations
        )

    async def _case_review_bulk_interaction(
        self,
        interaction: discord.Interaction,
        case_id: str,
        action: str,
        *,
        confirmed: bool = False,
        expected_keys: tuple[AttachmentKey, ...] = (),
        feedback_items: tuple[CaseFeedbackItem, ...] = (),
    ) -> bool:
        return await review_publication._case_review_bulk_interaction(
            self, interaction, case_id, action, confirmed=confirmed,
            expected_keys=expected_keys, feedback_items=feedback_items,
        )

    async def _case_review_message_bulk_interaction(
        self,
        interaction: discord.Interaction,
        case_id: str,
        message_sequence: int,
        action: str,
        *,
        confirmed: bool = False,
        expected_keys: tuple[AttachmentKey, ...] = (),
        feedback_items: tuple[CaseFeedbackItem, ...] = (),
    ) -> bool:
        return await review_publication._case_review_message_bulk_interaction(
            self,
            interaction,
            case_id,
            message_sequence,
            action,
            confirmed=confirmed,
            expected_keys=expected_keys,
            feedback_items=feedback_items,
        )

    async def _case_review_moderation_interaction(
        self,
        interaction: discord.Interaction,
        case_id: str,
        action: str,
    ) -> bool:
        return await review_publication._case_review_moderation_interaction(
            self, interaction, case_id, action
        )

    async def _case_review_attachment_interaction(
        self, interaction: discord.Interaction, key: AttachmentKey, action: str
    ) -> None:
        return await review_publication._case_review_attachment_interaction(
            self, interaction, key, action
        )

    async def _case_review_individual_prompt(
        self,
        interaction: discord.Interaction,
        case_id: str,
        *,
        message_sequence: int | None = None,
    ) -> None:
        return await review_publication._case_review_individual_prompt(
            self, interaction, case_id, message_sequence=message_sequence
        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if await intent_backlog.queue_if_unavailable(self, message):
            return
        admission_lock = None
        if (
            message.guild is not None
            and not message.author.bot
            and message.webhook_id is None
        ):
            admission_lock = detection._AdmissionLease(
                self._detection_admission_lock(message.guild.id, message.author.id)
            )
            await admission_lock.acquire()
        try:
            gif_detected = await gif_detector.on_message(self, message)
            detected = await detection.on_message(
                self, message, admission_lock=admission_lock
            )
        finally:
            if admission_lock is not None:
                admission_lock.release()
        if not gif_detected:
            gif_detected = await gif_detector.schedule_remote_media_fallback(self, message)
        if admission_lock is None or detected or gif_detected or intent_backlog.REPLAY_ADMITTED_AT.get() is not None:
            return
        trigger = self.bot.get_cog("MessageTriggers")
        if trigger is not None and trigger.has_rules(message.guild.id):
            traps = await self.config.guild(message.guild).get_raw(
                "honeypot_channels", default=[]
            )
            if message.channel.id not in traps:
                await trigger.respond(message)

    @tasks.loop(minutes=1)
    async def joinwatch_auto_role_loop(self) -> None:
        return await joinwatch.joinwatch_auto_role_loop(self)

    @joinwatch_auto_role_loop.before_loop
    async def before_joinwatch_auto_role(self) -> None:
        await self.bot.wait_until_red_ready()
        if self._joinwatch_restore_task is not None:
            await self._joinwatch_restore_task

    async def _restore_joinwatch(self) -> None:
        await self.bot.wait_until_red_ready()
        await self._joinwatch_verification.restore()
        for guild in self.bot.guilds:
            for record in await self._joinwatch_waves.restore(guild):
                if record.get("message_id"):
                    self.bot.add_view(joinwatch_commands.WaveControlView(self, record), message_id=record["message_id"])

    @tasks.loop(seconds=15)
    async def joinwatch_raid_notice_loop(self) -> None:
        try:
            await self._joinwatch_groups.publish_raid_notices()
        except Exception:
            log.exception("Could not read queued JoinWatch raid notices")

    @joinwatch_raid_notice_loop.before_loop
    async def before_joinwatch_raid_notice_loop(self) -> None:
        await self.bot.wait_until_red_ready()

    @tasks.loop(seconds=5)
    async def joinwatch_raid_loop(self) -> None:
        now = int(datetime.now(timezone.utc).timestamp())
        try:
            expired = await asyncio.to_thread(self._case_store.expired_raids, now)
        except Exception:
            log.exception("Could not check for expired JoinWatch raids")
            expired = set()
        for guild in self.bot.guilds:
            try:
                if guild.id in expired and not await self.bot.cog_disabled_in_guild(self, guild):
                    await self._joinwatch_groups.end_expired_raid(guild, now)
                await self._joinwatch_groups.drain_raid(guild)
            except Exception as error:
                await self._record_operational_failure(guild.id, "joinwatch_raid", str(error))

    @joinwatch_raid_loop.before_loop
    async def before_joinwatch_raid_loop(self) -> None:
        await self.bot.wait_until_red_ready()

    @tasks.loop(seconds=5)
    async def joinwatch_wave_loop(self) -> None:
        for guild in self.bot.guilds:
            try:
                record = await self._joinwatch_waves.tick(guild)
                if record is not None:
                    await joinwatch_commands.update_wave_message(self, guild, record)
                now = datetime.now(timezone.utc)
                last_prune = self._joinwatch_last_prune.get(guild.id)
                if last_prune is None or (now - last_prune).total_seconds() >= JOINWATCH_PRUNE_INTERVAL_SECONDS:
                    await self._joinwatch_groups.prune(guild)
                    await self._joinwatch_waves.prune(guild)
                    self._joinwatch_last_prune[guild.id] = now
            except Exception as error:
                await self._support.report_operational_error(guild_id=guild.id, source="Honeypot", action="JoinWatch wave processing", error=error)

    @joinwatch_wave_loop.before_loop
    async def before_joinwatch_wave_loop(self) -> None:
        await self.bot.wait_until_red_ready()
        if self._joinwatch_restore_task is not None:
            await self._joinwatch_restore_task

    # ─── New account join alert ────────────────────────────────────────

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member) -> None:
        return await joinwatch.on_member_join(self, member)

    # ─── Baited role trap ─────────────────────────────────────────────

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        return await joinwatch.on_member_update(self, before, after)

    # ─── Commands ─────────────────────────────────────────────────────────

    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @commands.group(invoke_without_command=True)
    @message_doc("honeypot.help.honeypot")
    async def honeypot(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(
            ctx,
            detection.config_all,
        )

    @honeypot.group(name="evidence", invoke_without_command=True)
    @message_doc("honeypot.help.manual_evidence_settings")
    async def manual_evidence_settings(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx)

    @manual_evidence_settings.command(name="channel", usage="[channel|clear]")
    @message_doc("honeypot.help.manual_evidence_channel")
    async def manual_evidence_channel(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | str | None = None,
    ) -> None:
        return await channel_routing.configure_single(
            self, ctx, "manual_evidence", target
        )

    @manual_evidence_settings.command(name="status")
    @message_doc("honeypot.help.manual_evidence_status")
    async def manual_evidence_status(self, ctx: commands.Context) -> None:
        return await manual_punishment.show_status(self, ctx)

    @honeypot.group(name="debug", invoke_without_command=True)
    @message_doc("honeypot.help.debug")
    async def debug(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx)

    @debug.group(name="imagescan", invoke_without_command=True)
    @message_doc("honeypot.help.debug_imagescan")
    async def debug_imagescan(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx)

    @debug_imagescan.command(name="cleanup_events")
    @message_doc("honeypot.help.imagescan_cleanup_events")
    async def imagescan_cleanup_events(self, ctx: commands.Context, confirm: str = None) -> None:
        should_delete = (confirm or "").lower() == "confirm"
        if confirm is not None and not should_delete:
            await send_reply(ctx, discord_text("honeypot.use_confirm_to_delete_event_files_or"))
            return
        plan = await asyncio.to_thread(
            plan_imagescan_event_cache_cleanup,
            self._imagescan_files_path,
            ctx.guild.id,
            delete=should_delete,
        )
        size_mb = plan["bytes"] / 1024 / 1024
        if should_delete:
            await send_reply(ctx,
                discord_text("honeypot.image_scan_event_cleanup_finished_deleted_event",
                    deleted=plan["deleted_event_dirs"],
                    event_dirs=plan["event_dirs"],
                    files=plan["files"],
                    size=size_mb,
                )
            )
        else:
            await send_reply(ctx,
                discord_text("honeypot.image_scan_event_cleanup_dry_run_event",
                    event_dirs=plan["event_dirs"],
                    files=plan["files"],
                    size=size_mb,
                )
            )

    # ─── honeypot sub-group ───────────────────────────────────────────

    @honeypot.group(name="honeypot", invoke_without_command=True)
    @message_doc("honeypot.help.honeypot_settings")
    async def honeypot_settings(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx, detection.config_honeypot)

    @honeypot_settings.command(name="toggle")
    @message_doc("honeypot.help.honeypot_toggle")
    async def honeypot_toggle(self, ctx: commands.Context, value: bool = None) -> None:
        return await detection.honeypot_toggle(self, ctx, value)

    @honeypot_settings.command()
    @message_doc("honeypot.help.action")
    async def action(self, ctx: commands.Context, value: str = None) -> None:
        return await detection.action(self, ctx, value)

    @honeypot_settings.command(name="fallback_action")
    @message_doc("honeypot.help.fallback_action")
    async def fallback_action(self, ctx: commands.Context, value: str = None) -> None:
        return await detection.fallback_action(self, ctx, value)

    @honeypot_settings.command(name="dry_run")
    @message_doc("honeypot.help.dry_run")
    async def dry_run(self, ctx: commands.Context, value: bool = None) -> None:
        return await detection.dry_run(self, ctx, value)

    @honeypot_settings.command(name="whitelist_mode")
    @message_doc("honeypot.help.whitelist_mode")
    async def whitelist_mode(self, ctx: commands.Context, value: str = None) -> None:
        return await detection.whitelist_mode(self, ctx, value)

    @honeypot_settings.command(name="automated_kick_fail_warn")
    @message_doc("honeypot.help.automated_kick_fail_warn")
    async def automated_kick_fail_warn(self, ctx: commands.Context, value: bool = None) -> None:
        return await detection.automated_kick_fail_warn(self, ctx, value)

    # ─── GIF detector sub-group ────────────────────────────────────────

    @honeypot.group(name="gifdetector", invoke_without_command=True)
    @commands.has_permissions(manage_messages=True)
    @message_doc("honeypot.help.gif_detector")
    async def gif_detector(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(
            ctx,
            gif_detector.config_gif_detector,
        )

    @gif_detector.command(name="toggle", usage="<true|false>")
    @message_doc("honeypot.help.gif_detector_toggle")
    async def gif_detector_toggle(self, ctx: commands.Context, value: bool) -> None:
        return await gif_detector.gif_detector_toggle(self, ctx, value)

    @gif_detector.command(name="animation", usage="<true|false>")
    @message_doc("honeypot.help.gif_detector_animation")
    async def gif_detector_animation(self, ctx: commands.Context, value: bool) -> None:
        return await gif_detector.gif_detector_animation(self, ctx, value)

    @gif_detector.command(name="retention", usage="[0-60]")
    @message_doc("honeypot.help.gif_detector_retention")
    async def gif_detector_retention(
        self, ctx: commands.Context, seconds: int = None
    ) -> None:
        return await gif_detector.gif_detector_retention(self, ctx, seconds)

    @gif_detector.command(name="threshold", usage="[2-20]")
    @message_doc("honeypot.help.gif_detector_threshold")
    async def gif_detector_threshold(
        self, ctx: commands.Context, value: int = None
    ) -> None:
        return await gif_detector.gif_detector_threshold(self, ctx, value)

    @gif_detector.command(name="window", usage="[5-3600]")
    @message_doc("honeypot.help.gif_detector_window")
    async def gif_detector_window(
        self, ctx: commands.Context, seconds: int = None
    ) -> None:
        return await gif_detector.gif_detector_window(self, ctx, seconds)

    @gif_detector.command(name="muteduration", usage="[60-604800]")
    @message_doc("honeypot.help.gif_detector_mute_duration")
    async def gif_detector_mute_duration(
        self, ctx: commands.Context, seconds: int = None
    ) -> None:
        return await gif_detector.gif_detector_mute_duration(self, ctx, seconds)

    @gif_detector.group(name="channel", invoke_without_command=True)
    @message_doc("honeypot.help.gif_detector_channel")
    async def gif_detector_channel(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx, gif_detector.config_gif_detector)

    @gif_detector_channel.command(name="add")
    @message_doc("honeypot.help.gif_detector_channel_add")
    async def gif_detector_channel_add(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | discord.Thread = None,
    ) -> None:
        return await channel_routing.add_multiple(
            self, ctx, "gif_detector_scope", channel
        )

    @gif_detector_channel.command(name="remove")
    @message_doc("honeypot.help.gif_detector_channel_remove")
    async def gif_detector_channel_remove(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | discord.Thread = None,
    ) -> None:
        return await channel_routing.remove_multiple(
            self, ctx, "gif_detector_scope", channel
        )

    @gif_detector_channel.command(name="list")
    @message_doc("honeypot.help.gif_detector_channel_list")
    async def gif_detector_channel_list(self, ctx: commands.Context) -> None:
        return await channel_routing.list_multiple(self, ctx, "gif_detector_scope")

    @gif_detector.group(name="debug", invoke_without_command=True)
    @message_doc("honeypot.help.gif_detector_debug")
    async def gif_detector_debug(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx, gif_detector.config_gif_detector)

    @gif_detector_debug.command(name="toggle", usage="<true|false>")
    @message_doc("honeypot.help.gif_detector_debug_toggle")
    async def gif_detector_debug_toggle(
        self, ctx: commands.Context, value: bool
    ) -> None:
        return await gif_detector.gif_detector_debug_toggle(self, ctx, value)

    @gif_detector_debug.command(name="channel", usage="[channel|clear]")
    @message_doc("honeypot.help.gif_detector_debug_channel")
    async def gif_detector_debug_channel(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | discord.Thread | str | None = None,
    ) -> None:
        return await channel_routing.configure_single(self, ctx, "gif_debug", target)

    @gif_detector.group(name="message", invoke_without_command=True, usage="[text]")
    @message_doc("honeypot.help.gif_detector_message")
    async def gif_detector_message(
        self,
        ctx: commands.Context,
        *,
        text: str | None = None,
    ) -> None:
        if text is None:
            return await gif_detector.gif_detector_message_show(self, ctx)
        return await gif_detector.gif_detector_message_set(self, ctx, text=text)

    @gif_detector_message.command(name="set", hidden=True)
    @message_doc("honeypot.help.gif_detector_message_set")
    async def gif_detector_message_set(
        self, ctx: commands.Context, *, text: str
    ) -> None:
        return await gif_detector.gif_detector_message_set(self, ctx, text=text)

    @gif_detector_message.command(name="reset")
    @message_doc("honeypot.help.gif_detector_message_reset")
    async def gif_detector_message_reset(self, ctx: commands.Context) -> None:
        return await gif_detector.gif_detector_message_reset(self, ctx)

    # ─── channel sub-group ────────────────────────────────────────────

    @honeypot.group(name="channels", invoke_without_command=True)
    @message_doc("honeypot.help.channels")
    async def channels(self, ctx: commands.Context) -> None:
        return await channel_routing.send_overview(self, ctx)

    @channels.group(name="honeypot", invoke_without_command=True)
    @message_doc("honeypot.help.channels_honeypot")
    async def channels_honeypot(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx)

    @commands.bot_has_guild_permissions(manage_channels=True)
    @channels_honeypot.command()
    @message_doc("honeypot.help.create")
    async def create(self, ctx: commands.Context) -> None:
        return await detection.create(self, ctx)

    @channels_honeypot.command(name="add", usage="<channel>")
    @message_doc("honeypot.help.channel_add")
    async def channel_add(self, ctx: commands.Context, target: discord.TextChannel | discord.Thread) -> None:
        return await channel_routing.add_multiple(self, ctx, "honeypot_scope", target)

    @channels_honeypot.command(name="remove", usage="<channel>")
    @message_doc("honeypot.help.channel_remove")
    async def channel_remove(self, ctx: commands.Context, target: discord.TextChannel | discord.Thread) -> None:
        return await channel_routing.remove_multiple(self, ctx, "honeypot_scope", target)

    @channels_honeypot.command(name="list")
    @message_doc("honeypot.help.channel_list")
    async def channel_list(self, ctx: commands.Context) -> None:
        return await channel_routing.list_multiple(self, ctx, "honeypot_scope")

    @channels.group(name="gif-detector", invoke_without_command=True)
    @message_doc("honeypot.help.channels_gif_detector")
    async def channels_gif_detector(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx)

    @channels_gif_detector.command(name="add", usage="[channel]")
    @message_doc("honeypot.help.channels_gif_detector_add")
    async def channels_gif_detector_add(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | discord.Thread = None,
    ) -> None:
        return await channel_routing.add_multiple(
            self, ctx, "gif_detector_scope", target
        )

    @channels_gif_detector.command(name="remove", usage="[channel]")
    @message_doc("honeypot.help.channels_gif_detector_remove")
    async def channels_gif_detector_remove(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | discord.Thread = None,
    ) -> None:
        return await channel_routing.remove_multiple(
            self, ctx, "gif_detector_scope", target
        )

    @channels_gif_detector.command(name="list")
    @message_doc("honeypot.help.channels_gif_detector_list")
    async def channels_gif_detector_list(self, ctx: commands.Context) -> None:
        return await channel_routing.list_multiple(self, ctx, "gif_detector_scope")

    @channels.command(name="review", usage="[channel|clear]")
    @message_doc("honeypot.help.channels_review")
    async def channels_review(
        self, ctx: commands.Context, target: discord.TextChannel | str | None = None
    ) -> None:
        return await channel_routing.configure_single(self, ctx, "review", target)

    @channels.command(name="daily-stats", usage="[channel|clear]")
    @message_doc("honeypot.help.channels_daily_stats")
    async def channels_daily_stats(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | discord.Thread | str | None = None,
    ) -> None:
        return await channel_routing.configure_single(self, ctx, "daily_stats", target)

    @channels.command(name="manual-evidence", usage="[channel|clear]")
    @message_doc("honeypot.help.channels_manual_evidence")
    async def channels_manual_evidence(
        self, ctx: commands.Context, target: discord.TextChannel | str | None = None
    ) -> None:
        return await channel_routing.configure_single(
            self, ctx, "manual_evidence", target
        )

    @channels.command(name="joinwatch", usage="[channel|clear]")
    @message_doc("honeypot.help.channels_joinwatch")
    async def channels_joinwatch(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | discord.Thread | str | None = None,
    ) -> None:
        return await channel_routing.configure_single(self, ctx, "joinwatch", target)

    @channels.command(name="bait-role", usage="[channel|clear]")
    @message_doc("honeypot.help.channels_bait_role")
    async def channels_bait_role(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | discord.Thread | str | None = None,
    ) -> None:
        return await channel_routing.configure_single(self, ctx, "bait_role", target)

    @channels.command(name="captcha", usage="[channel|clear]")
    @message_doc("honeypot.help.channels_captcha")
    async def channels_captcha(self, ctx: commands.Context, target: discord.TextChannel | str | None = None) -> None:
        return await channel_routing.configure_single(self, ctx, "captcha", target)

    @channels.command(name="captcha-log", usage="[channel|clear]")
    @message_doc("honeypot.help.channels_captcha_log")
    async def channels_captcha_log(self, ctx: commands.Context, target: discord.TextChannel | discord.Thread | str | None = None) -> None:
        return await channel_routing.configure_single(self, ctx, "captcha_log", target)

    @channels.command(name="gif-debug", usage="[channel|clear]")
    @message_doc("honeypot.help.channels_gif_debug")
    async def channels_gif_debug(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | discord.Thread | str | None = None,
    ) -> None:
        return await channel_routing.configure_single(self, ctx, "gif_debug", target)

    # ─── punishment sub-group ─────────────────────────────────────────

    @honeypot.group(invoke_without_command=True)
    @message_doc("honeypot.help.punishment")
    async def punishment(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx, detection.config_punishment)

    @punishment.command(name="mute_role", usage="[role|clear]")
    @message_doc("honeypot.help.punishment_mute_role")
    async def punishment_mute_role(
        self, ctx: commands.Context, role: discord.Role | str | None = None
    ) -> None:
        return await detection.punishment_mute_role(self, ctx, role)

    @punishment.group(name="role-nt", invoke_without_command=True)
    @message_doc("honeypot.help.punishment_role_nt")
    async def punishment_role_nt(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx, manual_punishment.role_nt_list)

    @punishment_role_nt.command(name="add")
    @message_doc("honeypot.help.punishment_role_nt_add")
    async def punishment_role_nt_add(
        self,
        ctx: commands.Context,
        role: discord.Role,
        channels: commands.Greedy[discord.TextChannel | discord.ForumChannel],
    ) -> None:
        return await manual_punishment.role_nt_add(self, ctx, role, channels)

    @punishment_role_nt.command(name="remove-channel")
    @message_doc("honeypot.help.punishment_role_nt_remove_channel")
    async def punishment_role_nt_remove_channel(
        self,
        ctx: commands.Context,
        role: discord.Role,
        channels: commands.Greedy[discord.TextChannel | discord.ForumChannel],
    ) -> None:
        return await manual_punishment.role_nt_remove_channels(
            self, ctx, role, channels
        )

    @punishment_role_nt.command(name="notification")
    @message_doc("honeypot.help.punishment_role_nt_notification")
    async def punishment_role_nt_notification(
        self,
        ctx: commands.Context,
        role: discord.Role,
        channel: discord.TextChannel = None,
    ) -> None:
        return await manual_punishment.role_nt_notification(
            self, ctx, role, channel
        )

    @punishment_role_nt.command(name="notification-clear")
    @message_doc("honeypot.help.punishment_role_nt_notification_clear")
    async def punishment_role_nt_notification_clear(
        self,
        ctx: commands.Context,
        role: discord.Role,
    ) -> None:
        return await manual_punishment.role_nt_notification_clear(
            self, ctx, role
        )

    @punishment_role_nt.command(name="remove")
    @message_doc("honeypot.help.punishment_role_nt_remove")
    async def punishment_role_nt_remove(
        self,
        ctx: commands.Context,
        role: discord.Role,
    ) -> None:
        return await manual_punishment.role_nt_remove(self, ctx, role)

    @punishment_role_nt.command(name="list")
    @message_doc("honeypot.help.punishment_role_nt_list")
    async def punishment_role_nt_list(self, ctx: commands.Context) -> None:
        return await manual_punishment.role_nt_list(self, ctx)

    # ─── purge sub-group ───────────────────────────────────────────────

    @honeypot.group(name="purge", invoke_without_command=True)
    @message_doc("honeypot.help.purge")
    async def purge(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx, detection.config_purge)

    @purge.command(name="backward")
    @message_doc("honeypot.help.purge_backward")
    async def purge_backward(self, ctx: commands.Context, seconds: int = None) -> None:
        return await detection.purge_backward(self, ctx, seconds)

    @purge.command(name="forward")
    @message_doc("honeypot.help.purge_forward")
    async def purge_forward(self, ctx: commands.Context, seconds: int = None) -> None:
        return await detection.purge_forward(self, ctx, seconds)

    # ─── spam sub-group ────────────────────────────────────────────────

    @honeypot.group(invoke_without_command=True)
    @message_doc("honeypot.help.spam")
    async def spam(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx, detection.config_spam)

    @spam.command(name="toggle")
    @message_doc("honeypot.help.spam_toggle")
    async def spam_toggle(self, ctx: commands.Context, value: bool = None) -> None:
        return await detection.spam_toggle(self, ctx, value)

    @spam.command(name="action")
    @message_doc("honeypot.help.spam_action")
    async def spam_action(self, ctx: commands.Context, value: str = None) -> None:
        return await detection.spam_action(self, ctx, value)

    @spam.command(name="window")
    @message_doc("honeypot.help.spam_window")
    async def spam_window(self, ctx: commands.Context, seconds: int = None) -> None:
        return await detection.spam_window(self, ctx, seconds)

    @spam.command(name="channels")
    @message_doc("honeypot.help.spam_channels")
    async def spam_channels(self, ctx: commands.Context, count: int = None) -> None:
        return await detection.spam_channels(self, ctx, count)

    # ─── imagescan sub-group ───────────────────────────────────────────

    @honeypot.group(name="imagescan", invoke_without_command=True)
    @message_doc("honeypot.help.imagescan")
    async def imagescan(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx, imagescan.config_imagescan)

    @imagescan.command(name="add")
    @message_doc("honeypot.help.imagescan_add")
    async def imagescan_add(self, ctx: commands.Context) -> None:
        return await imagescan.imagescan_add(self, ctx)

    @imagescan.command(name="dropfile")
    @message_doc("honeypot.help.imagescan_dropfile")
    async def imagescan_dropfile(self, ctx: commands.Context, identifier: str) -> None:
        return await imagescan.imagescan_dropfile(self, ctx, identifier)

    @imagescan.command(name="remove")
    @message_doc("honeypot.help.imagescan_remove")
    async def imagescan_remove(self, ctx: commands.Context, identifier: str) -> None:
        return await imagescan.imagescan_remove(self, ctx, identifier)

    @imagescan.group(name="detector", invoke_without_command=True)
    @message_doc("honeypot.help.imagescan_detector")
    async def imagescan_detector(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx, imagescan.config_imagescan)

    @imagescan_detector.command(name="toggle")
    @message_doc("honeypot.help.imagescan_detector_toggle")
    async def imagescan_detector_toggle(self, ctx: commands.Context, value: bool = None) -> None:
        return await imagescan.imagescan_detector_toggle(self, ctx, value)

    @imagescan_detector.command(name="action")
    @message_doc("honeypot.help.imagescan_detector_action")
    async def imagescan_detector_action(self, ctx: commands.Context, value: str = None) -> None:
        return await imagescan.imagescan_detector_action(self, ctx, value)

    @imagescan_detector.command(name="threshold")
    @message_doc("honeypot.help.imagescan_detector_threshold")
    async def imagescan_detector_threshold(self, ctx: commands.Context, value: int = None) -> None:
        return await imagescan.imagescan_detector_threshold(self, ctx, value)

    @imagescan.command(name="rebuild")
    @message_doc("honeypot.help.imagescan_model_rebuild")
    async def imagescan_model_rebuild(self, ctx: commands.Context) -> None:
        return await imagescan.imagescan_model_rebuild(self, ctx)

    @imagescan.command(name="status")
    @message_doc("honeypot.help.imagescan_status")
    async def imagescan_status(self, ctx: commands.Context) -> None:
        return await imagescan.imagescan_status(self, ctx)

    @debug_imagescan.command(name="dump")
    @message_doc("honeypot.help.imagescan_dump")
    async def imagescan_dump(self, ctx: commands.Context) -> None:
        return await imagescan.imagescan_dump(self, ctx)

    @debug_imagescan.command(name="importtpzip")
    @message_doc("honeypot.help.imagescan_import_tp_zip")
    async def imagescan_import_tp_zip(self, ctx: commands.Context) -> None:
        return await imagescan.imagescan_import_tp_zip(self, ctx)

    # ─── review sub-group ─────────────────────────────────────────────

    @honeypot.group(invoke_without_command=True)
    @message_doc("honeypot.help.review")
    async def review(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx, detection.config_review)

    @review.command(name="toggle")
    @message_doc("honeypot.help.review_toggle")
    async def review_toggle(self, ctx: commands.Context, value: bool = None) -> None:
        return await detection.review_toggle(self, ctx, value)

    @review.command(name="channel", usage="[channel|clear]")
    @message_doc("honeypot.help.review_channel")
    async def review_channel(
        self, ctx: commands.Context, target: discord.TextChannel | str | None = None
    ) -> None:
        return await channel_routing.configure_single(self, ctx, "review", target)

    @review.command(name="kick_fail_warn")
    @message_doc("honeypot.help.review_kick_fail_warn")
    async def review_kick_fail_warn(self, ctx: commands.Context, value: str = None) -> None:
        return await detection.review_kick_fail_warn(self, ctx, value)

    # ─── roles sub-group (was whitelistedroles) ───────────────────────

    @honeypot_settings.group(invoke_without_command=True)
    @message_doc("honeypot.help.roles")
    async def roles(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx, detection.config_roles)

    @roles.command(name="add")
    @message_doc("honeypot.help.roles_add")
    async def roles_add(self, ctx: commands.Context, role: discord.Role) -> None:
        return await detection.roles_add(self, ctx, role)

    @roles.command(name="remove")
    @message_doc("honeypot.help.roles_remove")
    async def roles_remove(self, ctx: commands.Context, role: discord.Role) -> None:
        return await detection.roles_remove(self, ctx, role)

    @roles.command(name="list")
    @message_doc("honeypot.help.roles_list")
    async def roles_list(self, ctx: commands.Context) -> None:
        return await detection.roles_list(self, ctx)

    # ─── keywords sub-group (was scamkeywords) ────────────────────────

    @honeypot_settings.group(invoke_without_command=True)
    @message_doc("honeypot.help.keywords")
    async def keywords(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx, detection.config_keywords)

    @keywords.command(name="add")
    @message_doc("honeypot.help.keywords_add")
    async def keywords_add(self, ctx: commands.Context, *, keyword: str) -> None:
        return await detection.keywords_add(self, ctx, keyword=keyword)

    @keywords.command(name="remove")
    @message_doc("honeypot.help.keywords_remove")
    async def keywords_remove(self, ctx: commands.Context, *, keyword: str) -> None:
        return await detection.keywords_remove(self, ctx, keyword=keyword)

    @keywords.command(name="list")
    @message_doc("honeypot.help.keywords_list")
    async def keywords_list(self, ctx: commands.Context) -> None:
        return await detection.keywords_list(self, ctx)

    @keywords.command(name="reset")
    @message_doc("honeypot.help.keywords_reset")
    async def keywords_reset(self, ctx: commands.Context) -> None:
        return await detection.keywords_reset(self, ctx)

    @keywords.group(name="attachments", invoke_without_command=True)
    @message_doc("honeypot.help.keyword_attachments")
    async def keyword_attachments(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx, detection.config_keywords)

    @keyword_attachments.command(name="add")
    @message_doc("honeypot.help.keyword_attachments_add")
    async def keyword_attachments_add(self, ctx: commands.Context, *, pattern: str) -> None:
        return await detection.keyword_attachments_add(self, ctx, pattern=pattern)

    @keyword_attachments.command(name="remove")
    @message_doc("honeypot.help.keyword_attachments_remove")
    async def keyword_attachments_remove(self, ctx: commands.Context, *, pattern: str) -> None:
        return await detection.keyword_attachments_remove(self, ctx, pattern=pattern)

    @keyword_attachments.command(name="list")
    @message_doc("honeypot.help.keyword_attachments_list")
    async def keyword_attachments_list(self, ctx: commands.Context) -> None:
        return await detection.keyword_attachments_list(self, ctx)

    @keyword_attachments.command(name="reset")
    @message_doc("honeypot.help.keyword_attachments_reset")
    async def keyword_attachments_reset(self, ctx: commands.Context) -> None:
        return await detection.keyword_attachments_reset(self, ctx)

    # ─── joinwatch sub-group ──────────────────────────────────────────

    @commands.command(name="captcha", usage="<user ID or mention> [more users...]", ignore_extra=False)
    @commands.guild_only()
    @commands.has_permissions(manage_messages=True)
    @message_doc("honeypot.help.captcha_member")
    async def captcha_member(self, ctx: commands.Context, member: commands.RawUserIdConverter, *others: commands.RawUserIdConverter) -> None:
        return await captcha_commands.require(self, ctx, member, *others)

    @honeypot.group(name="captcha", invoke_without_command=True)
    @message_doc("honeypot.help.captcha")
    async def captcha(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx, captcha_commands.config_captcha)

    @captcha.command(name="channel", usage="[channel|clear]")
    @message_doc("honeypot.help.captcha_channel")
    async def captcha_channel(self, ctx: commands.Context, target: discord.TextChannel | str | None = None) -> None:
        return await channel_routing.configure_single(self, ctx, "captcha", target)

    @captcha.command(name="logchannel", usage="[channel|clear]")
    @message_doc("honeypot.help.captcha_logchannel")
    async def captcha_logchannel(self, ctx: commands.Context, target: discord.TextChannel | discord.Thread | str | None = None) -> None:
        return await channel_routing.configure_single(self, ctx, "captcha_log", target)

    @captcha.command(name="panel")
    @message_doc("honeypot.help.captcha_panel")
    async def captcha_panel(self, ctx: commands.Context) -> None:
        return await captcha_commands.panel(self, ctx)

    @captcha.command(name="test", usage="<member>")
    @message_doc("honeypot.help.captcha_test")
    async def captcha_test(self, ctx: commands.Context, member: discord.Member) -> None:
        return await captcha_commands.test(self, ctx, member)

    @captcha.command(name="status", usage="<member>")
    @message_doc("honeypot.help.captcha_status")
    async def captcha_status(self, ctx: commands.Context, member: discord.Member) -> None:
        return await captcha_commands.status(self, ctx, member)

    @captcha.command(name="resolve", usage="<member> <reason>")
    @message_doc("honeypot.help.captcha_resolve")
    async def captcha_resolve(self, ctx: commands.Context, member: discord.Member, *, reason: str) -> None:
        return await captcha_commands.resolve(self, ctx, member, reason)

    @honeypot.group(invoke_without_command=True)
    @message_doc("honeypot.help.joinwatch")
    async def joinwatch(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx, joinwatch_commands.config_joinwatch)

    @joinwatch.command(name="toggle")
    @message_doc("honeypot.help.joinwatch_toggle")
    async def joinwatch_toggle(self, ctx: commands.Context, value: bool = None) -> None:
        return await joinwatch_commands.joinwatch_toggle(self, ctx, value)

    @joinwatch.command(name="captcha", usage="<true|false>")
    @message_doc("honeypot.help.joinwatch_captcha")
    async def joinwatch_captcha(self, ctx: commands.Context, value: bool) -> None:
        return await joinwatch_commands.captcha_toggle(self, ctx, value)

    @joinwatch.command(name="raid", usage="[true|false]")
    @message_doc("honeypot.help.joinwatch_raid")
    async def joinwatch_raid(self, ctx: commands.Context, enabled: bool | None = None) -> None:
        await joinwatch_commands.raid(self, ctx, enabled)

    @joinwatch.command(name="raidthreshold", usage="[accounts]")
    @message_doc("honeypot.help.joinwatch_raid_threshold")
    async def joinwatch_raid_threshold(self, ctx: commands.Context, accounts: int | None = None) -> None:
        await joinwatch_commands.raid_threshold(self, ctx, accounts)

    @joinwatch.command(name="raidwindow", usage="[minutes]")
    @message_doc("honeypot.help.joinwatch_raid_window")
    async def joinwatch_raid_window(self, ctx: commands.Context, minutes: int | None = None) -> None:
        await joinwatch_commands.raid_window(self, ctx, minutes)

    @joinwatch.group(name="groups", invoke_without_command=True)
    @message_doc("honeypot.help.joinwatch_groups")
    async def joinwatch_groups(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx, joinwatch_commands.config_groups)

    @joinwatch_groups.command(name="toggle", usage="<true|false>")
    @message_doc("honeypot.help.joinwatch_groups_toggle")
    async def joinwatch_groups_toggle(self, ctx: commands.Context, value: bool) -> None:
        return await joinwatch_commands.groups_toggle(self, ctx, value)

    @joinwatch_groups.command(name="criteria", usage="<minimum_accounts> <join_window_minutes> <creation_distance_hours>")
    @message_doc("honeypot.help.joinwatch_groups_criteria")
    async def joinwatch_groups_criteria(self, ctx: commands.Context, minimum_accounts: int, join_window_minutes: int, creation_distance_hours: int) -> None:
        return await joinwatch_commands.groups_criteria(self, ctx, minimum_accounts, join_window_minutes, creation_distance_hours)

    @joinwatch.group(name="history", invoke_without_command=True)
    @message_doc("honeypot.help.joinwatch_history")
    async def joinwatch_history(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx)

    @joinwatch_history.command(name="rebuild")
    @message_doc("honeypot.help.joinwatch_history_rebuild")
    async def joinwatch_history_rebuild(self, ctx: commands.Context) -> None:
        return await joinwatch_commands.history_rebuild(self, ctx)

    @joinwatch_history.command(name="import")
    @message_doc("honeypot.help.joinwatch_history_import")
    async def joinwatch_history_import(self, ctx: commands.Context) -> None:
        return await joinwatch_commands.history_import(self, ctx)

    @joinwatch.command(name="wave", usage="<minimum_accounts> <join_window_minutes> <creation_distance_hours>")
    @message_doc("honeypot.help.joinwatch_wave")
    async def joinwatch_wave(self, ctx: commands.Context, minimum_accounts: int, join_window_minutes: int, creation_distance_hours: int) -> None:
        return await joinwatch_commands.wave(self, ctx, minimum_accounts, join_window_minutes, creation_distance_hours)

    @joinwatch.command(usage="[channel|clear]")
    @message_doc("honeypot.help.channel")
    async def channel(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | discord.Thread | str | None = None,
    ) -> None:
        return await channel_routing.configure_single(self, ctx, "joinwatch", target)

    @joinwatch.group(name="alert", invoke_without_command=True)
    @message_doc("honeypot.help.joinwatch_alert")
    async def joinwatch_alert(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx, joinwatch_commands.config_joinwatch)

    @joinwatch_alert.command(name="toggle")
    @message_doc("honeypot.help.joinwatch_alert_toggle")
    async def joinwatch_alert_toggle(self, ctx: commands.Context, value: bool = None) -> None:
        return await joinwatch_commands.joinwatch_alert_toggle(self, ctx, value)

    @joinwatch.command(name="max_age")
    @message_doc("honeypot.help.max_age")
    async def max_age(self, ctx: commands.Context, hours: int = None) -> None:
        return await joinwatch_commands.max_age(self, ctx, hours)

    @joinwatch.group(name="autorole", invoke_without_command=True)
    @message_doc("honeypot.help.joinwatch_autorole")
    async def joinwatch_autorole(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx, joinwatch_commands.config_joinwatch)

    @joinwatch_autorole.command(name="toggle")
    @message_doc("honeypot.help.joinwatch_autorole_toggle")
    async def joinwatch_autorole_toggle(self, ctx: commands.Context, value: bool = None) -> None:
        return await joinwatch_commands.joinwatch_autorole_toggle(self, ctx, value)

    @joinwatch_autorole.command(name="role", usage="[role|clear]")
    @message_doc("honeypot.help.joinwatch_autorole_role")
    async def joinwatch_autorole_role(
        self, ctx: commands.Context, role: discord.Role | str | None = None
    ) -> None:
        return await joinwatch_commands.joinwatch_autorole_role(self, ctx, role)

    @joinwatch_autorole.command(name="timer")
    @message_doc("honeypot.help.joinwatch_autorole_timer")
    async def joinwatch_autorole_timer(self, ctx: commands.Context, minutes: int = None) -> None:
        return await joinwatch_commands.joinwatch_autorole_timer(self, ctx, minutes)

    @joinwatch_autorole.command(name="action")
    @message_doc("honeypot.help.joinwatch_autorole_action")
    async def joinwatch_autorole_action(self, ctx: commands.Context, value: str = None) -> None:
        return await joinwatch_commands.joinwatch_autorole_action(self, ctx, value)

    @joinwatch.command(name="bantimers")
    @message_doc("honeypot.help.joinwatch_bantimers")
    async def joinwatch_bantimers(self, ctx: commands.Context) -> None:
        return await joinwatch_commands.joinwatch_bantimers(self, ctx)

    @joinwatch_autorole.group(name="randomize", invoke_without_command=True)
    @message_doc("honeypot.help.joinwatch_autorole_randomize")
    async def joinwatch_autorole_randomize(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx, joinwatch_commands.config_joinwatch)

    @joinwatch_autorole_randomize.command(name="toggle")
    @message_doc("honeypot.help.joinwatch_autorole_randomize_toggle")
    async def joinwatch_autorole_randomize_toggle(
        self, ctx: commands.Context, value: bool = None
    ) -> None:
        return await joinwatch_commands.joinwatch_autorole_randomize_toggle(self, ctx, value)

    @joinwatch_autorole_randomize.command(name="min_time")
    @message_doc("honeypot.help.joinwatch_autorole_randomize_min_time")
    async def joinwatch_autorole_randomize_min_time(
        self, ctx: commands.Context, minutes: int = None
    ) -> None:
        return await joinwatch_commands.joinwatch_autorole_randomize_min_time(
            self, ctx, minutes
        )

    @joinwatch_autorole_randomize.command(name="max_time")
    @message_doc("honeypot.help.joinwatch_autorole_randomize_max_time")
    async def joinwatch_autorole_randomize_max_time(
        self, ctx: commands.Context, minutes: int = None
    ) -> None:
        return await joinwatch_commands.joinwatch_autorole_randomize_max_time(
            self, ctx, minutes
        )

    # ─── bait role sub-group ──────────────────────────────────────────

    @honeypot.group(name="bait_role", invoke_without_command=True)
    @message_doc("honeypot.help.bait_role")
    async def bait_role(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx, detection.config_bait)

    @bait_role.command(name="toggle")
    @message_doc("honeypot.help.bait_toggle")
    async def bait_toggle(self, ctx: commands.Context, value: bool = None) -> None:
        return await detection.bait_toggle(self, ctx, value)

    @bait_role.command(usage="[role|clear]")
    @message_doc("honeypot.help.role")
    async def role(self, ctx: commands.Context, role: discord.Role | str | None = None) -> None:
        return await detection.role(self, ctx, role)

    @bait_role.command(name="action")
    @message_doc("honeypot.help.bait_action")
    async def bait_action(self, ctx: commands.Context, value: str = None) -> None:
        return await detection.bait_action(self, ctx, value)

    @bait_role.command(name="channel", usage="[channel|clear]")
    @message_doc("honeypot.help.bait_role_channel")
    async def bait_role_channel(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | discord.Thread | str | None = None,
    ) -> None:
        return await channel_routing.configure_single(self, ctx, "bait_role", target)

    # ─── config dump ───────────────────────────────────────────────────

    @honeypot.group(name="config", invoke_without_command=True)
    @message_doc("honeypot.help.config_dump")
    async def config_dump(self, ctx: commands.Context) -> None:
        return await diagnostics.config_dump(self, ctx, detection.config_all)

    @config_dump.command(name="honeypot")
    @message_doc("honeypot.help.config_honeypot")
    async def config_honeypot(self, ctx: commands.Context) -> None:
        return await detection.config_honeypot(self, ctx)

    @config_dump.command(name="channel")
    @message_doc("honeypot.help.config_channel")
    async def config_channel(self, ctx: commands.Context) -> None:
        return await detection.config_channel(self, ctx)

    @config_dump.command(name="punishment")
    @message_doc("honeypot.help.config_punishment")
    async def config_punishment(self, ctx: commands.Context) -> None:
        return await detection.config_punishment(self, ctx)

    @config_dump.command(name="purge")
    @message_doc("honeypot.help.config_purge")
    async def config_purge(self, ctx: commands.Context) -> None:
        return await detection.config_purge(self, ctx)

    @config_dump.command(name="imagescan")
    @message_doc("honeypot.help.config_imagescan")
    async def config_imagescan(self, ctx: commands.Context) -> None:
        return await imagescan.config_imagescan(self, ctx)

    @config_dump.command(name="spam")
    @message_doc("honeypot.help.config_spam")
    async def config_spam(self, ctx: commands.Context) -> None:
        return await detection.config_spam(self, ctx)

    @config_dump.command(name="review")
    @message_doc("honeypot.help.config_review")
    async def config_review(self, ctx: commands.Context) -> None:
        return await detection.config_review(self, ctx)

    @config_dump.command(name="roles")
    @message_doc("honeypot.help.config_roles")
    async def config_roles(self, ctx: commands.Context) -> None:
        return await detection.config_roles(self, ctx)

    @config_dump.command(name="keywords")
    @message_doc("honeypot.help.config_keywords")
    async def config_keywords(self, ctx: commands.Context) -> None:
        return await detection.config_keywords(self, ctx)

    @config_dump.command(name="joinwatch")
    @message_doc("honeypot.help.config_joinwatch")
    async def config_joinwatch(self, ctx: commands.Context) -> None:
        return await joinwatch_commands.config_joinwatch(self, ctx)

    @config_dump.command(name="bait_role")
    @message_doc("honeypot.help.config_bait")
    async def config_bait(self, ctx: commands.Context) -> None:
        return await detection.config_bait(self, ctx)

    @config_dump.command(name="stats")
    @message_doc("honeypot.help.config_stats")
    async def config_stats(self, ctx: commands.Context) -> None:
        return await detection.config_stats(self, ctx)

    @config_dump.command(name="all")
    @message_doc("honeypot.help.config_all")
    async def config_all(self, ctx: commands.Context) -> None:
        return await detection.config_all(self, ctx)

    # ─── stats ────────────────────────────────────────────────────────

    @honeypot.command(name="modstats")
    @message_doc("honeypot.help.honeypot_mod_stats")
    async def honeypot_mod_stats(self, ctx: commands.Context) -> None:
        return await diagnostics.honeypot_mod_stats(self, ctx)

    @honeypot.group(name="stats", invoke_without_command=True)
    @message_doc("honeypot.help.honeypot_stats_group")
    async def honeypot_stats_group(self, ctx: commands.Context) -> None:
        return await self._send_group_overview(ctx)

    @honeypot_stats_group.command(name="show")
    @message_doc("honeypot.help.honeypot_stats")
    async def honeypot_stats(self, ctx: commands.Context) -> None:
        return await diagnostics.honeypot_stats(self, ctx)

    @honeypot_stats_group.command(name="channel", usage="[channel|clear]")
    @message_doc("honeypot.help.honeypot_stats_channel")
    async def honeypot_stats_channel(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | discord.Thread | str | None = None,
    ) -> None:
        return await channel_routing.configure_single(self, ctx, "daily_stats", target)

    @honeypot_stats_group.command(name="preview")
    @commands.has_permissions(manage_messages=True)
    @message_doc("honeypot.help.honeypot_stats_preview")
    async def honeypot_stats_preview(self, ctx: commands.Context) -> None:
        await send_reply(ctx, embed=await daily_stats.build_preview_embed(self, ctx.guild), allowed_mentions=discord.AllowedMentions.none())

    @debug.command(name="resetstats")
    @commands.has_permissions(manage_messages=True)
    @message_doc("honeypot.help.honeypot_reset_stats")
    async def honeypot_reset_stats(self, ctx: commands.Context) -> None:
        return await diagnostics.honeypot_reset_stats(self, ctx)

    async def _doctor_channel_permission_checks(
        self,
        guild,
        me,
        honeypot_channels: typing.Sequence,
    ) -> tuple[DoctorResult, ...]:
        # Binds the two purge predicates through their owning module: importing
        # them into diagnostics would close an import cycle, and reading them
        # from the re-export below would give the pair two live bindings.
        return await diagnostics._doctor_channel_permission_checks(
            self,
            guild,
            me,
            honeypot_channels,
            missing_purge_permissions=detection.missing_purge_permissions,
            is_purgeable_message_channel=detection.is_purgeable_message_channel,
        )

    @honeypot.command(name="doctor")
    @message_doc("honeypot.help.honeypot_doctor")
    async def honeypot_doctor(self, ctx: commands.Context) -> None:
        return await diagnostics.honeypot_doctor(self, ctx)
