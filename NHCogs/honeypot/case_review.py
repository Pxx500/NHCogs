"""Discord-independent review projections for persisted detection cases."""

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from NHCogs.messages import message as discord_text

from .detection_cases import (
    HONEYPOT_CHANNEL_SIGNAL,
    HONEYPOT_IMAGE_SIGNAL,
    OPERATION_RESULT_AMBIGUOUS_ROLE_OWNERSHIP,
    OPERATION_RESULT_BAN_OUTCOME_UNKNOWN,
    OPERATION_RESULT_CHANNEL_UNAVAILABLE,
    OPERATION_RESULT_KICK_AVOIDANCE_WARNING,
    OPERATION_RESULT_KICK_MISSING,
    OPERATION_RESULT_KICK_OUTCOME_UNKNOWN,
    OPERATION_RESULT_KICK_WARNING_PROMPT,
    OPERATION_RESULT_UNSUPPORTED_CHANNEL,
    REVIEW_UPLOAD_LIMIT_ERROR,
    AttachmentKey,
    AttachmentRecord,
    CaseSnapshot,
    CaseStatus,
    CaseSubjectRecord,
    DeleteStatus,
    DetectionCaseStore,
    MessageRecord,
    OperationRecord,
    OperationStatus,
    OperationType,
)
from .image_detector import (
    DETECTION_IMAGE_READ_MAX_BYTES,
    ImageSample,
    image_hashes_from_bytes,
    sample_classes_overlap,
)

# Discord embed limits. An embed carries at most 25 fields and each field value
# is capped at 1024 characters; both are platform constants, not tuning knobs.
_EMBED_FIELD_LIMIT = 25
_EMBED_FIELD_VALUE_LIMIT = 1024
_DECISIONS = {
    "tp": "true_positive",
    "fp": "false_positive",
    "ignore": "ignored",
}
_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif")
_DELETE_STATUS_LABELS = {
    DeleteStatus.PENDING: discord_text("honeypot_case_review.summary.deletion_not_attempted_yet"),
    DeleteStatus.PLANNED: discord_text("honeypot_case_review.summary.would_be_deleted_dry_run"),
    DeleteStatus.DELETED: discord_text("honeypot_case_review.summary.deleted"),
    DeleteStatus.ALREADY_GONE: discord_text("honeypot_case_review.summary.already_gone"),
    DeleteStatus.FORBIDDEN: discord_text("honeypot_case_review.summary.could_not_delete_missing_permissions"),
    DeleteStatus.TRANSIENT_FAILURE: discord_text("honeypot_case_review.summary.could_not_delete_temporary_discord_error"),
}


def _message_review_line(message: MessageRecord) -> str:
    return (
        discord_text("honeypot_case_review.summary.message_in", sequence=message.sequence, channel_id=message.channel_id, delete_status=_DELETE_STATUS_LABELS[message.delete_status])
    )


def _cached_purge_status(operation: OperationRecord) -> str:
    delete_status = next(
        (status for status in DeleteStatus if status.value == operation.result),
        None,
    )
    if delete_status is not None:
        return _DELETE_STATUS_LABELS[delete_status]
    if operation.result == OPERATION_RESULT_CHANNEL_UNAVAILABLE:
        return discord_text("honeypot_case_review.summary.could_not_delete_channel_unavailable")
    if operation.result == OPERATION_RESULT_UNSUPPORTED_CHANNEL:
        return discord_text("honeypot_case_review.summary.could_not_delete_unsupported_channel")
    if operation.status is OperationStatus.PENDING:
        return discord_text("honeypot_case_review.summary.waiting_for_deletion")
    if operation.status is OperationStatus.RUNNING:
        return discord_text("honeypot_case_review.summary.deletion_in_progress")
    if operation.status in {OperationStatus.FAILED, OperationStatus.ABANDONED}:
        return discord_text("honeypot_case_review.summary.could_not_complete_cleanup_see_bot_logs")
    return discord_text("honeypot_case_review.summary.cleanup_completed")


def case_custom_id(case_id: str, group: str, action: str) -> str:
    return f"honeypot:case:{case_id}:{group}:{action}"




@dataclass(frozen=True)
class CaseFeedbackItem:
    key: AttachmentKey
    filename: str
    decision: str | None
    detector_matched: bool

    @property
    def message_sequence(self) -> int:
        return self.key.message_sequence

    @property
    def position(self) -> int:
        return self.key.position


def available_image_review_actions(
    items: tuple[CaseFeedbackItem, ...],
) -> tuple[str, ...]:
    pending = tuple(item for item in items if item.decision is None)
    if not pending:
        return ()
    if all(item.detector_matched for item in pending):
        return ("tp", "fp", "ignore")
    return ("tp", "ignore")


def validate_image_review_action(
    items: tuple[CaseFeedbackItem, ...], action: str
) -> None:
    if action == "fp" and (
        not items or not all(item.detector_matched for item in items)
    ):
        raise ValueError(discord_text("honeypot_case_review.summary.fp_is_only_available_for_images_flagged"))


def bulk_image_confirmation_label(
    items: tuple[CaseFeedbackItem, ...], action: str
) -> str:
    validate_image_review_action(items, action)
    if action == "fp":
        return discord_text("honeypot_case_review.summary.confirm_all_fp")
    if all(item.detector_matched for item in items):
        return discord_text("honeypot_case_review.summary.confirm_all_tp")
    return discord_text("honeypot_case_review.summary.confirm_add_all")


