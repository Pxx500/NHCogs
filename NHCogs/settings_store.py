"""Shared SQLite settings store with in-memory cache and one-time Red Config migration."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from NHCogs.messages import message as discord_text

from .storage import SQLiteConnectionManager, SQLiteStore, apply_migrations, finish_thread

DEFAULT_ALERT_THRESHOLD = 10
_GLOBAL_SCOPE = 0
_MISSING = object()


@dataclass(frozen=True)
class GallerySettings:
    channels: frozenset[int] = frozenset()
    role_id: int | None = None
    delay: int = 0


@dataclass(frozen=True)
class ReactionPresetSettings:
    """Server settings for automatic reactions and moderator alerts."""

    enabled: bool = False
    channels: frozenset[int] = frozenset()
    emojis: tuple[str, ...] = ()
    alert_channel: int | None = None
    alert_emoji: str | None = None
    alert_threshold: int = DEFAULT_ALERT_THRESHOLD
    repost_emoji: str | None = None
    repost_threshold: int = DEFAULT_ALERT_THRESHOLD

    @property
    def alert_people(self) -> str:
        return self.threshold_label(self.alert_threshold)

    @property
    def repost_people(self) -> str:
        return self.threshold_label(self.repost_threshold)

    @staticmethod
    def threshold_label(count: int) -> str:
        return (
            discord_text("shared.settings_store.one_person")
            if count == 1
            else discord_text("shared.settings_store.people", count=count)
        )


def _create_gallery(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE gallery (
               guild_id INTEGER PRIMARY KEY,
               channels TEXT NOT NULL,
               role_id INTEGER,
               delay INTEGER NOT NULL CHECK (delay BETWEEN 0 AND 3600)
           )"""
    )


def _create_namespaces(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE settings_namespaces (
               namespace TEXT NOT NULL,
               scope_id INTEGER NOT NULL,
               payload TEXT NOT NULL,
               PRIMARY KEY (namespace, scope_id)
           )"""
    )
    connection.execute(
        """CREATE TABLE settings_migrations (
               namespace TEXT PRIMARY KEY,
               migrated_at TEXT NOT NULL
           )"""
    )


def _create_reaction_presets(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE reaction_presets (
               guild_id INTEGER PRIMARY KEY,
               enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
               channels TEXT NOT NULL,
               emojis TEXT NOT NULL
           )"""
    )


def _emoji_tuple(raw: str) -> tuple[str, ...]:
    parsed = json.loads(raw)
    if not isinstance(parsed, list):
        return ()
    return tuple(item for item in parsed if isinstance(item, str) and item)


def _create_reaction_alerts(connection: sqlite3.Connection) -> None:
    connection.execute("ALTER TABLE reaction_presets ADD COLUMN alert_channel INTEGER")
    connection.execute("ALTER TABLE reaction_presets ADD COLUMN alert_emoji TEXT")
    connection.execute(
        "CREATE TABLE reaction_alerts (guild_id INTEGER NOT NULL, message_id INTEGER NOT NULL, "
        "PRIMARY KEY (guild_id, message_id))"
    )


def _add_alert_threshold(connection: sqlite3.Connection) -> None:
    connection.execute(
        f"ALTER TABLE reaction_presets ADD COLUMN alert_threshold INTEGER NOT NULL DEFAULT {DEFAULT_ALERT_THRESHOLD} "
        "CHECK (alert_threshold >= 1)"
    )


def _add_repost_alerts(connection: sqlite3.Connection) -> None:
    connection.execute("ALTER TABLE reaction_presets ADD COLUMN repost_emoji TEXT")
    connection.execute(
        "ALTER TABLE reaction_presets ADD COLUMN repost_threshold INTEGER NOT NULL DEFAULT 10 "
        "CHECK (repost_threshold >= 1)"
    )
    # The entire row is the key. Store it once, with 0 for flags and 1 for reposts
    connection.execute(
        """CREATE TABLE reaction_alerts_new (
               guild_id INTEGER NOT NULL,
               message_id INTEGER NOT NULL,
               alert_type INTEGER NOT NULL CHECK (alert_type IN (0, 1)),
               PRIMARY KEY (message_id, guild_id, alert_type)
           ) WITHOUT ROWID"""
    )
    connection.execute(
        "INSERT INTO reaction_alerts_new (guild_id, message_id, alert_type) "
        "SELECT guild_id, message_id, 0 FROM reaction_alerts"
    )
    connection.execute("DROP TABLE reaction_alerts")
    connection.execute("ALTER TABLE reaction_alerts_new RENAME TO reaction_alerts")


