"""Discord presentation of the local moderation ledger."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from datetime import datetime, timezone

import discord

from ..messages import message

MESSAGE_LIMIT = 2000
FIELD_LIMIT = 1024
DESCRIPTION_LIMIT = 4096
EMBED_LIMIT = 6000
FIELD_COUNT = 25
ICONS = {
    "ban": "🔨", "hackban": "🔨", "tempban": "🔨", "softban": "🔨",
    "smute": "🔇", "cmute": "🔇", "vmute": "🔇", "voiceban": "🔇",
    "timeout": "⏳", "warning": "⚠️", "kick": "👢",
}


def text(key: str, **fields) -> str:
    return message(f"nhmoderation.cases.{key}", **fields)


def _label(category: str, key: str) -> str:
    try:
        return text(f"{category}.{key}")
    except KeyError:
        return text("unknown")


def _parts(value: str, limit: int) -> Iterator[str]:
    while len(value) > limit:
        cut = value.rfind(" ", 0, limit + 1)
        if cut <= 0:
            cut = limit
        # Keep a custom emoji or mention intact at a hard wrap
        opening = value.rfind("<", 0, cut)
        if opening > 0 and value.rfind(">", 0, cut) < opening and ">" in value[cut:cut + 80]:
            cut = opening
        yield value[:cut]
        value = value[cut:].lstrip(" ")
    if value:
        yield value


def pack(lines: Iterable[str]) -> Iterator[str]:
    """Pack whole rows first, splitting only rows that exceed a fresh message."""
    page = ""
    for line in lines:
        if page and len(page) + 1 + len(line) > MESSAGE_LIMIT:
            yield page
            page = ""
        for part in _parts(line, MESSAGE_LIMIT):
            if page and len(page) + 1 + len(part) > MESSAGE_LIMIT:
                yield page
                page = ""
            page = f"{page}\n{part}" if page else part
    if page:
        yield page


def _date(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).date().isoformat()


def _reason(row) -> str:
    return " ".join((row["reason"] or "").splitlines()).strip() or text("no_reason")


def history_lines(rows) -> Iterator[str]:
    width = max((len(str(row["case_number"])) for row in rows), default=0)
    for row in rows:
        number = str(row["case_number"]).ljust(width)
        action = _label("action", row["action"])
        status = _label("status", row["status"])
        yield f"`{_date(row['started_at'])}  #{number}  {action:<12}  {status:<8}` {_reason(row)}"


def _identity(ctx, user_id, saved=None) -> str:
    if not user_id:
        return text("unknown")
    person = ctx.guild.get_member(user_id) or ctx.bot.get_user(user_id)
    name = str(person) if person else saved
    return f"{name} ({user_id})" if name else str(user_id)


def deleted_lines(ctx, rows) -> Iterator[str]:
    for row in rows:
        yield text(
            "deleted_line", date=_date(row["deleted_at"]), number=row["case_number"],
            action=_label("action", row["action"]), target=_identity(ctx, row["target_id"]),
            moderator=_identity(ctx, row["actor_id"]), reason=_reason(row),
        )


def _fields(ctx, case: dict) -> Iterator[tuple[str, str, bool]]:
    yield text("moderator"), _identity(ctx, case["moderator_id"]), False
    if case.get("points") is not None:
        yield text("points"), str(case["points"]), True
    if case.get("expires_at") is not None:
        until = int(case["expires_at"])
        yield text("until"), f"<t:{until}:f>", True
        duration = until - int(case["started_at"])
        if duration > 0:
            hours, remainder = divmod(duration, 3600)
            minutes, seconds = divmod(remainder, 60)
            days, hours = divmod(hours, 24)
            value = " ".join(
                f"{n}{unit}" for n, unit in zip((days, hours, minutes, seconds), "dhms", strict=True) if n
            )
            yield text("duration"), value, True
    if case["status"] == "unresolved":
        yield _label("status", "unresolved"), text("unlinked"), False
    for event in case["events"]:
        if event["number"] == case["case_number"] and event["event_type"] == case["action"]:
            if event["modified_at"]:
                yield text("modified"), f"<t:{int(event['modified_at'])}:f>", False
            continue
        name = text(
            "event" if event["number"] == case["case_number"] else "linked",
            number=event["number"], action=_label("action", event["event_type"]),
            date=f"<t:{int(event['occurred_at'])}:f>",
        )
        yield name, f"{_identity(ctx, event['actor_id'])}\n{_reason(event)}", False
    if case.get("deleted_at") is not None and case["publications"]:
        yield text("publications"), "\n".join(
            text("post", number=post["number"], status=_label("post", post["state"]))
            for post in case["publications"]
        ), False


def case_embeds(ctx, case: dict) -> Iterator[discord.Embed]:
    original = next(
        (event for event in case["events"] if event["number"] == case["case_number"]),
        case,
    )
    name = _identity(ctx, case["target_id"], original["last_known_username"])
    number = case["case_number"]
    title = text(
        "title", number=number, action=_label("action", case["action"]),
        icon=ICONS.get(case["action"], ""),
    ).strip()
    description = text("reason", reason=case["reason"] or text("no_reason"))
    embed = None
    for part in _parts(description, DESCRIPTION_LIMIT):
        if embed is not None:
            yield embed
        embed = discord.Embed(
            title=title, description=part, timestamp=datetime.fromtimestamp(case["started_at"], timezone.utc)
        )
        embed.set_author(name=name)
    for label, value, inline in _fields(ctx, case):
        for part in _parts(value, FIELD_LIMIT):
            if len(embed.fields) >= FIELD_COUNT or len(embed) + len(label) + len(part) > EMBED_LIMIT:
                yield embed
                embed = discord.Embed(title=text("more", number=number))
            embed.add_field(name=label, value=part, inline=inline)
    yield embed
