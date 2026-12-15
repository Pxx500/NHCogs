import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.detection_case_fixtures import DetectionCaseBuilder
from tests.test_detection_cases import detection_cases_under_test as cases
from tests.test_pending_review_merge import case_review


class PersistedCaseProjectionTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.builder = DetectionCaseBuilder(
            cases,
            Path(self.temp_dir.name) / "cases.sqlite3",
        )

    def projections(self):
        snapshot = self.builder.snapshot()
        review = case_review.render_case(snapshot)
        timeline = case_review.render_timeline(snapshot)
        visible = "\n".join([
            review.title,
            review.description,
            *(field.value for page in review.pages for field in page),
            *timeline.case_notes,
        ])
        self.assertNotIn(snapshot.case.case_id, visible)
        self.assertNotIn("internal-stack-token", visible)
        return review, timeline

    def test_multi_message_multi_channel_signal_grouping(self):
        self.builder.add_message(
            channel_id=300,
            content="first signal",
            signals=(
                self.builder.signal("spam", "Repeated message\nRepeated message"),
                self.builder.signal("links", "Suspicious domain"),
            ),
            delete_status=cases.DeleteStatus.DELETED,
        )
        self.builder.add_message(
            channel_id=301,
            content="second signal",
            signals=(self.builder.signal("firstpost", "New account"),),
            delete_status=cases.DeleteStatus.ALREADY_GONE,
        )

        review, timeline = self.projections()
        self.assertEqual(review.channel_ids, (300, 301))
        self.assertEqual(review.description.count("Repeated message"), 1)
        self.assertLess(review.description.index("Suspicious domain"), review.description.index("New account"))
        first, second = timeline.messages
        self.assertEqual(first.signal_reasons, ("Repeated message", "Suspicious domain"))
        self.assertEqual(second.signal_reasons, ("New account",))
        self.assertEqual((first.delete_status, second.delete_status), ("Deleted", "Already gone"))

    def test_successful_captured_and_published_attachments(self):
        result = self.builder.add_message(
            content="image evidence",
            attachments=(
                self.builder.attachment(0, "one.png", description="first image"),
                self.builder.attachment(1, "two.png", spoiler=True),
            ),
            signals=(self.builder.signal("image", "Known suspicious image match"),),
            delete_status=cases.DeleteStatus.DELETED,
        )
        self.builder.capture(result.message.sequence, 0, "evidence/one.png")
        self.builder.capture(result.message.sequence, 1, "evidence/two.png")
        snapshot = self.builder.snapshot()
        attachment_keys = tuple(attachment.key for attachment in snapshot.attachments)
        self.builder.publish(attachment_keys)
        publications = self.builder.snapshot().publications
        self.assertEqual(len(publications), 1)
        self.assertEqual(publications[0].attachment_keys, attachment_keys)

        review, timeline = self.projections()
        self.assertFalse(review.incomplete_evidence)
        self.assertEqual(tuple(item.key for item in review.feedback_items), attachment_keys)
        first, second = timeline.messages[0].attachments
        self.assertEqual(first.description, "first image")
        self.assertTrue(second.spoiler)
        self.assertEqual((first.evidence_path, second.evidence_path), ("evidence/one.png", "evidence/two.png"))

    def test_capture_failed_evidence_missing(self):
        result = self.builder.add_message(
            content="missing image evidence",
            attachments=(
                self.builder.attachment(0, "publish-failed.png"),
                self.builder.attachment(1, "missing.png"),
            ),
            signals=(self.builder.signal("image", "Image could not be read"),),
        )
        self.builder.capture(
            result.message.sequence,
            0,
            "evidence/publish-failed.png",
        )
        self.assertTrue(
            self.builder.store.update_attachment_publication_error(
                self.builder.case_id,
                result.message.sequence,
                0,
                "evidence upload failed",
            )
        )
        self.builder.fail_capture(result.message.sequence, "internal capture exception")

        review, timeline = self.projections()
        self.assertTrue(review.incomplete_evidence)
        self.assertEqual([item.filename for item in review.feedback_items], ["publish-failed.png"])
        self.assertIn("missing.png", timeline.case_notes[0])
        warnings = next(field.value for field in review.fields if field.name == "Warnings:")
        self.assertIn("publish-failed.png", warnings)
        self.assertIn("missing.png", warnings)
        self.assertNotIn("internal capture exception", warnings)
        self.assertNotIn("evidence upload failed", warnings)

    def test_pending_image_review_awaiting_classification(self):
        result = self.builder.add_message(
            content="classification pending",
            attachments=(self.builder.attachment(0, "matched.png"),),
            signals=(self.builder.signal("image", "Known suspicious image match"),),
        )
        self.builder.capture(result.message.sequence, 0, "evidence/matched.png")
        self.builder.scan(result.message.sequence, 0, matched=True)
        self.builder.complete_operation("moderation_action", "banned")

        review, _ = self.projections()
        self.assertIn("Awaiting classification", review.description)
        self.assertEqual(review.moderation_status, "Banned")
        self.assertFalse(review.moderation_actions)
        self.assertTrue(review.feedback_items[0].detector_matched)
        self.assertIsNone(review.feedback_items[0].decision)

    def test_open_case_becomes_a_closed_kick_with_moderator_attribution(self):
        self.builder.add_message(
            content="pending text only",
            signals=(self.builder.signal("spam", "Repeated message"),),
        )
        pending, timeline = self.projections()
        self.assertIn("Status: Open", pending.description)
        self.assertEqual(pending.moderation_actions, ("ban", "kick", "ignore"))
        self.assertFalse(pending.feedback_items)
        self.assertEqual(timeline.messages[0].content, "pending text only")

        self.builder.resolve("kick", 9001)
        closed, _ = self.projections()
        self.assertIn("Status: Closed", closed.description)
        self.assertNotIn("Expires:", closed.description)
        self.assertEqual(closed.moderator_id, 9001)
        self.assertIn("Kick (<@9001>)", [field.value for field in closed.fields])

    def test_long_content_pagination_boundary(self):
        result = self.builder.add_message(
            channel_id=300,
            content="A" * 4500,
            attachments=tuple(
                self.builder.attachment(position, f"large-{position}.png")
                for position in range(3)
            ),
            signals=(
                self.builder.signal("spam", "Long detector detail " + "x" * 800),
                self.builder.signal("links", "Second detector detail " + "y" * 800),
            ),
        )
        for position in range(3):
            self.builder.capture(
                result.message.sequence,
                position,
                f"evidence/large-{position}.png",
            )
            self.assertTrue(
                self.builder.store.update_attachment_publication_error(
                    self.builder.case_id,
                    result.message.sequence,
                    position,
                    "review destination upload limit: " + "z" * 400,
                )
            )
        for operation_type in ("review_publish", "role_apply", "moderation_action"):
            self.builder.fail_operation(operation_type)
        self.assertTrue(self.builder.store.mark_case_needs_attention(self.builder.case_id))
        for channel_id in range(301, 305):
            self.builder.add_message(
                channel_id=channel_id,
                content=f"follow-up in {channel_id}",
                signals=(self.builder.signal("spam", f"Signal in {channel_id}"),),
            )

        review, timeline = self.projections()
        self.assertTrue(review.needs_attention)
        self.assertIn("+2 additional messages", review.description)
        self.assertEqual([message.channel_id for message in timeline.messages], list(range(300, 305)))
        self.assertEqual(timeline.messages[0].content, "A" * 4500)
        self.assertEqual(len(timeline.case_notes), 3)
        self.assertTrue(any("publication failed" in note for note in timeline.case_notes))
        self.assertTrue(any("mute" in note for note in timeline.case_notes))
        self.assertTrue(any("Moderation action failed" in note for note in timeline.case_notes))
        for page in review.pages:
            self.assertLessEqual(len(page), 25)
            self.assertTrue(all(len(field.value) <= 1024 for field in page))
