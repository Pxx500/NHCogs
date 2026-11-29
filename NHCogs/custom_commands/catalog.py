from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from itertools import chain, groupby
from pathlib import Path
from types import MappingProxyType
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from NHCogs.storage import SQLiteConnectionManager

from .arguments import ArgumentSignatureError, argument_signature
from .migration_state import MigrationPhase

LINK_PREVIEW_LENGTH = 60
MAX_NAME_LENGTH = 100
MAX_RESPONSE_LENGTH = 2_000
MAX_ACCESS_IDS = 25
MIN_WEIGHT = 1
MAX_WEIGHT = 1_000
COOLDOWN_SCOPES = frozenset(("member", "channel", "guild"))
DELETED_USER_ID = 0xDE1
DELETED_USER_NAME = "Deleted User"
COMMAND_NAME_PATTERN = re.compile(r"^[^\s]+$")


def response_match_start(text: str, folded_query: str) -> int:
    folded = text.casefold()
    offset = folded.find(folded_query)
    if offset < 0 or len(folded) == len(text):
        return offset
    # Expansions such as ß -> ss shift the excerpt in the original response
    for index, char in enumerate(text):
        offset -= len(char.casefold())
        if offset < 0:
            return index
    return -1


def command_preview(content: str | None, match_start: int | None = None) -> str:
    if content is None:
        return "[redacted]"
    text = " ".join(content.split())
    if match_start is None and " " not in text and text.lstrip("<").lower().startswith(("http://", "https://")):
        try:
            url = urlsplit(text.removeprefix("<").removesuffix(">"))
            if url.hostname:
                path = unquote(url.path.rstrip("/"))
                destination = url.hostname + path
                if url.hostname in {"cdn.discordapp.com", "media.discordapp.net"} and path.startswith("/attachments/"):
                    destination = path.rsplit("/", 1)[-1]
                elif path.startswith("/wiki/"):
                    destination = path.removeprefix("/wiki/").replace("_", " ")
                if url.fragment:
                    destination += "#" + unquote(url.fragment)
                destination = " ".join(destination.split())
                if len(destination) > LINK_PREVIEW_LENGTH:
                    half = LINK_PREVIEW_LENGTH // 2
                    return destination[:half - 1] + "…" + destination[-half:]
                return destination
        except ValueError:
            pass
    start = max(0, (match_start or 0) - 15)
    end = start + 56
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


class CatalogError(Exception):
    pass


class CommandExists(CatalogError):
    pass


class CommandNotFound(CatalogError):
    pass


class StaleRevision(CatalogError):
    pass


class InvalidCommand(CatalogError):
    pass


@dataclass(frozen=True)
class ResponseDraft:
    content: str
    weight: int = 100
    response_id: str | None = None


@dataclass(frozen=True)
class CustomResponse:
    response_id: str
    display_order: int
    content: str
    weight: int


@dataclass(frozen=True)
class CommandEditor:
    user_id: int
    display_name: str
    first_edited_at: datetime
    last_edited_at: datetime


@dataclass(frozen=True)
class AccessRules:
    user_ids: tuple[int, ...] = ()
    role_ids: tuple[int, ...] = ()
    channel_ids: tuple[int, ...] = ()
    private_only: bool = False
    hide_preview: bool = False

    def __post_init__(self) -> None:
        for field_name in ("user_ids", "role_ids", "channel_ids"):
            values = getattr(self, field_name)
            if any(type(value) is not int or value <= 0 for value in values):
                raise InvalidCommand("Access IDs must be positive whole numbers")
            normalized = tuple(sorted(set(values)))
            if len(normalized) > MAX_ACCESS_IDS:
                raise InvalidCommand(f"Access allows at most {MAX_ACCESS_IDS} {field_name}")
            object.__setattr__(self, field_name, normalized)
        if type(self.private_only) is not bool or type(self.hide_preview) is not bool:
            raise InvalidCommand("Access switches must be true or false")

    @property
    def restricted(self) -> bool:
        return bool(self.user_ids or self.role_ids or self.channel_ids or self.private_only)

    @classmethod
    def from_row(cls, row: sqlite3.Row | None) -> AccessRules:
        if row is None or row["user_ids"] is None:
            return cls()
        return cls(
            user_ids=tuple(json.loads(row["user_ids"])),
            role_ids=tuple(json.loads(row["role_ids"])),
            channel_ids=tuple(json.loads(row["channel_ids"])),
            private_only=bool(row["private_only"]),
            hide_preview=bool(row["hide_preview"]),
        )

    def allows(
        self, *, user_id: int, role_ids: set[int], channel_id: int, private: bool,
    ) -> bool:
        if (self.user_ids or self.role_ids) and (
            user_id not in self.user_ids and not role_ids.intersection(self.role_ids)
        ):
            return False
        if self.channel_ids and channel_id not in self.channel_ids:
            return False
        return not self.private_only or private


