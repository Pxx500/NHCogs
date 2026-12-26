import asyncio
import importlib.util
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from PIL import Image

from tests.detection_case_fixtures import capture_attachment, publish_evidence, write_case_image
from tests.test_detection_cases import detection_cases_under_test as cases


def _load_case_review():
    package_name = cases.__package__
    name = f"{package_name}.case_review"
    path = Path(__file__).parents[1] / "NHCogs" / "honeypot" / "case_review.py"
    sys.modules[f"{package_name}.detection_cases"] = cases
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


case_review = _load_case_review()


class CaseReviewProjectionTests(unittest.TestCase):
    def test_image_review_policy_labels_and_validates_detector_actions(self):
        matched = case_review.CaseFeedbackItem(
            cases.AttachmentKey("case-1", 1, 0),
            "matched.png",
            None,
            True,
        )
        unmatched = case_review.CaseFeedbackItem(
            cases.AttachmentKey("case-1", 1, 1),
            "unmatched.png",
            None,
            False,
        )

        self.assertEqual(
            case_review.available_image_review_actions((matched,)),
            ("tp", "fp", "ignore"),
        )
        self.assertEqual(
            case_review.available_image_review_actions((unmatched,)),
            ("tp", "ignore"),
        )
        self.assertEqual(
            case_review.bulk_image_confirmation_label((matched,), "fp"),
            "Confirm All FP",
        )
        self.assertEqual(
            case_review.bulk_image_confirmation_label((matched,), "tp"),
            "Confirm All TP",
        )
        self.assertEqual(
            case_review.bulk_image_confirmation_label((unmatched,), "tp"),
            "Confirm Add all",
        )
        with self.assertRaisesRegex(ValueError, "flagged by the detector"):
            case_review.validate_image_review_action((unmatched,), "fp")

    def test_case_summary_keeps_persisted_user_identity_and_account_age(self):
        snapshot = self.snapshot(channels=(100,))
        subject = cases.CaseSubjectRecord(
            case_id=snapshot.case.case_id,
            display_name="Suspicious User",
            avatar_url="https://cdn.discord.test/avatar.png",
            account_created_at=datetime(2026, 7, 10, tzinfo=timezone.utc),
            guild_joined_at=datetime(2026, 7, 13, tzinfo=timezone.utc),
        )
        snapshot = cases.CaseSnapshot(
            case=snapshot.case,
            messages=snapshot.messages,
            attachments=snapshot.attachments,
            signals=snapshot.signals,
            operations=snapshot.operations,
            publications=snapshot.publications,
            subject=subject,
        )

        projection = case_review.render_case(snapshot)

        self.assertNotIn("Suspicious User", projection.description)
        self.assertIn("<@2> (2)", projection.description)
        self.assertIn("Account created <t:", projection.description)
        self.assertIn("Joined server <t:", projection.description)
        self.assertEqual(projection.thumbnail_url, subject.avatar_url)

    def snapshot(
        self,
        *,
        channels=(20, 10, 20),
        delete_status=cases.DeleteStatus.DELETED,
        jump_url=None,
    ):
        now = datetime(2026, 7, 14, tzinfo=timezone.utc)
        case = cases.CaseRecord(
            "case-1", 1, 2, cases.CaseStatus.PENDING, now,
            now + timedelta(hours=24), None, None, None, None, None, None, False,
        )
        messages = tuple(
            cases.MessageRecord(
                "case-1", sequence, 1, channel_id, 100 + sequence, f"message {sequence}",
                now, jump_url, "spam", "captured", delete_status, None,
            )
            for sequence, channel_id in enumerate(channels, start=1)
        )
        attachments = (
            self.attachment(1, 0, "same.png"),
            self.attachment(1, 1, "same.png"),
            self.attachment(2, 0, "same.png"),
        )
        return cases.CaseSnapshot(case, messages, attachments, (), ())

    @staticmethod
    def attachment(message_sequence, position, filename, *, detector_matched=False):
        return cases.AttachmentRecord(
            cases.AttachmentKey("case-1", message_sequence, position), filename, 10,
            "image/png", None, None, "https://example.invalid/image",
            f"case/{message_sequence}/{position}-{filename}", "captured",
            None, None, {"matched": detector_matched}, None, {}, None,
        )

    def test_review_warns_when_any_message_may_be_public(self):
        projection = case_review.render_case(
            self.snapshot(delete_status=cases.DeleteStatus.FORBIDDEN)
        )

        self.assertTrue(projection.needs_attention)

    def test_case_attention_warning_does_not_assume_delete_failed(self):
        snapshot = self.snapshot(delete_status=cases.DeleteStatus.DELETED)
        snapshot = cases.CaseSnapshot(
            cases.CaseRecord(
                **{**snapshot.case.__dict__, "needs_attention": True}
            ),
            snapshot.messages,
            snapshot.attachments,
            snapshot.signals,
            snapshot.operations,
        )

        projection = case_review.render_case(snapshot)

        warning = next(
            field for field in projection.pages[0]
            if field.name == "Warnings:"
        )
        self.assertNotIn("delete", warning.value.lower())

    def test_unknown_kick_outcome_warns_that_operation_was_not_retried(self):
        snapshot = self.snapshot(delete_status=cases.DeleteStatus.DELETED)
        operation = cases.OperationRecord(
            "op-unknown-kick",
            snapshot.case.case_id,
            1,
            "moderation_action",
            cases.OperationStatus.SUCCEEDED,
            2,
            snapshot.case.created_at,
            snapshot.case.created_at,
            None,
            None,
            "kick_outcome_unknown",
            None,
            f"moderation:{snapshot.case.case_id}:1",
            None,
            snapshot.case.created_at,
        )
        snapshot = cases.CaseSnapshot(
            cases.CaseRecord(
                **{**snapshot.case.__dict__, "needs_attention": True}
            ),
            snapshot.messages,
            snapshot.attachments,
            snapshot.signals,
            (operation,),
        )

        projection = case_review.render_case(snapshot)
        warning = next(
            field for field in projection.pages[0] if field.name == "Warnings:"
        )

        self.assertTrue(projection.needs_attention)
        self.assertIn("could not be confirmed", warning.value.lower())
        self.assertIn("not retried", warning.value.lower())

    def test_review_projects_complete_persisted_case_status(self):
        snapshot = self.snapshot()
        incomplete = cases.AttachmentRecord(
            cases.AttachmentKey("case-1", 3, 0),
            "late.png",
            10,
            "image/png",
            None,
            None,
            "late",
            None,
            "capture_failed",
            None,
            None,
            {},
            None,
            {},
            "timeout",
        )
        signals = (
            cases.SignalRecord(
                "case-1",
                1,
                cases.DetectionSignal(
                    "spam", "same reason", cases.ActionIntent.REVIEW, True, {}
                ),
            ),
            cases.SignalRecord(
                "case-1",
                2,
                cases.DetectionSignal(
                    "firstpost", "same reason", cases.ActionIntent.REVIEW, True, {}
                ),
            ),
        )
        operation = cases.OperationRecord(
            "op-1",
            "case-1",
            None,
            "moderator_ban",
            cases.OperationStatus.SUCCEEDED,
            1,
            snapshot.case.created_at,
            snapshot.case.created_at,
            None,
            None,
            "ban",
            99,
            "moderator-action:case-1",
            None,
            None,
        )
        snapshot = cases.CaseSnapshot(
            snapshot.case,
            snapshot.messages,
            snapshot.attachments + (incomplete,),
            signals,
            (operation,),
        )

        projection = case_review.render_case(snapshot)

        self.assertEqual(projection.message_count, 3)
        self.assertEqual(projection.expires_at, snapshot.case.expires_at)
        self.assertIn("Ban", projection.moderation_status)
        self.assertNotIn("succeeded", projection.moderation_status)
        self.assertTrue(projection.incomplete_evidence)
        self.assertEqual(
            projection.signal_lines,
            ("<#20>: same reason", "<#10>: same reason"),
        )
        visible = "\n".join(
            (projection.description,)
            + tuple(f"{field.name} {field.value}" for field in projection.fields)
        )
        self.assertIn("Messages: 3", visible)
        self.assertIn("Moderation: Ban", visible)
        timestamp = int(snapshot.case.expires_at.timestamp())
        self.assertIn(f"Expires: <t:{timestamp}:R>", visible)
        self.assertNotIn(f"<t:{timestamp}:F>", visible)
        self.assertIn("Evidence: Capture incomplete", visible)

    def test_review_projects_completed_moderator_ignore(self):
        snapshot = self.snapshot()
        operation = cases.OperationRecord(
            "op-ignore",
            snapshot.case.case_id,
            None,
            "moderator_ignore",
            cases.OperationStatus.SUCCEEDED,
            1,
            snapshot.case.created_at,
            snapshot.case.created_at,
            None,
            None,
            "ignore",
            99,
            f"moderator-ignore:{snapshot.case.case_id}",
            None,
            None,
        )
        snapshot = cases.CaseSnapshot(
            snapshot.case,
            snapshot.messages,
            snapshot.attachments,
            snapshot.signals,
            (operation,),
        )

        projection = case_review.render_case(snapshot)

        self.assertEqual(projection.moderation_status, "Ignore")

    def test_open_summary_separates_standard_information_from_optional_effects(self):
        snapshot = self.snapshot()
        signal = cases.SignalRecord(
            "case-1",
            1,
            cases.DetectionSignal("honeypot", "bait", cases.ActionIntent.REVIEW, True, {}),
        )
        snapshot = cases.CaseSnapshot(
            snapshot.case, snapshot.messages, snapshot.attachments,
            (signal,), snapshot.operations,
        )
        projection = case_review.render_case(snapshot)

        self.assertNotIn("Standard information:", projection.description)
        self.assertNotIn(
            "Standard information:", [field.name for field in projection.fields]
        )
        self.assertIn("Expires: ", projection.description)
        self.assertIn("\n\nSignals:\n", projection.description)
        self.assertNotIn("Moderation:", [field.name for field in projection.fields])

        snapshot = self.snapshot()
        moderation = cases.OperationRecord(
            "op-effects", "case-1", 1, "moderation_action",
            cases.OperationStatus.SUCCEEDED, 1,
            snapshot.case.created_at, snapshot.case.created_at,
            None, None, "planned_kick", None, "moderation:case-1", None, None,
        )
        snapshot = cases.CaseSnapshot(
            snapshot.case, snapshot.messages, snapshot.attachments,
            snapshot.signals, (moderation,),
        )
        projection = case_review.render_case(snapshot)
        effects = [field for field in projection.fields if field.name == "Moderation:"]

        self.assertEqual(len(effects), 1)
        self.assertEqual(effects[0].value, "Kick planned (dry run)")

    def test_open_review_shows_channels_in_order_and_relative_expiry_without_case_id(self):
        projection = case_review.render_case(self.snapshot())
        self.assertEqual(projection.channel_ids, (20, 10))
        self.assertIn("<@2> (2)", projection.description)
        self.assertIn("Status: Open", projection.description)
        self.assertIn("Messages: 3", projection.description)
        self.assertNotIn("case-1", projection.description)
        visible = "\n".join(
            (projection.description,)
            + tuple(field.value for field in projection.fields)
        )
        timestamp = int(projection.expires_at.timestamp())

        self.assertIn(f"Expires: <t:{timestamp}:R>", visible)
        self.assertNotIn(f"<t:{timestamp}:F>", visible)
        self.assertNotIn("Evidence capture: complete", visible)
        self.assertNotIn(projection.expires_at.isoformat(), visible)

    def test_review_message_index_uses_case_sequence_and_human_dry_run_status(self):
        projection = case_review.render_case(
            self.snapshot(
                channels=(20,),
                delete_status=cases.DeleteStatus.PLANNED,
                jump_url="https://discord.com/channels/1/20/101",
            )
        )

        self.assertEqual(
            projection.message_lines,
            (
            "Message 1 in <#20>: "
                "Would be deleted (dry run)",
            ),
        )

    def test_timeline_preserves_complete_message_context_and_attachment_metadata(self):
        snapshot = self.snapshot(channels=(20,))
        attachment = cases.AttachmentRecord(
            cases.AttachmentKey("case-1", 1, 0),
            "warning.png",
            10,
            "image/png",
            32,
            16,
            "https://cdn.invalid/warning.png",
            "case/1/0-warning.png",
            "captured",
            "sha",
            "phash",
            {"matched_filename": "known-scam.png", "hash_diff": 3},
            None,
            {},
            None,
            None,
            "suspicious payment form",
            True,
        )
        signal = cases.SignalRecord(
            "case-1",
            1,
            cases.DetectionSignal(
                "honeypot",
                "Message posted in a configured honeypot channel",
                cases.ActionIntent.REVIEW,
                True,
                {},
            ),
        )
        snapshot = cases.CaseSnapshot(
            snapshot.case,
            snapshot.messages,
            (attachment,),
            (signal,),
            snapshot.operations,
        )

        timeline = case_review.render_timeline(snapshot)
        message = timeline.messages[0]
        evidence = message.attachments[0]

        self.assertEqual(message.sequence, 1)
        self.assertEqual(message.channel_id, 20)
        self.assertEqual(message.content, "message 1")
        self.assertEqual(message.delete_status, "Deleted")
        self.assertEqual(message.signal_reasons, ("Posted in honeypot channel",))
        self.assertEqual(evidence.description, "suspicious payment form")
        self.assertTrue(evidence.spoiler)
        self.assertEqual(evidence.match_metadata["hash_diff"], 3)

    def test_resolved_summary_exposes_actor_and_time_without_operation_vocabulary(self):
        snapshot = self.snapshot(channels=(20,))
        resolved_at = snapshot.case.created_at + timedelta(minutes=5)
        case = cases.CaseRecord(
            **{
                **snapshot.case.__dict__,
                "status": cases.CaseStatus.RESOLVED,
                "resolution": "ignore",
                "moderator_id": 99,
                "resolved_at": resolved_at,
            }
        )
        operation = cases.OperationRecord(
            "op-1",
            "case-1",
            None,
            "review_publish",
            cases.OperationStatus.FAILED,
            2,
            snapshot.case.created_at,
            resolved_at,
            None,
            "HTTPException: secret implementation detail",
            None,
            None,
            "review-publish:case-1",
            None,
            None,
        )
        snapshot = cases.CaseSnapshot(
            case,
            snapshot.messages,
            snapshot.attachments,
            snapshot.signals,
            (operation,),
        )

        projection = case_review.render_case(snapshot)
        visible = projection.description + "\n" + "\n".join(
            field.value for page in projection.pages for field in page
        )

        self.assertIn("Status: Closed", visible)
        self.assertNotIn("Expires:", visible)
        self.assertEqual(projection.moderator_id, 99)
        self.assertEqual(projection.resolved_at, resolved_at)
        self.assertIn("<@99>", visible)
        self.assertNotIn("review_publish", visible)
        self.assertNotIn("HTTPException", visible)
        self.assertNotIn("case-1", visible)

    def test_terminal_summary_combines_automatic_ban_and_image_review(self):
        snapshot = self.snapshot(channels=(20,))
        resolved_at = snapshot.case.created_at + timedelta(minutes=5)
        case = cases.CaseRecord(
            **{
                **snapshot.case.__dict__,
                "status": cases.CaseStatus.RESOLVED,
                "resolution": "ban",
                "moderator_id": 99,
                "resolved_at": resolved_at,
            }
        )
        automatic_ban = cases.OperationRecord(
            "op-auto-ban",
            "case-1",
            1,
            "moderation_action",
            cases.OperationStatus.SUCCEEDED,
            1,
            snapshot.case.created_at,
            resolved_at,
            None,
            None,
            "ban",
            None,
            "moderation-action:case-1:1",
            None,
            None,
        )
        snapshot = cases.CaseSnapshot(
            case,
            snapshot.messages,
            tuple(
                replace(
                    attachment,
                    learning_decision="true_positive",
                    learning_metadata={"moderator_id": 99},
                )
                for attachment in snapshot.attachments
            ),
            snapshot.signals,
            (automatic_ban,),
        )

        projection = case_review.render_case(snapshot)
        resolution = next(
            field for field in projection.fields if field.name == "Resolution:"
        )

        self.assertEqual(resolution.value, "Ban (automatically)\nAll TP (<@99>)")
        self.assertNotIn("Moderation:", [field.name for field in projection.fields])

    def test_terminal_summary_keeps_manual_action_and_mixed_review_compact(self):
        snapshot = self.snapshot(channels=(20,))
        resolved_at = snapshot.case.created_at + timedelta(minutes=5)
        case = cases.CaseRecord(
            **{
                **snapshot.case.__dict__,
                "status": cases.CaseStatus.RESOLVED,
                "resolution": "kick",
                "moderator_id": 200,
                "resolved_at": resolved_at,
            }
        )
        manual_kick = cases.OperationRecord(
            "op-manual-kick",
            "case-1",
            None,
            "moderator_kick",
            cases.OperationStatus.SUCCEEDED,
            1,
            snapshot.case.created_at,
            resolved_at,
            None,
            None,
            "kick",
            200,
            "moderator-kick:case-1",
            None,
            None,
        )
        decisions = (
            ("true_positive", 100),
            ("false_positive", 300),
            ("ignored", 100),
        )
        snapshot = cases.CaseSnapshot(
            case,
            snapshot.messages,
            tuple(
                replace(
                    attachment,
                    learning_decision=decision,
                    learning_metadata={"moderator_id": reviewer_id},
                )
                for attachment, (decision, reviewer_id) in zip(
                    snapshot.attachments,
                    decisions,
                    strict=True,
                )
            ),
            snapshot.signals,
            (manual_kick,),
        )

        projection = case_review.render_case(snapshot)
        resolution = next(
            field for field in projection.fields if field.name == "Resolution:"
        )

        self.assertEqual(
            resolution.value,
            "Kick (<@200>)\n1 TP, 1 FP, 1 ignored (<@100>, <@300>)",
        )
        self.assertEqual(len(resolution.value.splitlines()), 2)

    def test_image_only_resolution_caps_reviewer_mentions_on_one_line(self):
        snapshot = self.snapshot(channels=(20,))
        case = cases.CaseRecord(
            **{
                **snapshot.case.__dict__,
                "status": cases.CaseStatus.RESOLVED,
                "resolution": "images:fp",
                "moderator_id": 999,
            }
        )
        attachments = snapshot.attachments + (
            self.attachment(1, 2, "extra.png", detector_matched=True),
        )
        snapshot = cases.CaseSnapshot(
            case,
            snapshot.messages,
            tuple(
                replace(
                    attachment,
                    learning_decision="false_positive",
                    learning_metadata={"moderator_id": reviewer_id},
                )
                for attachment, reviewer_id in zip(
                    attachments,
                    (100, 200, 300, 400),
                    strict=True,
                )
            ),
            snapshot.signals,
            snapshot.operations,
        )

        projection = case_review.render_case(snapshot)
        resolution = next(
            field for field in projection.fields if field.name == "Resolution:"
        )

        self.assertEqual(
            resolution.value,
            "All FP (<@100>, <@200>, <@400>, +1 more)",
        )
        self.assertEqual(len(resolution.value.splitlines()), 1)

    def test_honeypot_shortens_only_the_generic_detection_reason(self):
        snapshot = self.snapshot(channels=(20,))
        for reason, action, expected in (
            ("Message posted in a configured honeypot channel", cases.ActionIntent.REVIEW, "Posted in honeypot channel"),
            ("Matched suspicious content rule", cases.ActionIntent.BAN, "Matched suspicious content rule"),
        ):
            with self.subTest(reason=reason):
                signal = cases.DetectionSignal("honeypot", reason, action, True, {})
                record = cases.SignalRecord("case-1", 1, signal)
                projection = case_review.render_case(replace(snapshot, signals=(record,)))
                self.assertEqual(projection.signal_lines, (f"<#20>: {expected}",))

    def test_pending_automatic_action_owns_moderation_controls(self):
        snapshot = self.snapshot(channels=(20,))
        now = snapshot.case.created_at
        operation = cases.OperationRecord(
            "op-ban",
            snapshot.case.case_id,
            1,
            "moderation_action",
            cases.OperationStatus.RUNNING,
            1,
            now,
            now,
            None,
            None,
            None,
            None,
            "moderation:case-1:ban",
            "claim",
            now,
        )
        snapshot = cases.CaseSnapshot(
            snapshot.case,
            snapshot.messages,
            snapshot.attachments,
            snapshot.signals,
            (operation,),
        )

        projection = case_review.render_case(snapshot)

        self.assertEqual(projection.moderation_status, "Action pending")
        self.assertEqual(projection.moderation_actions, ())

    def test_failed_action_controls_match_persisted_ownership(self):
        snapshot = self.snapshot(channels=(20,))
        now = snapshot.case.created_at

        def projection(
            operation_type,
            status,
            retry_at=None,
            case_status=cases.CaseStatus.PENDING,
        ):
            case = cases.CaseRecord(
                **{**snapshot.case.__dict__, "status": case_status}
            )
            operation = cases.OperationRecord(
                f"op-{operation_type}-{status.value}",
                snapshot.case.case_id,
                1,
                operation_type,
                status,
                1,
                now,
                now,
                retry_at,
                "failure",
                None,
                99 if operation_type.startswith("moderator_") else None,
                f"moderation:{operation_type}:{status.value}",
                None,
                None,
            )
            return case_review.render_case(
                cases.CaseSnapshot(
                    case,
                    snapshot.messages,
                    snapshot.attachments,
                    snapshot.signals,
                    (operation,),
                )
            )

        self.assertEqual(
            projection(
                "moderator_ban",
                cases.OperationStatus.FAILED,
                now + timedelta(seconds=10),
            ).moderation_actions,
            ("ban",),
        )
        self.assertEqual(
            projection(
                "moderation_action",
                cases.OperationStatus.FAILED,
                now + timedelta(seconds=10),
            ).moderation_actions,
            (),
        )
        self.assertEqual(
            projection(
                "moderation_action",
                cases.OperationStatus.ABANDONED,
            ).moderation_actions,
            ("ban", "kick", "ignore"),
        )
        self.assertEqual(
            projection(
                "moderator_kick",
                cases.OperationStatus.ABANDONED,
            ).moderation_actions,
            ("ban", "kick", "ignore"),
        )
        self.assertEqual(
            projection(
                "moderator_kick",
                cases.OperationStatus.ABANDONED,
                case_status=cases.CaseStatus.RESOLVING,
            ).moderation_actions,
            (),
        )

    def test_cached_purge_lists_each_message_with_human_status(self):
        snapshot = self.snapshot()

        def operation(operation_id, channel_id, message_id, status, result):
            return cases.OperationRecord(
                operation_id,
                "case-1",
                None,
                "cached_purge",
                status,
                1,
                snapshot.case.created_at,
                snapshot.case.created_at,
                None,
                "HTTP 403" if status is cases.OperationStatus.FAILED else None,
                result,
                None,
                f"cached-purge:case-1:{channel_id}:{message_id}",
                None,
                None,
            )

        snapshot = cases.CaseSnapshot(
            snapshot.case,
            snapshot.messages,
            snapshot.attachments,
            snapshot.signals,
            (
                operation(
                    "op-1", 20, 101, cases.OperationStatus.SUCCEEDED, "deleted"
                ),
                operation(
                    "op-2", 30, 102, cases.OperationStatus.SUCCEEDED, "already_gone"
                ),
                operation(
                    "op-3", 40, 103, cases.OperationStatus.FAILED, "forbidden"
                ),
            ),
        )

        projection = case_review.render_case(snapshot)
        timeline = case_review.render_timeline(snapshot)

        self.assertEqual(
            projection.cached_purge_lines,
            (
                "1. <#20>: Deleted",
                "2. <#30>: Already gone",
                "3. <#40>: Could not delete: missing permissions",
            ),
        )
        self.assertEqual(
            timeline.case_notes,
            (
                "Cached purge 1: <#40>: Could not delete: missing permissions",
            ),
        )

    def test_feedback_items_keep_message_and_attachment_order(self):
        items = case_review.case_feedback_items(self.snapshot())

        self.assertEqual(
            [(item.message_sequence, item.position) for item in items],
            [(1, 0), (1, 1), (2, 0)],
        )

    def test_feedback_items_preserve_detector_match_result(self):
        snapshot = self.snapshot()
        snapshot = cases.CaseSnapshot(
            snapshot.case,
            snapshot.messages,
            (
                self.attachment(1, 0, "matched.png", detector_matched=True),
                self.attachment(1, 1, "context.png"),
            ),
            snapshot.signals,
            snapshot.operations,
        )

        items = case_review.case_feedback_items(snapshot)

        self.assertEqual(
            [item.detector_matched for item in items],
            [True, False],
        )

    def test_feedback_items_include_only_captured_image_evidence(self):
        snapshot = self.snapshot()
        pdf = cases.AttachmentRecord(
            cases.AttachmentKey("case-1", 3, 0),
            "invoice.pdf",
            10,
            "application/pdf",
            None,
            None,
            "https://example.invalid/invoice",
            "case/3/invoice.pdf",
            "captured",
            None,
            None,
            {},
            None,
            {},
            None,
        )
        incomplete_image = cases.AttachmentRecord(
            cases.AttachmentKey("case-1", 3, 1),
            "late.png",
            10,
            "image/png",
            None,
            None,
            "https://example.invalid/late",
            None,
            "capture_failed",
            None,
            None,
            {},
            None,
            {},
            "failed",
        )
        snapshot = cases.CaseSnapshot(
            snapshot.case,
            snapshot.messages,
            snapshot.attachments + (pdf, incomplete_image),
            snapshot.signals,
            snapshot.operations,
        )

        items = case_review.case_feedback_items(snapshot)

        self.assertEqual(
            [(item.message_sequence, item.position) for item in items],
            [(1, 0), (1, 1), (2, 0)],
        )

    def test_persistent_custom_ids_include_case_and_stable_attachment_key(self):
        self.assertEqual(
            case_review.case_custom_id("case-1", "resolve", "tp"),
            "honeypot:case:case-1:resolve:tp",
        )

    def test_large_case_projection_stays_within_discord_embed_limits(self):
        snapshot = self.snapshot(channels=tuple(range(100, 500)))
        long_resolution = "resolved " * 1000
        snapshot = cases.CaseSnapshot(
            cases.CaseRecord(
                **{
                    **snapshot.case.__dict__,
                    "resolution": long_resolution,
                    "needs_attention": True,
                }
            ),
            snapshot.messages,
            tuple(self.attachment(sequence, 0, "image-" + "x" * 200)
                  for sequence in range(1, 401)),
            tuple(
                cases.SignalRecord(
                    "case-1", sequence,
                    cases.DetectionSignal("spam", "reason " * 100, cases.ActionIntent.REVIEW, True, {}),
                )
                for sequence in range(1, 401)
            ),
            (),
        )

        projection = case_review.render_case(snapshot)

        self.assertLessEqual(len(projection.title), 256)
        self.assertLessEqual(len(projection.description), 4096)
        self.assertLessEqual(len(projection.fields), 25)
        self.assertTrue(all(len(field.value) <= 1024 for field in projection.fields))
        self.assertLessEqual(
            len(projection.title) + len(projection.description)
            + sum(len(field.name) + len(field.value) for field in projection.fields),
            6000,
        )
        self.assertTrue(projection.needs_attention)
        self.assertTrue(projection.resolution)
        self.assertNotIn(projection.case_id, projection.description)
        self.assertEqual(len(projection.pages), 1)
        self.assertTrue(
            all(
                len(page) <= 25
                and sum(len(field.name) + len(field.value) for field in page)
                + len(projection.title)
                + len(projection.description)
                <= 6000
                and all(len(field.value) <= 1024 for field in page)
                for page in projection.pages
            )
        )
        field_names = {
            field.name.removesuffix(" (continued)") for field in projection.fields
        }
        self.assertNotIn("Messages:", field_names)
        self.assertNotIn("Image feedback:", field_names)
        self.assertEqual(len(projection.message_lines), 400)
        self.assertEqual(len(projection.feedback_lines), 400)
class CaseReviewServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = cases.DetectionCaseStore(Path(self.directory.name) / "cases.sqlite3")
        self.store.initialize()
        self.service = case_review.CaseReviewService(self.store, Path(self.directory.name))
        self.message_id = 99

    def create_case(self):
        self.message_id += 1
        now = datetime(2026, 7, 14, tzinfo=timezone.utc)
        appended = self.store.append_message(
            cases.NewMessage(
                1, 2, 20, self.message_id, "message", now, None,
                (
                    cases.NewAttachment(0, "same.png", 10, "image/png", None, None, "one"),
                    cases.NewAttachment(1, "same.png", 10, "image/png", None, None, "two"),
                ),
            ),
            (cases.DetectionSignal("spam", "match", cases.ActionIntent.REVIEW, True, {}),),
        )
        for position in (0, 1):
            capture_attachment(
                self.store,
                appended.case.case_id,
                appended.message.sequence,
                position,
                write_case_image(Path(self.directory.name), 1, appended.case.case_id, f"{position}-same.png"),
            )
            self.store.update_attachment_scan(
                appended.case.case_id,
                appended.message.sequence,
                position,
                f"sha-{position}",
                f"phash-{position}",
                match_metadata={"matched": True},
                error=None,
            )
        return appended.case.case_id

    async def test_persisted_mixed_scan_drives_controls_and_confirmed_feedback(self):
        case_id = self.create_case()
        snapshot = self.store.get_case(case_id)
        self.store.update_attachment_scan(
            case_id,
            1,
            1,
            "sha-1",
            "phash-1",
            match_metadata={"matched": False},
            error=None,
        )
        snapshot = self.store.get_case(case_id)
        items = case_review.case_feedback_items(snapshot)

        self.assertEqual(
            case_review.available_image_review_actions(items),
            ("tp", "ignore"),
        )
        self.assertEqual(
            case_review.bulk_image_confirmation_label(items, "tp"),
            "Confirm Add all",
        )

        updated = await self.service.apply_message(
            case_id,
            1,
            "tp",
            moderator_id=7,
            expected_keys=tuple(item.key for item in items),
        )
        self.assertEqual(
            [item.learning_decision for item in updated.attachments],
            ["true_positive", "true_positive"],
        )


    async def test_message_bulk_action_only_updates_that_messages_images(self):
        case_id = self.create_case()
        now = datetime(2026, 7, 14, 12, 1, tzinfo=timezone.utc)
        appended = self.store.append_message(
            cases.NewMessage(
                1,
                2,
                21,
                1000,
                "second message",
                now,
                None,
                (
                    cases.NewAttachment(
                        0, "second.png", 10, "image/png", None, None, "three"
                    ),
                ),
            ),
            (cases.DetectionSignal("spam", "match", cases.ActionIntent.REVIEW, True, {}),),
        )
        capture_attachment(
            self.store,
            case_id,
            appended.message.sequence,
            0,
            write_case_image(Path(self.directory.name), 1, case_id, "0-second.png"),
        )
        self.store.update_attachment_scan(
            case_id,
            appended.message.sequence,
            0,
            "sha-second",
            "phash-second",
            match_metadata={"matched": True},
            error=None,
        )

        snapshot = await self.service.apply_message(
            case_id, appended.message.sequence, "fp", moderator_id=7
        )

        self.assertEqual(
            [item.learning_decision for item in snapshot.attachments],
            [None, None, "false_positive"],
        )
        self.assertEqual(snapshot.case.status, cases.CaseStatus.PENDING)

    async def test_unsupported_image_cannot_lock_in_single_class_feedback(self):
        case_id = self.create_case()
        second = self.store.get_case(case_id).attachments[1]
        path = Path(second.evidence_path)
        Image.new("RGB", (8, 8)).save(path, format="TIFF")
        for action in ("tp", "fp"):
            with self.assertRaisesRegex(ValueError, "Ignore"):
                await self.service.apply_bulk(case_id, action, 7)
            self.assertTrue(all(
                item.learning_decision is None for item in self.store.get_case(case_id).attachments
            ))
        await self.service.apply_individual(second.key, "ignore", 7)
        updated = await self.service.apply_bulk(case_id, "tp", 7)
        self.assertEqual([item.learning_decision for item in updated.attachments], ["true_positive", "ignored"])

    async def test_oversized_image_can_still_be_ignored(self):
        case_id = self.create_case()
        key = self.store.get_case(case_id).attachments[0].key
        with mock.patch.object(case_review, "DETECTION_IMAGE_READ_MAX_BYTES", 8):
            with self.assertRaisesRegex(ValueError, "Image 1.1"):
                await self.service.apply_individual(key, "tp", 7)
            updated = await self.service.apply_individual(key, "ignore", 7)
        self.assertEqual(updated.attachments[0].learning_decision, "ignored")

    async def test_contradictory_feedback_leaves_the_second_choice_open(self):
        case_id = self.create_case()
        snapshot = self.store.get_case(case_id)
        for index, item in enumerate(snapshot.attachments):
            path = Path(item.evidence_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            # Distinct files with identical perceptual hashes
            Image.new("RGB", (8, 8), "blue").save(path, compress_level=index * 9)
        first, second = (item.key for item in snapshot.attachments)
        await self.service.apply_individual(first, "tp", 7)
        for action in (
            lambda: self.service.apply_individual(second, "fp", 8),
            lambda: self.service.apply_message(case_id, 1, "fp", 8),
            lambda: self.service.apply_bulk(case_id, "fp", 8),
        ):
            with self.assertRaisesRegex(ValueError, "conflicts"):
                await action()
        self.assertIsNone(self.store.get_case(case_id).attachments[1].learning_decision)
        final = await self.service.apply_individual(second, "ignore", 8)
        self.assertEqual([item.learning_decision for item in final.attachments], ["true_positive", "ignored"])

    async def test_concurrent_choices_cannot_commit_an_unvalidated_combination(self):
        case_id = self.create_case()
        snapshot = self.store.get_case(case_id)
        first, second = (item.key for item in snapshot.attachments)
        outcomes = await asyncio.gather(
            self.service._save(snapshot, {first: "true_positive"}, 7),
            self.service._save(snapshot, {second: "false_positive"}, 8),
            return_exceptions=True,
        )
        errors = [item for item in outcomes if isinstance(item, Exception)]
        self.assertEqual(len(errors), 1)
        self.assertIn("decisions changed", str(errors[0]))
        current = self.store.get_case(case_id)
        self.assertEqual(sum(item.learning_decision is not None for item in current.attachments), 1)

    async def test_bulk_action_updates_only_unresolved_images(self):
        case_id = self.create_case()
        second = self.store.get_case(case_id).attachments[1]
        image = Image.new("RGB", (8, 8))
        image.putpixel((1, 1), (255, 255, 255))
        image.save(second.evidence_path)
        await self.service.apply_individual(
            cases.AttachmentKey(case_id, 1, 0), "fp", moderator_id=7
        )

        snapshot = await self.service.apply_bulk(case_id, "tp", moderator_id=7)

        self.assertEqual(
            [item.learning_decision for item in snapshot.attachments],
            ["false_positive", "true_positive"],
        )

    async def test_confirmed_bulk_fp_uses_exact_verified_attachment_set(self):
        case_id = self.create_case()
        for position in (0, 1):
            self.store.update_attachment_scan(
                case_id,
                1,
                position,
                f"sha-{position}",
                f"phash-{position}",
                match_metadata={"matched": True},
                error=None,
            )
        expected_keys = tuple(
            item.key for item in case_review.case_feedback_items(self.store.get_case(case_id))
        )
        now = datetime(2026, 7, 14, 12, 1, tzinfo=timezone.utc)
        late = self.store.append_message(
            cases.NewMessage(
                1,
                2,
                20,
                1000,
                "late message",
                now,
                None,
                (
                    cases.NewAttachment(
                        0, "late.png", 10, "image/png", None, None, "late"
                    ),
                ),
            ),
            (cases.DetectionSignal("spam", "match", cases.ActionIntent.REVIEW, True, {}),),
        )
        capture_attachment(
            self.store,
            case_id,
            late.message.sequence,
            0,
            write_case_image(Path(self.directory.name), 1, case_id, "0-late.png"),
        )

        snapshot = await self.service.apply_bulk(
            case_id,
            "fp",
            moderator_id=7,
            expected_keys=expected_keys,
        )

        self.assertEqual(
            [item.learning_decision for item in snapshot.attachments],
            ["false_positive", "false_positive", None],
        )

    async def test_individual_action_uses_stable_attachment_key(self):
        case_id = self.create_case()
        key = cases.AttachmentKey(case_id, 1, 1)

        snapshot = await self.service.apply_individual(key, "fp", moderator_id=7)

        self.assertEqual(
            [item.learning_decision for item in snapshot.attachments],
            [None, "false_positive"],
        )
        self.assertEqual(snapshot.case.status, cases.CaseStatus.PENDING)

    async def test_identical_individual_retry_after_message_resolution_is_a_noop(self):
        case_id = self.create_case()
        key = cases.AttachmentKey(case_id, 1, 0)
        resolved = await self.service.apply_message(case_id, 1, "tp", moderator_id=7)

        repeated = await self.service.apply_individual(key, "tp", moderator_id=7)

        self.assertEqual(repeated, resolved)
        with self.assertRaises(ValueError):
            await self.service.apply_individual(key, "fp", moderator_id=7)

    def test_evidence_publication_identities_survive_store_restart(self):
        case_id = self.create_case()
        publish_evidence(self.store, case_id, 0, 50, 60)
        publish_evidence(self.store, case_id, 1, 50, 61)

        reopened = cases.DetectionCaseStore(Path(self.directory.name) / "cases.sqlite3")
        snapshot = reopened.get_case(case_id)

        self.assertEqual(
            [(item.batch_index, item.channel_id, item.message_id) for item in snapshot.publications],
            [(0, 50, 60), (1, 50, 61)],
        )


if __name__ == "__main__":
    unittest.main()
