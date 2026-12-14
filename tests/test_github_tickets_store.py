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

    try:
        models = importlib.import_module(f"{GITHUBTICKETS_PACKAGE_NAME}.models")
        store = importlib.import_module(f"{GITHUBTICKETS_PACKAGE_NAME}.store")
    except (ImportError, ModuleNotFoundError):
        return None, None
    return models, store


models, store_module = _load_store_modules()


class GitHubTicketsStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "githubtickets.sqlite"
        self.store = (
            store_module.GitHubTicketsStore(self.path)
            if store_module is not None
            else None
        )
        self.now = datetime(2026, 8, 26, 10, 0, tzinfo=timezone.utc)

    async def test_list_profiles_includes_all_preferences_only_in_requested_guild(self):
        await self.store.initialize()
        category = await self.store.add_category(42, "python", self.now)
        expected = []
        for guild_id, user_id, enabled in ((42, 20, True), (42, 10, False), (43, 30, False)):
            profile = await self.store.save_profile(
                guild_id=guild_id,
                user_id=user_id,
                github_username=f"developer{user_id}",
                category_ids=(category.category_id,) if enabled else (),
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
        self.assertIsNotNone(self.store, "the GitHub Tickets store interface is missing")
        with closing(sqlite3.connect(self.path)) as connection:
            connection.execute(f"PRAGMA user_version = {store_module.SCHEMA_VERSION + 1}")

        with self.assertRaisesRegex(ValueError, f"newer than supported version {store_module.SCHEMA_VERSION}"):
            await self.store.initialize()

    async def test_categories_normalize_validate_and_enforce_guild_limit(self):
        await self.store.initialize()

        category = await self.store.add_category(10, "  ReNDeRiNG  ", self.now)

        self.assertEqual(category.name, "rendering")
        self.assertEqual(await self.store.list_categories(10), (category,))
        self.assertEqual(await self.store.list_categories(20), ())
        with self.assertRaises(models.CategoryAlreadyExists):
            await self.store.add_category(10, "RENDERING", self.now)
        with self.assertRaises(models.InvalidCategoryName):
            await self.store.add_category(10, "   ", self.now)
        with self.assertRaises(models.InvalidCategoryName):
            await self.store.add_category(10, f" {'x' * 101} ", self.now)
        longest = await self.store.add_category(20, f" {'X' * 100} ", self.now)
        self.assertEqual(longest.name, "x" * 100)

        for index in range(24):
            await self.store.add_category(10, f"category-{index}", self.now)
        with self.assertRaises(models.CategoryLimitReached):
            await self.store.add_category(10, "one-too-many", self.now)
        self.assertEqual(len(await self.store.list_categories(10)), 25)

    async def test_empty_profile_is_canonicalized_to_no_row(self):
        await self.store.initialize()
        category = await self.store.add_category(10, "python", self.now)
        saved = await self.store.save_profile(
            guild_id=10,
            user_id=100,
            github_username=" nova ",
            category_ids=(category.category_id,),
            automatic_pings=True,
            updated_at=self.now,
        )

        self.assertEqual(saved.github_username, "nova")
        self.assertEqual(saved.category_ids, (category.category_id,))
        self.assertTrue(saved.automatic_pings)

        cleared = await self.store.save_profile(
            guild_id=10,
            user_id=100,
            github_username="   ",
            category_ids=(),
            automatic_pings=False,
            updated_at=self.now,
        )

        self.assertIsNone(cleared)
        self.assertIsNone(await self.store.get_profile(10, 100))

    async def test_delete_profile_is_guild_scoped_and_preserves_ticket_records(self):
        await self.store.initialize()
        category = await self.store.add_category(10, "python", self.now)
        other_category = await self.store.add_category(20, "python", self.now)
        for guild_id, category_id in (
            (10, category.category_id),
            (20, other_category.category_id),
        ):
            await self.store.save_profile(
                guild_id=guild_id,
                user_id=100,
                github_username="nova",
                category_ids=(category_id,),
                automatic_pings=True,
                updated_at=self.now,
            )
        ping_ticket = await self._create_open_ticket(author_id=100)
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
        exclusion_ticket = await self._create_open_ticket(author_id=200)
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
        with closing(sqlite3.connect(self.path)) as connection:
            remaining_links = connection.execute(
                """
                SELECT COUNT(*)
                FROM profile_categories
                WHERE guild_id = ? AND user_id = ?
                """,
                (10, 100),
            ).fetchone()[0]
        self.assertEqual(remaining_links, 0)

    async def _create_open_ticket(
        self,
        *,
        guild_id: int = 10,
        channel_id: int = 20,
        author_id: int = 100,
        category_ids: tuple[int, ...] = (),
        category_display: str = "",
        routing_mode=None,
        direct_target_id: int | None = None,
        next_action_at: datetime | None = None,
    ):
        selected_routing_mode = routing_mode or models.RoutingMode.AUTOMATIC
        ticket = await self.store.create_ticket(
            models.NewTicket(
                guild_id=guild_id,
                channel_id=channel_id,
                author_id=author_id,
                pr_title="Improve rendering",
                pr_url="https://example.test/pull/1",
                category_display=category_display,
                routing_mode=selected_routing_mode,
                direct_target_id=direct_target_id,
                category_ids=category_ids,
                created_at=self.now,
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
        for automatic in (False, True):
            with self.subTest(automatic=automatic):
                ticket = await self._create_open_ticket(next_action_at=self.now)
                await self.store.reserve_ping(
                    ticket.ticket_id, target_user_id=500,
                    presence_tier=models.PresenceTier.IDLE if automatic else None,
                    automatic=automatic, reserved_at=self.now,
                    response_deadline=self.now + timedelta(minutes=5), maximum_pings=3,
                )
                before = await self.store.get_ticket(ticket.ticket_id)
                self.assertFalse(await self.store.cancel_pending_automatic_ping(
                    ticket.ticket_id, 600, self.now,
                ))
                self.assertEqual(await self.store.get_ticket(ticket.ticket_id), before)
                self.assertEqual(await self.store.cancel_pending_automatic_ping(
                    ticket.ticket_id, 500, self.now,
                ), automatic)
                restarted = store_module.GitHubTicketsStore(self.path)
                await restarted.initialize()
                current = await restarted.get_ticket(ticket.ticket_id)
                if automatic:
                    for field in (
                        "pending_target_id", "pending_presence_tier", "pending_ping_automatic",
                        "pending_ping_reserved_at", "pending_response_deadline",
                    ):
                        self.assertIsNone(getattr(current, field))
                    self.assertEqual(current.next_action, before.next_action)
                    self.assertEqual(current.next_action_at, before.next_action_at)
                    self.assertEqual(current.ping_count, 0)
                    self.assertEqual(await restarted.list_pings(ticket.ticket_id), ())
                    self.assertFalse(await restarted.cancel_pending_automatic_ping(
                        ticket.ticket_id, 500, self.now,
                    ))
                else:
                    self.assertEqual(current, before)

    async def test_candidate_history_batches_all_persisted_facts_in_candidate_order(self):
        await self.store.initialize()
        rendering = await self.store.add_category(10, "rendering", self.now)
        python = await self.store.add_category(10, "python", self.now)
        target = await self._create_open_ticket(
            category_ids=(rendering.category_id, python.category_id),
            category_display="rendering, python",
        )
        for user_id, category_ids, automatic in (
            (101, (rendering.category_id, python.category_id), True),
            (102, (rendering.category_id,), False),
            (104, (python.category_id,), True),
        ):
            await self.store.save_profile(
                guild_id=10,
                user_id=user_id,
                github_username=None,
                category_ids=category_ids,
                automatic_pings=automatic,
                updated_at=self.now,
            )

        assignment = await self._create_open_ticket(author_id=201)
        await self.store.claim(assignment.ticket_id, 101, self.now, self.now)
        other_guild_assignment = await self._create_open_ticket(
            guild_id=20,
            channel_id=30,
            author_id=202,
        )
        await self.store.claim(other_guild_assignment.ticket_id, 101, self.now, self.now)

        last_ping_at = self.now - timedelta(hours=1)
        history_ticket = await self._create_open_ticket(author_id=203)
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
            target.ticket_id,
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
        histories = await traced_store.candidate_history(
            target.ticket_id,
            (103, 101, 102, 104, 101),
        )

        self.store.open()
        self.addCleanup(self.store.close)
        for _ in range(2):
            self.assertEqual(
                await self.store.candidate_history(target.ticket_id, (103, 101, 102, 104)), histories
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

    async def test_list_profiles_for_category_is_guild_scoped_and_ordered(self):
        await self.store.initialize()
        category = await self.store.add_category(10, "rendering", self.now)
        other = await self.store.add_category(10, "python", self.now)
        for user_id, categories in (
            (200, (category.category_id, other.category_id)),
            (100, (category.category_id,)),
            (300, (other.category_id,)),
        ):
            await self.store.save_profile(
                guild_id=10,
                user_id=user_id,
                github_username=str(user_id),
                category_ids=categories,
                automatic_pings=False,
                updated_at=self.now,
            )

        profiles = await self.store.list_profiles_for_category(10, category.category_id)

        self.assertEqual(tuple(profile.user_id for profile in profiles), (100, 200))
        self.assertEqual(profiles[1].category_ids, (other.category_id, category.category_id))
        self.assertEqual(await self.store.list_profiles_for_category(20, category.category_id), ())

    async def test_list_profiles_by_github_username_is_exact_scoped_and_ordered(self):
        await self.store.initialize()
        for guild_id, user_id, github_username in (
            (10, 300, "Nova"),
            (10, 100, "NOVA"),
            (10, 200, "nova-extra"),
            (20, 50, "nova"),
        ):
            await self.store.save_profile(
                guild_id=guild_id,
                user_id=user_id,
                github_username=github_username,
                category_ids=(),
                automatic_pings=False,
                updated_at=self.now,
            )

        profiles = await self.store.list_profiles_by_github_username(10, "  nOvA  ")

        self.assertEqual(tuple(profile.user_id for profile in profiles), (100, 300))
        self.assertEqual(
            await self.store.list_profiles_by_github_username(10, "nova-e"),
            (),
        )
        self.assertEqual(
            await self.store.list_profiles_by_github_username(10, "   "),
            (),
        )

    async def test_list_matching_profiles_requires_all_categories_and_automatic_pings(self):
        await self.store.initialize()
        rendering = await self.store.add_category(10, "rendering", self.now)
        python = await self.store.add_category(10, "python", self.now)
        other_guild = await self.store.add_category(20, "rendering", self.now)
        for guild_id, user_id, category_ids, automatic_pings in (
            (10, 100, (rendering.category_id, python.category_id), True),
            (10, 101, (rendering.category_id,), True),
            (10, 102, (rendering.category_id, python.category_id), False),
            (20, 100, (other_guild.category_id,), True),
        ):
            await self.store.save_profile(
                guild_id=guild_id,
                user_id=user_id,
                github_username=str(user_id),
                category_ids=category_ids,
                automatic_pings=automatic_pings,
                updated_at=self.now,
            )

        profiles = await self.store.list_matching_profiles(
            10,
            (python.category_id, rendering.category_id, python.category_id),
        )

        self.assertEqual(tuple(profile.user_id for profile in profiles), (100,))
        self.assertEqual(
            profiles[0].category_ids,
            (python.category_id, rendering.category_id),
        )
        self.assertEqual(await self.store.list_matching_profiles(10, ()), ())
        self.assertEqual(
            await self.store.list_matching_profiles(10, (other_guild.category_id,)),
            (),
        )

    async def test_category_rename_preserves_profiles_and_active_ticket_links(self):
        await self.store.initialize()
        category = await self.store.add_category(10, "rendring", self.now)
        await self.store.save_profile(
            guild_id=10,
            user_id=100,
            github_username=None,
            category_ids=(category.category_id,),
            automatic_pings=True,
            updated_at=self.now,
        )
        ticket = await self._create_open_ticket(
            category_ids=(category.category_id,),
            category_display="rendring",
        )

        renamed = await self.store.rename_category(10, " ReNDrInG ", " Rendering ")

        self.assertIsNotNone(renamed)
        self.assertEqual(renamed.category_id, category.category_id)
        self.assertEqual(renamed.created_at, category.created_at)
        self.assertEqual(renamed.name, "rendering")
        profile = await self.store.get_profile(10, 100)
        reloaded_ticket = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual(profile.category_ids, (category.category_id,))
        self.assertEqual(reloaded_ticket.category_ids, (category.category_id,))
        self.assertEqual(reloaded_ticket.category_display, "rendring")

    async def test_category_rename_is_guild_scoped_and_validates_the_new_name(self):
        await self.store.initialize()
        rendering = await self.store.add_category(10, "rendering", self.now)
        python = await self.store.add_category(10, "python", self.now)
        other_guild = await self.store.add_category(20, "rendering", self.now)

        self.assertIsNone(await self.store.rename_category(20, "python", "scala"))
        self.assertEqual(
            await self.store.rename_category(10, " RENDERING ", "rendering"),
            rendering,
        )
        with self.assertRaises(models.CategoryAlreadyExists):
            await self.store.rename_category(10, "rendering", " PYTHON ")
        with self.assertRaises(models.InvalidCategoryName):
            await self.store.rename_category(10, "rendering", "   ")
        with self.assertRaises(models.InvalidCategoryName):
            await self.store.rename_category(10, "rendering", "x" * 101)

        self.assertEqual(
            await self.store.list_categories(10),
            (python, rendering),
        )
        self.assertEqual(await self.store.list_categories(20), (other_guild,))

    async def test_category_deletion_removes_routing_links_but_preserves_snapshot(self):
        await self.store.initialize()
        rendering = await self.store.add_category(10, "rendering", self.now)
        python = await self.store.add_category(10, "python", self.now)
        await self.store.save_profile(
            guild_id=10,
            user_id=100,
            github_username=None,
            category_ids=(rendering.category_id, python.category_id),
            automatic_pings=True,
            updated_at=self.now,
        )
        await self.store.save_profile(
            guild_id=10,
            user_id=101,
            github_username=None,
            category_ids=(rendering.category_id,),
            automatic_pings=True,
            updated_at=self.now,
        )
        ticket = await self._create_open_ticket(
            category_ids=(rendering.category_id, python.category_id),
            category_display="rendering, python",
        )

        self.assertTrue(await self.store.delete_category(rendering.category_id))

        reloaded = await self.store.get_ticket(ticket.ticket_id)
        profile = await self.store.get_profile(10, 100)
        self.assertEqual(reloaded.category_display, "rendering, python")
        self.assertEqual(reloaded.category_ids, (python.category_id,))
        self.assertEqual(profile.category_ids, (python.category_id,))
        self.assertIsNone(await self.store.get_profile(10, 101))

    async def test_concurrent_claims_have_exactly_one_winner(self):
        await self.store.initialize()
        ticket = await self._create_open_ticket()
        other_store = store_module.GitHubTicketsStore(self.path)
        await other_store.initialize()

        first, second = await asyncio.gather(
            self.store.claim(ticket.ticket_id, 101, self.now, self.now),
            other_store.claim(ticket.ticket_id, 102, self.now, self.now),
        )

        self.assertEqual(sum((first, second)), 1)
        reloaded = await self.store.get_ticket(ticket.ticket_id)
        self.assertEqual(reloaded.state, models.TicketState.CLAIMED)
        self.assertIn(reloaded.assignee_id, (101, 102))

    async def test_pending_deadline_rebase_preserves_recovery_marker_and_checks_target(self):
        await self.store.initialize()
        ticket = await self._create_open_ticket(next_action_at=self.now)
        await self.store.reserve_ping(
            ticket.ticket_id, target_user_id=400,
            presence_tier=models.PresenceTier.ONLINE, automatic=True,
            reserved_at=self.now, response_deadline=self.now + timedelta(minutes=5),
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
        first = await self._create_open_ticket(author_id=100)
        second = await self._create_open_ticket(author_id=200)

        self.assertTrue(await self.store.decline(first.ticket_id, 300, self.now))
        self.assertEqual(
            await self.store.list_exclusions(first.ticket_id),
            (models.TicketExclusion(first.ticket_id, 300, models.ExclusionReason.DECLINED, self.now),),
        )
        self.assertEqual(await self.store.list_exclusions(second.ticket_id), ())

        self.assertTrue(await self.store.claim(first.ticket_id, 301, self.now, self.now))
        former_assignee = await self.store.unassign(
            first.ticket_id,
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
        pending = await self.store.get_ticket(first.ticket_id)
        self.assertEqual(pending.ping_count, 0)
        self.assertEqual(await self.store.list_pings(first.ticket_id), ())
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
            [(item.user_id, item.reason) for item in await self.store.list_exclusions(ticket.ticket_id)],
            [(400, models.ExclusionReason.TIMED_OUT)],
        )

    async def test_deadlines_and_active_tickets_survive_reopening(self):
        await self.store.initialize()
        deadline = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        ticket = await self._create_open_ticket(next_action_at=deadline)

        reopened = store_module.GitHubTicketsStore(self.path)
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

        self.assertEqual(
            await self.store.get_ticket_by_message_id(ticket.message_id),
            ticket,
        )
        self.assertEqual(
            await self.store.get_ticket_by_thread_id(ticket.thread_id),
            ticket,
        )
        self.assertIsNone(await self.store.get_ticket_by_message_id(9999))
        self.assertIsNone(await self.store.get_ticket_by_thread_id(9999))

    async def test_ticket_public_tokens_are_opaque_unique_and_restart_stable(self):
        await self.store.initialize()
        first = await self._create_open_ticket()
        second = await self._create_open_ticket()

        self.assertTrue(first.public_token)
        self.assertFalse(first.public_token.isdecimal())
        self.assertNotEqual(first.public_token, second.public_token)
        self.assertEqual(
            (await self.store.get_ticket_by_public_token(first.public_token)).ticket_id,
            first.ticket_id,
        )

        reopened = store_module.GitHubTicketsStore(self.path)
        await reopened.initialize()
        persisted = await reopened.get_ticket(first.ticket_id)
        self.assertEqual(persisted.public_token, first.public_token)
        self.assertEqual(
            (await reopened.get_ticket_by_public_token(first.public_token)).ticket_id,
            first.ticket_id,
        )

    async def test_finishing_and_deletion_are_terminal(self):
        await self.store.initialize()
        ticket = await self._create_open_ticket()

        self.assertTrue(await self.store.begin_finishing(ticket.ticket_id, self.now))
        self.assertFalse(await self.store.claim(ticket.ticket_id, 101, self.now, self.now))
        self.assertTrue(await self.store.delete_ticket(ticket.ticket_id))
        self.assertIsNone(await self.store.get_ticket(ticket.ticket_id))
        self.assertFalse(await self.store.delete_ticket(ticket.ticket_id))

    async def test_warm_category_and_profile_caches_serve_modals_while_store_lock_is_busy(self):
        await self.store.initialize()
        category = await self.store.add_category(100, "rendering", self.now)
        await self.store.save_profile(
            guild_id=100,
            user_id=50,
            github_username="alice",
            category_ids=(category.category_id,),
            automatic_pings=True,
            updated_at=self.now,
        )

        # Fresh store instance warmed by initialize() serves immediately even under a busy lock
        reopened = store_module.GitHubTicketsStore(self.path)
        await reopened.initialize()
        async with reopened._lock:
            categories = await asyncio.wait_for(reopened.list_categories(100), timeout=1.0)
            profile = await asyncio.wait_for(reopened.get_profile(100, 50), timeout=1.0)
        self.assertEqual([c.name for c in categories], ["rendering"])
        self.assertIsNotNone(profile)
        self.assertEqual(profile.github_username, "alice")

    async def test_cancelled_category_mutation_still_updates_cache_after_commit(self):
        await self.store.initialize()
        self.assertEqual(await self.store.list_categories(100), ())

        entered = threading.Event()
        proceed = threading.Event()
        real_add = self.store._add_category_sync

        def slow_add(guild_id, name, created_at):
            created = real_add(guild_id, name, created_at)
            entered.set()
            proceed.wait(5)
            return created

        self.store._add_category_sync = slow_add
        task = asyncio.create_task(self.store.add_category(100, "mixins", self.now))
        await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        proceed.set()
        with self.assertRaises(asyncio.CancelledError):
            await task

        categories = await self.store.list_categories(100)
        self.assertEqual([c.name for c in categories], ["mixins"])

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
                github_username="alice",
                category_ids=(),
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
            github_username="alice",
            category_ids=(),
            automatic_pings=False,
            updated_at=self.now,
        )

        reloaded = store_module.GitHubTicketsStore(self.path)
        await reloaded.initialize()
        self.assertIsNotNone(await reloaded.get_profile(100, 50))

        # Simulate a pre-reload view clearing the profile via the old store instance
        await self.store.save_profile(
            guild_id=100,
            user_id=50,
            github_username=None,
            category_ids=(),
            automatic_pings=False,
            updated_at=self.now + timedelta(minutes=1),
        )
        self.assertIsNone(await reloaded.get_profile(100, 50))

    async def test_failed_category_reload_rolls_back_instead_of_leaving_stale_cache(self):
        await self.store.initialize()
        real_load = self.store._load_guild_categories_with_conn
        failed_once = {"done": False}

        def fail_once(connection, guild_id):
            if not failed_once["done"]:
                failed_once["done"] = True
                raise sqlite3.OperationalError("transient read failure")
            return real_load(connection, guild_id)

        self.store._load_guild_categories_with_conn = fail_once
        with self.assertRaises(sqlite3.OperationalError):
            await self.store.add_category(100, "rendering", self.now)

        # Transaction rolled back, so cache and DB match and retry succeeds cleanly
        self.assertEqual(await self.store.list_categories(100), ())
        created = await self.store.add_category(100, "rendering", self.now)
        self.assertEqual(created.name, "rendering")
        self.assertEqual([c.name for c in await self.store.list_categories(100)], ["rendering"])

    async def test_rename_category_updates_cached_profile_category_order(self):
        await self.store.initialize()
        cat_a = await self.store.add_category(100, "a", self.now)
        cat_b = await self.store.add_category(100, "b", self.now)
        await self.store.save_profile(
            guild_id=100,
            user_id=50,
            github_username="alice",
            category_ids=(cat_a.category_id, cat_b.category_id),
            automatic_pings=True,
            updated_at=self.now,
        )

        await self.store.rename_category(100, "a", "z")
        cached = await self.store.get_profile(100, 50)
        direct = self.store._get_profile_sync(100, 50)
        self.assertIsNotNone(cached)
        self.assertIsNotNone(direct)
        self.assertEqual(cached.category_ids, (cat_b.category_id, cat_a.category_id))
        self.assertEqual(cached.category_ids, direct.category_ids)

    async def test_reimported_store_sees_clear_profile_from_pre_reload_instance(self):
        await self.store.initialize()
        await self.store.save_profile(
            guild_id=100,
            user_id=50,
            github_username="alice",
            category_ids=(),
            automatic_pings=False,
            updated_at=self.now,
        )

        # Simulate Red cog reload purging NHCogs.* modules from sys.modules
        saved_modules = {
            name: sys.modules.pop(name)
            for name in list(sys.modules)
            if name in {"NHCogs.storage", "NHCogs.githubtickets.store", "NHCogs.githubtickets.models"}
        }
        try:
            reloaded_store_module = importlib.import_module("NHCogs.githubtickets.store")
            self.assertIsNot(reloaded_store_module, store_module)
            reloaded_store = reloaded_store_module.GitHubTicketsStore(self.path)
            await reloaded_store.initialize()
            self.assertIsNotNone(await reloaded_store.get_profile(100, 50))

            # Pre-reload view clears profile via the old store instance
            await self.store.save_profile(
                guild_id=100,
                user_id=50,
                github_username=None,
                category_ids=(),
                automatic_pings=False,
                updated_at=self.now + timedelta(minutes=1),
            )
            # Even while reloaded_store._lock is busy, modal reads serve from RAM snapshot
            # and unpack only the requested entry instead of rebuilding all guilds.
            await self.store.save_profile(
                guild_id=101,
                user_id=51,
                github_username="bob",
                category_ids=(),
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
                    await asyncio.wait_for(reloaded_store.list_categories(100), timeout=1.0),
                    (),
                )
            # Redaction on reloaded_store evicts local RAM even when _cache_generation lags
            await reloaded_store.redact_user(
                51,
                protection_until_by_guild={},
                updated_at=self.now + timedelta(minutes=3),
            )
            self.assertNotIn((101, 51), reloaded_store._profiles_cache)
        finally:
            for name in ("NHCogs.storage", "NHCogs.githubtickets.store", "NHCogs.githubtickets.models"):
                sys.modules.pop(name, None)
            sys.modules.update(saved_modules)