MIGRATIONS = (
    _create_gallery, _create_namespaces, _create_reaction_presets, _create_reaction_alerts,
    _add_alert_threshold, _add_repost_alerts,
)


def _merge_defaults(defaults: Mapping[str, Any], stored: Mapping[str, Any] | None) -> dict[str, Any]:
    merged: dict[str, Any] = deepcopy(dict(defaults))
    if not stored:
        return merged
    for key, value in stored.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), dict):
            merged[key] = _merge_defaults(merged[key], value)
        else:
            merged[key] = deepcopy(value)
    return merged


def _extract_nested(data: Mapping[str, Any], keys: tuple[Any, ...]) -> Any:
    current: Any = data
    for key in keys:
        if not isinstance(current, Mapping):
            return _MISSING
        str_key = str(key)
        if key in current:
            current = current[key]
        elif str_key in current:
            current = current[str_key]
        else:
            return _MISSING
    return deepcopy(current)


def _set_nested(data: dict[str, Any], keys: tuple[Any, ...], value: Any) -> None:
    current = data
    for key in keys[:-1]:
        str_key = str(key)
        next_val = current.get(str_key)
        if not isinstance(next_val, dict):
            next_val = {}
            current[str_key] = next_val
        current = next_val
    current[str(keys[-1])] = deepcopy(value)


def _delete_nested(data: dict[str, Any], keys: tuple[Any, ...]) -> bool:
    if not keys:
        had_data = bool(data)
        data.clear()
        return had_data
    parents: list[tuple[dict[str, Any], str]] = []
    current: Any = data
    for key in keys[:-1]:
        if not isinstance(current, dict):
            return False
        str_key = str(key)
        if str_key not in current:
            return False
        parents.append((current, str_key))
        current = current[str_key]
    if not isinstance(current, dict):
        return False
    leaf = str(keys[-1])
    if leaf not in current:
        return False
    del current[leaf]
    for parent, key in reversed(parents):
        if isinstance(parent.get(key), dict) and not parent[key]:
            del parent[key]
        else:
            break
    return True


class _SettingHandle:
    """Awaitable and async context manager matching Red Config's `value()` accessor."""

    def __init__(self, scope: _NamespaceScope, key: str) -> None:
        self._scope = scope
        self._key = key
        self._lock: asyncio.Lock | None = None
        self._buffer: Any = None

    def __await__(self):
        return self._scope._get_value(self._key).__await__()

    async def __aenter__(self) -> Any:
        self._lock = self._scope._namespace._lock
        await self._lock.acquire()
        try:
            self._buffer = await self._scope._get_value_unlocked(self._key)
            return self._buffer
        except BaseException:
            self._lock.release()
            self._lock = None
            raise

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        lock = self._lock
        self._lock = None
        try:
            if exc_type is None:
                await self._scope._set_raw_unlocked((self._key,), self._buffer)
        finally:
            if lock is not None:
                lock.release()


class _SettingValue:
    """Async accessor for a single setting key inside a SettingsNamespace scope."""

    def __init__(self, scope: _NamespaceScope, key: str) -> None:
        self._scope = scope
        self._key = key
        self._handle: _SettingHandle | None = None

    def __call__(self) -> _SettingHandle:
        return _SettingHandle(self._scope, self._key)

    async def set(self, value: Any) -> None:
        await self._scope.set_raw(self._key, value=value)

    async def clear(self) -> None:
        await self._scope.clear_raw(self._key)

    async def __aenter__(self) -> Any:
        handle = _SettingHandle(self._scope, self._key)
        value = await handle.__aenter__()
        self._handle = handle
        return value

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        handle = self._handle
        self._handle = None
        if handle is not None:
            await handle.__aexit__(exc_type, exc, tb)


