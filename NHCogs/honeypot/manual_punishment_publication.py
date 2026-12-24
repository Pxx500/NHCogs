"""Private audit and public notification publication for manual punishments."""

from __future__ import annotations

import asyncio
import io
from dataclasses import dataclass
from typing import Any

import aiohttp
import discord

from NHCogs.command_overview import channel_is_private
from NHCogs.discord_admission import DeletionReason, DiscordAdmission, Priority, for_bot
from NHCogs.messages import message as discord_text

DISCORD_MESSAGE_LIMIT = 2_000
MAX_REASON_LENGTH = 500
DISCORD_ERRORS = (discord.HTTPException, aiohttp.ClientError, OSError, asyncio.TimeoutError)


@dataclass
class PrivateAudit:
    primary: Any
    parts: tuple[Any, ...]
    content_external: bool
    attachment_failures: tuple[str, ...]
    channel: Any | None = None
    text_parts: tuple[Any, ...] = ()


@dataclass(frozen=True)
class PublicNotificationResult:
    channel_id: int | None
    status: str


@dataclass(frozen=True)
class PunishmentOutcome:
    kind: str
    status: str
    detail: str
    role_id: int | None = None
    role_name: str | None = None
    notification_channel_id: int | None = None
    duration_label: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.status == "succeeded"

    @classmethod
    def role_succeeded(
        cls,
        role_id: int,
        role_name: str,
        *,
        notification_channel_id: int | None,
    ) -> PunishmentOutcome:
        return cls(
            "role",
            "succeeded",
            discord_text("honeypot_manual_punishment.publication.role_n_t_applied", role_name=role_name),
            role_id=role_id,
            role_name=role_name,
            notification_channel_id=notification_channel_id,
        )
    @classmethod
    def mute_succeeded(cls, duration_label: str) -> PunishmentOutcome:
        return cls(
            "mute",
            "succeeded",
            discord_text("honeypot_manual_punishment.publication.mute_applied_for", duration_label=duration_label),
            duration_label=duration_label,
        )

    @classmethod
    def succeeded_action(cls, kind: str, detail: str) -> PunishmentOutcome:
        return cls(kind, "succeeded", detail)

    @classmethod
    def failed(cls, kind: str, detail: str) -> PunishmentOutcome:
        return cls(kind, "failed", detail)

    @classmethod
    def planned(
        cls,
        kind: str,
        detail: str,
        *,
        role_id: int | None = None,
        role_name: str | None = None,
        notification_channel_id: int | None = None,
        duration_label: str | None = None,
    ) -> PunishmentOutcome:
        return cls(
            kind,
            "planned",
            detail,
            role_id=role_id,
            role_name=role_name,
            notification_channel_id=notification_channel_id,
            duration_label=duration_label,
        )

    @classmethod
    def already_applied(
        cls,
        role_id: int,
        role_name: str,
        *,
        notification_channel_id: int | None,
    ) -> PunishmentOutcome:
        return cls(
            "role",
            "already_applied",
            discord_text("honeypot_manual_punishment.publication.role_n_t_already_applied", role_name=role_name),
            role_id=role_id,
            role_name=role_name,
            notification_channel_id=notification_channel_id,
        )


def _content_chunks(content: str) -> tuple[str, ...]:
    chunks = []
    remaining = content
    while len(remaining) > DISCORD_MESSAGE_LIMIT:
        split_at = remaining.rfind("\n", 0, DISCORD_MESSAGE_LIMIT + 1)
        if split_at <= 0:
            split_at = DISCORD_MESSAGE_LIMIT
        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:]
        if remaining.startswith("\n"):
            remaining = remaining[1:]
    chunks.append(remaining)
    return tuple(chunks)


def _selection_labels(selection: Any, role_names: tuple[str, ...]) -> list[str]:
    labels = [discord_text("honeypot_manual_punishment.publication.role_n_t_2", name=name) for name in role_names]
    action = selection.member_action.value
    if action != "none":
        labels.append(action.title())
    return labels


def _audit_reserve(selection: Any, role_names: tuple[str, ...]) -> int:
    action_count = len(role_names) + int(selection.member_action.value != "none")
    return MAX_REASON_LENGTH + action_count * 180 + 500