@dataclass(frozen=True)
class CaseReviewField:
    name: str
    value: str


@dataclass(frozen=True)
class CaseReviewProjection:
    case_id: str
    user_id: int
    status: str
    resolution: str | None
    channel_ids: tuple[int, ...]
    needs_attention: bool
    message_count: int
    expires_at: datetime
    moderation_status: str
    moderation_actions: tuple[str, ...]
    incomplete_evidence: bool
    message_lines: tuple[str, ...]
    signal_lines: tuple[str, ...]
    feedback_lines: tuple[str, ...]
    cached_purge_lines: tuple[str, ...]
    operation_warning_lines: tuple[str, ...]
    feedback_items: tuple[CaseFeedbackItem, ...]
    moderator_id: int | None
    resolved_at: datetime | None
    title: str
    description: str
    thumbnail_url: str | None
    fields: tuple[CaseReviewField, ...]
    pages: tuple[tuple[CaseReviewField, ...], ...]


@dataclass(frozen=True)
class TimelineAttachmentProjection:
    key: AttachmentKey
    filename: str
    size: int
    content_type: str | None
    description: str | None
    spoiler: bool
    evidence_path: str | None
    capture_status: str
    publication_error: str | None
    match_metadata: Mapping[str, object]
    learning_decision: str | None


@dataclass(frozen=True)
class TimelineMessageProjection:
    sequence: int
    channel_id: int
    source_message_id: int
    created_at: datetime
    content: str
    jump_url: str | None
    delete_status: str
    signal_reasons: tuple[str, ...]
    attachments: tuple[TimelineAttachmentProjection, ...]


@dataclass(frozen=True)
class CaseTimelineProjection:
    case_id: str
    messages: tuple[TimelineMessageProjection, ...]
    case_notes: tuple[str, ...]


def case_evidence_root(evidence_root: Path, guild_id: int, case_id: str) -> Path:
    """Return the canonical storage root for one guild-scoped detection case."""
    return evidence_root / str(guild_id) / case_id


def contained_case_evidence_root(
    evidence_root: Path, snapshot: CaseSnapshot, case_id: str
) -> Path:
    """Check all captured paths before reading or deleting evidence."""
    case_root = case_evidence_root(evidence_root, snapshot.case.guild_id, case_id).resolve()
    evidence_root = evidence_root.resolve()
    if not case_root.is_relative_to(evidence_root):
        raise RuntimeError("detection case evidence path escapes storage root")
    for attachment in snapshot.attachments:
        if attachment.evidence_path is None:
            continue
        path = Path(attachment.evidence_path).resolve()
        if not path.is_relative_to(case_root):
            raise RuntimeError("detection case evidence path escapes case root")
    return case_root


def validate_review_samples(
    root: Path, snapshot: CaseSnapshot, decisions: Mapping[AttachmentKey, str]
) -> None:
    """Check that the proposed labels can be promoted before they become immutable."""
    labels = {"true_positive", "false_positive"}
    new = {
        item.key for item in snapshot.attachments
        if item.learning_decision is None and decisions.get(item.key) in labels
    }
    if not new:
        return
    contained_case_evidence_root(root, snapshot, snapshot.case.case_id)
    choices = [
        (item, decisions.get(item.key, item.learning_decision))
        for item in snapshot.attachments if item.evidence_path and is_persisted_image_attachment(item)
    ]
    mixed = labels.issubset({choice for _, choice in choices})
    samples: dict[str, ImageSample] = {}
    for item, choice in choices:
        if choice not in labels or (not mixed and item.key not in new):
            continue
        try:
            with Path(item.evidence_path).open("rb") as handle:
                data = handle.read(DETECTION_IMAGE_READ_MAX_BYTES + 1)
            if len(data) > DETECTION_IMAGE_READ_MAX_BYTES:
                raise ValueError("review image exceeds the scanner limit")
            hashes = image_hashes_from_bytes(data)
        except (OSError, ValueError, SyntaxError) as error:
            raise ValueError(discord_text(
                "honeypot_case_review.summary.unusable_image",
                message_sequence=item.message_sequence,
                position=item.position + 1,
            )) from error
        digest = hashes["sha256"]
        if digest in samples and samples[digest].decision != choice:
            raise ValueError(discord_text("honeypot_case_review.summary.conflicting_images"))
        samples[digest] = ImageSample(sample_id=digest, decision=choice, **hashes)
    if sample_classes_overlap(tuple(samples.values())):
        raise ValueError(discord_text("honeypot_case_review.summary.conflicting_images"))


