"""Guard work that depends on privileged Gateway data."""

from typing import Any

GRANT_FLAGS = {
    "members": ("gateway_guild_members", "gateway_guild_members_limited"),
    "presences": ("gateway_presence", "gateway_presence_limited"),
    "message_content": ("gateway_message_content", "gateway_message_content_limited"),
}
MIN_DRIFT_TOLERANCE_GUILD_SIZE = 5
MAX_MEMBER_COUNT_DRIFT_DENOMINATOR = 100


class GatewayCapabilityUnavailable(RuntimeError):
    """Required data is unavailable and durable work must remain pending."""

    def __init__(self, capability: str):
        self.capability = capability
        super().__init__(f"Gateway {capability} data is unavailable. Keep the operation pending")


def available(bot: Any, capability: str) -> bool:
    if capability not in GRANT_FLAGS:
        raise ValueError(f"Unknown Gateway capability: {capability}")
    intents = getattr(bot, "intents", None)
    requested = getattr(intents, capability, None) if intents is not None else None
    if requested is None or not requested:
        return False
    grants = getattr(bot, "_nhcogs_gateway_grants", None)
    if isinstance(grants, dict) and capability in grants:
        return bool(grants[capability])
    flags = getattr(bot, "application_flags", None)
    values = [getattr(flags, name, None) for name in GRANT_FLAGS[capability]]
    known = [value for value in values if value is not None]
    return any(known) if known else False


def require(bot: Any, capability: str) -> None:
    if not available(bot, capability):
        raise GatewayCapabilityUnavailable(capability)


def update_grants(bot: Any, flags: Any) -> None:
    """Use a fresh application response without altering the requested mask."""
    previous = getattr(bot, "_nhcogs_gateway_grants", None)
    grants = dict(previous) if isinstance(previous, dict) else {}
    for capability, names in GRANT_FLAGS.items():
        values = [getattr(flags, name, None) for name in names]
        known = [value for value in values if value is not None]
        if known:
            grants[capability] = any(known)
    bot._nhcogs_gateway_grants = grants


def member_count_within_drift(actual_count: int, reported_count: int) -> bool:
    """Allow small member_count drift while rejecting truncated member lists."""
    if reported_count <= 0 or actual_count >= reported_count:
        return True
    if reported_count < MIN_DRIFT_TOLERANCE_GUILD_SIZE:
        return False
    allowed_deficit = max(1, reported_count // MAX_MEMBER_COUNT_DRIFT_DENOMINATOR)
    return reported_count - actual_count <= allowed_deficit


def complete_guild_members(
    guild: Any,
    chunked_members: Any = None,
) -> tuple[Any, ...] | None:
    """Return a complete member tuple from a completed chunk or full cache, or None."""
    has_member_count = hasattr(guild, "member_count")
    reported_count = getattr(guild, "member_count", None)
    if getattr(guild, "unavailable", False) or (
        has_member_count and reported_count is None
    ):
        return None
    if isinstance(chunked_members, (list, tuple)):
        deduped = tuple({int(member.id): member for member in chunked_members}.values())
        if reported_count is not None and not member_count_within_drift(
            len(deduped), reported_count
        ):
            return None
        return deduped
    members = tuple(getattr(guild, "members", ()))
    if not bool(getattr(guild, "chunked", False)) or (
        has_member_count and len(members) != reported_count
    ):
        return None
    return members


def describe_incomplete_member_cache(
    guild: Any,
    chunked_members: Any = None,
    *,
    source_label: str = "Discord chunk",
) -> str:
    """Explain why a guild's member cache or chunk result is incomplete."""
    if getattr(guild, "unavailable", False):
        return "Discord reports this server as unavailable"
    has_member_count = hasattr(guild, "member_count")
    reported_count = getattr(guild, "member_count", None)
    if has_member_count and reported_count is None:
        return "Discord did not report the server member count"
    if isinstance(chunked_members, (list, tuple)):
        actual = len({int(member.id): member for member in chunked_members})
        if reported_count is not None:
            return (
                f"{source_label} returned {actual:,} members "
                f"while reporting {reported_count:,}"
            )
        return f"{source_label} returned {actual:,} members"
    cached = len(getattr(guild, "members", ()))
    chunked = "yes" if bool(getattr(guild, "chunked", False)) else "no"
    if reported_count is not None:
        return (
            f"Discord member cache has {cached:,}/{reported_count:,} members "
            f"(chunked: {chunked})"
        )
    return f"Discord member cache has {cached:,} members (chunked: {chunked})"