def _render_private_audit(
    source_message: Any,
    moderator: Any,
    selection: Any,
    *,
    reason: str | None,
    mute_duration_label: str | None,
    role_names: tuple[str, ...],
    source_deletion: str,
    content_override: str | None = None,
    attachment_failures: tuple[str, ...] = (),
    outcomes: tuple[PunishmentOutcome, ...] = (),
    notification_result: PublicNotificationResult | None = None,
) -> str:
    labels = _selection_labels(selection, role_names)
    selected = ", ".join(labels) if labels else discord_text("honeypot_manual_punishment.publication.none")
    timestamp = int(source_message.created_at.timestamp())
    evidence_status = discord_text("honeypot_manual_punishment.publication.saved") if selection.capture_evidence else discord_text("honeypot_manual_punishment.publication.not_saved")
    lines = [
        discord_text("honeypot_manual_punishment.publication.manual_punishment"),
        discord_text("honeypot_manual_punishment.publication.author", author_display_name=source_message.author.display_name, author_id=source_message.author.id),
        discord_text("honeypot_manual_punishment.publication.moderator", moderator_display_name=moderator.display_name, moderator_id=moderator.id),
        discord_text("honeypot_manual_punishment.publication.source", channel_mention=source_message.channel.mention, channel_id=source_message.channel.id),
        discord_text("honeypot_manual_punishment.publication.created_t_f", timestamp=timestamp),
        discord_text("honeypot_manual_punishment.publication.source_message_id", source_message_id=source_message.id),
        discord_text("honeypot_manual_punishment.publication.evidence", evidence_status=evidence_status),
        discord_text("honeypot_manual_punishment.publication.selected_punishments", selected=selected),
    ]
    if reason is not None:
        lines.append(discord_text("honeypot_manual_punishment.publication.reason_2", reason=reason))
    if mute_duration_label is not None:
        lines.append(discord_text("honeypot_manual_punishment.publication.mute_duration", mute_duration_label=mute_duration_label))
    lines.append(discord_text("honeypot_manual_punishment.publication.source_deletion", source_deletion=source_deletion))
    if attachment_failures:
        lines.append(
            discord_text("honeypot_manual_punishment.publication.attachment_capture_failures") + ", ".join(attachment_failures)
        )
    if outcomes:
        lines.extend(("", discord_text("honeypot_manual_punishment.publication.action_results")))
        lines.extend(outcome.detail for outcome in outcomes)
    if notification_result is not None:
        lines.append(
            discord_text("honeypot_manual_punishment.publication.public_notification", status=notification_result.status)
            + (
                discord_text("honeypot_manual_punishment.publication.in_channel", channel_id=notification_result.channel_id)
                if notification_result.channel_id is not None
                else ""
            )
        )
    if selection.capture_evidence:
        content = content_override or source_message.content or discord_text("honeypot_manual_punishment.publication.no_text_content")
        lines.extend(("", discord_text("honeypot_manual_punishment.publication.content"), content))
    return "\n".join(lines)


async def _write_private(guild, channel, write, **kwargs):
    current = guild.get_channel(channel.id)
    if current is None or not channel_is_private(guild, current):
        raise PermissionError("The evidence channel is no longer private or available")
    return await write(**kwargs)