class CaseReviewService:
    """Async public boundary for idempotent persisted moderator decisions."""

    def __init__(self, store: DetectionCaseStore, evidence_root: Path) -> None:
        self._store = store
        self._evidence_root = evidence_root

    async def _save(
        self, snapshot: CaseSnapshot, decisions: Mapping[AttachmentKey, str], moderator_id: int
    ) -> CaseSnapshot:
        await asyncio.to_thread(validate_review_samples, self._evidence_root, snapshot, decisions)
        await asyncio.to_thread(
            self._store.apply_attachment_decisions,
            snapshot.case.case_id,
            decisions,
            moderator_id,
            datetime.now(timezone.utc),
            reviewed_count=sum(item.learning_decision is not None for item in snapshot.attachments),
        )
        return await self._snapshot(snapshot.case.case_id)

    async def apply_bulk(
        self,
        case_id: str,
        action: str,
        moderator_id: int,
        *,
        expected_keys: tuple[AttachmentKey, ...] | None = None,
    ) -> CaseSnapshot:
        decision = self._decision(action)
        snapshot = await self._snapshot(case_id)
        feedback_items = case_feedback_items(snapshot)
        feedback_items = self._expected_items(feedback_items, expected_keys)
        pending = tuple(item for item in feedback_items if item.decision is None)
        if pending:
            validate_image_review_action(pending, action)
        decisions = {
            item.key: decision
            for item in pending
        }
        if not decisions:
            if feedback_items and all(
                item.decision == decision for item in feedback_items
            ):
                return snapshot
            raise ValueError(discord_text("honeypot_case_review.summary.case_has_no_unresolved_image_evidence"))
        return await self._save(snapshot, decisions, moderator_id)

    async def apply_message(
        self,
        case_id: str,
        message_sequence: int,
        action: str,
        moderator_id: int,
        *,
        expected_keys: tuple[AttachmentKey, ...] | None = None,
    ) -> CaseSnapshot:
        decision = self._decision(action)
        snapshot = await self._snapshot(case_id)
        feedback_items = tuple(
            item
            for item in case_feedback_items(snapshot)
            if item.message_sequence == message_sequence
        )
        feedback_items = self._expected_items(feedback_items, expected_keys)
        pending = tuple(item for item in feedback_items if item.decision is None)
        if pending:
            validate_image_review_action(pending, action)
        decisions = {
            item.key: decision
            for item in pending
        }
        if not decisions:
            if feedback_items and all(
                item.decision == decision for item in feedback_items
            ):
                return snapshot
            raise ValueError(discord_text("honeypot_case_review.summary.message_has_no_unresolved_image_evidence"))
        return await self._save(snapshot, decisions, moderator_id)

    async def apply_individual(
        self, key: AttachmentKey, action: str, moderator_id: int
    ) -> CaseSnapshot:
        snapshot = await self._snapshot(key.case_id)
        item = next(
            (item for item in case_feedback_items(snapshot) if item.key == key),
            None,
        )
        if item is None:
            raise ValueError(discord_text("honeypot_case_review.summary.attachment_is_not_captured_image_evidence"))
        validate_image_review_action((item,), action)
        return await self._save(snapshot, {key: self._decision(action)}, moderator_id)

    async def _snapshot(self, case_id: str) -> CaseSnapshot:
        snapshot = await asyncio.to_thread(self._store.get_case, case_id)
        if snapshot is None:
            raise KeyError(case_id)
        return snapshot

    @staticmethod
    def _expected_items(
        items: tuple[CaseFeedbackItem, ...],
        expected_keys: tuple[AttachmentKey, ...] | None,
    ) -> tuple[CaseFeedbackItem, ...]:
        if expected_keys is None:
            return items
        expected = set(expected_keys)
        selected = tuple(item for item in items if item.key in expected)
        if {item.key for item in selected} != expected:
            raise ValueError(discord_text("honeypot_case_review.summary.confirmed_image_evidence_is_no_longer_available"))
        return selected

    @staticmethod
    def _decision(action: str) -> str:
        try:
            return _DECISIONS[action]
        except KeyError as error:
            raise ValueError(f"unknown case review action: {action}") from error


def is_persisted_image_attachment(attachment: AttachmentRecord) -> bool:
    content_type = (attachment.content_type or "").lower()
    return content_type.startswith("image/") or attachment.filename.lower().endswith(
        _IMAGE_EXTENSIONS
    )


def case_feedback_items(snapshot: CaseSnapshot) -> tuple[CaseFeedbackItem, ...]:
    """Return captured image evidence in stable case/message/position order."""

    return tuple(
        CaseFeedbackItem(
            attachment.key,
            attachment.filename,
            attachment.learning_decision,
            bool(attachment.match_metadata.get("matched")),
        )
        for attachment in sorted(
            (
                attachment
                for attachment in snapshot.attachments
                if attachment.capture_status == "captured"
                and attachment.evidence_path is not None
                and is_persisted_image_attachment(attachment)
            ),
            key=lambda item: (item.message_sequence, item.position),
        )
    )


def _signal_reason(detector: str, reason: str) -> str:
    if detector == "honeypot":
        if reason == HONEYPOT_CHANNEL_SIGNAL:
            return discord_text("honeypot_case_review.summary.posted_in_honeypot_channel")
        if reason == HONEYPOT_IMAGE_SIGNAL:
            return discord_text("honeypot_detection.moderation.known_suspicious_image_match")
    return reason


def _signal_reasons_by_message(snapshot: CaseSnapshot) -> dict[int, list[str]]:
    image_message_sequences = {
        signal.message_sequence
        for signal in snapshot.signals
        if signal.signal.detector == "image"
    }
    reasons_by_message: dict[int, list[str]] = {}
    for persisted_signal in snapshot.signals:
        detector = persisted_signal.signal.detector
        reasons = reasons_by_message.setdefault(
            persisted_signal.message_sequence,
            [],
        )
        for raw_reason in persisted_signal.signal.reason.splitlines():
            reason = raw_reason.strip()
            if not reason or (
                detector == "honeypot"
                and persisted_signal.message_sequence in image_message_sequences
                and reason == HONEYPOT_IMAGE_SIGNAL
            ):
                continue
            reason = _signal_reason(detector, reason)
            if reason not in reasons:
                reasons.append(reason)
    return reasons_by_message


