from __future__ import annotations

import asyncio
import importlib
import sqlite3
import sys
import types
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_NAME = "NHCogs"
PACKAGE_PATH = ROOT / PACKAGE_NAME
GITHUBTICKETS_PACKAGE_NAME = f"{PACKAGE_NAME}.githubtickets"
GITHUBTICKETS_PACKAGE_PATH = PACKAGE_PATH / "githubtickets"


def _load_modules():
    package = sys.modules.get(PACKAGE_NAME)
    if package is None:
        package = types.ModuleType(PACKAGE_NAME)
        package.__path__ = [str(PACKAGE_PATH)]
        sys.modules[PACKAGE_NAME] = package

    githubtickets_package = sys.modules.get(GITHUBTICKETS_PACKAGE_NAME)
    if githubtickets_package is None:
        githubtickets_package = types.ModuleType(GITHUBTICKETS_PACKAGE_NAME)
        githubtickets_package.__path__ = [str(GITHUBTICKETS_PACKAGE_PATH)]
        sys.modules[GITHUBTICKETS_PACKAGE_NAME] = githubtickets_package

    modules = {}
    for name in ("github_app", "models", "settings", "store", "projection", "coordinator"):
        try:
            modules[name] = importlib.import_module(f"{GITHUBTICKETS_PACKAGE_NAME}.{name}")
        except (ImportError, ModuleNotFoundError):
            modules[name] = None
    return modules


modules = _load_modules()
github_app_module = modules["github_app"]
models = modules["models"]
settings_module = modules["settings"]
store_module = modules["store"]
projection_module = modules["projection"]
coordinator_module = modules["coordinator"]


class FakeProjection:
    def __init__(self) -> None:
        self.calls: list[tuple[object, ...]] = []
        self.next_message_id = 300
        self.next_thread_id = 400
        self.ping_error: Exception | None = None
        self.not_found_operations: set[str] = set()
        self.errors: dict[str, Exception] = {}
        self.recovered_message_id: int | None = None
        self.recovered_thread_id: int | None = None
        self.recovered_ping_at: datetime | None = None
        self.send_started: asyncio.Event | None = None
        self.allow_send: asyncio.Event | None = None

    async def send_ticket(self, ticket, *, reviewer_github=None):
        self.calls.append(("send_ticket", ticket.ticket_id, reviewer_github))
        if self.send_started is not None:
            self.send_started.set()
        if self.allow_send is not None:
            await self.allow_send.wait()
        message_id = self.next_message_id
        self.next_message_id += 1
        return message_id

    async def find_ticket_message(self, ticket):
        self.calls.append(("find_ticket_message", ticket.public_token))
        return self.recovered_message_id

    async def find_ticket_thread(self, ticket):
        self.calls.append(("find_ticket_thread", ticket.message_id))
        if error := self.errors.get("find_ticket_thread"):
            raise error
        return self.recovered_thread_id

    async def find_ping(self, thread_id, target_user_id, automatic, reserved_at):
        self.calls.append(
            ("find_ping", thread_id, target_user_id, automatic, reserved_at)
        )
        if error := self.errors.get("find_ping"):
            raise error
        return self.recovered_ping_at

    async def create_thread(self, ticket, message_id):
        self.calls.append(("create_thread", ticket.ticket_id, message_id))
        if error := self.errors.get("create_thread"):
            raise error
        thread_id = self.next_thread_id
        self.next_thread_id += 1
        return thread_id

    async def edit_ticket(self, ticket, *, reviewer_github=None):
        self.calls.append(
            ("edit_ticket", ticket.ticket_id, ticket.state, reviewer_github)
        )
        if "edit_ticket" in self.not_found_operations:
            raise projection_module.ProjectionNotFound
        if error := self.errors.get("edit_ticket"):
            raise error

    async def ping_reviewer(self, thread_id, target_user_id, automatic):
        self.calls.append(("ping_reviewer", thread_id, target_user_id, automatic))
        if self.ping_error is not None:
            raise self.ping_error

    async def delete_message(self, channel_id, message_id):
        self.calls.append(("delete_message", channel_id, message_id))
        if "delete_message" in self.not_found_operations:
            raise projection_module.ProjectionNotFound
        if error := self.errors.get("delete_message"):
            raise error

    async def delete_thread(self, thread_id):
        self.calls.append(("delete_thread", thread_id))
        if "delete_thread" in self.not_found_operations:
            raise projection_module.ProjectionNotFound
        if error := self.errors.get("delete_thread"):
            raise error


class TicketCoordinatorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.assertIsNotNone(
            coordinator_module,
            "the command-oriented TicketCoordinator interface is missing",
        )
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "githubtickets.sqlite"
        self.store = store_module.GitHubTicketsStore(self.path)
        self.store.runtime_guild_id = 10
        self.addCleanup(self.store.close)
        await self.store.initialize()
        self.now = datetime(2026, 8, 26, 10, 0, tzinfo=timezone.utc)
        self.team_spec = github_app_module.GitHubTeam(
            1, "rendering-review", "Rendering Review", 0
        )
        await self.store.sync_teams(
            10,
            [
                (
                    self.team_spec,
                    [
                        github_app_module.GitHubUser(5001, "reviewer"),
                        github_app_module.GitHubUser(5002, "replacement"),
                        github_app_module.GitHubUser(5003, "reviewer-login"),
                        github_app_module.GitHubUser(5004, "direct-reviewer"),
                    ],
                )
            ],
            self.now,
        )
        self.team = (await self.store.list_teams(10))[0]
        self._pr_seq = 0
        self.projection = FakeProjection()
        self.settings = settings_module.GuildSettings.from_mapping(
            {
                "ticket_channel_id": 20,
                "participant_role_ids": [99],
                "protection_seconds": 10,
                "volunteer_seconds": 120,
                "max_pings": 3,
            }
        )

        async def get_settings(_guild_id):
            return self.settings

        self.get_settings = get_settings

        self.candidates = ()

        async def get_candidates(_ticket):
            return self.candidates

        self.get_candidates = get_candidates

        self.wake_count = 0

        def wake_deadlines():
            self.wake_count += 1

        self.wake_deadlines = wake_deadlines

        async def fake_get_pull_request(owner, repo, number, *, etag=None):
            del etag
            return github_app_module.ConditionalResult(
                True,
                github_app_module.PullRequestSnapshot(
                    repository_id=77,
                    pr_number=number,
                    github_pr_id=10_000 + number,
                    repository_full_name=f"{owner}/{repo}",
                    title="Improve rendering",
                    url=f"https://github.com/{owner}/{repo}/pull/{number}",
                    state="open",
                    draft=False,
                    merged=False,
                    author=github_app_module.GitHubUser(9001, "pr-author"),
                    updated_at=self.now,
                    labels=(),
                    assignees=(),
                    requested_teams=(),
                ),
                None,
            )

        self.github_client = mock.Mock(
            organization="GTNewHorizons",
            get_pull_request=mock.AsyncMock(side_effect=fake_get_pull_request),
        )
        self.support = mock.Mock(report_operational_error=mock.AsyncMock())
        self.coordinator = coordinator_module.TicketCoordinator(
            self.store,
            self.projection,
            support=self.support,
            get_settings=self.get_settings,
            get_candidates=self.get_candidates,
            wake_deadlines=self.wake_deadlines,
            get_github_client=lambda: self.github_client,
            clock=lambda: self.now,
        )

    def actor(self, user_id=100, *, participant=True, staff=False):
        return coordinator_module.TicketActor(
            user_id=user_id,
            is_participant=participant,
            can_manage_messages=staff,
        )

    async def test_projection_failure_reports_once_and_keeps_retry(self):
        support = self.support
        ticket = await self.create_active()
        failure = RuntimeError("Discord publication failed")
        self.projection.errors["edit_ticket"] = failure

        result = await self.coordinator.sync_projection(ticket.ticket_id)

        self.assertFalse(result.success)
        support.report_operational_error.assert_awaited_once()
        report = support.report_operational_error.await_args.kwargs
        self.assertEqual(report["guild_id"], ticket.guild_id)
        self.assertEqual(report["source"], "GitHubTickets")
        self.assertIs(report["error"], failure)
        current = await self.store.get_ticket(ticket.ticket_id)
        self.assertIsNotNone(current)
        self.assertIsNotNone(await self.store.nearest_deadline())

    async def test_overdue_ping_waits_for_deferred_ticket_edit(self):
        ticket = await self.create_active()
        self.now = ticket.next_action_at
        self.candidates = (self.candidate(),)
        self.projection.calls.clear()
        self.projection.errors["edit_ticket"] = RuntimeError("controlled edit failure")
        await self.store.defer_projection_sync(ticket.ticket_id, ticket.transition_version, self.now)

        self.assertEqual(await self.store.due_ticket_ids(self.now), (ticket.ticket_id,))
        self.assertFalse((await self.coordinator.process_due(ticket.ticket_id)).success)
        retry_at = self.now + timedelta(seconds=coordinator_module.PROJECTION_RETRY_SECONDS)
        self.assertEqual(await self.store.nearest_deadline(), retry_at)
        self.assertEqual(await self.store.due_ticket_ids(self.now), ())
        # A callback already queued before the failure must respect the new deadline
        await self.coordinator.process_due(ticket.ticket_id)
        self.assertEqual([call[0] for call in self.projection.calls], ["edit_ticket"])

        self.now = retry_at
        self.projection.errors.clear()
        self.assertEqual(await self.store.due_ticket_ids(self.now), (ticket.ticket_id,))
        self.assertTrue((await self.coordinator.process_due(ticket.ticket_id)).success)
        self.assertEqual(await self.store.nearest_deadline(), ticket.next_action_at)
        self.assertEqual(await self.store.due_ticket_ids(self.now), (ticket.ticket_id,))
        self.assertTrue((await self.coordinator.process_due(ticket.ticket_id)).success)
        self.assertEqual(len(await self.store.list_pings(ticket.ticket_id)), 1)

    def request(self, routing_mode=None, direct_target_id=None):
        self._pr_seq += 1
        return coordinator_module.TicketRequest(
            guild_id=10,
            pr_url=f"https://github.com/GTNewHorizons/Test/pull/{self._pr_seq}",
            routing_mode=routing_mode or models.RoutingMode.AUTOMATIC,
            direct_target_id=direct_target_id,
            team_ids=(self.team.team_id,),
        )

    async def create_active(self, *, routing_mode=None, direct_target_id=None):
        result = await self.coordinator.create_ticket(
            self.request(routing_mode, direct_target_id),
            self.actor(),
        )
        self.assertTrue(result.success)
        return (await self.store.list_active_tickets())[-1]

    def candidate(self, user_id=500, *, presence=None):
        routing_module = importlib.import_module(
            f"{GITHUBTICKETS_PACKAGE_NAME}.routing"
        )
        return routing_module.CandidateFacts(
            user_id=user_id,
            is_cached_member=True,
            has_participant_role=True,
            can_manage_messages=False,
            matches_profile=True,
            was_pinged=False,
            timed_out=False,
            declined=False,
            unassigned=False,
            presence_tier=presence or models.PresenceTier.ONLINE,
            active_assignment_count=0,
            last_ping_at=None,
        )

    async def test_create_enforces_participant_permission_and_publishes_once(self):
        rejected = await self.coordinator.create_ticket(
            self.request(), self.actor(participant=False)
        )

        self.assertFalse(rejected.success)
        self.assertEqual(rejected.response, "You cannot use this action")
        self.assertEqual(self.projection.calls, [])
        self.assertEqual(await self.store.list_active_tickets(), ())
        self.github_client.get_pull_request.assert_not_awaited()

        accepted = await self.coordinator.create_ticket(self.request(), self.actor(staff=True))

        self.assertTrue(accepted.success)
        self.assertIsNone(accepted.response)
        tickets = await self.store.list_active_tickets()
        self.assertEqual(len(tickets), 1)
        self.assertEqual(tickets[0].message_id, 300)
        self.assertEqual(tickets[0].thread_id, 400)
        self.assertEqual(tickets[0].next_action, models.NextAction.AUTOMATIC_PING)
        self.assertEqual(
            self.projection.calls,
            [("send_ticket", 1, None), ("create_thread", 1, 300)],
        )
        self.assertEqual(self.wake_count, 1)

    async def test_creation_does_not_spend_quota_for_unconfigured_channel(self):
        self.settings = settings_module.GuildSettings.from_mapping({})
        result = await self.coordinator.create_ticket(self.request(), self.actor())
        self.assertEqual(result.response, coordinator_module.MISSING_TICKET_CHANNEL)
        self.github_client.get_pull_request.assert_not_called()

    async def test_rebuild_cancellation_settles_publication_and_wakes_cleanup(self):
        ticket = await self.create_active(routing_mode=models.RoutingMode.NONE)
        self.projection.from_previous_bot = mock.AsyncMock(return_value=True)
        self.projection.send_started = asyncio.Event()
        self.projection.allow_send = asyncio.Event()
        task = asyncio.create_task(self.coordinator.rebuild(ticket))
        await self.projection.send_started.wait()
        task.cancel()
        self.projection.allow_send.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.wake_count, 1)
        cleanup, = await self.store.list_projection_cleanup_tickets()
        self.assertEqual((cleanup.message_id, cleanup.thread_id), (300, 400))
        current, = await self.store.list_active_tickets()
        self.assertEqual((current.message_id, current.thread_id), (301, 401))

    async def test_rebuild_keeps_assignment_and_swaps_ids_before_deletion(self):
        ticket = await self.create_active()
        await self.coordinator.claim(ticket.ticket_id, self.actor(200))
        await self.coordinator.claim(ticket.ticket_id, self.actor(201))
        claimed = await self.store.get_ticket(ticket.ticket_id)
        self.now += timedelta(minutes=5)
        self.projection.from_previous_bot = mock.AsyncMock(return_value=True)
        self.projection.calls.clear()
        self.assertEqual(await self.coordinator.rebuild(claimed), "rebuilt")
        current = await self.store.get_ticket(ticket.ticket_id)
        self.assertNotEqual(current.public_token, claimed.public_token)
        self.assertEqual(
            current, replace(claimed, message_id=301, thread_id=401, public_token=current.public_token,
                             transition_version=claimed.transition_version + 1),
        )
        self.assertEqual(self.projection.calls, [
            ("send_ticket", ticket.ticket_id, None), ("create_thread", ticket.ticket_id, 301),
            ("delete_thread", 400), ("delete_message", 20, 300),
        ])
        await self.coordinator.handle_message_deleted(10, 300)
        await self.coordinator.handle_thread_deleted(10, 400)
        self.assertEqual(await self.coordinator.rebuild(claimed), "skipped")
        self.assertEqual(await self.store.list_active_tickets(), (current,))

    async def test_rebuild_skips_current_bot_and_retains_original_on_publish_failure(self):
        ticket = await self.create_active()
        self.projection.from_previous_bot = mock.AsyncMock(return_value=False)
        self.projection.calls.clear()
        self.assertEqual(await self.coordinator.rebuild(ticket), "skipped")
        self.assertEqual(self.projection.calls, [])
        self.projection.from_previous_bot.return_value = True
        self.projection.errors["create_thread"] = RuntimeError("thread unavailable")
        self.assertEqual(await self.coordinator.rebuild(ticket), "failed")
        self.assertEqual(self.projection.calls[-1], ("delete_message", 20, 301))
        self.assertEqual(await self.store.list_active_tickets(), (ticket,))

    async def test_rebuild_retries_only_old_projection_after_cleanup_failure(self):
        ticket = await self.create_active()
        self.projection.from_previous_bot = mock.AsyncMock(return_value=True)
        self.projection.errors["delete_thread"] = RuntimeError("temporary failure")
        self.assertEqual(await self.coordinator.rebuild(ticket), "pending")
        cleanup, = await self.store.list_projection_cleanup_tickets()
        self.assertEqual((cleanup.message_id, cleanup.thread_id, cleanup.pr_url), (300, 400, ""))
        self.projection.errors.clear()
        await self.coordinator.process_due(cleanup.ticket_id)
        self.assertEqual(await self.store.list_projection_cleanup_tickets(), ())
        current, = await self.store.list_active_tickets()
        self.assertEqual((current.message_id, current.thread_id), (301, 401))
        self.assertEqual(current.next_action_at, ticket.next_action_at)

    async def test_rebuild_rolls_back_if_old_projection_cannot_be_queued(self):
        ticket = await self.create_active()
        with self.assertRaises(sqlite3.IntegrityError) as caught:
            await self.store.replace_projection(ticket, ticket.public_token, 301, 401, self.now)
        self.assertIn("UNIQUE", str(caught.exception))
        self.assertEqual(await self.store.list_active_tickets(), (ticket,))

    async def test_create_rejects_direct_self_review_without_writing_ticket(self):
        result = await self.coordinator.create_ticket(
            self.request(models.RoutingMode.DIRECT_WAIT, direct_target_id=100),
            self.actor(user_id=100),
        )

        self.assertFalse(result.success)
        self.assertEqual(result.response, "You cannot select yourself as the reviewer")
        self.assertIsNone(await self.store.get_ticket(1))
        self.assertEqual(self.projection.calls, [])

    async def test_create_ignores_direct_target_for_non_direct_routing(self):
        result = await self.coordinator.create_ticket(
            self.request(models.RoutingMode.AUTOMATIC, direct_target_id=100),
            self.actor(user_id=100),
        )

        self.assertTrue(result.success)
        ticket = await self.store.get_ticket(1)
        self.assertIsNotNone(ticket)
        self.assertIsNone(ticket.direct_target_id)

    async def test_creation_retains_known_message_when_cleanup_cannot_settle(self):
        self.projection.errors["create_thread"] = RuntimeError("controlled thread failure")
        self.projection.errors["delete_message"] = RuntimeError("controlled cleanup failure")

        result = await self.coordinator.create_ticket(self.request(), self.actor())

        self.assertFalse(result.success)
        self.assertEqual(result.response, "Could not create the ticket")
        creating = await self.store.get_ticket(1)
        self.assertEqual(creating.state, models.TicketState.CREATING)
        self.assertEqual(creating.message_id, 300)
        self.assertIsNone(creating.thread_id)
        retry_at = await self.store.nearest_deadline()
        self.assertGreaterEqual(
            retry_at,
            self.now + timedelta(seconds=coordinator_module.PROJECTION_RETRY_SECONDS),
        )
        self.assertGreater(self.wake_count, 0)

    async def test_invalid_pr_link_is_rejected_before_contacting_github(self):
        request = replace(self.request(), pr_url="https://github.com/OtherOrg/Test/pull/1")

        result = await self.coordinator.create_ticket(request, self.actor())

        self.assertFalse(result.success)
        self.assertIn("GTNewHorizons", result.response)
        self.github_client.get_pull_request.assert_not_called()
        self.assertEqual(await self.store.list_active_tickets(), ())
        self.assertEqual(self.projection.calls, [])

    async def test_claim_permissions_and_concurrent_claims(self):
        await self.store.save_profile(
            guild_id=10,
            user_id=200,
            github_user_id=5003,
            github_username="reviewer-login",
            automatic_pings=True,
            updated_at=self.now,
        )
        ticket = await self.create_active(
            routing_mode=models.RoutingMode.DIRECT_WAIT,
            direct_target_id=200,
        )
        self.projection.calls.clear()

        rejected = await self.coordinator.claim(
            ticket.ticket_id,
            self.actor(201, participant=False),
        )
        self.assertEqual(rejected.response, "You cannot use this action")

        first, second = await asyncio.gather(
            self.coordinator.claim(
                ticket.ticket_id,
                self.actor(200, participant=False),
            ),
            self.coordinator.claim(ticket.ticket_id, self.actor(202)),
        )

        self.assertTrue(first.success)
        self.assertTrue(second.success)
        self.assertTrue((await self.coordinator.claim(ticket.ticket_id, self.actor(202))).success)
        claimed = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual([r.user_id for r in claimed.assigned], [200, 202])
        self.assertEqual(claimed.reviewer(200).github_username, "reviewer-login")
        self.assertEqual(
            self.projection.calls,
            [("edit_ticket", ticket.ticket_id, models.TicketState.CLAIMED, None)] * 2,
        )

    async def test_non_target_decline_is_silent_sql_only_and_idempotent(self):
        ticket = await self.create_active()
        self.projection.calls.clear()

        first = await self.coordinator.decline(ticket.ticket_id, self.actor(300))
        repeated = await self.coordinator.decline(ticket.ticket_id, self.actor(300))

        self.assertTrue(first.success)
        self.assertTrue(repeated.success)
        self.assertEqual(self.projection.calls, [])
        exclusions = await self.store.list_exclusions(ticket.ticket_id)
        self.assertEqual(
            [(item.user_id, item.reason) for item in exclusions],
            [(300, models.ExclusionReason.DECLINED)],
        )

    async def test_moderator_selection_rechecks_membership_and_permission(self):
        ticket = await self.create_active()
        for uid in (200, 201):
            await self.coordinator.claim(ticket.ticket_id, self.actor(uid))
        staff = self.actor(300, staff=True)
        unassign = self.coordinator.unassign
        choices = await unassign(ticket.ticket_id, staff)
        self.assertEqual([r.user_id for r in choices.unassign_choices], [200, 201])
        self.assertFalse((await unassign(ticket.ticket_id, self.actor(300), selected_id=201)).success)
        self.assertTrue((await unassign(ticket.ticket_id, staff, selected_id=201)).success)
        self.assertFalse((await unassign(ticket.ticket_id, staff, selected_id=201)).success)
        current = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual([r.user_id for r in current.assigned], [200])
        self.assertIsNone(current.next_action)
        self.assertTrue((await unassign(ticket.ticket_id, staff)).success)
        self.assertIs((await self.store.get_ticket(ticket.ticket_id)).state, models.TicketState.OPEN)

    async def test_assignee_keeps_unassign_permission_after_role_loss(self):
        ticket = await self.create_active()
        await self.coordinator.claim(ticket.ticket_id, self.actor(200))
        self.projection.calls.clear()

        result = await self.coordinator.unassign(
            ticket.ticket_id,
            self.actor(200, participant=False),
        )

        self.assertTrue(result.success)
        reopened = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual(reopened.state, models.TicketState.OPEN)
        self.assertFalse(reopened.assigned)
        self.assertEqual(reopened.next_action, models.NextAction.AUTOMATIC_PING)
        self.assertEqual(reopened.next_action_at, self.now.replace(second=10))
        self.assertEqual(
            self.projection.calls,
            [("edit_ticket", ticket.ticket_id, models.TicketState.OPEN, None)],
        )

    async def test_claim_projection_recovers_durably_after_transient_edit_failure(self):
        ticket = await self.create_active(routing_mode=models.RoutingMode.NONE)
        self.projection.calls.clear()
        self.projection.errors["edit_ticket"] = RuntimeError("controlled edit failure")

        failed = await self.coordinator.claim(ticket.ticket_id, self.actor(200))

        self.assertFalse(failed.success)
        claimed = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual(claimed.state, models.TicketState.CLAIMED)
        retry_at = await self.store.nearest_deadline()
        self.assertGreater(retry_at, self.now)

        reopened = store_module.GitHubTicketsStore(self.path)
        reopened.runtime_guild_id = 10
        await reopened.initialize()
        self.assertIn(ticket.ticket_id, await reopened.due_ticket_ids(retry_at))
        self.now = retry_at
        self.projection.errors.pop("edit_ticket")
        restarted = coordinator_module.TicketCoordinator(
            reopened,
            self.projection,
            support=mock.Mock(report_operational_error=mock.AsyncMock()),
            get_settings=self.get_settings,
            get_candidates=self.get_candidates,
            wake_deadlines=self.wake_deadlines,
            clock=lambda: self.now,
        )

        recovered = await restarted.process_due(ticket.ticket_id)

        self.assertTrue(recovered.success)
        self.assertNotIn(ticket.ticket_id, await reopened.due_ticket_ids(self.now))
        self.assertEqual(
            self.projection.calls,
            [
                ("edit_ticket", ticket.ticket_id, models.TicketState.CLAIMED, None),
                ("edit_ticket", ticket.ticket_id, models.TicketState.CLAIMED, None),
            ],
        )

    async def test_unassign_projection_recovers_durably_after_transient_edit_failure(self):
        ticket = await self.create_active(routing_mode=models.RoutingMode.NONE)
        await self.coordinator.claim(ticket.ticket_id, self.actor(200))
        self.projection.calls.clear()
        self.projection.errors["edit_ticket"] = RuntimeError("controlled edit failure")

        failed = await self.coordinator.unassign(ticket.ticket_id, self.actor(200))

        self.assertFalse(failed.success)
        reopened_ticket = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual(reopened_ticket.state, models.TicketState.OPEN)
        retry_at = await self.store.nearest_deadline()
        self.assertGreater(retry_at, self.now)

        reopened = store_module.GitHubTicketsStore(self.path)
        reopened.runtime_guild_id = 10
        await reopened.initialize()
        self.assertIn(ticket.ticket_id, await reopened.due_ticket_ids(retry_at))
        self.now = retry_at
        self.projection.errors.pop("edit_ticket")
        restarted = coordinator_module.TicketCoordinator(
            reopened,
            self.projection,
            support=mock.Mock(report_operational_error=mock.AsyncMock()),
            get_settings=self.get_settings,
            get_candidates=self.get_candidates,
            wake_deadlines=self.wake_deadlines,
            clock=lambda: self.now,
        )

        recovered = await restarted.process_due(ticket.ticket_id)

        self.assertTrue(recovered.success)
        self.assertNotIn(ticket.ticket_id, await reopened.due_ticket_ids(self.now))
        self.assertEqual(
            self.projection.calls,
            [
                ("edit_ticket", ticket.ticket_id, models.TicketState.OPEN, None),
                ("edit_ticket", ticket.ticket_id, models.TicketState.OPEN, None),
            ],
        )

    async def test_mark_finished_authority_deletes_thread_message_and_state(self):
        ticket = await self.create_active(routing_mode=models.RoutingMode.NONE)
        self.projection.calls.clear()

        rejected = await self.coordinator.mark_finished(
            ticket.ticket_id,
            self.actor(999, participant=True),
        )
        accepted = await self.coordinator.mark_finished(
            ticket.ticket_id,
            self.actor(ticket.author_id, participant=False),
        )

        self.assertEqual(rejected.response, "You cannot use this action")
        self.assertTrue(accepted.success)
        self.assertIsNone(await self.store.get_ticket(ticket.ticket_id))
        self.assertEqual(
            self.projection.calls,
            [
                ("delete_thread", ticket.thread_id),
                ("delete_message", ticket.channel_id, ticket.message_id),
            ],
        )

    async def test_direct_due_ping_timeout_then_wait_uses_acknowledged_budget(self):
        await self.store.save_profile(
            guild_id=10,
            user_id=200,
            github_user_id=5004,
            github_username="direct-reviewer",
            automatic_pings=True,
            updated_at=self.now,
        )
        ticket = await self.create_active(
            routing_mode=models.RoutingMode.DIRECT_WAIT,
            direct_target_id=200,
        )
        self.projection.calls.clear()
        self.now += timedelta(seconds=self.settings.protection_seconds)

        pinged = await self.coordinator.process_due(ticket.ticket_id)

        self.assertTrue(pinged.success)
        waiting = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual(waiting.current_target_id, 200)
        self.assertEqual(waiting.ping_count, 1)
        self.assertEqual(waiting.next_action, models.NextAction.TARGET_TIMEOUT)
        self.assertEqual(
            self.projection.calls,
            [
                ("ping_reviewer", ticket.thread_id, 200, False),
                (
                    "edit_ticket",
                    ticket.ticket_id,
                    models.TicketState.OPEN,
                    None,
                ),
            ],
        )

        self.projection.calls.clear()
        self.now = waiting.next_action_at
        timed_out = await self.coordinator.process_due(ticket.ticket_id)

        self.assertTrue(timed_out.success)
        passive = await self.store.get_ticket(ticket.ticket_id)
        self.assertIsNone(passive.current_target_id)
        self.assertIsNone(passive.next_action)
        self.assertEqual(
            [(item.user_id, item.reason) for item in await self.store.list_exclusions(ticket.ticket_id)],
            [(200, models.ExclusionReason.TIMED_OUT)],
        )
        self.assertEqual(
            self.projection.calls,
            [("edit_ticket", ticket.ticket_id, models.TicketState.OPEN, None)],
        )

        claimed = await self.coordinator.claim(
            ticket.ticket_id,
            self.actor(200, participant=False),
        )
        self.assertTrue(claimed.success)

    async def test_automatic_due_uses_presence_deadline_and_failed_send_costs_no_ping(self):
        ticket = await self.create_active()
        self.candidates = (
            self.candidate(500, presence=models.PresenceTier.IDLE),
        )
        self.now = ticket.next_action_at
        self.projection.calls.clear()
        self.projection.ping_error = RuntimeError("controlled send failure")

        failed = await self.coordinator.process_due(ticket.ticket_id)

        self.assertFalse(failed.success)
        reserved = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual(reserved.ping_count, 0)
        self.assertEqual(await self.store.list_pings(ticket.ticket_id), ())

        self.projection.ping_error = None
        self.now = reserved.next_action_at
        expected_response_deadline = self.now + timedelta(
            seconds=self.settings.idle_response_seconds
        )
        accepted = await self.coordinator.process_due(ticket.ticket_id)

        self.assertTrue(accepted.success)
        waiting = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual(waiting.ping_count, 1)
        self.assertEqual(waiting.current_target_id, 500)
        self.assertEqual(
            waiting.next_action_at,
            expected_response_deadline,
        )

    async def test_lost_ping_response_is_reconciled_without_resending(self):
        ticket = await self.create_active()
        self.candidates = (self.candidate(500),)
        self.now = ticket.next_action_at
        sent_at = self.now
        self.projection.ping_error = asyncio.TimeoutError()
        self.assertFalse((await self.coordinator.process_due(ticket.ticket_id)).success)
        self.assertEqual(await self.store.list_pings(ticket.ticket_id), ())

        self.projection.ping_error = None
        self.projection.recovered_ping_at = sent_at
        self.now = await self.store.nearest_deadline()
        self.assertGreater(self.now, sent_at)
        self.assertTrue((await self.coordinator.process_due(ticket.ticket_id)).success)
        self.assertEqual(
            [call for call in self.projection.calls if call[0] in ("ping_reviewer", "find_ping")],
            [
                ("ping_reviewer", ticket.thread_id, 500, True),
                ("find_ping", ticket.thread_id, 500, True, sent_at),
            ],
        )
        ping, = await self.store.list_pings(ticket.ticket_id)
        self.assertEqual((ping.target_user_id, ping.sent_at), (500, sent_at))

    async def test_successful_ping_is_not_repeated_after_acknowledgement_failure(self):
        ticket = await self.create_active()
        self.candidates = (self.candidate(500),)
        self.now = ticket.next_action_at
        await self.store.reserve_ping(
            ticket.ticket_id, target_user_id=500,
            presence_tier=models.PresenceTier.ONLINE, automatic=True,
            reserved_at=self.now - timedelta(hours=2),
            response_deadline=self.now - timedelta(hours=1), maximum_pings=3,
        )
        self.projection.calls.clear()
        acknowledge_ping = self.store.acknowledge_ping
        attempts = 0

        async def fail_once(ticket_id, sent_at):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError("controlled settlement failure")
            return await acknowledge_ping(ticket_id, sent_at)

        self.store.acknowledge_ping = fail_once

        with self.assertRaisesRegex(RuntimeError, "controlled settlement failure"):
            await self.coordinator.process_due(ticket.ticket_id)
        self.candidates = ()
        recovered = await self.coordinator.process_due(ticket.ticket_id)

        self.assertTrue(recovered.success)
        self.assertEqual(attempts, 2)
        self.assertEqual(
            [call for call in self.projection.calls if call[0] == "ping_reviewer"],
            [("ping_reviewer", ticket.thread_id, 500, True)],
        )

    async def ping_with_failed_acknowledgement(self):
        ticket = await self.create_active()
        self.candidates = (self.candidate(500),)
        self.now = ticket.next_action_at
        with mock.patch.object(
            self.store, "acknowledge_ping",
            side_effect=RuntimeError("controlled settlement failure"),
        ):
            with self.assertRaisesRegex(RuntimeError, "controlled settlement failure"):
                await self.coordinator.process_due(ticket.ticket_id)
        self.assertIn(ticket.ticket_id, self.coordinator._sent_ping_settlements)
        self.assertIn(ticket.ticket_id, self.coordinator._locally_reserved_pings)
        return await self.store.get_ticket(ticket.ticket_id)

    async def test_channel_deletion_replaces_queued_github_work_with_label_removal(self):
        ticket = await self.ping_with_failed_acknowledgement()
        key = (ticket.guild_id, ticket.repository_id, ticket.pr_number)
        self.assertEqual(key, (10, 77, 1))
        self.assertIsNotNone(await self.store.get_pr_sync_state(*key))
        operations = models.GitHubOutboxOperation
        self.assertEqual(
            {item.operation for item in await self.store.list_due_outbox(self.now)},
            {operations.ADD_LABEL, operations.REQUEST_TEAMS},
        )
        self.coordinator._wake_outbox = mock.Mock()
        await self.coordinator.handle_channel_deleted(ticket.guild_id, ticket.channel_id)
        await self.coordinator.handle_channel_deleted(ticket.guild_id, ticket.channel_id)

        self.coordinator._wake_outbox.assert_called_once_with()
        self.assertNotIn(ticket.ticket_id, self.coordinator._sent_ping_settlements)
        self.assertIsNone(await self.store.get_ticket(ticket.ticket_id))
        self.assertIsNone(await self.store.get_pr_sync_state(*key))
        removal, = await self.store.list_due_outbox(self.now)
        self.assertEqual(removal.operation, operations.REMOVE_LABEL)
        self.assertEqual((removal.guild_id, removal.repository_id, removal.pr_number), key)

    async def test_cancelled_channel_cleanup_still_wakes_label_removal_after_commit(self):
        ticket = await self.ping_with_failed_acknowledgement()
        self.coordinator._wake_outbox = mock.Mock()
        started = asyncio.Event()
        release = asyncio.Event()
        delete = self.store.delete_tickets_for_channel

        async def delayed_delete(*args):
            started.set()
            await release.wait()
            return await delete(*args)

        with mock.patch.object(self.store, "delete_tickets_for_channel", side_effect=delayed_delete):
            cleanup = asyncio.create_task(
                self.coordinator.handle_channel_deleted(ticket.guild_id, ticket.channel_id)
            )
            await started.wait()
            cleanup.cancel()
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await cleanup
        self.coordinator._wake_outbox.assert_called_once_with()
        self.assertNotIn(ticket.ticket_id, self.coordinator._sent_ping_settlements)
        self.assertIsNone(await self.store.get_ticket(ticket.ticket_id))

    async def test_channel_deletion_rolls_back_github_cleanup_on_failure(self):
        ticket = await self.create_active()
        key = (ticket.guild_id, ticket.repository_id, ticket.pr_number)
        before = await self.store.list_due_outbox(self.now)
        state = await self.store.get_pr_sync_state(*key)
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute(
                """CREATE TRIGGER reject_ticket_delete BEFORE DELETE ON tickets
                   BEGIN SELECT RAISE(ABORT, 'controlled deletion failure'); END"""
            )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "controlled deletion failure"):
            await self.coordinator.handle_channel_deleted(ticket.guild_id, ticket.channel_id)
        self.assertEqual(await self.store.get_ticket(ticket.ticket_id), ticket)
        self.assertEqual(await self.store.get_pr_sync_state(*key), state)
        self.assertEqual(await self.store.list_due_outbox(self.now), before)

    async def test_sync_write_cannot_overwrite_replacement_ticket_for_same_pr(self):
        request = self.request()
        self.assertTrue((await self.coordinator.create_ticket(request, self.actor())).success)
        original, = await self.store.list_active_tickets()
        key = (original.guild_id, original.repository_id, original.pr_number)
        stale = await self.store.get_pr_sync_state(*key)
        await self.coordinator.handle_thread_deleted(original.guild_id, original.thread_id)
        self.now += timedelta(minutes=1)
        self.assertTrue((await self.coordinator.create_ticket(request, self.actor())).success)
        current = await self.store.get_pr_sync_state(*key)
        self.assertEqual(current.updated_at, self.now)
        await self.store.save_pr_sync_state(stale, ticket_id=original.ticket_id)
        self.assertEqual(await self.store.get_pr_sync_state(*key), current)

    async def test_closing_ticket_clears_cached_ping_even_if_discord_cleanup_fails(self):
        for cleanup_fails in (False, True):
            with self.subTest(cleanup_fails=cleanup_fails):
                unrelated = await self.ping_with_failed_acknowledgement()
                unrelated_settlement = self.coordinator._sent_ping_settlements[unrelated.ticket_id]
                ticket = await self.ping_with_failed_acknowledgement()
                if cleanup_fails:
                    self.projection.errors["delete_thread"] = RuntimeError("controlled cleanup")
                result = await self.coordinator.mark_finished(
                    ticket.ticket_id, self.actor(ticket.author_id),
                )
                self.assertEqual(result.success, not cleanup_fails)
                self.assertNotIn(ticket.ticket_id, self.coordinator._sent_ping_settlements)
                self.assertNotIn(ticket.ticket_id, self.coordinator._locally_reserved_pings)
                self.assertEqual(
                    self.coordinator._sent_ping_settlements[unrelated.ticket_id],
                    unrelated_settlement,
                )
                self.assertIn(unrelated.ticket_id, self.coordinator._locally_reserved_pings)
                if cleanup_fails:
                    remaining = await self.store.get_ticket(ticket.ticket_id)
                    self.assertEqual(remaining.state, models.TicketState.FINISHING)
                    self.assertIsNone(remaining.author_id)
                    self.assertIsNone(remaining.pending_target_id)
                    self.assertEqual(await self.store.list_pings(ticket.ticket_id), ())
                else:
                    self.assertIsNone(await self.store.get_ticket(ticket.ticket_id))
                    self.assertEqual(result.finished_ticket, ticket)
                self.projection.errors.clear()

    async def test_terminal_deletion_and_authored_cleanup_clear_cached_ping(self):
        for path in ("message", "thread", "recovery", "authored", "privacy"):
            with self.subTest(path=path):
                ticket = await self.ping_with_failed_acknowledgement()
                self.projection.errors["delete_thread"] = RuntimeError("controlled cleanup")
                self.projection.errors["delete_message"] = RuntimeError("controlled cleanup")
                if path == "message":
                    with self.assertRaisesRegex(RuntimeError, "controlled cleanup"):
                        await self.coordinator.handle_message_deleted(ticket.guild_id, ticket.message_id)
                elif path == "thread":
                    with self.assertRaisesRegex(RuntimeError, "controlled cleanup"):
                        await self.coordinator.handle_thread_deleted(ticket.guild_id, ticket.thread_id)
                elif path == "recovery":
                    await self.store.begin_finishing(ticket.ticket_id, self.now)
                    self.assertFalse((await self.coordinator.recover_projection_cleanup(
                        ticket.ticket_id,
                    )).success)
                elif path == "authored":
                    self.assertIsNotNone(await self.coordinator.begin_authored_ticket_cleanup(
                        ticket.ticket_id, author_id=ticket.author_id, updated_at=self.now,
                    ))
                else:
                    await self.coordinator.redact_user(ticket.author_id, updated_at=self.now)
                self.assertNotIn(ticket.ticket_id, self.coordinator._sent_ping_settlements)
                self.assertNotIn(ticket.ticket_id, self.coordinator._locally_reserved_pings)
                self.projection.errors.clear()

    async def test_cancelled_close_waits_for_database_then_clears_cached_ping(self):
        ticket = await self.ping_with_failed_acknowledgement()
        started = asyncio.Event()
        release = asyncio.Event()
        begin_finishing = self.store.begin_finishing

        async def delayed_close(*args, **kwargs):
            started.set()
            await release.wait()
            return await begin_finishing(*args, **kwargs)

        with mock.patch.object(self.store, "begin_finishing", side_effect=delayed_close):
            close = asyncio.create_task(self.coordinator.mark_finished(
                ticket.ticket_id, self.actor(ticket.author_id),
            ))
            await started.wait()
            close.cancel()
            await asyncio.sleep(0)
            self.assertFalse(close.done())
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await close
        self.assertEqual((await self.store.get_ticket(ticket.ticket_id)).state,
                         models.TicketState.FINISHING)
        self.assertNotIn(ticket.ticket_id, self.coordinator._sent_ping_settlements)
        self.assertNotIn(ticket.ticket_id, self.coordinator._locally_reserved_pings)
        self.assertTrue((await self.coordinator.recover_projection_cleanup(ticket.ticket_id)).success)

    async def current_profile_candidates(self, ticket):
        profiles = await self.store.list_matching_profiles(ticket.guild_id, ticket.team_ids)
        opted_in = {profile.user_id for profile in profiles}
        return tuple(c for c in self.candidates if c.user_id in opted_in)

    async def queued_automatic_retry(self):
        ticket = await self.create_active()
        await self.store.save_profile(
            guild_id=10,
            user_id=500,
            github_user_id=5001,
            github_username="reviewer",
            automatic_pings=True,
            updated_at=self.now,
        )
        self.candidates = (self.candidate(500),)
        self.coordinator._get_candidates = self.current_profile_candidates
        self.now = ticket.next_action_at
        self.projection.ping_error = RuntimeError("controlled send failure")
        self.assertFalse((await self.coordinator.process_due(ticket.ticket_id)).success)
        reserved = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual(reserved.pending_target_id, 500)
        self.projection.ping_error = None
        self.projection.calls.clear()
        self.now = reserved.next_action_at
        return ticket

    async def test_failed_automatic_ping_is_cancelled_if_profile_opts_out_or_is_cleared(self):
        for clear_profile in (False, True):
            with self.subTest(clear_profile=clear_profile):
                ticket = await self.queued_automatic_retry()
                if clear_profile:
                    await self.store.delete_profile(10, 500)
                else:
                    await self.store.save_profile(
                        guild_id=10,
                        user_id=500,
                        github_user_id=5001,
                        github_username="reviewer",
                        automatic_pings=False,
                        updated_at=self.now,
                    )
                self.assertTrue((await self.coordinator.process_due(ticket.ticket_id)).success)

                self.assertEqual(
                    [call for call in self.projection.calls if call[0] == "ping_reviewer"], [],
                )
                current = await self.store.get_ticket(ticket.ticket_id)
                self.assertEqual(current.state, models.TicketState.OPEN)
                self.assertEqual(current.ping_count, 0)
                self.assertIsNone(current.pending_target_id)
                self.assertIsNone(current.pending_presence_tier)
                self.assertEqual(await self.store.list_pings(ticket.ticket_id), ())

    async def test_unsent_ping_after_restart_uses_current_status_without_retaining_it(self):
        ticket = await self.queued_automatic_retry()
        pending = await self.store.get_ticket(ticket.ticket_id)
        self.assertIsNone(pending.pending_presence_tier)
        original_reserved_at = pending.pending_ping_reserved_at
        self.now += timedelta(hours=2)
        self.candidates = (self.candidate(500, presence=models.PresenceTier.OFFLINE),)
        reopened = store_module.GitHubTicketsStore(self.path)
        self.addCleanup(reopened.close)
        await reopened.initialize()
        restarted = coordinator_module.TicketCoordinator(
            reopened, self.projection,
            support=mock.Mock(report_operational_error=mock.AsyncMock()),
            get_settings=self.get_settings,
            get_candidates=self.current_profile_candidates,
            wake_deadlines=self.wake_deadlines,
            clock=lambda: self.now,
        )

        self.assertTrue((await restarted.process_due(ticket.ticket_id)).success)

        pings = await reopened.list_pings(ticket.ticket_id)
        self.assertEqual(len(pings), 1)
        self.assertIsNone(pings[0].presence_tier)
        self.assertEqual(
            pings[0].response_deadline,
            self.now + timedelta(seconds=self.settings.offline_response_seconds),
        )
        self.assertEqual(
            [call for call in self.projection.calls if call[0] == "ping_reviewer"],
            [("ping_reviewer", ticket.thread_id, 500, True)],
        )
        self.assertEqual(
            [call for call in self.projection.calls if call[0] == "find_ping"][0][-1],
            original_reserved_at,
        )

    async def test_invalid_automatic_reservation_reroutes_to_another_eligible_reviewer(self):
        ticket = await self.queued_automatic_retry()
        await self.store.delete_profile(10, 500)
        await self.store.save_profile(
            guild_id=10,
            user_id=600,
            github_user_id=5002,
            github_username="replacement",
            automatic_pings=True,
            updated_at=self.now,
        )
        self.candidates = (
            self.candidate(500), self.candidate(600, presence=models.PresenceTier.IDLE),
        )

        self.assertTrue((await self.coordinator.process_due(ticket.ticket_id)).success)

        self.assertEqual(
            [call for call in self.projection.calls if call[0] == "ping_reviewer"],
            [("ping_reviewer", ticket.thread_id, 600, True)],
        )
        current = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual(current.ping_count, 1)
        self.assertEqual(current.current_target_id, 600)
        pings = await self.store.list_pings(ticket.ticket_id)
        self.assertEqual([ping.target_user_id for ping in pings], [600])
        self.assertIsNone(pings[0].presence_tier)
        self.assertEqual(
            pings[0].response_deadline,
            self.now + timedelta(seconds=self.settings.idle_response_seconds),
        )

    async def test_automatic_retry_checks_teams_membership_and_permissions(self):
        for change in ("teams", "membership", "permissions"):
            with self.subTest(change=change):
                ticket = await self.queued_automatic_retry()
                if change == "teams":
                    await self.store.remove_team_member(10, self.team.team_id, 5001)
                elif change == "membership":
                    self.candidates = ()
                else:
                    self.candidates = (replace(self.candidate(500), has_participant_role=False),)

                self.assertTrue((await self.coordinator.process_due(ticket.ticket_id)).success)
                if change == "teams":
                    await self.store.add_team_member(
                        10,
                        self.team.team_id,
                        github_app_module.GitHubUser(5001, "reviewer"),
                    )

                self.assertEqual(
                    [call for call in self.projection.calls if call[0] == "ping_reviewer"], [],
                )
                current = await self.store.get_ticket(ticket.ticket_id)
                self.assertEqual(current.ping_count, 0)
                self.assertIsNone(current.pending_target_id)
                self.assertEqual(await self.store.list_pings(ticket.ticket_id), ())

    async def test_restart_reconciles_existing_ping_before_sending_again(self):
        ticket = await self.create_active()
        self.now = ticket.next_action_at
        reserved_at = self.now
        reservation = await self.store.reserve_ping(
            ticket.ticket_id,
            target_user_id=500,
            presence_tier=models.PresenceTier.ONLINE,
            automatic=True,
            reserved_at=reserved_at,
            response_deadline=reserved_at + timedelta(minutes=5),
            maximum_pings=3,
        )
        sent_at = reserved_at + timedelta(seconds=1)
        self.now = reserved_at + timedelta(hours=2)
        self.projection.recovered_ping_at = sent_at
        self.projection.calls.clear()
        restarted = coordinator_module.TicketCoordinator(
            self.store,
            self.projection,
            support=mock.Mock(report_operational_error=mock.AsyncMock()),
            get_settings=self.get_settings,
            get_candidates=self.get_candidates,
            wake_deadlines=self.wake_deadlines,
            clock=lambda: self.now,
        )

        result = await restarted.process_due(ticket.ticket_id)

        self.assertTrue(result.success)
        self.assertEqual(
            self.projection.calls[0],
            ("find_ping", ticket.thread_id, 500, True, reservation.reserved_at),
        )
        self.assertEqual(
            [call for call in self.projection.calls if call[0] == "ping_reviewer"],
            [],
        )
        pings = await self.store.list_pings(ticket.ticket_id)
        self.assertEqual(pings[0].sent_at, sent_at)
        self.assertEqual(pings[0].response_deadline, reservation.response_deadline)
        self.assertLess(pings[0].response_deadline, self.now)

    async def test_known_deletion_events_remove_only_the_remaining_projection(self):
        first = await self.create_active(routing_mode=models.RoutingMode.NONE)
        self.projection.calls.clear()

        await self.coordinator.handle_message_deleted(first.guild_id, first.message_id)

        self.assertIsNone(await self.store.get_ticket(first.ticket_id))
        self.assertEqual(self.projection.calls, [("delete_thread", first.thread_id)])

        second = await self.create_active(routing_mode=models.RoutingMode.NONE)
        self.projection.calls.clear()
        self.projection.not_found_operations.add("delete_message")

        await self.coordinator.handle_thread_deleted(second.guild_id, second.thread_id)
        await self.coordinator.handle_thread_deleted(10, 9999)

        self.assertIsNone(await self.store.get_ticket(second.ticket_id))
        self.assertEqual(
            self.projection.calls,
            [("delete_message", second.channel_id, second.message_id)],
        )

    async def test_recovery_retries_known_projection_cleanup_without_preflight(self):
        ticket = await self.create_active(routing_mode=models.RoutingMode.NONE)
        await self.store.begin_finishing(ticket.ticket_id, self.now)
        self.projection.calls.clear()

        result = await self.coordinator.recover_projection_cleanup(ticket.ticket_id)

        self.assertTrue(result.success)
        self.assertIsNone(await self.store.get_ticket(ticket.ticket_id))
        self.assertEqual(
            self.projection.calls,
            [
                ("delete_thread", ticket.thread_id),
                ("delete_message", ticket.channel_id, ticket.message_id),
            ],
        )

        retained = await self.create_active(routing_mode=models.RoutingMode.NONE)
        await self.store.begin_finishing(retained.ticket_id, self.now)
        self.projection.errors["delete_message"] = RuntimeError("controlled retry")

        failed = await self.coordinator.recover_projection_cleanup(retained.ticket_id)

        self.assertFalse(failed.success)
        self.assertIsNotNone(await self.store.get_ticket(retained.ticket_id))

    async def test_creating_recovery_reconciles_main_message_before_sending(self):
        ticket = await self.store.create_ticket(
            models.NewTicket(
                guild_id=10,
                channel_id=20,
                author_id=100,
                pr_title="Recovered ticket",
                pr_url="https://example.test/pull/recovered",
                team_display="",
                routing_mode=models.RoutingMode.NONE,
                direct_target_id=None,
                team_ids=(),
                created_at=self.now,
            )
        )
        self.projection.recovered_message_id = 999

        result = await self.coordinator.recover_projection_cleanup(ticket.ticket_id)

        self.assertTrue(result.success)
        recovered = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual(recovered.state, models.TicketState.OPEN)
        self.assertEqual(recovered.message_id, 999)
        self.assertIsNotNone(recovered.thread_id)
        self.assertEqual(
            self.projection.calls,
            [
                ("find_ticket_message", ticket.public_token),
                ("find_ticket_thread", 999),
                ("create_thread", ticket.ticket_id, 999),
            ],
        )

    async def test_creating_recovery_reconciles_existing_thread_before_creation(self):
        ticket = await self.store.create_ticket(
            models.NewTicket(
                guild_id=10,
                channel_id=20,
                author_id=100,
                pr_title="Recovered thread",
                pr_url="https://example.test/pull/thread",
                team_display="",
                routing_mode=models.RoutingMode.NONE,
                direct_target_id=None,
                team_ids=(),
                created_at=self.now,
            )
        )
        self.assertTrue(
            await self.store.record_ticket_message(ticket.ticket_id, 999, self.now)
        )
        self.projection.recovered_thread_id = 888

        result = await self.coordinator.recover_projection_cleanup(ticket.ticket_id)

        self.assertTrue(result.success)
        recovered = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual(recovered.state, models.TicketState.OPEN)
        self.assertEqual(recovered.thread_id, 888)
        self.assertIn(("find_ticket_thread", 999), self.projection.calls)
        self.assertEqual(
            [call for call in self.projection.calls if call[0] == "create_thread"],
            [],
        )

    async def test_missing_creating_message_is_terminal_during_thread_recovery(self):
        ticket = await self.store.create_ticket(
            models.NewTicket(
                guild_id=10,
                channel_id=20,
                author_id=100,
                pr_title="Missing main message",
                pr_url="https://example.test/pull/missing",
                team_display="",
                routing_mode=models.RoutingMode.NONE,
                direct_target_id=None,
                team_ids=(),
                created_at=self.now,
            )
        )
        await self.store.record_ticket_message(ticket.ticket_id, 999, self.now)
        self.projection.errors["find_ticket_thread"] = (
            projection_module.ProjectionNotFound()
        )

        result = await self.coordinator.recover_projection_cleanup(ticket.ticket_id)

        self.assertTrue(result.success)
        self.assertIsNone(await self.store.get_ticket(ticket.ticket_id))
        self.assertNotIn(ticket.ticket_id, await self.store.due_ticket_ids(self.now))

    async def test_missing_creating_message_cleanup_failure_does_not_refetch(self):
        ticket = await self.store.create_ticket(
            models.NewTicket(
                guild_id=10,
                channel_id=20,
                author_id=100,
                pr_title="Missing main message",
                pr_url="https://example.test/pull/missing-retry",
                team_display="",
                routing_mode=models.RoutingMode.NONE,
                direct_target_id=None,
                team_ids=(),
                created_at=self.now,
            )
        )
        await self.store.record_ticket_message(ticket.ticket_id, 999, self.now)
        self.projection.errors["find_ticket_thread"] = (
            projection_module.ProjectionNotFound()
        )
        original_delete_ticket = self.store.delete_ticket
        delete_attempts = 0

        async def fail_delete_once(ticket_id):
            nonlocal delete_attempts
            delete_attempts += 1
            if delete_attempts == 1:
                raise RuntimeError("controlled store failure")
            await original_delete_ticket(ticket_id)

        self.store.delete_ticket = fail_delete_once

        failed = await self.coordinator.recover_projection_cleanup(ticket.ticket_id)

        self.assertFalse(failed.success)
        finishing = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual(finishing.state, models.TicketState.FINISHING)
        self.assertIsNone(finishing.message_id)
        retry_at = await self.store.nearest_deadline()
        self.assertGreater(retry_at, self.now)

        self.now = retry_at
        recovered = await self.coordinator.process_due(ticket.ticket_id)

        self.assertTrue(recovered.success)
        self.assertIsNone(await self.store.get_ticket(ticket.ticket_id))
        find_calls = [
            call for call in self.projection.calls if call[0] == "find_ticket_thread"
        ]
        self.assertEqual(len(find_calls), 1)

    async def test_create_started_before_privacy_redaction_is_cleaned_by_redaction(self):
        self.projection.send_started = asyncio.Event()
        self.projection.allow_send = asyncio.Event()
        create_task = asyncio.create_task(
            self.coordinator.create_ticket(self.request(models.RoutingMode.NONE), self.actor())
        )
        await self.projection.send_started.wait()

        redact_task = asyncio.create_task(
            self.coordinator.redact_user(
                100,
                updated_at=self.now,
            )
        )
        await asyncio.sleep(0.01)

        self.assertFalse(redact_task.done())
        self.projection.allow_send.set()
        self.assertTrue((await create_task).success)
        await redact_task

        self.assertEqual(await self.store.list_authored_tickets(100), ())
        self.assertEqual(
            [call[0] for call in self.projection.calls],
            [
                "send_ticket",
                "create_thread",
                "delete_thread",
                "delete_message",
            ],
        )

    async def test_failed_mark_finished_cleanup_defers_and_wakes_recovery(self):
        ticket = await self.create_active(routing_mode=models.RoutingMode.NONE)
        self.projection.errors["delete_message"] = RuntimeError("controlled cleanup")
        wake_before = self.wake_count

        result = await self.coordinator.mark_finished(
            ticket.ticket_id,
            self.actor(ticket.author_id, participant=False),
        )

        self.assertFalse(result.success)
        retry_at = await self.store.nearest_deadline()
        self.assertGreaterEqual(
            retry_at,
            self.now + timedelta(seconds=coordinator_module.PROJECTION_RETRY_SECONDS),
        )
        self.assertGreater(self.wake_count, wake_before)

    async def test_failed_deletion_event_cleanup_defers_and_wakes_recovery(self):
        ticket = await self.create_active(routing_mode=models.RoutingMode.NONE)
        self.projection.errors["delete_thread"] = RuntimeError("controlled cleanup")
        wake_before = self.wake_count

        with self.assertRaisesRegex(RuntimeError, "controlled cleanup"):
            await self.coordinator.handle_message_deleted(ticket.guild_id, ticket.message_id)

        retry_at = await self.store.nearest_deadline()
        self.assertGreaterEqual(
            retry_at,
            self.now + timedelta(seconds=coordinator_module.PROJECTION_RETRY_SECONDS),
        )
        self.assertGreater(self.wake_count, wake_before)

    async def test_failed_finishing_cleanup_gets_restart_safe_retry_deadline(self):
        ticket = await self.create_active(routing_mode=models.RoutingMode.NONE)
        self.assertTrue(await self.store.begin_finishing(ticket.ticket_id, self.now))
        self.projection.errors["delete_message"] = RuntimeError("controlled cleanup")

        failed = await self.coordinator.recover_projection_cleanup(ticket.ticket_id)

        self.assertFalse(failed.success)
        retry_at = await self.store.nearest_deadline()
        self.assertGreater(retry_at, self.now)
        reopened = store_module.GitHubTicketsStore(self.path)
        reopened.runtime_guild_id = 10
        await reopened.initialize()
        self.assertIn(ticket.ticket_id, await reopened.due_ticket_ids(retry_at))

    async def test_pending_ping_not_found_uses_terminal_cleanup(self):
        ticket = await self.create_active()
        self.now = ticket.next_action_at
        await self.store.reserve_ping(
            ticket.ticket_id,
            target_user_id=500,
            presence_tier=models.PresenceTier.ONLINE,
            automatic=True,
            reserved_at=self.now,
            response_deadline=self.now + timedelta(minutes=5),
            maximum_pings=3,
        )
        self.projection.errors["find_ping"] = projection_module.ProjectionNotFound()
        restarted = coordinator_module.TicketCoordinator(
            self.store,
            self.projection,
            support=mock.Mock(report_operational_error=mock.AsyncMock()),
            get_settings=self.get_settings,
            get_candidates=self.get_candidates,
            wake_deadlines=self.wake_deadlines,
            clock=lambda: self.now,
        )

        result = await restarted.process_due(ticket.ticket_id)

        self.assertTrue(result.success)
        self.assertIsNone(await self.store.get_ticket(ticket.ticket_id))
        self.assertNotIn(ticket.ticket_id, await self.store.due_ticket_ids(self.now))

    async def test_pending_ping_not_found_cleanup_failure_uses_durable_retry(self):
        ticket = await self.create_active()
        self.now = ticket.next_action_at
        await self.store.reserve_ping(
            ticket.ticket_id,
            target_user_id=500,
            presence_tier=models.PresenceTier.ONLINE,
            automatic=True,
            reserved_at=self.now,
            response_deadline=self.now + timedelta(minutes=5),
            maximum_pings=3,
        )
        self.projection.errors["find_ping"] = projection_module.ProjectionNotFound()
        self.projection.errors["delete_message"] = RuntimeError("controlled cleanup")
        restarted = coordinator_module.TicketCoordinator(
            self.store,
            self.projection,
            support=mock.Mock(report_operational_error=mock.AsyncMock()),
            get_settings=self.get_settings,
            get_candidates=self.get_candidates,
            wake_deadlines=self.wake_deadlines,
            clock=lambda: self.now,
        )

        failed = await restarted.process_due(ticket.ticket_id)

        self.assertFalse(failed.success)
        finishing = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual(finishing.state, models.TicketState.FINISHING)
        retry_at = await self.store.nearest_deadline()
        self.assertGreater(retry_at, self.now)

        self.projection.errors.clear()
        self.now = retry_at
        recovered = await restarted.process_due(ticket.ticket_id)

        self.assertTrue(recovered.success)
        self.assertIsNone(await self.store.get_ticket(ticket.ticket_id))
        find_calls = [call for call in self.projection.calls if call[0] == "find_ping"]
        self.assertEqual(len(find_calls), 1)

    async def test_privacy_redaction_waits_for_inflight_claim_before_snapshot(self):
        ticket = await self.create_active(routing_mode=models.RoutingMode.NONE)
        original_claim = self.store.claim
        original_reference_ids = self.store.user_reference_ticket_ids
        claim_started = asyncio.Event()
        allow_claim = asyncio.Event()
        reference_snapshot_taken = asyncio.Event()

        async def delayed_claim(*args, **kwargs):
            claim_started.set()
            await allow_claim.wait()
            return await original_claim(*args, **kwargs)

        async def observed_reference_ids(user_id):
            result = await original_reference_ids(user_id)
            reference_snapshot_taken.set()
            return result

        self.store.claim = delayed_claim
        self.store.user_reference_ticket_ids = observed_reference_ids
        claim_task = asyncio.create_task(
            self.coordinator.claim(ticket.ticket_id, self.actor(500))
        )
        await claim_started.wait()
        redact_task = asyncio.create_task(
            self.coordinator.redact_user(
                500,
                updated_at=self.now,
            )
        )
        await reference_snapshot_taken.wait()
        await asyncio.sleep(0.01)

        self.assertFalse(redact_task.done())
        allow_claim.set()
        await claim_task
        await redact_task

        redacted = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual(redacted.state, models.TicketState.OPEN)
        self.assertFalse(redacted.assigned)

    async def test_privacy_redaction_loads_current_guild_protection_after_creation(self):
        ticket = await self.create_active(
            routing_mode=models.RoutingMode.DIRECT_AUTOMATIC,
            direct_target_id=500,
        )

        affected = await self.coordinator.redact_user(
            500,
            updated_at=self.now,
        )

        self.assertEqual([current.ticket_id for current in affected], [ticket.ticket_id])
        redacted = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual(redacted.state, models.TicketState.OPEN)
        self.assertIsNone(redacted.direct_target_id)
        self.assertEqual(
            redacted.protection_until,
            self.now + timedelta(seconds=self.settings.protection_seconds),
        )

    async def test_protection_coalesces_due_ping_to_latest_state_change(self):
        ticket = await self.create_active(
            routing_mode=models.RoutingMode.DIRECT_AUTOMATIC,
            direct_target_id=200,
        )
        self.now = ticket.next_action_at
        await self.coordinator.process_due(ticket.ticket_id)
        self.projection.calls.clear()

        await self.coordinator.decline(ticket.ticket_id, self.actor(200, participant=False))
        first_deadline = (await self.store.get_ticket(ticket.ticket_id)).next_action_at
        self.now += timedelta(seconds=5)
        await self.coordinator.decline(ticket.ticket_id, self.actor(300))
        latest_protection = (await self.store.get_ticket(ticket.ticket_id)).protection_until

        self.now = first_deadline
        await self.coordinator.process_due(ticket.ticket_id)

        deferred = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual(deferred.next_action_at, latest_protection)
        self.assertFalse(any(call[0] == "ping_reviewer" for call in self.projection.calls))

    async def test_exhausted_budget_or_candidate_pool_leaves_ticket_open_passively(self):
        for max_pings, candidates in ((0, (self.candidate(),)), (3, ())):
            with self.subTest(max_pings=max_pings, has_candidates=bool(candidates)):
                self.settings = replace(self.settings, max_pings=max_pings)
                self.candidates = candidates
                ticket = await self.create_active()
                self.now = ticket.next_action_at
                self.projection.calls.clear()

                result = await self.coordinator.process_due(ticket.ticket_id)

                self.assertTrue(result.success)
                passive = await self.store.get_ticket(ticket.ticket_id)
                self.assertEqual(passive.state, models.TicketState.OPEN)
                self.assertIsNone(passive.next_action)
                self.assertFalse(
                    any(call[0] == "ping_reviewer" for call in self.projection.calls)
                )

    async def test_ping_limit_applies_only_to_automatic_pings(self):
        self.settings = replace(self.settings, max_pings=0)
        ticket = await self.create_active(
            routing_mode=models.RoutingMode.DIRECT_WAIT, direct_target_id=20
        )
        self.now = ticket.next_action_at
        await self.coordinator.process_due(ticket.ticket_id)
        direct = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual(direct.current_target_id, 20)
        self.assertEqual((direct.ping_count, direct.automatic_ping_count), (1, 0))

        automatic = await self.create_active()
        await self.store.save_profile(
            guild_id=10, user_id=20, github_user_id=5004, github_username="direct-reviewer",
            automatic_pings=True, updated_at=self.now,
        )
        scheduled = await self.coordinator.reconcile_github_direct_reviewer(
            automatic.ticket_id, candidates={20: github_app_module.GitHubUser(5004, "direct-reviewer")}
        )
        self.assertTrue(scheduled.success)
        self.now = (await self.store.get_ticket(automatic.ticket_id)).next_action_at
        await self.coordinator.process_due(automatic.ticket_id)
        requested = await self.store.get_ticket(automatic.ticket_id)
        self.assertEqual(requested.current_target_id, 20)

        # A direct ping does not use up the automatic budget.
        self.settings = replace(self.settings, max_pings=1)
        self.candidates = (self.candidate(),)
        self.now = requested.next_action_at
        await self.coordinator.process_due(automatic.ticket_id)
        self.now = (await self.store.get_ticket(automatic.ticket_id)).next_action_at
        await self.coordinator.process_due(automatic.ticket_id)
        rerouted = await self.store.get_ticket(automatic.ticket_id)
        self.assertEqual((rerouted.ping_count, rerouted.automatic_ping_count), (2, 1))

    async def test_missing_gateway_data_defers_and_preserves_reserved_automatic_ping(self):
        for reserved in (False, True):
            with self.subTest(reserved=reserved):
                ticket = await self.create_active()
                self.now = ticket.next_action_at
                if reserved:
                    await self.store.reserve_ping(
                        ticket.ticket_id, target_user_id=500,
                        presence_tier=models.PresenceTier.ONLINE, automatic=True,
                        reserved_at=self.now, response_deadline=self.now + timedelta(minutes=5),
                        maximum_pings=3,
                    )
                self.coordinator._get_candidates = mock.AsyncMock(
                    side_effect=coordinator_module.GatewayCapabilityUnavailable("presences")
                )
                self.projection.calls.clear()
                result = await self.coordinator.process_due(ticket.ticket_id)
                deferred = await self.store.get_ticket(ticket.ticket_id)
                self.assertFalse(result.success)
                self.assertEqual(deferred.next_action, models.NextAction.AUTOMATIC_PING)
                self.assertEqual(deferred.next_action_at, self.now + timedelta(seconds=30))
                self.assertEqual(deferred.ping_count, 0)
                self.assertEqual(deferred.pending_target_id, 500 if reserved else None)
                if reserved:
                    self.assertEqual(deferred.pending_ping_reserved_at, self.now)
                self.assertFalse(any(call[0] == "ping_reviewer" for call in self.projection.calls))
                self.coordinator._get_candidates = mock.AsyncMock(return_value=(self.candidate(),))
                self.now = deferred.next_action_at + timedelta(hours=2)
                self.assertTrue((await self.coordinator.process_due(ticket.ticket_id)).success)
                restored = await self.store.get_ticket(ticket.ticket_id)
                self.assertEqual(restored.ping_count, 1)
                self.assertIsNone(restored.pending_target_id)
                self.assertEqual(
                    restored.next_action_at,
                    self.now + timedelta(seconds=self.settings.online_response_seconds),
                )

    async def test_direct_ping_does_not_require_gateway_candidate_data(self):
        ticket = await self.create_active(
            routing_mode=models.RoutingMode.DIRECT_WAIT, direct_target_id=200,
        )
        self.now = ticket.next_action_at
        self.coordinator._get_candidates = mock.AsyncMock(
            side_effect=coordinator_module.GatewayCapabilityUnavailable("members")
        )
        self.assertTrue((await self.coordinator.process_due(ticket.ticket_id)).success)
        self.assertEqual((await self.store.get_ticket(ticket.ticket_id)).ping_count, 1)
        self.coordinator._get_candidates.assert_not_awaited()

    async def test_not_found_from_ping_and_finish_is_successful_absence(self):
        ping_ticket = await self.create_active(
            routing_mode=models.RoutingMode.DIRECT_WAIT,
            direct_target_id=200,
        )
        self.now = ping_ticket.next_action_at
        self.projection.ping_error = projection_module.ProjectionNotFound()
        self.projection.calls.clear()

        ping_result = await self.coordinator.process_due(ping_ticket.ticket_id)

        self.assertTrue(ping_result.success)
        self.assertIsNone(await self.store.get_ticket(ping_ticket.ticket_id))
        self.assertEqual(
            self.projection.calls,
            [
                ("ping_reviewer", ping_ticket.thread_id, 200, False),
                ("delete_message", ping_ticket.channel_id, ping_ticket.message_id),
            ],
        )

        self.projection.ping_error = None
        finished = await self.create_active(routing_mode=models.RoutingMode.NONE)
        self.projection.not_found_operations.update({"delete_thread", "delete_message"})
        self.projection.calls.clear()

        finish_result = await self.coordinator.mark_finished(
            finished.ticket_id,
            self.actor(finished.author_id),
        )

        self.assertTrue(finish_result.success)
        self.assertIsNone(await self.store.get_ticket(finished.ticket_id))

    async def test_declining_a_reserved_failed_ping_cancels_that_target(self):
        ticket = await self.create_active(
            routing_mode=models.RoutingMode.DIRECT_WAIT,
            direct_target_id=200,
        )
        self.now = ticket.next_action_at
        self.projection.ping_error = RuntimeError("controlled send failure")
        await self.coordinator.process_due(ticket.ticket_id)

        result = await self.coordinator.decline(
            ticket.ticket_id,
            self.actor(200, participant=False),
        )

        self.assertTrue(result.success)
        declined = await self.store.get_ticket(ticket.ticket_id)
        self.assertIsNone(declined.pending_target_id)
        self.assertIsNone(declined.next_action)
