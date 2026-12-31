import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tests import test_github_tickets_review_regressions as regressions
from tests.githubtickets_loader import isolated_githubtickets_modules

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)


def at(minutes: int) -> datetime:
    return NOW + timedelta(minutes=minutes)


class AdvanceReviewProgressTests(unittest.TestCase):
    def setUp(self):
        context = isolated_githubtickets_modules(Path("unused"))
        self.mods = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.status = self.mods.models.ReviewStatus
        self.claimed = self.mods.models.ReviewProgress(since=NOW)

    def event(self, kind, minute, event_id, *, user=801, **fields):
        gh = self.mods.github_app
        return gh.TimelineEvent(
            kind=kind,
            actor=gh.GitHubUser(user, f"user{user}") if user is not None else None,
            occurred_at=at(minute),
            event_id=event_id,
            **fields,
        )

    def review(self, state, minute, event_id, **fields):
        return self.event("reviewed", minute, event_id, review_state=state, **fields)

    def advance(self, progress, *events):
        return self.mods.review_progress.advance_review_progress(
            progress, events, is_reviewer=lambda user: user.user_id == 801
        )

    def test_repeated_request_hands_the_ticket_back_to_the_reviewer(self):
        changes = self.review("changes_requested", 1, "r1")
        result = self.advance(self.claimed, changes)
        self.assertEqual((result.status, result.since), (self.status.CHANGES_REQUESTED, at(1)))

        again = self.event("review_requested", 5, "q1")
        requested = self.advance(result, changes, again)
        self.assertEqual(
            (requested.status, requested.since), (self.status.REREVIEW_REQUESTED, at(5))
        )
        self.assertEqual(self.advance(requested, changes, again), requested)

        approved = self.advance(requested, changes, again, self.review("approved", 9, "r2"))
        self.assertEqual((approved.status, approved.since), (self.status.APPROVED, at(9)))

    def test_other_people_comments_and_first_requests_change_nothing(self):
        for event in (
            self.review("approved", 1, "r1", user=802),
            self.event("review_requested", 1, "q1"),
            self.review("commented", 1, "r1"),
        ):
            result = self.advance(self.claimed, event)
            self.assertEqual((result.status, result.since), (self.status.WAITING, NOW))

        commented = self.advance(self.claimed, self.review("commented", 1, "r1"))
        self.assertIs(
            self.advance(commented, self.event("review_requested", 2, "q1")).status,
            self.status.REREVIEW_REQUESTED,
        )
        first_request = self.event("review_requested", 0, "q0")
        self.assertEqual(
            self.advance(commented, first_request, self.review("commented", 1, "r1")), commented
        )
        self.assertIs(
            self.advance(commented, self.event("review_requested", 2, "q1", user=802)).status,
            self.status.WAITING,
        )

    def test_dismissal_only_reverts_the_review_that_decided_the_status(self):
        approved = self.advance(self.claimed, self.review("approved", 1, "r1"))
        other = self.event("review_dismissed", 3, "d0", user=None, review_id="r0")
        self.assertEqual(self.advance(approved, other), approved)

        dismissal = self.event("review_dismissed", 3, "d1", user=None, review_id="r1")
        # The approval may be on an earlier timeline page or come back rewritten as dismissed
        for events in ((dismissal,), (self.review("dismissed", 1, "r1"), dismissal)):
            for start in (approved, self.claimed) if len(events) == 2 else (approved,):
                result = self.advance(start, *events)
                self.assertEqual((result.status, result.since), (self.status.WAITING, at(3)))
                self.assertEqual(self.advance(result, *events), result)


class ReviewProgressSyncTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        context = isolated_githubtickets_modules(self.path)
        self.mods = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.projection = regressions.FakeProjection()
        self.store, self.client, self.coordinator, self.sync, _, self.clock = (
            await regressions.ReviewRegressionTests()._make_env(
                self.mods, self.path, NOW, projection=self.projection
            )
        )
        self.addCleanup(self.store.close)
        self.pings = []
        self.unpinged = []
        self.fail_pings = False

        async def ping(_thread_id, target_id, content):
            if self.fail_pings:
                raise RuntimeError("controlled send failure")
            messages = self.pings if target_id is not None else self.unpinged
            messages.append((target_id, content))

        self.sync._send_activity_ping = ping
        self.client.bump_pr(labels=("Discord Ticket",), head_sha="sha1")
        await self.sync.poll_labeled_pull_requests_once()
        ticket = await self.store.get_active_ticket_by_pr(1, 77, 99)
        self.ticket_id = ticket.ticket_id
        self.clock[0] = at(1).replace(microsecond=350000)
        await self.coordinator.claim(
            self.ticket_id, self.mods.coordinator.TicketActor(101, True, False)
        )
        await self.sync.drain_outbox_once()
        await self.poll()

    async def poll(self, minute=None):
        if minute is not None:
            self.clock[0] = at(minute)
        await self.sync.poll_active_tickets_once()
        ticket = await self.store.get_ticket(self.ticket_id)
        return ticket.assigned[0].progress if ticket.assigned else None

    def add_event(self, kind, minute, event_id, **fields):
        gh = self.mods.github_app
        self.client.timeline.append(
            gh.TimelineEvent(
                kind=kind,
                actor=gh.GitHubUser(801, "DevA"),
                occurred_at=at(minute),
                event_id=event_id,
                **fields,
            )
        )

    async def join_second(self):
        actor = self.mods.coordinator.TicketActor(102, True, False)
        result = await self.coordinator.claim(self.ticket_id, actor)
        self.assertTrue(result.success)
        await self.sync.drain_outbox_once()
        await self.poll(3)
        return actor

    async def test_discord_claim_requests_once_and_does_not_ping_or_override_progress(self):
        self.assertEqual(self.client.calls.count(("request_reviewer", "DevA")), 1)
        self.add_event("reviewed", 4, "r1", review_state="approved")
        self.add_event("review_requested", 5, "q", requested_by_bot=True)
        await self.poll(5)
        before = await self.store.get_ticket(self.ticket_id)
        actor = await self.join_second()
        await self.coordinator.claim(self.ticket_id, actor)
        await self.sync.drain_outbox_once()
        current = await self.store.get_ticket(self.ticket_id)
        self.assertEqual(current.updated_at, before.updated_at)
        self.assertEqual(current.reviewer(101), before.reviewer(101))
        self.assertIs(current.overall_reviewer.progress.status, self.mods.models.ReviewStatus.APPROVED)
        self.assertFalse(current.review_requests)
        self.assertEqual(self.pings, [])
        self.assertEqual(self.client.calls.count(("request_reviewer", "DevB")), 1)
        self.assertEqual(self.client.calls.count(("add_assignee", "DevB")), 1)
        self.assertTrue((await self.coordinator.mark_finished(self.ticket_id, actor)).success)

    async def _erase_during_resolution(self):
        resolve = self.sync._resolve_eligible_member

        async def erase(guild_id, user):
            uid = await resolve(guild_id, user)
            if uid == 102:
                await self.coordinator.redact_user(uid, updated_at=at(2))
            return uid

        self.sync._resolve_eligible_member = erase
        await self.poll(3)
        self.assertIsNone(await self.store.get_profile(1, 102))
        self.assertNotIn(self.ticket_id, await self.store.user_reference_ticket_ids(102))

    async def test_ping_delivery_erasure_cannot_restore_user_history(self):
        await self.request((802, "DevB"))
        before = await self.store.get_ticket(self.ticket_id)
        send = self.sync._send_activity_ping

        async def erase(thread_id, target, content):
            await send(thread_id, target, content)
            await self.coordinator.redact_user(target, updated_at=at(2))

        self.sync._send_activity_ping = erase
        await self.poll(3)
        self.assertEqual([uid for uid, _ in self.pings], [102])
        self.assertIsNone(await self.store.get_profile(1, 102))
        self.assertNotIn(self.ticket_id, await self.store.user_reference_ticket_ids(102))
        self.assertEqual(await self.store.list_pings(self.ticket_id), ())
        self.assertEqual((await self.store.get_ticket(self.ticket_id)).ping_count, before.ping_count)

    async def test_erasure_between_resolution_and_assignment(self):
        self.client.bump_pr(assignees=(*self.client.snapshot.assignees,
                                       self.mods.github_app.GitHubUser(802, "DevB")))
        await self._erase_during_resolution()

    async def test_erasure_between_resolution_and_request(self):
        await self.request((802, "DevB"))
        await self._erase_during_resolution()

    async def _relink(self):
        await self.store.save_profile(
            guild_id=1, user_id=102, github_user_id=805, github_username="Other",
            automatic_pings=True, updated_at=at(5),
        )

    async def test_clearing_then_relinking_does_not_transfer_a_request(self):
        await self.request((802, "DevB"))
        await self.poll(3)
        await self.store.delete_profile(1, 102)
        await self.poll(4)
        await self._relink()
        ticket = await self.store.get_ticket(self.ticket_id)
        self.assertFalse(ticket.review_requests)
        self.assertNotIn(self.ticket_id, await self.store.user_reference_ticket_ids(102))
        actor = self.mods.coordinator.TicketActor(102, True, False)
        self.assertFalse((await self.coordinator.unassign(self.ticket_id, actor)).success)
        await self.sync.drain_outbox_once()
        self.assertNotIn(("remove_assignee", "Other"), self.client.calls)

    async def test_cancel_pending_add_after_clear_or_change(self):
        actor = self.mods.coordinator.TicketActor(102, True, False)
        for action in ("clear", "change"):
            with self.subTest(action=action):
                self.client.calls.clear()
                await self.set_push_pings(True, 102)
                self.assertTrue((await self.coordinator.claim(self.ticket_id, actor)).success)
                if action == "clear":
                    await self.store.delete_profile(1, 102)
                else:
                    await self._relink()
                self.assertTrue((await self.coordinator.unassign(self.ticket_id, actor)).success)
                await self.sync.drain_outbox_once()
                self.assertNotIn(("add_assignee", "DevB"), self.client.calls)
                self.assertNotIn(("request_reviewer", "DevB"), self.client.calls)
                self.assertNotIn(("remove_assignee", "Other"), self.client.calls)

    async def test_reconnect_reads_reviews_missed_while_unlinked(self):
        await self.join_second()
        self._second_event("reviewed", 4, "approval", "approved")
        await self.poll(4)
        self.assertEqual((await self.store.get_ticket(self.ticket_id)).reviewer(102).progress.status.value,
                         "approved")
        await self.store.delete_profile(1, 102)
        self._second_event("reviewed", 5, "changes", "changes_requested")
        await self.poll(6)
        await self.set_push_pings(True, 102)
        await self.poll(7)
        current = await self.store.get_ticket(self.ticket_id)
        self.assertEqual(current.overall_reviewer.progress.status.value, "changes_requested")
        self.assertEqual(current.reviewer(102).progress.since, at(5))

    async def test_relink_does_not_transfer_assignment_progress_or_cleanup(self):
        actor = await self.join_second()
        await self._relink()
        gh = self.mods.github_app
        self.client.timeline.append(gh.TimelineEvent(
            "reviewed", gh.GitHubUser(805, "Other"), at(6), "unrelated", "approved"
        ))
        await self.poll(6)
        assigned = (await self.store.get_ticket(self.ticket_id)).reviewer(102)
        self.assertIsNone(assigned.github_username)
        self.assertIs(assigned.progress.status, self.mods.models.ReviewStatus.WAITING)
        self.assertTrue((await self.coordinator.unassign(self.ticket_id, actor)).success)
        await self.sync.drain_outbox_once()
        self.assertNotIn(("remove_assignee", "Other"), self.client.calls)
        self.assertNotIn(("remove_review_request", "Other"), self.client.calls)

    async def _set_second(self, *, assigned, requested):
        gh = self.mods.github_app
        second = gh.GitHubUser(802, "DevB")
        self.client.bump_pr(
            assignees=(gh.GitHubUser(801, "DevA"), *((second,) if assigned else ())),
            requested_reviewers=(second,) if requested else (),
        )

    async def test_github_assignment_and_later_requests_each_ping(self):
        self._second_event("assigned", 3, "assign", by_other=True)
        await self._set_second(assigned=True, requested=False)
        self.fail_pings = True
        with self.assertLogs(self.mods.github_sync.log, level="ERROR"):
            await self.poll(3)
        self.fail_pings = False
        await self.poll(4)
        await self.poll(5)
        self.assertEqual(self.pings, [(102, "<@102> was assigned to this pull request")])

        self._second_event("review_requested", 6, "request")
        await self._set_second(assigned=True, requested=True)
        await self.poll(6)
        await self.poll(7)
        self.assertEqual(self.pings[1:], [(102, "<@102> was directly requested for review")])

        # The removal and the new request arrive together
        self._second_event("unassigned", 8, "unassign")
        self._second_event("review_request_removed", 8, "withdraw")
        await self._set_second(assigned=False, requested=False)
        await self.poll(8)
        self._second_event("review_requested", 9, "again")
        await self._set_second(assigned=False, requested=True)
        await self.poll(10)
        await self.poll(11)
        self.assertEqual([uid for uid, _ in self.pings], [102] * 3)
        self.assertIn("Your review was requested again", self.pings[-1][1])
        self.assertEqual(self.unpinged, [])
        self.assertIsNotNone((await self.store.get_ticket(self.ticket_id)).request(102))

    async def test_removal_and_new_request_in_one_poll_ping(self):
        self._second_event("assigned", 3, "assign", by_other=True)
        await self._set_second(assigned=True, requested=False)
        await self.poll(3)
        self._second_event("unassigned", 4, "unassign")
        self._second_event("review_requested", 5, "request")
        await self._set_second(assigned=False, requested=True)
        await self.poll(6)
        self.assertEqual([uid for uid, _ in self.pings], [102, 102])
        self.assertEqual(self.unpinged, [])
        self.assertIsNotNone((await self.store.get_ticket(self.ticket_id)).request(102))

    async def test_assignment_with_request_pings_once_and_own_or_reviewed_assignment_is_silent(self):
        for name, by_other, requested, reviewed, count in (
            ("request", True, True, False, 1),
            ("self", False, False, False, 0),
            ("reviewed", True, False, True, 0),
        ):
            with self.subTest(name):
                self.pings.clear()
                self._second_event("assigned", 3, f"{name}-assign", by_other=by_other)
                if requested:
                    self._second_event("review_requested", 3, f"{name}-request")
                if reviewed:
                    self._second_event("reviewed", 4, f"{name}-review", "approved")
                await self._set_second(assigned=True, requested=requested)
                await self.poll(5)
                await self.poll(6)
                self.assertEqual(len(self.pings), count)
                self.assertIsNotNone((await self.store.get_ticket(self.ticket_id)).reviewer(102))
                self._second_event("unassigned", 7, f"{name}-unassign")
                await self._set_second(assigned=False, requested=False)
                await self.poll(7)

    async def test_known_request_renewed_in_one_poll_pings(self):
        self._second_event("assigned", 3, "assign", by_other=True)
        self._second_event("review_requested", 3, "request")
        await self._set_second(assigned=True, requested=True)
        await self.poll(3)
        self._second_event("unassigned", 4, "unassign")
        self._second_event("review_request_removed", 4, "withdraw")
        self._second_event("review_requested", 5, "again")
        await self._set_second(assigned=False, requested=True)
        self.fail_pings = True
        with self.assertLogs(self.mods.github_sync.log, level="ERROR"):
            await self.poll(6)
        self.fail_pings = False
        await self.poll(7)
        await self.poll(8)
        self.assertEqual([uid for uid, _ in self.pings], [102, 102])

    async def test_second_removal_is_not_undone_by_a_request_from_between(self):
        for minute, kind, assigned, requested in (
            (3, "assigned", True, False), (4, "unassigned", False, False),
            (5, "assigned", True, False), (6, "review_requested", True, True),
            (8, "unassigned", False, True),
        ):
            self._second_event(kind, minute, f"{kind}{minute}", by_other=kind == "assigned")
            await self._set_second(assigned=assigned, requested=requested)
            await self.poll(minute)
        self.assertEqual(len(self.pings), 3)
        self.assertIsNone((await self.store.get_ticket(self.ticket_id)).request(102))

    async def test_assignment_and_request_during_pending_write_ping_once(self):
        await self.store.enqueue_outbox(
            guild_id=1, repository_id=77, pr_number=99,
            repository_full_name=self.client.snapshot.repository_full_name,
            operation=self.mods.models.GitHubOutboxOperation.REMOVE_ASSIGNEE,
            payload="DevD", now=self.clock[0],
        )
        self._second_event("assigned", 3, "assign", by_other=True)
        self._second_event("review_requested", 3, "request")
        await self._set_second(assigned=True, requested=True)
        await self.poll(3)
        self.assertEqual(self.pings, [])
        await self.sync.drain_outbox_once()
        await self.poll(4)
        await self.poll(5)
        self.assertEqual(self.pings, [(102, "<@102> was directly requested for review")])

    async def test_request_after_self_assignment_in_one_poll_pings(self):
        self._second_event("assigned", 3, "old", by_other=True)
        self._second_event("unassigned", 3, "removed")
        self._second_event("assigned", 3, "self")
        await self._set_second(assigned=True, requested=False)
        await self.poll(3)
        self.assertEqual(self.pings, [])
        self._second_event("unassigned", 4, "left")
        await self._set_second(assigned=False, requested=False)
        await self.poll(4)
        self._second_event("assigned", 5, "self-again")
        self._second_event("review_requested", 6, "request")
        await self._set_second(assigned=True, requested=True)
        await self.poll(8)
        self.assertEqual(self.pings, [(102, "<@102> was directly requested for review")])

    async def test_review_before_first_progress_read_answers_the_assignment(self):
        gh = self.mods.github_app
        self._second_event("assigned", 3, "assign", by_other=True)
        await self.coordinator.claim_from_github(
            self.ticket_id, user_id=102, github_user=gh.GitHubUser(802, "DevB"), ping=True
        )
        self._second_event("reviewed", 4, "review", "approved")
        await self._set_second(assigned=True, requested=False)
        await self.poll(5)
        self.assertEqual(self.pings, [])

    async def test_request_from_before_discord_unassign_does_not_undo_it(self):
        actor = await self.join_second()
        self.clock[0] = at(5)
        self.assertTrue((await self.coordinator.unassign(self.ticket_id, actor)).success)
        await self.sync.drain_outbox_once()
        self._second_event("review_requested", 4, "old")
        await self._set_second(assigned=False, requested=True)
        await self.poll(6)
        self.assertEqual(self.pings, [])
        self.assertIsNone((await self.store.get_ticket(self.ticket_id)).request(102))
        await self._set_second(assigned=False, requested=False)
        await self.poll(7)
        self._second_event("review_requested", 8, "new")
        await self._set_second(assigned=False, requested=True)
        await self.poll(8)
        self.assertEqual([uid for uid, _ in self.pings], [102])

    def _second_event(self, kind, minute, event_id, state=None, *, bot=False, by_other=False):
        gh = self.mods.github_app
        self.client.timeline.append(gh.TimelineEvent(
            kind, gh.GitHubUser(802, "DevB"), at(minute), event_id, state, requested_by_bot=bot,
            assigned_by_other=by_other,
        ))

    async def test_timeline_retry_does_not_backdate_a_later_request(self):
        self._second_event("reviewed", 2, "approval", "approved")
        self._second_event("review_requested", 2, "request")
        await self.request((802, "DevB"))
        send = self.sync._send_activity_ping

        async def fail_author(thread_id, target, content):
            if target is None:
                raise RuntimeError("author delivery failed")
            await send(thread_id, target, content)

        self.sync._send_activity_ping = fail_author
        with self.assertLogs(self.mods.github_sync.log, level="ERROR"):
            await self.poll(3)
        self.assertIsNotNone((await self.store.get_ticket(self.ticket_id)).request(102))
        self.sync._send_activity_ping = send
        await self.poll(4)
        await self.sync.drain_outbox_once()
        current = await self.store.get_ticket(self.ticket_id)
        self.assertIsNone(current.reviewer(102))
        self.assertIsNotNone(current.request(102))
        self.assertNotIn(("add_assignee", "DevB"), self.client.calls)
        self.assertEqual([uid for uid, _ in self.pings], [102])

    async def test_review_retry_does_not_claim_a_ticket_that_opened_after_the_review(self):
        self._second_event("reviewed", 2, "unsolicited", "commented")
        # A retry starts on the first page even when the review is outside the last 100 events.
        self.client.timeline.extend(
            self.mods.github_app.TimelineEvent("committed", None, at(2), f"commit-{i}")
            for i in range(101)
        )
        self.fail_pings = True
        with self.assertLogs(self.mods.github_sync.log, level="ERROR"):
            await self.poll(3)
        self.assertIsNone((await self.store.get_ticket(self.ticket_id)).reviewer(102))

        actor = self.mods.coordinator.TicketActor(101, True, False)
        self.assertTrue((await self.coordinator.unassign(self.ticket_id, actor)).success)
        await self.sync.drain_outbox_once()
        self.fail_pings = False
        await self.poll(4)
        await self.sync.drain_outbox_once()
        self.assertEqual(len(self.unpinged), 1)
        self.assertFalse((await self.store.get_ticket(self.ticket_id)).assigned)
        self.assertNotIn(("add_assignee", "DevB"), self.client.calls)

    async def test_review_retry_after_decline_and_manual_unassignment(self):
        first = self.mods.coordinator.TicketActor(101, True, False)
        second = self.mods.coordinator.TicketActor(102, True, False)
        self.assertTrue((await self.coordinator.unassign(self.ticket_id, first)).success)
        await self.sync.drain_outbox_once()
        self.assertTrue((await self.coordinator.decline(self.ticket_id, second)).success)

        self._second_event("reviewed", 2, "claim", "commented")
        self.fail_pings = True
        with self.assertLogs(self.mods.github_sync.log, level="ERROR"):
            await self.poll(3)
        self.assertIsNotNone((await self.store.get_ticket(self.ticket_id)).reviewer(102))
        self.assertTrue((await self.coordinator.unassign(self.ticket_id, second)).success)
        await self.sync.drain_outbox_once()
        self.fail_pings = False
        await self.poll(4)
        self.assertEqual(len(self.unpinged), 1)
        self.assertFalse((await self.store.get_ticket(self.ticket_id)).assigned)

    async def test_pending_write_replay_uses_requests_active_at_the_start(self):
        async def hold_assignment():
            await self.store.enqueue_outbox(
                guild_id=1, repository_id=77, pr_number=99,
                repository_full_name=self.client.snapshot.repository_full_name,
                operation=self.mods.models.GitHubOutboxOperation.REMOVE_ASSIGNEE,
                payload="DevD", now=self.clock[0],
            )

        await hold_assignment()
        self._second_event("reviewed", 2, "approval", "approved")
        self._second_event("review_requested", 3, "request")
        await self.request((802, "DevB"))
        await self.poll(4)
        await self.sync.drain_outbox_once()
        await self.poll(5)
        current = await self.store.get_ticket(self.ticket_id)
        self.assertIsNone(current.reviewer(102))
        self.assertIsNotNone(current.request(102))

        # In the next replay the request really did precede the review.
        await hold_assignment()
        self._second_event("reviewed", 6, "changes", "changes_requested")
        await self.request()
        await self.poll(7)
        state = await self.store.get_pr_sync_state(1, 77, 99)
        self.assertEqual(state.replay_requested_ids, (802,))
        await self.sync.drain_outbox_once()
        await self.poll(8)
        current = await self.store.get_ticket(self.ticket_id)
        self.assertIsNotNone(current.reviewer(102))
        self.assertIsNone((await self.store.get_pr_sync_state(1, 77, 99)).replay_requested_ids)

    async def test_unassign_in_lookup_keeps_the_reviewer_off_the_ticket(self):
        await self.request((802, "DevB"))
        await self.poll(3)
        await self.client.add_assignee("", "", 99, "DevB")
        resolve = self.sync._resolve_eligible_member
        actor = self.mods.coordinator.TicketActor(102, True, False)
        removed = []

        async def unassign(guild_id, user):
            uid = await resolve(guild_id, user)
            if uid == 102 and not removed:
                removed.append((await self.coordinator.unassign(self.ticket_id, actor)).success)
            return uid

        self.sync._resolve_eligible_member = unassign
        await self.poll(4)
        self.assertEqual(removed, [True])
        self.assertIsNone((await self.store.get_ticket(self.ticket_id)).reviewer(102))

    async def test_request_and_approval_in_one_poll_adds_reviewer(self):
        self._second_event("review_requested", 2, "request")
        self._second_event("reviewed", 2, "review", "approved")
        await self.poll(3)
        reviewer = (await self.store.get_ticket(self.ticket_id)).reviewer(102)
        self.assertIsNotNone(reviewer)
        self.assertEqual(reviewer.progress.status.value, "approved")

    async def test_withdrawal_before_comment_and_approval_prevents_joining(self):
        await self.request((802, "DevB"))
        await self.poll(3)
        await self.request()
        self._second_event("review_request_removed", 4, "withdrawn")
        self._second_event("reviewed", 4, "comments", "commented")
        self._second_event("reviewed", 4, "approval", "approved")
        await self.poll(4)
        self.assertIsNone((await self.store.get_ticket(self.ticket_id)).reviewer(102))

    async def test_comment_review_claims_open_ticket_and_gets_next_push(self):
        self.add_event("unassigned", 2, "remove")
        self.client.bump_pr(assignees=())
        await self.poll(2)
        self._second_event("reviewed", 3, "comments", "commented")
        await self.poll(3)
        await self.sync.drain_outbox_once()
        ticket = await self.store.get_ticket(self.ticket_id)
        self.assertEqual([r.user_id for r in ticket.assigned], [102])
        self.assertIs(ticket.reviewer(102).progress.status, self.mods.models.ReviewStatus.WAITING)
        self.assertEqual(self.client.calls.count(("add_assignee", "DevB")), 1)
        self.assertNotIn(("request_reviewer", "DevB"), self.client.calls)

        self.client.push("sha2", at(4))
        await self.poll(4)
        await self.poll(5)
        self.assertEqual([target for target, _ in self.pings], [102])
        self.assertIn("New commits", self.pings[0][1])

    async def test_approval_before_last_removal_does_not_claim_reopened_ticket(self):
        self._second_event("reviewed", 3, "review", "approved")
        self.add_event("unassigned", 3, "remove")
        self.client.bump_pr(assignees=())
        await self.poll(4)
        self.assertFalse((await self.store.get_ticket(self.ticket_id)).assigned)
        self._second_event("reviewed", 5, "later", "approved")
        await self.poll(6)
        self.assertIsNotNone((await self.store.get_ticket(self.ticket_id)).reviewer(102))

    async def test_new_rerequest_before_first_progress_poll_pings_once(self):
        actor = self.mods.coordinator.TicketActor(102, True, False)
        await self.coordinator.claim(self.ticket_id, actor)
        await self.sync.drain_outbox_once()
        self._second_event("reviewed", 2, "review", "approved")
        self._second_event("review_requested", 3, "again")
        await self.poll(4)
        await self.poll(5)
        self.assertEqual([uid for uid, _ in self.pings], [102])

    async def test_bot_rerequest_before_first_progress_poll_is_silent(self):
        actor = self.mods.coordinator.TicketActor(102, True, False)
        await self.coordinator.claim(self.ticket_id, actor)
        await self.sync.drain_outbox_once()
        self._second_event("reviewed", 2, "review", "approved")
        self._second_event("review_requested", 3, "bot", bot=True)
        await self.poll(4)
        self.assertEqual(self.pings, [])
        self.assertEqual((await self.store.get_ticket(self.ticket_id)).reviewer(102).progress.status.value,
                         "approved")

    async def test_github_removal_cancels_pending_review_request(self):
        actor = self.mods.coordinator.TicketActor(102, True, False)
        await self.coordinator.claim(self.ticket_id, actor)
        add, request = await self.store.list_due_outbox(at(3))
        await self.sync._process_outbox_item(add)
        await self.client.remove_assignee("", "", 99, "DevB")
        self._second_event("unassigned", 2, "remove")
        await self.poll(3)
        self.assertIsNone((await self.store.get_ticket(self.ticket_id)).reviewer(102))
        await self.sync._process_outbox_item(request)
        await self.poll(4)
        self.assertNotIn(("request_reviewer", "DevB"), self.client.calls)
        self.assertFalse(self.unpinged)

    async def test_unassign_during_author_notification_invalidates_snapshot_without_repeating_ping(self):
        await self.request((802, "DevB"))
        await self.poll(3)
        await self.client.add_assignee("", "", 99, "DevB")
        actor = self.mods.coordinator.TicketActor(102, True, False)
        send = self.sync._send_activity_ping

        async def unassign(*args):
            await send(*args)
            await self.coordinator.unassign(self.ticket_id, actor)
            await self.sync.drain_outbox_once()

        self.sync._send_activity_ping = unassign
        self.add_event("reviewed", 4, "notify", review_state="commented")
        await self.poll(4)
        self.assertIsNone((await self.store.get_ticket(self.ticket_id)).reviewer(102))
        self.sync._send_activity_ping = send
        await self.poll(5)
        self.assertEqual(len(self.unpinged), 1)
        self.assertIsNone((await self.store.get_ticket(self.ticket_id)).reviewer(102))

    async def test_requested_user_accepts_without_duplicate_request_and_unassigns(self):
        await self.request((802, "DevB"))
        self.client.timeline.append(self.mods.github_app.TimelineEvent(
            "review_requested", self.mods.github_app.GitHubUser(802, "DevB"), at(2), "req"
        ))
        await self.poll(3)
        ticket = await self.store.get_ticket(self.ticket_id)
        self.assertEqual(ticket.request(102).requested_at, at(2))
        groups = self.mods.my_tickets.group_my_tickets(
            [ticket], user_id=102, profile=None, team_ids=(), excluded_ticket_ids=()
        )
        self.assertEqual(groups.waiting_for_you, (ticket,))
        actor = await self.join_second()
        self.assertNotIn(("request_reviewer", "DevB"), self.client.calls)
        ticket = await self.store.get_ticket(self.ticket_id)
        self.assertFalse(ticket.review_requests)
        self.assertEqual([r.user_id for r in ticket.assigned], [101, 102])
        await self.coordinator.unassign(self.ticket_id, actor)
        await self.sync.drain_outbox_once()
        self.assertIn(("remove_review_request", "DevB"), self.client.calls)
        self.assertIn(("remove_assignee", "DevB"), self.client.calls)
        self.assertIsNone((await self.store.get_ticket(self.ticket_id)).next_action)

    async def test_requested_review_joins_when_github_drops_request_in_same_poll(self):
        gh = self.mods.github_app
        await self.request((802, "DevB"))
        await self.poll(3)
        await self.request()
        self.client.timeline.append(gh.TimelineEvent(
            "reviewed", gh.GitHubUser(802, "DevB"), at(4), "review-b", "changes_requested"
        ))
        await self.poll(4)
        await self.sync.drain_outbox_once()
        current = await self.store.get_ticket(self.ticket_id)
        self.assertEqual([r.user_id for r in current.assigned], [101, 102])
        self.assertFalse(current.review_requests)
        self.assertEqual(current.reviewer(102).progress.status.value, "changes_requested")
        self.assertIn(("add_assignee", "DevB"), self.client.calls)
        self.assertNotIn(("request_reviewer", "DevB"), self.client.calls)

    async def test_requested_comment_review_joins_even_with_an_existing_reviewer(self):
        await self.request((802, "DevB"))
        await self.poll(3)
        await self.request()
        self._second_event("reviewed", 4, "comments", "commented")
        await self.poll(4)
        await self.sync.drain_outbox_once()
        current = await self.store.get_ticket(self.ticket_id)
        self.assertEqual([r.user_id for r in current.assigned], [101, 102])
        self.assertFalse(current.review_requests)
        self.assertIn(("add_assignee", "DevB"), self.client.calls)
        self.assertNotIn(("request_reviewer", "DevB"), self.client.calls)

    async def test_unsolicited_reviews_do_not_join_after_request_disappears(self):
        await self.request((802, "DevB"))
        await self.poll(3)
        self.assertIsNotNone((await self.store.get_ticket(self.ticket_id)).request(102))
        await self.request()
        await self.poll(4)
        self.assertFalse((await self.store.get_ticket(self.ticket_id)).review_requests)
        for minute, state in enumerate(("commented", "approved"), start=5):
            self._second_event("reviewed", minute, state, state)
            await self.poll(minute)
            self.assertIsNone((await self.store.get_ticket(self.ticket_id)).reviewer(102))
        await self.join_second()
        self.assertNotIn(("request_reviewer", "DevB"), self.client.calls)

    async def test_requested_moderator_removes_self(self):
        await self.request((802, "DevB"))
        await self.poll(3)
        staff = self.mods.coordinator.TicketActor(102, True, True)
        self.assertTrue((await self.coordinator.unassign(self.ticket_id, staff)).success)
        ticket = await self.store.get_ticket(self.ticket_id)
        self.assertFalse(ticket.review_requests)
        self.assertIsNotNone(ticket.reviewer(101))
        await self.sync.drain_outbox_once()
        self.assertIn(("remove_review_request", "DevB"), self.client.calls)

    async def test_declining_requested_ticket_removes_request_and_keeps_exclusion(self):
        await self.coordinator.unassign(self.ticket_id, self.mods.coordinator.TicketActor(101, True, False))
        await self.sync.drain_outbox_once()
        await self.request((802, "DevB"))
        await self.poll(3)
        self.assertTrue((await self.store.get_ticket(self.ticket_id)).review_requests)
        self.assertTrue((await self.coordinator.decline(
            self.ticket_id, self.mods.coordinator.TicketActor(102, True, False)
        )).success)
        self.assertFalse((await self.store.get_ticket(self.ticket_id)).review_requests)
        await self.sync.drain_outbox_once()
        self.assertIn(("remove_review_request", "DevB"), self.client.calls)
        await self.request((802, "DevB"))
        await self.poll(4)
        self.assertFalse((await self.store.get_ticket(self.ticket_id)).review_requests)

    async def test_request_422_completes_without_losing_assignment(self):
        self.client.scripted_errors["request_reviewer"] = [
            self.mods.github_app.GitHubRequestError("request", 422)
        ]
        with self.assertLogs(self.mods.github_sync.log, level="WARNING"):
            await self.join_second()
        self.assertEqual(await self.store.list_due_outbox(at(100)), ())
        self.assertIsNotNone((await self.store.get_ticket(self.ticket_id)).reviewer(102))

    async def test_unassign_during_author_ping_cannot_restore_stale_github_assignee(self):
        actor = self.mods.coordinator.TicketActor(101, True, False)

        async def unassign(*args):
            self.assertTrue((await self.coordinator.unassign(self.ticket_id, actor)).success)

        self.sync._send_activity_ping = unassign
        self.add_event("reviewed", 4, "r1", review_state="approved")
        await self.poll(4)
        self.assertFalse((await self.store.get_ticket(self.ticket_id)).assigned)

    async def test_pending_assignment_does_not_hide_other_github_removal(self):
        actor = self.mods.coordinator.TicketActor(102, True, False)
        await self.coordinator.claim(self.ticket_id, actor)
        self.client.bump_pr(assignees=())
        await self.poll(4)
        await self.sync.drain_outbox_once()
        await self.poll(5)
        self.assertEqual(
            [r.user_id for r in (await self.store.get_ticket(self.ticket_id)).assigned], [102]
        )

    async def test_poll_after_migration_resolves_known_request_without_pinging(self):
        self._second_event("review_requested", 2, "old")
        for i in range(110):
            self.add_event("head_ref_force_pushed", 2, f"push-{i}")
        await self.request((802, "DevB"))
        state = await self.store.get_pr_sync_state(1, 77, 99)
        await self.store.save_pr_sync_state(
            replace(state, pr_etag=None, requested_reviewers=((802, "DevB"),), last_head_sha=None,
                    timeline_page=2, timeline_etag='"tl-p2-n11"'),
            ticket_id=self.ticket_id,
        )
        await self.poll(3)
        self.assertEqual((await self.store.get_ticket(self.ticket_id)).request(102).requested_at, at(2))
        self.assertEqual(self.pings, [])
        self.assertEqual(self.unpinged, [])

    async def test_unassign_during_review_lookup_supersedes_outbox_request(self):
        actor = self.mods.coordinator.TicketActor(102, True, False)
        await self.coordinator.claim(self.ticket_id, actor)

        async def unassign(*args):
            await self.coordinator.unassign(self.ticket_id, actor)
            return False

        self.client.has_reviewed = unassign
        await self.sync.drain_outbox_once()
        await self.sync.drain_outbox_once()
        self.assertNotIn(("request_reviewer", "DevB"), self.client.calls)
        self.assertIn(("remove_review_request", "DevB"), self.client.calls)

    async def test_each_reviewer_sees_their_status_and_author_sees_highest_priority(self):
        await self.join_second()
        self.add_event("reviewed", 4, "approval", review_state="approved")
        await self.poll(4)
        ticket = await self.store.get_ticket(self.ticket_id)
        entry = self.mods.githubtickets._my_ticket_entry
        self.assertIn("**Approved**", entry(ticket, 101, None))
        self.assertIn("**Waiting for review**", entry(ticket, 102, None))
        await self.store.save_profile(
            guild_id=1, user_id=103, github_user_id=803, github_username="AuthorDev",
            automatic_pings=True, updated_at=NOW,
        )
        author = await self.store.get_profile(1, 103)
        self.assertIn("**Approved**", entry(ticket, 103, author))
        gh = self.mods.github_app
        self.client.timeline.append(gh.TimelineEvent(
            "reviewed", gh.GitHubUser(802, "DevB"), at(5), "rb", "changes_requested"
        ))
        await self.poll(5)
        ticket = await self.store.get_ticket(self.ticket_id)
        self.assertIn("**Approved**", entry(ticket, 101, None))
        self.assertIn("**Changes requested**", entry(ticket, 103, author))
        groups = self.mods.my_tickets.group_my_tickets(
            [ticket], user_id=103, profile=author, team_ids=(), excluded_ticket_ids=()
        )
        self.assertEqual(groups.waiting_for_you, (ticket,))

    async def test_failed_rereview_retries_only_the_failed_recipient(self):
        await self.join_second()
        gh = self.mods.github_app
        for uid, name in ((801, "DevA"), (802, "DevB")):
            actor = gh.GitHubUser(uid, name)
            self.client.timeline.extend((
                gh.TimelineEvent("reviewed", actor, at(4), f"r{uid}", "approved"),
                gh.TimelineEvent("review_requested", actor, at(5), f"q{uid}"),
            ))
        send = self.sync._send_activity_ping

        async def fail_second(thread_id, target, content):
            if target == 102:
                raise RuntimeError("controlled failure")
            await send(thread_id, target, content)

        self.sync._send_activity_ping = fail_second
        with self.assertLogs(self.mods.github_sync.log, level="ERROR"):
            await self.poll(5)
        self.sync._send_activity_ping = send
        await self.poll(6)
        await self.poll(7)
        self.assertEqual([target for target, _ in self.pings], [101, 102])

    async def test_manual_github_addition_skips_current_push_and_removal_keeps_first_reviewer(self):
        gh = self.mods.github_app
        first = (await self.store.get_ticket(self.ticket_id)).reviewer(101)
        self.client.bump_pr(assignees=(gh.GitHubUser(801, "DevA"), gh.GitHubUser(802, "DevB")))
        self.client.push("sha2", at(4))
        await self.poll(4)
        ticket = await self.store.get_ticket(self.ticket_id)
        self.assertEqual([r.user_id for r in ticket.assigned], [101, 102])
        self.assertEqual([target for target, _ in self.pings], [101])
        self.assertNotIn(("add_assignee", "DevB"), self.client.calls)
        self.client.bump_pr(assignees=(gh.GitHubUser(801, "DevA"),))
        await self.poll(5)
        ticket = await self.store.get_ticket(self.ticket_id)
        self.assertEqual(ticket.assigned, (first,))
        self.assertIsNone(ticket.next_action)
        self.assertEqual((await self.store.list_exclusions(self.ticket_id))[0].user_id, 102)

    async def test_large_push_lists_fit_one_message_and_allow_only_visible_mentions(self):
        for index in range(115):
            uid = 10**18 + index
            await self.store.save_profile(
                guild_id=1, user_id=uid, github_user_id=900 + index,
                github_username=f"Reviewer-{index}", automatic_pings=True, updated_at=at(2),
            )
            await self.store.claim(self.ticket_id, uid, at(2), at(2))
        self.client.push("sha2", at(3))
        await self.poll(3)
        await self.poll(4)
        (targets, content), = self.pings
        self.assertLessEqual(len(content), 2000)
        self.assertLessEqual(len(targets), 100)
        self.assertIn(f"and {116 - len(targets)} more", content)
        self.assertEqual(" ".join(f"<@{uid}>" for uid in targets), content.split(" New commits")[0])

    async def test_large_conflict_reason_list_fits_one_message(self):
        for index in range(110):
            uid = 10**18 + index
            await self.store.save_profile(
                guild_id=1, user_id=uid, github_user_id=900 + index,
                github_username=f"Reviewer-{index}", automatic_pings=True,
                notify_author_pushes=False, updated_at=at(2),
            )
            await self.store.claim(self.ticket_id, uid, at(2), at(2))
        await self.set_push_pings(False)
        ticket = await self.store.get_ticket(self.ticket_id)
        await self.sync._deliver_conflict_ping(
            ticket, ticket.assigned, at(3), self.client.snapshot, "sha2"
        )
        (targets, content), = self.unpinged
        self.assertIsNone(targets)
        self.assertLessEqual(len(content), 2000)
        self.assertIn(f"and {111 - content.count('pings disabled')} more", content)

    async def test_grouped_push_mentions_only_enabled_reviewers_and_skips_force_pusher(self):
        await self.join_second()
        self.client.push("sha2", at(4))
        await self.poll(4)
        self.assertEqual([target for target, _ in self.pings], [(101, 102)])
        self.assertIn("<@101> <@102>", self.pings[0][1])
        self.client.push("sha3", at(5))
        self.add_event("head_ref_force_pushed", 5, "force")
        await self.poll(5)
        self.assertEqual(self.pings[-1][0], 102)
        self.assertNotIn("<@101>", self.pings[-1][1])
        await self.set_push_pings(False, 102)
        self.client.push("sha4", at(6))
        await self.poll(6)
        self.assertEqual(self.pings[-1][0], 101)
        await self.set_push_pings(False)
        self.client.push("sha5", at(7))
        await self.poll(7)
        self.assertEqual(len(self.unpinged), 1)
        self.assertIn("DevA (pings disabled), DevB (pings disabled)", self.unpinged[0][1])

    async def test_force_push_retry_still_skips_the_reviewer_who_pushed(self):
        await self.join_second()
        self.client.push("sha2", at(5))
        self.add_event("head_ref_force_pushed", 5, "force")
        self.fail_pings = True
        with self.assertLogs(self.mods.github_sync.log, level="ERROR"):
            await self.poll(5)
        self.fail_pings = False
        await self.poll(6)
        await self.poll(7)
        self.assertEqual([target for target, _ in self.pings], [102])
        self.assertIn("force-pushed", self.pings[0][1])

    async def test_group_push_retry_does_not_repeat_successful_rereview(self):
        await self.join_second()
        self.add_event("reviewed", 4, "r1", review_state="approved")
        await self.poll(4)
        self.add_event("review_requested", 5, "q1")
        self.client.push("sha2", at(5))
        send = self.sync._send_activity_ping

        async def fail_push(thread_id, target, content):
            if "New commits" in content:
                raise RuntimeError("controlled failure")
            await send(thread_id, target, content)

        self.sync._send_activity_ping = fail_push
        with self.assertLogs(self.mods.github_sync.log, level="ERROR"):
            await self.poll(5)
        self.sync._send_activity_ping = send
        await self.poll(6)
        self.assertEqual([target for target, _ in self.pings], [101, 102])

    async def test_group_conflict_resolution_skips_reviewer_already_pinged(self):
        await self.join_second()
        self.add_event("reviewed", 4, "r1", review_state="approved")
        self.client.bump_pr(mergeable=False)
        await self.poll(4)
        self.client.push("merge", at(5), "base")
        self.client.bump_pr(mergeable=None)
        self.add_event("review_requested", 5, "q1")
        await self.poll(5)
        self.client.bump_pr(mergeable=True)
        await self.poll(6)
        self.assertEqual([target for target, _ in self.pings], [101, 102])

    async def test_conflicting_assignee_on_later_page_keeps_review_for_retry(self):
        gh = self.mods.github_app
        for index in range(101):
            self.add_event("head_ref_force_pushed", 0, f"f{index}")
        await self.poll(2)
        before = await self.store.get_pr_sync_state(1, 77, 99)
        self.assertEqual(before.timeline_page, 2)

        self.client.bump_pr(updated_at=at(6))
        self.add_event("unassigned", 4, "u1")
        self.client.timeline.append(
            gh.TimelineEvent("reviewed", gh.GitHubUser(802, "DevB"), at(5), "r1", "approved")
        )
        self.clock[0] = at(7)
        self.assertFalse(await self.sync.poll_active_tickets_once())
        self.assertEqual(await self.store.get_pr_sync_state(1, 77, 99), before)
        self.client.bump_pr(assignees=(), updated_at=at(8))
        await self.poll(9)
        self.assertEqual([r.user_id for r in (await self.store.get_ticket(self.ticket_id)).assigned], [102])
        await self.sync.drain_outbox_once()
        self.assertEqual(self.client.calls.count(("add_assignee", "DevB")), 1)

    async def test_removal_ends_claim_before_another_approval_and_reassignment(self):
        gh = self.mods.github_app
        self.add_event("unassigned", 4, "u1")
        self.client.timeline.append(
            gh.TimelineEvent("reviewed", gh.GitHubUser(802, "DevB"), at(5), "r1", "approved")
        )
        self.add_event("assigned", 5, "a1")
        self.client.bump_pr(title="Updated title", updated_at=at(6))
        await self.poll(7)
        self.assertEqual([r.user_id for r in (await self.store.get_ticket(self.ticket_id)).assigned], [101, 102])
        await self.sync.drain_outbox_once()
        await self.poll(8)
        self.assertEqual([r.user_id for r in (await self.store.get_ticket(self.ticket_id)).assigned], [101, 102])
        self.assertEqual(self.client.calls.count(("add_assignee", "DevB")), 1)

    async def test_delayed_removal_is_compared_to_claim_before_a_title_change(self):
        gh = self.mods.github_app
        self.client.bump_pr(title="Updated title", updated_at=at(6))
        await self.poll(7)
        self.add_event("unassigned", 1, "u1")
        self.client.timeline.append(
            gh.TimelineEvent("reviewed", gh.GitHubUser(802, "DevB"), at(5), "r1", "approved")
        )
        self.add_event("assigned", 5, "a1")
        await self.poll(8)
        self.assertEqual([r.user_id for r in (await self.store.get_ticket(self.ticket_id)).assigned], [101, 102])

    async def test_seen_removal_does_not_end_the_new_claim_in_the_same_second(self):
        self.add_event("unassigned", 4, "u1")
        self.add_event("assigned", 4, "a1")
        await self.poll(4)
        reclaimed = await self.store.get_ticket(self.ticket_id)
        self.assertEqual([r.user_id for r in reclaimed.assigned], [101])
        self.assertEqual(reclaimed.updated_at, at(4))

        self.add_event("reviewed", 5, "r1", review_state="commented")
        await self.poll(6)
        current = await self.store.get_ticket(self.ticket_id)
        self.assertEqual(current.transition_version, reclaimed.transition_version)

    async def test_unassignment_after_approval_in_one_poll_keeps_ticket_open(self):
        self.client.calls.clear()
        self.add_event("reviewed", 5, "r1", review_state="approved")
        self.add_event("unassigned", 6, "u1")
        self.client.bump_pr(assignees=())
        await self.poll(7)
        await self.sync.drain_outbox_once()
        await self.poll(8)
        ticket = await self.store.get_ticket(self.ticket_id)
        self.assertIs(ticket.state, self.mods.models.TicketState.OPEN)
        self.assertFalse(ticket.assigned)
        self.assertNotIn(("add_assignee", "DevA"), self.client.calls)

    async def test_review_after_unassignment_in_one_poll_claims_ticket_again(self):
        self.client.calls.clear()
        self.add_event("unassigned", 5, "u1")
        self.add_event("reviewed", 6, "r1", review_state="changes_requested")
        self.client.bump_pr(assignees=())
        await self.poll(7)
        await self.sync.drain_outbox_once()
        await self.poll(8)
        ticket = await self.store.get_ticket(self.ticket_id)
        self.assertIs(ticket.state, self.mods.models.TicketState.CLAIMED)
        self.assertEqual([r.user_id for r in ticket.assigned], [101])
        self.assertEqual(self.client.calls.count(("add_assignee", "DevA")), 1)

    async def test_push_keeps_the_status_until_the_author_requests_another_review(self):
        status = self.mods.models.ReviewStatus
        self.add_event("reviewed", 5, "r1", review_state="changes_requested")
        progress = await self.poll(5)
        self.assertEqual((progress.status, progress.since), (status.CHANGES_REQUESTED, at(5)))

        self.client.push("sha2", at(8))
        progress = await self.poll(8)
        self.assertIs(progress.status, status.CHANGES_REQUESTED)
        self.assertEqual(progress.commits_pushed_at, at(8))
        self.assertEqual(len(self.pings), 1)

        self.client.push("sha3", at(10))
        self.add_event("review_requested", 10, "q1")
        progress = await self.poll(10)
        self.assertIs(progress.status, status.REREVIEW_REQUESTED)
        self.assertIsNone(progress.commits_pushed_at)
        self.assertEqual(len(self.pings), 2)
        self.assertEqual(self.pings[-1][0], 101)
        self.assertIn("requested again", self.pings[-1][1])

        await self.poll(11)
        self.assertEqual(len(self.pings), 2)

    async def has_conflicts(self):
        return (await self.store.get_ticket(self.ticket_id)).has_conflicts

    async def test_merging_the_base_branch_is_not_reported_as_new_commits(self):
        self.add_event("reviewed", 5, "r1", review_state="changes_requested")
        await self.poll(5)
        self.client.push("merge1", at(6), "base")
        progress = await self.poll(6)
        self.assertIsNone(progress.commits_pushed_at)
        self.assertEqual(self.pings, [])

        self.client.push("feature", at(7))
        self.client.push("merge2", at(7), "base")
        progress = await self.poll(7)
        self.assertEqual(progress.commits_pushed_at, at(7))
        self.assertEqual(len(self.pings), 1)
        self.assertIn("New commits", self.pings[0][1])

    async def test_resolved_conflicts_ping_once_github_confirms_them(self):
        self.client.bump_pr(mergeable=False)
        await self.poll(5)
        self.assertTrue(await self.has_conflicts())
        self.assertEqual(self.pings, [])

        # GitHub first repeats the old result, then checks again
        self.client.push("merge1", at(6), "base")
        await self.poll(6)
        self.client.bump_pr(mergeable=None)
        await self.poll(7)
        self.assertTrue(await self.has_conflicts())
        self.assertEqual(self.pings, [])

        self.client.bump_pr(mergeable=True)
        await self.poll(8)
        self.assertFalse(await self.has_conflicts())
        self.assertEqual(len(self.pings), 1)
        self.assertIn("conflicts were resolved", self.pings[0][1])
        await self.poll(9)
        self.assertEqual(len(self.pings), 1)

    async def test_conflicts_that_disappear_without_a_push_do_not_ping(self):
        self.client.bump_pr(mergeable=False)
        await self.poll(5)
        self.client.bump_pr(mergeable=True)
        await self.poll(6)
        self.assertFalse(await self.has_conflicts())
        self.assertEqual(self.pings, [])

    async def test_a_merge_that_leaves_conflicts_does_not_ping(self):
        self.client.bump_pr(mergeable=False)
        await self.poll(5)
        self.client.push("merge1", at(6), "base")
        for minute in (6, 7, 8):
            await self.poll(minute)
        self.assertTrue(await self.has_conflicts())
        # The base branch changed later, so this merge did not resolve them
        self.client.bump_pr(mergeable=True)
        await self.poll(600)
        self.assertFalse(await self.has_conflicts())
        self.assertEqual(self.pings, [])

    async def test_listed_conflicts_are_reported_even_if_the_bot_never_saw_them(self):
        self.client.push("merge1", at(6), "base", lists_conflicts=True)
        await self.poll(6)
        self.assertEqual(len(self.pings), 1)
        self.assertIn("conflicts were resolved", self.pings[0][1])

    async def test_a_push_missing_from_the_timeline_waits_for_one_more_poll(self):
        self.client.bump_pr(head_sha="sha2")
        await self.poll(6)
        self.assertEqual(self.pings, [])
        await self.poll(7)
        self.assertEqual(len(self.pings), 1)

        self.client.bump_pr(head_sha="merge1")
        await self.poll(8)
        self.client.bump_pr(head_sha="sha2")
        self.client.push("merge1", at(8), "base")
        await self.poll(9)
        self.assertEqual(len(self.pings), 1)

    async def test_a_push_between_the_two_github_reads_is_still_recognized(self):
        self.client.push("merge1", at(6), "base")
        self.client.bump_pr(head_sha="sha1")
        await self.poll(6)
        self.client.bump_pr(head_sha="merge1")
        for minute in (7, 8, 9):
            await self.poll(minute)
        self.assertEqual(self.pings, [])

    async def test_a_merge_on_top_of_an_older_commit_from_another_page_pings(self):
        # GitHub lists commits by date, so the merged local commit is not on the last page
        for index in range(110):
            self.add_event("head_ref_force_pushed", 0, f"f{index}")
        await self.poll(5)
        self.client.push("merge1", at(6), "base")
        event = self.client.timeline.pop()
        self.client.timeline.append(replace(event, parent_shas=("older", "base")))
        await self.poll(6)
        await self.poll(7)
        self.assertEqual(len(self.pings), 1)
        self.assertIn("New commits", self.pings[0][1])

    async def test_a_merged_branch_listed_on_an_earlier_page_pings(self):
        self.client.timeline.append(
            self.mods.github_app.TimelineEvent(
                kind="committed", actor=None, occurred_at=at(0), event_id="feature",
                parent_shas=("base",),
            )
        )
        for index in range(110):
            self.add_event("head_ref_force_pushed", 0, f"f{index}")
        await self.poll(5)
        self.client.push("merge1", at(6), "feature")
        await self.poll(6)
        self.assertEqual(len(self.pings), 1)

    async def test_a_rereview_ping_replaces_the_conflict_ping(self):
        self.add_event("reviewed", 5, "r1", review_state="changes_requested")
        self.client.bump_pr(mergeable=False)
        await self.poll(5)
        self.client.push("merge1", at(6), "base")
        self.client.bump_pr(mergeable=None)
        self.add_event("review_requested", 6, "q1")
        await self.poll(6)
        self.client.bump_pr(mergeable=True)
        await self.poll(7)
        self.assertFalse(await self.has_conflicts())
        self.assertEqual(len(self.pings), 1)
        self.assertIn("requested again", self.pings[0][1])

    async def test_a_failed_conflict_ping_is_retried(self):
        self.client.bump_pr(mergeable=False)
        await self.poll(5)
        self.client.push("merge1", at(6), "base")
        self.client.bump_pr(mergeable=True)
        self.fail_pings = True
        await self.poll(6)
        self.fail_pings = False
        await self.poll(7)
        await self.poll(8)
        self.assertEqual(len(self.pings), 1)
        self.assertIn("conflicts were resolved", self.pings[0][1])

    async def test_an_unfinished_conflict_check_asks_for_one_early_retry(self):
        self.client.bump_pr(mergeable=None)
        self.assertFalse(await self.sync.poll_active_tickets_once())
        self.assertTrue(await self.sync.poll_active_tickets_once())

    async def test_failed_rereview_ping_is_retried_without_delaying_the_status(self):
        status = self.mods.models.ReviewStatus
        self.add_event("reviewed", 5, "r1", review_state="changes_requested")
        await self.poll(5)
        self.add_event("review_requested", 10, "q1")
        self.fail_pings = True
        self.assertIs((await self.poll(10)).status, status.REREVIEW_REQUESTED)
        self.assertEqual(self.pings, [])
        self.fail_pings = False
        self.assertIs((await self.poll(11)).status, status.REREVIEW_REQUESTED)
        self.assertEqual(len(self.pings), 1)

    async def test_failed_rereview_suppresses_push_until_retry_succeeds(self):
        self.add_event("reviewed", 5, "r1", review_state="changes_requested")
        await self.poll(5)
        self.client.push("sha2", at(10))
        self.add_event("review_requested", 10, "q1")
        send = self.sync._send_activity_ping
        attempts = []

        async def fail_first(thread_id, target_id, content):
            attempts.append(content)
            if len(attempts) == 1:
                raise RuntimeError("controlled re-review failure")
            await send(thread_id, target_id, content)

        self.sync._send_activity_ping = fail_first
        with self.assertLogs(self.mods.github_sync.log, level="ERROR"):
            self.assertTrue((await self.poll(10)).rereview_ping_pending)
        self.assertEqual(self.pings, [])
        self.assertEqual((await self.store.get_pr_sync_state(1, 77, 99)).last_head_sha, "sha2")
        self.assertFalse((await self.poll(11)).rereview_ping_pending)
        await self.poll(12)
        self.assertEqual(len(attempts), 2)
        self.assertIn("requested again", attempts[0])
        self.assertEqual(self.pings, [(101, attempts[0])])

    async def test_requests_older_than_the_claim_do_not_ping(self):
        actor = self.mods.coordinator.TicketActor(101, True, False)
        self.add_event("reviewed", 5, "r1", review_state="changes_requested")
        await self.poll(5)
        await self.coordinator.unassign(self.ticket_id, actor)
        released = await self.store.get_ticket(self.ticket_id)
        self.assertEqual(released.status_since, at(5))
        self.add_event("review_requested", 6, "q1")
        await self.sync.drain_outbox_once()
        await self.poll(7)
        self.clock[0] = at(8)
        await self.coordinator.claim(self.ticket_id, actor)
        await self.sync.drain_outbox_once()
        self.add_event("assigned", 8, "a1")
        progress = await self.poll(9)
        self.assertIs(progress.status, self.mods.models.ReviewStatus.REREVIEW_REQUESTED)
        self.assertEqual(self.pings, [])

    async def test_claim_finds_reviews_on_earlier_timeline_pages(self):
        actor = self.mods.coordinator.TicketActor(101, True, False)
        await self.coordinator.unassign(self.ticket_id, actor)
        await self.sync.drain_outbox_once()
        self.add_event("reviewed", 0, "r1", review_state="changes_requested")
        for index in range(110):
            self.add_event("head_ref_force_pushed", 1, f"f{index}")
        await self.poll(2)
        self.clock[0] = at(3)
        await self.coordinator.claim(self.ticket_id, actor)
        await self.sync.drain_outbox_once()
        progress = await self.poll(4)
        self.assertIs(progress.status, self.mods.models.ReviewStatus.CHANGES_REQUESTED)
        self.assertEqual(self.pings, [])
        self.add_event("review_requested", 5, "q1")
        progress = await self.poll(5)
        self.assertIs(progress.status, self.mods.models.ReviewStatus.REREVIEW_REQUESTED)
        self.assertEqual(len(self.pings), 1)

    async def test_reading_the_history_keeps_teams_and_linking_later_still_finds_reviews(self):
        gh = self.mods.github_app
        actor = self.mods.coordinator.TicketActor(104, True, False)
        await self.coordinator.unassign(
            self.ticket_id, self.mods.coordinator.TicketActor(101, True, False)
        )
        await self.sync.drain_outbox_once()
        team = self.client.snapshot.requested_teams[0]
        self.add_event("review_request_removed", 1, "t1", team=team)
        self.client.timeline.append(
            gh.TimelineEvent(
                kind="reviewed", actor=gh.GitHubUser(804, "DevD"), occurred_at=at(1),
                event_id="r1", review_state="commented",
            )
        )
        for index in range(110):
            self.add_event("head_ref_force_pushed", 1, f"f{index}")
        self.add_event("review_requested", 2, "t2", team=team)
        await self.poll(2)
        self.client.bump_pr(requested_teams=())
        await self.poll(3)
        await self.coordinator.claim(self.ticket_id, actor)
        self.assertFalse((await self.poll(4)).history_read)

        await self.store.save_profile(
            guild_id=1, user_id=104, github_user_id=804, github_username="DevD",
            automatic_pings=True, updated_at=at(5),
        )
        self.client.scripted_errors["timeline"] = [
            gh.GitHubRequestError("read pull request timeline", 502, retryable=True)
        ]
        self.assertFalse((await self.poll(5)).history_read)
        progress = await self.poll(6)
        self.assertTrue(progress.history_read)
        self.assertEqual(progress.event_id, "r1")
        self.assertEqual((await self.store.get_ticket(self.ticket_id)).team_ids, (50,))

    async def test_discovery_does_not_apply_a_timeline_to_a_replacement_ticket(self):
        read_timeline = self.client.list_issue_timeline

        async def replace_during_fetch(*args):
            await self.coordinator.finish_from_github(self.ticket_id)
            self.client.bump_pr(assignees=())
            created = await self.coordinator.create_ticket_from_github(
                1, self.client.snapshot, author_id=None, teams=()
            )
            self.assertTrue(created.success)
            return await read_timeline(*args)

        self.client.list_issue_timeline = replace_during_fetch
        await self.sync._baseline_discovered_ticket(1, self.client.snapshot)
        replacement = await self.store.get_active_ticket_by_pr(1, 77, 99)
        self.assertNotEqual(replacement.ticket_id, self.ticket_id)
        self.assertIs(replacement.state, self.mods.models.TicketState.OPEN)
        state = await self.store.get_pr_sync_state(1, 77, 99)
        self.assertEqual(state.pr_etag, self.client.snapshot.etag)
        self.assertFalse(state.initial_reviews_checked)

    async def test_discovery_finds_the_review_of_an_existing_assignee(self):
        await self.coordinator.finish_from_github(self.ticket_id)
        gh = self.mods.github_app
        self.sync._label_removed_at.clear()
        self.add_event("reviewed", 0, "r1", review_state="changes_requested")
        self.client.bump_pr(
            labels=("Discord Ticket",), assignees=(gh.GitHubUser(801, "DevA"),)
        )
        self.clock[0] = at(3)
        await self.sync.drain_outbox_once()
        self.client.bump_pr(labels=("Discord Ticket",))
        self.sync._label_removed_at.clear()
        await self.sync.poll_labeled_pull_requests_once()
        self.ticket_id = (await self.store.get_active_ticket_by_pr(1, 77, 99)).ticket_id
        progress = await self.poll(4)
        self.assertIs(progress.status, self.mods.models.ReviewStatus.CHANGES_REQUESTED)

    async def test_comment_reviews_do_not_edit_the_ticket(self):
        edits = []

        async def edit_ticket(ticket, *, reviewer_github=None):
            edits.append((ticket, reviewer_github))

        self.projection.edit_ticket = edit_ticket
        for minute in (5, 6):
            self.add_event("reviewed", minute, f"r{minute}", review_state="commented")
            await self.poll(minute)
        self.assertEqual(edits, [])

    def _restore_single_reviewer_schema(self, version):
        self.store.close()
        with closing(sqlite3.connect(self.path / "tickets.sqlite")) as current, closing(
            sqlite3.connect(":memory:")
        ) as earlier:
            earlier.row_factory = sqlite3.Row
            earlier.execute("PRAGMA foreign_keys = ON")
            self.mods.store.apply_migrations(
                earlier, self.mods.store.MIGRATIONS[:version], label="test"
            )
            for table in ("profiles", "github_teams", "github_team_members", "github_pr_sync",
                          "tickets", "ticket_teams"):
                names = [row[1] for row in current.execute(f"PRAGMA table_info({table})")]
                columns = [row[1] for row in earlier.execute(f"PRAGMA table_info({table})")
                           if row[1] in names]
                fields = ", ".join(columns)
                earlier.executemany(
                    f"INSERT INTO {table} ({fields}) VALUES ({', '.join('?' for _ in columns)})",
                    current.execute(f"SELECT {fields} FROM {table}"),
                )
            earlier.execute("UPDATE tickets SET assignee_id = 101 WHERE state = 'claimed'")
            earlier.commit()
            earlier.backup(current)

    async def test_upgrade_finds_the_status_of_tickets_claimed_earlier(self):
        self.add_event("reviewed", 3, "r0", review_state="commented")
        self.add_event("review_requested", 4, "q1")
        self.add_event("reviewed", 5, "r1", review_state="approved")
        await self.poll(5)
        self._restore_single_reviewer_schema(7)
        self.store.open()
        await self.store.initialize()
        self.assertEqual(await self.store.due_ticket_ids(at(6)), (self.ticket_id,))
        progress = await self.poll(6)
        self.assertEqual(
            (progress.status, progress.since), (self.mods.models.ReviewStatus.APPROVED, at(5))
        )
        self.assertEqual(self.pings, [])

    async def test_upgrade_rereads_pull_requests_that_already_conflict(self):
        self._restore_single_reviewer_schema(8)
        # The conflict alone does not change what the timeline request returns
        self.client.snapshot = replace(self.client.snapshot, mergeable=False)
        self.store.open()
        await self.store.initialize()
        await self.poll(6)
        self.assertTrue(await self.has_conflicts())

    async def test_discovery_shows_existing_conflicts(self):
        await self.store.begin_finishing(self.ticket_id, at(3), queue_remove_label=False)
        await self.store.delete_ticket(self.ticket_id)
        self.client.bump_pr(mergeable=False)
        await self.sync.poll_labeled_pull_requests_once()
        self.ticket_id = (await self.store.get_active_ticket_by_pr(1, 77, 99)).ticket_id
        self.assertTrue(await self.has_conflicts())

    def test_pulling_a_base_merge_into_another_one_is_not_new_work(self):
        gh, pushes = self.mods.github_app, self.mods.pushes

        def commit(sha, *parents):
            return gh.TimelineEvent(
                kind="committed", actor=None, occurred_at=NOW, event_id=sha, parent_shas=parents
            )

        history = [
            commit("sha1", "base0"),
            commit("web", "sha1", "base1"),
            commit("local", "sha1", "base2"),
            commit("pull", "local", "web"),
        ]
        self.assertIs(
            pushes.classify_push(history, head="pull", previous_head="web"),
            pushes.Push.BASE_MERGE,
        )
        history[2:3] = [commit("work", "sha1"), commit("local", "work", "base2")]
        self.assertIs(
            pushes.classify_push(history, head="pull", previous_head="web"),
            pushes.Push.COMMITS,
        )

    def test_commit_events_recognize_merges_and_listed_conflicts(self):
        def decode(parents, message):
            return self.mods.github_app._decode_timeline_event(
                {
                    "event": "committed", "sha": "abc", "message": message,
                    "committer": {"date": "2026-12-24T14:56:20Z"},
                    "parents": [{"sha": str(index)} for index in range(parents)],
                }
            )

        self.assertEqual(decode(1, "Fix").event_id, "abc")
        self.assertEqual(decode(1, "Fix").parent_shas, ("0",))
        merge = decode(2, "Merge branch 'master' into fix")
        self.assertEqual((merge.parent_shas, merge.lists_conflicts), (("0", "1"), False))
        self.assertTrue(decode(2, "Merge\n\n# Conflicts:\n#\tA.java").lists_conflicts)

    async def test_my_tickets_groups_by_who_acts_next(self):
        async def groups(user_id):
            return self.mods.my_tickets.group_my_tickets(
                await self.store.list_active_tickets(),
                user_id=user_id,
                profile=await self.store.get_profile(1, user_id),
                team_ids={50},
                excluded_ticket_ids=await self.store.excluded_ticket_ids(1, user_id),
            )

        await self.store.save_profile(
            guild_id=1, user_id=103, github_user_id=803, github_username="AuthorDev",
            automatic_pings=True, updated_at=NOW,
        )
        self.assertEqual(len((await groups(101)).waiting_for_you), 1)
        self.assertEqual(len((await groups(103)).waiting_for_others), 1)
        self.assertEqual(await groups(102), self.mods.my_tickets.MyTickets((), (), ()))

        self.add_event("reviewed", 5, "r1", review_state="changes_requested")
        await self.poll(5)
        self.assertEqual(len((await groups(101)).waiting_for_others), 1)
        self.assertEqual(len((await groups(103)).waiting_for_you), 1)

        await self.coordinator.unassign(
            self.ticket_id, self.mods.coordinator.TicketActor(101, True, False)
        )
        self.assertEqual(await groups(101), self.mods.my_tickets.MyTickets((), (), ()))
        self.assertEqual(len((await groups(102)).open_in_your_teams), 1)
        self.assertEqual(len((await groups(103)).waiting_for_others), 1)

    async def set_push_pings(self, enabled, user_id=101):
        github_user_id, login = {101: (801, "DevA"), 102: (802, "DevB")}[user_id]
        await self.store.save_profile(
            guild_id=1, user_id=user_id, github_user_id=github_user_id, github_username=login,
            automatic_pings=True, notify_author_pushes=enabled, updated_at=self.clock[0],
        )

    async def test_disabled_pings_are_replaced_by_a_message_with_the_reason(self):
        await self.set_push_pings(False)
        self.add_event("reviewed", 5, "r1", review_state="commented")
        await self.poll(5)
        self.assertEqual(len(self.unpinged), 1)
        self.assertIsNone(self.unpinged[0][0])
        self.assertIn("AuthorDev (unknown Discord user)", self.unpinged[0][1])

        self.client.push("sha2", at(6))
        await self.poll(6)
        self.client.push("sha3", at(7))
        self.add_event("review_requested", 7, "q1")
        await self.poll(7)
        self.assertEqual([target for target, _ in self.unpinged], [None, None, None])
        self.assertIn("New commits were pushed", self.unpinged[1][1])
        self.assertIn("Review requested again from DevA (pings disabled)", self.unpinged[2][1])
        self.assertNotIn("<@", "".join(content for _, content in self.unpinged))

    async def request(self, *users):
        gh = self.mods.github_app
        self.client.bump_pr(
            requested_reviewers=tuple(gh.GitHubUser(uid, login) for uid, login in users)
        )

    async def test_requests_that_ping_nobody_are_reported_once_and_retried(self):
        await self.request((900, "Stranger"), (802, "DevB"), (801, "DevA"), (803, "AuthorDev"))
        self.fail_pings = True
        self.assertFalse(await self.sync.poll_active_tickets_once())
        self.fail_pings = False
        await self.poll(3)
        await self.poll(4)
        self.assertEqual(
            self.unpinged,
            [(None, "Review requested from Stranger (unknown Discord user)")],
        )
        self.assertEqual(self.pings, [(102, "<@102> was directly requested for review")])

        await self.request((802, "DevB"))
        await self.poll(5)
        await self.request((802, "DevB"), (900, "Stranger"))
        await self.poll(6)
        self.assertEqual((len(self.pings), len(self.unpinged)), (1, 2))
        await self.request((900, "Stranger"))
        await self.poll(7)
        await self.request((802, "DevB"), (900, "Stranger"))
        await self.poll(8)
        self.assertEqual((len(self.pings), len(self.unpinged)), (2, 2))
        self.assertIn("Your review was requested again", self.pings[-1][1])

        await self.set_push_pings(False, user_id=102)
        await self.request()
        await self.poll(9)
        await self.request((802, "DevB"))
        await self.poll(10)
        self.assertEqual(len(self.pings), 2)
        self.assertIn("requested again from DevB (pings disabled)", self.unpinged[-1][1])

        await self.coordinator.unassign(
            self.ticket_id, self.mods.coordinator.TicketActor(101, True, False)
        )
        await self.sync.drain_outbox_once()
        await self.poll(11)
        ticket = await self.store.get_ticket(self.ticket_id)
        self.assertIsNone(ticket.github_direct_target_id)
        self.assertEqual((ticket.ping_count, ticket.automatic_ping_count), (2, 0))

    async def test_open_ticket_reports_only_reviewers_it_cannot_ping(self):
        await self.coordinator.unassign(
            self.ticket_id, self.mods.coordinator.TicketActor(101, True, False)
        )
        await self.sync.drain_outbox_once()
        await self.poll(3)
        await self.request((801, "DevA"), (802, "DevB"))
        await self.poll(4)
        self.assertEqual(
            self.unpinged, [(None, "Review requested from DevA (previously unassigned from this ticket)")]
        )
        ticket = await self.store.get_ticket(self.ticket_id)
        self.assertEqual(ticket.github_direct_target_id, 102)

    async def test_repeated_request_pings_a_reviewer_the_ticket_already_pinged(self):
        await self.coordinator.unassign(
            self.ticket_id, self.mods.coordinator.TicketActor(101, True, False)
        )
        await self.sync.drain_outbox_once()
        await self.poll(3)
        await self.request((802, "DevB"))
        await self.poll(4)
        self.clock[0] = at(5)
        await self.coordinator.process_due(self.ticket_id)
        ticket = await self.store.get_ticket(self.ticket_id)
        self.assertEqual(ticket.current_target_id, 102)
        await self.poll(6)
        self.assertEqual((self.pings, self.unpinged), ([], []))

        # The reviewer still has time to respond, then the response deadline passes
        for round_number, (minute, timed_out) in enumerate(((7, False), (6000, True)), start=1):
            if timed_out:
                self.clock[0] = at(minute)
                await self.coordinator.process_due(self.ticket_id)
                ticket = await self.store.get_ticket(self.ticket_id)
                self.assertIsNone(ticket.current_target_id)
            await self.request()
            await self.poll(minute + 1)
            await self.request((802, "DevB"))
            self.fail_pings = True
            await self.poll(minute + 2)
            self.fail_pings = False
            await self.poll(minute + 3)
            await self.poll(minute + 4)
            self.assertEqual([target for target, _ in self.pings], [102] * round_number)
            self.assertIn("Your review was requested again", self.pings[-1][1])
        self.assertEqual(self.unpinged, [])

        await self.set_push_pings(False, user_id=102)
        await self.request()
        await self.poll(6010)
        await self.request((802, "DevB"))
        await self.poll(6011)
        self.assertEqual(len(self.pings), 2)
        self.assertIn(
            "Review requested again from DevB (pings disabled)", self.unpinged[0][1]
        )

    async def test_unassigning_after_the_deadline_prevents_repeated_request_pings(self):
        actor = self.mods.coordinator.TicketActor(102, True, False)
        await self.coordinator.unassign(
            self.ticket_id, self.mods.coordinator.TicketActor(101, True, False)
        )
        await self.sync.drain_outbox_once()
        await self.poll(3)
        await self.request((802, "DevB"))
        await self.poll(4)
        self.clock[0] = at(5)
        await self.coordinator.process_due(self.ticket_id)
        self.clock[0] = at(6000)
        await self.coordinator.process_due(self.ticket_id)
        await self.request()
        await self.poll(6001)

        self.assertTrue((await self.coordinator.claim(self.ticket_id, actor)).success)
        await self.sync.drain_outbox_once()
        await self.poll(6002)
        self.assertTrue((await self.coordinator.unassign(self.ticket_id, actor)).success)
        await self.sync.drain_outbox_once()
        await self.poll(6003)
        (history,) = await self.store.candidate_history(self.ticket_id, (102,))
        self.assertEqual((history.unassigned, history.timed_out), (True, False))
        await self.request((802, "DevB"))
        await self.poll(6004)
        self.assertEqual(self.pings, [])
        self.assertEqual(
            self.unpinged,
            [(None, "Review requested from DevB (previously unassigned from this ticket)")],
        )

    async def test_decline_after_the_deadline_prevents_repeated_request_pings(self):
        await self.coordinator.unassign(
            self.ticket_id, self.mods.coordinator.TicketActor(101, True, False)
        )
        await self.sync.drain_outbox_once()
        await self.poll(3)
        await self.request((802, "DevB"))
        await self.poll(4)
        for minute in (5, 6000):
            self.clock[0] = at(minute)
            await self.coordinator.process_due(self.ticket_id)
        declined = await self.coordinator.decline(
            self.ticket_id, self.mods.coordinator.TicketActor(102, True, False)
        )
        self.assertTrue(declined.success)
        await self.request()
        await self.poll(6001)
        await self.request((802, "DevB"))
        await self.poll(6002)
        self.assertEqual(self.pings, [])
        self.assertEqual(
            self.unpinged, [(None, "Review requested from DevB (declined this ticket)")]
        )

    async def test_request_seen_during_a_discord_claim_pings_the_reviewer(self):
        actor = self.mods.coordinator.TicketActor(101, True, False)
        await self.coordinator.unassign(self.ticket_id, actor)
        await self.sync.drain_outbox_once()
        await self.poll(3)
        await self.request((802, "DevB"))
        read_timeline = self.client.list_issue_timeline

        async def claim_during_read(*args, **kwargs):
            self.client.list_issue_timeline = read_timeline
            result = await read_timeline(*args, **kwargs)
            self.assertTrue((await self.coordinator.claim(self.ticket_id, actor)).success)
            return result

        self.client.list_issue_timeline = claim_during_read
        await self.poll(4)
        await self.sync.drain_outbox_once()
        await self.poll(5)
        self.assertEqual(self.pings, [(102, "<@102> was directly requested for review")])

    async def test_routing_ping_sent_while_reporting_is_not_repeated(self):
        await self.coordinator.unassign(
            self.ticket_id, self.mods.coordinator.TicketActor(101, True, False)
        )
        await self.sync.drain_outbox_once()
        await self.poll(3)
        send = self.sync._send_activity_ping

        async def ping_after_routing(*args):
            self.clock[0] = at(5)
            await self.coordinator.process_due(self.ticket_id)
            await send(*args)

        self.sync._send_activity_ping = ping_after_routing
        await self.request((900, "Stranger"), (802, "DevB"))
        await self.poll(4)
        ticket = await self.store.get_ticket(self.ticket_id)
        self.assertEqual(ticket.current_target_id, 102)
        self.assertEqual((self.pings, len(self.unpinged)), ([], 1))

    async def test_no_ping_is_recorded_after_the_ticket_is_finished(self):
        send = self.sync._send_activity_ping

        async def finish_during_send(*args):
            await send(*args)
            await self.store.begin_finishing(self.ticket_id, self.clock[0])

        self.sync._send_activity_ping = finish_during_send
        await self.request((802, "DevB"), (900, "Stranger"))
        await self.poll(4)
        self.assertEqual((len(self.pings), self.unpinged), (1, []))
        self.assertEqual(await self.store.list_pings(self.ticket_id), ())

    async def test_claimed_ticket_does_not_ping_a_reviewer_who_declined(self):
        first, second = (
            self.mods.coordinator.TicketActor(uid, True, False) for uid in (101, 102)
        )
        await self.coordinator.unassign(self.ticket_id, first)
        await self.sync.drain_outbox_once()
        await self.poll(3)
        self.assertTrue((await self.coordinator.decline(self.ticket_id, second)).success)
        self.assertTrue((await self.coordinator.claim(self.ticket_id, first)).success)
        await self.sync.drain_outbox_once()
        await self.poll(4)
        await self.request((802, "DevB"))
        await self.poll(5)
        self.assertEqual(self.pings, [])
        self.assertEqual(
            self.unpinged, [(None, "Review requested from DevB (declined this ticket)")]
        )

    async def test_former_direct_target_and_ticket_opener_get_a_reason(self):
        modes, actions = self.mods.models.RoutingMode, self.mods.models.NextAction
        reasons = self.mods.models.SkippedPingReason
        ticket = replace(
            await self.store.get_ticket(self.ticket_id),
            state=self.mods.models.TicketState.OPEN,
            assigned=(),
            routing_mode=modes.DIRECT_AUTOMATIC,
            direct_target_id=102,
            next_action=actions.DIRECT_PING,
        )
        reviewer = self.mods.github_app.GitHubUser(802, "DevB")

        async def reason(ticket, user):
            message = await self.sync._review_request_message(
                ticket, user, synced_ticket=ticket, first_sync=False
            )
            return message and message[0].reason

        self.assertIsNone(await reason(ticket, reviewer))
        replaced = replace(ticket, routing_mode=modes.NONE, github_direct_target_id=103)
        self.assertIs(await reason(replaced, reviewer), reasons.TICKET_PINGS_DISABLED)
        claimed = replace(
            ticket, state=self.mods.models.TicketState.CLAIMED,
            assigned=(self.mods.models.AssignedReviewer(101, NOW, self.mods.models.ReviewProgress()),),
            next_action=None
        )
        message = await self.sync._review_request_message(
            claimed, reviewer, synced_ticket=claimed, first_sync=False
        )
        self.assertEqual(message[0], 102)
        opened = replace(ticket, author_id=102, direct_target_id=None, next_action=None)
        self.assertIs(await reason(opened, reviewer), reasons.OPENED_TICKET)

    async def test_report_is_retried_when_the_saved_etag_already_matches(self):
        await self.request((900, "Stranger"))
        state = await self.store.get_pr_sync_state(1, 77, 99)
        await self.store.save_pr_sync_state(
            replace(state, pr_etag=self.client.snapshot.etag), ticket_id=self.ticket_id
        )
        self.add_event("labeled", 3, "l1")
        self.fail_pings = True
        await self.poll(3)
        self.fail_pings = False
        await self.poll(4)
        await self.poll(5)
        self.assertEqual(len(self.unpinged), 1)

    async def test_reviews_of_bot_pull_requests_are_not_reported(self):
        target = self.mods.github_sync._review_ping_target
        ticket = await self.store.get_ticket(self.ticket_id)
        self.assertIsNone(
            target(replace(ticket, github_author_login="dependabot[bot]"), None, "approved")
        )