class _NamespaceScope:
    """Async Red-Config-compatible scope bound to one (namespace, scope_id) pair."""

    def __init__(self, namespace: SettingsNamespace, scope_id: int) -> None:
        self._namespace = namespace
        self._scope_id = scope_id

    @property
    def _defaults(self) -> dict[str, Any]:
        return (
            self._namespace._global_defaults
            if self._scope_id == _GLOBAL_SCOPE
            else self._namespace._guild_defaults
        )

    def _merged_dict(self) -> dict[str, Any]:
        stored = self._namespace._store._cached_scope(self._namespace.name, self._scope_id)
        return _merge_defaults(self._defaults, stored)

    async def _get_value_unlocked(self, key: str) -> Any:
        await self._namespace._store.ensure_initialized()
        stored = self._namespace._store._cached_scope(self._namespace.name, self._scope_id)
        if stored is not None and key in stored:
            if isinstance(stored[key], Mapping) and isinstance(self._defaults.get(key), dict):
                return _merge_defaults(self._defaults[key], stored[key])
            return deepcopy(stored[key])
        if key in self._defaults:
            return deepcopy(self._defaults[key])
        raise KeyError(key)

    async def _get_value(self, key: str) -> Any:
        return await self._get_value_unlocked(key)

    async def all(self) -> dict[str, Any]:
        await self._namespace._store.ensure_initialized()
        return self._merged_dict()

    async def get_raw(self, *keys: Any, default: Any = _MISSING) -> Any:
        await self._namespace._store.ensure_initialized()
        if not keys:
            return self._merged_dict()
        top_key = str(keys[0])
        stored = self._namespace._store._cached_scope(self._namespace.name, self._scope_id)
        if stored is not None and top_key in stored:
            top_val = stored[top_key]
            if isinstance(top_val, Mapping) and isinstance(self._defaults.get(top_key), dict):
                base: Any = _merge_defaults(self._defaults[top_key], top_val)
            else:
                base = deepcopy(top_val)
        elif top_key in self._defaults:
            base = deepcopy(self._defaults[top_key])
        else:
            if default is _MISSING:
                raise KeyError(keys)
            return default
        if len(keys) == 1:
            return base
        found = _extract_nested(base, keys[1:])
        if found is _MISSING:
            if default is _MISSING:
                raise KeyError(keys)
            return default
        return found

    async def _set_raw_unlocked(self, keys: tuple[Any, ...], value: Any) -> None:
        await self._namespace._store.ensure_initialized()
        current = deepcopy(
            self._namespace._store._cached_scope(self._namespace.name, self._scope_id) or {}
        )
        if not keys:
            if not isinstance(value, Mapping):
                raise TypeError("Scope payload must be a mapping")
            updated = deepcopy(dict(value))
        else:
            updated = current
            _set_nested(updated, keys, value)
        await self._namespace._store._write_scope(self._namespace.name, self._scope_id, updated)

    async def set_raw(self, *keys: Any, value: Any) -> None:
        async with self._namespace._lock:
            await self._set_raw_unlocked(keys, value)

    async def clear_raw(self, *keys: Any) -> None:
        async with self._namespace._lock:
            await self._namespace._store.ensure_initialized()
            current = deepcopy(
                self._namespace._store._cached_scope(self._namespace.name, self._scope_id) or {}
            )
            if not _delete_nested(current, keys):
                return
            await self._namespace._store._write_scope(
                self._namespace.name, self._scope_id, current
            )

    async def clear(self) -> None:
        async with self._namespace._lock:
            await self._namespace._store.ensure_initialized()
            await self._namespace._store._write_scope(self._namespace.name, self._scope_id, {})

    def __getattr__(self, key: str) -> _SettingValue:
        if key.startswith("_"):
            raise AttributeError(key)
        return _SettingValue(self, key)