def render_timeline(snapshot: CaseSnapshot) -> CaseTimelineProjection:
    """Project the complete chronological case workspace from persisted state."""

    attachments_by_message: dict[int, list[AttachmentRecord]] = {}
    for attachment in sorted(
        snapshot.attachments,
        key=lambda item: (item.message_sequence, item.position),
    ):
        attachments_by_message.setdefault(attachment.message_sequence, []).append(attachment)

    reasons_by_message = _signal_reasons_by_message(snapshot)

    messages = tuple(
        TimelineMessageProjection(
            sequence=message.sequence,
            channel_id=message.channel_id,
            source_message_id=message.message_id,
            created_at=message.created_at,
            content=message.content,
            jump_url=message.jump_url,
            delete_status=_DELETE_STATUS_LABELS[message.delete_status],
            signal_reasons=tuple(reasons_by_message.get(message.sequence, ())),
            attachments=tuple(
                TimelineAttachmentProjection(
                    key=attachment.key,
                    filename=attachment.filename,
                    size=attachment.size,
                    content_type=attachment.content_type,
                    description=attachment.description,
                    spoiler=attachment.spoiler,
                    evidence_path=attachment.evidence_path,
                    capture_status=attachment.capture_status,
                    publication_error=attachment.publication_error,
                    match_metadata=attachment.match_metadata,
                    learning_decision=attachment.learning_decision,
                )
                for attachment in attachments_by_message.get(message.sequence, ())
            ),
        )
        for message in sorted(snapshot.messages, key=lambda item: item.sequence)
    )
    cached_purge_notes = tuple(
        discord_text("honeypot_case_review.summary.cached_purge", index=index, rsplit=operation.idempotency_key.rsplit(':', 2)[-2], cached_purge_status=_cached_purge_status(operation))
        for index, operation in enumerate(
            (
                operation
                for operation in snapshot.operations
                if operation.operation_type == OperationType.CACHED_PURGE
                and operation.status.value in {"failed", "abandoned"}
            ),
            start=1,
        )
    )
    operation_notes = tuple(
        _operation_warning(operation)
        for operation in snapshot.operations
        if operation.result in {
            OPERATION_RESULT_AMBIGUOUS_ROLE_OWNERSHIP,
            OPERATION_RESULT_KICK_OUTCOME_UNKNOWN,
            OPERATION_RESULT_BAN_OUTCOME_UNKNOWN,
        }
        or (
            operation.operation_type
            in {
                OperationType.REVIEW_PUBLISH,
                OperationType.ROLE_APPLY,
                OperationType.ROLE_RELEASE,
                OperationType.MODERATION_ACTION,
                OperationType.MODERATOR_BAN,
                OperationType.MODERATOR_KICK,
            }
            and operation.status.value in {"failed", "abandoned"}
            and operation.result != OPERATION_RESULT_KICK_WARNING_PROMPT
        )
    )
    evidence_notes = tuple(
        discord_text("honeypot_case_review.summary.evidence_unavailable_for_message_attachment", message_sequence=attachment.message_sequence, position=attachment.position + 1, filename=attachment.filename)
        for attachment in snapshot.attachments
        if attachment.capture_status in {"capture_failed", "capture_timeout"}
    )
    case_notes = cached_purge_notes + operation_notes + evidence_notes
    return CaseTimelineProjection(snapshot.case.case_id, messages, case_notes)


def _resolution_label(resolution: str) -> str:
    labels = {
        "ignore": discord_text("honeypot_case_review.summary.ignore"),
        "kick": discord_text("honeypot_case_review.summary.kick"),
        OPERATION_RESULT_KICK_MISSING: discord_text("honeypot_case_review.summary.kick_missing"),
        "ban": discord_text("honeypot_case_review.summary.ban"),
        OPERATION_RESULT_KICK_AVOIDANCE_WARNING: discord_text("honeypot_case_review.summary.kick_avoidance_warning"),
        OPERATION_RESULT_KICK_OUTCOME_UNKNOWN: discord_text("honeypot_case_review.summary.kick_outcome_unknown"),
        OPERATION_RESULT_BAN_OUTCOME_UNKNOWN: discord_text("honeypot_case_review.summary.ban_outcome_unknown"),
        "images:tp": discord_text("honeypot_case_review.summary.all_tp"),
        "images:fp": discord_text("honeypot_case_review.summary.all_fp"),
        "images:ignore": discord_text("honeypot_case_review.summary.all_ignored"),
    }
    return labels.get(resolution, resolution.replace("_", " ").capitalize())


def _operation_warning(operation: OperationRecord) -> str:
    if operation.result == OPERATION_RESULT_KICK_OUTCOME_UNKNOWN:
        return (
            discord_text("honeypot_case_review.summary.the_previous_kick_outcome_could_not_be")
        )
    if operation.result == OPERATION_RESULT_BAN_OUTCOME_UNKNOWN:
        return discord_text("honeypot_case_review.summary.previous_ban_outcome_unknown")
    if operation.result == OPERATION_RESULT_AMBIGUOUS_ROLE_OWNERSHIP:
        return (
            discord_text("honeypot_case_review.summary.bot_could_not_confirm_that_this_case")
        )
    if operation.operation_type == OperationType.ROLE_RELEASE:
        return discord_text("honeypot_case_review.summary.temporary_mute_could_not_be_removed_see")
    if operation.operation_type == OperationType.ROLE_APPLY:
        if operation.status is OperationStatus.FAILED:
            return discord_text("honeypot_case_review.summary.temporary_mute_could_not_be_applied_retry")
        return discord_text("honeypot_case_review.summary.temporary_mute_could_not_be_applied_review")
    if operation.operation_type in {
        OperationType.MODERATION_ACTION,
        OperationType.MODERATOR_BAN,
        OperationType.MODERATOR_KICK,
    }:
        return discord_text("honeypot_case_review.summary.moderation_action_failed_see_bot_logs")
    return discord_text("honeypot_case_review.summary.case_publication_failed_see_bot_logs")