@dataclass(frozen=True)
class CustomCommand:
    guild_id: int
    name: str
    author_id: int
    author_name: str
    created_at: datetime
    edited_at: datetime | None
    revision: int
    responses: tuple[CustomResponse, ...]
    cooldowns: Mapping[str, int]
    editors: tuple[CommandEditor, ...]
    access: AccessRules = field(default_factory=AccessRules)


def _to_timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _from_timestamp(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


def _required_timestamp(value: str | None, field: str) -> datetime:
    parsed = _from_timestamp(value)
    if parsed is None:
        raise RuntimeError(f"Custom command {field} timestamp is missing")
    return parsed


class CustomCommandCatalog:
    """Authoritative transaction owner for custom command definitions."""

    def __init__(self, database_path: Path):
        self._database_path = Path(database_path)
        self._db = SQLiteConnectionManager(self._database_path)

    def open(self) -> None:
        self._db.open()

    def close(self) -> None:
        self._db.close()

    async def initialize(self) -> None:
        await asyncio.to_thread(self._initialize_sync)

    def _initialize_sync(self) -> None:
        self._database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._db.transaction() as connection:
            connection.executescript(
                """CREATE TABLE IF NOT EXISTS custom_commands (
                       guild_id INTEGER NOT NULL,
                       name TEXT NOT NULL,
                       author_id INTEGER NOT NULL,
                       author_name TEXT NOT NULL,
                       created_at TEXT NOT NULL,
                       edited_at TEXT,
                       revision INTEGER NOT NULL,
                       PRIMARY KEY (guild_id, name)
                   );
                   CREATE TABLE IF NOT EXISTS custom_command_usage (
                       guild_id INTEGER NOT NULL,
                       channel_id INTEGER NOT NULL,
                       command_name TEXT NOT NULL,
                       day TEXT NOT NULL,
                       uses INTEGER NOT NULL,
                       PRIMARY KEY (guild_id, day, channel_id, command_name)
                   );
                   CREATE TABLE IF NOT EXISTS custom_command_responses (
                       response_id TEXT PRIMARY KEY,
                       guild_id INTEGER NOT NULL,
                       command_name TEXT NOT NULL,
                       display_order INTEGER NOT NULL,
                       content TEXT NOT NULL,
                       weight INTEGER NOT NULL,
                       UNIQUE (guild_id, command_name, display_order),
                       FOREIGN KEY (guild_id, command_name)
                           REFERENCES custom_commands(guild_id, name)
                           ON DELETE CASCADE
                   );
                   CREATE TABLE IF NOT EXISTS custom_command_cooldowns (
                       guild_id INTEGER NOT NULL,
                       command_name TEXT NOT NULL,
                       scope TEXT NOT NULL,
                       seconds INTEGER NOT NULL,
                       PRIMARY KEY (guild_id, command_name, scope),
                       FOREIGN KEY (guild_id, command_name)
                           REFERENCES custom_commands(guild_id, name)
                           ON DELETE CASCADE
                   );
                   CREATE TABLE IF NOT EXISTS custom_command_access (
                       guild_id INTEGER NOT NULL,
                       command_name TEXT NOT NULL,
                       user_ids TEXT NOT NULL,
                       role_ids TEXT NOT NULL,
                       channel_ids TEXT NOT NULL,
                       private_only INTEGER NOT NULL,
                       hide_preview INTEGER NOT NULL,
                       PRIMARY KEY (guild_id, command_name),
                       FOREIGN KEY (guild_id, command_name)
                           REFERENCES custom_commands(guild_id, name)
                           ON DELETE CASCADE
                   );
                   CREATE TABLE IF NOT EXISTS custom_command_editors (
                       guild_id INTEGER NOT NULL,
                       command_name TEXT NOT NULL,
                       user_id INTEGER NOT NULL,
                       display_name TEXT NOT NULL,
                       first_edited_at TEXT NOT NULL,
                       last_edited_at TEXT NOT NULL,
                       PRIMARY KEY (guild_id, command_name, user_id),
                       FOREIGN KEY (guild_id, command_name)
                           REFERENCES custom_commands(guild_id, name)
                           ON DELETE CASCADE
                   );"""
            )

    async def record_usage(
        self,
        guild_id: int,
        channel_id: int,
        command_name: str,
        *,
        occurred_at: datetime | None = None,
    ) -> None:
        day = (occurred_at or datetime.now(timezone.utc)).astimezone(timezone.utc).date()
        await asyncio.to_thread(
            self._record_usage_sync, guild_id, channel_id, command_name, day.isoformat()
        )

    def _record_usage_sync(
        self, guild_id: int, channel_id: int, command_name: str, day: str,
    ) -> None:
        with self._db.transaction() as connection:
            connection.execute(
                """INSERT INTO custom_command_usage VALUES (?, ?, ?, ?, 1)
                   ON CONFLICT (guild_id, day, channel_id, command_name)
                   DO UPDATE SET uses = uses + 1""",
                (guild_id, channel_id, command_name, day),
            )

    async def usage_counts(
        self,
        guild_id: int,
        *,
        channel_id: int | None,
        start_day: date,
        end_day: date,
    ) -> list[tuple[str, int]]:
        """Rank usage in UTC days, including start_day and excluding end_day."""
        return await asyncio.to_thread(
            self._usage_counts_sync, guild_id, channel_id,
            start_day.isoformat(), end_day.isoformat(),
        )

    def _usage_counts_sync(
        self, guild_id: int, channel_id: int | None, start_day: str, end_day: str,
    ) -> list[tuple[str, int]]:
        query = """SELECT command_name, SUM(uses) AS total FROM custom_command_usage
                   WHERE guild_id = ? AND day >= ? AND day < ?"""
        parameters: list[int | str] = [guild_id, start_day, end_day]
        if channel_id is not None:
            query += " AND channel_id = ?"
            parameters.append(channel_id)
        query += " GROUP BY command_name ORDER BY total DESC, command_name ASC"
        with self._db.connection() as connection:
            return [(row[0], row[1]) for row in connection.execute(query, parameters)]

    @staticmethod
    def normalize_name(name: str) -> str:
        normalized = name.strip().casefold()
        if (
            not normalized
            or len(normalized) > MAX_NAME_LENGTH
            or COMMAND_NAME_PATTERN.fullmatch(normalized) is None
        ):
            raise InvalidCommand(
                "Command names must be one word with no spaces and no more than "
                f"{MAX_NAME_LENGTH} characters"
            )
        return normalized

    @staticmethod
    def _validated_cooldowns(
        cooldowns: Mapping[str, int] | None,
    ) -> dict[str, int]:
        validated: dict[str, int] = {}
        for scope, seconds in (cooldowns or {}).items():
            normalized_scope = scope.casefold()
            if normalized_scope not in COOLDOWN_SCOPES:
                raise InvalidCommand(f"Unknown cooldown scope: {scope}")
            if type(seconds) is not int or seconds <= 0:
                raise InvalidCommand("Cooldowns must be positive whole seconds")
            validated[normalized_scope] = seconds
        return validated

    @staticmethod
    def _validated_responses(
        responses: Sequence[ResponseDraft],
    ) -> tuple[CustomResponse, ...]:
        if not responses:
            raise InvalidCommand("At least one response is required")
        validated = []
        signatures = []
        response_ids: set[str] = set()
        for display_order, response in enumerate(responses):
            if not response.content.strip():
                raise InvalidCommand("Responses cannot be empty")
            if len(response.content) > MAX_RESPONSE_LENGTH:
                raise InvalidCommand("Responses cannot be longer than 2000 characters")
            if type(response.weight) is not int or not MIN_WEIGHT <= response.weight <= MAX_WEIGHT:
                raise InvalidCommand("Response weights must be whole numbers from 1 to 1000")
            try:
                signatures.append(argument_signature(response.content))
            except ArgumentSignatureError as error:
                raise InvalidCommand(str(error)) from error
            response_id = response.response_id or str(uuid4())
            if response_id in response_ids:
                raise InvalidCommand("Response IDs must be unique")
            response_ids.add(response_id)
            validated.append(
                CustomResponse(
                    response_id=response_id,
                    display_order=display_order,
                    content=response.content,
                    weight=response.weight,
                )
            )
        if any(signature != signatures[0] for signature in signatures[1:]):
            raise InvalidCommand("Every response must use the same arguments")
        return tuple(validated)

    async def create(
        self,
        *,
        guild_id: int,
        name: str,
        author_id: int,
        author_name: str,
        responses: Sequence[ResponseDraft],
        cooldowns: Mapping[str, int] | None = None,
        access: AccessRules | None = None,
        created_at: datetime | None = None,
    ) -> CustomCommand:
        normalized = self.normalize_name(name)
        validated_responses = self._validated_responses(responses)
        validated_cooldowns = self._validated_cooldowns(cooldowns)
        created = created_at or datetime.now(timezone.utc)
        return await asyncio.to_thread(
            self._create_sync,
            guild_id=guild_id,
            name=normalized,
            author_id=author_id,
            author_name=author_name,
            responses=validated_responses,
            cooldowns=validated_cooldowns,
            access=access or AccessRules(),
            created_at=created,
        )

    def _create_sync(
        self,
        *,
        guild_id: int,
        name: str,
        author_id: int,
        author_name: str,
        responses: tuple[CustomResponse, ...],
        cooldowns: Mapping[str, int],
        access: AccessRules,
        created_at: datetime,
    ) -> CustomCommand:
        with self._db.transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if self._command_exists(connection, guild_id, name):
                raise CommandExists(name)
            self._insert_command(
                connection,
                guild_id=guild_id,
                name=name,
                author_id=author_id,
                author_name=author_name,
                created_at=created_at,
                edited_at=None,
                revision=1,
                responses=responses,
                cooldowns=cooldowns,
                editors=(),
                access=access,
            )
            return self._read_command(connection, guild_id, name)

    @staticmethod
    def _command_exists(
        connection: sqlite3.Connection, guild_id: int, name: str
    ) -> bool:
        return (
            connection.execute(
                "SELECT 1 FROM custom_commands WHERE guild_id = ? AND name = ?",
                (guild_id, name),
            ).fetchone()
            is not None
        )

    @staticmethod
    def _insert_responses(
        connection: sqlite3.Connection,
        guild_id: int,
        name: str,
        responses: Sequence[CustomResponse],
    ) -> None:
        connection.executemany(
            """INSERT INTO custom_command_responses
               (response_id, guild_id, command_name, display_order, content, weight)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                (
                    response.response_id,
                    guild_id,
                    name,
                    response.display_order,
                    response.content,
                    response.weight,
                )
                for response in responses
            ),
        )

    @staticmethod
    def _insert_cooldowns(
        connection: sqlite3.Connection,
        guild_id: int,
        name: str,
        cooldowns: Mapping[str, int],
    ) -> None:
        connection.executemany(
            """INSERT INTO custom_command_cooldowns
               (guild_id, command_name, scope, seconds) VALUES (?, ?, ?, ?)""",
            ((guild_id, name, scope, seconds) for scope, seconds in cooldowns.items()),
        )

    @staticmethod
    def _insert_editors(
        connection: sqlite3.Connection,
        guild_id: int,
        name: str,
        editors: Sequence[CommandEditor],
    ) -> None:
        connection.executemany(
            """INSERT INTO custom_command_editors
               (guild_id, command_name, user_id, display_name,
                first_edited_at, last_edited_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                (
                    guild_id,
                    name,
                    editor.user_id,
                    editor.display_name,
                    _to_timestamp(editor.first_edited_at),
                    _to_timestamp(editor.last_edited_at),
                )
                for editor in editors
            ),
        )

    @staticmethod
    def _write_access(
        connection: sqlite3.Connection, guild_id: int, name: str, access: AccessRules,
    ) -> None:
        connection.execute(
            """INSERT INTO custom_command_access
               (guild_id, command_name, user_ids, role_ids, channel_ids,
                private_only, hide_preview) VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT (guild_id, command_name) DO UPDATE SET
                   user_ids = excluded.user_ids, role_ids = excluded.role_ids,
                   channel_ids = excluded.channel_ids,
                   private_only = excluded.private_only,
                   hide_preview = excluded.hide_preview""",
            (guild_id, name, json.dumps(access.user_ids), json.dumps(access.role_ids),
             json.dumps(access.channel_ids), int(access.private_only),
             int(access.hide_preview)),
        )

    def _insert_command(
        self,
        connection: sqlite3.Connection,
        *,
        guild_id: int,
        name: str,
        author_id: int,
        author_name: str,
        created_at: datetime,
        edited_at: datetime | None,
        revision: int,
        responses: Sequence[CustomResponse],
        cooldowns: Mapping[str, int],
        editors: Sequence[CommandEditor],
        access: AccessRules | None = None,
    ) -> None:
        connection.execute(
            """INSERT INTO custom_commands
               (guild_id, name, author_id, author_name, created_at, edited_at, revision)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (
                guild_id,
                name,
                author_id,
                author_name,
                _to_timestamp(created_at),
                _to_timestamp(edited_at) if edited_at is not None else None,
                revision,
            ),
        )
        self._insert_responses(connection, guild_id, name, responses)
        self._insert_cooldowns(connection, guild_id, name, cooldowns)
        self._insert_editors(connection, guild_id, name, editors)
        self._write_access(connection, guild_id, name, access or AccessRules())

    def _read_command(
        self, connection: sqlite3.Connection, guild_id: int, name: str
    ) -> CustomCommand:
        row = connection.execute(
            "SELECT * FROM custom_commands WHERE guild_id = ? AND name = ?",
            (guild_id, name),
        ).fetchone()
        if row is None:
            raise CommandNotFound(name)
        responses = tuple(
            CustomResponse(
                response_id=response["response_id"],
                display_order=response["display_order"],
                content=response["content"],
                weight=response["weight"],
            )
            for response in connection.execute(
                """SELECT * FROM custom_command_responses
                   WHERE guild_id = ? AND command_name = ? ORDER BY display_order""",
                (guild_id, name),
            )
        )
        cooldowns = MappingProxyType(
            {
                cooldown["scope"]: cooldown["seconds"]
                for cooldown in connection.execute(
                    """SELECT * FROM custom_command_cooldowns
                       WHERE guild_id = ? AND command_name = ? ORDER BY scope""",
                    (guild_id, name),
                )
            }
        )
        editors = tuple(
            CommandEditor(
                user_id=editor["user_id"],
                display_name=editor["display_name"],
                first_edited_at=_required_timestamp(
                    editor["first_edited_at"], "first edit"
                ),
                last_edited_at=_required_timestamp(
                    editor["last_edited_at"], "last edit"
                ),
            )
            for editor in connection.execute(
                """SELECT * FROM custom_command_editors
                   WHERE guild_id = ? AND command_name = ? ORDER BY first_edited_at, user_id""",
                (guild_id, name),
            )
        )
        access_row = connection.execute(
            """SELECT * FROM custom_command_access
               WHERE guild_id = ? AND command_name = ?""", (guild_id, name),
        ).fetchone()
        access = AccessRules.from_row(access_row)
        created_at = _required_timestamp(row["created_at"], "creation")
        return CustomCommand(
            guild_id=row["guild_id"],
            name=row["name"],
            author_id=row["author_id"],
            author_name=row["author_name"],
            created_at=created_at,
            edited_at=_from_timestamp(row["edited_at"]),
            revision=row["revision"],
            responses=responses,
            cooldowns=cooldowns,
            editors=editors,
            access=access,
        )

    async def get(self, guild_id: int, name: str) -> CustomCommand | None:
        normalized = self.normalize_name(name)
        return await asyncio.to_thread(self._get_sync, guild_id, normalized)

    def _get_sync(self, guild_id: int, name: str) -> CustomCommand | None:
        with self._db.connection() as connection:
            if not self._command_exists(connection, guild_id, name):
                return None
            return self._read_command(connection, guild_id, name)

    async def matching_names(
        self, guild_id: int, query: str, *, user_id: int, role_ids: set[int],
        channel_id: int, private: bool,
    ) -> list[str]:
        """Read names and access rules in one query without loading response bodies."""
        def read() -> list[str]:
            with self._db.connection() as connection:
                rows = connection.execute(
                    """SELECT c.name, a.user_ids, a.role_ids, a.channel_ids,
                              a.private_only, a.hide_preview
                       FROM custom_commands AS c LEFT JOIN custom_command_access AS a
                       ON a.guild_id = c.guild_id AND a.command_name = c.name
                       WHERE c.guild_id = ? AND c.name != 'list' AND instr(c.name, ?) > 0
                       ORDER BY (instr(c.name, ?) = 1) DESC, c.name""",
                    (guild_id, query, query),
                )
                return [
                    row["name"] for row in rows
                    if AccessRules.from_row(row).allows(
                        user_id=user_id, role_ids=role_ids, channel_id=channel_id, private=private,
                    )
                ]

        return await asyncio.to_thread(read)

    async def browse(self, guild_id: int, query: str, *, search_text: bool, **access) -> list[tuple[str, str]]:
        """Return accessible names and excerpts, with name hits first."""
        folded_query = " ".join(query.split()).casefold()

        def read():
            results = []
            with self._db.connection() as connection:
                rows = connection.execute(
                    """SELECT c.name, a.user_ids, a.role_ids, a.channel_ids, a.private_only, a.hide_preview,
                              CASE WHEN a.hide_preview = 1 THEN NULL ELSE r.content END AS content
                       FROM custom_commands c JOIN custom_command_responses r
                         ON r.guild_id = c.guild_id AND r.command_name = c.name
                       LEFT JOIN custom_command_access a ON a.guild_id = c.guild_id AND a.command_name = c.name
                       WHERE c.guild_id = ? AND c.name != 'list' ORDER BY c.name, r.display_order""",
                    (guild_id,),
                )
                for name, responses in groupby(rows, key=lambda row: row["name"]):
                    first = next(responses)
                    if not AccessRules.from_row(first).allows(**access):
                        continue
                    name_offset = name.find(folded_query)
                    if name_offset >= 0:
                        rank = int(name_offset != 0)
                        extra_responses = 0
                        if not folded_query and first["content"] is not None:
                            extra_responses = sum(1 for _ in responses)
                        preview = f"{1 + extra_responses} responses" if extra_responses else command_preview(first["content"])
                    elif search_text and first["content"] is not None:
                        for row in chain((first,), responses):
                            text = " ".join(row["content"].split())
                            offset = response_match_start(text, folded_query)
                            if offset >= 0:
                                preview = command_preview(text, offset)
                                break
                        else:
                            continue
                        rank = 2
                    else:
                        continue
                    results.append((rank, name, preview))
            return [(name, preview) for _, name, preview in sorted(results)]

        return await asyncio.to_thread(read)

    async def list_commands(self, guild_id: int) -> tuple[CustomCommand, ...]:
        return await asyncio.to_thread(self._list_commands_sync, guild_id)

    def _list_commands_sync(self, guild_id: int) -> tuple[CustomCommand, ...]:
        with self._db.connection() as connection:
            names = tuple(
                row["name"]
                for row in connection.execute(
                    "SELECT name FROM custom_commands WHERE guild_id = ? ORDER BY name",
                    (guild_id,),
                )
            )
            return tuple(self._read_command(connection, guild_id, name) for name in names)

    async def edit(
        self,
        *,
        guild_id: int,
        name: str,
        expected_revision: int,
        editor_id: int,
        editor_name: str,
        responses: Sequence[ResponseDraft] | None = None,
        cooldowns: Mapping[str, int] | None = None,
        access: AccessRules | None = None,
        edited_at: datetime | None = None,
    ) -> CustomCommand:
        normalized = self.normalize_name(name)
        validated_responses = (
            self._validated_responses(responses) if responses is not None else None
        )
        validated_cooldowns = (
            self._validated_cooldowns(cooldowns) if cooldowns is not None else None
        )
        return await asyncio.to_thread(
            self._edit_sync,
            guild_id=guild_id,
            name=normalized,
            expected_revision=expected_revision,
            editor_id=editor_id,
            editor_name=editor_name,
            responses=validated_responses,
            cooldowns=validated_cooldowns,
            access=access,
            edited_at=edited_at or datetime.now(timezone.utc),
        )

    def _edit_sync(
        self,
        *,
        guild_id: int,
        name: str,
        expected_revision: int,
        editor_id: int,
        editor_name: str,
        responses: tuple[CustomResponse, ...] | None,
        cooldowns: Mapping[str, int] | None,
        access: AccessRules | None,
        edited_at: datetime,
    ) -> CustomCommand:
        with self._db.transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                "SELECT revision FROM custom_commands WHERE guild_id = ? AND name = ?",
                (guild_id, name),
            ).fetchone()
            if current is None:
                raise CommandNotFound(name)
            if current["revision"] != expected_revision:
                raise StaleRevision(name)
            connection.execute(
                """UPDATE custom_commands SET edited_at = ?, revision = revision + 1
                   WHERE guild_id = ? AND name = ?""",
                (_to_timestamp(edited_at), guild_id, name),
            )
            if responses is not None:
                connection.execute(
                    "DELETE FROM custom_command_responses WHERE guild_id = ? AND command_name = ?",
                    (guild_id, name),
                )
                self._insert_responses(connection, guild_id, name, responses)
            if cooldowns is not None:
                connection.execute(
                    "DELETE FROM custom_command_cooldowns WHERE guild_id = ? AND command_name = ?",
                    (guild_id, name),
                )
                self._insert_cooldowns(connection, guild_id, name, cooldowns)
            if access is not None:
                self._write_access(connection, guild_id, name, access)
            timestamp = _to_timestamp(edited_at)
            connection.execute(
                """INSERT INTO custom_command_editors
                   (guild_id, command_name, user_id, display_name,
                    first_edited_at, last_edited_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(guild_id, command_name, user_id) DO UPDATE SET
                       display_name = excluded.display_name,
                       last_edited_at = excluded.last_edited_at""",
                (guild_id, name, editor_id, editor_name, timestamp, timestamp),
            )
            return self._read_command(connection, guild_id, name)

    async def delete(
        self, *, guild_id: int, name: str, expected_revision: int
    ) -> None:
        normalized = self.normalize_name(name)
        await asyncio.to_thread(
            self._delete_sync,
            guild_id,
            normalized,
            expected_revision,
        )

    def _delete_sync(self, guild_id: int, name: str, expected_revision: int) -> None:
        with self._db.transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT revision FROM custom_commands WHERE guild_id = ? AND name = ?",
                (guild_id, name),
            ).fetchone()
            if row is None:
                raise CommandNotFound(name)
            if row["revision"] != expected_revision:
                raise StaleRevision(name)
            connection.execute(
                "DELETE FROM custom_commands WHERE guild_id = ? AND name = ?",
                (guild_id, name),
            )

    async def redact_user(self, user_id: int, *, redact_access: bool = True) -> int:
        """Redact attribution and optionally anonymize individual access IDs."""
        return await asyncio.to_thread(self._redact_user_sync, user_id, redact_access)

    def _redact_user_sync(self, user_id: int, redact_access: bool) -> int:
        with self._db.transaction() as connection:
            author_result = connection.execute(
                """UPDATE custom_commands SET author_id = ?, author_name = ?
                   WHERE author_id = ?""",
                (DELETED_USER_ID, DELETED_USER_NAME, user_id),
            )
            editor_rows = tuple(
                connection.execute(
                    "SELECT * FROM custom_command_editors WHERE user_id = ?",
                    (user_id,),
                )
            )
            for editor in editor_rows:
                existing = connection.execute(
                    """SELECT * FROM custom_command_editors
                       WHERE guild_id = ? AND command_name = ? AND user_id = ?""",
                    (
                        editor["guild_id"],
                        editor["command_name"],
                        DELETED_USER_ID,
                    ),
                ).fetchone()
                if existing is None:
                    connection.execute(
                        """UPDATE custom_command_editors
                           SET user_id = ?, display_name = ?
                           WHERE guild_id = ? AND command_name = ? AND user_id = ?""",
                        (
                            DELETED_USER_ID,
                            DELETED_USER_NAME,
                            editor["guild_id"],
                            editor["command_name"],
                            user_id,
                        ),
                    )
                    continue
                connection.execute(
                    """UPDATE custom_command_editors
                       SET display_name = ?, first_edited_at = ?, last_edited_at = ?
                       WHERE guild_id = ? AND command_name = ? AND user_id = ?""",
                    (
                        DELETED_USER_NAME,
                        min(existing["first_edited_at"], editor["first_edited_at"]),
                        max(existing["last_edited_at"], editor["last_edited_at"]),
                        editor["guild_id"],
                        editor["command_name"],
                        DELETED_USER_ID,
                    ),
                )
                connection.execute(
                    """DELETE FROM custom_command_editors
                       WHERE guild_id = ? AND command_name = ? AND user_id = ?""",
                    (editor["guild_id"], editor["command_name"], user_id),
                )
            if not redact_access:
                return author_result.rowcount + len(editor_rows)
            redacted_accesses = 0
            for row in tuple(connection.execute("SELECT * FROM custom_command_access")):
                allowed = json.loads(row["user_ids"])
                if user_id not in allowed:
                    continue
                allowed = sorted({
                    DELETED_USER_ID if member_id == user_id else member_id
                    for member_id in allowed
                })
                connection.execute(
                    """UPDATE custom_command_access SET user_ids = ?
                       WHERE guild_id = ? AND command_name = ?""",
                    (json.dumps(allowed), row["guild_id"], row["command_name"]),
                )
                connection.execute(
                    """UPDATE custom_commands SET revision = revision + 1
                       WHERE guild_id = ? AND name = ?""",
                    (row["guild_id"], row["command_name"]),
                )
                redacted_accesses += 1
            return author_result.rowcount + len(editor_rows) + redacted_accesses

    async def import_all(self, commands: Sequence[CustomCommand]) -> None:
        await asyncio.to_thread(self._import_all_sync, tuple(commands), None)

    async def import_migration(
        self,
        commands: Sequence[CustomCommand],
        *,
        source_digest: str,
        destination_digest: str,
    ) -> None:
        await asyncio.to_thread(
            self._import_all_sync,
            tuple(commands),
            (source_digest, destination_digest),
        )

    def _import_all_sync(
        self,
        commands: tuple[CustomCommand, ...],
        migration_digests: tuple[str, str] | None,
    ) -> None:
        validated = []
        seen: set[tuple[int, str]] = set()
        for command in commands:
            name = self.normalize_name(command.name)
            key = (command.guild_id, name)
            if key in seen:
                raise InvalidCommand(f"Duplicate imported command: {name}")
            seen.add(key)
            responses = self._validated_responses(
                tuple(
                    ResponseDraft(
                        content=response.content,
                        weight=response.weight,
                        response_id=response.response_id,
                    )
                    for response in command.responses
                )
            )
            cooldowns = self._validated_cooldowns(command.cooldowns)
            expected = CustomCommand(
                guild_id=command.guild_id,
                name=name,
                author_id=command.author_id,
                author_name=command.author_name,
                created_at=command.created_at,
                edited_at=command.edited_at,
                revision=command.revision,
                responses=responses,
                cooldowns=MappingProxyType(cooldowns),
                editors=command.editors,
                access=command.access,
            )
            validated.append(expected)
        expected_commands = tuple(
            sorted(validated, key=lambda command: (command.guild_id, command.name))
        )
        if expected_commands != tuple(
            sorted(commands, key=lambda command: (command.guild_id, command.name))
        ):
            raise RuntimeError("Imported custom commands changed during validation")
        with self._db.transaction() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if migration_digests is not None:
                source_digest, _destination_digest = migration_digests
                state = connection.execute(
                    """SELECT phase, source_digest
                       FROM custom_command_migration_state WHERE singleton = 1"""
                ).fetchone()
                if (
                    state is None
                    or state["phase"] != MigrationPhase.PLANNED.value
                    or state["source_digest"] != source_digest
                ):
                    raise RuntimeError("Migration plan state changed before import")
                existing_count = connection.execute(
                    "SELECT COUNT(*) FROM custom_commands"
                ).fetchone()[0]
                if existing_count:
                    raise RuntimeError("Migration destination is not empty")
            for command in validated:
                if self._command_exists(connection, command.guild_id, command.name):
                    raise CommandExists(command.name)
                self._insert_command(
                    connection,
                    guild_id=command.guild_id,
                    name=command.name,
                    author_id=command.author_id,
                    author_name=command.author_name,
                    created_at=command.created_at,
                    edited_at=command.edited_at,
                    revision=command.revision,
                    responses=command.responses,
                    cooldowns=command.cooldowns,
                    editors=command.editors,
                    access=command.access,
                )
            if migration_digests is None:
                stored = tuple(
                    self._read_command(connection, command.guild_id, command.name)
                    for command in validated
                )
                expected_stored = tuple(validated)
            else:
                imported_keys = connection.execute(
                    "SELECT guild_id, name FROM custom_commands ORDER BY guild_id, name"
                ).fetchall()
                stored = tuple(
                    self._read_command(connection, row["guild_id"], row["name"])
                    for row in imported_keys
                )
                expected_stored = expected_commands
            if stored != expected_stored:
                raise RuntimeError("Imported custom commands failed read-back verification")
            if migration_digests is not None:
                source_digest, destination_digest = migration_digests
                connection.execute(
                    """UPDATE custom_command_migration_state
                       SET phase = ?, source_digest = ?, destination_digest = ?,
                           updated_at = ? WHERE singleton = 1""",
                    (
                        MigrationPhase.IMPORTED_NOT_ACTIVE.value,
                        source_digest,
                        destination_digest,
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