class SettingsNamespace:
    """One logical cog settings namespace backed by SettingsStore."""

    def __init__(
        self,
        store: SettingsStore,
        name: str,
        *,
        global_defaults: Mapping[str, Any] | None = None,
        guild_defaults: Mapping[str, Any] | None = None,
    ) -> None:
        self._store = store
        self.name = name
        self._global_defaults: dict[str, Any] = deepcopy(dict(global_defaults or {}))
        self._guild_defaults: dict[str, Any] = deepcopy(dict(guild_defaults or {}))
        self._namespace_lock: asyncio.Lock | None = None
        self._global_scope = _NamespaceScope(self, _GLOBAL_SCOPE)

    @property
    def _lock(self) -> asyncio.Lock:
        if self._namespace_lock is None:
            self._namespace_lock = asyncio.Lock()
        return self._namespace_lock

    def register_global(self, **defaults: Any) -> None:
        self._global_defaults.update(deepcopy(defaults))

    def register_guild(self, **defaults: Any) -> None:
        self._guild_defaults.update(deepcopy(defaults))

    def guild(self, guild: Any) -> _NamespaceScope:
        return _NamespaceScope(self, int(guild.id))

    def guild_from_id(self, guild_id: int) -> _NamespaceScope:
        return _NamespaceScope(self, int(guild_id))

    async def all(self) -> dict[str, Any]:
        return await self._global_scope.all()

    async def get_raw(self, *keys: Any, default: Any = _MISSING) -> Any:
        return await self._global_scope.get_raw(*keys, default=default)

    async def set_raw(self, *keys: Any, value: Any) -> None:
        await self._global_scope.set_raw(*keys, value=value)

    async def clear_raw(self, *keys: Any) -> None:
        await self._global_scope.clear_raw(*keys)

    async def clear(self) -> None:
        await self._global_scope.clear()

    async def all_guilds(self) -> dict[int, dict[str, Any]]:
        await self._store.ensure_initialized()
        scopes = self._store._cached_namespace(self.name)
        result: dict[int, dict[str, Any]] = {}
        for scope_id, stored in scopes.items():
            if scope_id == _GLOBAL_SCOPE:
                continue
            result[scope_id] = _merge_defaults(self._guild_defaults, stored)
        return result

    async def clear_all_guilds(self) -> None:
        async with self._lock:
            await self._store.ensure_initialized()
            await self._store._clear_namespace_guilds(self.name)

    async def migrate_from_red_config(self, legacy_config: Any, *, merge_existing: bool = False) -> bool:
        """Import Red settings once, optionally filling missing keys in existing scopes."""
        await self._store.ensure_initialized()
        if self._store.is_migrated(self.name):
            return False
        async with self._lock:
            if self._store.is_migrated(self.name):
                return False
            scopes_to_import: dict[int, dict[str, Any]] = {}
            if self._global_defaults and callable(getattr(legacy_config, "all", None)):
                raw_global = await legacy_config.all()
                if isinstance(raw_global, Mapping) and raw_global:
                    global_payload = deepcopy(dict(raw_global))
                    if global_payload != self._global_defaults:
                        scopes_to_import[_GLOBAL_SCOPE] = global_payload
            all_guilds_fn = getattr(legacy_config, "all_guilds", None)
            if callable(all_guilds_fn):
                raw_guilds = await all_guilds_fn()
                if isinstance(raw_guilds, Mapping):
                    for raw_guild_id, values in raw_guilds.items():
                        if isinstance(values, Mapping) and values:
                            scopes_to_import[int(raw_guild_id)] = deepcopy(dict(values))
            return await self._store._commit_migration(self.name, scopes_to_import, merge_existing)

    def __getattr__(self, key: str) -> _SettingValue:
        if key.startswith("_"):
            raise AttributeError(key)
        return getattr(self._global_scope, key)