def _publication_warning(attachment: AttachmentRecord) -> str:
    error = attachment.publication_error or ""
    if REVIEW_UPLOAD_LIMIT_ERROR in error:
        prefix, suffix = "attachment exceeds the ", f" MiB {REVIEW_UPLOAD_LIMIT_ERROR}"
        if error.startswith(prefix) and error.endswith(suffix):
            return discord_text(
                "honeypot_case_review.summary.evidence_exceeds_upload_limit",
                filename=attachment.filename,
                limit_mib=error[len(prefix):-len(suffix)],
            )
        return discord_text("honeypot_case_review.summary.evidence_upload_error", filename=attachment.filename, error=error)
    return discord_text("honeypot_case_review.summary.could_not_publish_evidence_see_bot_logs", filename=attachment.filename)


def _moderation_state(
    snapshot: CaseSnapshot, moderation_operations: tuple[OperationRecord, ...]
) -> tuple[str, tuple[str, ...], bool]:
    """Derive the moderation status label, the offered actions and completion."""
    moderation_actions = ("ban", "kick", "ignore")
    moderation_completed = False
    if moderation_operations:
        moderation = moderation_operations[-1]
        moderation_type = (
            moderation.operation_type.value
            if isinstance(moderation.operation_type, OperationType)
            else moderation.operation_type
        )
        moderation_completed = moderation.status is OperationStatus.SUCCEEDED
        action = moderation.result
        if action is None and moderation_type.startswith("moderator_"):
            action = moderation_type.removeprefix("moderator_")
        if moderation.result == OPERATION_RESULT_KICK_WARNING_PROMPT:
            moderation_status = discord_text("honeypot_case_review.summary.kick_warning_prompt")
        elif moderation.result is not None and moderation.result.startswith("planned_"):
            moderation_status = (
                moderation.result.removeprefix("planned_").capitalize()
                + discord_text("honeypot_case_review.summary.planned_dry_run")
            )
        elif moderation.status is OperationStatus.SUCCEEDED:
            moderation_status = _resolution_label(action or "action")
            moderation_actions = ()
        elif moderation.status in {OperationStatus.FAILED, OperationStatus.ABANDONED}:
            moderation_status = discord_text("honeypot_case_review.summary.action_failed_see_bot_logs")
            if (
                moderation.status is OperationStatus.FAILED
                and moderation.operation_type
                in {OperationType.MODERATOR_BAN, OperationType.MODERATOR_KICK}
            ):
                moderation_actions = (
                    moderation_type.removeprefix("moderator_"),
                )
            elif not (
                moderation.status is OperationStatus.ABANDONED
                and snapshot.case.status is CaseStatus.PENDING
            ):
                moderation_actions = ()
        else:
            moderation_status = discord_text("honeypot_case_review.summary.action_pending")
            moderation_actions = ()
    else:
        moderation_status = "none"
    return moderation_status, moderation_actions, moderation_completed


def _image_resolution_line(
    feedback_items: tuple[CaseFeedbackItem, ...],
    attachments: tuple[AttachmentRecord, ...],
    fallback_resolution: str | None,
    fallback_reviewer_id: int | None,
) -> str | None:
    decision_labels = {
        "true_positive": discord_text("honeypot_case_review.summary.tp"),
        "false_positive": discord_text("honeypot_case_review.summary.fp"),
        "ignored": "ignored",
    }
    reviewed = tuple(
        item for item in feedback_items if item.decision in decision_labels
    )
    if reviewed:
        counts = {
            decision: sum(item.decision == decision for item in reviewed)
            for decision in decision_labels
        }
        present = tuple(
            (decision, count) for decision, count in counts.items() if count
        )
        if len(present) == 1:
            summary = discord_text("honeypot_case_review.summary.all", present=decision_labels[present[0][0]])
        else:
            summary = ", ".join(
                f"{count} {decision_labels[decision]}"
                for decision, count in present
            )
        reviewer_by_key = {}
        for attachment in attachments:
            reviewer_id = attachment.learning_metadata.get("moderator_id")
            if type(reviewer_id) is int:
                reviewer_by_key[attachment.key] = reviewer_id
        reviewer_ids = tuple(
            dict.fromkeys(
                reviewer_by_key[item.key]
                for item in reviewed
                if item.key in reviewer_by_key
            )
        )
    elif fallback_resolution in {"images:tp", "images:fp", "images:ignore"}:
        summary = _resolution_label(fallback_resolution)
        reviewer_ids = (
            (fallback_reviewer_id,) if fallback_reviewer_id is not None else ()
        )
    else:
        return None
    if reviewer_ids:
        visible = reviewer_ids[:3]
        reviewers = ", ".join(f"<@{reviewer_id}>" for reviewer_id in visible)
        if len(reviewer_ids) > len(visible):
            reviewers += discord_text("honeypot_case_review.summary.more_reviewers", count=len(reviewer_ids) - len(visible))
        summary += f" ({reviewers})"
    return summary


