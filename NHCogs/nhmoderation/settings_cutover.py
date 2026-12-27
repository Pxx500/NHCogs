"""Prepare and apply the optional, operator-verified settings cutover."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from NHCogs.settings_store import SettingsNamespace, SettingsStore

from .case_import import RedSnapshot, snapshot_id
from .models import ROLE_SANCTIONS
from .removal_commands import DEFAULT_BAN_DAYS, MAX_BAN_DAYS

CUTOVER_MARKER = "red_moderation_cutover_snapshot"
RED_MUTE_DURATION_LIMIT = 365_000 * 86_400


def snapshot_settings(snapshot: RedSnapshot, verified_channel: int | None) -> dict:
    guild_settings = snapshot.mod.get("GUILD", {}).get(str(snapshot.guild_id), {})
    days = guild_settings.get("default_days", DEFAULT_BAN_DAYS)
    if type(days) is not int or not DEFAULT_BAN_DAYS <= days <= MAX_BAN_DAYS:
        raise ValueError("Red default ban cleanup must be between 0 and 7 days")

    values = {"ban_days": days, "dm_enabled": True, "dm_showmoderator": True}
    mute_role_id = snapshot.mute_role_id
    if mute_role_id is not None:
        values["mute_role_id"] = mute_role_id

    duration = snapshot.mute_settings.get("default_time")
    if duration is None:
        duration = 0
    if (
        type(duration) not in (int, float)
        or not 0 <= duration < RED_MUTE_DURATION_LIMIT
        or int(duration) != duration
    ):
        raise ValueError("Red default mute duration must be a nonnegative whole number of seconds")
    if duration:
        values["mute_duration_seconds"] = int(duration)

    if verified_channel is not None:
        original = snapshot_id(snapshot.log_settings.get("mod_log"), "Red ModLog channel")
        if verified_channel != original:
            raise ValueError("The verified transparency channel does not match the snapshot ModLog channel")
        values["transparency_channel_id"] = verified_channel
    return values


@dataclass
class SettingsCutover:
    namespace: SettingsNamespace
    guild_id: int
    digest: str
    payload: dict | None

    @classmethod
    async def prepare(
        cls, settings_directory: Path, snapshot: RedSnapshot, verified_channel: int | None
    ) -> SettingsCutover:
        updates = snapshot_settings(snapshot, verified_channel)
        store = SettingsStore(settings_directory)
        namespace = store.namespace("NHModeration")
        scope = namespace.guild_from_id(snapshot.guild_id)
        stored = await scope.all()
        marker = stored.get(CUTOVER_MARKER)
        if marker is not None:
            if marker == snapshot.digest:
                return cls(namespace, snapshot.guild_id, snapshot.digest, None)
            raise ValueError("Moderation settings have already been imported from a different snapshot")
        payload = {**updates, **stored}
        if verified_channel is not None:
            configured_channel = stored.get("transparency_channel_id")
            if configured_channel is not None and configured_channel != verified_channel:
                raise ValueError("The verified channel differs from the current NHModeration transparency channel")
            payload["transparency_channel_id"] = verified_channel
        roles = [payload[spec.setting] for spec in ROLE_SANCTIONS.values() if payload.get(spec.setting)]
        if len(roles) != len(set(roles)):
            raise ValueError("Moderation roles must be different")
        return cls(namespace, snapshot.guild_id, snapshot.digest, payload)

    async def apply(self) -> bool:
        if self.payload is None:
            return False
        scope = self.namespace.guild_from_id(self.guild_id)
        await scope.set_raw(value={**self.payload, CUTOVER_MARKER: self.digest})
        return True