class SkippedRequestCreationTests(unittest.IsolatedAsyncioTestCase):
    async def test_requested_reviewer_is_pinged_once_when_the_pull_request_has_an_assignee(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            isolated_githubtickets_modules(Path(tmp)) as mods,
        ):
            gh = mods.github_app
            store, client, _, sync, _, _ = (
                await regressions.ReviewRegressionTests()._make_env(mods, Path(tmp), NOW)
            )
            try:
                pings = []

                async def ping(_thread_id, target, content):
                    pings.append((target, content))

                sync._send_activity_ping = ping
                client.bump_pr(
                    labels=("Discord Ticket",),
                    head_sha="sha1",
                    assignees=(gh.GitHubUser(801, "DevA"),),
                    requested_reviewers=(gh.GitHubUser(801, "DevA"), gh.GitHubUser(802, "DevB")),
                )
                await sync.poll_labeled_pull_requests_once()
                for _ in range(2):
                    await sync.poll_active_tickets_once()
                self.assertEqual(pings, [(102, "<@102> was directly requested for review")])
            finally:
                store.close()

    async def test_requests_made_before_the_ticket_are_reported(self):
        for discovered in (True, False):
            with (
                self.subTest(discovered=discovered),
                tempfile.TemporaryDirectory() as tmp,
                isolated_githubtickets_modules(Path(tmp)) as mods,
            ):
                gh = mods.github_app
                store, client, coordinator, sync, _, _ = (
                    await regressions.ReviewRegressionTests()._make_env(mods, Path(tmp), NOW)
                )
                try:
                    pings = []

                    async def ping(_thread_id, target, content, pings=pings):
                        pings.append((target, content))

                    sync._send_activity_ping = ping
                    client.bump_pr(
                        requested_reviewers=(gh.GitHubUser(900, "Stranger"),), head_sha="sha1"
                    )
                    client.timeline.append(
                        gh.TimelineEvent("review_requested", gh.GitHubUser(900, "Stranger"), NOW, "q0")
                    )
                    if discovered:
                        client.bump_pr(labels=("Discord Ticket",))
                        await sync.poll_labeled_pull_requests_once()
                    else:
                        result = await coordinator.create_ticket(
                            mods.coordinator.TicketRequest(
                                guild_id=1, pr_url=client.snapshot.url,
                                routing_mode=mods.models.RoutingMode.AUTOMATIC,
                                direct_target_id=None, team_ids=(50,),
                            ),
                            mods.coordinator.TicketActor(102, True, False),
                        )
                        self.assertTrue(result.success)
                    for _ in range(3):
                        await sync.poll_active_tickets_once()
                        await sync.drain_outbox_once()
                    self.assertEqual(
                        pings, [(None, "Review requested from Stranger (unknown Discord user)")]
                    )
                finally:
                    store.close()