def _case_resolution_lines(
    snapshot: CaseSnapshot,
    moderation_operations: tuple[OperationRecord, ...],
    feedback_items: tuple[CaseFeedbackItem, ...],
) -> tuple[str, ...]:
    """Render the terminal moderation and image-review outcomes."""
    resolution = snapshot.case.resolution
    if resolution is None:
        return ()
    action_line = None
    if resolution in {"ban", "kick", "ignore", "planned_ban", "planned_kick",
                      OPERATION_RESULT_KICK_AVOIDANCE_WARNING, OPERATION_RESULT_KICK_OUTCOME_UNKNOWN,
                      OPERATION_RESULT_BAN_OUTCOME_UNKNOWN}:
        action = resolution.removeprefix("planned_")
        operation = next(
            (
                item
                for item in reversed(moderation_operations)
                if item.status is OperationStatus.SUCCEEDED
                and (item.result == resolution or (
                    resolution == "kick" and item.result == OPERATION_RESULT_KICK_MISSING
                ))
            ),
            None,
        )
        if operation is not None and operation.result == OPERATION_RESULT_KICK_MISSING:
            action = OPERATION_RESULT_KICK_MISSING
        action_line = _resolution_label(action)
        if resolution.startswith("planned_"):
            action_line += discord_text("honeypot_case_review.summary.dry_run")
        elif operation is not None and operation.operation_type == OperationType.MODERATION_ACTION:
            action_line += discord_text("honeypot_case_review.summary.automatic_resolution")
        else:
            actor_id = (
                operation.actor_id
                if operation is not None and operation.actor_id is not None
                else snapshot.case.moderator_id
            )
            if actor_id is not None:
                action_line += f" (<@{actor_id}>)"
    image_line = _image_resolution_line(
        feedback_items,
        snapshot.attachments,
        resolution,
        snapshot.case.moderator_id,
    )
    if action_line is not None or image_line is not None:
        return tuple(line for line in (action_line, image_line) if line is not None)
    if resolution == "expired":
        return (discord_text("honeypot_case_review.summary.expired_automatically"),)
    return (_resolution_label(resolution),)


def _summary_signal_lines(
    sorted_messages: tuple[MessageRecord, ...],
    reasons_by_message: Mapping[int, Sequence[str]],
) -> tuple[str, ...]:
    """Render the truncated per-message signal digest shown on the summary embed."""
    summary_signal_lines_list: list[str] = []
    for message in sorted_messages[:3]:
        reasons = reasons_by_message.get(message.sequence, ())
        summary_signal_lines_list.append(
            discord_text("honeypot_case_review.summary.message", sequence=message.sequence, channel_id=message.channel_id)
        )
        visible_reasons = [" ".join(reason.split()) for reason in reasons[:2]]
        if not visible_reasons:
            visible_reasons.append(discord_text("honeypot_case_review.summary.detection_signal_recorded"))
        remaining = max(0, len(reasons) - len(visible_reasons))
        for index, reason in enumerate(visible_reasons):
            suffix = (
                discord_text("honeypot_case_review.summary.more_reasons", count=remaining)
                if remaining and index == len(visible_reasons) - 1
                else ""
            )
            available = max(0, 300 - len(suffix))
            summary_signal_lines_list.append(f"{reason[:available]}{suffix}")
    if len(sorted_messages) > 3:
        summary_signal_lines_list.append(
            discord_text("honeypot_case_review.summary.additional_messages_in_thread", sorted_messages_count=len(sorted_messages) - 3)
        )
    return tuple(summary_signal_lines_list)


def _optional_summary_fields(
    feedback_items: tuple[CaseFeedbackItem, ...],
    *,
    moderation_status: str,
    include_moderation: bool,
    incomplete_evidence: bool,
    needs_attention: bool,
    warning_lines: tuple[str, ...],
) -> tuple[CaseReviewField, ...]:
    """Build the summary embed fields that only appear when they have something to say."""
    optional_fields: list[CaseReviewField] = []
    if include_moderation and moderation_status != "none":
        optional_fields.append(CaseReviewField(discord_text("honeypot_case_review.summary.moderation"), moderation_status))
    if sum(item.decision is None for item in feedback_items) > 25:
        optional_fields.append(CaseReviewField(
            discord_text("honeypot_case_review.summary.review_required"),
            discord_text("honeypot_case_review.summary.too_many_images_for_one_menu_review"),
        ))
    if incomplete_evidence:
        optional_fields.append(CaseReviewField(discord_text("honeypot_case_review.summary.evidence"), discord_text("honeypot_case_review.summary.capture_incomplete")))
    if needs_attention:
        warning_lines += (discord_text("honeypot_case_review.summary.staff_attention_required"),)
    if warning_lines:
        optional_fields.extend(_field_chunks(discord_text("honeypot_case_review.summary.warnings"), warning_lines))
    return tuple(optional_fields)


