"""Name histories in the NHModeration database."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path

from NHCogs.storage import connect, finish_thread

GLOBAL_SCOPE = 0
USERNAME = "past_names"
DISPLAY_NAME = "past_display_names"
NICKNAME = "past_nicks"
HISTORY_LIMIT = 20


def profile_settings_migration(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE moderation_name_tracking (
               guild_id INTEGER PRIMARY KEY,
               enabled INTEGER NOT NULL CHECK (enabled IN (0, 1))
           )"""
    )
    connection.execute(
        "CREATE INDEX moderation_name_history_user ON moderation_name_history(user_id)"
    )


def import_tracking_settings(
    db: sqlite3.Connection, guild_id: int, config: dict
) -> None:
    rules = (
        (GLOBAL_SCOPE, config.get("GLOBAL", {}).get("track_all_names", True)),
        (guild_id, config.get("GUILD", {}).get(str(guild_id), {}).get("track_nicknames", True)),
    )
    db.executemany(
        "INSERT INTO moderation_name_tracking (guild_id, enabled) VALUES (?, ?) ON CONFLICT DO NOTHING",
        rules,
    )


class ProfileStore:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._write_lock = asyncio.Lock()

    async def record_user_update(self, before, after) -> None:
        changes = tuple(
            (category, previous)
            for category, previous, current in (
                (USERNAME, before.name, after.name),
                (DISPLAY_NAME, before.display_name, after.display_name),
            )
            if previous and previous != current
        )
        if changes:
            await self._write_history(GLOBAL_SCOPE, after.id, changes)

    async def record_member_update(self, before, after) -> None:
        if before.nick and before.nick != after.nick:
            await self._write_history(after.guild.id, after.id, ((NICKNAME, before.nick),))

    async def _write_history(
        self, scope: int, user_id: int, changes: tuple[tuple[str, str], ...]
    ) -> None:
        async with self._write_lock:
            await finish_thread(self._remember, scope, user_id, changes)

    def _remember(
        self, scope: int, user_id: int, changes: tuple[tuple[str, str], ...]
    ) -> None:
        with closing(connect(self._path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM moderation_name_tracking WHERE guild_id IN (0, ?) AND enabled = 0",
                (scope,),
            ).fetchone():
                return
            for category, previous in changes:
                key = (scope, user_id, category)
                values = [
                    row[0] for row in db.execute(
                        """SELECT name FROM moderation_name_history
                           WHERE guild_id = ? AND user_id = ? AND category = ?
                             AND name IS NOT NULL AND name != ? ORDER BY position""",
                        (*key, previous),
                    )
                ]
                values.append(previous)
                db.execute(
                    "DELETE FROM moderation_name_history WHERE guild_id = ? AND user_id = ? AND category = ?",
                    key,
                )
                db.executemany(
                    """INSERT INTO moderation_name_history
                       (guild_id, user_id, category, position, name) VALUES (?, ?, ?, ?, ?)""",
                    ((*key, position, name) for position, name in enumerate(values[-HISTORY_LIMIT:])),
                )

    async def histories(self, guild_id: int, user_id: int) -> dict[str, list[str]]:
        return await asyncio.to_thread(self._histories, guild_id, user_id)

    def _histories(self, guild_id: int, user_id: int) -> dict[str, list[str]]:
        groups = {USERNAME: [], DISPLAY_NAME: [], NICKNAME: []}
        with closing(connect(self._path)) as db:
            for category, name in db.execute(
                """SELECT category, name FROM moderation_name_history
                   WHERE user_id = ? AND name IS NOT NULL AND name != ''
                     AND ((guild_id = 0 AND category IN (?, ?)) OR (guild_id = ? AND category = ?))
                   ORDER BY position""",
                (user_id, USERNAME, DISPLAY_NAME, guild_id, NICKNAME),
            ):
                groups[category].append(name)
        return groups
