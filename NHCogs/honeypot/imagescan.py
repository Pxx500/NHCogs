from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import shutil
import sqlite3
import tempfile
import typing
import zipfile
import zlib
from collections import Counter
from contextlib import ExitStack, closing
from copy import copy
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import discord
from redbot.core import commands
from redbot.core.utils.chat_formatting import box

from NHCogs.command_reply import channel_is_private, send_private_reply, send_reply
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as discord_text
from NHCogs.messages import with_problem_counts
from NHCogs.storage import finish_thread

from . import detection_runtime
from .detection_cases import ActionIntent, DetectionSignal
from .image_detector import (
    DETECTION_IMAGE_READ_MAX_BYTES,
    ImageSkippedError,
    image_hashes_from_bytes,
    match_image,
    read_sample_file,
)
from .imagescan_store import SampleCleanupPending, StagedSample
from .settings import (
    BOOL_OPTIONS,
    IMAGE_SCAN_DETECTOR_ACTION_OPTIONS,
    GuildSettings,
)

log = logging.getLogger("red.Honeypot")

IMAGE_SCAN_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif")
IMAGE_SCAN_MAX_ATTACHMENTS = 4
IMAGE_SCAN_ZIP_MAX_IMAGES = 1000
IMAGE_SCAN_ZIP_MAX_BYTES = 250 * 1024 * 1024
IMAGE_SCAN_EXPORT_MAX_ZIP_BYTES = 95 * 1024 * 1024
IMAGE_ATTACHMENT_EXTENSIONS = {
    ".avif",
    ".bmp",
    ".gif",
    ".jpeg",
    ".jpg",
    ".png",
    ".tif",
    ".tiff",
    ".webp",
}


def _imagescan_zip_chunks(root_dir: Path, zip_dir: Path, max_bytes: int) -> list[Path]:
    files = [path for path in root_dir.rglob("*") if path.is_file()]
    chunks: list[list[Path]] = [[]]
    chunk_sizes = [0]
    for path in sorted(files):
        size = path.stat().st_size
        if chunks[-1] and chunk_sizes[-1] + size > max_bytes:
            chunks.append([])
            chunk_sizes.append(0)
        chunks[-1].append(path)
        chunk_sizes[-1] += size
    width = max(3, len(str(len(chunks))))
    archives: list[Path] = []
    for index, chunk in enumerate(chunks, 1):
        archive = zip_dir / f"honeypot-imagescan-dump-{index:0{width}d}.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zip_file:
            for path in chunk:
                zip_file.write(path, path.relative_to(root_dir))
        archives.append(archive)
    return archives


def is_image_attachment(attachment: discord.Attachment) -> bool:
    content_type = (attachment.content_type or "").lower()
    if content_type.startswith("image/"):
        return True
    filename = attachment.filename.lower()
    return any(filename.endswith(extension) for extension in IMAGE_ATTACHMENT_EXTENSIONS)


def plan_imagescan_event_cache_cleanup(
    files_root: Path,
    guild_id: int,
    *,
    delete: bool = False,
) -> dict[str, int]:
    guild_root = files_root / str(guild_id)
    plan = {
        "event_dirs": 0,
        "deleted_event_dirs": 0,
        "files": 0,
        "bytes": 0,
    }
    if not guild_root.exists():
        return plan
    for child in guild_root.iterdir():
        if child.name == "samples" or not child.is_dir():
            continue
        files = [path for path in child.rglob("*") if path.is_file()]
        plan["event_dirs"] += 1
        plan["files"] += len(files)
        plan["bytes"] += sum(path.stat().st_size for path in files)
        if delete:
            shutil.rmtree(child, ignore_errors=True)
            if not child.exists():
                plan["deleted_event_dirs"] += 1
    return plan


def match_imagescan_sample_identifier(
    rows: list[dict[str, typing.Any]],
    identifier: str,
) -> dict[str, typing.Any] | None:
    identifier = identifier.strip()
    if not identifier:
        return None
    exact = [
        row
        for row in rows
        if str(row.get("sample_id")) == identifier or str(row.get("sha256")) == identifier
    ]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        return None
    prefix = [row for row in rows if str(row.get("sha256", "")).startswith(identifier)]
    return prefix[0] if len(prefix) == 1 else None