def _case_description(
    snapshot: CaseSnapshot,
    subject: CaseSubjectRecord | None,
    *,
    awaiting_classification: bool,
    summary_signal_lines: tuple[str, ...],
) -> str:
    """Assemble the identity and summary block shown as the embed description."""
    identity_lines = []
    identity_lines.append(f"<@{snapshot.case.user_id}> ({snapshot.case.user_id})")
    if subject is not None and subject.account_created_at is not None:
        identity_lines.append(
            discord_text("honeypot_case_review.summary.account_created_t_r", timestamp=int(subject.account_created_at.timestamp()))
        )
    if subject is not None and subject.guild_joined_at is not None:
        identity_lines.append(
            discord_text("honeypot_case_review.summary.joined_server_t_r", timestamp=int(subject.guild_joined_at.timestamp()))
        )
    status_labels = {
        "pending": discord_text("honeypot_case_review.summary.open"),
        "resolving": discord_text("honeypot_case_review.summary.resolving"),
        "resolved": discord_text("honeypot_case_review.summary.closed"),
        "expired": discord_text("honeypot_case_review.summary.expired"),
    }
    display_status = (
        discord_text("honeypot_case_review.summary.awaiting_classification")
        if awaiting_classification
        else status_labels.get(snapshot.case.status.value, snapshot.case.status.value)
    )
    identity_lines.append(discord_text("honeypot_case_review.summary.status", display_status=display_status))
    standard_lines = [discord_text("honeypot_case_review.summary.messages", messages_count=len(snapshot.messages))]
    if snapshot.case.status.value in {"pending", "resolving"}:
        standard_lines.append(
            discord_text("honeypot_case_review.summary.expires_t_r", timestamp=int(snapshot.case.expires_at.timestamp()))
        )
    standard_lines.append("")
    if summary_signal_lines:
        standard_lines.append(discord_text("honeypot_case_review.summary.signals"))
        standard_lines.extend(summary_signal_lines)
    return "\n".join(identity_lines + standard_lines)[:4096]


def render_case(snapshot: CaseSnapshot) -> CaseReviewProjection:
    """Build the complete Discord-agnostic representation of one case snapshot."""

    channel_ids = tuple(dict.fromkeys(message.channel_id for message in snapshot.messages))
    needs_attention = snapshot.case.needs_attention or any(
        message.delete_status is DeleteStatus.FORBIDDEN for message in snapshot.messages
    )
    message_lines = tuple(_message_review_line(message) for message in snapshot.messages)
    reasons_by_message = _signal_reasons_by_message(snapshot)
    sorted_messages = tuple(sorted(snapshot.messages, key=lambda item: item.sequence))
    signal_lines = tuple(
        f"<#{message.channel_id}>: {reason}"
        for message in sorted_messages
        for reason in reasons_by_message.get(message.sequence, ())
    )
    moderation_operations = tuple(
        operation
        for operation in snapshot.operations
        if operation.operation_type == OperationType.MODERATION_ACTION
        or operation.operation_type
        in {
            OperationType.MODERATOR_BAN,
            OperationType.MODERATOR_KICK,
            OperationType.MODERATOR_IGNORE,
        }
    )
    moderation_status, moderation_actions, moderation_completed = _moderation_state(
        snapshot, moderation_operations
    )
    incomplete_evidence = any(
        attachment.capture_status != "captured"
        for attachment in snapshot.attachments
    )
    feedback_items = case_feedback_items(snapshot)
    awaiting_classification = (
        snapshot.case.status in {CaseStatus.PENDING, CaseStatus.RESOLVING}
        and moderation_completed
        and any(item.decision is None for item in feedback_items)
    )
    feedback_lines = tuple(
        discord_text("honeypot_case_review.summary.image_feedback_row", message_sequence=item.message_sequence, position=item.position + 1, filename=item.filename, value=item.decision or discord_text("honeypot_case_review.summary.feedback_pending"))
        for item in feedback_items
    )
    cached_purge_operations = tuple(
        operation
        for operation in snapshot.operations
        if operation.operation_type == OperationType.CACHED_PURGE
    )
    cached_purge_lines = tuple(
        f"{index}. <#{operation.idempotency_key.rsplit(':', 2)[-2]}>: "
        f"{_cached_purge_status(operation)}"
        for index, operation in enumerate(cached_purge_operations, start=1)
    )
    publication_warning_lines = tuple(
        f"{attachment.message_sequence}.{attachment.position + 1} "
        f"{_publication_warning(attachment)}"
        for attachment in snapshot.attachments
        if attachment.publication_error is not None
    )
    operation_warning_lines = tuple(
        _operation_warning(operation)
        for operation in snapshot.operations
        if operation.result in {
            OPERATION_RESULT_AMBIGUOUS_ROLE_OWNERSHIP,
            OPERATION_RESULT_KICK_OUTCOME_UNKNOWN,
            OPERATION_RESULT_BAN_OUTCOME_UNKNOWN,
        }
        or (
            operation.operation_type
            in {
                OperationType.REVIEW_PUBLISH,
                OperationType.ROLE_APPLY,
                OperationType.ROLE_RELEASE,
                OperationType.MODERATION_ACTION,
                OperationType.MODERATOR_BAN,
                OperationType.MODERATOR_KICK,
            }
            and operation.status.value in {"failed", "abandoned"}
            and operation.result != OPERATION_RESULT_KICK_WARNING_PROMPT
        )
    ) + tuple(
        discord_text("honeypot_case_review.summary.evidence_unavailable_for_message_attachment", message_sequence=attachment.message_sequence, position=attachment.position + 1, filename=attachment.filename)
        for attachment in snapshot.attachments
        if attachment.capture_status in {"capture_failed", "capture_timeout"}
    )
    title = discord_text("honeypot_case_review.summary.detection_case")
    subject = snapshot.subject
    resolution_lines = _case_resolution_lines(
        snapshot,
        moderation_operations,
        feedback_items,
    )
    summary_signal_lines = _summary_signal_lines(sorted_messages, reasons_by_message)
    summary_publication_warnings = tuple(
        line[:300] for line in publication_warning_lines[:3]
    )
    summary_operation_warnings = tuple(
        line[:300] for line in operation_warning_lines[:3]
    )
    summary_resolution_lines = tuple(line[:300] for line in resolution_lines[:2])
    optional_fields = _optional_summary_fields(
        feedback_items,
        moderation_status=moderation_status,
        include_moderation=snapshot.case.status not in {
            CaseStatus.RESOLVED,
            CaseStatus.EXPIRED,
        },
        incomplete_evidence=incomplete_evidence,
        needs_attention=needs_attention,
        warning_lines=summary_publication_warnings + summary_operation_warnings,
    )
    description = _case_description(
        snapshot,
        subject,
        awaiting_classification=awaiting_classification,
        summary_signal_lines=summary_signal_lines,
    )
    pages = _bounded_field_pages(
        signal_lines=(),
        message_lines=(),
        feedback_lines=(),
        cached_purge_lines=(),
        publication_warning_lines=(),
        operation_warning_lines=(),
        resolution_lines=summary_resolution_lines,
        needs_attention=needs_attention,
        case_summary="",
        optional_fields=tuple(optional_fields),
    )
    return CaseReviewProjection(
        case_id=snapshot.case.case_id,
        user_id=snapshot.case.user_id,
        status=snapshot.case.status.value,
        resolution=snapshot.case.resolution,
        channel_ids=channel_ids,
        needs_attention=needs_attention,
        message_count=len(snapshot.messages),
        expires_at=snapshot.case.expires_at,
        moderation_status=moderation_status,
        moderation_actions=moderation_actions,
        incomplete_evidence=incomplete_evidence,
        message_lines=message_lines,
        signal_lines=signal_lines,
        feedback_lines=feedback_lines,
        cached_purge_lines=cached_purge_lines,
        operation_warning_lines=operation_warning_lines,
        feedback_items=feedback_items,
        moderator_id=snapshot.case.moderator_id,
        resolved_at=snapshot.case.resolved_at,
        title=title,
        description=description,
        thumbnail_url=subject.avatar_url if subject is not None else None,
        fields=pages[0],
        pages=pages,
    )


