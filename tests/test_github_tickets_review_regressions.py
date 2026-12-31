from __future__ import annotations

import asyncio
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from tests.githubtickets_loader import isolated_githubtickets_modules


def _generate_rsa_pem() -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


class FakeSupport:
    def __init__(self) -> None:
        self.operational_errors: list[dict[str, object]] = []
        self.global_errors: list[dict[str, object]] = []

    async def report_operational_error(self, **kwargs):
        self.operational_errors.append(kwargs)

    async def report_global_error(self, **kwargs):
        self.global_errors.append(kwargs)

    def schedule_error(self, **kwargs):
        self.global_errors.append(kwargs)


class FakeProjection:
    def __init__(
        self,
        *,
        fail_once_on_thread: bool = False,
        missing_on_edit: bool = False,
        not_found_exc=RuntimeError,
    ):
        self.next_msg = 100
        self.next_thread = 200
        self.fail_once_on_thread = fail_once_on_thread
        self.missing_on_edit = missing_on_edit
        self._not_found_exc = not_found_exc
        self.deleted_messages: list[int] = []
        self.deleted_threads: list[int] = []

    async def send_ticket(self, ticket, *, reviewer_github=None):
        del ticket, reviewer_github
        self.next_msg += 1
        return self.next_msg

    async def create_thread(self, ticket, message_id):
        del ticket, message_id
        if self.fail_once_on_thread:
            self.fail_once_on_thread = False
            raise RuntimeError("transient Discord thread failure")
        self.next_thread += 1
        return self.next_thread

    async def find_ticket_message(self, ticket):
        return ticket.message_id

    async def find_ticket_thread(self, ticket):
        return ticket.thread_id

    async def edit_ticket(self, ticket, *, reviewer_github=None):
        del ticket, reviewer_github
        if self.missing_on_edit:
            raise self._not_found_exc("deleted")

    async def delete_message(self, channel_id, message_id):
        del channel_id
        self.deleted_messages.append(message_id)

    async def delete_thread(self, thread_id):
        self.deleted_threads.append(thread_id)

    async def ping_reviewer(self, thread_id, target_user_id, automatic):
        del thread_id, target_user_id, automatic


class StatefulGitHubClient:
    """Stateful fake GitHub supporting ETags, multi-page timelines, and scripted errors."""

    organization = "GTNewHorizons"

    def __init__(self, mods, snapshot):
        self._gh = mods.github_app
        self.snapshot = snapshot
        self.pr_version = 1
        self.timeline: list[object] = []
        self.org_teams: list[object] = []
        self.team_members: dict[str, list[object]] = {}
        self.scripted_errors: dict[str, list[Exception]] = {}
        self.on_get_pr = None
        self.calls: list[tuple[str, object]] = []

    def _pop_error(self, op: str) -> None:
        queue = self.scripted_errors.get(op)
        if queue:
            raise queue.pop(0)

    def bump_pr(self, **changes) -> None:
        self.pr_version += 1
        self.snapshot = replace(self.snapshot, etag=f'"pr-{self.pr_version}"', **changes)

    def push(self, sha: str, occurred_at: datetime, *merged_shas: str, **fields) -> None:
        """Push a commit, or a merge of the given commits."""
        parents = (self.snapshot.head_sha, *merged_shas)
        self.bump_pr(head_sha=sha)
        self.timeline.append(
            self._gh.TimelineEvent(
                kind="committed", actor=None, occurred_at=occurred_at, event_id=sha,
                parent_shas=parents, **fields,
            )
        )

    async def list_org_teams(self):
        self._pop_error("list_org_teams")
        return tuple(self.org_teams)

    async def list_team_members(self, slug: str):
        self._pop_error("list_team_members")
        return tuple(self.team_members.get(slug, ()))

    async def get_pull_request(self, owner, repo, number, *, etag=None):
        del owner, repo, number
        self._pop_error("get_pull_request")
        if self.on_get_pr is not None:
            await self.on_get_pr()
        if etag is not None and etag == self.snapshot.etag:
            return self._gh.ConditionalResult(False, None, etag)
        return self._gh.ConditionalResult(True, self.snapshot, self.snapshot.etag)

    async def search_labeled_pull_requests(self, label, *, etag=None):
        del etag
        self._pop_error("search")
        items = (
            (
                self._gh.SearchPullRequestItem(
                    repository_full_name=self.snapshot.repository_full_name,
                    pr_number=self.snapshot.pr_number,
                    url=self.snapshot.url,
                    title=self.snapshot.title,
                    draft=self.snapshot.draft,
                    updated_at=self.snapshot.updated_at,
                    labels=self.snapshot.labels,
                ),
            )
            if self.snapshot.has_label(label)
            else ()
        )
        return self._gh.ConditionalResult(True, items, None)

    async def list_issue_timeline(self, owner, repo, number, *, etag=None, start_page=1):
        del owner, repo, number
        self._pop_error("timeline")
        page = max(1, start_page)
        page_size = 100
        start_idx = (page - 1) * page_size
        first_slice = self.timeline[start_idx : start_idx + page_size]
        first_etag = f'"tl-p{page}-n{len(first_slice)}"'
        if etag is not None and etag == first_etag:
            return self._gh.ConditionalResult(False, None, etag, last_page=page)
        collected = []
        last_page = page
        last_etag = first_etag
        while True:
            idx = (page - 1) * page_size
            batch = self.timeline[idx : idx + page_size]
            last_page = page
            last_etag = f'"tl-p{page}-n{len(batch)}"'
            collected.extend(batch)
            if len(batch) < page_size:
                break
            page += 1
        return self._gh.ConditionalResult(
            True, tuple(collected), last_etag, last_page=last_page
        )

    async def add_label(self, owner, repo, number, label):
        del owner, repo, number
        self.calls.append(("add_label", label))
        self._pop_error("add_label")
        if not self.snapshot.has_label(label):
            self.bump_pr(labels=(*self.snapshot.labels, label))
        return self.snapshot.updated_at

    async def remove_label(self, owner, repo, number, label):
        del owner, repo, number
        self.calls.append(("remove_label", label))
        self._pop_error("remove_label")
        remaining = tuple(x for x in self.snapshot.labels if x.casefold() != label.casefold())
        self.bump_pr(labels=remaining)
        return self.snapshot.updated_at

    async def request_team_reviewers(self, owner, repo, number, slugs):
        del owner, repo, number
        self.calls.append(("request_teams", tuple(slugs)))
        self._pop_error("request_teams")

    async def has_reviewed(self, owner, repo, number, login):
        return any(
            e.kind == "reviewed" and e.actor and e.actor.login == login for e in self.timeline
        )

    async def set_review_request(self, owner, repo, number, login, *, requested):
        operation = "request_reviewer" if requested else "remove_review_request"
        self.calls.append((operation, login))
        self._pop_error(operation)
        users = [u for u in self.snapshot.requested_reviewers if u.login != login]
        if requested:
            users.append(self._gh.GitHubUser(801 if login == "DevA" else 802, login))
        self.bump_pr(requested_reviewers=tuple(users))

    async def add_assignee(self, owner, repo, number, login):
        del owner, repo, number
        self.calls.append(("add_assignee", login))
        self._pop_error("add_assignee")
        existing = list(self.snapshot.assignees)
        if not any(u.login.casefold() == login.casefold() for u in existing):
            existing.append(self._gh.GitHubUser(801 if login == "DevA" else 802, login))
            self.bump_pr(assignees=tuple(existing))

    async def remove_assignee(self, owner, repo, number, login):
        del owner, repo, number
        self.calls.append(("remove_assignee", login))
        self._pop_error("remove_assignee")
        remaining = tuple(
            u for u in self.snapshot.assignees if u.login.casefold() != login.casefold()
        )
        self.bump_pr(assignees=remaining)
        return self.snapshot.updated_at


class ReviewRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def _make_env(self, mods, data_path: Path, now: datetime, *, guilds=(1,), projection=None):
        gh = mods.github_app
        store = mods.store.GitHubTicketsStore(data_path / "tickets.sqlite")
        store.runtime_guild_id = 1
        store.open()
        await store.initialize()
        team_ae2 = gh.GitHubTeam(50, "ae2-review", "AE2 Review", 1)
        team_leads = gh.GitHubTeam(51, "game-balance-leads", "Game Balance Leads", 1)
        for gid in guilds:
            await store.sync_teams(
                gid,
                [
                    (team_ae2, [gh.GitHubUser(801, "DevA"), gh.GitHubUser(802, "DevB")]),
                    (team_leads, [gh.GitHubUser(809, "Lead")]),
                ],
                now,
            )
            await store.save_profile(
                guild_id=gid,
                user_id=101,
                github_user_id=801,
                github_username="DevA",
                automatic_pings=True,
                updated_at=now,
            )
            await store.save_profile(
                guild_id=gid,
                user_id=102,
                github_user_id=802,
                github_username="DevB",
                automatic_pings=True,
                updated_at=now,
            )
        snapshot = gh.PullRequestSnapshot(
            repository_id=77,
            pr_number=99,
            github_pr_id=9900,
            repository_full_name="GTNewHorizons/Applied-Energistics-2-NH",
            title="Optimize crafting",
            url="https://github.com/GTNewHorizons/Applied-Energistics-2-NH/pull/99",
            state="open",
            draft=False,
            merged=False,
            author=gh.GitHubUser(803, "AuthorDev"),
            updated_at=now,
            labels=(),
            assignees=(),
            requested_teams=(team_ae2,),
            etag='"pr-1"',
            mergeable=True,
        )
        client = StatefulGitHubClient(mods, snapshot)
        client.org_teams = [
            gh.GitHubTeam(1, "developers", "Developers", None),
            team_ae2,
            team_leads,
        ]
        client.team_members = {
            "ae2-review": [gh.GitHubUser(801, "DevA"), gh.GitHubUser(802, "DevB")],
            "game-balance-leads": [gh.GitHubUser(809, "Lead")],
        }
        clock_box = [now]
        support = FakeSupport()
        guild_settings = mods.settings.GuildSettings.from_mapping(
            {"ticket_channel_id": 500, "volunteer_seconds": 7200, "protection_seconds": 10}
        )

        async def get_settings(_gid):
            return guild_settings

        async def get_candidates(_ticket):
            return ()

        coordinator = mods.coordinator.TicketCoordinator(
            store,
            projection or FakeProjection(),
            support=support,
            get_settings=get_settings,
            get_candidates=get_candidates,
            wake_deadlines=lambda: None,
            get_github_client=lambda: client,
            clock=lambda: clock_box[0],
        )
        sync = mods.github_sync.GitHubSyncService(
            store,
            client,
            coordinator,
            support=support,
            get_guild_ids=lambda: (store.runtime_guild_id,),
            get_settings=get_settings,
            is_eligible_member=lambda _gid, uid: uid in {101, 102, 103, 104},
            clock=lambda: clock_box[0],
        )
        return store, client, coordinator, sync, support, clock_box

    async def test_message_deleted_during_pr_fetch_leaves_no_sync_state(self):
        now = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                store, client, coordinator, sync, support, _ = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    client.bump_pr(labels=("Discord Ticket",))
                    await sync.poll_labeled_pull_requests_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    self.assertIsNotNone(await store.get_pr_sync_state(1, 77, 99))

                    async def delete_during_fetch():
                        await coordinator.handle_message_deleted(ticket.guild_id, ticket.message_id)

                    client.on_get_pr = delete_during_fetch
                    client.bump_pr(head_sha="new-head")
                    await sync.sync_active_ticket(ticket)
                    self.assertEqual(support.operational_errors, [])
                    self.assertIsNone(await store.get_ticket(ticket.ticket_id))
                    self.assertIsNone(await store.get_pr_sync_state(1, 77, 99))
                finally:
                    store.close()

    async def test_h1_outbox_permanent_failure_guard_and_infinite_retry(self):
        now = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, coordinator, sync, support, clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    # Ambiguous 403 without Retry-After is treated as rate limit >= 60s.
                    err_403 = gh._response_error("add label", 403, {}, now, error_payload={"message": "You have exceeded a secondary rate limit"})
                    self.assertTrue(err_403.rate_limited)
                    self.assertTrue(err_403.retryable)
                    self.assertGreaterEqual(err_403.retry_at, now + timedelta(seconds=60))

                    perm_403 = gh._response_error(
                        "remove label",
                        403,
                        {},
                        now,
                        error_payload={"message": "Resource not accessible by integration"},
                    )
                    self.assertFalse(perm_403.retryable)

                    # Ticket created via GitHub, finished on Discord, REMOVE_LABEL permanently 403s ->
                    # row stays in failed status as anti-resurrection guard!
                    client.bump_pr(labels=("Discord Ticket",))
                    await sync.poll_labeled_pull_requests_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None

                    client.scripted_errors["remove_label"] = [perm_403]
                    actor = mods.coordinator.TicketActor(101, True, True)
                    await coordinator.mark_finished(ticket.ticket_id, actor)
                    await sync.drain_outbox_once()

                    self.assertEqual(len(support.operational_errors), 1)
                    # Discovery MUST NOT resurrect because failed REMOVE_LABEL still guards!
                    await sync.poll_labeled_pull_requests_once()
                    self.assertIsNone(await store.get_active_ticket_by_pr(1, 77, 99))

                    # Transient errors keep retrying past 8 attempts without dropping the row.
                    await store.enqueue_outbox(
                        guild_id=1,
                        repository_id=77,
                        pr_number=99,
                        repository_full_name=client.snapshot.repository_full_name,
                        operation=mods.models.GitHubOutboxOperation.ADD_LABEL,
                        payload="Discord Ticket",
                        now=clock[0],
                    )
                    for _ in range(10):
                        client.scripted_errors["add_label"] = [
                            gh.GitHubRequestError("add label", 502, retryable=True)
                        ]
                        await sync.drain_outbox_once()
                        clock[0] += timedelta(minutes=10)
                    due = await store.list_due_outbox(clock[0])
                    self.assertEqual(len(due), 1)
                    self.assertEqual(due[0].attempts, 10)
                finally:
                    store.close()

    async def test_h2_missing_github_assignee_never_reverts_claim_unless_unassigned(self):
        now = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, coordinator, sync, _support, clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    client.bump_pr(labels=("Discord Ticket",))
                    await sync.poll_labeled_pull_requests_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None

                    # Case 1: DevA claims, GitHub rejects assignment (unassignable contributor).
                    client.scripted_errors["add_assignee"] = [gh.GitHubAssigneeUnavailable("DevA")]
                    await coordinator.claim(ticket.ticket_id, mods.coordinator.TicketActor(101, True, False))
                    await sync.drain_outbox_once()

                    # PR changes on GitHub (title edit); DevA is NOT in assignees -> MUST stay claimed!
                    client.bump_pr(title="Optimize crafting v2")
                    await sync.poll_active_tickets_once()
                    still = await store.get_ticket(ticket.ticket_id)
                    assert still is not None
                    self.assertEqual(still.state, mods.models.TicketState.CLAIMED)
                    self.assertEqual([r.user_id for r in still.assigned], [101])

                    # Case 2: Once DevA IS observed on GitHub and later removed, Discord DOES unassign.
                    client.bump_pr(assignees=(gh.GitHubUser(801, "DevA"),))
                    await sync.poll_active_tickets_once()
                    client.bump_pr(assignees=())
                    clock[0] += timedelta(minutes=1)
                    await sync.poll_active_tickets_once()
                    reopened = await store.get_ticket(ticket.ticket_id)
                    assert reopened is not None
                    self.assertEqual(reopened.state, mods.models.TicketState.OPEN)
                    self.assertFalse(reopened.assigned)
                finally:
                    store.close()

    async def test_h3_multipage_timeline_catches_review_past_100_events(self):
        now = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, _coordinator, sync, _support, _clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    # Pre-fill 102 timeline events (page 1 full + 2 events on page 2).
                    for idx in range(102):
                        client.timeline.append(
                            gh.TimelineEvent(
                                kind="reviewed",
                                actor=gh.GitHubUser(999, "Commenter"),
                                occurred_at=now - timedelta(hours=2) + timedelta(seconds=idx),
                                event_id=f"old-{idx}",
                                review_state="commented",
                            )
                        )
                    client.bump_pr(labels=("Discord Ticket",))
                    await sync.poll_labeled_pull_requests_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None

                    state = await store.get_pr_sync_state(1, 77, 99)
                    assert state is not None
                    self.assertEqual(state.timeline_page, 2)

                    # Event #103 (DevB Approve) lands on page 2 -> detected immediately!
                    client.timeline.append(
                        gh.TimelineEvent(
                            kind="reviewed",
                            actor=gh.GitHubUser(802, "DevB"),
                            occurred_at=now + timedelta(minutes=5),
                            event_id="approve-103",
                            review_state="approved",
                        )
                    )
                    await sync.poll_active_tickets_once()
                    updated = await store.get_ticket(ticket.ticket_id)
                    assert updated is not None
                    self.assertEqual(updated.state, mods.models.TicketState.CLAIMED)
                    self.assertEqual([r.user_id for r in updated.assigned], [102])
                finally:
                    store.close()

    async def test_h4_missing_parent_preserves_teams_and_exclusions_and_m8_quotes(self):
        now = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                store, client, _coord, sync, _support, _clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    await store.set_team_excluded(1, 51, True)
                    with self.assertRaises(mods.github_app.ParentTeamNotFoundError):
                        await sync.sync_guild_teams(1, parent_slug="nonexistent-typo")
                    # Teams and exclusions stay intact!
                    all_teams = await store.list_teams(1, include_excluded=True)
                    self.assertEqual({t.team_id for t in all_teams}, {50, 51})
                    self.assertEqual([t.team_id for t in await store.list_teams(1)], [50])

                    # Even if team 51 temporarily vanishes and comes back, exclusion persists!
                    await store.sync_teams(1, [(client.org_teams[1], [])], now + timedelta(hours=1))
                    await store.sync_teams(
                        1,
                        [(client.org_teams[1], []), (client.org_teams[2], [])],
                        now + timedelta(hours=2),
                    )
                    self.assertEqual([t.team_id for t in await store.list_teams(1)], [50])

                    # M8: quoted team name matches in _find_synced_team.
                    cog = mods.githubtickets.GitHubTickets(SimpleNamespace(), FakeSupport())
                    cog.store = store
                    matched = await cog._find_synced_team(1, '"Game Balance Leads"')
                    assert matched is not None
                    self.assertEqual(matched.team_id, 51)
                finally:
                    store.close()

    async def test_h5_creation_recovery_projection_not_found_and_m1_recreate(self):
        now = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                projection = FakeProjection(
                    fail_once_on_thread=True,
                    not_found_exc=mods.projection.ProjectionNotFound,
                )
                store, client, coordinator, sync, _support, _clock = await self._make_env(
                    mods, Path(tmp), now, projection=projection
                )
                try:
                    actor = mods.coordinator.TicketActor(101, True, False)
                    # Creation fails on thread -> stays CREATING with pending_github_sync.
                    # Make discard leave row in CREATING by failing delete_message once.
                    orig_del = projection.delete_message
                    projection.delete_message = mock.AsyncMock(side_effect=RuntimeError("boom"))
                    res = await coordinator.create_ticket(
                        mods.coordinator.TicketRequest(
                            guild_id=1,
                            pr_url=client.snapshot.url,
                            routing_mode=mods.models.RoutingMode.AUTOMATIC,
                            direct_target_id=None,
                            team_ids=(),
                        ),
                        actor,
                    )
                    self.assertFalse(res.success)
                    projection.delete_message = orig_del

                    creating = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert creating is not None
                    self.assertEqual(creating.state, mods.models.TicketState.CREATING)

                    # Recovery activates ticket AND atomically enqueues ADD_LABEL!
                    rec = await coordinator.recover_projection_cleanup(creating.ticket_id)
                    self.assertTrue(rec.success)
                    self.assertTrue(
                        await store.has_pending_outbox(
                            1, 77, 99, (mods.models.GitHubOutboxOperation.ADD_LABEL,)
                        )
                    )
                    await sync.drain_outbox_once()
                    self.assertTrue(client.snapshot.has_label("Discord Ticket"))

                    # ProjectionNotFound during edit atomically enqueues REMOVE_LABEL!
                    projection.missing_on_edit = True
                    await coordinator.claim(creating.ticket_id, mods.coordinator.TicketActor(102, True, False))
                    self.assertTrue(
                        await store.has_pending_outbox(
                            1, 77, 99, (mods.models.GitHubOutboxOperation.REMOVE_LABEL,)
                        )
                    )

                    # M1: Recreating while REMOVE_LABEL is pending cancels REMOVE_LABEL and queues ADD_LABEL!
                    projection.missing_on_edit = False
                    recreate = await coordinator.create_ticket(
                        mods.coordinator.TicketRequest(
                            guild_id=1,
                            pr_url=client.snapshot.url,
                            routing_mode=mods.models.RoutingMode.AUTOMATIC,
                            direct_target_id=None,
                            team_ids=(),
                        ),
                        actor,
                    )
                    self.assertTrue(recreate.success)
                    self.assertFalse(
                        await store.has_pending_outbox(
                            1, 77, 99, (mods.models.GitHubOutboxOperation.REMOVE_LABEL,)
                        )
                    )
                    self.assertTrue(
                        await store.has_pending_outbox(
                            1, 77, 99, (mods.models.GitHubOutboxOperation.ADD_LABEL,)
                        )
                    )
                finally:
                    store.close()

    async def test_m2_m3_m4_m5_m6_m10_m11_regressions(self):
        now = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, coordinator, sync, _support, _clock = await self._make_env(
                    mods, Path(tmp), now, guilds=(1, 2)
                )
                try:
                    # M10: PR title brackets & markdown escaped in embed title.
                    rendered = mods.presentation.ticket_embed(
                        title="Fix [click](https://evil.test) **now**",
                        url=client.snapshot.url,
                        author_mention="<@101>",
                        status=mods.presentation.TicketStatus("Status", 0),
                    )
                    self.assertIn(r"\[click\](https://evil.test) \*\*now\*\*", rendered.title)

                    # M5: Recycled GitHub login never matches a profile bound to a different github_user_id.
                    self.assertIsNone(
                        await store.find_profile_by_github_user(
                            1, github_user_id=99999, github_login="DevA"
                        )
                    )

                    # M4: A PR shared by two servers updates only on the active server.
                    client.bump_pr(labels=("Discord Ticket",))
                    store.runtime_guild_id = 2
                    await sync.poll_labeled_pull_requests_once()
                    self.assertIsNone(await store.get_active_ticket_by_pr(1, 77, 99))
                    store.runtime_guild_id = 1
                    await sync.poll_labeled_pull_requests_once()
                    t1 = await store.get_active_ticket_by_pr(1, 77, 99)
                    t2 = await store.get_active_ticket_by_pr(2, 77, 99)
                    assert t1 is not None and t2 is not None
                    client.bump_pr(title="Shared PR updated")
                    await sync.poll_active_tickets_once()
                    self.assertEqual((await store.get_ticket(t1.ticket_id)).pr_title, "Shared PR updated")
                    self.assertEqual((await store.get_ticket(t2.ticket_id)).pr_title, t2.pr_title)
                    store.runtime_guild_id = 2
                    await sync.poll_active_tickets_once()
                    self.assertEqual((await store.get_ticket(t2.ticket_id)).pr_title, "Shared PR updated")
                    store.runtime_guild_id = 1

                    # M2: GitHub dropping requested_teams after a comment review preserves ticket teams!
                    client.bump_pr(requested_teams=())
                    await sync.poll_active_tickets_once()
                    self.assertEqual((await store.get_ticket(t1.ticket_id)).team_ids, (50,))

                    # Explicit review_request_removed timeline event DOES remove the team.
                    client.timeline.append(
                        gh.TimelineEvent(
                            kind="review_request_removed",
                            actor=None,
                            occurred_at=now + timedelta(minutes=2),
                            event_id="rm-team-50",
                            team=client.org_teams[1],
                        )
                    )
                    await sync.poll_active_tickets_once()
                    self.assertEqual((await store.get_ticket(t1.ticket_id)).team_ids, ())

                    # M11: Re-adding a team later grants full volunteer window.
                    client.bump_pr(requested_teams=(client.org_teams[1],))
                    await sync.poll_active_tickets_once()
                    refreshed = await store.get_ticket(t1.ticket_id)
                    assert refreshed is not None and refreshed.next_action_at is not None
                    self.assertGreaterEqual(refreshed.next_action_at, now + timedelta(seconds=7200))

                    # M3: Label removal detected even via timeline fallback PR fetch!
                    client.snapshot = replace(client.snapshot, labels=())
                    client.timeline.append(
                        gh.TimelineEvent(
                            kind="reviewed",
                            actor=gh.GitHubUser(999, "Other"),
                            occurred_at=now + timedelta(minutes=3),
                            event_id="note-1",
                            review_state="commented",
                        )
                    )
                    await sync.poll_active_tickets_once()
                    self.assertIsNone(await store.get_active_ticket_by_pr(1, 77, 99))
                    self.assertIsNotNone(await store.get_active_ticket_by_pr(2, 77, 99))
                    store.runtime_guild_id = 2
                    await sync.poll_active_tickets_once()
                    self.assertIsNone(await store.get_active_ticket_by_pr(2, 77, 99))
                finally:
                    store.close()

    async def test_m9_unchanged_username_toggles_pings(self):
        now = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp)
            with isolated_githubtickets_modules(data_path) as mods:
                store = mods.store.GitHubTicketsStore(data_path / "tickets.sqlite")
                store.open()
                try:
                    await store.initialize()
                    saved = await store.save_profile(
                        guild_id=1,
                        user_id=101,
                        github_user_id=801,
                        github_username="DevA",
                        automatic_pings=True,
                        updated_at=now,
                        github_verified=True,
                    )
                    modal = mods.dashboard.EditProfileModal(
                        store,
                        FakeSupport(),
                        guild_id=1,
                        profile=saved,
                        actor_factory=lambda _i: mods.coordinator.TicketActor(101, True, False),
                        clock=lambda: now,
                    )
                    modal.ping_preferences.values = [
                        "notify_pr_reviews",
                        "notify_pr_review_comments",
                        "notify_author_pushes",
                    ]
                    interaction = SimpleNamespace(
                        user=SimpleNamespace(id=101),
                        guild_id=1,
                        response=mock.AsyncMock(),
                        followup=SimpleNamespace(send=mock.AsyncMock()),
                    )
                    await modal.on_submit(interaction)
                    updated = await store.get_profile(1, 101)
                    assert updated is not None
                    self.assertFalse(updated.automatic_pings)
                    self.assertEqual(updated.github_user_id, 801)
                    self.assertTrue(updated.github_verified)
                finally:
                    store.close()

    async def test_token_updates_reload_the_github_runtime_and_the_relay(self):
        with tempfile.TemporaryDirectory() as tmp:
            data_path = Path(tmp)
            with isolated_githubtickets_modules(data_path) as mods:
                # M12: on_red_api_tokens_update attaches runtime and starts sync loops.
                pem = _generate_rsa_pem()
                (data_path / "secrets").mkdir(parents=True, exist_ok=True)
                (data_path / "secrets" / "github-app.pem").write_bytes(pem)
                tokens = {
                    "organization": "GTNewHorizons",
                    "app_id": "123",
                    "installation_id": "456",
                }

                relay_tokens = {}

                class BotWithTokens:
                    guilds = ()

                    async def get_shared_api_tokens(self, service):
                        return dict(
                            {"githubtickets": tokens, "githubrelay": relay_tokens}[service]
                        )

                cog = mods.githubtickets.GitHubTickets(BotWithTokens(), FakeSupport())
                cog.store.runtime_guild_id = 1
                cog.store.open()
                await cog.store.initialize()
                try:
                    await cog.on_red_api_tokens_update("githubtickets", tokens)
                    self.assertIsNotNone(cog._github_client)
                    self.assertIsNotNone(cog._github_sync)
                    self.assertTrue(bool(cog._github_sync._tasks))
                    self.assertIsNone(cog._github_relay)

                    # Relay settings start and stop only the relay.
                    sync_service = cog._github_sync
                    with mock.patch.object(mods.github_relay.GitHubRelay, "_run") as run:
                        relay_tokens.update(url="https://relay.test", token="secret")
                        await cog.on_red_api_tokens_update("githubrelay", relay_tokens)
                        first = cog._github_relay
                        self.assertIsNotNone(first)
                        await cog.on_red_api_tokens_update("githubrelay", relay_tokens)
                        self.assertIsNot(cog._github_relay, first)
                        await cog.on_red_api_tokens_update("githubtickets", tokens)
                        self.assertIsNotNone(cog._github_relay)
                        self.assertIsNot(cog._github_sync, sync_service)
                        sync_service = cog._github_sync
                        self.assertEqual(run.call_count, 3)
                        relay_tokens["url"] = "http://relay.test"
                        await cog.on_red_api_tokens_update("githubrelay", relay_tokens)
                        self.assertIsNone(cog._github_relay)
                        self.assertEqual(len(cog.support.global_errors), 1)
                        relay_tokens.clear()
                        await cog.on_red_api_tokens_update("githubrelay", relay_tokens)
                        self.assertIsNone(cog._github_relay)
                    self.assertIs(cog._github_sync, sync_service)
                finally:
                    await cog.cog_unload()

    async def test_archived_repo_403_failed_outbox_scoping_and_team_rerequest(self):
        now = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, coordinator, sync, support, clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    # Blocker 1: archived repository 403 is permanent, NOT a client-wide rate limit.
                    archived_err = gh._response_error(
                        "remove label",
                        403,
                        {},
                        now,
                        error_payload={"message": "Repository was archived so is read-only."},
                    )
                    self.assertFalse(archived_err.rate_limited)
                    self.assertFalse(archived_err.retryable)

                    # Blocker 2: failed REQUEST_TEAMS (422) does NOT block label removal or a second ticket.
                    client.scripted_errors["request_teams"] = [
                        gh.GitHubRequestError("request team reviewers", 422, retryable=False)
                    ]
                    client.bump_pr(requested_teams=())
                    actor = mods.coordinator.TicketActor(101, True, True)
                    created = await coordinator.create_ticket(
                        mods.coordinator.TicketRequest(
                            guild_id=1,
                            pr_url=client.snapshot.url,
                            routing_mode=mods.models.RoutingMode.AUTOMATIC,
                            direct_target_id=None,
                            team_ids=(50,),
                        ),
                        actor,
                    )
                    self.assertTrue(created.success)
                    await sync.drain_outbox_once()
                    self.assertEqual(len(support.operational_errors), 1)
                    self.assertTrue(client.snapshot.has_label("Discord Ticket"))

                    # Removing Discord Ticket on GitHub MUST still close the ticket!
                    client.bump_pr(labels=())
                    await sync.poll_active_tickets_once()
                    self.assertIsNone(await store.get_active_ticket_by_pr(1, 77, 99))

                    # Second ticket on same PR has no stale failed REQUEST_TEAMS row blocking it!
                    self.assertFalse(
                        await store.has_pending_outbox(
                            1, 77, 99, (mods.models.GitHubOutboxOperation.REQUEST_TEAMS,),
                            include_failed=True,
                        )
                    )

                    # Failed ADD_ASSIGNEE does NOT block later GitHub assignment to DevB!
                    client.bump_pr(labels=("Discord Ticket",), requested_teams=(client.org_teams[1],))
                    clock[0] += timedelta(minutes=5)
                    await sync.poll_labeled_pull_requests_once()
                    ticket2 = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket2 is not None
                    await store.enqueue_outbox(
                        guild_id=1,
                        repository_id=77,
                        pr_number=99,
                        repository_full_name=client.snapshot.repository_full_name,
                        operation=mods.models.GitHubOutboxOperation.ADD_ASSIGNEE,
                        payload="DevA",
                        now=clock[0],
                    )
                    client.scripted_errors["add_assignee"] = [
                        gh.GitHubRequestError("add assignee", 422, retryable=False)
                    ]
                    await sync.drain_outbox_once()
                    client.bump_pr(assignees=(gh.GitHubUser(802, "DevB"),))
                    await sync.poll_active_tickets_once()
                    claimed = await store.get_ticket(ticket2.ticket_id)
                    assert claimed is not None
                    self.assertEqual([r.user_id for r in claimed.assigned], [102])

                    # Medium 3: team removed -> re-requested -> member reviews (dropped from requested_teams) -> KEPT!
                    client.bump_pr(requested_teams=())
                    client.timeline.append(
                        gh.TimelineEvent(
                            kind="review_request_removed",
                            actor=None,
                            occurred_at=clock[0] + timedelta(minutes=1),
                            event_id="rm-old-50",
                            team=client.org_teams[1],
                        )
                    )
                    await sync.poll_active_tickets_once()
                    self.assertEqual((await store.get_ticket(ticket2.ticket_id)).team_ids, ())

                    client.bump_pr(requested_teams=(client.org_teams[1],))
                    await sync.poll_active_tickets_once()
                    self.assertEqual((await store.get_ticket(ticket2.ticket_id)).team_ids, (50,))

                    client.bump_pr(requested_teams=())
                    await sync.poll_active_tickets_once()
                    self.assertEqual((await store.get_ticket(ticket2.ticket_id)).team_ids, (50,))
                finally:
                    store.close()

    async def test_astra_high_fixes_private_pr_404_outbox_revalidate_and_review_cursor(self):
        now = datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, coordinator, sync, _support, clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    # #1: Private PR is rejected by /newticket and discovery.
                    client.bump_pr(is_public=False, labels=("Discord Ticket",))
                    res = await coordinator.create_ticket(
                        mods.coordinator.TicketRequest(
                            guild_id=1,
                            pr_url=client.snapshot.url,
                            routing_mode=mods.models.RoutingMode.NONE,
                            direct_target_id=None,
                            team_ids=(),
                        ),
                        mods.coordinator.TicketActor(101, True, True),
                    )
                    self.assertFalse(res.success)
                    await sync.poll_labeled_pull_requests_once()
                    self.assertIsNone(await store.get_active_ticket_by_pr(1, 77, 99))

                    # Make PR public again and discover -> #11 post-creation review claimed too.
                    client.bump_pr(is_public=True, labels=("Discord Ticket",))
                    await sync.poll_labeled_pull_requests_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None

                    # #7: HTTP 404 on active PR keeps ticket intact instead of deleting it.
                    orig_get = client.get_pull_request
                    client.get_pull_request = mock.AsyncMock(
                        return_value=gh.ConditionalResult(True, None, None)
                    )
                    await sync.poll_active_tickets_once()
                    self.assertIsNotNone(await store.get_active_ticket_by_pr(1, 77, 99))
                    client.get_pull_request = orig_get

                    # #6: Approval during pending REMOVE_ASSIGNEE is NOT consumed & lost.
                    await coordinator.claim(
                        ticket.ticket_id, mods.coordinator.TicketActor(101, True, False)
                    )
                    await sync.drain_outbox_once()
                    await coordinator.unassign(
                        ticket.ticket_id, mods.coordinator.TicketActor(101, True, False)
                    )
                    client.timeline.append(
                        gh.TimelineEvent(
                            kind="reviewed",
                            actor=gh.GitHubUser(802, "DevB"),
                            occurred_at=clock[0] + timedelta(seconds=5),
                            event_id="rev-during-unassign",
                            review_state="approved",
                        )
                    )
                    await sync.poll_active_tickets_once()
                    self.assertEqual((await store.get_ticket(ticket.ticket_id)).state, mods.models.TicketState.OPEN)
                    await sync.drain_outbox_once()
                    await sync.poll_active_tickets_once()
                    claimed = await store.get_ticket(ticket.ticket_id)
                    assert claimed is not None
                    self.assertEqual([r.user_id for r in claimed.assigned], [102])

                    # #3: Outbox skips rows deleted by finish cleanup mid-batch.
                    item = await store.enqueue_outbox(
                        guild_id=1, repository_id=77, pr_number=99,
                        repository_full_name=client.snapshot.repository_full_name,
                        operation=mods.models.GitHubOutboxOperation.REQUEST_TEAMS,
                        payload=["ae2-review"], now=clock[0],
                    )
                    await store.complete_outbox(item.outbox_id)
                    calls_before = len(client.calls)
                    await sync._process_outbox_item(item)
                    self.assertEqual(len(client.calls), calls_before)
                finally:
                    store.close()

    async def test_astra_medium_fixes_chronological_claim_redaction_and_empty_perms(self):
        now = datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, coordinator, sync, _support, clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    # The early approval claims the ticket and the later assignee joins it
                    client.bump_pr(labels=("Discord Ticket",))
                    await sync.poll_labeled_pull_requests_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    client.bump_pr(assignees=(gh.GitHubUser(802, "DevB"),))
                    client.timeline.extend(
                        (
                            gh.TimelineEvent(
                                kind="reviewed",
                                actor=gh.GitHubUser(801, "DevA"),
                                occurred_at=clock[0] + timedelta(seconds=5),
                                event_id="rev-early-a",
                                review_state="approved",
                            ),
                            gh.TimelineEvent(
                                kind="assigned",
                                actor=gh.GitHubUser(802, "DevB"),
                                occurred_at=clock[0] + timedelta(seconds=10),
                                event_id="asg-late-b",
                            ),
                        )
                    )
                    await sync.poll_active_tickets_once()
                    self.assertEqual([r.user_id for r in (await store.get_ticket(ticket.ticket_id)).assigned], [101, 102])

                    # #5 + #15: Atomic claim outbox tracks actor_user_id and redacts even after profile clear.
                    await store.delete_profile(1, 101)
                    await store.redact_user(101, protection_until_by_guild={1: clock[0]}, updated_at=clock[0])
                    self.assertEqual(await store.list_due_outbox(clock[0] + timedelta(seconds=1)), ())

                    # #13: verify_installation rejects missing/empty permissions metadata.
                    class EmptyPermsSession:
                        def request(self, _method, url, **_kwargs):
                            class _Resp:
                                status = 201 if url.endswith("/access_tokens") else 200
                                headers = {}

                                async def json(self, content_type=None):
                                    del content_type
                                    return {"token": "t", "expires_at": "2026-12-22T17:00:00Z"}

                                async def __aenter__(self):
                                    return self

                                async def __aexit__(self, *args):
                                    return False

                            return _Resp()

                    bad_client = gh.GitHubAppClient(
                        gh.GitHubAppCredentials("GTNewHorizons", 1, 2, _generate_rsa_pem()),
                        session=EmptyPermsSession(),
                        clock=lambda: now,
                    )
                    with self.assertRaises(gh.GitHubRequestError):
                        await bad_client.verify_installation()
                finally:
                    store.close()

    def _seed_v3_db(self, db_path: Path, mods, now: datetime) -> None:
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            for migration in mods.store.MIGRATIONS[:3]:
                migration(conn)
            conn.execute("PRAGMA user_version = 3")
            conn.execute(
                """
                INSERT INTO profiles (
                    guild_id, user_id, github_user_id, github_username,
                    automatic_pings, updated_at
                ) VALUES (1, 101, 801, 'DevA', 1, ?)
                """,
                (now.isoformat(),),
            )
            conn.execute(
                """
                INSERT INTO github_pr_sync (
                    guild_id, repository_id, pr_number, pr_etag, timeline_etag,
                    timeline_page, last_timeline_at, last_event_ids,
                    observed_assignee_ids, updated_at
                ) VALUES (1, 77, 99, '"e"', '"t"', 1, ?, '[]', '[]', ?)
                """,
                (now.isoformat(), now.isoformat()),
            )
            conn.commit()
        finally:
            conn.close()

    def _assert_profile_pings(self, profile, *, auto: bool, reviews: bool, comments: bool, pushes: bool) -> None:
        assert profile is not None
        self.assertEqual(
            (
                profile.automatic_pings,
                profile.notify_pr_reviews,
                profile.notify_pr_review_comments,
                profile.notify_author_pushes,
            ),
            (auto, reviews, comments, pushes),
        )

    async def test_v3_to_v4_migration_and_ping_preference_cache_roundtrip(self):
        now = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                db_path = Path(tmp) / "v3.sqlite"
                self._seed_v3_db(db_path, mods, now)

                store = mods.store.GitHubTicketsStore(db_path)
                store.open()
                await store.initialize()
                try:
                    self._assert_profile_pings(
                        await store.get_profile(1, 101),
                        auto=True,
                        reviews=True,
                        comments=True,
                        pushes=True,
                    )
                    await store.save_profile(
                        guild_id=1,
                        user_id=101,
                        github_user_id=801,
                        github_username="DevA",
                        automatic_pings=False,
                        notify_pr_reviews=True,
                        notify_pr_review_comments=False,
                        notify_author_pushes=False,
                        updated_at=now + timedelta(seconds=10),
                    )
                    self._assert_profile_pings(
                        await store.get_profile(1, 101),
                        auto=False,
                        reviews=True,
                        comments=False,
                        pushes=False,
                    )
                finally:
                    store.close()

                reopened = mods.store.GitHubTicketsStore(db_path)
                reopened.open()
                await reopened.initialize()
                try:
                    self._assert_profile_pings(
                        await reopened.get_profile(1, 101),
                        auto=False,
                        reviews=True,
                        comments=False,
                        pushes=False,
                    )
                    sync_state = await reopened.get_pr_sync_state(1, 77, 99)
                    assert sync_state is not None
                    self.assertIsNone(sync_state.last_head_sha)
                    self.assertEqual(sync_state.notified_review_ids, ())
                finally:
                    reopened.close()

    def test_github_app_decoders_bot_head_sha_review_url_and_force_push(self):
        now = datetime(2026, 12, 22, 19, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                self.assertTrue(gh._decode_user({"id": 1, "login": "ci", "type": "Bot"}).is_bot)
                self.assertTrue(
                    gh._decode_user({"id": 2, "login": "dependabot[bot]", "type": "User"}).is_bot
                )
                self.assertFalse(gh._decode_user({"id": 3, "login": "DevA", "type": "User"}).is_bot)
                decoded_pr = gh._decode_pull_request_snapshot(
                    {
                        "id": 100,
                        "number": 99,
                        "title": "PR",
                        "html_url": "https://github.com/GTNewHorizons/Repo/pull/99",
                        "state": "open",
                        "user": {"id": 803, "login": "AuthorDev", "type": "User"},
                        "updated_at": now.isoformat(),
                        "base": {"repo": {"id": 77, "full_name": "GTNewHorizons/Repo"}},
                        "head": {"sha": "abc123"},
                        "requested_reviewers": [
                            {"id": 801, "login": "DevA", "type": "User"},
                            {"id": 999, "login": "bot[bot]", "type": "Bot"},
                        ],
                    }
                )
                self.assertEqual(decoded_pr.head_sha, "abc123")
                self.assertEqual(
                    [(u.user_id, u.login, u.is_bot) for u in decoded_pr.requested_reviewers],
                    [(801, "DevA", False), (999, "bot[bot]", True)],
                )
                decoded_review = gh._decode_timeline_event(
                    {
                        "event": "reviewed",
                        "id": 9001,
                        "user": {"id": 801, "login": "DevA", "type": "User"},
                        "state": "APPROVED",
                        "submitted_at": now.isoformat(),
                        "html_url": "https://github.com/org/repo/pull/99#pullrequestreview-9001",
                    }
                )
                assert decoded_review is not None
                self.assertEqual(
                    decoded_review.html_url,
                    "https://github.com/org/repo/pull/99#pullrequestreview-9001",
                )
                decoded_fp = gh._decode_timeline_event(
                    {
                        "event": "head_ref_force_pushed",
                        "id": 9002,
                        "actor": {"id": 803, "login": "AuthorDev", "type": "User"},
                        "created_at": now.isoformat(),
                    }
                )
                assert decoded_fp is not None
                self.assertEqual(decoded_fp.kind, "head_ref_force_pushed")

    async def test_pr_review_activity_pings_routing_filtering_collapsing_and_cursor_pause(self):
        now = datetime(2026, 12, 22, 19, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                pings: list[tuple[int, int, str]] = []

                async def capture_ping(thread_id: int, target_id: int, content: str):
                    pings.append((thread_id, target_id, content))

                store, client, coordinator, sync, _support, clock = await self._make_env(
                    mods, Path(tmp), now
                )
                sync._send_activity_ping = capture_ping
                try:
                    # Link PR author (103 / 803) while 101 creates the ticket via /newticket.
                    await store.save_profile(
                        guild_id=1,
                        user_id=103,
                        github_user_id=803,
                        github_username="AuthorDev",
                        automatic_pings=False,
                        notify_pr_reviews=True,
                        notify_pr_review_comments=True,
                        notify_author_pushes=True,
                        updated_at=now,
                    )
                    res = await coordinator.create_ticket(
                        mods.coordinator.TicketRequest(
                            guild_id=1,
                            pr_url=client.snapshot.url,
                            routing_mode=mods.models.RoutingMode.NONE,
                            direct_target_id=None,
                            team_ids=(),
                        ),
                        mods.coordinator.TicketActor(101, True, False),
                    )
                    self.assertTrue(res.success)
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    await sync.drain_outbox_once()

                    # Bot approval (skipped), self-review (skipped), two DevB comments (collapsed),
                    # and DevA comment + changes_requested (collapsed to changes_requested).
                    client.timeline.extend(
                        (
                            gh.TimelineEvent("reviewed", gh.GitHubUser(999, "coderabbitai[bot]", is_bot=True), clock[0] + timedelta(seconds=1), "rev-bot", "approved"),
                            gh.TimelineEvent("reviewed", gh.GitHubUser(803, "AuthorDev"), clock[0] + timedelta(seconds=2), "rev-self", "commented"),
                            gh.TimelineEvent("reviewed", gh.GitHubUser(802, "DevB"), clock[0] + timedelta(seconds=3), "rev-b-c1", "commented"),
                            gh.TimelineEvent("reviewed", gh.GitHubUser(802, "DevB"), clock[0] + timedelta(seconds=4), "rev-b-c2", "commented", html_url="https://github.com/org/repo/pull/99#pullrequestreview-b2"),
                            gh.TimelineEvent("reviewed", gh.GitHubUser(801, "DevA"), clock[0] + timedelta(seconds=5), "rev-a-c1", "commented"),
                            gh.TimelineEvent("reviewed", gh.GitHubUser(801, "DevA"), clock[0] + timedelta(seconds=6), "rev-a-cr", "changes_requested", html_url="https://github.com/org/repo/pull/99#pullrequestreview-acr"),
                        )
                    )
                    await sync.poll_active_tickets_once()
                    self.assertEqual(len(pings), 2)
                    self.assertEqual(pings[0][1], 103)
                    self.assertIn("DevB", pings[0][2])
                    self.assertIn("review with comments", pings[0][2])
                    self.assertIn("pullrequestreview-b2", pings[0][2])
                    self.assertEqual(pings[1][1], 103)
                    self.assertIn("DevA", pings[1][2])
                    self.assertIn("requested changes", pings[1][2])
                    self.assertIn("pullrequestreview-acr", pings[1][2])

                    # Author opts out of review comments but keeps approvals/change requests.
                    await store.save_profile(
                        guild_id=1,
                        user_id=103,
                        github_user_id=803,
                        github_username="AuthorDev",
                        automatic_pings=False,
                        notify_pr_reviews=True,
                        notify_pr_review_comments=False,
                        notify_author_pushes=True,
                        updated_at=clock[0] + timedelta(seconds=10),
                    )
                    client.timeline.append(
                        gh.TimelineEvent("reviewed", gh.GitHubUser(802, "DevB"), clock[0] + timedelta(seconds=11), "rev-b-optout-comment", "commented")
                    )
                    await sync.poll_active_tickets_once()
                    self.assertEqual(len(pings), 3)
                    self.assertIsNone(pings[2][1])
                    self.assertIn("by AuthorDev (pings disabled)", pings[2][2])

                    # Pending REMOVE_ASSIGNEE pauses assignment cursor, yet approval pings ONCE.
                    await coordinator.unassign(
                        ticket.ticket_id, mods.coordinator.TicketActor(101, True, False)
                    )
                    client.timeline.append(
                        gh.TimelineEvent("reviewed", gh.GitHubUser(802, "DevB"), clock[0] + timedelta(seconds=20), "rev-b-during-pending", "approved")
                    )
                    await sync.poll_active_tickets_once()
                    self.assertEqual(len(pings), 4)
                    self.assertIn("approved", pings[3][2])
                    await sync.drain_outbox_once()
                    await sync.poll_active_tickets_once()
                    self.assertEqual(len(pings), 4)
                finally:
                    store.close()

    async def test_author_push_and_force_push_pings_claimed_reviewer(self):
        now = datetime(2026, 12, 22, 20, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                pings: list[tuple[int, int, str]] = []

                async def capture_ping(thread_id: int, target_id: int, content: str):
                    pings.append((thread_id, target_id, content))

                store, client, coordinator, sync, _support, clock = await self._make_env(
                    mods, Path(tmp), now
                )
                sync._send_activity_ping = capture_ping
                try:
                    # Initial discovery seeds last_head_sha without pinging.
                    client.bump_pr(labels=("Discord Ticket",), head_sha="sha1111")
                    await sync.poll_labeled_pull_requests_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    self.assertEqual(pings, [])

                    # Unclaimed ticket head change advances baseline without pinging.
                    client.bump_pr(head_sha="sha2222")
                    await sync.poll_active_tickets_once()
                    self.assertEqual(pings, [])

                    # DevA claims ticket; author pushes -> DevA gets pinged once.
                    await coordinator.claim(
                        ticket.ticket_id, mods.coordinator.TicketActor(101, True, False)
                    )
                    await sync.drain_outbox_once()
                    client.push("sha3333", clock[0])
                    await sync.poll_active_tickets_once()
                    self.assertEqual(len(pings), 1)
                    self.assertEqual(pings[0][1], 101)
                    self.assertIn("commits/sha3333", pings[0][2])
                    self.assertIn("New commits were pushed", pings[0][2])

                    # Re-polling same head_sha does not double-ping.
                    await sync.poll_active_tickets_once()
                    self.assertEqual(len(pings), 1)

                    # Force-push by author pings with force-push message.
                    client.bump_pr(head_sha="sha4444")
                    client.timeline.append(
                        gh.TimelineEvent(
                            kind="head_ref_force_pushed",
                            actor=gh.GitHubUser(803, "AuthorDev"),
                            occurred_at=clock[0] + timedelta(seconds=10),
                            event_id="fp-author",
                        )
                    )
                    await sync.poll_active_tickets_once()
                    self.assertEqual(len(pings), 2)
                    self.assertIn("force-pushed", pings[1][2])
                    self.assertIn("commits/sha4444", pings[1][2])

                    # Reviewer self-force-push is skipped.
                    client.bump_pr(head_sha="sha5555")
                    client.timeline.append(
                        gh.TimelineEvent(
                            kind="head_ref_force_pushed",
                            actor=gh.GitHubUser(801, "DevA"),
                            occurred_at=clock[0] + timedelta(seconds=20),
                            event_id="fp-self",
                        )
                    )
                    await sync.poll_active_tickets_once()
                    self.assertEqual(len(pings), 2)

                    # Opted-out reviewer is named without a ping.
                    await store.save_profile(
                        guild_id=1,
                        user_id=101,
                        github_user_id=801,
                        github_username="DevA",
                        automatic_pings=True,
                        notify_pr_reviews=True,
                        notify_pr_review_comments=True,
                        notify_author_pushes=False,
                        updated_at=clock[0] + timedelta(seconds=30),
                    )
                    client.push("sha6666", clock[0])
                    await sync.poll_active_tickets_once()
                    self.assertEqual(len(pings), 3)
                    self.assertIsNone(pings[2][1])
                    self.assertIn("reviewed by DevA (pings disabled)", pings[2][2])
                finally:
                    store.close()

    async def test_pre_creation_reviews_claim_on_discovery_without_reclaim_or_stale_ping(self):
        now = datetime(2026, 12, 23, 2, 14, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                pings: list[tuple[int, int, str]] = []

                async def capture_ping(thread_id: int, target_id: int, content: str):
                    pings.append((thread_id, target_id, content))

                store, client, coordinator, sync, _support, clock = await self._make_env(
                    mods, Path(tmp), now
                )
                sync._send_activity_ping = capture_ping
                try:
                    await store.save_profile(
                        guild_id=1,
                        user_id=103,
                        github_user_id=803,
                        github_username="AuthorDev",
                        automatic_pings=False,
                        notify_pr_reviews=True,
                        notify_pr_review_comments=True,
                        updated_at=now,
                    )
                    client.timeline.extend(
                        (
                            gh.TimelineEvent(
                                kind="reviewed",
                                actor=gh.GitHubUser(801, "DevA"),
                                occurred_at=now - timedelta(days=10),
                                event_id="pre-cr-a",
                                review_state="changes_requested",
                            ),
                            gh.TimelineEvent(
                                kind="reviewed",
                                actor=gh.GitHubUser(802, "DevB"),
                                occurred_at=now - timedelta(days=5),
                                event_id="pre-app-b",
                                review_state="approved",
                            ),
                        )
                    )
                    client.bump_pr(labels=("Discord Ticket",))
                    await sync.poll_labeled_pull_requests_once()

                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    self.assertEqual(ticket.state, mods.models.TicketState.CLAIMED)
                    self.assertEqual([r.user_id for r in ticket.assigned], [101])
                    self.assertEqual(pings, [])

                    await sync.drain_outbox_once()
                    self.assertIn(("add_assignee", "DevA"), client.calls)
                    client.bump_pr(assignees=(gh.GitHubUser(801, "DevA"),))
                    await sync.poll_active_tickets_once()

                    # Unassigning DevA must leave the ticket OPEN and never re-claim old pre-creation reviews.
                    res = await coordinator.unassign(
                        ticket.ticket_id, mods.coordinator.TicketActor(101, True, False)
                    )
                    self.assertTrue(res.success)
                    await sync.drain_outbox_once()
                    client.bump_pr(assignees=())
                    client.timeline.append(
                        gh.TimelineEvent(
                            kind="unassigned",
                            actor=gh.GitHubUser(801, "DevA"),
                            occurred_at=now + timedelta(minutes=1),
                            event_id="unasg-a",
                        )
                    )
                    await sync.poll_active_tickets_once()
                    after_unassign = await store.get_ticket(ticket.ticket_id)
                    assert after_unassign is not None
                    self.assertEqual(after_unassign.state, mods.models.TicketState.OPEN)
                    self.assertFalse(after_unassign.assigned)
                finally:
                    store.close()

    async def test_pre_creation_reviews_newticket_and_decline_exclusion(self):
        now = datetime(2026, 12, 23, 2, 14, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, coordinator, sync, _support, _clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    client.timeline.extend(
                        (
                            gh.TimelineEvent(
                                kind="reviewed",
                                actor=gh.GitHubUser(801, "DevA"),
                                occurred_at=now - timedelta(days=7),
                                event_id="pre-cr-a",
                                review_state="changes_requested",
                            ),
                            gh.TimelineEvent(
                                kind="reviewed",
                                actor=gh.GitHubUser(802, "DevB"),
                                occurred_at=now - timedelta(days=6),
                                event_id="pre-app-b",
                                review_state="approved",
                            ),
                        )
                    )
                    res = await coordinator.create_ticket(
                        mods.coordinator.TicketRequest(
                            guild_id=1,
                            pr_url=client.snapshot.url,
                            routing_mode=mods.models.RoutingMode.NONE,
                            direct_target_id=None,
                            team_ids=(),
                        ),
                        mods.coordinator.TicketActor(103, True, False),
                    )
                    self.assertTrue(res.success)
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    await coordinator.decline(
                        ticket.ticket_id, mods.coordinator.TicketActor(101, True, False)
                    )
                    await sync.poll_active_tickets_once()
                    claimed = await store.get_ticket(ticket.ticket_id)
                    assert claimed is not None
                    self.assertEqual(claimed.state, mods.models.TicketState.CLAIMED)
                    self.assertEqual([r.user_id for r in claimed.assigned], [102])
                finally:
                    store.close()

    async def test_pre_creation_reviews_skip_dismissed_and_unassigned(self):
        now = datetime(2026, 12, 23, 2, 14, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, _coordinator, sync, _support, _clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    client.timeline.extend(
                        (
                            gh.TimelineEvent(
                                kind="reviewed",
                                actor=gh.GitHubUser(801, "DevA"),
                                occurred_at=now - timedelta(days=12),
                                event_id="pre-dismissed",
                                review_state="dismissed",
                            ),
                            gh.TimelineEvent(
                                kind="reviewed",
                                actor=gh.GitHubUser(802, "DevB"),
                                occurred_at=now - timedelta(days=10),
                                event_id="pre-unassigned-cr",
                                review_state="changes_requested",
                            ),
                            gh.TimelineEvent(
                                kind="unassigned",
                                actor=gh.GitHubUser(802, "DevB"),
                                occurred_at=now - timedelta(days=9),
                                event_id="pre-unasg",
                            ),
                        )
                    )
                    client.bump_pr(labels=("Discord Ticket",))
                    await sync.poll_labeled_pull_requests_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    self.assertEqual(ticket.state, mods.models.TicketState.OPEN)
                    self.assertFalse(ticket.assigned)
                finally:
                    store.close()

    async def test_pre_creation_review_yields_to_existing_assignee_and_retries_timeline(self):
        now = datetime(2026, 12, 23, 2, 14, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, _coordinator, sync, _support, _clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    client.timeline.extend(
                        (
                            gh.TimelineEvent(
                                kind="reviewed",
                                actor=gh.GitHubUser(801, "DevA"),
                                occurred_at=now - timedelta(days=10),
                                event_id="pre-cr-a",
                                review_state="changes_requested",
                            ),
                            gh.TimelineEvent(
                                kind="assigned",
                                actor=gh.GitHubUser(802, "DevB"),
                                occurred_at=now - timedelta(days=2),
                                event_id="pre-asg-b",
                            ),
                        )
                    )
                    client.bump_pr(
                        labels=("Discord Ticket",),
                        assignees=(gh.GitHubUser(802, "DevB"),),
                    )
                    await sync.poll_labeled_pull_requests_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    self.assertEqual(ticket.state, mods.models.TicketState.CLAIMED)
                    self.assertEqual([r.user_id for r in ticket.assigned], [102])
                finally:
                    store.close()

        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, _coordinator, sync, _support, _clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    client.timeline.append(
                        gh.TimelineEvent(
                            kind="reviewed",
                            actor=gh.GitHubUser(801, "DevA"),
                            occurred_at=now - timedelta(days=10),
                            event_id="pre-cr-a",
                            review_state="changes_requested",
                        )
                    )
                    orig_list_timeline = client.list_issue_timeline
                    failed_once = {"done": False}

                    async def flaky_timeline(*args, **kwargs):
                        if not failed_once["done"]:
                            failed_once["done"] = True
                            raise gh.GitHubRequestError("timeline", status=502, retryable=True)
                        return await orig_list_timeline(*args, **kwargs)

                    client.list_issue_timeline = flaky_timeline
                    client.bump_pr(labels=("Discord Ticket",))
                    await sync.poll_labeled_pull_requests_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    self.assertEqual(ticket.state, mods.models.TicketState.OPEN)

                    await sync.poll_active_tickets_once()
                    ticket = await store.get_ticket(ticket.ticket_id)
                    assert ticket is not None
                    self.assertEqual(ticket.state, mods.models.TicketState.CLAIMED)
                    self.assertEqual([r.user_id for r in ticket.assigned], [101])
                finally:
                    store.close()

    async def test_review_ping_retry_respects_manual_unassignment(self):
        now = datetime(2026, 12, 23, 2, 14, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, coordinator, sync, _support, clock = await self._make_env(
                    mods, Path(tmp), now
                )
                fail_ping = {"fail": True}

                async def flaky_ping(_tid: int, _uid: int, _content: str):
                    if fail_ping["fail"]:
                        raise RuntimeError("transient discord error")

                sync._send_activity_ping = flaky_ping
                try:
                    await store.save_profile(
                        guild_id=1, user_id=103, github_user_id=803, github_username="AuthorDev",
                        automatic_pings=False, notify_pr_reviews=True,
                        notify_pr_review_comments=True, updated_at=now,
                    )
                    client.timeline.extend(
                        (
                            gh.TimelineEvent("reviewed", gh.GitHubUser(801, "DevA"), now - timedelta(days=5), "pre-a", "approved"),
                            gh.TimelineEvent("reviewed", gh.GitHubUser(802, "DevB"), now - timedelta(days=4), "pre-b", "approved"),
                            gh.TimelineEvent("reviewed", gh.GitHubUser(802, "DevB"), now + timedelta(seconds=1), "post-c", "commented"),
                        )
                    )
                    res = await coordinator.create_ticket(
                        mods.coordinator.TicketRequest(1, client.snapshot.url, mods.models.RoutingMode.NONE, None, ()),
                        mods.coordinator.TicketActor(103, True, False),
                    )
                    self.assertTrue(res.success)
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    clock[0] = now + timedelta(seconds=2)
                    await sync.poll_active_tickets_once()
                    self.assertEqual([r.user_id for r in (await store.get_ticket(ticket.ticket_id)).assigned], [102])

                    fail_ping["fail"] = False
                    clock[0] += timedelta(seconds=1)
                    removed = await coordinator.unassign(ticket.ticket_id, mods.coordinator.TicketActor(102, True, False))
                    self.assertTrue(removed.success)
                    await sync.drain_outbox_once()
                    await sync.poll_active_tickets_once()
                    self.assertEqual((await store.get_ticket(ticket.ticket_id)).state, mods.models.TicketState.OPEN)
                    # A new review can claim the ticket again after the manual removal.
                    clock[0] += timedelta(seconds=1)
                    client.timeline.append(
                        gh.TimelineEvent("reviewed", gh.GitHubUser(802, "DevB"), clock[0], "post-d", "commented")
                    )
                    await sync.poll_active_tickets_once()
                    self.assertIsNotNone((await store.get_ticket(ticket.ticket_id)).reviewer(102))
                finally:
                    store.close()

    async def test_manual_claim_before_initial_poll_consumes_historical_reviews(self):
        now = datetime(2026, 12, 23, 2, 14, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, coordinator, sync, _support, _clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    client.timeline.append(
                        gh.TimelineEvent("reviewed", gh.GitHubUser(802, "DevB"), now - timedelta(days=4), "pre-b", "approved")
                    )
                    await coordinator.create_ticket(
                        mods.coordinator.TicketRequest(1, client.snapshot.url, mods.models.RoutingMode.NONE, None, ()),
                        mods.coordinator.TicketActor(103, True, False),
                    )
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    await coordinator.claim(ticket.ticket_id, mods.coordinator.TicketActor(101, True, False))
                    await sync.poll_active_tickets_once()
                    await coordinator.unassign(ticket.ticket_id, mods.coordinator.TicketActor(101, True, False))
                    await sync.drain_outbox_once()
                    await sync.poll_active_tickets_once()
                    self.assertEqual((await store.get_ticket(ticket.ticket_id)).state, mods.models.TicketState.OPEN)
                finally:
                    store.close()

    async def test_active_sync_refreshes_modified_pr_after_assignee_removal(self):
        now = datetime(2026, 12, 23, 2, 14, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, _, sync, _, clock = await self._make_env(mods, Path(tmp), now)
                try:
                    client.bump_pr(labels=("Discord Ticket",))
                    await sync.poll_labeled_pull_requests_once()
                    a, b = gh.GitHubUser(801, "DevA"), gh.GitHubUser(802, "DevB")
                    client.bump_pr(assignees=(a,), updated_at=now + timedelta(seconds=1))
                    original_timeline = client.list_issue_timeline

                    async def remove_during_read(*args, **kwargs):
                        client.list_issue_timeline = original_timeline
                        client.bump_pr(assignees=(), updated_at=clock[0])
                        client.timeline.extend((
                            gh.TimelineEvent("assigned", a, now + timedelta(seconds=1), "a1"),
                            gh.TimelineEvent("unassigned", a, now + timedelta(seconds=2), "u1"),
                            gh.TimelineEvent("reviewed", b, now + timedelta(seconds=3), "r1", "approved"),
                        ))
                        return await original_timeline(*args, **kwargs)

                    client.list_issue_timeline = remove_during_read
                    clock[0] += timedelta(seconds=4)
                    await sync.poll_active_tickets_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    self.assertEqual([r.user_id for r in ticket.assigned], [102])
                    state = await store.get_pr_sync_state(1, 77, 99)
                    self.assertEqual(state.pr_etag, client.snapshot.etag)
                    self.assertEqual(state.observed_assignee_ids, ())
                    self.assertIn("r1", state.last_event_ids)
                finally:
                    store.close()

    async def test_reassignment_only_competes_from_its_own_timeline_position(self):
        now = datetime(2026, 12, 23, 2, 14, tzinfo=timezone.utc)
        for same_second in (False, True):
            with self.subTest(same_second=same_second), tempfile.TemporaryDirectory() as tmp:
                with isolated_githubtickets_modules(Path(tmp)) as mods:
                    gh = mods.github_app
                    store, client, _, sync, _, clock = await self._make_env(mods, Path(tmp), now)
                    try:
                        client.bump_pr(labels=("Discord Ticket",))
                        await sync.poll_labeled_pull_requests_once()
                        a, b = gh.GitHubUser(801, "DevA"), gh.GitHubUser(802, "DevB")
                        review_time = now + timedelta(seconds=3)
                        assigned_time = review_time if same_second else now + timedelta(seconds=4)
                        client.timeline.extend((
                            gh.TimelineEvent("reviewed", a, now + timedelta(seconds=1), "r1", "approved"),
                            gh.TimelineEvent("unassigned", a, now + timedelta(seconds=2), "u1"),
                            gh.TimelineEvent("reviewed", b, review_time, "r2", "approved"),
                            gh.TimelineEvent("assigned", a, assigned_time, "a1"),
                        ))
                        clock[0] += timedelta(seconds=5)
                        client.bump_pr(assignees=(a,), updated_at=clock[0])
                        await sync.poll_active_tickets_once()
                        ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                        self.assertEqual([r.user_id for r in ticket.assigned], [101, 102])
                        await sync.drain_outbox_once()
                        self.assertEqual(client.calls.count(("add_assignee", "DevB")), 1)
                    finally:
                        store.close()

    async def test_discovery_refreshes_drifted_snapshot_for_newer_assignee(self):
        now = datetime(2026, 12, 23, 2, 14, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, _coordinator, sync, _support, _clock = await self._make_env(
                    mods, Path(tmp), now + timedelta(milliseconds=350)
                )
                try:
                    client.timeline.append(
                        gh.TimelineEvent("reviewed", gh.GitHubUser(801, "DevA"), now - timedelta(days=5), "pre-a", "approved")
                    )
                    orig_list_timeline = client.list_issue_timeline

                    async def timeline_with_new_assignee(*args, **kwargs):
                        client.timeline.append(
                            gh.TimelineEvent("review_request_removed", None, now, "removed",
                                             team=client.snapshot.requested_teams[0])
                        )
                        client.bump_pr(
                            assignees=(gh.GitHubUser(802, "DevB"),),
                            title="Revised title",
                            requested_teams=(gh.GitHubTeam(51, "game-balance-leads", "Game Balance Leads", 1),),
                        )
                        client.timeline.append(
                            gh.TimelineEvent("assigned", gh.GitHubUser(802, "DevB"), now + timedelta(seconds=1), "asg-b")
                        )
                        return await orig_list_timeline(*args, **kwargs)

                    client.list_issue_timeline = timeline_with_new_assignee
                    client.bump_pr(labels=("Discord Ticket",))
                    await sync.poll_labeled_pull_requests_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    self.assertEqual([r.user_id for r in ticket.assigned], [102])
                    await sync.drain_outbox_once()
                    self.assertNotIn(("add_assignee", "DevA"), client.calls)
                    self.assertEqual((ticket.pr_title, ticket.team_ids), ("Revised title", (51,)))
                finally:
                    store.close()

    async def test_discovery_refreshes_team_changes_without_an_assignee_change(self):
        now = datetime(2026, 12, 23, 2, 14, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp, isolated_githubtickets_modules(Path(tmp)) as mods:
            gh = mods.github_app
            store, client, _, sync, _, _ = await self._make_env(mods, Path(tmp), now)
            try:
                read_timeline = client.list_issue_timeline

                async def change_teams(*args, **kwargs):
                    client.list_issue_timeline = read_timeline
                    old = client.snapshot.requested_teams[0]
                    new = gh.GitHubTeam(51, "game-balance-leads", "Game Balance Leads", 1)
                    client.timeline.extend((
                        gh.TimelineEvent("review_request_removed", None, now, "removed", team=old),
                        gh.TimelineEvent("review_requested", None, now, "requested", team=new),
                    ))
                    client.bump_pr(title="Revised title", requested_teams=(new,))
                    return await read_timeline(*args, **kwargs)

                client.list_issue_timeline = change_teams
                client.bump_pr(labels=("Discord Ticket",))
                await sync.poll_labeled_pull_requests_once()
                initial = await store.get_active_ticket_by_pr(1, 77, 99)
                await sync.poll_active_tickets_once()
                await sync.poll_active_tickets_once()
                settled = await store.get_ticket(initial.ticket_id)
                self.assertEqual(settled.team_ids, (51,))
                self.assertEqual((initial.pr_title, initial.team_ids), ("Revised title", (51,)))
            finally:
                store.close()

    async def test_discovery_retries_review_from_first_page_without_repeating_successes(self):
        now = datetime(2026, 12, 23, 2, 14, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp, isolated_githubtickets_modules(Path(tmp)) as mods:
            gh = mods.github_app
            store, client, _, sync, _, _ = await self._make_env(mods, Path(tmp), now)
            try:
                attempts = []

                async def ping(thread_id, target_id, content):
                    attempts.append(content)
                    if len(attempts) == 1:
                        raise RuntimeError("controlled send failure")

                sync._send_activity_ping = ping
                client.bump_pr(labels=("Discord Ticket",))
                client.timeline.extend(
                    gh.TimelineEvent("committed", None, now, f"push-{i}") for i in range(99)
                )
                client.timeline.append(
                    gh.TimelineEvent("reviewed", gh.GitHubUser(801, "DevA"), now, "r1", "commented")
                )
                client.timeline.extend(
                    gh.TimelineEvent("reviewed", gh.GitHubUser(802, "DevB"), now, f"r2-{i}", "commented")
                    for i in range(201)
                )
                # A partial cursor would replay the assignment without its removal.
                actor = gh.GitHubUser(801, "DevA")
                client.timeline[0] = gh.TimelineEvent("assigned", actor, now, "assigned")
                client.timeline.append(gh.TimelineEvent("unassigned", actor, now, "removed"))
                await sync.poll_labeled_pull_requests_once()
                self.assertEqual(len(attempts), 2)
                await sync.drain_outbox_once()
                self.assertEqual(client.calls.count(("add_assignee", "DevB")), 1)
                self.assertTrue(await sync.poll_active_tickets_once())
                self.assertTrue(await sync.poll_active_tickets_once())
                self.assertEqual(attempts[2:], [attempts[0]])
                state = await store.get_pr_sync_state(1, 77, 99)
                self.assertEqual(state.timeline_page, 4)
                self.assertLessEqual(len(state.notified_review_ids), 200)
            finally:
                store.close()

    async def test_discovery_retries_unconsumed_reviews_after_failed_or_stale_refresh(self):
        now = datetime(2026, 12, 23, 2, 14, tzinfo=timezone.utc)
        for refresh in (502, 304, 200):
            with self.subTest(refresh=refresh), tempfile.TemporaryDirectory() as tmp:
                with isolated_githubtickets_modules(Path(tmp)) as mods:
                    gh = mods.github_app
                    store, client, _, sync, _, _ = await self._make_env(mods, Path(tmp), now)
                    try:
                        a, b = gh.GitHubUser(801, "DevA"), gh.GitHubUser(802, "DevB")
                        client.bump_pr(labels=("Discord Ticket",), assignees=(a,))
                        client.timeline.append(
                            gh.TimelineEvent("reviewed", b, now - timedelta(days=1), "r1", "approved")
                        )
                        if refresh == 200:
                            client.timeline.extend(
                                gh.TimelineEvent("committed", None, now, f"c{i}") for i in range(99)
                            )
                        client.timeline.append(gh.TimelineEvent("unassigned", a, now, "u1"))
                        initial = gh.ConditionalResult(True, client.snapshot, client.snapshot.etag)
                        if refresh == 502:
                            result = gh.GitHubRequestError("refresh", 502, retryable=True)
                        elif refresh == 304:
                            result = gh.ConditionalResult(False, None, client.snapshot.etag)
                        else:
                            client.bump_pr(title="Updated title")
                            result = gh.ConditionalResult(True, client.snapshot, client.snapshot.etag)
                        with mock.patch.object(client, "get_pull_request", side_effect=[initial, result]):
                            await sync.poll_labeled_pull_requests_once()
                        ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                        self.assertFalse(ticket.assigned)
                        self.assertIsNone(ticket.next_action)
                        state = await store.get_pr_sync_state(1, 77, 99)
                        self.assertFalse(state.initial_reviews_checked)
                        self.assertIsNone(state.timeline_etag)
                        self.assertEqual(state.timeline_page, 1)
                        self.assertIsNone(state.last_timeline_at)
                        self.assertEqual(state.last_event_ids, ())
                        self.assertFalse(await sync.poll_active_tickets_once())
                        self.assertEqual(await store.get_pr_sync_state(1, 77, 99), state)

                        client.bump_pr(assignees=())
                        self.assertTrue(await sync.poll_active_tickets_once())
                        self.assertEqual([r.user_id for r in (await store.get_ticket(ticket.ticket_id)).assigned], [102])
                        state = await store.get_pr_sync_state(1, 77, 99)
                        self.assertTrue(state.initial_reviews_checked)
                        self.assertEqual(state.timeline_page, 2 if refresh == 200 else 1)
                        self.assertIn("u1", state.last_event_ids)
                        await sync.drain_outbox_once()
                        self.assertEqual(client.calls.count(("add_assignee", "DevB")), 1)
                    finally:
                        store.close()

    async def test_discovery_serializes_with_active_poll_per_pr(self):
        now = datetime(2026, 12, 23, 2, 14, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, _coordinator, sync, _support, _clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    client.timeline.append(
                        gh.TimelineEvent("reviewed", gh.GitHubUser(801, "DevA"), now - timedelta(days=5), "pre-a", "approved")
                    )
                    entered = asyncio.Event()
                    release = asyncio.Event()
                    orig_list_timeline = client.list_issue_timeline
                    calls = {"count": 0}

                    async def gated_timeline(*args, **kwargs):
                        calls["count"] += 1
                        if calls["count"] == 1:
                            entered.set()
                            await release.wait()
                        return await orig_list_timeline(*args, **kwargs)

                    client.list_issue_timeline = gated_timeline
                    client.bump_pr(labels=("Discord Ticket",))
                    disc_task = asyncio.create_task(sync.poll_labeled_pull_requests_once())
                    await entered.wait()
                    active_task = asyncio.create_task(sync.poll_active_tickets_once())
                    await asyncio.sleep(0)
                    self.assertFalse(active_task.done())
                    release.set()
                    await asyncio.gather(disc_task, active_task)
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    self.assertEqual([r.user_id for r in ticket.assigned], [101])
                finally:
                    store.close()

    async def test_incomplete_timelines_404_retries_and_truncated_skips_historical(self):
        now = datetime(2026, 12, 23, 2, 14, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, coordinator, sync, _support, _clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    client.timeline.append(
                        gh.TimelineEvent("reviewed", gh.GitHubUser(801, "DevA"), now - timedelta(days=3), "pre-a", "approved")
                    )
                    orig_list_timeline = client.list_issue_timeline
                    return_404 = {"active": True}

                    async def timeline_404_once(*args, **kwargs):
                        if return_404["active"]:
                            return_404["active"] = False
                            return gh.ConditionalResult(True, (), None, 1, not_found=True)
                        return await orig_list_timeline(*args, **kwargs)

                    client.list_issue_timeline = timeline_404_once
                    await coordinator.create_ticket(
                        mods.coordinator.TicketRequest(1, client.snapshot.url, mods.models.RoutingMode.NONE, None, ()),
                        mods.coordinator.TicketActor(103, True, False),
                    )
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    await sync.poll_active_tickets_once()
                    self.assertEqual((await store.get_ticket(ticket.ticket_id)).state, mods.models.TicketState.OPEN)
                    await sync.poll_active_tickets_once()
                    self.assertEqual([r.user_id for r in (await store.get_ticket(ticket.ticket_id)).assigned], [101])
                finally:
                    store.close()

        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, coordinator, sync, _support, _clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    events = (
                        gh.TimelineEvent("reviewed", gh.GitHubUser(801, "DevA"), now - timedelta(days=3), "pre-a", "approved"),
                    )

                    async def truncated_timeline(*_args, **_kwargs):
                        return gh.ConditionalResult(True, events, '"tl-trunc"', 100, truncated=True)

                    client.list_issue_timeline = truncated_timeline
                    await coordinator.create_ticket(
                        mods.coordinator.TicketRequest(1, client.snapshot.url, mods.models.RoutingMode.NONE, None, ()),
                        mods.coordinator.TicketActor(103, True, False),
                    )
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    await sync.poll_active_tickets_once()
                    self.assertEqual((await store.get_ticket(ticket.ticket_id)).state, mods.models.TicketState.OPEN)
                    sync_state = await store.get_pr_sync_state(1, 77, 99)
                    assert sync_state is not None
                    self.assertTrue(sync_state.initial_reviews_checked)
                finally:
                    store.close()

    async def test_same_second_unassign_and_review_preserves_timeline_order(self):
        now = datetime(2026, 12, 23, 2, 14, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                same_ts = now - timedelta(days=2)
                dummy_ticket = SimpleNamespace(
                    assigned=(), review_requests=(), created_at=now,
                    github_author_id=803,
                    github_author_login="AuthorDev",
                )
                unasg_first = (
                    gh.TimelineEvent("unassigned", gh.GitHubUser(801, "DevA"), same_ts, "u1"),
                    gh.TimelineEvent("reviewed", gh.GitHubUser(801, "DevA"), same_ts, "r1", "approved"),
                )
                rev_first = (
                    gh.TimelineEvent("reviewed", gh.GitHubUser(801, "DevA"), same_ts, "r1", "approved"),
                    gh.TimelineEvent("unassigned", gh.GitHubUser(801, "DevA"), same_ts, "u1"),
                )
                cand1 = mods.github_sync._chronological_claim_candidates(
                    dummy_ticket, snapshot=None, timeline_events=unasg_first,
                    seen_event_ids=set(), include_pre_creation_reviews=True,
                )
                cand2 = mods.github_sync._chronological_claim_candidates(
                    dummy_ticket, snapshot=None, timeline_events=rev_first,
                    seen_event_ids=set(), include_pre_creation_reviews=True,
                )
                self.assertEqual([c.user.login for c in cand1], ["DevA"])
                self.assertEqual(cand2, ())

    async def test_requested_reviewers_schedule_direct_ping_on_discovery_and_active_sync(self):
        now = datetime(2026, 12, 23, 17, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, coordinator, sync, _support, clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    client.bump_pr(
                        labels=("Discord Ticket",),
                        requested_teams=(),
                        requested_reviewers=(
                            gh.GitHubUser(999, "ci[bot]", is_bot=True),
                            gh.GitHubUser(803, "AuthorDev"),
                            gh.GitHubUser(777, "UnlinkedDev"),
                            gh.GitHubUser(801, "DevA"),
                            gh.GitHubUser(802, "DevB"),
                        ),
                    )
                    await sync.poll_labeled_pull_requests_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    self.assertEqual(ticket.state, mods.models.TicketState.OPEN)
                    self.assertIsNone(ticket.direct_target_id)
                    self.assertEqual(ticket.github_direct_target_id, 101)
                    self.assertEqual(ticket.next_action, mods.models.NextAction.DIRECT_PING)

                    # GitHub-derived target must not grant non-participant claim/decline auth.
                    non_participant = mods.coordinator.TicketActor(101, False, False)
                    self.assertFalse((await coordinator.claim(ticket.ticket_id, non_participant)).success)

                    clock[0] = now + timedelta(seconds=15)
                    await coordinator.process_due(ticket.ticket_id)
                    pinged = await store.get_ticket(ticket.ticket_id)
                    assert pinged is not None
                    self.assertEqual(pinged.current_target_id, 101)
                    self.assertEqual(pinged.ping_count, 1)

                    # After DevA declines with NO PR change (304 ETag), DevB still rolls over!
                    await coordinator.decline(
                        ticket.ticket_id, mods.coordinator.TicketActor(101, True, False)
                    )
                    await sync.poll_active_tickets_once()
                    next_ticket = await store.get_ticket(ticket.ticket_id)
                    assert next_ticket is not None
                    self.assertEqual(next_ticket.github_direct_target_id, 102)
                    self.assertEqual(next_ticket.next_action, mods.models.NextAction.DIRECT_PING)
                finally:
                    store.close()

    async def test_requested_reviewers_respect_no_ping_direct_wait_and_claim_precedence(self):
        now = datetime(2026, 12, 23, 17, 0, tzinfo=timezone.utc)
        # 1. Explicit No ping and Direct then wait never schedule GitHub requested_reviewers.
        for mode, direct_id in (
            (mods_mode, target)
            for mods_mode, target in (("none", None), ("direct_wait", 102))
        ):
            with tempfile.TemporaryDirectory() as tmp:
                with isolated_githubtickets_modules(Path(tmp)) as mods:
                    gh = mods.github_app
                    store, client, coordinator, sync, _support, clock = await self._make_env(
                        mods, Path(tmp), now
                    )
                    try:
                        client.bump_pr(
                            labels=("Discord Ticket",),
                            requested_reviewers=(gh.GitHubUser(801, "DevA"),),
                        )
                        await coordinator.create_ticket(
                            mods.coordinator.TicketRequest(
                                1,
                                client.snapshot.url,
                                mods.models.RoutingMode(mode),
                                direct_id,
                                (),
                            ),
                            mods.coordinator.TicketActor(103, True, False),
                        )
                        ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                        assert ticket is not None
                        if direct_id is not None:
                            clock[0] = now + timedelta(seconds=15)
                            await coordinator.process_due(ticket.ticket_id)
                            await coordinator.decline(
                                ticket.ticket_id,
                                mods.coordinator.TicketActor(direct_id, True, False),
                            )
                        client.bump_pr(title="Bumped")
                        await sync.poll_active_tickets_once()
                        refreshed = await store.get_ticket(ticket.ticket_id)
                        assert refreshed is not None
                        self.assertIsNone(refreshed.github_direct_target_id)
                        self.assertIsNone(refreshed.next_action)
                    finally:
                        store.close()

        # 2. Existing pre-creation review claims before requested_reviewers schedules any ping.
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, _coordinator, sync, _support, _clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    client.timeline.append(
                        gh.TimelineEvent(
                            "reviewed",
                            gh.GitHubUser(802, "DevB"),
                            now - timedelta(days=1),
                            "pre-cr-b",
                            "changes_requested",
                        )
                    )
                    client.bump_pr(
                        labels=("Discord Ticket",),
                        requested_teams=(),
                        requested_reviewers=(gh.GitHubUser(801, "DevA"),),
                    )
                    await sync.poll_labeled_pull_requests_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    self.assertEqual(ticket.state, mods.models.TicketState.CLAIMED)
                    self.assertEqual([r.user_id for r in ticket.assigned], [102])
                    self.assertIsNone(ticket.github_direct_target_id)
                    self.assertIsNone(ticket.next_action)
                finally:
                    store.close()

    async def test_requested_reviewer_added_later_on_open_ticket_schedules_direct_ping(self):
        now = datetime(2026, 12, 23, 17, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, _coordinator, sync, _support, _clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    client.bump_pr(labels=("Discord Ticket",), requested_teams=())
                    await sync.poll_labeled_pull_requests_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    self.assertIsNone(ticket.next_action)

                    client.bump_pr(requested_reviewers=(gh.GitHubUser(801, "DevA"),))
                    await sync.poll_active_tickets_once()
                    refreshed = await store.get_ticket(ticket.ticket_id)
                    assert refreshed is not None
                    self.assertEqual(refreshed.github_direct_target_id, 101)
                    self.assertEqual(refreshed.next_action, mods.models.NextAction.DIRECT_PING)
                finally:
                    store.close()

    async def test_requested_reviewers_304_newticket_and_discovery_404_recovery(self):
        now = datetime(2026, 12, 23, 17, 0, tzinfo=timezone.utc)
        # 1. /newticket AUTOMATIC on already-labeled PR with 304 + empty timeline still schedules.
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, coordinator, sync, _support, _clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    client.bump_pr(
                        labels=("Discord Ticket",),
                        requested_reviewers=(gh.GitHubUser(801, "DevA"),),
                    )
                    await coordinator.create_ticket(
                        mods.coordinator.TicketRequest(
                            1, client.snapshot.url, mods.models.RoutingMode.AUTOMATIC, None, ()
                        ),
                        mods.coordinator.TicketActor(103, True, False),
                    )
                    await sync.poll_active_tickets_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    self.assertEqual(ticket.github_direct_target_id, 101)
                    self.assertEqual(ticket.next_action, mods.models.NextAction.DIRECT_PING)
                finally:
                    store.close()

        # 2. Discovery timeline 404 -> subsequent empty timeline + 304 PR still schedules.
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, _coordinator, sync, _support, _clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    orig_tl = client.list_issue_timeline
                    fail_404 = {"active": True}

                    async def tl_404_once(*args, **kwargs):
                        if fail_404["active"]:
                            fail_404["active"] = False
                            return gh.ConditionalResult(True, (), None, 1, not_found=True)
                        return await orig_tl(*args, **kwargs)

                    client.list_issue_timeline = tl_404_once
                    client.bump_pr(
                        labels=("Discord Ticket",),
                        requested_teams=(),
                        requested_reviewers=(gh.GitHubUser(801, "DevA"),),
                    )
                    await sync.poll_labeled_pull_requests_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    self.assertIsNone(ticket.github_direct_target_id)
                    await sync.poll_active_tickets_once()
                    refreshed = await store.get_ticket(ticket.ticket_id)
                    assert refreshed is not None
                    self.assertEqual(refreshed.github_direct_target_id, 101)
                    self.assertEqual(refreshed.next_action, mods.models.NextAction.DIRECT_PING)
                finally:
                    store.close()

    async def test_requested_reviewers_cancel_and_replace_before_delivery(self):
        now = datetime(2026, 12, 23, 17, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, _coordinator, sync, _support, _clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    client.bump_pr(
                        labels=("Discord Ticket",),
                        requested_reviewers=(gh.GitHubUser(801, "DevA"),),
                    )
                    await sync.poll_labeled_pull_requests_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    self.assertEqual(ticket.github_direct_target_id, 101)

                    client.bump_pr(requested_reviewers=(gh.GitHubUser(802, "DevB"),))
                    await sync.poll_active_tickets_once()
                    replaced = await store.get_ticket(ticket.ticket_id)
                    assert replaced is not None
                    self.assertEqual(replaced.github_direct_target_id, 102)
                    self.assertEqual(replaced.next_action, mods.models.NextAction.DIRECT_PING)

                    client.bump_pr(requested_reviewers=())
                    await sync.poll_active_tickets_once()
                    cancelled = await store.get_ticket(ticket.ticket_id)
                    assert cancelled is not None
                    self.assertIsNone(cancelled.github_direct_target_id)
                    self.assertEqual(cancelled.next_action, mods.models.NextAction.AUTOMATIC_PING)
                finally:
                    store.close()

    async def test_requested_reviewers_early_decline_and_eligibility_loss_fallback(self):
        now = datetime(2026, 12, 23, 17, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, coordinator, sync, _support, clock = await self._make_env(
                    mods, Path(tmp), now
                )
                eligible = {101: True, 102: True, 103: True}
                coordinator._is_eligible_member = lambda _gid, uid: eligible.get(uid, False)
                try:
                    client.bump_pr(
                        labels=("Discord Ticket",),
                        requested_reviewers=(gh.GitHubUser(801, "DevA"),),
                    )
                    await sync.poll_labeled_pull_requests_once()
                    ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert ticket is not None
                    await coordinator.decline(
                        ticket.ticket_id, mods.coordinator.TicketActor(101, True, False)
                    )
                    after_decline = await store.get_ticket(ticket.ticket_id)
                    assert after_decline is not None
                    self.assertIsNone(after_decline.github_direct_target_id)
                    self.assertEqual(after_decline.next_action, mods.models.NextAction.AUTOMATIC_PING)

                    client.bump_pr(requested_reviewers=(gh.GitHubUser(802, "DevB"),))
                    await sync.poll_active_tickets_once()
                    scheduled = await store.get_ticket(ticket.ticket_id)
                    assert scheduled is not None
                    self.assertEqual(scheduled.github_direct_target_id, 102)
                    eligible[102] = False
                    clock[0] = now + timedelta(seconds=30)
                    await coordinator.process_due(ticket.ticket_id)
                    fallback = await store.get_ticket(ticket.ticket_id)
                    assert fallback is not None
                    self.assertIsNone(fallback.github_direct_target_id)
                    self.assertEqual(fallback.next_action, mods.models.NextAction.AUTOMATIC_PING)
                finally:
                    store.close()

    async def test_discovery_defers_team_ping_until_baseline_and_closes_refreshed_closed_pr(self):
        now = datetime(2026, 12, 23, 17, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, coordinator, sync, _support, _clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    base_settings = await coordinator._get_settings(1)
                    zero_settings = replace(
                        base_settings, volunteer_seconds=0, protection_seconds=0
                    )
                    coordinator._get_settings = lambda _gid: asyncio.sleep(0, result=zero_settings)
                    sync._get_settings = lambda _gid: asyncio.sleep(0, result=zero_settings)
                    entered = asyncio.Event()
                    release = asyncio.Event()
                    orig_tl = client.list_issue_timeline

                    async def delayed_tl(*args, **kwargs):
                        entered.set()
                        await release.wait()
                        return await orig_tl(*args, **kwargs)

                    client.list_issue_timeline = delayed_tl
                    client.bump_pr(
                        labels=("Discord Ticket",),
                        requested_reviewers=(gh.GitHubUser(801, "DevA"),),
                    )
                    task = asyncio.create_task(sync.poll_labeled_pull_requests_once())
                    await entered.wait()
                    mid_ticket = await store.get_active_ticket_by_pr(1, 77, 99)
                    assert mid_ticket is not None
                    self.assertIsNone(mid_ticket.next_action)
                    release.set()
                    await task
                    final_ticket = await store.get_ticket(mid_ticket.ticket_id)
                    assert final_ticket is not None
                    self.assertEqual(final_ticket.github_direct_target_id, 101)
                    self.assertEqual(final_ticket.next_action, mods.models.NextAction.DIRECT_PING)
                finally:
                    store.close()

        # 2. Refreshed discovery snapshot showing closed PR finishes ticket without scheduling a ping.
        with tempfile.TemporaryDirectory() as tmp:
            with isolated_githubtickets_modules(Path(tmp)) as mods:
                gh = mods.github_app
                store, client, _coordinator, sync, _support, _clock = await self._make_env(
                    mods, Path(tmp), now
                )
                try:
                    orig_tl = client.list_issue_timeline

                    async def tl_with_close(*args, **kwargs):
                        client.bump_pr(
                            state="closed",
                            assignees=(gh.GitHubUser(802, "DevB"),),
                            requested_reviewers=(gh.GitHubUser(801, "DevA"),),
                        )
                        client.timeline.append(
                            gh.TimelineEvent("assigned", gh.GitHubUser(802, "DevB"), now + timedelta(seconds=1), "asg-b")
                        )
                        return await orig_tl(*args, **kwargs)

                    client.list_issue_timeline = tl_with_close
                    client.bump_pr(
                        labels=("Discord Ticket",),
                        requested_reviewers=(gh.GitHubUser(801, "DevA"),),
                    )
                    await sync.poll_labeled_pull_requests_once()
                    self.assertIsNone(await store.get_active_ticket_by_pr(1, 77, 99))
                finally:
                    store.close()


if __name__ == "__main__":
    unittest.main()