def is_imagescan_sample_path_safe(files_root: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(files_root.resolve())
        return True
    except (OSError, ValueError):
        return False


def summarize_imagescan_sample_storage(rows: list[dict[str, typing.Any]]) -> dict[str, int]:
    stats = {
        "active_with_file": 0,
        "active_without_file": 0,
        "file_bytes": 0,
    }
    for row in rows:
        if not int(row.get("active", 0)):
            continue
        file_path = row.get("file_path")
        if file_path:
            stats["active_with_file"] += 1
            stats["file_bytes"] += int(row.get("file_size_bytes") or 0)
        else:
            stats["active_without_file"] += 1
    return stats


def _imagescan_is_image_attachment(attachment: discord.Attachment) -> bool:
    content_type = (attachment.content_type or "").lower()
    if content_type.startswith("image/"):
        return True
    filename = (attachment.filename or "").lower()
    return filename.endswith(IMAGE_SCAN_EXTENSIONS)


def _imagescan_safe_filename(filename: str | None, index: int) -> str:
    fallback = f"image-{index}.jpg"
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", filename or fallback).strip("._")
    return safe or fallback


async def _init_imagescan_store(cog) -> None:
    await asyncio.to_thread(cog._imagescan_store.initialize)


async def _imagescan_model_state(
    cog, guild_id: int, configured_threshold: int, *, force: bool = False
) -> dict[str, typing.Any]:
    async with cog._imagescan_db_lock:
        return await finish_thread(
            cog._imagescan_store.verify,
            guild_id,
            configured_threshold,
            force,
        )


async def _imagescan_profile(cog, guild_id: int) -> dict[str, int]:
    async with cog._imagescan_db_lock:
        await cog._imagescan_store.flush()
        return await asyncio.to_thread(cog._imagescan_store.profile, guild_id)


async def _imagescan_increment_profile(cog, guild_id: int, increments: dict[str, int]) -> None:
    async with cog._imagescan_db_lock:
        await cog._imagescan_store.record_profile(guild_id, increments)


async def _imagescan_sample_rows(cog, guild_id: int, include_inactive: bool = False) -> list[dict[str, typing.Any]]:
    async with cog._imagescan_db_lock:
        return await asyncio.to_thread(
            cog._imagescan_store.rows,
            guild_id,
            include_inactive,
        )


async def _imagescan_update_sample_file(
    cog,
    guild_id: int,
    sample_id: str,
    file_path: str | None,
    file_size: int,
) -> None:
    async with cog._imagescan_db_lock:
        await finish_thread(
            cog._imagescan_store.update_file,
            guild_id,
            sample_id,
            file_path,
            file_size,
        )


class SampleBatch:
    """Stage files outside the database lock, then validate and publish them together."""

    def __init__(self, cog, guild_id: int, moderator_id: int | None):
        self._store = cog._imagescan_store
        self._db_lock = cog._imagescan_db_lock
        self._directory = cog._imagescan_files_path / str(guild_id) / "samples"
        self.guild_id = guild_id
        self.moderator_id = moderator_id
        self._staged: list[StagedSample] = []
        self._by_digest: dict[bytes, StagedSample] = {}
        self._cleanup = ExitStack()

    async def __aenter__(self) -> SampleBatch:
        return self

    async def __aexit__(self, *exc_info) -> None:
        await finish_thread(self._cleanup.close)

    def _stage(
        self,
        data: bytes,
        filename: str,
        decision: str,
        source: str,
        origin: typing.Literal["upload", "import"] | tuple[int, int, int],
    ) -> None:
        # Reuse the file but let the store classify every decision against the active set
        key = sha256(data).digest()
        previous = self._by_digest.get(key)
        if previous is not None:
            original, temporary = previous
            self._staged.append(({**original, "decision": decision}, temporary))
            return
        hashes = image_hashes_from_bytes(data)
        digest = hashes["sha256"]
        if isinstance(origin, tuple):
            message_id, channel_id, index = origin
            folder = str(message_id)
            sample_id = f"{message_id}-{index}-{uuid4().hex}"
            prefix = f"{index:03d}-"
        else:
            message_id = channel_id = None
            index = 1
            folder = "uploads" if origin == "upload" else "imports"
            # Identical images can recur across guilds or after a sample was retired
            sample_id = f"{origin}-{uuid4().hex}"
            prefix = ""
        safe_name = _imagescan_safe_filename(filename, index)
        directory = self._directory / folder
        directory.mkdir(parents=True, exist_ok=True)
        # Keep long source filenames from exceeding local path limits.
        path = directory / f"{prefix}{digest[:12]}-{safe_name[-64:]}"
        temporary = directory / f".sample-{uuid4().hex}.tmp"
        self._cleanup.callback(temporary.unlink, missing_ok=True)
        temporary.write_bytes(data)
        sample = {
            "sample_id": sample_id,
            "guild_id": str(self.guild_id),
            "decision": decision,
            **hashes,
            "source_message_id": str(message_id) if message_id is not None else None,
            "source_channel_id": str(channel_id) if channel_id is not None else None,
            "source_jump_url": source,
            "file_path": str(path),
            "file_size_bytes": len(data),
            "created_at": int(datetime.now(timezone.utc).timestamp()),
            "moderator_id": str(self.moderator_id) if self.moderator_id is not None else None,
        }
        staged = (sample, temporary)
        self._by_digest[key] = staged
        self._staged.append(staged)

    async def add_file(self, source_path: Path, decision: str) -> None:
        data = await finish_thread(read_sample_file, source_path, DETECTION_IMAGE_READ_MAX_BYTES)
        await finish_thread(
            self._stage, data, source_path.name, decision, source_path.as_posix(), "import",
        )

    async def add_upload(self, data: bytes, filename: str, source: str) -> bool:
        try:
            await finish_thread(
                self._stage, data, filename, "true_positive", source, "upload",
            )
        except Exception:
            log.debug("Failed to prepare imagescan import item %s", filename, exc_info=True)
            return False
        return True

    async def add_attachment(
        self, message: discord.Message, attachment: discord.Attachment, index: int
    ) -> bool:
        try:
            data = await detection_runtime.read_attachment_bounded(
                attachment, DETECTION_IMAGE_READ_MAX_BYTES
            )
            await finish_thread(
                self._stage, data, attachment.filename, "true_positive", message.jump_url,
                (message.id, message.channel.id, index),
            )
        except Exception:
            log.debug("Failed to prepare imagescan attachment %s", attachment.filename, exc_info=True)
            return False
        return True

    async def publish(self, *, require_all: bool = False) -> Counter[str]:
        if not self._staged:
            return Counter()
        try:
            async with self._db_lock:
                return await finish_thread(
                    self._store.publish_samples, self.guild_id, self._staged, require_all
                )
        except (OSError, sqlite3.Error):
            if require_all:
                raise
            log.debug("Failed to publish imagescan samples", exc_info=True)
            return Counter(error=len(self._staged))


async def _imagescan_export_rows(cog, guild_id: int) -> list[dict[str, typing.Any]]:
    async with cog._imagescan_db_lock:
        return await asyncio.to_thread(cog._imagescan_store.export_rows, guild_id)


async def _imagescan_create_dump_archives(cog, guild_id: int) -> tuple[Path, list[Path]]:
    temp_root = None

    def prepare_directory() -> Path:
        nonlocal temp_root
        temp_root = Path(tempfile.mkdtemp(prefix="honeypot-imagescan-dump-"))
        (temp_root / "data").mkdir()
        return temp_root

    try:
        root = await finish_thread(prepare_directory)
        async with cog._imagescan_db_lock:
            await cog._imagescan_store.flush()
            rows, samples = await finish_thread(
                cog._imagescan_store.export_guild_snapshot,
                guild_id,
                root / "data" / "imagescan.sqlite",
            )
        archives = await finish_thread(
            _build_imagescan_archives,
            root,
            cog._imagescan_files_path / str(guild_id),
            guild_id,
            rows,
            samples,
        )
        return root, archives
    except BaseException:
        if temp_root is not None:
            await finish_thread(shutil.rmtree, temp_root, True)
        raise


def _copy_imagescan_file(
    source: Path, guild_root: Path, destination: Path, *, sample: bool
) -> Path | None:
    try:
        source = source.resolve()
        relative = source.relative_to(guild_root)
    except (OSError, ValueError):
        return None
    if (
        (not sample and relative.is_relative_to("samples"))
        or source.match(".sample-*.tmp")
        or source.match(".remove-*.tmp")
    ):
        return None
    target = destination / relative
    if target.is_file():
        return target
    if not source.is_file():
        return None
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copyfile(source, target)
    except FileNotFoundError:
        # A moderator can remove a file after the database snapshot
        return None
    return target


def _build_imagescan_archives(
    root: Path,
    source_files_root: Path,
    guild_id: int,
    rows: list[dict[str, typing.Any]],
    samples: list[dict[str, typing.Any]],
) -> list[Path]:
    data_root = root / "data"
    zip_root = root / "zips"
    files_root = data_root / "files" / str(guild_id)
    source_files_root = source_files_root.resolve()
    zip_root.mkdir()
    with (data_root / "imagescan.jsonl").open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            for entry in row["files"]:
                _copy_imagescan_file(Path(entry["path"]), source_files_root, files_root, sample=False)
    if source_files_root.exists():
        # Event directories can include files without database rows. Samples require a snapshot row.
        for event in source_files_root.iterdir():
            if event.name == "samples" or not event.is_dir():
                continue
            for source in event.rglob("*"):
                _copy_imagescan_file(source, source_files_root, files_root, sample=False)
    with (data_root / "samples.jsonl").open("w", encoding="utf-8") as handle:
        for sample in samples:
            created_at = int(sample["created_at"])
            archive_path = None
            if sample.get("file_path"):
                copied = _copy_imagescan_file(
                    Path(sample["file_path"]), source_files_root, files_root, sample=True
                )
                if copied is not None:
                    archive_path = copied.relative_to(data_root).as_posix()
            exported = dict(sample)
            exported["created_at_iso"] = datetime.fromtimestamp(
                created_at, timezone.utc
            ).isoformat().replace("+00:00", "Z")
            exported["file"] = archive_path
            exported["active"] = bool(exported["active"])
            exported.pop("file_path", None)
            handle.write(json.dumps(exported, ensure_ascii=False) + "\n")
    return _imagescan_zip_chunks(data_root, zip_root, IMAGE_SCAN_EXPORT_MAX_ZIP_BYTES)


async def _initial_image_signal(
    cog,
    message: discord.Message,
    guild_settings: GuildSettings,
    *,
    action_override: ActionIntent | None = None,
) -> DetectionSignal | None:
    if not guild_settings.imagescan_detector_enabled:
        return None
    image_count = sum(
        1 for attachment in message.attachments if is_image_attachment(attachment)
    )
    if not image_count:
        return None
    decision_started = perf_counter()
    profile = {
        "messages_scanned": 1,
        "messages_with_images": 1,
        "images_considered": min(image_count, IMAGE_SCAN_MAX_ATTACHMENTS),
        "images_ignored_over_limit": max(
            0, image_count - IMAGE_SCAN_MAX_ATTACHMENTS
        ),
    }
    state = await cog._imagescan_model_state(
        message.guild.id, guild_settings.imagescan_detector_threshold
    )
    if not state["valid"] or not state["sample_count_tp"]:
        await cog._imagescan_increment_profile(message.guild.id, profile)
        return None
    matches: list[dict[str, object]] = []
    scans = await cog._scan_image_attachments(
        message,
        state["samples"],
        int(state["effective_threshold"]),
        limit=IMAGE_SCAN_MAX_ATTACHMENTS,
        stop_after_match=True,
        batch_key=(message.guild.id, message.id),
    )
    successful_scans = [scan for scan in scans if scan["error"] is None]
    for stage in ("download", "hash", "compare"):
        profile[f"{stage}_ms_total"] = sum(
            int(scan[f"{stage}_ms"]) for scan in successful_scans
        )
        profile[f"{stage}_ms_count"] = len(successful_scans)
    profile["decision_ms_total"] = int(
        (perf_counter() - decision_started) * 1000
    )
    profile["decision_ms_count"] = 1
    for scan in scans:
        if scan["error"] is not None:
            log.debug(
                "Failed to scan initial imagescan attachment %s",
                scan["attachment"].filename,
            )
            continue
        result = scan["result"]
        if not result["matched"]:
            continue
        matches.append(
            {
                "position": scan["image_position"],
                "filename": scan["attachment"].filename,
                "hash_diff": result.get("score"),
                "threshold": result.get("threshold"),
                "exact_decision": result.get("exact_decision"),
            }
        )
        if result.get("exact_decision") == "true_positive":
            profile["exact_tp_hits"] = profile.get("exact_tp_hits", 0) + 1
        else:
            profile["flagged_tp_hits"] = profile.get("flagged_tp_hits", 0) + 1
    await cog._imagescan_increment_profile(message.guild.id, profile)
    if not matches:
        cog._initial_image_scan_batches.pop((message.guild.id, message.id), None)
        return None
    return DetectionSignal(
        detector="image",
        reason=discord_text("honeypot_media.image_scan.initial_image_scan_matched_known_suspicious_content"),
        action=(
            action_override
            if action_override is not None
            else cog._signal_action(
                guild_settings.imagescan_detector_action.value,
                IMAGE_SCAN_DETECTOR_ACTION_OPTIONS,
            )
        ),
        decisive=True,
        metadata={"matches": tuple(matches)},
    )


async def _scan_image_attachments(
    cog,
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
    captures = {capture.position: capture for capture in capture_results}
    candidates = []
    image_position = 0
    for position, attachment in enumerate(message.attachments):
        if position in skip_positions:
            continue
        if not is_image_attachment(attachment):
            continue
        image_position += 1
        if limit is not None and image_position > limit:
            break
        candidates.append((position, image_position, attachment))

    async def scan_one(position, image_position, attachment):
        try:
            download_started = perf_counter()
            capture = captures.get(position)
            if capture is not None and capture.path is not None:
                data = await asyncio.wait_for(
                    asyncio.to_thread(
                        detection_runtime.read_file_bounded,
                        capture.path,
                        DETECTION_IMAGE_READ_MAX_BYTES,
                    ),
                    timeout=detection_runtime.DETECTION_ATTACHMENT_TIMEOUT_SECONDS,
                )
            elif capture is not None:
                raise RuntimeError(capture.error or discord_text("honeypot_media.image_scan.attachment_capture_is_unavailable"))
            else:
                data = await asyncio.wait_for(
                    detection_runtime.read_attachment_bounded(
                        attachment, DETECTION_IMAGE_READ_MAX_BYTES
                    ),
                    timeout=detection_runtime.DETECTION_ATTACHMENT_TIMEOUT_SECONDS,
                )
            download_ms = (perf_counter() - download_started) * 1000
            hash_started = perf_counter()
            hashes = await asyncio.to_thread(image_hashes_from_bytes, data)
            hash_ms = (perf_counter() - hash_started) * 1000
            compare_started = perf_counter()
            result = await asyncio.to_thread(match_image, hashes, samples, threshold)
            compare_ms = (perf_counter() - compare_started) * 1000
            error = None
            skipped = False
        except Exception as exception:
            hashes = {}
            result = {}
            skipped = isinstance(
                exception, (ImageSkippedError, detection_runtime.AttachmentTooLargeError)
            )
            error = f"{type(exception).__name__}: {exception}"[:512]
            download_ms = 0.0
            hash_ms = 0.0
            compare_ms = 0.0
        return {
            "position": position,
            "image_position": image_position,
            "attachment": attachment,
            "hashes": hashes,
            "result": result,
            "error": error,
            "skipped": skipped,
            "data": data if error is None else None,
            "download_ms": download_ms,
            "hash_ms": hash_ms,
            "compare_ms": compare_ms,
        }

    if stop_after_match:
        if getattr(cog, "_unloading", False):
            return ()
        tasks = {
            position: asyncio.create_task(
                scan_one(position, image_position, attachment)
            )
            for position, image_position, attachment in candidates
        }
        cog._initial_image_scan_tasks.update(tasks.values())
        if batch_key is not None:
            cog._initial_image_scan_batches[batch_key] = tasks
        for task in tasks.values():
            task.add_done_callback(cog._initial_image_scan_tasks.discard)
        scans = []
        try:
            for completed in asyncio.as_completed(tasks.values()):
                scan = await completed
                scans.append(scan)
                if scan["error"] is None and scan["result"].get("matched"):
                    return tuple(scans)
        except BaseException:
            for task in tasks.values():
                task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)
            raise
        return tuple(scans)

    return tuple(
        [
            await scan_one(position, image_position, attachment)
            for position, image_position, attachment in candidates
        ]
    )


async def _scan_all_case_message_images(
    cog,
    message: discord.Message,
    guild_settings: GuildSettings,
    case_id: str,
    sequence: int,
    *,
    capture_results: tuple[detection_runtime.CaptureResult, ...],
) -> None:
    await cog._scan_case_message_images(
        message.guild.id,
        tuple(message.attachments),
        guild_settings,
        case_id,
        sequence,
        capture_results,
        initial_scan_key=(message.guild.id, message.id),
    )


async def _scan_case_message_images(
    cog,
    guild_id: int,
    attachments: tuple,
    guild_settings: GuildSettings,
    *,
    case_id: str,
    sequence: int,
    capture_results: tuple[detection_runtime.CaptureResult, ...],
    initial_scan_key: tuple[int, int] | None = None,
) -> None:
    if not attachments:
        return
    try:
        model = await cog._imagescan_model_state(
            guild_id,
            guild_settings.imagescan_detector_threshold,
        )
    except Exception as error:
        bounded = f"{type(error).__name__}: {error}"[:512]
        for position, attachment in enumerate(attachments):
            if is_image_attachment(attachment):
                await asyncio.to_thread(
                    cog._case_store.update_attachment_scan,
                    case_id, sequence, position, None, None,
                    match_metadata={}, error=bounded,
                )
        await cog._record_operational_failure(
            guild_id,
            "image_scan_setup",
            bounded,
            case_id=case_id,
        )
        return
    reused_scans = ()
    if initial_scan_key is not None:
        initial_tasks = cog._initial_image_scan_batches.pop(initial_scan_key, ())
        if initial_tasks:
            reused_scans = tuple(
                scan
                for scan in await asyncio.gather(*initial_tasks.values())
                if scan["error"] is None
            )
    reused_positions = frozenset(scan["position"] for scan in reused_scans)
    new_scans = await cog._scan_image_attachments(
        type("PersistedDetectionMessage", (), {"attachments": attachments})(),
        model["samples"],
        model["effective_threshold"],
        capture_results=capture_results,
        skip_positions=reused_positions,
    )
    scans = tuple(sorted(reused_scans + new_scans, key=lambda item: item["position"]))
    unavailable_capture_positions = {
        capture.position
        for capture in capture_results
        if capture.status is not detection_runtime.CaptureStatus.CAPTURED
    }
    failed_scans = tuple(
        scan
        for scan in scans
        if scan["error"] is not None
        and not scan["skipped"]
        and scan["position"] not in unavailable_capture_positions
    )
    for scan in scans:
        position = scan["position"]
        if scan["error"] is None:
            hashes = scan["hashes"]
            await asyncio.to_thread(
                cog._case_store.update_attachment_scan,
                case_id,
                sequence,
                position,
                hashes.get("sha256"),
                hashes.get("phash"),
                match_metadata=scan["result"],
                error=None,
            )
        else:
            await asyncio.to_thread(
                cog._case_store.update_attachment_scan,
                case_id,
                sequence,
                position,
                None,
                None,
                match_metadata={},
                error=scan["error"],
            )
    if failed_scans:
        details = "; ".join(
            discord_text("honeypot_media.image_scan.scan_attachment_error", position=scan["position"] + 1, error=scan["error"])
            for scan in failed_scans[:3]
        )
        await cog._record_operational_failure(
            guild_id,
            "image_scan",
            discord_text("honeypot_media.image_scan.scan_attachment_errors", count=len(failed_scans), details=details)[:512],
            case_id=case_id,
        )


async def imagescan_add(cog, ctx: commands.Context) -> None:
    reference = getattr(ctx.message, "reference", None)
    if reference is None or reference.message_id is None:
        await send_reply(ctx, discord_text("honeypot_media.image_scan.please_reply_to_an_offending_message"))
        return
    target = reference.resolved
    if not isinstance(target, discord.Message):
        try:
            target = await for_bot(ctx.bot).run(Priority.REPLY, ctx.channel.fetch_message, reference.message_id)
        except (discord.HTTPException, discord.NotFound, discord.Forbidden):
            await send_reply(ctx, discord_text("honeypot_media.image_scan.i_couldn_t_fetch_the_replied_message"))
            return
    attachments = [
        attachment
        for attachment in target.attachments
        if _imagescan_is_image_attachment(attachment)
    ][:IMAGE_SCAN_MAX_ATTACHMENTS]
    if not attachments:
        await send_reply(ctx, discord_text("honeypot_media.image_scan.no_images_found"))
        return
    errors = 0
    async with SampleBatch(cog, ctx.guild.id, ctx.author.id) as batch:
        for index, attachment in enumerate(attachments, 1):
            if not await batch.add_attachment(target, attachment, index):
                errors += 1
        counts = await batch.publish()
    if counts["overlap"]:
        await send_reply(ctx, discord_text("honeypot_media.image_scan.rejected_tp_fp_overlap_model_unchanged"))
        return
    inserted = counts["inserted"]
    duplicates = counts["duplicate"]
    conflicts = counts["conflict"]
    errors += counts["error"]
    parts = []
    if inserted:
        parts.append(discord_text("honeypot_media.image_scan.added", count=inserted))
    if duplicates:
        parts.append(discord_text("honeypot_media.image_scan.already_known", count=duplicates))
    if conflicts:
        parts.append(discord_text("honeypot_media.image_scan.conflict", count=conflicts))
    if errors:
        parts.append(discord_text("honeypot_media.image_scan.failed_2", count=errors))
    await send_reply(ctx, discord_text("honeypot_media.image_scan.imagescan_add", result=", ".join(parts) or discord_text("honeypot_media.image_scan.no_changes")))


def _delete_imagescan_sample_file(path: Path) -> bool:
    """Delete a sample file when it is present and report whether it was removed."""
    if not path.exists():
        return False
    path.unlink()
    return True


async def imagescan_dropfile(cog, ctx: commands.Context, identifier: str) -> None:
    rows = await _imagescan_sample_rows(cog, ctx.guild.id)
    sample = match_imagescan_sample_identifier(rows, identifier)
    if sample is None:
        await send_reply(ctx, discord_text("honeypot_media.image_scan.no_unique_active_image_sample_matched", identifier=identifier))
        return
    file_path = sample.get("file_path")
    deleted = False
    if file_path:
        path = Path(str(file_path))
        if not await asyncio.to_thread(is_imagescan_sample_path_safe, cog._imagescan_files_path, path):
            await send_reply(ctx, discord_text("honeypot_media.image_scan.refused_to_touch_a_file_outside_image"))
            return
        try:
            deleted = await asyncio.to_thread(_delete_imagescan_sample_file, path)
        except OSError:
            await send_reply(ctx, discord_text("honeypot_media.image_scan.failed_to_delete_sample_file"))
            return
    await _imagescan_update_sample_file(cog, ctx.guild.id, str(sample["sample_id"]), None, 0)
    await send_reply(ctx,
        discord_text("honeypot_media.image_scan.sample_file_dropped_file_deleted_hash_retained",
            sample_id=sample["sample_id"],
            sha=str(sample["sha256"])[:12],
            deleted=str(deleted).lower(),
        )
    )


async def imagescan_remove(cog, ctx: commands.Context, identifier: str) -> None:
    rows = await _imagescan_sample_rows(cog, ctx.guild.id)
    sample = match_imagescan_sample_identifier(rows, identifier)
    if sample is None:
        await send_reply(ctx, discord_text("honeypot_media.image_scan.no_unique_active_image_sample_matched", identifier=identifier))
        return
    file_path = sample.get("file_path")
    path = Path(str(file_path)) if file_path else None
    if path and not await asyncio.to_thread(is_imagescan_sample_path_safe, cog._imagescan_files_path, path):
        await send_reply(ctx, discord_text("honeypot_media.image_scan.refused_to_touch_a_file_outside_image"))
        return
    try:
        async with cog._imagescan_db_lock:
            deleted_file = path is not None and await asyncio.to_thread(path.exists)
            removed = await finish_thread(cog._imagescan_store.delete, ctx.guild.id, str(sample["sample_id"]), path)
    except SampleCleanupPending:
        await send_reply(ctx, discord_text("honeypot_media.image_scan.sample_removed_cleanup_pending"))
        return
    except OSError:
        await send_reply(ctx, discord_text("honeypot_media.image_scan.failed_to_delete_sample_file"))
        return
    if not removed:
        await send_reply(ctx, discord_text("honeypot_media.image_scan.rejected_tp_fp_overlap_model_unchanged"))
        return
    raw_config = await cog.config.guild(ctx.guild).all()
    guild_settings = GuildSettings.from_mapping(raw_config)
    state = await cog._imagescan_model_state(
        ctx.guild.id,
        guild_settings.imagescan_detector_threshold,
    )
    sample_id = sample["sample_id"]
    sha = str(sample["sha256"])[:12]
    deleted = str(deleted_file).lower()
    if state["valid"]:
        reply = discord_text(
            "honeypot_media.image_scan.sample_removed_file_deleted_effective_threshold",
            sample_id=sample_id, sha=sha, deleted=deleted, threshold=state["effective_threshold"],
        )
    else:
        reply = discord_text(
            "honeypot_media.image_scan.sample_removed_still_overlapping",
            sample_id=sample_id, sha=sha, deleted=deleted,
        )
    await send_reply(ctx, reply)


async def imagescan_detector_toggle(cog, ctx: commands.Context, value: bool = None) -> None:
    if value is None:
        v = await cog.config.guild(ctx.guild).imagescan_detector_enabled()
        await send_reply(ctx,
            discord_text("honeypot_media.image_scan.current_choices",
                value=str(v).lower(),
                options=cog._format_options(BOOL_OPTIONS),
            )
        )
        return
    await cog.config.guild(ctx.guild).imagescan_detector_enabled.set(value)
    await send_reply(ctx, discord_text("honeypot_media.image_scan.image_detector_enabled_set_to", value=value))


async def imagescan_detector_action(cog, ctx: commands.Context, value: str = None) -> None:
    if value is None:
        v = await cog.config.guild(ctx.guild).imagescan_detector_action()
        await send_reply(ctx,
            discord_text("honeypot_media.image_scan.current_choices",
                value=v,
                options=cog._format_options(IMAGE_SCAN_DETECTOR_ACTION_OPTIONS),
            )
        )
        return
    if value not in IMAGE_SCAN_DETECTOR_ACTION_OPTIONS:
        await send_reply(ctx,
            discord_text("honeypot_media.image_scan.choose_one_of",
                options=cog._format_options(IMAGE_SCAN_DETECTOR_ACTION_OPTIONS),
            )
        )
        return
    await cog.config.guild(ctx.guild).imagescan_detector_action.set(value)
    await send_reply(ctx, discord_text("honeypot_media.image_scan.image_detector_action_set_to", value=value))


async def imagescan_detector_threshold(cog, ctx: commands.Context, value: int = None) -> None:
    if value is None:
        raw_config = await cog.config.guild(ctx.guild).all()
        guild_settings = GuildSettings.from_mapping(raw_config)
        state = await cog._imagescan_model_state(
            ctx.guild.id,
            guild_settings.imagescan_detector_threshold,
        )
        await send_reply(ctx,
            discord_text("honeypot_media.image_scan.threshold_effective_2",
                configured=state["configured_threshold"],
                effective=state["effective_threshold"],
            )
        )
        return
    if value < 0 or value > 100:
        await send_reply(ctx, discord_text("honeypot_media.image_scan.threshold_must_be_between_0_and_100"))
        return
    await cog.config.guild(ctx.guild).imagescan_detector_threshold.set(value)
    await cog._imagescan_model_state(ctx.guild.id, value)
    await send_reply(ctx, discord_text("honeypot_media.image_scan.image_detector_threshold_set_to", value=value))


async def imagescan_model_rebuild(cog, ctx: commands.Context) -> None:
    raw_config = await cog.config.guild(ctx.guild).all()
    guild_settings = GuildSettings.from_mapping(raw_config)
    state = await _imagescan_model_state(
        cog, ctx.guild.id, guild_settings.imagescan_detector_threshold, force=True,
    )
    if not state["valid"]:
        await send_reply(ctx, discord_text("honeypot_media.image_scan.rejected_tp_fp_overlap_model_unchanged"))
        return
    await send_reply(ctx,
        discord_text("honeypot_media.image_scan.model_rebuilt_effective_threshold",
            threshold=state["effective_threshold"],
        )
    )


async def imagescan_status(cog, ctx: commands.Context) -> None:
    raw_config = await cog.config.guild(ctx.guild).all()
    guild_settings = GuildSettings.from_mapping(raw_config)
    state = await cog._imagescan_model_state(
        ctx.guild.id,
        guild_settings.imagescan_detector_threshold,
    )
    profile = await cog._imagescan_profile(ctx.guild.id)
    total_samples = int(state["sample_count_tp"]) + int(state["sample_count_fp"])
    sample_rows = await _imagescan_sample_rows(cog, ctx.guild.id)
    storage = summarize_imagescan_sample_storage(sample_rows)

    def avg(total_key: str, count_key: str) -> int:
        count = profile.get(count_key, 0)
        return int(profile.get(total_key, 0) / count) if count else 0

    lines = [
        discord_text("honeypot_media.image_scan.enabled", bool_setting=cog._format_bool_setting(guild_settings.imagescan_detector_enabled)),
        discord_text("honeypot_media.image_scan.action", imagescan_detector_action_value=guild_settings.imagescan_detector_action.value),
        discord_text("honeypot_media.image_scan.threshold_effective", configured_threshold=state['configured_threshold'], effective_threshold=state['effective_threshold']),
        discord_text("honeypot_media.image_scan.samples_tp_fp_total", sample_count_tp=state['sample_count_tp'], sample_count_fp=state['sample_count_fp'], total_samples=total_samples),
        (
            discord_text("honeypot_media.image_scan.sample_files_stored_hash_only", active_with_file=storage['active_with_file'], active_without_file=storage['active_without_file'])
        ),
        discord_text("honeypot_media.image_scan.sample_storage", bytes=cog._format_bytes(storage['file_bytes'])),
        (
            discord_text("honeypot_media.image_scan.scanned_messages_images_considered_images_ignored_over", messages_scanned=profile.get('messages_scanned', 0), images_considered=profile.get('images_considered', 0), images_ignored_over_limit=profile.get('images_ignored_over_limit', 0))
        ),
        discord_text("honeypot_media.image_scan.hits_exact_tp_flagged_tp", exact_tp_hits=profile.get('exact_tp_hits', 0), flagged_tp_hits=profile.get('flagged_tp_hits', 0)),
        discord_text("honeypot_media.image_scan.decision_latency_avg_ms", avg=avg('decision_ms_total', 'decision_ms_count')),
        (
            discord_text("honeypot_media.image_scan.download_hash_compare_avg_ms", avg=avg('download_ms_total', 'download_ms_count'), avg_2=avg('hash_ms_total', 'hash_ms_count'), avg_3=avg('compare_ms_total', 'compare_ms_count'))
        ),
    ]
    await send_reply(ctx, discord_text("honeypot_media.image_scan.image_scan_status") + box("\n".join(lines)))


def _open_dump_file(stack: ExitStack, archive: Path) -> discord.File:
    return stack.enter_context(closing(discord.File(archive)))


async def imagescan_dump(cog, ctx: commands.Context) -> None:
    if not channel_is_private(ctx.guild, ctx.channel):
        raise commands.UserFeedbackCheckFailure(discord_text("shared.operational_support.private_only"))
    temp_root: Path | None = None
    try:
        temp_root, archives = await _imagescan_create_dump_archives(cog, ctx.guild.id)
        if not archives:
            await send_private_reply(ctx, discord_text("honeypot_media.image_scan.no_image_scan_dump_files_were_created"))
            return
        await send_private_reply(ctx, discord_text("honeypot_media.image_scan.image_scan_dump_created_sending_file_s", count=len(archives)))
        for archive in archives:
            with ExitStack() as stack:
                attachment = await finish_thread(_open_dump_file, stack, archive)
                await send_private_reply(ctx, file=attachment)
    finally:
        if temp_root is not None:
            await finish_thread(shutil.rmtree, temp_root, True)


def _read_zip_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes | None:
    """Bound decompression to the bytes reserved by the importer, even on failure."""
    if not 0 < info.file_size <= DETECTION_IMAGE_READ_MAX_BYTES:
        return None
    if info.compress_type == zipfile.ZIP_STORED:
        if info.compress_size != info.file_size:
            raise zipfile.BadZipFile("Inconsistent stored image size")
        return archive.read(info)
    if info.compress_type != zipfile.ZIP_DEFLATED:
        return None

    # ZipExtFile can inflate more than it returns. Use its header and extent
    # checks, then apply the output limit directly to the raw Deflate stream.
    raw = copy(info)
    raw.compress_type = zipfile.ZIP_STORED
    raw.file_size = info.compress_size
    raw.CRC = None  # The original checksum covers the decoded image
    decoder = zlib.decompressobj(-zlib.MAX_WBITS)
    output = decoder.decompress(archive.read(raw), info.file_size)
    if (not decoder.eof or decoder.unused_data or len(output) != info.file_size
            or zlib.crc32(output) != info.CRC):
        raise zipfile.BadZipFile("Incomplete or corrupt image")
    return output


async def imagescan_import_tp_zip(cog, ctx: commands.Context) -> None:
    attachments = list(ctx.message.attachments)
    reference = getattr(ctx.message, "reference", None)
    if not attachments and reference is not None and reference.message_id is not None:
        target = reference.resolved
        if not isinstance(target, discord.Message):
            try:
                target = await for_bot(ctx.bot).run(Priority.REPLY, ctx.channel.fetch_message, reference.message_id)
            except (discord.HTTPException, discord.NotFound, discord.Forbidden):
                target = None
        if isinstance(target, discord.Message):
            attachments = list(target.attachments)
    zip_attachments = [
        attachment
        for attachment in attachments
        if (attachment.filename or "").lower().endswith(".zip")
    ]
    if not zip_attachments:
        await send_reply(ctx, discord_text("honeypot_media.image_scan.attach_a_zip_file_or_reply_to"))
        return
    progress = await send_reply(ctx, discord_text("honeypot_media.image_scan.importing_zip_file_s"))
    errors = skipped = over_limit = 0
    remaining_bytes = IMAGE_SCAN_ZIP_MAX_BYTES
    remaining_images = IMAGE_SCAN_ZIP_MAX_IMAGES
    error_notes: list[str] = []
    processed = 0
    async with SampleBatch(cog, ctx.guild.id, ctx.author.id) as batch:
        for attachment in zip_attachments:
            attachment_name = attachment.filename or "attachment.zip"
            try:
                archive_data = await attachment.read()
            except (discord.HTTPException, discord.Forbidden, discord.NotFound, TypeError) as primary_exc:
                try:
                    archive_data = await attachment.read(use_cached=True)
                except (discord.HTTPException, discord.Forbidden, discord.NotFound, TypeError) as cached_exc:
                    errors += 1
                    error_notes.append(
                        discord_text("honeypot_media.image_scan.download_failed",
                            filename=attachment_name,
                            error=type(cached_exc if cached_exc is not None else primary_exc).__name__,
                        )
                    )
                    continue
            try:
                archive = await asyncio.to_thread(zipfile.ZipFile, io.BytesIO(archive_data))
            except zipfile.BadZipFile:
                errors += 1
                error_notes.append(
                    discord_text("honeypot_media.image_scan.invalid_zip_file", filename=attachment_name)
                )
                continue
            with archive:
                for index, info in enumerate(archive.infolist(), 1):
                    if index % 512 == 0:
                        await asyncio.sleep(0)
                    if info.is_dir():
                        continue
                    filename = Path(info.filename).name
                    if Path(filename).suffix.lower() not in IMAGE_ATTACHMENT_EXTENSIONS:
                        skipped += 1
                        continue
                    if not remaining_images:
                        over_limit += 1
                        continue
                    remaining_images -= 1
                    if info.file_size > DETECTION_IMAGE_READ_MAX_BYTES:
                        errors += 1
                        continue
                    if info.file_size > remaining_bytes:
                        over_limit += 1
                        continue
                    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                        errors += 1
                        continue
                    # A failed read can already have spent the full reservation.
                    remaining_bytes -= info.file_size
                    try:
                        data = await finish_thread(_read_zip_member, archive, info)
                    except (EOFError, RuntimeError, OSError, zipfile.BadZipFile, zlib.error):
                        data = None
                    if data is None:
                        errors += 1
                        continue
                    if not await batch.add_upload(data, filename, f"{attachment.url}#{info.filename}"):
                        errors += 1
                    processed += 1
                    if processed == 1 or processed % 25 == 0:
                        try:
                            await for_bot(ctx.bot).run(Priority.REPLY, progress.edit,
                                content=discord_text("honeypot_media.image_scan.checked_images", count=processed)
                            )
                        except discord.HTTPException:
                            pass
                        await asyncio.sleep(0)
        counts = await batch.publish()
    if counts["overlap"]:
        rejection = with_problem_counts(
            discord_text("honeypot_media.image_scan.rejected_tp_fp_overlap_model_unchanged"),
            {
                "honeypot_media.image_scan.import_errors": errors,
                "honeypot_media.image_scan.import_over_limit": over_limit,
            },
        )
        await for_bot(ctx.bot).run(Priority.REPLY, progress.edit, content=rejection)
        return
    inserted = counts["inserted"]
    duplicates = counts["duplicate"]
    conflicts = counts["conflict"]
    errors += counts["error"]
    raw_config = await cog.config.guild(ctx.guild).all()
    guild_settings = GuildSettings.from_mapping(raw_config)
    state = await cog._imagescan_model_state(
        ctx.guild.id,
        guild_settings.imagescan_detector_threshold,
    )
    final_message = with_problem_counts(
        discord_text("honeypot_media.image_scan.import_finished", inserted=inserted, threshold=state["effective_threshold"]),
        {
            "honeypot_media.image_scan.import_duplicates": duplicates,
            "honeypot_media.image_scan.import_conflicts": conflicts,
            "honeypot_media.image_scan.import_errors": errors,
            "honeypot_media.image_scan.import_over_limit": over_limit,
            "honeypot_media.image_scan.import_skipped": skipped,
        },
    )
    if error_notes:
        shown_errors = "\n".join(f"- {note}" for note in error_notes[:5])
        if len(error_notes) > 5:
            shown_errors += discord_text("honeypot_media.image_scan.and_more", count=len(error_notes) - 5)
        final_message = discord_text("honeypot_media.image_scan.failed", final_message=final_message, shown_errors=shown_errors)
    await for_bot(ctx.bot).run(Priority.REPLY, progress.edit, content=final_message)


async def config_imagescan(cog, ctx: commands.Context) -> None:
    raw_config = await cog.config.guild(ctx.guild).all()
    guild_settings = GuildSettings.from_mapping(raw_config)
    state = await cog._imagescan_model_state(
        ctx.guild.id,
        guild_settings.imagescan_detector_threshold,
    )
    await cog._send_config_dump(
        ctx,
        discord_text("honeypot_media.image_scan.image_scan_config"),
        [
            (
                discord_text("honeypot_media.image_scan.enabled_2"),
                cog._format_bool_setting(
                    guild_settings.imagescan_detector_enabled
                ),
            ),
            (discord_text("honeypot_media.image_scan.action_2"), guild_settings.imagescan_detector_action.value),
            (discord_text("honeypot_media.image_scan.threshold"), discord_text("honeypot_media.image_scan.effective_threshold_summary", configured=state["configured_threshold"], effective=state["effective_threshold"])),
        ],
    )
