from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

DEFAULT_PROTECTION_SECONDS = 10
DEFAULT_VOLUNTEER_SECONDS = 2 * 60 * 60
DEFAULT_ONLINE_RESPONSE_SECONDS = 2 * 60 * 60
DEFAULT_IDLE_RESPONSE_SECONDS = 4 * 60 * 60
DEFAULT_DND_RESPONSE_SECONDS = 6 * 60 * 60
DEFAULT_OFFLINE_RESPONSE_SECONDS = 24 * 60 * 60
DEFAULT_DIRECT_RESPONSE_SECONDS = 24 * 60 * 60
DEFAULT_MAX_PINGS = 3
DEFAULT_PARENT_TEAM_SLUG = "developers"


class InvalidDuration(ValueError):
    pass


class NegativeDuration(ValueError):
    pass


DEFAULTS: dict[str, object] = {
    "ticket_channel_id": None,
    "log_channel_id": None,
    "invite_channel_id": None,
    "invite_ping_target_id": None,
    "invite_ping_target_type": None,
    "participant_role_ids": [],
    "parent_team_slug": DEFAULT_PARENT_TEAM_SLUG,
    "protection_seconds": DEFAULT_PROTECTION_SECONDS,
    "volunteer_seconds": DEFAULT_VOLUNTEER_SECONDS,
    "online_response_seconds": DEFAULT_ONLINE_RESPONSE_SECONDS,
    "idle_response_seconds": DEFAULT_IDLE_RESPONSE_SECONDS,
    "dnd_response_seconds": DEFAULT_DND_RESPONSE_SECONDS,
    "offline_response_seconds": DEFAULT_OFFLINE_RESPONSE_SECONDS,
    "direct_response_seconds": DEFAULT_DIRECT_RESPONSE_SECONDS,
    "max_pings": DEFAULT_MAX_PINGS,
    "onboarding_dm": False,
}

_DURATION_PATTERN = re.compile(r"^(?P<sign>-?)(?P<value>\d+)(?P<unit>[smh]?)$")
_DURATION_MULTIPLIERS = {"": 1, "s": 1, "m": 60, "h": 60 * 60}


def parse_duration(raw: str) -> int:
    match = _DURATION_PATTERN.fullmatch(raw.strip().lower())
    if match is None:
        raise InvalidDuration(raw)
    value = int(match.group("value"))
    if match.group("sign") == "-" and value:
        raise NegativeDuration(raw)
    seconds = value * _DURATION_MULTIPLIERS[match.group("unit")]
    try:
        datetime.now(timezone.utc) + timedelta(seconds=seconds)
    except OverflowError as error:
        raise InvalidDuration(raw) from error
    return seconds


def _positive_id(raw: object) -> int | None:
    if isinstance(raw, bool):
        return None
    if not isinstance(raw, (int, str, bytes, bytearray)):
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _role_ids(raw: object) -> tuple[int, ...]:
    if not isinstance(raw, (list, tuple, set, frozenset)):
        return ()
    seen: set[int] = set()
    result: list[int] = []
    for item in raw:
        role_id = _positive_id(item)
        if role_id is None or role_id in seen:
            continue
        seen.add(role_id)
        result.append(role_id)
    return tuple(result)


def _nonnegative_int(raw: object, default: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return default
    return raw


def _parent_team_slug(raw: object) -> str:
    if not isinstance(raw, str):
        return DEFAULT_PARENT_TEAM_SLUG
    cleaned = raw.strip()
    return cleaned or DEFAULT_PARENT_TEAM_SLUG


def _invite_ping_target(
    raw_id: object,
    raw_type: object,
) -> tuple[int | None, str | None]:
    target_id = _positive_id(raw_id)
    if target_id is None or not isinstance(raw_type, str):
        return None, None
    target_type = raw_type.strip().casefold()
    if target_type not in ("role", "user"):
        return None, None
    return target_id, target_type


@dataclass(frozen=True, slots=True)
class GuildSettings:
    ticket_channel_id: int | None
    log_channel_id: int | None
    participant_role_ids: tuple[int, ...]
    parent_team_slug: str
    protection_seconds: int
    volunteer_seconds: int
    online_response_seconds: int
    idle_response_seconds: int
    dnd_response_seconds: int
    offline_response_seconds: int
    direct_response_seconds: int
    max_pings: int
    invite_channel_id: int | None = None
    invite_ping_target_id: int | None = None
    invite_ping_target_type: str | None = None
    onboarding_dm: bool = False

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object] | object) -> GuildSettings:
        values = raw if isinstance(raw, Mapping) else {}
        invite_ping_id, invite_ping_type = _invite_ping_target(
            values.get("invite_ping_target_id"),
            values.get("invite_ping_target_type"),
        )
        return cls(
            ticket_channel_id=_positive_id(values.get("ticket_channel_id")),
            log_channel_id=_positive_id(values.get("log_channel_id")),
            participant_role_ids=_role_ids(values.get("participant_role_ids")),
            parent_team_slug=_parent_team_slug(values.get("parent_team_slug")),
            protection_seconds=_nonnegative_int(
                values.get("protection_seconds"), DEFAULT_PROTECTION_SECONDS
            ),
            volunteer_seconds=_nonnegative_int(
                values.get("volunteer_seconds"), DEFAULT_VOLUNTEER_SECONDS
            ),
            online_response_seconds=_nonnegative_int(
                values.get("online_response_seconds"),
                DEFAULT_ONLINE_RESPONSE_SECONDS,
            ),
            idle_response_seconds=_nonnegative_int(
                values.get("idle_response_seconds"), DEFAULT_IDLE_RESPONSE_SECONDS
            ),
            dnd_response_seconds=_nonnegative_int(
                values.get("dnd_response_seconds"), DEFAULT_DND_RESPONSE_SECONDS
            ),
            offline_response_seconds=_nonnegative_int(
                values.get("offline_response_seconds"),
                DEFAULT_OFFLINE_RESPONSE_SECONDS,
            ),
            direct_response_seconds=_nonnegative_int(
                values.get("direct_response_seconds"), DEFAULT_DIRECT_RESPONSE_SECONDS
            ),
            max_pings=_nonnegative_int(values.get("max_pings"), DEFAULT_MAX_PINGS),
            invite_channel_id=_positive_id(values.get("invite_channel_id")),
            invite_ping_target_id=invite_ping_id,
            invite_ping_target_type=invite_ping_type,
            onboarding_dm=bool(values.get("onboarding_dm", False)),
        )
