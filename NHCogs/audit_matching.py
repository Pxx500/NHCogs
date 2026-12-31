"""Match Discord audit entries to observed member updates."""

from datetime import timedelta

import discord

AUDIT_RECENCY = timedelta(seconds=30)


def member_role_delta(before, after) -> dict[str, list[int]]:
    old = {role.id for role in before.roles}
    new = {role.id for role in after.roles}
    return {
        "added": [role.id for role in after.roles if role.id not in old],
        "removed": [role.id for role in before.roles if role.id not in new],
    }


def audit_entry_matches(entry, guild_id, action, target_id, received_at) -> bool:
    return (
        entry.action is action
        and getattr(getattr(entry, "guild", None), "id", guild_id) == guild_id
        and getattr(entry.target, "id", None) == target_id
        and abs(entry.created_at.timestamp() - received_at) <= AUDIT_RECENCY.total_seconds()
    )


def role_entry_matches(entry, guild_id, target_id, received_at, delta) -> bool:
    return audit_entry_matches(
        entry, guild_id, discord.AuditLogAction.member_role_update, target_id, received_at,
    ) and role_entry_delta(entry) == {direction: set(roles) for direction, roles in delta.items()}


def role_entry_delta(entry) -> dict[str, set[int]]:
    return {
        direction: {role.id for role in getattr(source, "roles", ())}
        for source, direction in ((entry.before, "removed"), (entry.after, "added"))
    }
