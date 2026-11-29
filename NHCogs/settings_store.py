"""Small per-feature settings in the suite's shared SQLite database."""

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from .storage import apply_migrations, connect


@dataclass(frozen=True)
class GallerySettings:
    channels: frozenset[int] = frozenset()
    role_id: int | None = None
    delay: int = 0


def _create_gallery(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE gallery (
               guild_id INTEGER PRIMARY KEY,
               channels TEXT NOT NULL,
               role_id INTEGER,
               delay INTEGER NOT NULL CHECK (delay BETWEEN 0 AND 3600)
           )"""
    )


class SettingsStore:
    def __init__(self, suite_directory: Path) -> None:
        self.path = suite_directory / "settings.sqlite"

    async def initialize(self) -> None:
        await asyncio.to_thread(self._initialize)

    def _initialize(self) -> None:
        with closing(connect(self.path)) as connection:
            apply_migrations(connection, (_create_gallery,), label="NHCogs settings")

    async def load_galleries(self) -> dict[int, GallerySettings]:
        return await asyncio.to_thread(self._load_galleries)

    def _load_galleries(self) -> dict[int, GallerySettings]:
        with closing(connect(self.path)) as connection:
            return {
                row["guild_id"]: GallerySettings(
                    frozenset(json.loads(row["channels"])), row["role_id"], row["delay"]
                )
                for row in connection.execute("SELECT guild_id, channels, role_id, delay FROM gallery")
            }

    async def save_gallery(self, guild_id: int, settings: GallerySettings) -> None:
        await asyncio.to_thread(self._save_gallery, guild_id, settings)

    def _save_gallery(self, guild_id: int, settings: GallerySettings) -> None:
        with closing(connect(self.path)) as connection, connection:
            if settings == GallerySettings():
                connection.execute("DELETE FROM gallery WHERE guild_id = ?", (guild_id,))
                return
            connection.execute(
                """INSERT INTO gallery (guild_id, channels, role_id, delay) VALUES (?, ?, ?, ?)
                   ON CONFLICT(guild_id) DO UPDATE SET
                       channels = excluded.channels, role_id = excluded.role_id, delay = excluded.delay""",
                (guild_id, json.dumps(sorted(settings.channels)), settings.role_id, settings.delay),
            )
