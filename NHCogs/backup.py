"""Consistent SQLite and Red Config backup and restore for NHCogs."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
from collections.abc import Awaitable, Callable, Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BACKUP_FORMAT_VERSION = 1
DEFAULT_RETENTION = 10
PRE_RESTORE_RETENTION = 5
PRE_RESTORE_PREFIX = "pre-restore-"
MANIFEST_NAME = "manifest.json"
KIBIBYTE = 1024
MEBIBYTE = 1024 * 1024
BACKUP_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class BackupError(RuntimeError):
    """Base error for NHCogs backup and restore operations."""


class BackupNotFoundError(BackupError):
    """Raised when a requested backup ID does not exist."""


class BackupValidationError(BackupError):
    """Raised when a backup archive fails structure or integrity checks."""


@dataclass(frozen=True)
class DatabaseSpec:
    cog: str
    filename: str

    @property
    def archive_path(self) -> str:
        return f"sqlite/{self.cog}/{self.filename}"


@dataclass(frozen=True)
class ConfigNamespaceSpec:
    cog: str
    identifier: int
    has_global: bool = False

    @property
    def archive_path(self) -> str:
        return f"config/{self.cog}.json"


SQLITE_DATABASES: tuple[DatabaseSpec, ...] = (
    DatabaseSpec("NHCogs", "settings.sqlite"),
    DatabaseSpec("NHMisc", "activity.sqlite"),
    DatabaseSpec("NHMisc", "achievements.sqlite"),
    DatabaseSpec("NHMisc", "bot_proxy.sqlite"),
    DatabaseSpec("NHMisc", "sticky_roles.sqlite"),
    DatabaseSpec("NHMisc", "role_analytics.sqlite"),
    DatabaseSpec("NHMisc", "operational_errors.sqlite"),
    DatabaseSpec("Honeypot", "detection_cases.sqlite"),
    DatabaseSpec("Honeypot", "message_registry.sqlite"),
    DatabaseSpec("Honeypot", "intent_backlog.sqlite"),
    DatabaseSpec("Honeypot", "imagescan.sqlite"),
    DatabaseSpec("NHModeration", "moderation.sqlite"),
    DatabaseSpec("GitHubTickets", "githubtickets.sqlite"),
    DatabaseSpec("CustomCommands", "custom_commands.sqlite"),
)
_SQLITE_DB_INDEX: dict[tuple[str, str], DatabaseSpec] = {
    (spec.cog, spec.filename): spec for spec in SQLITE_DATABASES
}

CONFIG_NAMESPACES: tuple[ConfigNamespaceSpec, ...] = (
    ConfigNamespaceSpec("OperationalSupport", 8597423150612235808, has_global=True),
    ConfigNamespaceSpec("NHMisc", 8597423150612235807),
    ConfigNamespaceSpec("Honeypot", 205192943327321000143939875896557571750),
    ConfigNamespaceSpec("NHModeration", 205192943327321000143939875896557571751),
    ConfigNamespaceSpec("MessageTriggers", 872451390726111),
    ConfigNamespaceSpec("GitHubTickets", 228724500916148494760637198509440112622),
)
_CONFIG_NAMESPACE_INDEX: dict[str, ConfigNamespaceSpec] = {
    spec.cog: spec for spec in CONFIG_NAMESPACES
}


@dataclass(frozen=True)
class BackupSummary:
    backup_id: str
    kind: str
    created_at: str
    archive_path: Path
    archive_size: int
    database_count: int
    config_count: int


@dataclass(frozen=True)
class BackupInspection:
    summary: BackupSummary
    databases: tuple[DatabaseSpec, ...]
    configs: tuple[ConfigNamespaceSpec, ...]


@dataclass(frozen=True)
class RestoreResult:
    backup_id: str
    pre_restore_backup_id: str
    restored_databases: tuple[DatabaseSpec, ...]
    restored_configs: tuple[ConfigNamespaceSpec, ...]


def format_size(size: int) -> str:
    if size >= MEBIBYTE:
        return f"{size / MEBIBYTE:.2f} MB"
    if size >= KIBIBYTE:
        return f"{size / KIBIBYTE:.1f} KB"
    return f"{size} B"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_backup_id(raw_id: str) -> str:
    cleaned = raw_id.strip()
    if cleaned.endswith(".zip"):
        cleaned = cleaned[:-4]
    if (
        not cleaned
        or ".." in cleaned
        or not BACKUP_ID_PATTERN.fullmatch(cleaned)
    ):
        raise BackupValidationError("Invalid backup ID")
    return cleaned


def resolve_backup_path(backups_dir: Path, raw_id: str) -> tuple[str, Path]:
    backup_id = _normalize_backup_id(raw_id)
    root = backups_dir.resolve()
    candidate = (root / f"{backup_id}.zip").resolve()
    if candidate.parent != root:
        raise BackupValidationError("Invalid backup ID")
    if not candidate.is_file():
        raise BackupNotFoundError(f"Backup `{backup_id}` wasn't found")
    return backup_id, candidate


def _allocate_backup_id(backups_dir: Path, *, prefix: str, now: datetime) -> str:
    base = f"{prefix}{now.astimezone(timezone.utc).strftime('%Y%m%d-%H%M%S')}"
    candidate = base
    suffix = 2
    while (backups_dir / f"{candidate}.zip").exists():
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def _sqlite_backup_file(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        src = sqlite3.connect(
            f"file:{source.resolve().as_posix()}?mode=ro",
            uri=True,
            timeout=10.0,
        )
    except sqlite3.OperationalError:
        src = sqlite3.connect(source, timeout=10.0)
    with closing(src), closing(sqlite3.connect(destination, timeout=10.0)) as dst:
        src.backup(dst)


def _sqlite_integrity_ok(path: Path) -> bool:
    with closing(sqlite3.connect(path)) as connection:
        rows = connection.execute("PRAGMA quick_check").fetchall()
    return len(rows) == 1 and rows[0][0] == "ok"


async def _snapshot_configs(
    config_resolver: Callable[[str, int], Any],
) -> list[tuple[ConfigNamespaceSpec, bytes, int]]:
    snapshots: list[tuple[ConfigNamespaceSpec, bytes, int]] = []
    for spec in CONFIG_NAMESPACES:
        conf = config_resolver(spec.cog, spec.identifier)
        global_data: dict[str, Any] = {}
        if spec.has_global:
            raw_global = await conf.all()
            if isinstance(raw_global, Mapping):
                global_data = dict(raw_global)
        raw_guilds = await conf.all_guilds()
        guilds_data: dict[str, Any] = {}
        if isinstance(raw_guilds, Mapping):
            for guild_id, values in sorted(raw_guilds.items(), key=lambda item: int(item[0])):
                if isinstance(values, Mapping):
                    guilds_data[str(int(guild_id))] = dict(values)
        payload = {
            "cog": spec.cog,
            "identifier": spec.identifier,
            "has_global": spec.has_global,
            "global": global_data,
            "guilds": guilds_data,
        }
        encoded = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        )
        snapshots.append((spec, encoded, len(guilds_data)))
    return snapshots


def _prune_old_backups_sync(backups_dir: Path, *, kind: str, retain: int) -> None:
    if retain <= 0:
        return
    matching = [item for item in _list_backups_sync(backups_dir) if item.kind == kind]
    for stale in matching[retain:]:
        stale.archive_path.unlink(missing_ok=True)


def _build_backup_sync(
    data_root_resolver: Callable[[str], Path],
    backups_dir: Path,
    config_snapshots: list[tuple[ConfigNamespaceSpec, bytes, int]],
    *,
    prefix: str,
    retain: int,
    now: datetime,
) -> BackupSummary:
    backups_dir.mkdir(parents=True, exist_ok=True)
    backup_id = _allocate_backup_id(backups_dir, prefix=prefix, now=now)
    kind = "pre-restore" if prefix else "manual"
    created_at = now.astimezone(timezone.utc).isoformat()
    final_zip = backups_dir / f"{backup_id}.zip"

    with tempfile.TemporaryDirectory(prefix="nhcogs-backup-stage-", dir=backups_dir) as stage_name:
        stage = Path(stage_name)
        database_entries: list[dict[str, Any]] = []
        missing_databases: list[dict[str, str]] = []
        for db_spec in SQLITE_DATABASES:
            source = data_root_resolver(db_spec.cog) / db_spec.filename
            if not source.is_file():
                missing_databases.append({"cog": db_spec.cog, "filename": db_spec.filename})
                continue
            staged_db = stage / db_spec.archive_path
            _sqlite_backup_file(source, staged_db)
            database_entries.append(
                {
                    "cog": db_spec.cog,
                    "filename": db_spec.filename,
                    "archive_path": db_spec.archive_path,
                    "size": staged_db.stat().st_size,
                    "sha256": _sha256_file(staged_db),
                }
            )

        config_entries: list[dict[str, Any]] = []
        for cfg_spec, encoded, guild_count in config_snapshots:
            staged_cfg = stage / cfg_spec.archive_path
            staged_cfg.parent.mkdir(parents=True, exist_ok=True)
            staged_cfg.write_bytes(encoded)
            config_entries.append(
                {
                    "cog": cfg_spec.cog,
                    "identifier": cfg_spec.identifier,
                    "has_global": cfg_spec.has_global,
                    "archive_path": cfg_spec.archive_path,
                    "guild_count": guild_count,
                    "size": len(encoded),
                    "sha256": hashlib.sha256(encoded).hexdigest(),
                }
            )

        manifest = {
            "format_version": BACKUP_FORMAT_VERSION,
            "backup_id": backup_id,
            "kind": kind,
            "created_at": created_at,
            "databases": database_entries,
            "missing_databases": missing_databases,
            "configs": config_entries,
        }
        manifest_path = stage / MANIFEST_NAME
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

        tmp_zip = stage / f"{backup_id}.zip.tmp"
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
            archive.write(manifest_path, MANIFEST_NAME)
            for entry in database_entries:
                rel = entry["archive_path"]
                archive.write(stage / rel, rel)
            for entry in config_entries:
                rel = entry["archive_path"]
                archive.write(stage / rel, rel)
        os.replace(tmp_zip, final_zip)

    _prune_old_backups_sync(backups_dir, kind=kind, retain=retain)
    return BackupSummary(
        backup_id=backup_id,
        kind=kind,
        created_at=created_at,
        archive_path=final_zip,
        archive_size=final_zip.stat().st_size,
        database_count=len(database_entries),
        config_count=len(config_entries),
    )


async def create_backup(
    data_root_resolver: Callable[[str], Path],
    config_resolver: Callable[[str, int], Any],
    backups_dir: Path,
    *,
    prefix: str = "",
    retain: int = DEFAULT_RETENTION,
    now: datetime | None = None,
) -> BackupSummary:
    timestamp = now or datetime.now(timezone.utc)
    config_snapshots = await _snapshot_configs(config_resolver)
    return await asyncio.to_thread(
        _build_backup_sync,
        data_root_resolver,
        Path(backups_dir),
        config_snapshots,
        prefix=prefix,
        retain=retain,
        now=timestamp,
    )


def _read_manifest_summary(archive_path: Path) -> BackupSummary | None:
    try:
        with zipfile.ZipFile(archive_path, "r") as archive:
            raw = archive.read(MANIFEST_NAME)
        manifest = json.loads(raw.decode("utf-8"))
        if not isinstance(manifest, dict) or manifest.get("format_version") != BACKUP_FORMAT_VERSION:
            return None
        databases = manifest.get("databases", [])
        configs = manifest.get("configs", [])
        if not isinstance(databases, list) or not isinstance(configs, list):
            return None
        return BackupSummary(
            backup_id=archive_path.stem,
            kind=str(manifest.get("kind", "manual")),
            created_at=str(manifest.get("created_at", "")),
            archive_path=archive_path,
            archive_size=archive_path.stat().st_size,
            database_count=len(databases),
            config_count=len(configs),
        )
    except (OSError, zipfile.BadZipFile, KeyError, UnicodeDecodeError, json.JSONDecodeError):
        return None


def _list_backups_sync(backups_dir: Path) -> list[BackupSummary]:
    if not backups_dir.is_dir():
        return []
    summaries: list[BackupSummary] = []
    for path in backups_dir.glob("*.zip"):
        if not path.is_file():
            continue
        summary = _read_manifest_summary(path)
        if summary is not None:
            summaries.append(summary)
    summaries.sort(key=lambda item: (item.created_at, item.backup_id), reverse=True)
    return summaries


async def list_backups(backups_dir: Path) -> list[BackupSummary]:
    return await asyncio.to_thread(_list_backups_sync, Path(backups_dir))


def _safe_archive_member(stage_root: Path, rel_path: str) -> Path:
    if not rel_path or rel_path.startswith(("/", "\\")) or ".." in Path(rel_path).parts:
        raise BackupValidationError(f"Unsafe archive path `{rel_path}`")
    target = (stage_root / rel_path).resolve()
    if stage_root.resolve() not in target.parents:
        raise BackupValidationError(f"Unsafe archive path `{rel_path}`")
    return target


def _verify_database_entries(
    archive: zipfile.ZipFile,
    raw_dbs: list[Any],
    stage_dir: Path,
) -> dict[DatabaseSpec, Path]:
    staged_dbs: dict[DatabaseSpec, Path] = {}
    for item in raw_dbs:
        if not isinstance(item, dict):
            raise BackupValidationError("Invalid database entry in manifest")
        db_spec = _SQLITE_DB_INDEX.get((str(item.get("cog")), str(item.get("filename"))))
        if db_spec is None:
            raise BackupValidationError(
                f"Unknown database `{item.get('cog')}/{item.get('filename')}` in backup"
            )
        rel = str(item.get("archive_path", ""))
        expected_sha = str(item.get("sha256", ""))
        dest = _safe_archive_member(stage_dir, rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(archive.read(rel))
        if _sha256_file(dest) != expected_sha:
            raise BackupValidationError(f"Checksum mismatch for `{db_spec.filename}`")
        if not _sqlite_integrity_ok(dest):
            raise BackupValidationError(f"SQLite integrity check failed for `{db_spec.filename}`")
        staged_dbs[db_spec] = dest
    return staged_dbs


def _verify_config_entries(
    archive: zipfile.ZipFile,
    raw_configs: list[Any],
    stage_dir: Path,
) -> dict[ConfigNamespaceSpec, dict[str, Any]]:
    staged_configs: dict[ConfigNamespaceSpec, dict[str, Any]] = {}
    for item in raw_configs:
        if not isinstance(item, dict):
            raise BackupValidationError("Invalid config entry in manifest")
        cfg_spec = _CONFIG_NAMESPACE_INDEX.get(str(item.get("cog")))
        if cfg_spec is None or item.get("identifier") != cfg_spec.identifier:
            raise BackupValidationError(
                f"Unknown config namespace `{item.get('cog')}` in backup"
            )
        rel = str(item.get("archive_path", ""))
        expected_sha = str(item.get("sha256", ""))
        _safe_archive_member(stage_dir, rel)
        raw_bytes = archive.read(rel)
        if hashlib.sha256(raw_bytes).hexdigest() != expected_sha:
            raise BackupValidationError(f"Checksum mismatch for `{cfg_spec.cog}` config")
        parsed = json.loads(raw_bytes.decode("utf-8"))
        if (
            not isinstance(parsed, dict)
            or not isinstance(parsed.get("guilds"), dict)
            or not isinstance(parsed.get("global", {}), dict)
        ):
            raise BackupValidationError(f"Invalid config payload for `{cfg_spec.cog}`")
        staged_configs[cfg_spec] = parsed
    return staged_configs


def _extract_and_verify_sync(
    backups_dir: Path,
    raw_id: str,
    stage_dir: Path,
) -> tuple[BackupInspection, dict[DatabaseSpec, Path], dict[ConfigNamespaceSpec, dict[str, Any]]]:
    backup_id, archive_path = resolve_backup_path(backups_dir, raw_id)
    try:
        with zipfile.ZipFile(archive_path, "r") as archive:
            manifest = json.loads(archive.read(MANIFEST_NAME).decode("utf-8"))
            if not isinstance(manifest, dict):
                raise BackupValidationError("Backup manifest is invalid")
            if manifest.get("format_version") != BACKUP_FORMAT_VERSION:
                raise BackupValidationError("Unsupported backup format version")
            raw_dbs = manifest.get("databases")
            raw_configs = manifest.get("configs")
            if not isinstance(raw_dbs, list) or not isinstance(raw_configs, list):
                raise BackupValidationError("Backup manifest is missing required sections")
            staged_dbs = _verify_database_entries(archive, raw_dbs, stage_dir)
            staged_configs = _verify_config_entries(archive, raw_configs, stage_dir)
    except BackupError:
        raise
    except (OSError, zipfile.BadZipFile, KeyError, UnicodeDecodeError, json.JSONDecodeError, sqlite3.Error) as error:
        raise BackupValidationError(f"Backup archive is unreadable ({type(error).__name__})") from error

    summary = BackupSummary(
        backup_id=backup_id,
        kind=str(manifest.get("kind", "manual")),
        created_at=str(manifest.get("created_at", "")),
        archive_path=archive_path,
        archive_size=archive_path.stat().st_size,
        database_count=len(staged_dbs),
        config_count=len(staged_configs),
    )
    inspection = BackupInspection(
        summary=summary,
        databases=tuple(staged_dbs.keys()),
        configs=tuple(staged_configs.keys()),
    )
    return inspection, staged_dbs, staged_configs


async def inspect_backup(backups_dir: Path, raw_id: str) -> BackupInspection:
    def _run() -> BackupInspection:
        with tempfile.TemporaryDirectory(prefix="nhcogs-backup-verify-") as stage_name:
            inspection, _, _ = _extract_and_verify_sync(Path(backups_dir), raw_id, Path(stage_name))
            return inspection

    return await asyncio.to_thread(_run)


def _restore_databases_sync(
    staged_dbs: Mapping[DatabaseSpec, Path],
    data_root_resolver: Callable[[str], Path],
    *,
    live_backup_targets: frozenset[tuple[str, str]] = frozenset(
        {("NHMisc", "operational_errors.sqlite")}
    ),
) -> None:
    for spec, staged_path in staged_dbs.items():
        target = data_root_resolver(spec.cog) / spec.filename
        target.parent.mkdir(parents=True, exist_ok=True)
        if (spec.cog, spec.filename) in live_backup_targets and target.exists():
            _sqlite_backup_file(staged_path, target)
            continue
        for suffix in ("-wal", "-shm"):
            Path(f"{target}{suffix}").unlink(missing_ok=True)
        tmp_target = target.with_name(f".{target.name}.restore.tmp")
        shutil.copy2(staged_path, tmp_target)
        os.replace(tmp_target, target)


async def _restore_configs(
    staged_configs: Mapping[ConfigNamespaceSpec, dict[str, Any]],
    config_resolver: Callable[[str, int], Any],
) -> None:
    for spec, payload in staged_configs.items():
        conf = config_resolver(spec.cog, spec.identifier)
        if callable(getattr(conf, "clear_all_guilds", None)):
            await conf.clear_all_guilds()
        else:
            for existing_guild_id in tuple((await conf.all_guilds()).keys()):
                await conf.guild_from_id(int(existing_guild_id)).clear()
        for raw_guild_id, guild_values in payload["guilds"].items():
            if not isinstance(guild_values, Mapping):
                continue
            guild_scope = conf.guild_from_id(int(raw_guild_id))
            for key, value in guild_values.items():
                await guild_scope.set_raw(key, value=value)
        if spec.has_global:
            if callable(getattr(conf, "clear_all_globals", None)):
                await conf.clear_all_globals()
            elif callable(getattr(conf, "clear", None)):
                await conf.clear()
            for key, value in payload.get("global", {}).items():
                await conf.set_raw(key, value=value)


def _prepare_restore_stage_sync(backups_dir: Path) -> Path:
    backups_dir.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="nhcogs-restore-stage-", dir=backups_dir))


async def restore_backup(
    backups_dir: Path,
    raw_id: str,
    data_root_resolver: Callable[[str], Path],
    config_resolver: Callable[[str, int], Any],
    *,
    unload_subcogs: Callable[[], Awaitable[Any]],
    load_subcogs: Callable[[], Awaitable[Any]],
    now: datetime | None = None,
) -> RestoreResult:
    root = Path(backups_dir)
    stage_dir = await asyncio.to_thread(_prepare_restore_stage_sync, root)
    try:
        inspection, staged_dbs, staged_configs = await asyncio.to_thread(
            _extract_and_verify_sync,
            root,
            raw_id,
            stage_dir,
        )
        safety_backup = await create_backup(
            data_root_resolver,
            config_resolver,
            root,
            prefix=PRE_RESTORE_PREFIX,
            retain=PRE_RESTORE_RETENTION,
            now=now,
        )
        await unload_subcogs()
        try:
            await asyncio.to_thread(
                _restore_databases_sync,
                staged_dbs,
                data_root_resolver,
            )
            await _restore_configs(staged_configs, config_resolver)
        finally:
            await load_subcogs()
    finally:
        await asyncio.to_thread(shutil.rmtree, stage_dir, True)

    return RestoreResult(
        backup_id=inspection.summary.backup_id,
        pre_restore_backup_id=safety_backup.backup_id,
        restored_databases=inspection.databases,
        restored_configs=inspection.configs,
    )