def _field_chunks(name: str, lines: tuple[str, ...]) -> tuple[CaseReviewField, ...]:
    chunks: list[CaseReviewField] = []
    current: list[str] = []
    current_size = 0
    for line in lines:
        pieces = tuple(
            line[index : index + _EMBED_FIELD_VALUE_LIMIT]
            for index in range(0, len(line), _EMBED_FIELD_VALUE_LIMIT)
        ) or ("",)
        for piece in pieces:
            added = len(piece) + (1 if current else 0)
            if current and current_size + added > _EMBED_FIELD_VALUE_LIMIT:
                chunks.append(CaseReviewField(name if not chunks else discord_text("honeypot_case_review.summary.continued_field", name=name), "\n".join(current)))
                current = []
                current_size = 0
                added = len(piece)
            current.append(piece)
            current_size += added
    if current:
        chunks.append(CaseReviewField(name if not chunks else discord_text("honeypot_case_review.summary.continued_field", name=name), "\n".join(current)))
    return tuple(chunks)


def _bounded_field_pages(
    *,
    signal_lines: tuple[str, ...],
    message_lines: tuple[str, ...],
    feedback_lines: tuple[str, ...],
    cached_purge_lines: tuple[str, ...],
    publication_warning_lines: tuple[str, ...],
    operation_warning_lines: tuple[str, ...],
    resolution_lines: tuple[str, ...],
    needs_attention: bool,
    case_summary: str,
    optional_fields: tuple[CaseReviewField, ...] = (),
) -> tuple[tuple[CaseReviewField, ...], ...]:
    fields: list[CaseReviewField] = []
    if case_summary:
        fields.append(CaseReviewField(discord_text("honeypot_case_review.summary.case_details"), case_summary))
    if resolution_lines:
        fields.extend(_field_chunks(discord_text("honeypot_case_review.summary.resolution"), resolution_lines))
    fields.extend(optional_fields)
    for name, lines in (
        (discord_text("honeypot_case_review.summary.signals"), signal_lines),
        (discord_text("honeypot_case_review.summary.messages_2"), message_lines),
        (discord_text("honeypot_case_review.summary.cached_purge_2"), cached_purge_lines),
        (discord_text("honeypot_case_review.summary.publication_warnings"), publication_warning_lines),
        (discord_text("honeypot_case_review.summary.operation_warnings"), operation_warning_lines),
        (discord_text("honeypot_case_review.summary.image_feedback"), feedback_lines),
    ):
        fields.extend(_field_chunks(name, lines))
    pages: list[tuple[CaseReviewField, ...]] = []
    current: list[CaseReviewField] = []
    budget = 6000 - len(discord_text("honeypot_case_review.summary.detection_case")) - 4096
    for field in fields:
        size = len(field.name) + len(field.value)
        if current and (len(current) == _EMBED_FIELD_LIMIT or size > budget):
            pages.append(tuple(current))
            current = []
            budget = 6000 - len(discord_text("honeypot_case_review.summary.detection_case")) - 4096
        current.append(field)
        budget -= size
    if current:
        pages.append(tuple(current))
    return tuple(pages or ((),))
