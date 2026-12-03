"""Shared SQLite schema and migrations for achievements.sqlite."""

from __future__ import annotations

import sqlite3

from NHCogs.storage import apply_migrations


def _create_achievements_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS achievement_awards (
            award_id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            achievement_key TEXT NOT NULL,
            ordinal INTEGER,
            awarded_at TEXT NOT NULL,
            revoked_at TEXT,
            source_channel_id INTEGER,
            source_message_id INTEGER,
            gate_operation_id INTEGER,
            state TEXT NOT NULL DEFAULT 'active'
                CHECK (state IN ('pending', 'active', 'revoked'))
        )
        """
    )
    connection.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS achievement_boolean_active
        ON achievement_awards (guild_id, user_id, achievement_key)
        WHERE ordinal IS NULL AND state IN ('pending', 'active')
        """
    )
    connection.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS achievement_ordinal_active
        ON achievement_awards (
            guild_id, user_id, achievement_key, ordinal
        )
        WHERE ordinal IS NOT NULL
            AND state IN ('pending', 'active')
        """
    )
    connection.execute("DROP INDEX IF EXISTS achievement_ordinal_unique")
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS achievement_profile_lookup
        ON achievement_awards (guild_id, user_id, state)
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS achievement_bootstrap (
            guild_id INTEGER PRIMARY KEY,
            completed_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS achievement_definitions (
            guild_id INTEGER NOT NULL,
            achievement_key TEXT NOT NULL,
            display_name TEXT NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('boolean', 'repeatable')),
            role_id INTEGER,
            grantable INTEGER NOT NULL DEFAULT 1,
            revocable INTEGER NOT NULL DEFAULT 1,
            display_order INTEGER NOT NULL,
            PRIMARY KEY (guild_id, achievement_key)
        )
        """
    )
    connection.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS achievement_definition_role
        ON achievement_definitions (guild_id, role_id)
        WHERE role_id IS NOT NULL
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS gate_increment_operations (
            operation_id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            channel_id INTEGER NOT NULL,
            source_message_id INTEGER NOT NULL,
            moderator_id INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            state TEXT NOT NULL,
            selected_count INTEGER NOT NULL,
            completed_count INTEGER NOT NULL DEFAULT 0,
            failed_count INTEGER NOT NULL DEFAULT 0,
            conflict_count INTEGER NOT NULL DEFAULT 0,
            result_channel_id INTEGER,
            result_message_id INTEGER,
            published_completed_count INTEGER NOT NULL DEFAULT 0,
            lease_token TEXT,
            publication_token TEXT,
            UNIQUE (guild_id, channel_id, source_message_id)
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS gate_increment_members (
            operation_id INTEGER NOT NULL,
            position INTEGER NOT NULL,
            user_id INTEGER,
            expected_gate_role_ids TEXT NOT NULL,
            target_role_id INTEGER,
            state TEXT NOT NULL,
            failure_code TEXT,
            grant_solo INTEGER NOT NULL DEFAULT 0,
            moderation_logged INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (operation_id, position),
            UNIQUE (operation_id, user_id),
            FOREIGN KEY (operation_id)
                REFERENCES gate_increment_operations (operation_id)
                ON DELETE CASCADE
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS gate_increment_achievements (
            operation_id INTEGER NOT NULL,
            achievement_key TEXT NOT NULL,
            display_name TEXT NOT NULL,
            role_id INTEGER,
            position INTEGER NOT NULL,
            PRIMARY KEY (operation_id, achievement_key),
            UNIQUE (operation_id, position),
            FOREIGN KEY (operation_id)
                REFERENCES gate_increment_operations (operation_id)
                ON DELETE CASCADE
        )
        """
    )
    operation_columns = {
        row["name"]
        for row in connection.execute("PRAGMA table_info(gate_increment_operations)")
    }
    added_publication_count = "published_completed_count" not in operation_columns
    if added_publication_count:
        connection.execute(
            """
            ALTER TABLE gate_increment_operations
            ADD COLUMN published_completed_count INTEGER NOT NULL DEFAULT 0
            """
        )
    member_columns = {
        row["name"]
        for row in connection.execute("PRAGMA table_info(gate_increment_members)")
    }
    added_moderation_log_state = "moderation_logged" not in member_columns
    if added_moderation_log_state:
        connection.execute(
            """
            ALTER TABLE gate_increment_members
            ADD COLUMN moderation_logged INTEGER NOT NULL DEFAULT 0
            """
        )
    if added_publication_count:
        connection.execute(
            """
            UPDATE gate_increment_operations
            SET published_completed_count = completed_count
            WHERE result_message_id IS NOT NULL
            """
        )
    if added_moderation_log_state:
        connection.execute(
            """
            UPDATE gate_increment_members
            SET moderation_logged = 1
            WHERE state = 'completed'
            """
        )


ACHIEVEMENTS_MIGRATIONS = (_create_achievements_schema,)


def initialize_achievements_schema(connection: sqlite3.Connection) -> None:
    apply_migrations(
        connection,
        ACHIEVEMENTS_MIGRATIONS,
        label="NHMisc achievements",
    )