class SettingsStore(SQLiteStore):
    def __init__(self, suite_directory: Path) -> None:
        self.path = Path(suite_directory) / "settings.sqlite"
        self._db = SQLiteConnectionManager(self.path)
        self._data: dict[str, dict[int, dict[str, Any]]] = {}
        self._migrated: set[str] = set()
        self._initialized = False
        self._init_lock: asyncio.Lock | None = None

    def namespace(
        self,
        name: str,
        *,
        global_defaults: Mapping[str, Any] | None = None,
        guild_defaults: Mapping[str, Any] | None = None,
    ) -> SettingsNamespace:
        return SettingsNamespace(
            self,
            name,
            global_defaults=global_defaults or {},
            guild_defaults=guild_defaults or {},
        )

    def is_migrated(self, namespace: str) -> bool:
        return namespace in self._migrated

    def _cached_namespace(self, namespace: str) -> dict[int, dict[str, Any]]:
        return self._data.get(namespace, {})

    def _cached_scope(self, namespace: str, scope_id: int) -> dict[str, Any] | None:
        return self._data.get(namespace, {}).get(scope_id)

    async def ensure_initialized(self) -> None:
        if self._initialized:
            return
        await self.initialize()

    async def initialize(self) -> None:
        if self._initialized:
            return
        if self._init_lock is None:
            self._init_lock = asyncio.Lock()
        async with self._init_lock:
            if self._initialized:
                return
            outcome: list[tuple[dict[str, dict[int, dict[str, Any]]], set[str]]] = []
            try:
                await finish_thread(self._initialize_sync, outcome)
            finally:
                if outcome:
                    self._data, self._migrated = outcome[0]
                    self._initialized = True

    def _initialize_sync(
        self,
        outcome: list[tuple[dict[str, dict[int, dict[str, Any]]], set[str]]],
    ) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db.connection() as connection:
            apply_migrations(connection, MIGRATIONS, label="NHCogs settings")
            data: dict[str, dict[int, dict[str, Any]]] = {}
            for row in connection.execute(
                "SELECT namespace, scope_id, payload FROM settings_namespaces"
            ):
                parsed = json.loads(row["payload"])
                if isinstance(parsed, dict):
                    data.setdefault(str(row["namespace"]), {})[int(row["scope_id"])] = parsed
            migrated = {
                str(row["namespace"])
                for row in connection.execute("SELECT namespace FROM settings_migrations")
            }
        outcome.append((data, migrated))

    async def _write_scope(
        self, namespace: str, scope_id: int, payload: dict[str, Any]
    ) -> None:
        outcome: list[dict[str, Any]] = []
        try:
            await finish_thread(self._write_scope_sync, namespace, scope_id, payload, outcome)
        finally:
            if outcome:
                normalized = outcome[0]
                ns_map = self._data.setdefault(namespace, {})
                if normalized:
                    ns_map[scope_id] = normalized
                else:
                    ns_map.pop(scope_id, None)

    def _write_scope_sync(
        self,
        namespace: str,
        scope_id: int,
        payload: dict[str, Any],
        outcome: list[dict[str, Any]],
    ) -> None:
        if not payload:
            with self._db.transaction() as connection:
                connection.execute(
                    "DELETE FROM settings_namespaces WHERE namespace = ? AND scope_id = ?",
                    (namespace, scope_id),
                )
            outcome.append({})
            return
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        normalized = json.loads(encoded)
        with self._db.transaction() as connection:
            connection.execute(
                """INSERT INTO settings_namespaces (namespace, scope_id, payload)
                   VALUES (?, ?, ?)
                   ON CONFLICT(namespace, scope_id) DO UPDATE SET payload = excluded.payload""",
                (namespace, scope_id, encoded),
            )
        outcome.append(normalized)

    async def _clear_namespace_guilds(self, namespace: str) -> None:
        outcome: list[bool] = []
        try:
            await finish_thread(self._clear_namespace_guilds_sync, namespace, outcome)
        finally:
            if outcome:
                ns_map = self._data.get(namespace)
                if ns_map is not None:
                    for scope_id in [sid for sid in ns_map if sid != _GLOBAL_SCOPE]:
                        ns_map.pop(scope_id, None)

    def _clear_namespace_guilds_sync(self, namespace: str, outcome: list[bool]) -> None:
        with self._db.transaction() as connection:
            connection.execute(
                "DELETE FROM settings_namespaces WHERE namespace = ? AND scope_id != ?",
                (namespace, _GLOBAL_SCOPE),
            )
        outcome.append(True)

    async def _commit_migration(
        self, namespace: str, scopes: Mapping[int, dict[str, Any]], merge_existing: bool
    ) -> bool:
        outcome: list[tuple[bool, dict[int, dict[str, Any]]]] = []
        try:
            await finish_thread(self._commit_migration_sync, namespace, scopes, outcome, merge_existing)
        finally:
            if outcome:
                _, loaded = outcome[0]
                self._migrated.add(namespace)
                if loaded:
                    ns_map = self._data.setdefault(namespace, {})
                    for scope_id, payload in loaded.items():
                        ns_map[scope_id] = payload
        return outcome[0][0]

    def _commit_migration_sync(
        self,
        namespace: str,
        scopes: Mapping[int, dict[str, Any]],
        outcome: list[tuple[bool, dict[int, dict[str, Any]]]],
        merge_existing: bool,
    ) -> None:
        migrated_at = datetime.now(timezone.utc).isoformat()
        migrated_now = False
        loaded: dict[int, dict[str, Any]] = {}
        with self._db.transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            already = connection.execute(
                "SELECT 1 FROM settings_migrations WHERE namespace = ?",
                (namespace,),
            ).fetchone()
            if already is not None:
                for row in connection.execute(
                    "SELECT scope_id, payload FROM settings_namespaces WHERE namespace = ?",
                    (namespace,),
                ):
                    parsed = json.loads(row["payload"])
                    if isinstance(parsed, dict):
                        loaded[int(row["scope_id"])] = parsed
            else:
                existing_scopes = {
                    int(row["scope_id"]): row["payload"]
                    for row in connection.execute(
                        "SELECT scope_id, payload FROM settings_namespaces WHERE namespace = ?", (namespace,)
                    )
                }
                for scope_id, legacy_payload in scopes.items():
                    if not legacy_payload:
                        continue
                    payload = legacy_payload
                    if scope_id in existing_scopes:
                        if not merge_existing:
                            continue
                        stored = json.loads(existing_scopes[scope_id])
                        if isinstance(stored, dict):
                            payload = {**payload, **stored}
                    encoded = json.dumps(
                        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
                    )
                    connection.execute(
                        """INSERT INTO settings_namespaces (namespace, scope_id, payload)
                           VALUES (?, ?, ?)
                           ON CONFLICT(namespace, scope_id) DO UPDATE SET payload = excluded.payload""",
                        (namespace, scope_id, encoded),
                    )
                    loaded[scope_id] = json.loads(encoded)
                connection.execute(
                    "INSERT INTO settings_migrations (namespace, migrated_at) VALUES (?, ?)",
                    (namespace, migrated_at),
                )
                migrated_now = True
        outcome.append((migrated_now, loaded))

    async def load_galleries(self) -> dict[int, GallerySettings]:
        await self.ensure_initialized()
        return await asyncio.to_thread(self._load_galleries)

    def _load_galleries(self) -> dict[int, GallerySettings]:
        with self._db.connection() as connection:
            return {
                row["guild_id"]: GallerySettings(
                    frozenset(json.loads(row["channels"])), row["role_id"], row["delay"]
                )
                for row in connection.execute(
                    "SELECT guild_id, channels, role_id, delay FROM gallery"
                )
            }

    async def save_gallery(self, guild_id: int, settings: GallerySettings) -> None:
        await self.ensure_initialized()
        await asyncio.to_thread(self._save_gallery, guild_id, settings)

    def _save_gallery(self, guild_id: int, settings: GallerySettings) -> None:
        with self._db.transaction() as connection:
            if settings == GallerySettings():
                connection.execute("DELETE FROM gallery WHERE guild_id = ?", (guild_id,))
                return
            connection.execute(
                """INSERT INTO gallery (guild_id, channels, role_id, delay) VALUES (?, ?, ?, ?)
                   ON CONFLICT(guild_id) DO UPDATE SET
                       channels = excluded.channels, role_id = excluded.role_id, delay = excluded.delay""",
                (guild_id, json.dumps(sorted(settings.channels)), settings.role_id, settings.delay),
            )

    async def load_reaction_presets(self) -> dict[int, ReactionPresetSettings]:
        await self.ensure_initialized()
        return await asyncio.to_thread(self._load_reaction_presets)

    def _load_reaction_presets(self) -> dict[int, ReactionPresetSettings]:
        with self._db.connection() as connection:
            return {
                row["guild_id"]: ReactionPresetSettings(
                    bool(row["enabled"]),
                    frozenset(json.loads(row["channels"])),
                    _emoji_tuple(row["emojis"]),
                    row["alert_channel"],
                    row["alert_emoji"],
                    row["alert_threshold"],
                    row["repost_emoji"],
                    row["repost_threshold"],
                )
                for row in connection.execute(
                    "SELECT guild_id, enabled, channels, emojis, alert_channel, alert_emoji, alert_threshold, "
                    "repost_emoji, repost_threshold FROM reaction_presets"
                )
            }

    async def save_reaction_presets(self, guild_id: int, settings: ReactionPresetSettings) -> None:
        await self.ensure_initialized()
        await asyncio.to_thread(self._save_reaction_presets, guild_id, settings)

    def _save_reaction_presets(self, guild_id: int, settings: ReactionPresetSettings) -> None:
        with self._db.transaction() as connection:
            if settings == ReactionPresetSettings():
                connection.execute(
                    "DELETE FROM reaction_presets WHERE guild_id = ?",
                    (guild_id,),
                )
                return
            connection.execute(
                """INSERT INTO reaction_presets (
                       guild_id, enabled, channels, emojis, alert_channel, alert_emoji, alert_threshold,
                       repost_emoji, repost_threshold
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(guild_id) DO UPDATE SET
                       enabled = excluded.enabled,
                       channels = excluded.channels,
                       emojis = excluded.emojis,
                       alert_channel = excluded.alert_channel,
                       alert_emoji = excluded.alert_emoji,
                       alert_threshold = excluded.alert_threshold,
                       repost_emoji = excluded.repost_emoji,
                       repost_threshold = excluded.repost_threshold""",
                (
                    guild_id,
                    int(settings.enabled),
                    json.dumps(sorted(settings.channels)),
                    json.dumps(list(settings.emojis), ensure_ascii=False),
                    settings.alert_channel,
                    settings.alert_emoji,
                    settings.alert_threshold,
                    settings.repost_emoji,
                    settings.repost_threshold,
                ),
            )

    async def prune_reaction_alerts(self, first_active_id: int) -> None:
        await finish_thread(self._prune_reaction_alerts, first_active_id)

    def _prune_reaction_alerts(self, first_active_id: int) -> None:
        with self._db.transaction() as conn:
            conn.execute("DELETE FROM reaction_alerts WHERE message_id < ?", (first_active_id,))

    async def has_reaction_alert(self, guild_id: int, message_id: int, *, repost: bool = False) -> bool:
        return await asyncio.to_thread(self._has_reaction_alert, guild_id, message_id, int(repost))

    def _has_reaction_alert(self, guild_id: int, message_id: int, alert_type: int) -> bool:
        with self._db.connection() as conn:
            return conn.execute(
                "SELECT 1 FROM reaction_alerts WHERE guild_id = ? AND message_id = ? AND alert_type = ?",
                (guild_id, message_id, alert_type),
            ).fetchone() is not None

    async def claim_reaction_alert(self, guild_id: int, message_id: int, *, repost: bool = False) -> bool:
        return await finish_thread(self._claim_reaction_alert, guild_id, message_id, int(repost))

    def _claim_reaction_alert(self, guild_id: int, message_id: int, alert_type: int) -> bool:
        with self._db.transaction() as conn:
            return conn.execute(
                "INSERT INTO reaction_alerts (guild_id, message_id, alert_type) VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                (guild_id, message_id, alert_type),
            ).rowcount == 1

    async def clear_reaction_alerts(self, guild_id: int, message_id: int | None = None, *, repost: bool = False) -> None:
        await finish_thread(self._clear_reaction_alerts, guild_id, message_id, int(repost))

    def _clear_reaction_alerts(self, guild_id: int, message_id: int | None, alert_type: int) -> None:
        with self._db.transaction() as conn:
            if message_id is None:
                conn.execute("DELETE FROM reaction_alerts WHERE guild_id = ?", (guild_id,))
            else:
                conn.execute(
                    "DELETE FROM reaction_alerts WHERE guild_id = ? AND message_id = ? AND alert_type = ?",
                    (guild_id, message_id, alert_type),
                )


def resolve_settings_store(support: Any, suite_directory: Path) -> SettingsStore:
    shared = getattr(support, "settings_store", None)
    if isinstance(shared, SettingsStore):
        return shared
    return SettingsStore(suite_directory)