async def create_private_audit(
    admission: DiscordAdmission,
    evidence_channel: Any,
    source_message: Any,
    moderator: Any,
    selection: Any,
    *,
    reason: str | None,
    mute_duration_label: str | None,
    role_names: tuple[str, ...] = (),
) -> PrivateAudit:
    rendered = _render_private_audit(
        source_message,
        moderator,
        selection,
        reason=reason,
        mute_duration_label=mute_duration_label,
        role_names=role_names,
        source_deletion=discord_text("honeypot_manual_punishment.publication.pending"),
    )
    content_external = (
        selection.capture_evidence
        and len(rendered) + _audit_reserve(selection, role_names)
        > DISCORD_MESSAGE_LIMIT
    )
    files = []
    if content_external:
        files.append(
            discord.File(
                io.BytesIO(source_message.content.encode("utf-8")),
                filename="message.txt",
            )
        )
        rendered = _render_private_audit(
            source_message,
            moderator,
            selection,
            reason=reason,
            mute_duration_label=mute_duration_label,
            role_names=role_names,
            source_deletion=discord_text("honeypot_manual_punishment.publication.pending"),
            content_override=discord_text("honeypot_manual_punishment.publication.stored_in_message_txt"),
        )
    published = []
    text_parts = []
    evidence_parts = []
    attachment_failures = []
    try:
        rendered_chunks = _content_chunks(rendered)
        primary = await admission.run(
            Priority.ENFORCEMENT, _write_private, source_message.guild, evidence_channel, evidence_channel.send,
            content=rendered_chunks[0],
            allowed_mentions=discord.AllowedMentions.none(),
        )
        published.append(primary)
        for chunk in rendered_chunks[1:]:
            part = await admission.run(
                Priority.ENFORCEMENT, _write_private, source_message.guild, evidence_channel, evidence_channel.send,
                content=chunk,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            text_parts.append(part)
            published.append(part)
        if selection.capture_evidence:
            for attachment in source_message.attachments:
                try:
                    files.append(await attachment.to_file(use_cached=True))
                except DISCORD_ERRORS:
                    attachment_failures.append(
                        getattr(attachment, "filename", discord_text("honeypot_manual_punishment.publication.unknown_attachment"))
                    )
        for start in range(0, len(files), 10):
            part = await admission.run(
                Priority.ENFORCEMENT, _write_private, source_message.guild, evidence_channel, evidence_channel.send,
                content=discord_text("honeypot_manual_punishment.publication.evidence_files_for_source_message", source_message_id=source_message.id),
                files=files[start : start + 10],
                allowed_mentions=discord.AllowedMentions.none(),
            )
            evidence_parts.append(part)
            published.append(part)
    except DISCORD_ERRORS:
        for message in reversed(published):
            try:
                await admission.delete_message(
                    Priority.ENFORCEMENT, message, reason=DeletionReason.OUTDATED,
                )
            except DISCORD_ERRORS:
                pass
        raise
    return PrivateAudit(
        primary=primary,
        parts=tuple(evidence_parts),
        content_external=content_external,
        attachment_failures=tuple(attachment_failures),
        channel=evidence_channel,
        text_parts=tuple(text_parts),
    )


async def finalize_private_audit(
    bot,
    audit: PrivateAudit,
    source_message: Any,
    moderator: Any,
    selection: Any,
    *,
    reason: str | None,
    mute_duration_label: str | None,
    role_names: tuple[str, ...],
    source_deletion: str,
    outcomes: tuple[PunishmentOutcome, ...],
    notification_result: PublicNotificationResult | None,
) -> None:
    if audit.channel is None:
        raise RuntimeError(discord_text("honeypot_manual_punishment.publication.private_audit_channel_is_unavailable"))
    rendered = _render_private_audit(
            source_message,
            moderator,
            selection,
            reason=reason,
            mute_duration_label=mute_duration_label,
            role_names=role_names,
            source_deletion=source_deletion,
            content_override=discord_text("honeypot_manual_punishment.publication.stored_in_message_txt") if audit.content_external else None,
            attachment_failures=audit.attachment_failures,
            outcomes=outcomes,
            notification_result=notification_result,
    )
    chunks = _content_chunks(rendered)
    messages = [audit.primary, *audit.text_parts]
    for index, chunk in enumerate(chunks):
        if index < len(messages):
            await for_bot(bot).run(Priority.REPLY, _write_private, source_message.guild, audit.channel, messages[index].edit,
                content=chunk,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            continue
        message = await for_bot(bot).run(Priority.REPLY, _write_private, source_message.guild, audit.channel, audit.channel.send,
            content=chunk,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        messages.append(message)
    for message in messages[len(chunks) :]:
        await for_bot(bot).delete_message(
            Priority.REPLY, message, reason=DeletionReason.OUTDATED,
        )
    audit.text_parts = tuple(messages[1 : len(chunks)])


def _safe_role_name(name: str) -> str:
    return name.replace("@", "@\u200b")


def _joined_role_names(outcomes: list[PunishmentOutcome]) -> str:
    return discord_text("honeypot_manual_punishment.publication.role_name_separator").join(
        _safe_role_name(outcome.role_name or discord_text("honeypot_manual_punishment.publication.role_n_t_3")) for outcome in outcomes
    )


def _public_content(
    target: Any,
    moderator: Any,
    outcomes: tuple[PunishmentOutcome, ...],
    reason: str,
) -> str | None:
    successful = [outcome for outcome in outcomes if outcome.succeeded]
    if not successful:
        return None
    roles = [outcome for outcome in successful if outcome.kind == "role"]
    mute = next((outcome for outcome in successful if outcome.kind == "mute"), None)
    kick = next((outcome for outcome in successful if outcome.kind == "kick"), None)
    ban = next((outcome for outcome in successful if outcome.kind == "ban"), None)
    def render(role_label: str | None) -> str | None:
        if ban is not None:
            sentence = discord_text("honeypot_manual_punishment.publication.was_banned_by", target_id=target.id, moderator_id=moderator.id)
        elif kick is not None:
            sentence = discord_text("honeypot_manual_punishment.publication.was_kicked_by", target_id=target.id, moderator_id=moderator.id)
        elif role_label is not None and mute is not None:
            sentence = (
                discord_text("honeypot_manual_punishment.publication.received_and_was_muted_by_for", target_id=target.id, role_label=role_label, moderator_id=moderator.id, duration_label=mute.duration_label)
            )
        elif role_label is not None:
            sentence = (
                discord_text("honeypot_manual_punishment.publication.received_role_from", target_id=target.id, role_label=role_label, moderator_id=moderator.id)
            )
        elif mute is not None:
            sentence = (
                discord_text("honeypot_manual_punishment.publication.was_muted_by_for", target_id=target.id, moderator_id=moderator.id, duration_label=mute.duration_label)
            )
        else:
            return None
        return discord_text("honeypot_manual_punishment.publication.reason", sentence=sentence, reason=reason)

    content = render(_joined_role_names(roles) if roles else None)
    if content is None or len(content) <= DISCORD_MESSAGE_LIMIT:
        return content
    role_count = len(roles)
    compact_roles = (
        discord_text("honeypot_manual_punishment.publication.one_role", role_count=role_count)
        if role_count == 1
        else discord_text("honeypot_manual_punishment.publication.role_count", role_count=role_count)
    )
    return render(compact_roles)


def _public_destination(
    guild: Any,
    source_channel: Any,
    outcomes: tuple[PunishmentOutcome, ...],
) -> tuple[Any | None, int | None]:
    successful_roles = [
        outcome
        for outcome in outcomes
        if outcome.succeeded and outcome.kind == "role"
    ]
    if not successful_roles:
        return source_channel, source_channel.id
    if any(
        outcome.notification_channel_id in (None, source_channel.id)
        for outcome in successful_roles
    ):
        return source_channel, source_channel.id
    destination_id = successful_roles[0].notification_channel_id
    return guild.get_channel(destination_id), destination_id


async def publish_public_result(
    guild: Any,
    source_channel: Any,
    target: Any,
    moderator: Any,
    outcomes: tuple[PunishmentOutcome, ...],
    *,
    bot,
    reason: str,
) -> PublicNotificationResult | None:
    content = _public_content(target, moderator, outcomes, reason)
    if content is None:
        return None
    destination, destination_id = _public_destination(
        guild, source_channel, outcomes
    )
    if destination is None:
        return PublicNotificationResult(
            destination_id,
            discord_text("honeypot_manual_punishment.publication.failed_because_the_configured_channel_is_unavailable"),
        )
    try:
        await for_bot(bot).send_message(Priority.REPLY, destination,
            content,
            allowed_mentions=discord.AllowedMentions(
                everyone=False,
                roles=False,
                users=[target, moderator],
                replied_user=False,
            ),
        )
    except discord.HTTPException:
        return PublicNotificationResult(destination_id, "failed")
    return PublicNotificationResult(destination_id, "sent")
