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
EMBEDS_PER_MESSAGE = 10
FIELD_COUNT = 25
ICONS = {
    "rejoined": "🔇", "voice_restored": "🔇", "sunmute": "🔊", "voiceunban": "🔊",
    "voicemute": "🔇", "voiceunmute": "🔊",
    "unban": "🕊️",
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


def warning_lines(guild_name, rows):
    yield text(
        "my_summary", guild=guild_name, count=len(rows), points=sum(row["points"] or 0 for row in rows),
    )
    for row in reversed(rows):
        yield text(
            "my_row", date=_date(row["started_at"]), number=row["case_number"],
            points=row["points"] or 0, reason=_reason(row),
        )


def history_lines(rows) -> Iterator[str]:
    width = max((len(str(row["case_number"])) for row in rows), default=0)
    for row in rows:
        number = str(row["case_number"]).ljust(width)
        action = _label("action", row["action"])
        status = _label("status", row["status"])
        yield f"`{_date(row['started_at'])}  #{number}  {action:<12}  {status:<8}` {_reason(row)}"


def _identity(bot, guild, user_id, saved=None) -> str:
    if not user_id:
        return text("unknown")
    person = guild.get_member(user_id) or bot.get_user(user_id)
    name = str(person) if person else saved
    return f"{name} ({user_id})" if name else str(user_id)


def deleted_lines(ctx, rows) -> Iterator[str]:
    for row in rows:
        target = _identity(ctx.bot, ctx.guild, row["target_id"])
        if row["group_size"]:
            target = text("group_members", count=row["group_size"])
        yield text(
            "deleted_line", date=_date(row["deleted_at"]), number=row["case_number"],
            action=_label("action", row["action"]), target=target,
            moderator=_identity(ctx.bot, ctx.guild, row["actor_id"]), reason=_reason(row),
        )


def _sanction_fields(bot, guild, case: dict) -> Iterator[tuple[str, str, bool]]:
    yield text("moderator"), _identity(bot, guild, case["moderator_id"]), False
    if case.get("points") is not None:
        yield text("points"), str(case["points"]), True
    if case.get("pre_rejoin_expiry") is not None:
        yield from _deadline_fields(case, "pre_rejoin_expiry", "previous_until", "previous_duration")
        if case["status"] == "active" and case["expires_at"] is None:
            yield text("after_rejoin"), text("indefinite"), False
    if case.get("expires_at") is not None:
        yield from _deadline_fields(case, "expires_at", "until", "duration")


def _deadline_fields(case, key, until_label, duration_label):
    until = int(case[key])
    yield text(until_label), f"<t:{until}:f>", True
    duration = until - int(case["started_at"])
    if duration > 0:
        hours, remainder = divmod(duration, 3600)
        minutes, seconds = divmod(remainder, 60)
        days, hours = divmod(hours, 24)
        value = " ".join(
            f"{n}{unit}" for n, unit in zip((days, hours, minutes, seconds), "dhms", strict=True) if n
        )
        yield text(duration_label), value, True


def _deadline(value):
    return f"<t:{int(value)}:f>" if value is not None else text("indefinite")


def _history_fields(ctx, case: dict) -> Iterator[tuple[str, str, bool]]:
    if case["action"] == "warning" and case["status"] == "active" and not case.get("deleted_at"):
        if case.get("members"):
            usage = text("group_unwarn", prefix=ctx.clean_prefix, number=case["case_number"])
        elif case.get("group_member"):
            usage = text("member_unwarn", prefix=ctx.clean_prefix, number=case["case_number"], user=case["target_id"])
        else:
            usage = text("unwarn", prefix=ctx.clean_prefix, number=case["case_number"])
        yield text("revoke"), usage, False
    if case["status"] == "unresolved":
        yield _label("status", "unresolved"), text("unlinked"), False
    for event in case["events"]:
        if event["number"] == case["case_number"] and event["event_type"] == case["action"]:
            if event["modified_at"]:
                yield text("modified"), f"<t:{int(event['modified_at'])}:f>", False
            continue
        if case.get("members") and event["event_type"] in ("unwarned", "unban"):
            continue
        if event["event_type"] in ("rejoined", "voice_restored"):
            yield _label("action", event["event_type"]), f"<t:{int(event['occurred_at'])}:f>", False
            continue
        if event["event_type"] == "reason":
            label = text("correction", date=f"<t:{int(event['occurred_at'])}:f>")
            yield label, text(
                "revision", moderator=_identity(ctx.bot, ctx.guild, event["actor_id"]),
                before=event["previous_reason"] or text("no_reason"),
                after=event["reason"] or text("no_reason"),
            ), False
            continue
        if event["event_type"] == "duration":
            yield text("duration_change", date=f"<t:{int(event['occurred_at'])}:f>"), text(
                "revision", moderator=_identity(ctx.bot, ctx.guild, event["actor_id"]),
                before=_deadline(event["previous_expiry"]), after=_deadline(event["expires_at"]),
            ) + (f"\n{event['reason']}" if event["reason"] else ""), False
            continue
        name = text(
            "event" if event["number"] == case["case_number"] else "linked",
            number=event["number"], action=_label("action", event["event_type"]),
            date=f"<t:{int(event['occurred_at'])}:f>",
        )
        yield name, f"{_identity(ctx.bot, ctx.guild, event['actor_id'])}\n{_reason(event)}", False
    yield from _publication_fields(case)


def _publication_fields(case):
    if case.get("deleted_at") is None:
        for post in case["publications"]:
            if (
                post["number"] == case["case_number"]
                and post["desired_revision"] is not None
                and post["state"] != "updated"
            ):
                label = text("publication") if post["kind"] == "original" else text(
                    "event_post", action=_label("action", post["kind"]),
                )
                yield label, _label("post", post["state"]), False
    elif case["publications"]:
        lines = []
        for post in case["publications"]:
            status = _label("post", post["state"])
            if post["kind"] != "original":
                status = text("event_status", action=_label("action", post["kind"]), status=status)
            lines.append(text("post", number=post["number"], status=status))
        yield text("publications"), "\n".join(lines), False


def for_member(case, user_id):
    """Select a member's history while retaining the shared case number and corrections."""
    if not case.get("members"):
        return case if case["target_id"] == user_id else None
    member = next((row for row in case["members"] if row["target_id"] == user_id), None)
    if member is None:
        return None
    event_ids = {member["original_event_id"], member["lifted_event_id"]}
    events = [e for e in case["events"] if e["event_id"] in event_ids or e["event_type"] in ("reason", "deleted")]
    visible = {e["event_id"] for e in events}
    return dict(case, members=[], group_member=True, target_id=user_id, events=events,
                publications=[p for p in case["publications"] if p["event_id"] in visible],
                started_at=member["started_at"], status="lifted" if member["lifted_event_id"] else "active")


def _member_mentions(members):
    return " ".join(f"<@{m['target_id']}>" if m["target_id"] else text("unknown") for m in members)


def _group_fields(ctx, case):
    active = []
    lifted = {}
    for member in case["members"]:
        if member["target_id"] is None:
            continue
        if member["lifted_event_id"] is None:
            active.append(member)
        else:
            lifted.setdefault(member["lifted_event_id"], []).append(member)
    if active:
        yield text("group_active", count=len(active)), _member_mentions(active), False
    for event in case["events"]:
        members = lifted.get(event["event_id"])
        if members:
            yield text("group_lifted", count=len(members)), text(
                "group_lift_detail", members=_member_mentions(members),
                date=f"<t:{int(event['occurred_at'])}:f>",
                moderator=_identity(ctx.bot, ctx.guild, event["actor_id"]), reason=_reason(event),
            ), False


def _group_post(bot, guild, case, post, event):
    action = event["event_type"]
    issued = action == case["action"]
    key = "original_event_id" if issued else "lifted_event_id"
    members = [m for m in case["members"] if m[key] == event["event_id"]]
    entry = dict(case, action=action, started_at=event["occurred_at"], reason=event["reason"],
                 moderator_id=event["actor_id"], target_id=event["target_id"])
    if issued or (members and event["target_id"] is None):
        fields = [(text("group_members", count=len(members)), _member_mentions(members), False)]
    else:
        fields = []
    if issued:
        fields.extend(_sanction_fields(bot, guild, entry))
    else:
        fields.extend(_event_fields(bot, guild, event))
    grouped = issued or action == "reason" or (action == "unwarned" and event["target_id"] is None)
    embeds = list(_embeds(bot, guild, entry, fields, grouped=grouped))
    if not issued and not event["reason"]:
        embeds[0].description = None
    if post["kind"] != "original":
        embeds[0].url = _original_link(case, post)
    return embeds


def case_embeds(ctx, case: dict) -> Iterator[discord.Embed]:
    grouped = bool(case.get("members"))
    fields = list(_group_fields(ctx, case)) if grouped else []
    if case.get("group_member"):
        fields.append((text("member_status"), _label("status", case["status"]), True))
    fields.extend(_sanction_fields(ctx.bot, ctx.guild, case))
    fields.extend(_history_fields(ctx, case))
    yield from _embeds(ctx.bot, ctx.guild, case, fields, grouped=grouped)


def _event_fields(bot, guild, event):
    if event["event_type"] in ("rejoined", "voice_restored"):
        yield text("duration"), text("indefinite"), True
        return
    yield text("moderator"), _identity(bot, guild, event["actor_id"]), False
    if event["event_type"] == "duration":
        yield text("previous_until"), _deadline(event["previous_expiry"]), True
        yield text("new_until"), _deadline(event["expires_at"]), True


def original_post(case, number):
    return next((p for p in case["publications"] if p["number"] == number and p["kind"] == "original"), None)


def _original_link(case, post):
    original = original_post(case, post["number"])
    if (original and original["channel_id"] == post["channel_id"] and original["message_id"]
            and original["state"] not in ("absent", "missing")):
        return f"https://discord.com/channels/{post['guild_id']}/{post['channel_id']}/{original['message_id']}"
    return None


def transparency_payload(bot, guild, case: dict, post) -> dict | None:
    event = case if case["status"] == "unresolved" else next(
        e for e in case["events"] if e["event_id"] == post["event_id"]
    )
    if case.get("members"):
        embeds = _group_post(bot, guild, case, post, event)
    elif post["kind"] == "original":
        # A late send or reason correction must still show the terms at issuance
        original = dict(case, expires_at=event["expires_at"], pre_rejoin_expiry=None)
        embeds = list(_embeds(bot, guild, original, _sanction_fields(bot, guild, original)))
    else:
        reason = event["reason"]
        if event["event_type"] in ("rejoined", "voice_restored"):
            reason = text("rejoin_reason")
        entry = dict(case, action=event["event_type"], started_at=event["occurred_at"], reason=reason)
        embeds = list(_embeds(bot, guild, entry, _event_fields(bot, guild, event)))
        if not reason:
            embeds[0].description = None
        embeds[0].url = _original_link(case, post)
    if len(embeds) > EMBEDS_PER_MESSAGE or sum(map(len, embeds)) > EMBED_LIMIT:
        return None
    return {"embed": embeds[0]} if len(embeds) == 1 else {"embeds": embeds}


def _embeds(bot, guild, case: dict, fields, *, grouped=False) -> Iterator[discord.Embed]:
    original = next(
        (event for event in case["events"] if event["number"] == case["case_number"]),
        case,
    )
    name = None if grouped else _identity(bot, guild, case["target_id"], original["last_known_username"])
    number = case["case_number"]
    title = text(
        "title", number=number, action=_label("group_action" if grouped else "action", case["action"]),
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
        if name:
            embed.set_author(name=name)
    for label, value, inline in fields:
        for part in _parts(value, FIELD_LIMIT):
            if len(embed.fields) >= FIELD_COUNT or len(embed) + len(label) + len(part) > EMBED_LIMIT:
                yield embed
                embed = discord.Embed(title=text("more", number=number))
            embed.add_field(name=label, value=part, inline=inline)
    yield embed
