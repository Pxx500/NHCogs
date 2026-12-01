import asyncio
import logging
import time
import types
import typing
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import discord
from AAA3A_utils import Cog
from discord.ext import tasks
from redbot.core import Config, commands, modlog
from redbot.core.bot import Red
from redbot.core.data_manager import cog_data_path
from redbot.core.i18n import Translator, cog_i18n

from NHCogs.storage import close_sqlite_async, finish_thread, get_path_coordination

from .. import command_overview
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
from . import (
    research_dump as research_export,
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

_ = Translator("Honeypot", __file__)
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
HOT_SETTINGS_CACHE_TTL_SECONDS = 10.0
RESEARCH_DUMP_PROGRESS_INTERVAL_SECONDS = 30.0
JOINWATCH_PRUNE_INTERVAL_SECONDS = 24 * 60 * 60


DoctorResult = diagnostics.DoctorResult
DoctorCheck = diagnostics.DoctorCheck


@dataclass
class _ResearchDumpRun:
    task: asyncio.Task
    progress: research_export.DumpProgress
    cancellation_requested: bool = False

    def cancel(self) -> bool:
        if self.cancellation_requested or self.task.done():
            return False
        self.cancellation_requested = True
        self.task.cancel()
        return True


KICK_FAIL_WARNING_REASON = "Suspicious activity: target left before the kick could be applied"




joinwatch_channel_id = joinwatch.joinwatch_channel_id


plan_imagescan_event_cache_cleanup = imagescan.plan_imagescan_event_cache_cleanup
match_imagescan_sample_identifier = imagescan.match_imagescan_sample_identifier
is_imagescan_sample_path_safe = imagescan.is_imagescan_sample_path_safe
summarize_imagescan_sample_storage = imagescan.summarize_imagescan_sample_storage


case_evidence_root = review_publication.case_evidence_root


IMAGE_ATTACHMENT_EXTENSIONS = imagescan.IMAGE_ATTACHMENT_EXTENSIONS




class _InvalidatingAsyncContext:
    def __init__(
        self,
        wrapped: typing.Any,
        guild_id: int,
        invalidate: typing.Callable[[int], None],
    ) -> None:
        self._wrapped = wrapped
        self._guild_id = guild_id
        self._invalidate = invalidate

    def __await__(self):
        return self._wrapped.__await__()

    async def __aenter__(self):
        return await self._wrapped.__aenter__()

    async def __aexit__(self, exc_type, exc, tb):
        try:
            return await self._wrapped.__aexit__(exc_type, exc, tb)
        finally:
            self._invalidate(self._guild_id)


class _InvalidatingAllProxy:
    def __init__(
        self,
        raw_all: typing.Any,
        guild_id: int,
        invalidate: typing.Callable[[int], None],
    ) -> None:
        self._raw_all = raw_all
        self._guild_id = guild_id
        self._invalidate = invalidate

    def __call__(self, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        result = self._raw_all(*args, **kwargs)
        if hasattr(result, "__aenter__") and hasattr(result, "__aexit__"):
            return _InvalidatingAsyncContext(result, self._guild_id, self._invalidate)
        return result

    def __getattr__(self, name: str) -> typing.Any:
        return getattr(self._raw_all, name)


class _InvalidatingGroupProxy:
    _WRITE_METHODS = frozenset({"set", "set_raw", "clear", "clear_raw"})
    _DIRECT_READ_METHODS = frozenset({"get_raw", "register_guild", "stats"})

    def __init__(
        self,
        raw: typing.Any,
        guild_id: int,
        invalidate: typing.Callable[[int], None],
    ) -> None:
        self._raw = raw
        self._guild_id = guild_id
        self._invalidate = invalidate

    def __call__(self, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        result = self._raw(*args, **kwargs)
        if hasattr(result, "__aenter__") and hasattr(result, "__aexit__"):
            return _InvalidatingAsyncContext(result, self._guild_id, self._invalidate)
        return result

    def __getattr__(self, name: str) -> typing.Any:
        attr = getattr(self._raw, name)
        if name in self._WRITE_METHODS and callable(attr):
            async def _wrapped_write(*args: typing.Any, **kwargs: typing.Any) -> typing.Any:
                try:
                    return await attr(*args, **kwargs)
                finally:
                    self._invalidate(self._guild_id)

            return _wrapped_write
        if name == "all" and callable(attr):
            return _InvalidatingAllProxy(attr, self._guild_id, self._invalidate)
        if name == "get_attr" and callable(attr):
            def _wrapped_get_attr(*args: typing.Any, **kwargs: typing.Any) -> typing.Any:
                return _InvalidatingGroupProxy(
                    attr(*args, **kwargs), self._guild_id, self._invalidate
                )

            return _wrapped_get_attr
        if (
            name.startswith("_")
            or name in self._DIRECT_READ_METHODS
            or isinstance(
                attr,
                (types.MethodType, types.FunctionType, types.BuiltinFunctionType),
            )
        ):
            return attr
        if any(callable(getattr(attr, method, None)) for method in self._WRITE_METHODS):
            return _InvalidatingGroupProxy(attr, self._guild_id, self._invalidate)
        return attr


class _InvalidatingCallableProxy:
    def __init__(
        self,
        raw_callable: typing.Any,
        kwarg_name: str,
        guild_id_from_arg: typing.Callable[[typing.Any], int | None],
        invalidate: typing.Callable[[int | None], None],
    ) -> None:
        self._raw_callable = raw_callable
        self._kwarg_name = kwarg_name
        self._guild_id_from_arg = guild_id_from_arg
        self._invalidate = invalidate

    def __call__(self, *args: typing.Any, **kwargs: typing.Any) -> typing.Any:
        raw_group = self._raw_callable(*args, **kwargs)
        target = args[0] if args else kwargs.get(self._kwarg_name)
        guild_id = None if target is None else self._guild_id_from_arg(target)
        if guild_id is None:
            return raw_group
        return _InvalidatingGroupProxy(raw_group, guild_id, self._invalidate)

    def __getattr__(self, name: str) -> typing.Any:
        return getattr(self._raw_callable, name)


class _InvalidatingConfigProxy:
    def __init__(
        self,
        raw: typing.Any,
        invalidate: typing.Callable[[int | None], None],
    ) -> None:
        self._raw = raw
        self._invalidate = invalidate

    @property
    def guild(self) -> typing.Any:
        return _InvalidatingCallableProxy(
            self._raw.guild,
            "guild",
            lambda target: (
                int(target.id) if getattr(target, "id", None) is not None else None
            ),
            self._invalidate,
        )

    @guild.setter
    def guild(self, value: typing.Any) -> None:
        self._raw.guild = value
        self._invalidate(None)

    @property
    def guild_from_id(self) -> typing.Any:
        return _InvalidatingCallableProxy(
            self._raw.guild_from_id,
            "guild_id",
            int,
            self._invalidate,
        )

    @guild_from_id.setter
    def guild_from_id(self, value: typing.Any) -> None:
        self._raw.guild_from_id = value
        self._invalidate(None)

    def __getattr__(self, name: str) -> typing.Any:
        return getattr(self._raw, name)


@cog_i18n(_)
class Honeypot(Cog):
    """Detect and review suspicious activity with honeypot channels, image scanning, and join monitoring."""

    CONFIG_IDENTIFIER = 205192943327321000143939875896557571750
    QUIESCENT_UNLOAD_VERSION = 1
    RUNTIME_HEALTH_VERSION = 1

    def format_help_for_context(self, ctx: commands.Context) -> str:
        help_text = commands.Cog.format_help_for_context(self, ctx)
        return (
            f"{help_text}\n\n"
            f"Author: {COG_AUTHOR}\n"
            f"Cog version: {self.__version__}\n"
            f"Repo name: {COG_REPO_NAME}\n"
            f"Repository: {COG_REPO_URL}"
        )

    def __init__(self, bot: Red, support) -> None:
        super().__init__(bot=bot)
        self._support = support
        self._init_settings_cache()

        self.config = Config.get_conf(
            self,
            identifier=self.CONFIG_IDENTIFIER,
            force_registration=True,
        )
        self.config.register_guild(**settings.DEFAULTS)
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
        self._research_dump_jobs: dict[int, _ResearchDumpRun] = {}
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

    @property
    def config(self) -> typing.Any:
        return self._config_proxy

    @config.setter
    def config(self, value: typing.Any) -> None:
        self._raw_config = value
        self._config_proxy = _InvalidatingConfigProxy(
            value, self.invalidate_settings_cache
        )

    def _init_settings_cache(self) -> None:
        self._unloading = False
        self._settings_cache_enabled = False
        self._settings_coord = get_path_coordination(
            cog_data_path(self) / "honeypot_settings"
        )
        self._settings_cache: dict[
            tuple[int, int, str], tuple[float, tuple[int, int, int], typing.Any]
        ] = {}

    def invalidate_settings_cache(self, guild_id: int | None = None) -> None:
        coord = getattr(self, "_settings_coord", None)
        if coord is not None:
            with coord.state_lock:
                if guild_id is None:
                    coord.settings_global_generation += 1
                else:
                    coord.settings_generations[guild_id] = (
                        coord.settings_generations.get(guild_id, 0) + 1
                    )
        cache = getattr(self, "_settings_cache", None)
        if cache is None:
            return
        if guild_id is None:
            cache.clear()
            return
        stale = [key for key in cache if key[1] == guild_id]
        for key in stale:
            cache.pop(key, None)

    def _settings_cache_token(self, guild_id: int) -> tuple[int, int, int]:
        with self._settings_coord.state_lock:
            return (
                id(self._raw_config),
                self._settings_coord.settings_global_generation,
                self._settings_coord.settings_generations.get(guild_id, 0),
            )

    async def _read_cached_hot_settings(
        self,
        guild: typing.Any,
        bucket: str,
        loader: typing.Callable[[], typing.Awaitable[typing.Any]],
    ) -> typing.Any:
        if not self._settings_cache_enabled:
            return await loader()
        token = self._settings_cache_token(guild.id)
        cache_key = (token[0], guild.id, bucket)
        now = time.monotonic()
        cached = self._settings_cache.get(cache_key)
        if cached is not None and cached[1] == token and now < cached[0]:
            return cached[2]
        value = await loader()
        if (
            self._settings_cache_enabled
            and self._settings_cache_token(guild.id) == token
        ):
            self._settings_cache[cache_key] = (
                time.monotonic() + HOT_SETTINGS_CACHE_TTL_SECONDS,
                token,
                value,
            )
        return value

    async def _hot_honeypot_channels(self, guild: typing.Any) -> typing.Sequence[int]:
        if self._settings_cache_enabled:
            token = self._settings_cache_token(guild.id)
            cached = self._settings_cache.get((token[0], guild.id, "detection"))
            if cached is not None and cached[1] == token and time.monotonic() < cached[0]:
                _enabled, guild_settings = cached[2]
                if guild_settings is not None:
                    return guild_settings.honeypot_channels
        return await self._read_cached_hot_settings(
            guild,
            "honeypot_channels",
            lambda: self.config.guild(guild).get_raw("honeypot_channels", default=[]),
        )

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
        self.invalidate_settings_cache(guild.id)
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
        self.invalidate_settings_cache(channel.guild.id)

    @commands.Cog.listener()
    async def on_thread_delete(self, thread: typing.Any) -> None:
        await self._message_registry.forget_channel(thread.guild.id, thread.id)
        await channel_routing.clear_deleted_channel(self, thread)
        await manual_punishment.clear_deleted_channel(self, thread)
        self.invalidate_settings_cache(thread.guild.id)

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role: typing.Any) -> None:
        await manual_punishment.clear_deleted_role(self, role)
        self.invalidate_settings_cache(role.guild.id)

    async def cog_before_invoke(self, ctx: commands.Context) -> None:
        before = getattr(super(), "cog_before_invoke", None)
        if callable(before):
            await before(ctx)
        if getattr(ctx, "guild", None) is not None:
            self.invalidate_settings_cache(ctx.guild.id)

    async def cog_after_invoke(self, ctx: commands.Context) -> commands.Context | None:
        """Finish command cleanup without AAA3A_utils' redundant success reaction."""
        if getattr(ctx, "guild", None) is not None:
            self.invalidate_settings_cache(ctx.guild.id)
        if isinstance(ctx.command, commands.Group) and (
            ctx.invoked_subcommand is not None or not ctx.command.invoke_without_command
        ):
            return None
        if ctx.command_failed:
            return await super().cog_after_invoke(ctx)
        typing = getattr(ctx, "_typing", None)
        task = getattr(typing, "task", None)
        if callable(getattr(task, "cancel", None)):
            task.cancel()
        return ctx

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
            return await guild.fetch_member(member_id)
        except (discord.HTTPException, discord.NotFound, discord.Forbidden):
            return None

    async def _get_user_or_object(self, user_id: int) -> discord.User | discord.Object:
        try:
            return await self.bot.fetch_user(user_id)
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
            return (None, _("I couldn't create a warning case"))
        return (_("Warning applied: suspicious kick avoidance"), None)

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
            channel = await fetch_channel(channel_id)
        except discord.NotFound:
            return None
        if isinstance(channel, (discord.TextChannel, discord.Thread)):
            return channel
        return None

    async def _fetch_message_channel(
        self, guild: discord.Guild, channel_id: int | None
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
                channel = await fetch_channel(channel_id)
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
            return _("I couldn't find my server member")
        perms = channel.permissions_for(me)
        if not perms.view_channel:
            return _("I need `View Channel` in {channel}").format(channel=channel.mention)
        if send_messages and not perms.send_messages:
            return _("I need `Send Messages` in {channel}").format(channel=channel.mention)
        if read_history and not perms.read_message_history:
            return _("I need `Read Message History` in {channel}").format(channel=channel.mention)
        if manage_messages and not perms.manage_messages:
            return _("I need `Manage Messages` in {channel}").format(channel=channel.mention)
        if create_public_threads and not perms.create_public_threads:
            return _("I need `Create Public Threads` in {channel}").format(
                channel=channel.mention
            )
        if send_in_threads and not perms.send_messages_in_threads:
            return _("I need `Send Messages in Threads` in {channel}").format(
                channel=channel.mention
            )
        if embed_links and not perms.embed_links:
            return _("I need `Embed Links` in {channel}").format(
                channel=channel.mention
            )
        if attach_files and not perms.attach_files:
            return _("I need `Attach Files` in {channel}").format(
                channel=channel.mention
            )
        if manage_threads and not perms.manage_threads:
            return _("I need `Manage Threads` in {channel}").format(
                channel=channel.mention
            )
        return None

    def _format_channel_setting(self, guild: discord.Guild, channel_id: int | None) -> str:
        channel = self._get_text_channel_or_thread(guild, channel_id)
        if channel is not None:
            return f"#{channel.name}"
        return (
            _("not set")
            if channel_id is None
            else _("missing channel ({id})").format(id=channel_id)
        )

    def _format_role_setting(self, guild: discord.Guild, role_id: int | None) -> str:
        role = guild.get_role(role_id) if role_id else None
        if role is not None:
            return f"{role.mention} ({role.id})"
        return _("not set") if role_id is None else _("missing ({id})").format(id=role_id)

    def _format_bool_setting(self, value: bool) -> str:
        return _("enabled") if value else _("disabled")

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
            translate=_,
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
                        f"Could not resolve guild member {member.id}: lookup unavailable",
                    )
                    return True
                try:
                    resolved_member = await fetch_member(member.id)
                except discord.NotFound:
                    return False
                except discord.HTTPException as error:
                    await self._record_operational_failure(
                        guild.id,
                        "member_resolution",
                        f"Could not resolve guild member {member.id}: {error}",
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
            return f"{size / (1024 * 1024):.1f} MB"
        if size >= 1024:
            return f"{size / 1024:.1f} KB"
        return f"{size} B"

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
        self.invalidate_settings_cache()
        self._settings_cache_enabled = True
        try:
            await self._prune_unknown_guild_config()
            await self._init_imagescan_store()
            self._message_registry.open(flush_interval=1.0)
            await self._message_registry.initialize()
            self._intent_backlog.open()
            await self._intent_backlog.initialize()
            self._detection_case_files_path.mkdir(parents=True, exist_ok=True)
            open_case_store = getattr(self._case_store, "open", None)
            if callable(open_case_store):
                open_case_store()
            await asyncio.to_thread(self._case_store.initialize)
        except BaseException:
            self._settings_cache_enabled = False
            self.invalidate_settings_cache()
            try:
                await self._close_stores()
            except BaseException as close_error:
                if not isinstance(close_error, asyncio.CancelledError):
                    log.exception("Failed to close Honeypot stores after startup error")
            raise
        await joinwatch_state.cutover_live_state(self)
        await self._run_detection_reconciliation()
        await captcha_commands.restore_panels(self)
        self._joinwatch_restore_task = asyncio.create_task(self._restore_joinwatch())
        self._joinwatch_restore_task.add_done_callback(lambda task: self._observe_background_task(task, "JoinWatch restoration"))
        self.joinwatch_auto_role_loop.start()
        self.joinwatch_wave_loop.start()
        self.purge_cache_cleanup_loop.start()
        self.detection_case_loop.start()
        self.detection_reconciliation_loop.start()
        self._case_restore_task = asyncio.create_task(self._restore_detection_case_views())
        self._case_restore_task.add_done_callback(
            lambda task: self._observe_background_task(task, "detection case view restoration")
        )
        self._daily_stats_task = asyncio.create_task(daily_stats.publisher_loop(self))
        self._daily_stats_task.add_done_callback(
            lambda task: self._observe_background_task(task, "daily statistics publisher")
        )
        self._manual_punishment.register()
        self._intent_backlog_task = asyncio.create_task(intent_backlog.worker(self))
        self._intent_backlog_task.add_done_callback(
            lambda task: self._observe_background_task(task, "deferred message processing")
        )

    def runtime_health_issues(self) -> tuple[str, ...]:
        issues = []
        loops = (
            (self.joinwatch_auto_role_loop, "joinwatch auto role loop"),
            (self.joinwatch_wave_loop, "joinwatch wave loop"),
            (self.purge_cache_cleanup_loop, "purge cache cleanup loop"),
            (self.detection_case_loop, "detection case loop"),
            (self.detection_reconciliation_loop, "detection reconciliation loop"),
        )
        for loop, label in loops:
            task = loop.get_task()
            if not loop.is_running() or loop.failed():
                issues.append(f"{label} is not running")
            elif (issue := task_health_issue(task, label)) is not None:
                issues.append(issue)
        daily_issue = task_health_issue(
            self._daily_stats_task,
            "daily statistics publisher",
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

    async def _stop_research_dumps(self) -> None:
        dump_runs = tuple(self._research_dump_jobs.values())
        for run in dump_runs:
            run.cancel()
        await asyncio.gather(*(run.task for run in dump_runs), return_exceptions=True)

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
            task: asyncio.Task[typing.Any] | None, *, cancel_task: bool = True
        ) -> None:
            if task is None or id(task) in seen:
                return
            seen.add(id(task))
            if cancel_task and not task.done():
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

        for run in tuple(self._research_dump_jobs.values()):
            run.cancel()
            register(run.task, cancel_task=False)

        loops = (
            self.joinwatch_auto_role_loop,
            self.joinwatch_wave_loop,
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
            self._settings_cache_enabled = False
            self.invalidate_settings_cache()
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
                state = "fast retries exhausted; slow retry scheduled"
            else:
                state = "will retry"
            await self._send_operational_alert(
                guild_id,
                f"⚠️ Honeypot operation failed ({source_value}, attempt {attempts}, {state}): "
                f"{summary[:500]}",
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
            traps = await self._hot_honeypot_channels(message.guild)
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
    async def honeypot(self, ctx: commands.Context) -> None:
        """Configure server safety and honeypot protections"""
        return await self._send_group_overview(
            ctx,
            detection.config_all,
        )

    @honeypot.group(name="research", invoke_without_command=True)
    async def research(self, ctx: commands.Context) -> None:
        """Dump channel history for offline research"""
        return await self._send_group_overview(ctx)

    def _research_dump_status(self, progress, started: float, status: str = "running") -> str:
        elapsed = int(asyncio.get_running_loop().time() - started)
        hours, remainder = divmod(elapsed, 3600)
        minutes, seconds = divmod(remainder, 60)
        phases = {
            "starting": "Preparing channel dump",
            "reading": f"Reading #{progress.channel_name}",
            "attachments": f"Downloading attachments from #{progress.channel_name}",
            "packaging": "Packing ZIP files",
            "uploading": "Uploading ZIP files",
        }
        current = progress.latest_message_at.strftime("%Y-%m-%d %H:%M UTC") if progress.latest_message_at else "starting"
        text = (
            f"**Research dump: {status}**\n"
            f"Stage: {phases[progress.phase]}\n"
            f"Source channels: {len(progress.counts)}\n"
            f"Messages exported: {sum(progress.counts.values()):,}\n"
            f"Current log date: {current}\n"
            f"Elapsed: {hours:02}:{minutes:02}:{seconds:02}"
        )
        if progress.retry_until is not None:
            remaining = max(0, int(progress.retry_until - asyncio.get_running_loop().time()))
            text += f"\nWaiting for Discord, retry in {remaining}s"
        if progress.attachments_downloaded or progress.attachments_failed or progress.phase == "attachments":
            text += (f"\nAttachments: {progress.attachments_downloaded} downloaded, "
                     f"{progress.attachments_failed} failed, {progress.attachment_bytes / (1024 ** 2):.1f} MiB received")
        if status == "incomplete":
            text += "\nSome history or attachments couldn't be read. See the error metadata in the ZIP"
        return text

    async def _research_dump_update_status(self, ctx, message, progress, started, status="running") -> bool:
        if not self._channel_is_private(ctx.guild, ctx.channel):
            return False
        try:
            await message.edit(
                content=self._research_dump_status(progress, started, status),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException as error:
            await self._support.report_operational_error(
                guild_id=ctx.guild.id, source="Honeypot", action="Research dump status update",
                error=error, channel_id=ctx.channel.id,
            )
            return False
        return True

    async def _research_dump_heartbeat(self, ctx, message, progress, started) -> None:
        while True:
            await asyncio.sleep(RESEARCH_DUMP_PROGRESS_INTERVAL_SECONDS)
            if not await self._research_dump_update_status(ctx, message, progress, started):
                return

    @research.command(name="dump", usage="<channel_id> [channel_ids...] [--limit N] [--after DATE/ID] [--before DATE/ID] [--order newest/oldest] [--author ID] [--has attachments/images/videos/embeds/links] [--attachments]", ignore_extra=False)
    async def research_dump(
        self,
        ctx: commands.Context,
        *, arguments: str = "",
    ) -> None:
        """Dump text channels or individual forum posts by ID, with progress updates"""
        mentions = discord.AllowedMentions.none()
        if not self._channel_is_private(ctx.guild, ctx.channel):
            await ctx.send(
                _("Run this export in a private moderator channel"),
                allowed_mentions=mentions,
            )
            return
        if not arguments.strip():
            await ctx.send_help(ctx.command)
            return
        try:
            channel_ids, options = research_export.parse_arguments(arguments)
        except ValueError as error:
            await ctx.send(str(error), allowed_mentions=mentions)
            return
        channels = []
        for channel_id in channel_ids:
            try:
                channel = await self._fetch_text_channel_or_thread(ctx.guild, channel_id)
            except discord.InvalidData:
                channel = None
            except discord.Forbidden:
                await ctx.send(
                    _("I don't have access to {channel_id}").format(channel_id=channel_id),
                    allowed_mentions=mentions,
                )
                return
            except discord.HTTPException:
                await ctx.send(
                    _("Discord couldn't fetch {channel_id}, try again later").format(channel_id=channel_id),
                    allowed_mentions=mentions,
                )
                return
            if channel is None or channel.guild.id != ctx.guild.id or not (
                isinstance(channel, discord.TextChannel)
                or isinstance(channel.parent, discord.ForumChannel)
            ):
                await ctx.send(
                    _("{channel_id} isn't a text channel or forum post in this server").format(channel_id=channel_id),
                    allowed_mentions=mentions,
                )
                return
            permissions = channel.permissions_for(ctx.guild.me)
            if not permissions.view_channel or not permissions.read_message_history:
                await ctx.send(
                    _("I need View Channel and Read Message History in every source channel"),
                    allowed_mentions=mentions,
                )
                return
            channels.append(channel)
        if not ctx.channel.permissions_for(ctx.guild.me).attach_files:
            await ctx.send(
                _("I need Attach Files in this channel"), allowed_mentions=mentions
            )
            return
        if ctx.guild.id in self._research_dump_jobs:
            await ctx.send(
                _("A research dump is already running for this server"),
                allowed_mentions=mentions,
            )
            return

        await self._run_research_dump(ctx, channels, options)

    async def _run_research_dump(self, ctx, channels, options) -> None:
        if getattr(self, "_unloading", False):
            return
        mentions = discord.AllowedMentions.none()
        run = _ResearchDumpRun(
            asyncio.current_task(),
            research_export.DumpProgress(counts=dict.fromkeys((channel.id for channel in channels), 0)),
        )
        self._research_dump_jobs[ctx.guild.id] = run
        cutoff = datetime.now(timezone.utc)
        started = asyncio.get_running_loop().time()
        temporary = None
        heartbeat = None
        status_message = None
        status = "failed"
        try:
            status_message = await ctx.send(
                self._research_dump_status(run.progress, started),
                allowed_mentions=mentions,
            )
            heartbeat = asyncio.create_task(self._research_dump_heartbeat(ctx, status_message, run.progress, started))
            temporary = TemporaryDirectory(prefix="research-dump-", dir=cog_data_path(self))
            result = await research_export.dump_channels(
                channels,
                Path(temporary.name),
                bot_id=self.bot.user.id,
                upload_limit=ctx.guild.filesize_limit,
                cutoff=cutoff,
                progress=run.progress,
                options=options,
            )
            for archive in result.archives:
                if getattr(self, "_unloading", False):
                    status = "cancelled"
                    return
                if not self._channel_is_private(ctx.guild, ctx.channel):
                    await ctx.send(
                        _("This channel is no longer private. The remaining dump wasn't sent"),
                        allowed_mentions=mentions,
                    )
                    return
                await ctx.send(
                    file=discord.File(str(archive), filename=archive.name),
                    allowed_mentions=mentions,
                )
            status = "complete" if result.complete else "incomplete"
            for channel_id, error in result.failures:
                await self._support.report_operational_error(
                    guild_id=ctx.guild.id, source="Honeypot", action="Research dump channel read",
                    error=error, channel_id=channel_id,
                )
        except asyncio.CancelledError:
            status = "cancelled"
        finally:
            await self._finalize_research_dump(
                ctx, heartbeat, temporary, status_message, run.progress, started, status
            )

    async def _finalize_research_dump(
        self,
        ctx,
        heartbeat: asyncio.Task[typing.Any] | None,
        temporary: TemporaryDirectory | None,
        status_message,
        progress,
        started: float,
        status: str,
    ) -> None:
        try:
            if heartbeat is not None:
                heartbeat.cancel()
                while not heartbeat.done():
                    try:
                        await asyncio.wait({heartbeat})
                    except asyncio.CancelledError:
                        pass
                if not heartbeat.cancelled():
                    heartbeat.exception()
            if temporary is not None:
                try:
                    await finish_thread(temporary.cleanup)
                except asyncio.CancelledError:
                    pass
            if status_message is not None:
                update_task = asyncio.create_task(
                    self._research_dump_update_status(
                        ctx, status_message, progress, started, status
                    )
                )
                while not update_task.done():
                    try:
                        await asyncio.wait({update_task})
                    except asyncio.CancelledError:
                        pass
                if not update_task.cancelled():
                    update_task.exception()
        finally:
            self._research_dump_jobs.pop(ctx.guild.id, None)

    @research.command(name="cancel")
    async def research_cancel(self, ctx: commands.Context) -> None:
        """Cancel the active research dump on this server"""
        mentions = discord.AllowedMentions.none()
        if not self._channel_is_private(ctx.guild, ctx.channel):
            await ctx.send(_("Run this command in a private moderator channel"), allowed_mentions=mentions)
            return
        run = self._research_dump_jobs.get(ctx.guild.id)
        if run is None:
            await ctx.send(_("No research dump is running for this server"), allowed_mentions=mentions)
        elif run.cancel():
            await ctx.send(_("Cancellation requested. Waiting for file cleanup"), allowed_mentions=mentions)
        else:
            await ctx.send(_("Cancellation is already in progress"), allowed_mentions=mentions)

    @honeypot.group(name="evidence", invoke_without_command=True)
    async def manual_evidence_settings(self, ctx: commands.Context) -> None:
        """Configure manual evidence collection and punishments"""
        return await self._send_group_overview(ctx)

    @manual_evidence_settings.command(name="channel", usage="[channel|clear]")
    async def manual_evidence_channel(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | str | None = None,
    ) -> None:
        """Show, set, or clear the private manual evidence channel"""
        return await channel_routing.configure_single(
            self, ctx, "manual_evidence", target
        )

    @manual_evidence_settings.command(name="status")
    async def manual_evidence_status(self, ctx: commands.Context) -> None:
        """Show manual evidence configuration"""
        return await manual_punishment.show_status(self, ctx)

    @honeypot.group(name="debug", invoke_without_command=True)
    async def debug(self, ctx: commands.Context) -> None:
        """Maintenance, debug, and export tools"""
        return await self._send_group_overview(ctx)

    @debug.command(name="exportjoinwatch")
    async def debug_export_joinwatch(self, ctx: commands.Context) -> None:
        """Copy JoinWatch live rows back into Config. See Honeypot stored data."""
        # TODO(cleanup PR #148): remove with Config rollback and the matching
        # export/restore helpers, command documentation, and rollback tests.
        is_owner = getattr(self.bot, "is_owner", None)
        if is_owner is None or not await is_owner(ctx.author):
            await ctx.send("Only a bot owner can export JoinWatch live state")
            return
        copied = await joinwatch_state.export_live_state(self, ctx.guild)
        if not copied:
            await ctx.send("JoinWatch live state is already in Config")
            return
        await ctx.send("JoinWatch live state is in Config again")

    @debug.group(name="imagescan", invoke_without_command=True)
    async def debug_imagescan(self, ctx: commands.Context) -> None:
        """Maintenance tools for image scan training data"""
        return await self._send_group_overview(ctx)

    @debug_imagescan.command(name="cleanup_events")
    async def imagescan_cleanup_events(self, ctx: commands.Context, confirm: str = None) -> None:
        """Clean old image scan event files after dumping them"""
        should_delete = (confirm or "").lower() == "confirm"
        if confirm is not None and not should_delete:
            await ctx.send(_("Use `confirm` to delete event files, or omit it for a dry run"))
            return
        plan = await asyncio.to_thread(
            plan_imagescan_event_cache_cleanup,
            self._imagescan_files_path,
            ctx.guild.id,
            delete=should_delete,
        )
        size_mb = plan["bytes"] / 1024 / 1024
        if should_delete:
            await ctx.send(
                _(
                    "Image scan event cleanup finished: deleted {deleted}/{event_dirs} event folder(s), "
                    "{files} file(s), {size:.2f} MB. Samples were not touched"
                ).format(
                    deleted=plan["deleted_event_dirs"],
                    event_dirs=plan["event_dirs"],
                    files=plan["files"],
                    size=size_mb,
                )
            )
        else:
            await ctx.send(
                _(
                    "Image scan event cleanup dry run: {event_dirs} event folder(s), "
                    "{files} file(s), {size:.2f} MB. Run with `confirm` to delete. "
                    "Samples will not be touched"
                ).format(
                    event_dirs=plan["event_dirs"],
                    files=plan["files"],
                    size=size_mb,
                )
            )

    # ─── honeypot sub-group ───────────────────────────────────────────

    @honeypot.group(name="honeypot", invoke_without_command=True)
    async def honeypot_settings(self, ctx: commands.Context) -> None:
        """Configure the main honeypot detection layer"""
        return await self._send_group_overview(ctx, detection.config_honeypot)

    @honeypot_settings.command(name="toggle")
    async def honeypot_toggle(self, ctx: commands.Context, value: bool = None) -> None:
        """Enable or disable the main honeypot layer"""
        return await detection.honeypot_toggle(self, ctx, value)

    @honeypot_settings.command()
    async def action(self, ctx: commands.Context, value: str = None) -> None:
        """Set the default action for honeypot detections"""
        return await detection.action(self, ctx, value)

    @honeypot_settings.command(name="fallback_action")
    async def fallback_action(self, ctx: commands.Context, value: str = None) -> None:
        """Set the action used when a detector falls back to honeypot handling"""
        return await detection.fallback_action(self, ctx, value)

    @honeypot_settings.command(name="dry_run")
    async def dry_run(self, ctx: commands.Context, value: bool = None) -> None:
        """Log what would happen without applying punishments"""
        return await detection.dry_run(self, ctx, value)

    @honeypot_settings.command(name="whitelist_mode")
    async def whitelist_mode(self, ctx: commands.Context, value: str = None) -> None:
        """Set how whitelisted roles are handled by honeypot detections"""
        return await detection.whitelist_mode(self, ctx, value)

    @honeypot_settings.command(name="automated_kick_fail_warn")
    async def automated_kick_fail_warn(self, ctx: commands.Context, value: bool = None) -> None:
        """Warn when an automated kick cannot run because the user already left"""
        return await detection.automated_kick_fail_warn(self, ctx, value)

    # ─── GIF detector sub-group ────────────────────────────────────────

    @honeypot.group(name="gifdetector", invoke_without_command=True)
    @commands.has_permissions(manage_messages=True)
    async def gif_detector(self, ctx: commands.Context) -> None:
        """Configure channel-scoped GIF interception"""
        return await self._send_group_overview(
            ctx,
            gif_detector.config_gif_detector,
        )

    @gif_detector.command(name="toggle", usage="<true|false>")
    async def gif_detector_toggle(self, ctx: commands.Context, value: bool) -> None:
        """Enable or disable GIF interception"""
        return await gif_detector.gif_detector_toggle(self, ctx, value)

    @gif_detector.command(name="animation", usage="<true|false>")
    async def gif_detector_animation(self, ctx: commands.Context, value: bool) -> None:
        """Enable or disable the animated ICBM warning"""
        return await gif_detector.gif_detector_animation(self, ctx, value)

    @gif_detector.command(name="retention", usage="[0-60]")
    async def gif_detector_retention(
        self, ctx: commands.Context, seconds: int = None
    ) -> None:
        """Show or set how long detected GIFs remain visible"""
        return await gif_detector.gif_detector_retention(self, ctx, seconds)

    @gif_detector.command(name="threshold", usage="[2-20]")
    async def gif_detector_threshold(
        self, ctx: commands.Context, value: int = None
    ) -> None:
        """Show or set the GIF count required for a mute"""
        return await gif_detector.gif_detector_threshold(self, ctx, value)

    @gif_detector.command(name="window", usage="[5-3600]")
    async def gif_detector_window(
        self, ctx: commands.Context, seconds: int = None
    ) -> None:
        """Show or set the rolling GIF window in seconds"""
        return await gif_detector.gif_detector_window(self, ctx, seconds)

    @gif_detector.command(name="muteduration", usage="[60-604800]")
    async def gif_detector_mute_duration(
        self, ctx: commands.Context, seconds: int = None
    ) -> None:
        """Show or set the role mute duration in seconds"""
        return await gif_detector.gif_detector_mute_duration(self, ctx, seconds)

    @gif_detector.group(name="channel", invoke_without_command=True)
    async def gif_detector_channel(self, ctx: commands.Context) -> None:
        """Configure channels where GIF interception is active"""
        return await self._send_group_overview(ctx, gif_detector.config_gif_detector)

    @gif_detector_channel.command(name="add")
    async def gif_detector_channel_add(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | discord.Thread = None,
    ) -> None:
        """Add a channel or its parent thread scope"""
        return await channel_routing.add_multiple(
            self, ctx, "gif_detector_scope", channel
        )

    @gif_detector_channel.command(name="remove")
    async def gif_detector_channel_remove(
        self,
        ctx: commands.Context,
        channel: discord.TextChannel | discord.Thread = None,
    ) -> None:
        """Remove a channel or its parent thread scope"""
        return await channel_routing.remove_multiple(
            self, ctx, "gif_detector_scope", channel
        )

    @gif_detector_channel.command(name="list")
    async def gif_detector_channel_list(self, ctx: commands.Context) -> None:
        """List channels where GIF interception is active"""
        return await channel_routing.list_multiple(self, ctx, "gif_detector_scope")

    @gif_detector.group(name="debug", invoke_without_command=True)
    async def gif_detector_debug(self, ctx: commands.Context) -> None:
        """Configure GIF interception diagnostics"""
        return await self._send_group_overview(ctx, gif_detector.config_gif_detector)

    @gif_detector_debug.command(name="toggle", usage="<true|false>")
    async def gif_detector_debug_toggle(
        self, ctx: commands.Context, value: bool
    ) -> None:
        """Enable or disable GIF interception diagnostics"""
        return await gif_detector.gif_detector_debug_toggle(self, ctx, value)

    @gif_detector_debug.command(name="channel", usage="[channel|clear]")
    async def gif_detector_debug_channel(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | discord.Thread | str | None = None,
    ) -> None:
        """Show, set, or clear the GIF diagnostics channel"""
        return await channel_routing.configure_single(self, ctx, "gif_debug", target)

    @gif_detector.group(name="message", invoke_without_command=True, usage="[text]")
    async def gif_detector_message(
        self,
        ctx: commands.Context,
        *,
        text: str | None = None,
    ) -> None:
        """Show or set the static GIF warning"""
        if text is None:
            return await gif_detector.gif_detector_message_show(self, ctx)
        return await gif_detector.gif_detector_message_set(self, ctx, text=text)

    @gif_detector_message.command(name="set", hidden=True)
    async def gif_detector_message_set(
        self, ctx: commands.Context, *, text: str
    ) -> None:
        """Set the static GIF warning text"""
        return await gif_detector.gif_detector_message_set(self, ctx, text=text)

    @gif_detector_message.command(name="reset")
    async def gif_detector_message_reset(self, ctx: commands.Context) -> None:
        """Reset the static GIF warning text to its default"""
        return await gif_detector.gif_detector_message_reset(self, ctx)

    # ─── channel sub-group ────────────────────────────────────────────

    @honeypot.group(name="channels", invoke_without_command=True)
    async def channels(self, ctx: commands.Context) -> None:
        """Configure every Honeypot channel category"""
        return await channel_routing.send_overview(self, ctx)

    @channels.group(name="honeypot", invoke_without_command=True)
    async def channels_honeypot(self, ctx: commands.Context) -> None:
        """Configure channels used as honeypot detection sources"""
        return await self._send_group_overview(ctx)

    @commands.bot_has_guild_permissions(manage_channels=True)
    @channels_honeypot.command()
    async def create(self, ctx: commands.Context) -> None:
        """Create and register a new honeypot channel"""
        return await detection.create(self, ctx)

    @channels_honeypot.command(name="add", usage="<channel>")
    async def channel_add(self, ctx: commands.Context, target: discord.TextChannel | discord.Thread) -> None:
        """Register an existing channel as a honeypot channel"""
        return await channel_routing.add_multiple(self, ctx, "honeypot_scope", target)

    @channels_honeypot.command(name="remove", usage="<channel>")
    async def channel_remove(self, ctx: commands.Context, target: discord.TextChannel | discord.Thread) -> None:
        """Unregister a honeypot channel"""
        return await channel_routing.remove_multiple(self, ctx, "honeypot_scope", target)

    @channels_honeypot.command(name="list")
    async def channel_list(self, ctx: commands.Context) -> None:
        """List registered honeypot channels"""
        return await channel_routing.list_multiple(self, ctx, "honeypot_scope")

    @channels.group(name="gif-detector", invoke_without_command=True)
    async def channels_gif_detector(self, ctx: commands.Context) -> None:
        """Configure channels monitored for GIFs"""
        return await self._send_group_overview(ctx)

    @channels_gif_detector.command(name="add", usage="[channel]")
    async def channels_gif_detector_add(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | discord.Thread = None,
    ) -> None:
        """Add a channel to the GIF detector scope"""
        return await channel_routing.add_multiple(
            self, ctx, "gif_detector_scope", target
        )

    @channels_gif_detector.command(name="remove", usage="[channel]")
    async def channels_gif_detector_remove(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | discord.Thread = None,
    ) -> None:
        """Remove a channel from the GIF detector scope"""
        return await channel_routing.remove_multiple(
            self, ctx, "gif_detector_scope", target
        )

    @channels_gif_detector.command(name="list")
    async def channels_gif_detector_list(self, ctx: commands.Context) -> None:
        """List channels in the GIF detector scope"""
        return await channel_routing.list_multiple(self, ctx, "gif_detector_scope")

    @channels.command(name="review", usage="[channel|clear]")
    async def channels_review(
        self, ctx: commands.Context, target: discord.TextChannel | str | None = None
    ) -> None:
        """Show, set, or clear the review destination"""
        return await channel_routing.configure_single(self, ctx, "review", target)

    @channels.command(name="daily-stats", usage="[channel|clear]")
    async def channels_daily_stats(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | discord.Thread | str | None = None,
    ) -> None:
        """Show, set, or clear the daily statistics destination"""
        return await channel_routing.configure_single(self, ctx, "daily_stats", target)

    @channels.command(name="manual-evidence", usage="[channel|clear]")
    async def channels_manual_evidence(
        self, ctx: commands.Context, target: discord.TextChannel | str | None = None
    ) -> None:
        """Show, set, or clear the private manual evidence destination"""
        return await channel_routing.configure_single(
            self, ctx, "manual_evidence", target
        )

    @channels.command(name="joinwatch", usage="[channel|clear]")
    async def channels_joinwatch(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | discord.Thread | str | None = None,
    ) -> None:
        """Show, set, or clear the JoinWatch destination"""
        return await channel_routing.configure_single(self, ctx, "joinwatch", target)

    @channels.command(name="bait-role", usage="[channel|clear]")
    async def channels_bait_role(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | discord.Thread | str | None = None,
    ) -> None:
        """Show, set, or clear the bait-role destination"""
        return await channel_routing.configure_single(self, ctx, "bait_role", target)

    @channels.command(name="captcha", usage="[channel|clear]")
    async def channels_captcha(self, ctx: commands.Context, target: discord.TextChannel | str | None = None) -> None:
        """Show, set, or clear the CAPTCHA panel destination"""
        return await channel_routing.configure_single(self, ctx, "captcha", target)

    @channels.command(name="captcha-log", usage="[channel|clear]")
    async def channels_captcha_log(self, ctx: commands.Context, target: discord.TextChannel | discord.Thread | str | None = None) -> None:
        """Show, set, or clear the private CAPTCHA log destination"""
        return await channel_routing.configure_single(self, ctx, "captcha_log", target)

    @channels.command(name="gif-debug", usage="[channel|clear]")
    async def channels_gif_debug(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | discord.Thread | str | None = None,
    ) -> None:
        """Show, set, or clear the GIF diagnostics destination"""
        return await channel_routing.configure_single(self, ctx, "gif_debug", target)

    # ─── punishment sub-group ─────────────────────────────────────────

    @honeypot.group(invoke_without_command=True)
    async def punishment(self, ctx: commands.Context) -> None:
        """Configure roles used while a case is awaiting review"""
        return await self._send_group_overview(ctx, detection.config_punishment)

    @punishment.command(name="mute_role", usage="[role|clear]")
    async def punishment_mute_role(
        self, ctx: commands.Context, role: discord.Role | str | None = None
    ) -> None:
        """Show, set, or clear the temporary mute role for pending reviews"""
        return await detection.punishment_mute_role(self, ctx, role)

    @punishment.group(name="role-nt", invoke_without_command=True)
    async def punishment_role_nt(self, ctx: commands.Context) -> None:
        """Configure channel-scoped Role n’t punishments"""
        return await self._send_group_overview(ctx, manual_punishment.role_nt_list)

    @punishment_role_nt.command(name="add")
    async def punishment_role_nt_add(
        self,
        ctx: commands.Context,
        role: discord.Role,
        channels: commands.Greedy[discord.TextChannel | discord.ForumChannel],
    ) -> None:
        """Add source channels to a Role n’t punishment"""
        return await manual_punishment.role_nt_add(self, ctx, role, channels)

    @punishment_role_nt.command(name="remove-channel")
    async def punishment_role_nt_remove_channel(
        self,
        ctx: commands.Context,
        role: discord.Role,
        channels: commands.Greedy[discord.TextChannel | discord.ForumChannel],
    ) -> None:
        """Remove source channels from a Role n’t punishment"""
        return await manual_punishment.role_nt_remove_channels(
            self, ctx, role, channels
        )

    @punishment_role_nt.command(name="notification")
    async def punishment_role_nt_notification(
        self,
        ctx: commands.Context,
        role: discord.Role,
        channel: discord.TextChannel = None,
    ) -> None:
        """Show or set the notification channel for a Role n’t"""
        return await manual_punishment.role_nt_notification(
            self, ctx, role, channel
        )

    @punishment_role_nt.command(name="notification-clear")
    async def punishment_role_nt_notification_clear(
        self,
        ctx: commands.Context,
        role: discord.Role,
    ) -> None:
        """Restore source-channel notifications for a Role n’t"""
        return await manual_punishment.role_nt_notification_clear(
            self, ctx, role
        )

    @punishment_role_nt.command(name="remove")
    async def punishment_role_nt_remove(
        self,
        ctx: commands.Context,
        role: discord.Role,
    ) -> None:
        """Remove a Role n’t punishment"""
        return await manual_punishment.role_nt_remove(self, ctx, role)

    @punishment_role_nt.command(name="list")
    async def punishment_role_nt_list(self, ctx: commands.Context) -> None:
        """List configured Role n’t punishments"""
        return await manual_punishment.role_nt_list(self, ctx)

    # ─── purge sub-group ───────────────────────────────────────────────

    @honeypot.group(name="purge", invoke_without_command=True)
    async def purge(self, ctx: commands.Context) -> None:
        """Configure event-registry message purge windows"""
        return await self._send_group_overview(ctx, detection.config_purge)

    @purge.command(name="backward")
    async def purge_backward(self, ctx: commands.Context, seconds: int = None) -> None:
        """Set how far back cached message purge can delete"""
        return await detection.purge_backward(self, ctx, seconds)

    @purge.command(name="forward")
    async def purge_forward(self, ctx: commands.Context, seconds: int = None) -> None:
        """Set how long future messages are purged after a trigger"""
        return await detection.purge_forward(self, ctx, seconds)

    # ─── spam sub-group ────────────────────────────────────────────────

    @honeypot.group(invoke_without_command=True)
    async def spam(self, ctx: commands.Context) -> None:
        """Configure duplicate-message spam detection"""
        return await self._send_group_overview(ctx, detection.config_spam)

    @spam.command(name="toggle")
    async def spam_toggle(self, ctx: commands.Context, value: bool = None) -> None:
        """Enable or disable duplicate-message spam detection"""
        return await detection.spam_toggle(self, ctx, value)

    @spam.command(name="action")
    async def spam_action(self, ctx: commands.Context, value: str = None) -> None:
        """Set the action for duplicate-message spam detections"""
        return await detection.spam_action(self, ctx, value)

    @spam.command(name="window")
    async def spam_window(self, ctx: commands.Context, seconds: int = None) -> None:
        """Set the time window for duplicate-message detection"""
        return await detection.spam_window(self, ctx, seconds)

    @spam.command(name="channels")
    async def spam_channels(self, ctx: commands.Context, count: int = None) -> None:
        """Set how many channels must contain the same message"""
        return await detection.spam_channels(self, ctx, count)

    # ─── imagescan sub-group ───────────────────────────────────────────

    @honeypot.group(name="imagescan", invoke_without_command=True)
    async def imagescan(self, ctx: commands.Context) -> None:
        """Configure adaptive scam-image detection"""
        return await self._send_group_overview(ctx, imagescan.config_imagescan)

    @imagescan.command(name="add")
    async def imagescan_add(self, ctx: commands.Context) -> None:
        """Add scam images from the message this command replies to"""
        return await imagescan.imagescan_add(self, ctx)

    @imagescan.command(name="dropfile")
    async def imagescan_dropfile(self, ctx: commands.Context, identifier: str) -> None:
        """Remove a stored image file while keeping its hashes active"""
        return await imagescan.imagescan_dropfile(self, ctx, identifier)

    @imagescan.command(name="remove")
    async def imagescan_remove(self, ctx: commands.Context, identifier: str) -> None:
        """Remove an image sample and its stored file from the active dataset"""
        return await imagescan.imagescan_remove(self, ctx, identifier)

    @imagescan.group(name="detector", invoke_without_command=True)
    async def imagescan_detector(self, ctx: commands.Context) -> None:
        """Configure production image detector behavior"""
        return await self._send_group_overview(ctx, imagescan.config_imagescan)

    @imagescan_detector.command(name="toggle")
    async def imagescan_detector_toggle(self, ctx: commands.Context, value: bool = None) -> None:
        """Enable or disable production image detection"""
        return await imagescan.imagescan_detector_toggle(self, ctx, value)

    @imagescan_detector.command(name="action")
    async def imagescan_detector_action(self, ctx: commands.Context, value: str = None) -> None:
        """Set image detector action"""
        return await imagescan.imagescan_detector_action(self, ctx, value)

    @imagescan_detector.command(name="threshold")
    async def imagescan_detector_threshold(self, ctx: commands.Context, value: int = None) -> None:
        """Set maximum image hash distance"""
        return await imagescan.imagescan_detector_threshold(self, ctx, value)

    @imagescan.command(name="rebuild")
    async def imagescan_model_rebuild(self, ctx: commands.Context) -> None:
        """Recompute image detector threshold state"""
        return await imagescan.imagescan_model_rebuild(self, ctx)

    @imagescan.command(name="status")
    async def imagescan_status(self, ctx: commands.Context) -> None:
        """Show image detector settings, samples, and timing"""
        return await imagescan.imagescan_status(self, ctx)

    @debug_imagescan.command(name="dump")
    async def imagescan_dump(self, ctx: commands.Context) -> None:
        """Export image shadow-review events and copied files"""
        return await imagescan.imagescan_dump(self, ctx)

    @debug_imagescan.command(name="importtpzip")
    async def imagescan_import_tp_zip(self, ctx: commands.Context) -> None:
        """Import true-positive scam images from attached zip files"""
        return await imagescan.imagescan_import_tp_zip(self, ctx)

    # ─── review sub-group ─────────────────────────────────────────────

    @honeypot.group(invoke_without_command=True)
    async def review(self, ctx: commands.Context) -> None:
        """Configure moderator review for suspicious cases"""
        return await self._send_group_overview(ctx, detection.config_review)

    @review.command(name="toggle")
    async def review_toggle(self, ctx: commands.Context, value: bool = None) -> None:
        """Enable or disable moderator review routing"""
        return await detection.review_toggle(self, ctx, value)

    @review.command(name="channel", usage="[channel|clear]")
    async def review_channel(
        self, ctx: commands.Context, target: discord.TextChannel | str | None = None
    ) -> None:
        """Show, set, or clear the channel for moderator review requests"""
        return await channel_routing.configure_single(self, ctx, "review", target)

    @review.command(name="kick_fail_warn")
    async def review_kick_fail_warn(self, ctx: commands.Context, value: str = None) -> None:
        """Set how review kicks report users who already left"""
        return await detection.review_kick_fail_warn(self, ctx, value)

    # ─── roles sub-group (was whitelistedroles) ───────────────────────

    @honeypot_settings.group(invoke_without_command=True)
    async def roles(self, ctx: commands.Context) -> None:
        """Manage roles trusted by the main honeypot layer"""
        return await self._send_group_overview(ctx, detection.config_roles)

    @roles.command(name="add")
    async def roles_add(self, ctx: commands.Context, role: discord.Role) -> None:
        """Add a role to the honeypot whitelist"""
        return await detection.roles_add(self, ctx, role)

    @roles.command(name="remove")
    async def roles_remove(self, ctx: commands.Context, role: discord.Role) -> None:
        """Remove a role from the honeypot whitelist"""
        return await detection.roles_remove(self, ctx, role)

    @roles.command(name="list")
    async def roles_list(self, ctx: commands.Context) -> None:
        """List roles on the honeypot whitelist"""
        return await detection.roles_list(self, ctx)

    # ─── keywords sub-group (was scamkeywords) ────────────────────────

    @honeypot_settings.group(invoke_without_command=True)
    async def keywords(self, ctx: commands.Context) -> None:
        """Manage text and attachment patterns used by honeypot detection"""
        return await self._send_group_overview(ctx, detection.config_keywords)

    @keywords.command(name="add")
    async def keywords_add(self, ctx: commands.Context, *, keyword: str) -> None:
        """Add a honeypot keyword"""
        return await detection.keywords_add(self, ctx, keyword=keyword)

    @keywords.command(name="remove")
    async def keywords_remove(self, ctx: commands.Context, *, keyword: str) -> None:
        """Remove a honeypot keyword"""
        return await detection.keywords_remove(self, ctx, keyword=keyword)

    @keywords.command(name="list")
    async def keywords_list(self, ctx: commands.Context) -> None:
        """List configured honeypot keywords"""
        return await detection.keywords_list(self, ctx)

    @keywords.command(name="reset")
    async def keywords_reset(self, ctx: commands.Context) -> None:
        """Reset honeypot keywords to defaults"""
        return await detection.keywords_reset(self, ctx)

    @keywords.group(name="attachments", invoke_without_command=True)
    async def keyword_attachments(self, ctx: commands.Context) -> None:
        """Manage attachment filename patterns used by honeypot detection"""
        return await self._send_group_overview(ctx, detection.config_keywords)

    @keyword_attachments.command(name="add")
    async def keyword_attachments_add(self, ctx: commands.Context, *, pattern: str) -> None:
        """Add an attachment filename pattern"""
        return await detection.keyword_attachments_add(self, ctx, pattern=pattern)

    @keyword_attachments.command(name="remove")
    async def keyword_attachments_remove(self, ctx: commands.Context, *, pattern: str) -> None:
        """Remove an attachment filename pattern"""
        return await detection.keyword_attachments_remove(self, ctx, pattern=pattern)

    @keyword_attachments.command(name="list")
    async def keyword_attachments_list(self, ctx: commands.Context) -> None:
        """List configured attachment filename patterns"""
        return await detection.keyword_attachments_list(self, ctx)

    @keyword_attachments.command(name="reset")
    async def keyword_attachments_reset(self, ctx: commands.Context) -> None:
        """Reset attachment filename patterns to defaults"""
        return await detection.keyword_attachments_reset(self, ctx)

    # ─── joinwatch sub-group ──────────────────────────────────────────

    @honeypot.group(name="captcha", invoke_without_command=True)
    async def captcha(self, ctx: commands.Context) -> None:
        """Configure private account checks and controlled tests"""
        return await self._send_group_overview(ctx, captcha_commands.config_captcha)

    @captcha.command(name="channel", usage="[channel|clear]")
    async def captcha_channel(self, ctx: commands.Context, target: discord.TextChannel | str | None = None) -> None:
        """Show, set, or clear the CAPTCHA panel destination"""
        return await channel_routing.configure_single(self, ctx, "captcha", target)

    @captcha.command(name="logchannel", usage="[channel|clear]")
    async def captcha_logchannel(self, ctx: commands.Context, target: discord.TextChannel | discord.Thread | str | None = None) -> None:
        """Show, set, or clear the private CAPTCHA log destination"""
        return await channel_routing.configure_single(self, ctx, "captcha_log", target)

    @captcha.command(name="panel")
    async def captcha_panel(self, ctx: commands.Context) -> None:
        """Publish or refresh the persistent Verify panel"""
        return await captcha_commands.panel(self, ctx)

    @captcha.command(name="test", usage="<member>")
    async def captcha_test(self, ctx: commands.Context, member: discord.Member) -> None:
        """Test restrictions, or offer CAPTCHA-only practice to protected members"""
        return await captcha_commands.test(self, ctx, member)

    @captcha.command(name="status", usage="<member>")
    async def captcha_status(self, ctx: commands.Context, member: discord.Member) -> None:
        """Inspect one member's check in a private moderator channel"""
        return await captcha_commands.status(self, ctx, member)

    @captcha.command(name="resolve", usage="<member> <reason>")
    async def captcha_resolve(self, ctx: commands.Context, member: discord.Member, *, reason: str) -> None:
        """Accept a member and settle only their JoinWatch restriction"""
        return await captcha_commands.resolve(self, ctx, member, reason)

    @honeypot.group(invoke_without_command=True)
    async def joinwatch(self, ctx: commands.Context) -> None:
        """Configure young-account join monitoring"""
        return await self._send_group_overview(ctx, joinwatch_commands.config_joinwatch)

    @joinwatch.command(name="toggle")
    async def joinwatch_toggle(self, ctx: commands.Context, value: bool = None) -> None:
        """Enable or disable young-account join monitoring"""
        return await joinwatch_commands.joinwatch_toggle(self, ctx, value)

    @joinwatch.command(name="captcha", usage="<true|false>")
    async def joinwatch_captcha(self, ctx: commands.Context, value: bool) -> None:
        """Enable new age-case CAPTCHA admission without disabling auto-role protection"""
        return await joinwatch_commands.captcha_toggle(self, ctx, value)

    @joinwatch.group(name="groups", invoke_without_command=True)
    async def joinwatch_groups(self, ctx: commands.Context) -> None:
        """Configure detection of groups with nearby account-creation times"""
        return await self._send_group_overview(ctx, joinwatch_commands.config_groups)

    @joinwatch_groups.command(name="toggle", usage="<true|false>")
    async def joinwatch_groups_toggle(self, ctx: commands.Context, value: bool) -> None:
        """Enable or disable the group rule for new joins"""
        return await joinwatch_commands.groups_toggle(self, ctx, value)

    @joinwatch_groups.command(name="criteria", usage="<minimum_accounts> <join_window_minutes> <creation_distance_hours>")
    async def joinwatch_groups_criteria(self, ctx: commands.Context, minimum_accounts: int, join_window_minutes: int, creation_distance_hours: int) -> None:
        """Preview the impact and confirm criteria for future joins"""
        return await joinwatch_commands.groups_criteria(self, ctx, minimum_accounts, join_window_minutes, creation_distance_hours)

    @joinwatch_groups.command(name="limits", usage="<max_active> <per_minute>")
    async def joinwatch_groups_limits(self, ctx: commands.Context, max_active: int, per_minute: int) -> None:
        """Set limits for automatic group-only checks without enrolling more accounts"""
        return await joinwatch_commands.groups_limits(self, ctx, max_active, per_minute)

    @joinwatch.group(name="history", invoke_without_command=True)
    async def joinwatch_history(self, ctx: commands.Context) -> None:
        """Manage the join history used by historical waves"""
        return await self._send_group_overview(ctx)

    @joinwatch_history.command(name="rebuild")
    async def joinwatch_history_rebuild(self, ctx: commands.Context) -> None:
        """Fill missing JoinWatch history from current server memberships"""
        return await joinwatch_commands.history_rebuild(self, ctx)

    @joinwatch_history.command(name="import")
    async def joinwatch_history_import(self, ctx: commands.Context) -> None:
        """Import one normalized history JSON attached to this command"""
        return await joinwatch_commands.history_import(self, ctx)

    @joinwatch.command(name="wave", usage="<minimum_accounts> <join_window_minutes> <creation_distance_hours>")
    async def joinwatch_wave(self, ctx: commands.Context, minimum_accounts: int, join_window_minutes: int, creation_distance_hours: int) -> None:
        """Preview and explicitly confirm a historical wave"""
        return await joinwatch_commands.wave(self, ctx, minimum_accounts, join_window_minutes, creation_distance_hours)

    @joinwatch.command(usage="[channel|clear]")
    async def channel(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | discord.Thread | str | None = None,
    ) -> None:
        """Show, set, or clear the channel for young-account join alerts"""
        return await channel_routing.configure_single(self, ctx, "joinwatch", target)

    @joinwatch.group(name="alert", invoke_without_command=True)
    async def joinwatch_alert(self, ctx: commands.Context) -> None:
        """Configure joinwatch alert delivery"""
        return await self._send_group_overview(ctx, joinwatch_commands.config_joinwatch)

    @joinwatch_alert.command(name="toggle")
    async def joinwatch_alert_toggle(self, ctx: commands.Context, value: bool = None) -> None:
        """Enable or disable joinwatch alert messages"""
        return await joinwatch_commands.joinwatch_alert_toggle(self, ctx, value)

    @joinwatch.command(name="max_age")
    async def max_age(self, ctx: commands.Context, hours: int = None) -> None:
        """Set the maximum account age for joinwatch alerts"""
        return await joinwatch_commands.max_age(self, ctx, hours)

    @joinwatch.group(name="autorole", invoke_without_command=True)
    async def joinwatch_autorole(self, ctx: commands.Context) -> None:
        """Configure temporary roles for young accounts"""
        return await self._send_group_overview(ctx, joinwatch_commands.config_joinwatch)

    @joinwatch_autorole.command(name="toggle")
    async def joinwatch_autorole_toggle(self, ctx: commands.Context, value: bool = None) -> None:
        """Enable or disable joinwatch auto-role handling"""
        return await joinwatch_commands.joinwatch_autorole_toggle(self, ctx, value)

    @joinwatch_autorole.command(name="role", usage="[role|clear]")
    async def joinwatch_autorole_role(
        self, ctx: commands.Context, role: discord.Role | str | None = None
    ) -> None:
        """Show, set, or clear the temporary role for young accounts"""
        return await joinwatch_commands.joinwatch_autorole_role(self, ctx, role)

    @joinwatch_autorole.command(name="timer")
    async def joinwatch_autorole_timer(self, ctx: commands.Context, minutes: int = None) -> None:
        """Set how long the temporary role may remain"""
        return await joinwatch_commands.joinwatch_autorole_timer(self, ctx, minutes)

    @joinwatch_autorole.command(name="action")
    async def joinwatch_autorole_action(self, ctx: commands.Context, value: str = None) -> None:
        """Set the action when the temporary role is not removed in time"""
        return await joinwatch_commands.joinwatch_autorole_action(self, ctx, value)

    @joinwatch.command(name="bantimers")
    async def joinwatch_bantimers(self, ctx: commands.Context) -> None:
        """List shadowban timers and role holders without a timer in a private channel"""
        return await joinwatch_commands.joinwatch_bantimers(self, ctx)

    @joinwatch_autorole.group(name="randomize", invoke_without_command=True)
    async def joinwatch_autorole_randomize(self, ctx: commands.Context) -> None:
        """Configure randomized auto-role delay"""
        return await self._send_group_overview(ctx, joinwatch_commands.config_joinwatch)

    @joinwatch_autorole_randomize.command(name="toggle")
    async def joinwatch_autorole_randomize_toggle(
        self, ctx: commands.Context, value: bool = None
    ) -> None:
        """Enable or disable randomized auto-role delay"""
        return await joinwatch_commands.joinwatch_autorole_randomize_toggle(self, ctx, value)

    @joinwatch_autorole_randomize.command(name="min_time")
    async def joinwatch_autorole_randomize_min_time(
        self, ctx: commands.Context, minutes: int = None
    ) -> None:
        """Set the minimum randomized auto-role delay"""
        return await joinwatch_commands.joinwatch_autorole_randomize_min_time(
            self, ctx, minutes
        )

    @joinwatch_autorole_randomize.command(name="max_time")
    async def joinwatch_autorole_randomize_max_time(
        self, ctx: commands.Context, minutes: int = None
    ) -> None:
        """Set the maximum randomized auto-role delay"""
        return await joinwatch_commands.joinwatch_autorole_randomize_max_time(
            self, ctx, minutes
        )

    # ─── bait role sub-group ──────────────────────────────────────────

    @honeypot.group(name="bait_role", invoke_without_command=True)
    async def bait_role(self, ctx: commands.Context) -> None:
        """Configure the bait role trap"""
        return await self._send_group_overview(ctx, detection.config_bait)

    @bait_role.command(name="toggle")
    async def bait_toggle(self, ctx: commands.Context, value: bool = None) -> None:
        """Enable or disable bait role enforcement"""
        return await detection.bait_toggle(self, ctx, value)

    @bait_role.command(usage="[role|clear]")
    async def role(self, ctx: commands.Context, role: discord.Role | str | None = None) -> None:
        """Show, set, or clear the role that triggers bait role enforcement"""
        return await detection.role(self, ctx, role)

    @bait_role.command(name="action")
    async def bait_action(self, ctx: commands.Context, value: str = None) -> None:
        """Set the action for bait role enforcement"""
        return await detection.bait_action(self, ctx, value)

    @bait_role.command(name="channel", usage="[channel|clear]")
    async def bait_role_channel(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | discord.Thread | str | None = None,
    ) -> None:
        """Show, set, or clear the channel for bait role events"""
        return await channel_routing.configure_single(self, ctx, "bait_role", target)

    # ─── config dump ───────────────────────────────────────────────────

    @honeypot.group(name="config", invoke_without_command=True)
    async def config_dump(self, ctx: commands.Context) -> None:
        """Show current honeypot configuration by section"""
        return await diagnostics.config_dump(self, ctx, detection.config_all)

    @config_dump.command(name="honeypot")
    async def config_honeypot(self, ctx: commands.Context) -> None:
        """Show main honeypot detection settings"""
        return await detection.config_honeypot(self, ctx)

    @config_dump.command(name="channel")
    async def config_channel(self, ctx: commands.Context) -> None:
        """Show honeypot and log channel settings"""
        return await detection.config_channel(self, ctx)

    @config_dump.command(name="punishment")
    async def config_punishment(self, ctx: commands.Context) -> None:
        """Show review punishment settings"""
        return await detection.config_punishment(self, ctx)

    @config_dump.command(name="purge")
    async def config_purge(self, ctx: commands.Context) -> None:
        """Show message purge behavior"""
        return await detection.config_purge(self, ctx)

    @config_dump.command(name="imagescan")
    async def config_imagescan(self, ctx: commands.Context) -> None:
        """Show image detector settings"""
        return await imagescan.config_imagescan(self, ctx)

    @config_dump.command(name="spam")
    async def config_spam(self, ctx: commands.Context) -> None:
        """Show duplicate-message spam settings"""
        return await detection.config_spam(self, ctx)

    @config_dump.command(name="review")
    async def config_review(self, ctx: commands.Context) -> None:
        """Show moderator review settings"""
        return await detection.config_review(self, ctx)

    @config_dump.command(name="roles")
    async def config_roles(self, ctx: commands.Context) -> None:
        """Show honeypot whitelist role settings"""
        return await detection.config_roles(self, ctx)

    @config_dump.command(name="keywords")
    async def config_keywords(self, ctx: commands.Context) -> None:
        """Show honeypot keyword and attachment pattern counts"""
        return await detection.config_keywords(self, ctx)

    @config_dump.command(name="joinwatch")
    async def config_joinwatch(self, ctx: commands.Context) -> None:
        """Show joinwatch settings"""
        return await joinwatch_commands.config_joinwatch(self, ctx)

    @config_dump.command(name="bait_role")
    async def config_bait(self, ctx: commands.Context) -> None:
        """Show bait role trap settings"""
        return await detection.config_bait(self, ctx)

    @config_dump.command(name="stats")
    async def config_stats(self, ctx: commands.Context) -> None:
        """Show stored stat and pending timer counts"""
        return await detection.config_stats(self, ctx)

    @config_dump.command(name="all")
    async def config_all(self, ctx: commands.Context) -> None:
        """Show a compact summary of all honeypot settings"""
        return await detection.config_all(self, ctx)

    # ─── stats ────────────────────────────────────────────────────────

    @honeypot.command(name="modstats")
    async def honeypot_mod_stats(self, ctx: commands.Context) -> None:
        """Show detailed moderation statistics"""
        return await diagnostics.honeypot_mod_stats(self, ctx)

    @honeypot.group(name="stats", invoke_without_command=True)
    async def honeypot_stats_group(self, ctx: commands.Context) -> None:
        """Inspect public server safety statistics and publication settings"""
        return await self._send_group_overview(ctx)

    @honeypot_stats_group.command(name="show")
    async def honeypot_stats(self, ctx: commands.Context) -> None:
        """Show public server safety statistics"""
        return await diagnostics.honeypot_stats(self, ctx)

    @honeypot_stats_group.command(name="channel", usage="[channel|clear]")
    async def honeypot_stats_channel(
        self,
        ctx: commands.Context,
        target: discord.TextChannel | discord.Thread | str | None = None,
    ) -> None:
        """Show, set, or clear the destination for daily public Honeypot statistics"""
        return await channel_routing.configure_single(self, ctx, "daily_stats", target)

    @honeypot_stats_group.command(name="preview")
    @commands.has_permissions(manage_messages=True)
    async def honeypot_stats_preview(self, ctx: commands.Context) -> None:
        """Preview today's UTC report with real counts, including zero fields"""
        await ctx.send(embed=await daily_stats.build_preview_embed(self, ctx.guild), allowed_mentions=discord.AllowedMentions.none())

    @debug.command(name="resetstats")
    @commands.has_permissions(manage_messages=True)
    async def honeypot_reset_stats(self, ctx: commands.Context) -> None:
        """Reset stored honeypot statistics"""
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
    async def honeypot_doctor(self, ctx: commands.Context) -> None:
        """Check honeypot configuration and required permissions"""
        return await diagnostics.honeypot_doctor(self, ctx)
