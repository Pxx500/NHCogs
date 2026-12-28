from __future__ import annotations

import asyncio
import importlib
import sqlite3
import sys
import threading
import types
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_NAME = "NHCogs"
PACKAGE_PATH = ROOT / PACKAGE_NAME
GITHUBTICKETS_PACKAGE_NAME = f"{PACKAGE_NAME}.githubtickets"
GITHUBTICKETS_PACKAGE_PATH = PACKAGE_PATH / "githubtickets"


def _load_store_modules():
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

    github_app = importlib.import_module(f"{GITHUBTICKETS_PACKAGE_NAME}.github_app")
    models = importlib.import_module(f"{GITHUBTICKETS_PACKAGE_NAME}.models")
    store = importlib.import_module(f"{GITHUBTICKETS_PACKAGE_NAME}.store")
    return github_app, models, store


github_app_module, models, store_module = _load_store_modules()


class GitHubTicketsStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "githubtickets.sqlite"
        self.store = store_module.GitHubTicketsStore(self.path)
        self.store.runtime_guild_id = 10
        self.addCleanup(self.store.close)
        self.now = datetime(2026, 8, 26, 10, 0, tzinfo=timezone.utc)

    async def test_list_profiles_includes_all_preferences_only_in_requested_guild(self):
        await self.store.initialize()
        expected = []
        for guild_id, user_id, enabled in ((42, 20, True), (42, 10, False), (43, 30, False)):
            profile = await self.store.save_profile(
                guild_id=guild_id,
                user_id=user_id,
                github_user_id=1000 + user_id,
                github_username=f"developer{user_id}",
                automatic_pings=enabled,
                updated_at=self.now,
            )
            if guild_id == 42:
                expected.append(profile)

        self.assertEqual(
            await self.store.list_profiles(42),
            tuple(sorted(expected, key=lambda profile: profile.user_id)),
        )
        self.assertEqual(await self.store.list_profiles(99), ())

    async def test_initialize_rejects_newer_schema_version(self):
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute(f"PRAGMA user_version = {store_module.SCHEMA_VERSION + 1}")

        with self.assertRaisesRegex(
            ValueError, f"newer than supported version {store_module.SCHEMA_VERSION}"
        ):
            await self.store.initialize()

    def _populated_v9(self):
        stamp = self.now.isoformat()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            store_module.apply_migrations(db, store_module.MIGRATIONS[:9], label="test")
            db.execute(
                """
                INSERT INTO tickets (public_token, guild_id, channel_id, pr_title, pr_url,
                    team_display, routing_mode, state, created_at, updated_at, assignee_id)
                VALUES ('claimed', 10, 20, '', '', '', 'automatic', 'claimed', ?, ?, 101)
                """,
                (stamp, stamp),
            )
            db.execute("INSERT INTO ticket_teams VALUES (1, 10, 32)")
            db.execute("INSERT INTO ticket_exclusions VALUES (1, 33, 'declined', ?)", (stamp,))
            db.execute("INSERT INTO ticket_pings VALUES (1, 1, 34, NULL, 1, ?, ?)", (stamp, stamp))
            db.execute("UPDATE sqlite_sequence SET seq = 100 WHERE name = 'tickets'")

    def test_v10_rebuild_preserves_children_indexes_constraints_and_sequence(self):
        self._populated_v9()
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            trace = []
            db.set_trace_callback(trace.append)
            store_module.apply_migrations(db, store_module.MIGRATIONS, label="test")
            self.assertNotIn("DROP COLUMN", " ".join(trace).upper())
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
            self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT seq FROM sqlite_sequence WHERE name='tickets'").fetchone()[0], 100)
            indexes = {r[1] for r in db.execute("PRAGMA index_list(tickets)")}
            self.assertTrue({
                "idx_tickets_active_pr", "idx_ticket_deadlines", "idx_ticket_message", "idx_ticket_thread"
            } <= indexes)
            for column, value in (("ping_count", -1), ("state", "bad"), ("pending_target_id", 5),
                                  ("next_action", "direct_ping"), ("has_conflicts", 2)):
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute(f"UPDATE tickets SET {column} = ?", (value,))
            children = ("ticket_teams", "ticket_exclusions", "ticket_pings", "ticket_reviewers")
            for table in children:
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 1)
            db.execute("DELETE FROM tickets")
            for table in children:
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)

    async def test_v10_failure_rolls_back_parent_children_and_version(self):
        self._populated_v9()
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            denied = False

            def deny_outbox(action, name, *_):
                nonlocal denied
                if action == sqlite3.SQLITE_DROP_TABLE and name == "github_outbox_v9":
                    denied = True
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            db.set_authorizer(deny_outbox)
            with self.assertRaisesRegex(RuntimeError, "migration 9 failed"):
                store_module.apply_migrations(db, store_module.MIGRATIONS, label="test")
            self.assertTrue(denied)
            self.assertFalse(db.in_transaction)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("PRAGMA foreign_keys = ON")
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 9)
            self.assertEqual(db.execute("SELECT assignee_id FROM tickets").fetchone()[0], 101)
            self.assertEqual(db.execute("SELECT team_id FROM ticket_teams").fetchone()[0], 32)
            self.assertEqual(db.execute("SELECT user_id FROM ticket_exclusions").fetchone()[0], 33)
            self.assertEqual(db.execute("SELECT target_user_id FROM ticket_pings").fetchone()[0], 34)
            self.assertFalse(db.execute("PRAGMA foreign_key_check").fetchall())
        await self.store.initialize()
        self.assertIsNotNone((await self.store.get_ticket(1)).reviewer(101))

    async def test_v9_reviewers_migration_preserves_progress_outbox_and_cursor(self):
        stamp = self.now.isoformat()
        later = (self.now + timedelta(minutes=5)).isoformat()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            for migration in store_module.MIGRATIONS[:9]:
                migration(db)
            db.execute("PRAGMA user_version = 9")
            for state in ("open", "claimed", "finishing"):
                db.execute(
                    """
                    INSERT INTO tickets (public_token, guild_id, channel_id, pr_title, pr_url,
                        team_display, routing_mode, state, created_at, updated_at, review_status_at)
                    VALUES (?, 10, 20, '', '', '', 'none', ?, ?, ?, ?)
                    """,
                    (state, state, stamp, stamp, later),
                )
            db.execute(
                """
                UPDATE tickets SET assignee_id = 101, review_status = 'rereview_requested',
                    review_history_read = 1, rereview_ping_pending = 1, review_event_id = 'e',
                    commits_pushed_at = ?, conflict_merge_at = ? WHERE state = 'claimed'
                """,
                (later, stamp),
            )
            db.execute(
                """
                INSERT INTO github_pr_sync (guild_id, repository_id, pr_number, updated_at,
                    pr_etag, requested_reviewers) VALUES (10, 1, 1, ?, 'old', '[[801,"dev"]]')
                """,
                (stamp,),
            )
            for status in ("pending", "failed"):
                db.execute(
                    """
                    INSERT INTO github_outbox (guild_id, repository_id, pr_number, repository_full_name,
                        operation, payload, status, attempts, next_attempt_at, created_at, updated_at)
                    VALUES (10, 1, 1, 'a/b', 'add_assignee', '"dev"', ?, 3, ?, ?, ?)
                    """,
                    (status, stamp, stamp, stamp),
                )
        await self.store.initialize()
        opened, claimed, finishing = [await self.store.get_ticket(i) for i in (1, 2, 3)]
        self.assertEqual(opened.status_since.isoformat(), later)
        self.assertFalse(opened.assigned or finishing.assigned)
        self.assertEqual(claimed.conflict_merge_at, self.now)
        reviewer, = claimed.assigned
        self.assertEqual((reviewer.user_id, reviewer.assigned_at), (101, self.now))
        self.assertEqual(
            reviewer.progress,
            models.ReviewProgress(
                models.ReviewStatus.REREVIEW_REQUESTED, datetime.fromisoformat(later),
                "e", datetime.fromisoformat(later), True, True,
            ),
        )
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 10)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertFalse({"review_status", "assignee_id"} & {
                row[1] for row in db.execute("PRAGMA table_info(tickets)")
            })
            self.assertEqual(
                db.execute("SELECT transition_version, projection_sync_at FROM tickets ORDER BY ticket_id").fetchall(),
                [(1, stamp), (1, stamp), (0, None)],
            )
            self.assertEqual(
                db.execute("SELECT outbox_id, status, attempts FROM github_outbox ORDER BY outbox_id").fetchall(),
                [(1, "pending", 3), (2, "failed", 3)],
            )
            self.assertEqual(
                db.execute("SELECT pr_etag, requested_reviewers FROM github_pr_sync").fetchone(),
                (None, '[[801,"dev"]]'),
            )

    async def test_redact_reviewers_reopens_only_after_last_assignment(self):
        await self.store.initialize()
        ticket_id = (await self._create_open_ticket()).ticket_id
        for uid in (301, 302):
            await self.store.claim(ticket_id, uid, self.now, self.now)
        await self.store.save_profile(
            guild_id=10, user_id=303, github_user_id=803, github_username="dev",
            automatic_pings=True, updated_at=self.now,
        )
        await self.store.sync_review_requests(
            ticket_id, [models.RequestedReviewer(303, self.now, "dev", 803)], self.now
        )
        for uid, state in ((301, "claimed"), (303, "claimed"), (302, "open")):
            self.assertIn(ticket_id, await self.store.user_reference_ticket_ids(uid))
            changed, = await self.store.redact_user(
                uid, protection_until_by_guild={10: self.now}, updated_at=self.now
            )
            self.assertEqual(changed.state.value, state)
            self.assertIsNone(changed.reviewer(uid))
            self.assertIsNone(changed.request(uid))
            self.assertNotIn(ticket_id, await self.store.user_reference_ticket_ids(uid))

    async def test_empty_profile_is_canonicalized_to_no_row(self):
        await self.store.initialize()
        saved = await self.store.save_profile(
            guild_id=10,
            user_id=100,
            github_user_id=501,
            github_username=" nova ",
            automatic_pings=True,
            updated_at=self.now,
        )

        self.assertEqual(saved.github_username, "nova")
        self.assertEqual(saved.github_user_id, 501)
        self.assertTrue(saved.automatic_pings)

        cleared = await self.store.save_profile(
            guild_id=10,
            user_id=100,
            github_user_id=None,
            github_username="   ",
            automatic_pings=False,
            updated_at=self.now,
        )

        self.assertIsNone(cleared)
        self.assertIsNone(await self.store.get_profile(10, 100))

    async def test_delete_profile_is_guild_scoped_and_preserves_ticket_records(self):
        await self.store.initialize()
        for guild_id in (10, 20):
            await self.store.save_profile(
                guild_id=guild_id,
                user_id=100,
                github_user_id=501,
                github_username="nova",
                automatic_pings=True,
                updated_at=self.now,
            )
        ping_ticket = await self._create_open_ticket(author_id=100, pr_number=1)
        await self.store.reserve_ping(
            ping_ticket.ticket_id,
            target_user_id=100,
            presence_tier=models.PresenceTier.ONLINE,
            automatic=True,
            reserved_at=self.now,
            response_deadline=self.now,
            maximum_pings=3,
        )
        await self.store.acknowledge_ping(ping_ticket.ticket_id, self.now)
        exclusion_ticket = await self._create_open_ticket(author_id=200, pr_number=2)
        await self.store.decline(exclusion_ticket.ticket_id, 100, self.now)

        deleted = await self.store.delete_profile(10, 100)

        self.assertTrue(deleted)
        self.assertFalse(await self.store.delete_profile(10, 100))
        self.assertIsNone(await self.store.get_profile(10, 100))
        self.assertIsNotNone(await self.store.get_profile(20, 100))
        self.assertIsNotNone(await self.store.get_ticket(ping_ticket.ticket_id))
        self.assertEqual(len(await self.store.list_pings(ping_ticket.ticket_id)), 1)
        self.assertEqual(
            tuple(
                exclusion.user_id
                for exclusion in await self.store.list_exclusions(
                    exclusion_ticket.ticket_id
                )
            ),
            (100,),
        )

    async def _create_open_ticket(
        self,
        *,
        guild_id: int = 10,
        channel_id: int = 20,
        author_id: int = 100,
        team_ids: tuple[int, ...] = (),
        team_display: str = "",
        routing_mode=None,
        direct_target_id: int | None = None,
        next_action_at: datetime | None = None,
        pr_number: int = 0,
    ):
        selected_routing_mode = routing_mode or models.RoutingMode.AUTOMATIC
        ticket = await self.store.create_ticket(
            models.NewTicket(
                guild_id=guild_id,
                channel_id=channel_id,
                author_id=author_id,
                pr_title="Improve rendering",
                pr_url=f"https://github.com/GTNewHorizons/GT5-Unofficial/pull/{pr_number or 1}",
                team_display=team_display,
                routing_mode=selected_routing_mode,
                direct_target_id=direct_target_id,
                team_ids=team_ids,
                created_at=self.now,
                repository_id=77 if pr_number else 0,
                pr_number=pr_number,
                repository_full_name="GTNewHorizons/GT5-Unofficial" if pr_number else "",
                github_pr_id=pr_number + 1000 if pr_number else 0,
            )
        )
        self.assertEqual(ticket.state, models.TicketState.CREATING)
        activated = await self.store.activate_ticket(
            ticket.ticket_id,
            message_id=30 + ticket.ticket_id,
            thread_id=40 + ticket.ticket_id,
            protection_until=self.now,
            next_action=(
                models.NextAction.AUTOMATIC_PING if next_action_at is not None else None
            ),
            next_action_at=next_action_at,
            updated_at=self.now,
        )
        self.assertTrue(activated)
        return await self.store.get_ticket(ticket.ticket_id)

    async def test_cancel_pending_automatic_ping_preserves_schedule_and_guards_target(self):
        await self.store.initialize()
        for index, automatic in enumerate((False, True), start=1):
            with self.subTest(automatic=automatic):
                ticket = await self._create_open_ticket(
                    next_action_at=self.now, pr_number=10 + index
                )
                await self.store.reserve_ping(
                    ticket.ticket_id,
                    target_user_id=500,
                    presence_tier=models.PresenceTier.IDLE if automatic else None,
                    automatic=automatic,
                    reserved_at=self.now,
                    response_deadline=self.now + timedelta(minutes=5),
                    maximum_pings=3,
                )
                before = await self.store.get_ticket(ticket.ticket_id)
                self.assertFalse(
                    await self.store.cancel_pending_automatic_ping(
                        ticket.ticket_id, 600, self.now
                    )
                )
                self.assertEqual(await self.store.get_ticket(ticket.ticket_id), before)
                self.assertEqual(
                    await self.store.cancel_pending_automatic_ping(
                        ticket.ticket_id, 500, self.now
                    ),
                    automatic,
                )
                restarted = store_module.GitHubTicketsStore(self.path)
                self.addCleanup(restarted.close)
                await restarted.initialize()
                current = await restarted.get_ticket(ticket.ticket_id)
                if automatic:
                    for field in (
                        "pending_target_id",
                        "pending_presence_tier",
                        "pending_ping_automatic",
                        "pending_ping_reserved_at",
                        "pending_response_deadline",
                    ):
                        self.assertIsNone(getattr(current, field))
                    self.assertEqual(current.next_action, before.next_action)
                    self.assertEqual(current.next_action_at, before.next_action_at)
                    self.assertEqual(current.ping_count, 0)
                    self.assertEqual(await restarted.list_pings(ticket.ticket_id), ())
                    self.assertFalse(
                        await restarted.cancel_pending_automatic_ping(
                            ticket.ticket_id, 500, self.now
                        )
                    )
                else:
                    self.assertEqual(current, before)

    async def test_candidate_history_batches_all_persisted_facts_in_candidate_order(self):
        await self.store.initialize()
        rendering = github_app_module.GitHubTeam(1, "rendering-review", "Rendering Review", 0)
        python = github_app_module.GitHubTeam(2, "python-review", "Python Review", 0)
        await self.store.sync_teams(
            10,
            [
                (
                    rendering,
                    [
                        github_app_module.GitHubUser(1101, "dev101"),
                        github_app_module.GitHubUser(1102, "dev102"),
                    ],
                ),
                (
                    python,
                    [
                        github_app_module.GitHubUser(1101, "dev101"),
                        github_app_module.GitHubUser(1104, "dev104"),
                    ],
                ),
            ],
            self.now,
        )
        target = await self._create_open_ticket(
            team_ids=(rendering.team_id, python.team_id),
            team_display="Rendering Review, Python Review",
            pr_number=21,
        )
        for user_id, gh_id, automatic in ((101, 1101, True), (102, 1102, False), (104, 1104, True)):
            await self.store.save_profile(
                guild_id=10,
                user_id=user_id,
                github_user_id=gh_id,
                github_username=f"dev{user_id}",
                automatic_pings=automatic,
                updated_at=self.now,
            )

        assignment = await self._create_open_ticket(author_id=201, pr_number=22)
        await self.store.claim(assignment.ticket_id, 101, self.now, self.now)
        other_guild_assignment = await self._create_open_ticket(
            guild_id=20,
            channel_id=30,
            author_id=202,
            pr_number=23,
        )
        await self.store.claim(other_guild_assignment.ticket_id, 101, self.now, self.now)

        last_ping_at = self.now - timedelta(hours=1)
        history_ticket = await self._create_open_ticket(author_id=203, pr_number=24)
        await self.store.reserve_ping(
            history_ticket.ticket_id,
            target_user_id=101,
            presence_tier=models.PresenceTier.ONLINE,
            automatic=True,
            reserved_at=last_ping_at,
            response_deadline=self.now,
            maximum_pings=3,
        )
        await self.store.acknowledge_ping(history_ticket.ticket_id, last_ping_at)

        await self.store.decline(target.ticket_id, 102, self.now)
        await self.store.reserve_ping(
            target.ticket_id,
            target_user_id=103,
            presence_tier=models.PresenceTier.IDLE,
            automatic=True,
            reserved_at=self.now,
            response_deadline=self.now,
            maximum_pings=3,
        )
        await self.store.acknowledge_ping(target.ticket_id, self.now)
        await self.store.settle_target_timeout(
            target.ticket_id,
            target_user_id=103,
            protection_until=self.now,
            next_action=None,
            next_action_at=None,
            updated_at=self.now,
        )
        await self.store.claim(target.ticket_id, 104, self.now, self.now)
        await self.store.unassign(
            target.ticket_id, 104,
            protection_until=self.now,
            next_action=None,
            next_action_at=None,
            updated_at=self.now,
        )

        traced_statements = []

        def traced_connection_factory(*args, **kwargs):
            connection = sqlite3.connect(*args, **kwargs)
            connection.set_trace_callback(traced_statements.append)
            return connection

        traced_store = store_module.GitHubTicketsStore(
            self.path,
            connection_factory=traced_connection_factory,
        )
        self.addCleanup(traced_store.close)
        histories = await traced_store.candidate_history(
            target.ticket_id,
            (103, 101, 102, 104, 101),
        )

        self.store.open()
        for _ in range(2):
            self.assertEqual(
                await self.store.candidate_history(
                    target.ticket_id, (103, 101, 102, 104)
                ),
                histories,
            )
        self.assertEqual(tuple(item.user_id for item in histories), (103, 101, 102, 104))
        by_user_id = {item.user_id: item for item in histories}
        self.assertEqual(by_user_id[101].active_assignment_count, 1)
        self.assertEqual(by_user_id[101].last_ping_at, last_ping_at)
        self.assertTrue(by_user_id[103].was_pinged)
        self.assertTrue(by_user_id[102].declined)
        self.assertTrue(by_user_id[104].unassigned)
        self.assertTrue(by_user_id[103].timed_out)
        selects = [
            statement
            for statement in traced_statements
            if statement.lstrip().upper().startswith(("SELECT", "WITH"))
        ]
        self.assertEqual(len(selects), 1)

    async def test_list_profiles_for_team_and_matching_profiles_are_guild_scoped(self):
        await self.store.initialize()
        rendering = github_app_module.GitHubTeam(1, "rendering-review", "Rendering Review", 0)
        ae2 = github_app_module.GitHubTeam(2, "ae2-review", "AE2 Review", 0)
        await self.store.sync_teams(
            10,
            [
                (
                    rendering,
                    [
                        github_app_module.GitHubUser(1100, "dev100"),
                        github_app_module.GitHubUser(1102, "dev102"),
                    ],
                ),
                (ae2, [github_app_module.GitHubUser(1101, "dev101")]),
            ],
            self.now,
        )
        for user_id, gh_id, automatic in ((100, 1100, True), (101, 1101, True), (102, 1102, False)):
            await self.store.save_profile(
                guild_id=10,
                user_id=user_id,
                github_user_id=gh_id,
                github_username=f"dev{user_id}",
                automatic_pings=automatic,
                updated_at=self.now,
            )

        team_profiles = await self.store.list_profiles_for_team(10, rendering.team_id)
        self.assertEqual(tuple(p.user_id for p in team_profiles), (100, 102))
        self.assertEqual(await self.store.list_profiles_for_team(20, rendering.team_id), ())

        matched = await self.store.list_matching_profiles(10, (rendering.team_id, ae2.team_id))
        self.assertEqual(tuple(p.user_id for p in matched), (100, 101))

        await self.store.set_team_excluded(10, ae2.team_id, True)
        matched_after_exclude = await self.store.list_matching_profiles(
            10, (rendering.team_id, ae2.team_id)
        )
        self.assertEqual(tuple(p.user_id for p in matched_after_exclude), (100,))

    async def test_search_profiles_by_github_username_ranks_exact_prefix_substring_and_fuzzy(self):
        await self.store.initialize()
        for guild_id, user_id, gh_id, username in (
            (10, 100, 1, "Nova"),
            (10, 200, 2, "nova-extra"),
            (10, 300, 3, "supernova"),
            (10, 400, 4, "Nvoa"),
            (20, 50, 5, "nova"),
        ):
            await self.store.save_profile(
                guild_id=guild_id,
                user_id=user_id,
                github_user_id=gh_id,
                github_username=username,
                automatic_pings=False,
                updated_at=self.now,
            )

        results = await self.store.search_profiles_by_github_username(10, "  @nOvA  ")
        self.assertEqual(tuple(p.user_id for p in results), (100, 200, 300, 400))
        self.assertEqual(await self.store.search_profiles_by_github_username(10, "   "), ())

    async def test_concurrent_claims_keep_both_reviewers(self):
        await self.store.initialize()
        ticket = await self._create_open_ticket()
        other_store = store_module.GitHubTicketsStore(self.path)
        self.addCleanup(other_store.close)
        await other_store.initialize()

        first, second = await asyncio.gather(
            self.store.claim(ticket.ticket_id, 101, self.now, self.now),
            other_store.claim(ticket.ticket_id, 102, self.now, self.now),
        )

        self.assertTrue(first and second)
        reloaded = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual(reloaded.state, models.TicketState.CLAIMED)
        self.assertEqual([r.user_id for r in reloaded.assigned], [101, 102])

    async def test_pending_deadline_rebase_preserves_recovery_marker_and_checks_target(self):
        await self.store.initialize()
        ticket = await self._create_open_ticket(next_action_at=self.now)
        await self.store.reserve_ping(
            ticket.ticket_id,
            target_user_id=400,
            presence_tier=models.PresenceTier.ONLINE,
            automatic=True,
            reserved_at=self.now,
            response_deadline=self.now + timedelta(minutes=5),
            maximum_pings=3,
        )
        deadline = self.now + timedelta(hours=2)
        self.assertFalse(await self.store.rebase_pending_ping(ticket.ticket_id, 401, deadline))
        pending = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual(pending.pending_response_deadline, self.now + timedelta(minutes=5))
        self.assertTrue(await self.store.rebase_pending_ping(ticket.ticket_id, 400, deadline))
        updated = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual(updated.pending_response_deadline, deadline)
        self.assertEqual(updated.pending_ping_reserved_at, self.now)
        self.assertEqual(updated.pending_target_id, 400)
        self.assertEqual(updated.ping_count, 0)

    async def test_decline_unassign_and_ping_history_are_ticket_scoped(self):
        await self.store.initialize()
        first = await self._create_open_ticket(author_id=100, pr_number=1)
        second = await self._create_open_ticket(author_id=200, pr_number=2)

        self.assertTrue(await self.store.decline(first.ticket_id, 300, self.now))
        self.assertEqual(
            await self.store.list_exclusions(first.ticket_id),
            (
                models.TicketExclusion(
                    first.ticket_id, 300, models.ExclusionReason.DECLINED, self.now
                ),
            ),
        )
        self.assertEqual(await self.store.list_exclusions(second.ticket_id), ())

        self.assertTrue(await self.store.claim(first.ticket_id, 301, self.now, self.now))
        former_assignee = await self.store.unassign(
            first.ticket_id, 301,
            protection_until=self.now,
            next_action=None,
            next_action_at=None,
            updated_at=self.now,
        )
        self.assertEqual(former_assignee, 301)
        exclusions = await self.store.list_exclusions(first.ticket_id)
        self.assertEqual(
            {(item.user_id, item.reason) for item in exclusions},
            {
                (300, models.ExclusionReason.DECLINED),
                (301, models.ExclusionReason.UNASSIGNED),
            },
        )

        ping = await self.store.reserve_ping(
            first.ticket_id,
            target_user_id=400,
            presence_tier=models.PresenceTier.ONLINE,
            automatic=True,
            reserved_at=self.now,
            response_deadline=self.now,
            maximum_pings=1,
        )
        self.assertIsNotNone(ping)
        acknowledged = await self.store.acknowledge_ping(first.ticket_id, self.now)
        self.assertIsNotNone(acknowledged)
        self.assertIsNone(
            await self.store.reserve_ping(
                first.ticket_id,
                target_user_id=401,
                presence_tier=models.PresenceTier.IDLE,
                automatic=True,
                reserved_at=self.now,
                response_deadline=self.now,
                maximum_pings=1,
            )
        )
        second_ping = await self.store.reserve_ping(
            second.ticket_id,
            target_user_id=400,
            presence_tier=None,
            automatic=False,
            reserved_at=self.now,
            response_deadline=self.now,
            maximum_pings=1,
        )
        self.assertIsNotNone(second_ping)
        await self.store.acknowledge_ping(second.ticket_id, self.now)
        self.assertEqual(len(await self.store.list_pings(first.ticket_id)), 1)
        self.assertEqual(len(await self.store.list_pings(second.ticket_id)), 1)

    async def test_target_timeout_is_atomic_and_returns_to_scheduled_open_state(self):
        await self.store.initialize()
        ticket = await self._create_open_ticket()
        await self.store.reserve_ping(
            ticket.ticket_id,
            target_user_id=400,
            presence_tier=models.PresenceTier.IDLE,
            automatic=True,
            reserved_at=self.now,
            response_deadline=self.now,
            maximum_pings=3,
        )
        await self.store.acknowledge_ping(ticket.ticket_id, self.now)

        settled = await self.store.settle_target_timeout(
            ticket.ticket_id,
            target_user_id=400,
            protection_until=self.now,
            next_action=models.NextAction.AUTOMATIC_PING,
            next_action_at=self.now,
            updated_at=self.now,
        )

        self.assertTrue(settled)
        reopened = await self.store.get_ticket(ticket.ticket_id)
        self.assertIsNone(reopened.current_target_id)
        self.assertEqual(reopened.next_action, models.NextAction.AUTOMATIC_PING)
        self.assertEqual(
            [
                (item.user_id, item.reason)
                for item in await self.store.list_exclusions(ticket.ticket_id)
            ],
            [(400, models.ExclusionReason.TIMED_OUT)],
        )

    async def test_deadlines_and_active_tickets_survive_reopening(self):
        await self.store.initialize()
        deadline = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        ticket = await self._create_open_ticket(next_action_at=deadline)

        reopened = store_module.GitHubTicketsStore(self.path)
        reopened.runtime_guild_id = 10
        self.addCleanup(reopened.close)
        await reopened.initialize()

        self.assertEqual(await reopened.nearest_deadline(), deadline)
        self.assertEqual(await reopened.due_ticket_ids(deadline), (ticket.ticket_id,))
        self.assertEqual(
            tuple(item.ticket_id for item in await reopened.list_active_tickets()),
            (ticket.ticket_id,),
        )

    async def test_ticket_projection_ids_resolve_without_message_content(self):
        await self.store.initialize()
        ticket = await self._create_open_ticket()

        self.assertEqual(await self.store.get_ticket_by_message_id(ticket.message_id), ticket)
        self.assertEqual(await self.store.get_ticket_by_thread_id(ticket.thread_id), ticket)
        self.assertIsNone(await self.store.get_ticket_by_message_id(9999))
        self.assertIsNone(await self.store.get_ticket_by_thread_id(9999))

    async def test_ticket_public_tokens_are_opaque_unique_and_restart_stable(self):
        await self.store.initialize()
        first = await self._create_open_ticket(pr_number=1)
        second = await self._create_open_ticket(pr_number=2)

        self.assertTrue(first.public_token)
        self.assertFalse(first.public_token.isdecimal())
        self.assertNotEqual(first.public_token, second.public_token)
        self.assertEqual(
            (await self.store.get_ticket_by_public_token(first.public_token)).ticket_id,
            first.ticket_id,
        )

        reopened = store_module.GitHubTicketsStore(self.path)
        self.addCleanup(reopened.close)
        await reopened.initialize()
        persisted = await reopened.get_ticket(first.ticket_id)
        self.assertEqual(persisted.public_token, first.public_token)

    async def test_finishing_and_deletion_are_terminal(self):
        await self.store.initialize()
        ticket = await self._create_open_ticket()

        self.assertTrue(await self.store.begin_finishing(ticket.ticket_id, self.now))
        self.assertFalse(await self.store.claim(ticket.ticket_id, 101, self.now, self.now))
        self.assertTrue(await self.store.delete_ticket(ticket.ticket_id))
        self.assertIsNone(await self.store.get_ticket(ticket.ticket_id))
        self.assertFalse(await self.store.delete_ticket(ticket.ticket_id))

    async def test_warm_team_and_profile_caches_serve_modals_while_store_lock_is_busy(self):
        await self.store.initialize()
        team = github_app_module.GitHubTeam(1, "rendering-review", "Rendering Review", 0)
        await self.store.sync_teams(100, [(team, [])], self.now)
        await self.store.save_profile(
            guild_id=100,
            user_id=50,
            github_user_id=5001,
            github_username="alice",
            automatic_pings=True,
            updated_at=self.now,
        )

        reopened = store_module.GitHubTicketsStore(self.path)
        self.addCleanup(reopened.close)
        await reopened.initialize()
        async with reopened._lock:
            teams = await asyncio.wait_for(reopened.list_teams(100), timeout=1.0)
            profile = await asyncio.wait_for(reopened.get_profile(100, 50), timeout=1.0)
        self.assertEqual([t.name for t in teams], ["Rendering Review"])
        self.assertIsNotNone(profile)
        self.assertEqual(profile.github_username, "alice")

    async def test_cancelled_save_profile_cannot_revive_redacted_profile_in_cache(self):
        await self.store.initialize()
        entered = threading.Event()
        proceed = threading.Event()

        class PausingCommitConnection(sqlite3.Connection):
            def commit(self):
                super().commit()
                entered.set()
                proceed.wait(5)

        self.store._db.connection_factory = lambda path, **kwargs: sqlite3.connect(
            path, factory=PausingCommitConnection, **kwargs
        )
        save_task = asyncio.create_task(
            self.store.save_profile(
                guild_id=100,
                user_id=50,
                github_user_id=5001,
                github_username="alice",
                automatic_pings=False,
                updated_at=self.now,
            )
        )
        await asyncio.to_thread(entered.wait, 5)
        self.store._db.connection_factory = sqlite3.connect

        save_task.cancel()
        await asyncio.sleep(0)
        redact_task = asyncio.create_task(
            self.store.redact_user(
                50,
                protection_until_by_guild={},
                updated_at=self.now + timedelta(minutes=1),
            )
        )
        await asyncio.sleep(0)
        self.assertFalse(redact_task.done())
        proceed.set()

        with self.assertRaises(asyncio.CancelledError):
            await save_task
        await redact_task

        self.assertIsNone(await self.store.get_profile(100, 50))
        self.assertIsNone(self.store._get_profile_sync(100, 50))

    async def test_stale_store_instance_mutation_updates_reloaded_store_cache(self):
        await self.store.initialize()
        await self.store.save_profile(
            guild_id=100,
            user_id=50,
            github_user_id=5001,
            github_username="alice",
            automatic_pings=False,
            updated_at=self.now,
        )

        reloaded = store_module.GitHubTicketsStore(self.path)
        self.addCleanup(reloaded.close)
        await reloaded.initialize()
        self.assertIsNotNone(await reloaded.get_profile(100, 50))

        await self.store.save_profile(
            guild_id=100,
            user_id=50,
            github_user_id=None,
            github_username=None,
            automatic_pings=False,
            updated_at=self.now + timedelta(minutes=1),
        )
        self.assertIsNone(await reloaded.get_profile(100, 50))

    async def test_reimported_store_sees_clear_profile_from_pre_reload_instance(self):
        await self.store.initialize()
        await self.store.save_profile(
            guild_id=100,
            user_id=50,
            github_user_id=5001,
            github_username="alice",
            automatic_pings=False,
            updated_at=self.now,
        )

        saved_modules = {
            name: sys.modules.pop(name)
            for name in list(sys.modules)
            if name
            in {
                "NHCogs.storage",
                "NHCogs.githubtickets.store",
                "NHCogs.githubtickets.models",
                "NHCogs.githubtickets.github_app",
            }
        }
        try:
            reloaded_store_module = importlib.import_module("NHCogs.githubtickets.store")
            self.assertIsNot(reloaded_store_module, store_module)
            reloaded_store = reloaded_store_module.GitHubTicketsStore(self.path)
            self.addCleanup(reloaded_store.close)
            await reloaded_store.initialize()
            self.assertIsNotNone(await reloaded_store.get_profile(100, 50))

            await self.store.save_profile(
                guild_id=100,
                user_id=50,
                github_user_id=None,
                github_username=None,
                automatic_pings=False,
                updated_at=self.now + timedelta(minutes=1),
            )
            await self.store.save_profile(
                guild_id=101,
                user_id=51,
                github_user_id=5002,
                github_username="bob",
                automatic_pings=False,
                updated_at=self.now + timedelta(minutes=2),
            )
            reloaded_store._refresh_stale_caches_sync = lambda: self.fail(
                "modal read should not query SQLite after cross-reload snapshot update"
            )
            unpack_calls = 0
            real_unpack = reloaded_store._unpack_profile

            def counting_unpack(item):
                nonlocal unpack_calls
                unpack_calls += 1
                return real_unpack(item)

            reloaded_store._unpack_profile = counting_unpack
            async with reloaded_store._lock:
                self.assertIsNone(
                    await asyncio.wait_for(reloaded_store.get_profile(100, 50), timeout=1.0)
                )
                self.assertIsNone(
                    await asyncio.wait_for(reloaded_store.get_profile(100, 999), timeout=1.0)
                )
                self.assertNotIn((100, 999), reloaded_store._profile_entry_gen)
                self.assertEqual(unpack_calls, 0)
                bob = await asyncio.wait_for(reloaded_store.get_profile(101, 51), timeout=1.0)
                self.assertIsNotNone(bob)
                self.assertEqual(bob.github_username, "bob")
                self.assertEqual(unpack_calls, 1)
                self.assertEqual(
                    await asyncio.wait_for(reloaded_store.list_teams(100), timeout=1.0),
                    (),
                )
            await reloaded_store.redact_user(
                51,
                protection_until_by_guild={},
                updated_at=self.now + timedelta(minutes=3),
            )
            self.assertNotIn((101, 51), reloaded_store._profiles_cache)
        finally:
            for name in (
                "NHCogs.storage",
                "NHCogs.githubtickets.store",
                "NHCogs.githubtickets.models",
                "NHCogs.githubtickets.github_app",
            ):
                sys.modules.pop(name, None)
            sys.modules.update(saved_modules)

    async def test_v4_to_v5_migration_preserves_profiles_as_unverified_and_round_trips_cache(self):
        with closing(sqlite3.connect(self.path)) as connection:
            connection.row_factory = sqlite3.Row
            for migration in store_module.MIGRATIONS[:4]:
                migration(connection)
            connection.execute("PRAGMA user_version = 4")
            connection.execute(
                """
                INSERT INTO profiles (
                    guild_id, user_id, github_user_id, github_username,
                    automatic_pings, updated_at,
                    notify_pr_reviews, notify_pr_review_comments, notify_author_pushes
                ) VALUES (10, 100, 501, 'legacy-dev', 1, ?, 1, 0, 1)
                """,
                (self.now.isoformat(),),
            )
            connection.commit()

        await self.store.initialize()
        migrated = await self.store.get_profile(10, 100)
        self.assertIsNotNone(migrated)
        assert migrated is not None
        self.assertFalse(migrated.github_verified)
        self.assertEqual(migrated.github_user_id, 501)
        self.assertEqual(migrated.github_username, "legacy-dev")
        self.assertTrue(migrated.automatic_pings)
        self.assertTrue(migrated.notify_pr_reviews)
        self.assertFalse(migrated.notify_pr_review_comments)
        self.assertTrue(migrated.notify_author_pushes)

        packed = self.store._pack_profile(migrated)
        self.assertEqual(self.store._unpack_profile(packed), migrated)

        verified = await self.store.link_verified_github_account(
            guild_id=10,
            user_id=100,
            github_user_id=501,
            github_username="legacy-dev",
            updated_at=self.now + timedelta(minutes=1),
        )
        self.assertTrue(verified.github_verified)
        self.assertEqual(self.store._unpack_profile(self.store._pack_profile(verified)), verified)

        reloaded = store_module.GitHubTicketsStore(self.path)
        self.addCleanup(reloaded.close)
        await reloaded.initialize()
        loaded = await reloaded.get_profile(10, 100)
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertTrue(loaded.github_verified)

    async def test_v5_to_v6_migration_sets_initial_reviews_checked_by_baseline(self):
        with closing(sqlite3.connect(self.path)) as connection:
            connection.row_factory = sqlite3.Row
            for migration in store_module.MIGRATIONS[:5]:
                migration(connection)
            connection.execute("PRAGMA user_version = 5")
            connection.execute(
                """
                INSERT INTO github_pr_sync (
                    guild_id, repository_id, pr_number, pr_etag, timeline_etag,
                    timeline_page, last_timeline_at, last_event_ids,
                    observed_assignee_ids, last_head_sha, notified_review_ids, updated_at
                ) VALUES (10, 77, 1, '"e1"', '"t1"', 1, ?, '[]', '[]', NULL, '[]', ?)
                """,
                (self.now.isoformat(), self.now.isoformat()),
            )
            connection.execute(
                """
                INSERT INTO github_pr_sync (
                    guild_id, repository_id, pr_number, pr_etag, timeline_etag,
                    timeline_page, last_timeline_at, last_event_ids,
                    observed_assignee_ids, last_head_sha, notified_review_ids, updated_at
                ) VALUES (10, 77, 2, '"e2"', NULL, 1, NULL, '[]', '[]', NULL, '[]', ?)
                """,
                (self.now.isoformat(),),
            )
            connection.commit()

        await self.store.initialize()
        baselined = await self.store.get_pr_sync_state(10, 77, 1)
        unbaselined = await self.store.get_pr_sync_state(10, 77, 2)
        assert baselined is not None and unbaselined is not None
        self.assertTrue(baselined.initial_reviews_checked)
        self.assertFalse(unbaselined.initial_reviews_checked)

    async def test_claim_respect_exclusions_rejects_declined_member_atomically(self):
        await self.store.initialize()
        ticket = await self.store.create_ticket(
            models.NewTicket(
                guild_id=10,
                channel_id=20,
                author_id=1,
                pr_title="Fix bug",
                pr_url="https://github.com/org/repo/pull/5",
                team_display="",
                routing_mode=models.RoutingMode.NONE,
                direct_target_id=None,
                team_ids=(),
                created_at=self.now,
                repository_id=77,
                pr_number=5,
                repository_full_name="org/repo",
            )
        )
        await self.store.activate_ticket(
            ticket.ticket_id,
            message_id=30,
            thread_id=40,
            protection_until=self.now,
            next_action=None,
            next_action_at=None,
            updated_at=self.now,
        )
        await self.store.decline(ticket.ticket_id, 2, self.now)

        rejected = await self.store.claim(
            ticket.ticket_id,
            2,
            self.now + timedelta(seconds=10),
            self.now,
            queue_github_assign=True,
            respect_exclusions=True,
        )
        self.assertFalse(rejected)
        self.assertEqual(
            (await self.store.get_ticket(ticket.ticket_id)).state,
            models.TicketState.OPEN,
        )

        allowed = await self.store.claim(
            ticket.ticket_id,
            2,
            self.now + timedelta(seconds=10),
            self.now,
            queue_github_assign=False,
            respect_exclusions=False,
        )
        self.assertTrue(allowed)

    async def test_v6_to_v7_migration_and_schedule_github_direct_ping_nonpersistent_conn(self):
        with closing(sqlite3.connect(self.path)) as connection:
            connection.row_factory = sqlite3.Row
            for migration in store_module.MIGRATIONS[:6]:
                migration(connection)
            connection.execute("PRAGMA user_version = 6")
            connection.commit()

        nonpersistent = store_module.GitHubTicketsStore(
            self.path,
            connection_factory=lambda path, **_kw: sqlite3.connect(path),
        )
        self.addCleanup(nonpersistent.close)
        await nonpersistent.initialize()
        ticket = await nonpersistent.create_ticket(
            models.NewTicket(
                guild_id=10,
                channel_id=20,
                author_id=1,
                pr_title="Direct ping test",
                pr_url="https://github.com/org/repo/pull/7",
                team_display="",
                routing_mode=models.RoutingMode.AUTOMATIC,
                direct_target_id=None,
                team_ids=(),
                created_at=self.now,
                repository_id=77,
                pr_number=7,
                repository_full_name="org/repo",
            )
        )
        await nonpersistent.activate_ticket(
            ticket.ticket_id,
            message_id=31,
            thread_id=41,
            protection_until=self.now,
            next_action=None,
            next_action_at=None,
            updated_at=self.now,
        )
        scheduled = await nonpersistent.schedule_github_direct_ping(
            ticket.ticket_id,
            target_user_id=2,
            next_action_at=self.now,
            updated_at=self.now,
        )
        assert scheduled is not None
        self.assertEqual(scheduled.github_direct_target_id, 2)
        self.assertIsNone(scheduled.direct_target_id)

    async def test_verified_reclaim_deletes_inactive_unverified_and_blocks_steal(self):
        await self.store.initialize()
        await self.store.save_profile(
            guild_id=10,
            user_id=1,
            github_user_id=7001,
            github_username="alice",
            automatic_pings=False,
            updated_at=self.now,
            github_verified=False,
        )
        await self.store.record_org_invite_request(10, 1, 7001, "alice", self.now)

        with self.assertRaises(models.GitHubAccountAlreadyLinked):
            await self.store.save_profile(
                guild_id=10,
                user_id=2,
                github_user_id=7001,
                github_username="alice",
                automatic_pings=False,
                updated_at=self.now + timedelta(seconds=5),
                github_verified=False,
            )

        await self.store.save_profile(
            guild_id=10,
            user_id=2,
            github_user_id=None,
            github_username=None,
            automatic_pings=True,
            notify_pr_reviews=False,
            notify_pr_review_comments=True,
            notify_author_pushes=False,
            updated_at=self.now,
        )
        reclaimed_b = await self.store.link_verified_github_account(
            guild_id=10,
            user_id=2,
            github_user_id=7001,
            github_username="alice",
            updated_at=self.now + timedelta(seconds=10),
        )
        self.assertTrue(reclaimed_b.github_verified)
        self.assertEqual(
            (
                reclaimed_b.automatic_pings,
                reclaimed_b.notify_pr_reviews,
                reclaimed_b.notify_pr_review_comments,
                reclaimed_b.notify_author_pushes,
            ),
            (True, False, True, False),
        )
        reclaimed_a = await self.store.get_profile(10, 1)
        assert reclaimed_a is not None
        self.assertIsNone(reclaimed_a.github_username)
        self.assertFalse(reclaimed_a.automatic_pings)
        self.assertFalse(await self.store.has_org_invite_request(10, 1, 7001))

        with self.assertRaises(models.GitHubAccountAlreadyLinked):
            await self.store.link_verified_github_account(
                guild_id=10,
                user_id=3,
                github_user_id=7001,
                github_username="alice",
                updated_at=self.now + timedelta(seconds=20),
            )
        still_b = await self.store.get_profile(10, 2)
        assert still_b is not None
        self.assertTrue(still_b.github_verified)

    async def test_unverified_link_claims_only_free_accounts_and_yields_to_owner(self):
        await self.store.initialize()

        async def link(user_id, github_user_id, login):
            return await self.store.link_unverified_github_account(
                guild_id=10,
                user_id=user_id,
                github_user=github_app_module.GitHubUser(github_user_id, login),
                updated_at=self.now,
            )

        linked = await link(1, 7001, "alice")
        self.assertEqual((linked.github_user_id, linked.github_verified), (7001, False))
        with self.assertRaises(models.GitHubAccountAlreadyLinked):
            await link(2, 7001, "alice")
        self.assertEqual((await link(1, 7002, "bob")).github_user_id, 7002)

        await self.store.link_verified_github_account(
            guild_id=10,
            user_id=2,
            github_user_id=7002,
            github_username="bob",
            updated_at=self.now,
        )
        self.assertIsNone(await self.store.get_profile(10, 1))
        with self.assertRaises(models.GitHubAccountAlreadyLinked):
            await link(1, 7002, "bob")
        with self.assertRaises(models.GitHubAccountAlreadyVerified):
            await link(2, 7003, "carol")
        kept = await self.store.get_profile(10, 2)
        assert kept is not None
        self.assertEqual((kept.github_user_id, kept.github_verified), (7002, True))

    async def test_verified_reclaim_clears_github_fields_keeping_active_ping_prefs(self):
        await self.store.initialize()
        await self.store.save_profile(
            guild_id=10,
            user_id=10,
            github_user_id=7002,
            github_username="bob",
            automatic_pings=True,
            notify_pr_reviews=False,
            notify_pr_review_comments=True,
            notify_author_pushes=False,
            updated_at=self.now,
            github_verified=False,
        )
        await self.store.record_org_invite_request(10, 10, 7002, "bob", self.now)

        new_owner = await self.store.link_verified_github_account(
            guild_id=10,
            user_id=11,
            github_user_id=7002,
            github_username="bob-real",
            updated_at=self.now + timedelta(seconds=30),
        )
        self.assertTrue(new_owner.github_verified)
        self.assertEqual(
            (
                new_owner.automatic_pings,
                new_owner.notify_pr_reviews,
                new_owner.notify_pr_review_comments,
                new_owner.notify_author_pushes,
            ),
            (True, True, True, True),
        )
        cleared = await self.store.get_profile(10, 10)
        assert cleared is not None
        self.assertEqual(
            (cleared.github_user_id, cleared.github_username, cleared.github_verified),
            (None, None, False),
        )
        self.assertEqual(
            (
                cleared.automatic_pings,
                cleared.notify_pr_reviews,
                cleared.notify_pr_review_comments,
                cleared.notify_author_pushes,
            ),
            (True, False, True, False),
        )
        self.assertFalse(await self.store.has_org_invite_request(10, 10, 7002))
        self.assertIsNone(self.store._profiles_cache[(10, 10)].github_user_id)
        snap = self.store._unpack_profile(self.store._coord.snapshot["profiles"][(10, 10)])
        self.assertIsNone(snap.github_user_id)

        unlinked = await self.store.save_profile(
            guild_id=10,
            user_id=10,
            github_user_id=7002,
            github_username="   ",
            automatic_pings=True,
            updated_at=self.now + timedelta(seconds=40),
            github_verified=True,
        )
        assert unlinked is not None
        self.assertFalse(unlinked.github_verified)
        self.assertIsNone(unlinked.github_user_id)

        # Legacy unverified login-only profile (github_user_id=None) is also reclaimed.
        await self.store.save_profile(
            guild_id=10,
            user_id=20,
            github_user_id=None,
            github_username="LegacyUser",
            automatic_pings=True,
            updated_at=self.now,
            github_verified=False,
        )
        claimed_legacy = await self.store.link_verified_github_account(
            guild_id=10,
            user_id=21,
            github_user_id=7003,
            github_username="legacyuser",
            updated_at=self.now + timedelta(seconds=50),
        )
        self.assertTrue(claimed_legacy.github_verified)
        self.assertIsNone(await self.store.get_profile(10, 20))

    async def test_update_profile_ping_preferences_preserves_github_identity_and_prunes_empty_rows(self):
        await self.store.initialize()
        await self.store.link_verified_github_account(
            guild_id=10,
            user_id=50,
            github_user_id=777,
            github_username="VerifiedDev",
            updated_at=self.now,
        )

        updated = await self.store.update_profile_ping_preferences(
            guild_id=10,
            user_id=50,
            automatic_pings=True,
            notify_pr_reviews=False,
            notify_pr_review_comments=True,
            notify_author_pushes=False,
            updated_at=self.now + timedelta(seconds=10),
        )
        assert updated is not None
        self.assertEqual(updated.github_user_id, 777)
        self.assertEqual(updated.github_username, "VerifiedDev")
        self.assertTrue(updated.github_verified)
        self.assertTrue(updated.automatic_pings)
        self.assertFalse(updated.notify_pr_reviews)
        self.assertTrue(updated.notify_pr_review_comments)
        self.assertFalse(updated.notify_author_pushes)

        reloaded = await self.store.get_profile(10, 50)
        self.assertEqual(reloaded, updated)
        snap = self.store._unpack_profile(self.store._coord.snapshot["profiles"][(10, 50)])
        self.assertEqual(snap, updated)

        # Unlinked profile with automatic_pings=True stores non-default choices; enabling every ping deletes the row.
        unlinked_on = await self.store.update_profile_ping_preferences(
            guild_id=10,
            user_id=60,
            automatic_pings=True,
            notify_pr_reviews=True,
            notify_pr_review_comments=False,
            notify_author_pushes=True,
            updated_at=self.now + timedelta(seconds=20),
        )
        assert unlinked_on is not None
        self.assertIsNone(unlinked_on.github_user_id)
        self.assertIsNone(unlinked_on.github_username)
        self.assertFalse(unlinked_on.github_verified)
        self.assertTrue(unlinked_on.automatic_pings)

        unlinked_defaults = await self.store.update_profile_ping_preferences(
            guild_id=10,
            user_id=60,
            automatic_pings=True,
            notify_pr_reviews=True,
            notify_pr_review_comments=True,
            notify_author_pushes=True,
            updated_at=self.now + timedelta(seconds=30),
        )
        self.assertIsNone(unlinked_defaults)
        self.assertIsNone(await self.store.get_profile(10, 60))
        self.assertNotIn((10, 60), self.store._profiles_cache)
        self.assertNotIn((10, 60), self.store._coord.snapshot["profiles"])

        # Turning automatic pings off before linking survives the link.
        await self.store.update_profile_ping_preferences(
            guild_id=10,
            user_id=61,
            automatic_pings=False,
            notify_pr_reviews=True,
            notify_pr_review_comments=True,
            notify_author_pushes=True,
            updated_at=self.now,
        )
        linked = await self.store.link_unverified_github_account(
            guild_id=10,
            user_id=61,
            github_user=github_app_module.GitHubUser(6100, "quiet-dev"),
            updated_at=self.now,
        )
        self.assertFalse(linked.automatic_pings)
