import asyncio
import importlib
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from tests.githubtickets_loader import isolated_githubtickets_modules
from tests.harness import _Bot


class FakeBot(_Bot):
    def __init__(self, *, ready=False):
        super().__init__(ready=ready)
        self.channels = {}
        self.guild_map = {}
        self.fetch_calls = 0

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)

    def get_partial_messageable(self, channel_id):
        return self.channels[channel_id]

    def get_guild(self, guild_id):
        return self.guild_map.get(guild_id)

    async def fetch_channel(self, _channel_id):
        self.fetch_calls += 1
        raise AssertionError("startup must not fetch Discord objects")


class FakeInteractionResponse:
    def __init__(self):
        self.messages = []
        self.modals = []
        self.defer_calls = 0

    def is_done(self):
        return self.defer_calls > 0 or bool(self.messages) or bool(self.modals)

    async def defer(self, **_kwargs):
        self.defer_calls += 1

    async def send_message(self, content=None, **kwargs):
        self.messages.append((content, kwargs))

    async def send_modal(self, modal):
        self.modals.append(modal)


class PresenceMember:
    def __init__(self, user_id, *, eligible=True, status=None, manager=False):
        self.id = user_id
        self.roles = [SimpleNamespace(id=99)] if eligible else []
        self.guild_permissions = SimpleNamespace(manage_messages=manager)
        self._status = status
        self.status_reads = 0

    @property
    def status(self):
        if self._status is None:
            raise AssertionError("presence must only be read for eligible volunteers")
        self.status_reads += 1
        return SimpleNamespace(value=self._status)


class RoutingGuild:
    id = 10
    chunked = True
    unavailable = False

    def __init__(self, members):
        self._members = {member.id: member for member in members}
        self.member_count = len(self._members)
        self.members = mock.MagicMock()
        self.members.__len__.side_effect = self._members.__len__
        self.members.__iter__.side_effect = AssertionError("routing must not scan the cache")
        self.lookups = []

    def get_member(self, user_id):
        self.lookups.append(user_id)
        return self._members.get(user_id)


class FakeInteraction:
    def __init__(self, *, user_id=100, role_ids=(), manage_messages=False):
        self.guild_id = 10
        self.user = SimpleNamespace(
            id=user_id,
            roles=[SimpleNamespace(id=role_id) for role_id in role_ids],
            guild_permissions=SimpleNamespace(manage_messages=manage_messages),
        )
        self.response = FakeInteractionResponse()
        self.original_edits = []

    async def edit_original_response(self, **kwargs):
        self.original_edits.append(kwargs)


class CachedMessage:
    def __init__(self, message_id=40):
        self.id = message_id
        self.edit_calls = []
        self.delete_calls = 0

    async def edit(self, **kwargs):
        self.edit_calls.append(kwargs)

    async def delete(self):
        self.delete_calls += 1


class CachedChannel:
    def __init__(self, channel_id=20):
        self.id = channel_id
        self.message = CachedMessage()

    def get_partial_message(self, message_id):
        self.message.id = message_id
        return self.message


class CachedThread:
    def __init__(self, thread_id=50):
        self.id = thread_id
        self.send_calls = []
        self.delete_calls = 0

    async def send(self, content, **kwargs):
        self.send_calls.append((content, kwargs))

    async def delete(self):
        self.delete_calls += 1


class GitHubTicketsLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_ticket_error_without_guild_is_not_broadcast(self):
        with TemporaryDirectory() as directory:
            with isolated_githubtickets_modules(Path(directory)) as module:
                support = SimpleNamespace(
                    report_global_error=mock.AsyncMock(),
                    report_operational_error=mock.AsyncMock(),
                    handle_command_error=mock.AsyncMock(),
                )
                cog = module.githubtickets.GitHubTickets(FakeBot(ready=False), support)
                await cog.store.initialize()

                with self.assertLogs(module.githubtickets.log, level="ERROR") as logs:
                    await cog._report_deadline_error(
                        1, RuntimeError("private ticket detail")
                    )

                self.assertTrue(any("Removed ticket 1" in message for message in logs.output))
                self.assertEqual(support.report_global_error.await_count, 0)
                self.assertEqual(support.report_operational_error.await_count, 0)

                cog.store.get_ticket = mock.AsyncMock(
                    side_effect=RuntimeError("store unavailable")
                )
                with self.assertLogs(module.githubtickets.log, level="ERROR"):
                    await cog._report_deadline_error(
                        1, RuntimeError("private ticket detail")
                    )

                self.assertEqual(support.report_global_error.await_count, 0)
                self.assertEqual(support.report_operational_error.await_count, 0)

    def setUp(self):
        self.temporary_directory = TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.data_path = Path(self.temporary_directory.name)

    async def test_loading_without_a_server_retires_only_ticket_buttons(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot()
            ticket_view = mock.Mock(children=[SimpleNamespace(custom_id="githubtickets:token:claim")])
            other_view = mock.Mock(children=[SimpleNamespace(custom_id=None), SimpleNamespace(custom_id="verify")])
            bot.persistent_views = [ticket_view, other_view]
            support = mock.Mock()
            support.config.githubtickets_guild_id = mock.AsyncMock(return_value=None)
            cog = modules.githubtickets.GitHubTickets(bot, support)
            await cog.cog_load()
            try:
                ticket_view.stop.assert_called_once_with()
                other_view.stop.assert_not_called()
            finally:
                await cog.cog_unload()

    async def test_ticket_click_deferred_across_reload_cannot_claim_for_direct_reviewer(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot()
            support = mock.Mock(report_operational_error=mock.AsyncMock())
            support.config.githubtickets_guild_id = mock.AsyncMock(side_effect=[10, None])
            cog = modules.githubtickets.GitHubTickets(bot, support)
            await cog.cog_load()
            self.addCleanup(cog.store.close)
            now = datetime.now(timezone.utc)
            ticket = await cog.store.create_ticket(modules.models.NewTicket(
                guild_id=10, channel_id=20, author_id=500, pr_title="Title",
                pr_url="https://example.test/1", team_display="",
                routing_mode=modules.models.RoutingMode.DIRECT_WAIT, direct_target_id=100,
                team_ids=(), created_at=now,
            ))
            await cog.store.activate_ticket(
                ticket.ticket_id, message_id=40, thread_id=50, protection_until=now,
                next_action=None, next_action_at=None, updated_at=now,
            )
            view = cog._ticket_view(await cog.store.get_ticket(ticket.ticket_id))
            interaction = FakeInteraction(user_id=100)
            interaction.client = bot
            interaction.followup = SimpleNamespace(send=mock.AsyncMock())
            self.assertTrue(await view.interaction_check(interaction))
            disabled = modules.githubtickets.GitHubTickets(bot, support)

            async def reload_while_deferring():
                await cog.cog_unload()
                await disabled.cog_load()

            interaction.response.defer = reload_while_deferring
            try:
                await view.children[0].callback(interaction)
                saved = await disabled.store.get_ticket(ticket.ticket_id)
                self.assertIs(saved.state, modules.models.TicketState.OPEN)
                interaction.followup.send.assert_awaited_once_with(
                    modules.presentation.TICKET_NOT_ACTIVE, ephemeral=True,
                )
                support.report_operational_error.assert_not_awaited()
            finally:
                await disabled.cog_unload()

    async def test_unload_drains_admitted_actions_and_refuses_pending_lookups(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot()
            support = mock.Mock()
            support.config.githubtickets_guild_id = mock.AsyncMock(return_value=10)
            cog = modules.githubtickets.GitHubTickets(bot, support)
            await cog.cog_load()
            started, looking_up = asyncio.Event(), asyncio.Event()
            finish_lookup, finish_write, finish_callback = asyncio.Event(), asyncio.Event(), asyncio.Event()

            async def lookup(token):
                if token == "pending":
                    looking_up.set()
                    await finish_lookup.wait()
                return SimpleNamespace(ticket_id=40, guild_id=10)

            async def finish_action(ticket_id, actor, *, selected_id=None):
                started.set()
                await finish_write.wait()
                return modules.coordinator.TicketResult(True)

            cog.store.get_ticket_by_public_token = mock.AsyncMock(side_effect=lookup)
            cog.coordinator.unassign = mock.AsyncMock(side_effect=finish_action)
            actor = modules.coordinator.TicketActor(100, False, False)

            async def click():
                result = await cog._unassign_ticket("active", actor)
                await finish_callback.wait()
                return result

            active = asyncio.create_task(click())
            pending = asyncio.create_task(cog._unassign_ticket("pending", actor))
            await asyncio.wait_for(started.wait(), 2)
            await asyncio.wait_for(looking_up.wait(), 2)
            unloading = asyncio.create_task(cog.cog_unload())
            await asyncio.sleep(0)
            finish_lookup.set()
            refused = await asyncio.wait_for(pending, 2)
            self.assertFalse(refused.success)
            self.assertFalse(unloading.done())
            finish_write.set()
            await asyncio.wait_for(unloading, 2)
            finish_callback.set()
            self.assertTrue((await active).success)
            cog.coordinator.unassign.assert_awaited_once_with(40, actor, selected_id=None)

    async def test_disabled_runtime_keeps_saved_settings_but_does_not_start_or_register(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot(ready=True)
            support = mock.Mock()
            support.config.githubtickets_guild_id = mock.AsyncMock(return_value=None)
            cog = modules.githubtickets.GitHubTickets(bot, support)
            settings = cog.config.guild_from_id(10)
            await settings.set_raw("ticket_channel_id", value=20)
            await settings.set_raw("participant_role_ids", value=[99, 100])
            await settings.set_raw("invite_ping_target_type", value="role")
            await settings.set_raw("invite_ping_target_id", value=99)
            await cog.cog_load()
            try:
                self.assertIsNone(bot.tree.get_command("newticket", type="chat_input"))
                self.assertIsNone(cog._startup_task)
                await cog.on_guild_role_delete(SimpleNamespace(guild=SimpleNamespace(id=10), id=99))
                self.assertEqual(await settings.ticket_channel_id(), 20)
                self.assertEqual(await settings.participant_role_ids(), [100])
                self.assertIsNone(await settings.invite_ping_target_type())
                self.assertIsNone(await settings.invite_ping_target_id())
                self.assertNotIn(10, cog._participant_roles)
                self.assertFalse(await cog.cog_check(SimpleNamespace(
                    guild=SimpleNamespace(id=10), author=object(),
                    channel=SimpleNamespace(permissions_for=lambda _: SimpleNamespace(manage_messages=True)),
                )))
                with mock.patch.object(cog, "_reload_github_relay") as relay:
                    await cog.on_red_api_tokens_update("githubrelay", {})
                    relay.assert_not_called()
            finally:
                await cog.cog_unload()

    async def test_credential_update_recovers_failed_writes_only_when_their_server_resumes(self):
        for selected in (None, 11):
            with self.subTest(selected=selected), TemporaryDirectory() as directory:
                with isolated_githubtickets_modules(Path(directory)) as modules:
                    await self._check_dormant_retry(modules, selected)

    async def _check_dormant_retry(self, modules, selected):
        bot = FakeBot(ready=False)
        support = mock.Mock()
        support.config.githubtickets_guild_id = mock.AsyncMock(side_effect=[10, selected, 10])

        async def load():
            cog = modules.githubtickets.GitHubTickets(bot, support)
            await cog.cog_load()
            return cog

        cog = await load()
        try:
            now = datetime.now(timezone.utc)
            await cog.store.enqueue_outbox(
                guild_id=10, repository_id=7, pr_number=1, repository_full_name="org/repo",
                operation=modules.models.GitHubOutboxOperation.REMOVE_LABEL, payload={}, now=now,
            )
            item, = await cog.store.list_due_outbox(now)
            await cog.store.mark_outbox_failed(item.outbox_id, now)
            self.assertIsNone(await cog.store.nearest_outbox_time())
        finally:
            await cog.cog_unload()

        cog = await load()
        try:
            with (
                mock.patch.object(modules.githubtickets, "load_github_app_credentials", return_value=object()),
                mock.patch.object(cog, "_attach_github_runtime") as attach,
                mock.patch.object(cog, "_start_github_relay_locked"),
            ):
                await cog.on_red_api_tokens_update("githubtickets", {})
                if selected is None:
                    attach.assert_not_called()
                else:
                    attach.assert_called_once()
            self.assertIsNone(await cog.store.nearest_outbox_time())
            self.assertEqual(await cog.store.list_due_outbox(datetime.now(timezone.utc)), ())
        finally:
            await cog.cog_unload()

        cog = await load()
        try:
            due = await cog.store.list_due_outbox(datetime.now(timezone.utc))
            self.assertEqual([entry.outbox_id for entry in due], [item.outbox_id])
        finally:
            await cog.cog_unload()

    async def test_selection_cannot_activate_a_server_outside_the_suite_allowlist(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot(ready=True)
            support = mock.Mock()
            support.config.githubtickets_guild_id = mock.AsyncMock(return_value=10)
            cog = modules.githubtickets.GitHubTickets(bot, support)
            approved = importlib.import_module("NHCogs.approved_guilds")
            with mock.patch.object(approved, "APPROVED_GUILD_IDS", frozenset({11})):
                await cog.cog_load()
                try:
                    self.assertIsNone(bot.tree.get_command("newticket", type="chat_input"))
                    self.assertIsNone(cog._startup_task)
                finally:
                    await cog.cog_unload()

    async def test_scheduled_guild_removal_clears_dormant_data_before_unload(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot()
            support = mock.Mock()
            support.config.githubtickets_guild_id = mock.AsyncMock(side_effect=[None, 10])
            cog = modules.githubtickets.GitHubTickets(bot, support)
            await cog.cog_load()
            now = datetime.now(timezone.utc)
            await cog.config.guild_from_id(10).set_raw("ticket_channel_id", value=20)
            await cog.store.save_profile(
                guild_id=10, user_id=100, github_user_id=500, github_username="dev",
                automatic_pings=True, updated_at=now,
            )
            await cog.store.enqueue_outbox(
                guild_id=10, repository_id=7, pr_number=1, repository_full_name="org/repo",
                operation=modules.models.GitHubOutboxOperation.ADD_LABEL, payload={}, now=now,
            )
            scheduled = asyncio.create_task(cog.on_guild_remove(SimpleNamespace(id=10)))
            await cog.cog_unload()
            self.assertTrue(scheduled.done())
            await scheduled

            replacement = modules.githubtickets.GitHubTickets(bot, support)
            await replacement.cog_load()
            try:
                self.assertIsNone(await replacement.store.get_profile(10, 100))
                self.assertIsNone(await replacement.config.guild_from_id(10).ticket_channel_id())
                self.assertEqual(await replacement.store.list_due_outbox(now), ())
            finally:
                await replacement.cog_unload()

    async def test_deferred_profile_changes_do_not_write_after_reload(self):
        for action in ("clear", "pings", "clear_during_cancel"):
            with self.subTest(action=action), TemporaryDirectory() as directory:
                with isolated_githubtickets_modules(Path(directory)) as modules:
                    await self._check_deferred_profile_change(modules, action)

    async def _check_deferred_profile_change(self, modules, action):
        bot = FakeBot()
        support = mock.Mock()
        support.config.githubtickets_guild_id = mock.AsyncMock(side_effect=[10, None])
        cog = modules.githubtickets.GitHubTickets(bot, support)
        await cog.config.guild_from_id(10).set_raw("participant_role_ids", value=[99])
        await cog.cog_load()
        profile = await cog.store.save_profile(
            guild_id=10, user_id=100, github_user_id=500, github_username="dev",
            automatic_pings=True, updated_at=datetime.now(timezone.utc),
        )
        replacement = modules.githubtickets.GitHubTickets(bot, support)
        dashboard = cog._build_dashboard(10)
        opening = FakeInteraction(role_ids=(99,))
        submit = FakeInteraction(role_ids=(99,))
        submit.client = bot
        submit.followup = SimpleNamespace(send=mock.AsyncMock())
        submit.delete_original_response = mock.AsyncMock()

        async def disable(*args, **kwargs):
            await cog.cog_unload()
            await replacement.cog_load()

        if action == "clear_during_cancel":
            dashboard._on_profile_cleared = disable
        else:
            submit.response.defer = mock.AsyncMock(side_effect=disable)
            submit.response.is_done = lambda: True
        try:
            if action == "pings":
                await dashboard.children[1].callback(opening)
                modal = opening.response.modals[0]
                modal.ping_preferences.values = []
                await modal.on_submit(submit)
            else:
                await dashboard.children[4].callback(opening)
                confirmation = opening.response.messages[0][1]["view"]
                self.assertTrue(await confirmation.interaction_check(submit))
                await confirmation.children[0].callback(submit)
            self.assertEqual(await replacement.store.get_profile(10, 100), profile)
            submit.followup.send.assert_awaited_once()
            self.assertTrue(submit.followup.send.await_args.kwargs["ephemeral"])
        finally:
            await replacement.cog_unload()
            if not cog._stopping:
                await cog.cog_unload()

    async def test_unload_drains_profile_write_waiting_for_store_lock(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot()
            support = mock.Mock()
            support.config.githubtickets_guild_id = mock.AsyncMock(return_value=10)
            cog = modules.githubtickets.GitHubTickets(bot, support)
            await cog.cog_load()
            async with cog.store._lock:
                saving = asyncio.create_task(cog.store.update_profile_ping_preferences(
                    guild_id=10, user_id=100, automatic_pings=True, notify_pr_reviews=False,
                    notify_pr_review_comments=False, notify_author_pushes=False,
                    updated_at=datetime.now(timezone.utc),
                ))
                unloading = asyncio.create_task(cog.cog_unload())
                finished, _ = await asyncio.wait({unloading}, timeout=0.1)
            await asyncio.wait_for(asyncio.gather(saving, unloading), 3)
            self.assertFalse(finished)

    async def test_inactive_guild_privacy_cleanup_scrubs_locally_without_contacting_discord(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot(ready=False)
            bot.channels = {20: CachedChannel(20), 50: CachedThread(50)}
            support = mock.Mock()
            support.config.githubtickets_guild_id = mock.AsyncMock(return_value=11)
            cog = modules.githubtickets.GitHubTickets(bot, support)
            await cog.cog_load()
            try:
                now = datetime.now(timezone.utc)
                ticket = await cog.store.create_ticket(modules.models.NewTicket(
                    guild_id=10, channel_id=20, author_id=500, pr_title="Title",
                    pr_url="https://example.test/1", team_display="",
                    routing_mode=modules.models.RoutingMode.NONE, direct_target_id=None,
                    team_ids=(), created_at=now,
                ))
                await cog.store.activate_ticket(
                    ticket.ticket_id, message_id=40, thread_id=50, protection_until=now,
                    next_action=None, next_action_at=None, updated_at=now,
                )
                await cog.red_delete_data_for_user(requester="user", user_id=500)
                self.assertEqual(bot.channels[20].message.delete_calls, 0)
                self.assertEqual(bot.channels[50].delete_calls, 0)
                self.assertEqual(await cog.store.user_reference_guild_ids(500), ())
                self.assertEqual(await cog.store.list_projection_cleanup_tickets(), ())
                await cog.on_guild_remove(SimpleNamespace(id=10))
                self.assertIsNone(await cog.store.get_ticket(ticket.ticket_id))
            finally:
                await cog.cog_unload()

    async def test_deleted_tickets_cancel_stale_writes_and_defer_cleanup_until_reselected(self):
        for selected in (None, 11):
            with self.subTest(selected=selected), TemporaryDirectory() as directory:
                with isolated_githubtickets_modules(Path(directory)) as modules:
                    await self._check_dormant_deletions(modules, selected)

    async def _check_dormant_deletions(self, modules, selected):
        bot = FakeBot(ready=False)
        bot.channels = {20: CachedChannel(), 50: CachedThread(), 51: CachedThread(51), 54: CachedThread(54)}
        support = mock.Mock()
        support.config.githubtickets_guild_id = mock.AsyncMock(side_effect=[10, selected, 10])
        cog = modules.githubtickets.GitHubTickets(bot, support)
        await cog.cog_load()
        try:
            now = datetime.now(timezone.utc)
            for index in range(5):
                ticket = await cog.store.create_ticket(modules.models.NewTicket(
                    guild_id=10, channel_id=21 if index == 3 else 20, author_id=30,
                    pr_title="Title", pr_url=f"https://example.test/{index + 1}", team_display="",
                    routing_mode=modules.models.RoutingMode.NONE, direct_target_id=None,
                    team_ids=(), created_at=now, repository_id=7, pr_number=index + 1,
                    repository_full_name="org/repo", queue_add_label=True, teams_to_request=("team",),
                ))
                await cog.store.activate_ticket(
                    ticket.ticket_id, message_id=40 + index, thread_id=50 + index,
                    protection_until=now, next_action=None, next_action_at=None, updated_at=now,
                )
            self.assertEqual(len(await cog.store.list_due_outbox(now)), 10)
        finally:
            await cog.cog_unload()

        cog = modules.githubtickets.GitHubTickets(bot, support)
        await cog.cog_load()
        await self._delete_while_unloading(cog, bot)

        cog = modules.githubtickets.GitHubTickets(bot, support)
        await cog.cog_load()
        try:
            await cog._restore_runtime_once()
            self.assertEqual(cog._restored_view_message_ids, set())
            self.assertEqual(await cog.store.list_active_tickets(), ())
            self.assertEqual(await cog.store.list_projection_cleanup_tickets(), ())
            self.assertEqual(bot.channels[20].message.delete_calls, 1)
            self.assertEqual([bot.channels[i].delete_calls for i in (50, 51, 54)], [1, 1, 1])
            due = await cog.store.list_due_outbox(datetime.now(timezone.utc))
            self.assertCountEqual([item.pr_number for item in due], [1, 2, 3, 4, 5])
            self.assertTrue(all(item.operation is modules.models.GitHubOutboxOperation.REMOVE_LABEL for item in due))
        finally:
            await cog.cog_unload()

    async def _delete_while_unloading(self, cog, bot):
        batch = None
        try:
            await cog.on_raw_message_delete(SimpleNamespace(guild_id=11, message_id=40))
            self.assertIsNotNone(await cog.store.get_ticket_by_message_id(40))
            await cog.on_raw_message_delete(SimpleNamespace(guild_id=10, message_id=40))
            await cog.on_raw_thread_delete(SimpleNamespace(guild_id=10, thread_id=52))
            await cog.on_guild_channel_delete(SimpleNamespace(guild=SimpleNamespace(id=10), id=21))
            self.assertIsNone(await cog.store.nearest_outbox_time())
            self.assertEqual(bot.channels[20].message.delete_calls, 0)
            self.assertEqual(bot.channels[50].delete_calls + bot.channels[51].delete_calls, 0)
            started, release = asyncio.Event(), asyncio.Event()
            lookup = cog.store.get_ticket_by_message_id

            async def delayed_lookup(message_id):
                started.set()
                await release.wait()
                return await lookup(message_id)

            cog.store.get_ticket_by_message_id = delayed_lookup
            batch = asyncio.create_task(cog.on_raw_bulk_message_delete(
                SimpleNamespace(guild_id=10, message_ids=(41, 44))
            ))
            await asyncio.wait_for(started.wait(), 2)
        finally:
            if batch is None:
                await cog.cog_unload()
            else:
                unloading = asyncio.create_task(cog.cog_unload())
                await asyncio.sleep(0)
                release.set()
                await asyncio.wait_for(asyncio.gather(batch, unloading), 3)

    async def test_selection_bounds_commands_restoration_and_queued_github_work(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            now = datetime.now(timezone.utc)
            bot = FakeBot(ready=False)
            bot.guilds = [SimpleNamespace(id=10), SimpleNamespace(id=11)]
            support = mock.Mock()
            support.config.githubtickets_guild_id = mock.AsyncMock(return_value=10)
            cog = modules.githubtickets.GitHubTickets(bot, support)
            await cog.cog_load()
            try:
                for gid in (11, 10):
                    await cog.store.enqueue_outbox(
                        guild_id=gid, repository_id=7, pr_number=1, repository_full_name="org/repo",
                        operation=modules.models.GitHubOutboxOperation.ADD_LABEL, payload={}, now=now,
                    )
                self.assertEqual([item.guild_id for item in await cog.store.list_due_outbox(now, limit=1)], [10])
                self.assertEqual(cog._guild_ids(), (10,))
                for command in cog._application_commands():
                    self.assertTrue(all([await check(SimpleNamespace(guild_id=10)) for check in command.checks]))
                    self.assertFalse(all([await check(SimpleNamespace(guild_id=11)) for check in command.checks]))
                for gid, allowed in ((10, True), (11, False)):
                    ctx = SimpleNamespace(
                        guild=SimpleNamespace(id=gid), author=object(),
                        channel=SimpleNamespace(permissions_for=lambda _: SimpleNamespace(manage_messages=True)),
                    )
                    self.assertEqual(await cog.cog_check(ctx), allowed)
                dormant = cog.config.guild_from_id(11)
                await dormant.set_raw("participant_role_ids", value=[100, 101])
                await cog.on_guild_role_delete(SimpleNamespace(guild=SimpleNamespace(id=11), id=100))
                self.assertEqual(cog._participant_roles, {10: frozenset()})
            finally:
                await cog.cog_unload()
            support.config.githubtickets_guild_id = mock.AsyncMock(return_value=11)
            switched = modules.githubtickets.GitHubTickets(bot, support)
            await switched.cog_load()
            try:
                self.assertEqual([item.guild_id for item in await switched.store.list_due_outbox(now)], [11])
                self.assertEqual(switched._participant_roles, {11: frozenset({101})})
            finally:
                await switched.cog_unload()

    async def test_startup_restores_views_locally_then_starts_deadline_scheduler(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot(ready=False)
            cog = modules.githubtickets.GitHubTickets(bot, mock.Mock(report_operational_error=mock.AsyncMock(), report_global_error=mock.AsyncMock(), handle_command_error=mock.AsyncMock()))
            cog.support.config.githubtickets_guild_id = mock.AsyncMock(return_value=10)
            await cog.cog_load()
            now = datetime.now(timezone.utc)
            ticket = await cog.store.create_ticket(
                modules.models.NewTicket(
                    guild_id=10,
                    channel_id=20,
                    author_id=30,
                    pr_title="Improve rendering",
                    pr_url="https://example.test/pull/1",
                    team_display="",
                    routing_mode=modules.models.RoutingMode.NONE,
                    direct_target_id=None,
                    team_ids=(),
                    created_at=now,
                )
            )
            await cog.store.activate_ticket(
                ticket.ticket_id,
                message_id=40,
                thread_id=50,
                protection_until=now,
                next_action=None,
                next_action_at=None,
                updated_at=now,
            )
            await cog.config.guild_from_id(10).set_raw("max_pings", value=0)
            overdue = await cog.store.create_ticket(
                modules.models.NewTicket(
                    guild_id=10,
                    channel_id=20,
                    author_id=31,
                    pr_title="Overdue routing",
                    pr_url="https://example.test/pull/2",
                    team_display="",
                    routing_mode=modules.models.RoutingMode.AUTOMATIC,
                    direct_target_id=None,
                    team_ids=(),
                    created_at=now,
                )
            )
            await cog.store.activate_ticket(
                overdue.ticket_id,
                message_id=41,
                thread_id=51,
                protection_until=now,
                next_action=modules.models.NextAction.AUTOMATIC_PING,
                next_action_at=now,
                updated_at=now,
            )

            try:
                self.assertFalse(hasattr(bot, "restored_views"))
                bot.ready.set()
                for _attempt in range(50):
                    if (
                        getattr(bot, "restored_views", None)
                        and cog.scheduler._task is not None
                    ):
                        break
                    await asyncio.sleep(0.01)

                self.assertEqual(len(bot.restored_views), 2)
                self.assertEqual(
                    [message_id for _view, message_id in bot.restored_views],
                    [40, 41],
                )
                self.assertTrue(
                    all(view.timeout is None for view, _message_id in bot.restored_views)
                )
                self.assertIsNone(
                    (await cog.store.get_ticket(overdue.ticket_id)).next_action
                )
                self.assertEqual(bot.fetch_calls, 0)
                active_view = bot.restored_views[0][0]
                self.assertTrue(await active_view.interaction_check(SimpleNamespace(guild_id=10)))
                self.assertFalse(await active_view.interaction_check(SimpleNamespace(guild_id=11)))
                self.assertIsNotNone(cog.scheduler._task)
            finally:
                await cog.cog_unload()
            self.assertIsNone(cog.scheduler._task)
            self.assertFalse(await active_view.interaction_check(SimpleNamespace(guild_id=10)))
            await asyncio.sleep(0.01)

    async def test_newticket_submission_finishes_before_unload_and_late_submissions_stop(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot()
            support = mock.Mock()
            support.config.githubtickets_guild_id = mock.AsyncMock(return_value=10)
            cog = modules.githubtickets.GitHubTickets(bot, support)
            await cog.config.guild_from_id(10).set_raw("participant_role_ids", value=[99])
            await cog.cog_load()
            cog._ensure_github_runtime = mock.AsyncMock()
            started, release = asyncio.Event(), asyncio.Event()

            async def create(request, actor):
                started.set()
                await release.wait()
                return modules.coordinator.TicketResult(True)

            cog.coordinator.create_ticket = mock.AsyncMock(side_effect=create)
            cmd = bot.tree.get_command("newticket", type="chat_input")
            interaction = FakeInteraction(role_ids=(99,))
            await cmd.callback(interaction)
            modal = interaction.response.modals[0]
            modal.pr_link.value = "https://github.com/org/repo/pull/42"
            modal.ping_behavior.value = "none"
            submission = asyncio.create_task(modal.on_submit(FakeInteraction(role_ids=(99,))))
            await asyncio.wait_for(started.wait(), 2)
            unloading = asyncio.create_task(cog.cog_unload())
            try:
                finished, _ = await asyncio.wait({unloading}, timeout=0.1)
                self.assertTrue(cog._stopping)
                self.assertFalse(finished)
            finally:
                release.set()
                await asyncio.wait_for(asyncio.gather(submission, unloading), 3)

            request, actor = cog.coordinator.create_ticket.await_args.args
            refused = await cog._create_ticket_from_modal(request, actor)
            self.assertFalse(refused.success)
            cog._ensure_github_runtime.assert_awaited_once()
            cog.coordinator.create_ticket.assert_awaited_once()

    async def test_newticket_checks_target_repo_before_creating_any_ticket(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot(ready=False)
            cog = modules.githubtickets.GitHubTickets(bot, mock.Mock())
            await cog.config.guild_from_id(10).set_raw("participant_role_ids", value=[99])
            await cog.config.guild_from_id(10).set_raw("ticket_channel_id", value=20)
            cog.support.config.githubtickets_guild_id = mock.AsyncMock(return_value=10)
            await cog.cog_load()
            try:
                cmd = bot.tree.get_command("newticket", type="chat_input")
                gh = modules.github_app
                now = datetime.now(timezone.utc)
                get_pr = mock.AsyncMock()
                cog._github_client = SimpleNamespace(
                    organization="GTNewHorizons",
                    get_pull_request=get_pr,
                    close=mock.AsyncMock(),
                )
                cog.projection.send_ticket = mock.AsyncMock(return_value=40)
                cog.projection.create_thread = mock.AsyncMock(return_value=50)
                url = "https://github.com/GTNewHorizons/Test/pull/42"

                def make_snap(*, state="open", draft=False):
                    return gh.PullRequestSnapshot(
                        repository_id=77,
                        pr_number=42,
                        github_pr_id=999,
                        repository_full_name="GTNewHorizons/Test",
                        title="Test PR",
                        url=url,
                        state=state,
                        draft=draft,
                        merged=False,
                        author=gh.GitHubUser(501, "author"),
                        updated_at=now,
                        labels=(),
                        assignees=(),
                        requested_teams=(),
                    )

                for link, outcome, expected in (
                    (url.replace("GTNewHorizons", "someone"), None, "GTNewHorizons"),
                    (url.replace("/pull/", "/issues/"), None, "GTNewHorizons"),
                    (url, gh.ConditionalResult(True, None, None), "find a pull request"),
                    (url, gh.GitHubRequestError("read", 500, retryable=True), "verify"),
                    (url, gh.GitHubRequestError("read", 429, retryable=True, rate_limited=True), "limit"),
                    (url, gh.ConditionalResult(True, make_snap(state="closed"), None), "closed or merged"),
                    (url, gh.ConditionalResult(True, make_snap(draft=True), None), "draft. Mark it ready for review"),
                    (url + "/files?diff=split#comment", gh.ConditionalResult(True, make_snap(), None), None),
                ):
                    with self.subTest(link=link, expected=expected):
                        get_pr.reset_mock()
                        if isinstance(outcome, Exception):
                            get_pr.side_effect = outcome
                        else:
                            get_pr.side_effect = None
                            get_pr.return_value = outcome
                        interaction = FakeInteraction(role_ids=(99,))
                        await cmd.callback(interaction)
                        modal = interaction.response.modals[0]
                        modal.pr_link.value = link
                        modal.ping_behavior.value = "none"
                        submit = FakeInteraction(role_ids=(99,))
                        submit.client = bot
                        submit.followup = SimpleNamespace(send=mock.AsyncMock())
                        await modal.on_submit(submit)
                        self.assertEqual(submit.response.defer_calls, 1)
                        self.assertEqual(get_pr.await_count, int(outcome is not None))
                        if expected:
                            reply = submit.followup.send.await_args
                            self.assertIn(expected, reply.args[0])
                            self.assertTrue(reply.kwargs["ephemeral"])
                            self.assertEqual(await cog.store.list_active_tickets(), ())
                            cog.projection.send_ticket.assert_not_awaited()
                            cog.projection.create_thread.assert_not_awaited()
                        else:
                            ticket, = await cog.store.list_active_tickets()
                            self.assertEqual(ticket.pr_url, url)
                            self.assertEqual(ticket.pr_title, "Test PR")
                            cog.projection.send_ticket.assert_awaited_once()
            finally:
                await cog.cog_unload()

    async def test_unload_drains_current_rebuild_and_stops_before_the_next_ticket(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot(ready=False)
            cog = modules.githubtickets.GitHubTickets(bot, mock.Mock())
            cog.support.config.githubtickets_guild_id = mock.AsyncMock(return_value=10)
            await cog.cog_load()
            await cog.config.guild_from_id(10).set_raw("ticket_channel_id", value=20)
            started, release = asyncio.Event(), asyncio.Event()

            async def replace(ticket):
                started.set()
                await release.wait()
                return "rebuilt"

            cog.coordinator.rebuild = mock.AsyncMock(side_effect=replace)
            guild = mock.Mock(id=10)

            async def run():
                async with cog._rebuild_lock:
                    return await cog._rebuild_tickets(guild, 20, [mock.Mock(), mock.Mock()])

            task = asyncio.create_task(run())
            await asyncio.wait_for(started.wait(), timeout=3)
            unloading = asyncio.create_task(cog.cog_unload())
            await asyncio.sleep(0)
            self.assertFalse(unloading.done())
            release.set()
            await asyncio.gather(task, unloading)
            cog.coordinator.rebuild.assert_awaited_once()

    async def test_active_poll_removes_closed_draft_missing_and_unlabeled_tickets(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot(ready=False)
            bot.user = SimpleNamespace(id=42)
            cog = modules.githubtickets.GitHubTickets(bot, mock.Mock())
            cog.support.config.githubtickets_guild_id = mock.AsyncMock(return_value=10)
            await cog.cog_load()
            try:
                now = datetime.now(timezone.utc)
                gh = modules.github_app
                for idx, number in enumerate((1, 2, 3, 4, 5)):
                    url = f"https://github.com/GTNewHorizons/Test/pull/{number}"
                    ticket = await cog.store.create_ticket(
                        modules.models.NewTicket(
                            guild_id=10,
                            channel_id=20,
                            author_id=30,
                            pr_title="Title",
                            pr_url=url,
                            team_display="",
                            routing_mode=modules.models.RoutingMode.NONE,
                            direct_target_id=None,
                            team_ids=(),
                            created_at=now,
                            repository_id=77,
                            pr_number=number,
                            repository_full_name="GTNewHorizons/Test",
                            github_pr_id=1000 + number,
                        )
                    )
                    await cog.store.activate_ticket(
                        ticket.ticket_id,
                        message_id=100 + idx,
                        thread_id=200 + idx,
                        protection_until=None,
                        next_action=None,
                        next_action_at=None,
                        updated_at=now,
                    )

                def snap(number, *, state="open", draft=False, labels=("Discord Ticket",)):
                    return gh.ConditionalResult(
                        True,
                        gh.PullRequestSnapshot(
                            repository_id=77,
                            pr_number=number,
                            github_pr_id=1000 + number,
                            repository_full_name="GTNewHorizons/Test",
                            title="Title",
                            url=f"https://github.com/GTNewHorizons/Test/pull/{number}",
                            state=state,
                            draft=draft,
                            merged=False,
                            author=gh.GitHubUser(501, "author"),
                            updated_at=now,
                            labels=labels,
                            assignees=(),
                            requested_teams=(),
                        ),
                        None,
                    )

                outcomes = {
                    1: snap(1),
                    2: snap(2, state="closed"),
                    3: gh.ConditionalResult(True, None, None),
                    4: snap(4, draft=True),
                    5: snap(5, labels=()),
                }

                async def get_pr(_owner, _repo, number, *, etag=None):
                    del etag
                    return outcomes[number]

                client = SimpleNamespace(
                    organization="GTNewHorizons",
                    get_pull_request=mock.AsyncMock(side_effect=get_pr),
                    list_issue_timeline=mock.AsyncMock(
                        return_value=gh.ConditionalResult(False, None, None)
                    ),
                )
                cog.projection.delete_message = mock.AsyncMock()
                cog.projection.delete_thread = mock.AsyncMock()
                sync_service = modules.github_sync.GitHubSyncService(
                    cog.store,
                    client,
                    cog.coordinator,
                    support=cog.support,
                    get_guild_ids=lambda: (10,),
                    get_settings=cog._get_guild_settings,
                    is_eligible_member=lambda _g, _u: True,
                    clock=lambda: now,
                )
                await sync_service.poll_active_tickets_once()
                self.assertEqual(
                    [t.message_id for t in await cog.store.list_active_tickets()],
                    [100, 102],
                )
            finally:
                await cog.cog_unload()

    async def test_application_commands_are_guild_only_and_runtime_authorized(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot(ready=False)
            cog = modules.githubtickets.GitHubTickets(bot, mock.Mock(report_operational_error=mock.AsyncMock(), report_global_error=mock.AsyncMock(), handle_command_error=mock.AsyncMock()))
            await cog.config.guild_from_id(10).set_raw(
                "participant_role_ids",
                value=[99],
            )
            cog.support.config.githubtickets_guild_id = mock.AsyncMock(return_value=10)
            await cog.cog_load()
            try:
                new_ticket_command = bot.tree.get_command(
                    "newticket",
                    type="chat_input",
                )
                developer_profile_command = bot.tree.get_command(
                    "developerprofile",
                    type="chat_input",
                )
                context_profile_command = bot.tree.get_command(
                    "Developer Profile",
                    type="user",
                )
                self.assertIsNotNone(new_ticket_command)
                self.assertIsNotNone(developer_profile_command)
                self.assertIsNotNone(context_profile_command)
                self.assertEqual(
                    new_ticket_command.description,
                    "Create a new GitHub ticket",
                )
                self.assertEqual(
                    developer_profile_command.description,
                    "Manage your developer profile",
                )
                self.assertTrue(new_ticket_command.guild_only)
                self.assertTrue(developer_profile_command.guild_only)
                self.assertTrue(context_profile_command.guild_only)

                rejected = FakeInteraction()
                await new_ticket_command.callback(rejected)
                self.assertEqual(
                    rejected.response.messages[0][0],
                    modules.presentation.CANNOT_USE_ACTION,
                )
                self.assertTrue(rejected.response.messages[0][1]["ephemeral"])

                accepted = FakeInteraction(role_ids=(99,))
                await new_ticket_command.callback(accepted)
                self.assertIsInstance(
                    accepted.response.modals[0],
                    modules.dashboard.NewTicketModal,
                )

                my_tickets_command = bot.tree.get_command("mytickets", type="chat_input")
                self.assertTrue(my_tickets_command.guild_only)
                rejected_list = FakeInteraction()
                await my_tickets_command.callback(rejected_list)
                self.assertEqual(
                    rejected_list.response.messages[0][0],
                    modules.presentation.CANNOT_USE_ACTION,
                )
                listed = FakeInteraction(role_ids=(99,))
                await my_tickets_command.callback(listed)
                self.assertEqual(
                    listed.response.messages[0][1]["embed"].description,
                    modules.presentation.my_tickets_pages(
                        waiting_for_you=(), waiting_for_others=(), open_in_your_teams=()
                    )[0],
                )
                self.assertTrue(listed.response.messages[0][1]["ephemeral"])

                profile_dashboard_interaction = FakeInteraction(role_ids=(99,))
                await developer_profile_command.callback(profile_dashboard_interaction)
                self.assertEqual(
                    profile_dashboard_interaction.response.messages[0][0],
                    modules.presentation.profile_dashboard_summary(has_profile=False),
                )
                self.assertTrue(
                    profile_dashboard_interaction.response.messages[0][1]["ephemeral"]
                )

                target = SimpleNamespace(id=500)
                profile_interaction = FakeInteraction(manage_messages=True)
                await context_profile_command.callback(profile_interaction, target)
                self.assertEqual(profile_interaction.response.defer_calls, 1)
                self.assertEqual(
                    profile_interaction.original_edits[0]["content"],
                    modules.presentation.NO_PROFILE,
                )
            finally:
                await cog.cog_unload()

            self.assertIsNone(
                bot.tree.get_command("newticket", type="chat_input")
            )
            self.assertIsNone(
                bot.tree.get_command("mytickets", type="chat_input")
            )
            self.assertIsNone(
                bot.tree.get_command("developerprofile", type="chat_input")
            )
            self.assertIsNone(
                bot.tree.get_command("Developer Profile", type="user")
            )

    async def test_application_commands_restore_displaced_commands_on_unload(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot(ready=False)

            async def chat_callback(_interaction):
                return None

            async def user_callback(
                _interaction,
                _member: modules.githubtickets.discord.Member,
            ):
                return None

            previous_commands = (
                modules.githubtickets.discord.app_commands.Command(
                    name="newticket",
                    description="Previous new ticket command",
                    callback=chat_callback,
                ),
                modules.githubtickets.discord.app_commands.Command(
                    name="developerprofile",
                    description="Previous developer profile command",
                    callback=chat_callback,
                ),
                modules.githubtickets.discord.app_commands.ContextMenu(
                    name="Developer Profile",
                    callback=user_callback,
                ),
            )
            previous_commands[-1].type = (
                modules.githubtickets.discord.AppCommandType.user
            )
            for command in previous_commands:
                bot.tree.add_command(command)
            cog = modules.githubtickets.GitHubTickets(bot, mock.Mock(report_operational_error=mock.AsyncMock(), report_global_error=mock.AsyncMock(), handle_command_error=mock.AsyncMock()))

            cog.support.config.githubtickets_guild_id = mock.AsyncMock(return_value=10)
            await cog.cog_load()
            try:
                for command in previous_commands:
                    command_type = getattr(command, "type", "chat_input")
                    self.assertIsNot(
                        bot.tree.get_command(command.name, type=command_type),
                        command,
                    )
            finally:
                await cog.cog_unload()

            for command in previous_commands:
                command_type = getattr(command, "type", "chat_input")
                self.assertIs(
                    bot.tree.get_command(command.name, type=command_type),
                    command,
                )

    async def test_raw_message_and_thread_deletions_cleanup_without_fetches(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot(ready=True)
            cog = modules.githubtickets.GitHubTickets(bot, mock.Mock(report_operational_error=mock.AsyncMock(), report_global_error=mock.AsyncMock(), handle_command_error=mock.AsyncMock()))
            cog.support.config.githubtickets_guild_id = mock.AsyncMock(return_value=10)
            await cog.cog_load()
            now = datetime.now(timezone.utc)

            class CachedThread:
                def __init__(self):
                    self.delete_calls = 0

                async def delete(self):
                    self.delete_calls += 1

            class PartialMessage:
                def __init__(self):
                    self.delete_calls = 0

                async def delete(self):
                    self.delete_calls += 1

            class CachedChannel:
                def __init__(self):
                    self.message = PartialMessage()

                def get_partial_message(self, message_id):
                    self.message.id = message_id
                    return self.message

            channel = CachedChannel()
            thread = CachedThread()
            bot.channels = {20: channel, 50: thread}

            async def active(message_id, thread_id):
                created = await cog.store.create_ticket(
                    modules.models.NewTicket(
                        guild_id=10,
                        channel_id=20,
                        author_id=30,
                        pr_title="Improve rendering",
                        pr_url="https://example.test/pull/1",
                        team_display="",
                        routing_mode=modules.models.RoutingMode.NONE,
                        direct_target_id=None,
                        team_ids=(),
                        created_at=now,
                    )
                )
                await cog.store.activate_ticket(
                    created.ticket_id,
                    message_id=message_id,
                    thread_id=thread_id,
                    protection_until=now,
                    next_action=None,
                    next_action_at=None,
                    updated_at=now,
                )
                return created.ticket_id

            first_id = await active(40, 50)
            await cog.on_raw_message_delete(SimpleNamespace(message_id=40, guild_id=10))
            self.assertIsNone(await cog.store.get_ticket(first_id))
            self.assertEqual(thread.delete_calls, 1)

            second_id = await active(41, 51)
            await cog.on_raw_thread_delete(SimpleNamespace(thread_id=51, guild_id=10))
            self.assertIsNone(await cog.store.get_ticket(second_id))
            self.assertEqual(channel.message.delete_calls, 1)
            self.assertEqual(bot.fetch_calls, 0)

            third_id = await active(42, 52)
            fourth_id = await active(43, 53)
            bot.channels[52] = CachedThread()
            bot.channels[53] = CachedThread()
            await cog.on_raw_bulk_message_delete(
                SimpleNamespace(message_ids={42, 43}, guild_id=10)
            )
            self.assertIsNone(await cog.store.get_ticket(third_id))
            self.assertIsNone(await cog.store.get_ticket(fourth_id))

            retained_id = await active(44, 54)
            await cog.on_raw_message_delete(SimpleNamespace(message_id=44, guild_id=10))
            retained = await cog.store.get_ticket(retained_id)
            self.assertEqual(retained.state, modules.models.TicketState.FINISHING)
            bot.channels[54] = CachedThread()
            recovered = await cog.coordinator.recover_projection_cleanup(retained_id)
            self.assertTrue(recovered.success)
            self.assertIsNone(await cog.store.get_ticket(retained_id))

            await cog.cog_unload()

    async def test_automatic_routing_uses_cached_members_and_persisted_history(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot(ready=False)
            cog = modules.githubtickets.GitHubTickets(bot, mock.Mock(report_operational_error=mock.AsyncMock(), report_global_error=mock.AsyncMock(), handle_command_error=mock.AsyncMock()))
            await cog.config.guild_from_id(10).set_raw(
                "participant_role_ids",
                value=[99],
            )
            cog.support.config.githubtickets_guild_id = mock.AsyncMock(return_value=10)
            await cog.cog_load()
            now = datetime.now(timezone.utc)
            gh = modules.github_app
            team = gh.GitHubTeam(1, "rendering-review", "Rendering Review", 0)
            await cog.store.sync_teams(
                10,
                [(team, [gh.GitHubUser(1200, "dev200"), gh.GitHubUser(1201, "dev201")])],
                now,
            )
            for user_id in (200, 201):
                await cog.store.save_profile(
                    guild_id=10,
                    user_id=user_id,
                    github_user_id=1000 + user_id,
                    github_username=f"dev{user_id}",
                    automatic_pings=True,
                    updated_at=now,
                )
            ticket = await cog.store.create_ticket(
                modules.models.NewTicket(
                    guild_id=10,
                    channel_id=20,
                    author_id=30,
                    pr_title="Improve rendering",
                    pr_url="https://example.test/pull/1",
                    team_display="Rendering Review",
                    routing_mode=modules.models.RoutingMode.AUTOMATIC,
                    direct_target_id=None,
                    team_ids=(team.team_id,),
                    created_at=now,
                )
            )
            await cog.store.activate_ticket(
                ticket.ticket_id,
                message_id=40,
                thread_id=50,
                protection_until=now,
                next_action=modules.models.NextAction.AUTOMATIC_PING,
                next_action_at=now,
                updated_at=now,
            )
            role = SimpleNamespace(id=99)
            members = [
                SimpleNamespace(
                    id=200,
                    roles=[role],
                    guild_permissions=SimpleNamespace(manage_messages=False),
                    status="idle",
                ),
                SimpleNamespace(
                    id=201,
                    roles=[role],
                    guild_permissions=SimpleNamespace(manage_messages=False),
                    status="online",
                ),
            ]
            bot.guild_map[10] = RoutingGuild(members)
            channel = CachedChannel()
            thread = CachedThread()
            bot.channels = {20: channel, 50: thread}
            try:
                result = await cog.coordinator.process_due(ticket.ticket_id)

                self.assertTrue(result.success)
                self.assertEqual(
                    thread.send_calls[0][0],
                    modules.presentation.automatic_review_notification("<@201>"),
                )
                current = await cog.store.get_ticket(ticket.ticket_id)
                self.assertEqual(current.current_target_id, 201)
                self.assertEqual(current.ping_count, 1)
                self.assertEqual(len(channel.message.edit_calls), 1)
                self.assertEqual(bot.fetch_calls, 0)
            finally:
                await cog.cog_unload()

    async def test_automatic_candidate_ids_uses_strict_cached_policy_and_excludes_author(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot(ready=False)
            cog = modules.githubtickets.GitHubTickets(bot, mock.Mock(report_operational_error=mock.AsyncMock(), report_global_error=mock.AsyncMock(), handle_command_error=mock.AsyncMock()))
            await cog.config.guild_from_id(10).set_raw(
                "participant_role_ids",
                value=[99],
            )
            cog.support.config.githubtickets_guild_id = mock.AsyncMock(return_value=10)
            await cog.cog_load()
            now = datetime.now(timezone.utc)
            gh = modules.github_app
            rendering = gh.GitHubTeam(1, "rendering-review", "Rendering Review", 0)
            mixins = gh.GitHubTeam(2, "mixins-review", "Mixins Review", 0)
            await cog.store.sync_teams(
                10,
                [
                    (
                        rendering,
                        [
                            gh.GitHubUser(1030, "dev30"),
                            gh.GitHubUser(1200, "dev200"),
                            gh.GitHubUser(1202, "dev202"),
                            gh.GitHubUser(1203, "dev203"),
                            gh.GitHubUser(1204, "dev204"),
                            gh.GitHubUser(1205, "dev205"),
                        ],
                    ),
                    (mixins, []),
                ],
                now,
            )
            for user_id, automatic_pings in (
                (30, True),
                (200, True),
                (201, True),
                (202, False),
                (203, True),
                (204, True),
                (205, True),
            ):
                await cog.store.save_profile(
                    guild_id=10,
                    user_id=user_id,
                    github_user_id=1000 + user_id,
                    github_username=f"dev{user_id}",
                    automatic_pings=automatic_pings,
                    updated_at=now,
                )
            participant = SimpleNamespace(id=99)
            no_permissions = SimpleNamespace(manage_messages=False)
            bot.guild_map[10] = RoutingGuild(
                [
                    SimpleNamespace(id=30, roles=[participant], guild_permissions=no_permissions),
                    SimpleNamespace(id=200, roles=[participant], guild_permissions=no_permissions),
                    SimpleNamespace(id=201, roles=[participant], guild_permissions=no_permissions),
                    SimpleNamespace(id=202, roles=[participant], guild_permissions=no_permissions),
                    SimpleNamespace(id=203, roles=[], guild_permissions=no_permissions),
                    SimpleNamespace(
                        id=204,
                        roles=[],
                        guild_permissions=SimpleNamespace(manage_messages=True),
                    ),
                ],
            )
            try:
                ids = await cog._automatic_candidate_ids(
                    10,
                    (rendering.team_id, mixins.team_id),
                    frozenset(),
                    excluded_github_user_id=1030,
                    excluded_github_login="DEV200",
                )

                self.assertEqual(ids, frozenset({204}))
                self.assertEqual(set(bot.guild_map[10].lookups), {203, 204, 205})
                self.assertEqual(bot.fetch_calls, 0)
            finally:
                await cog.cog_unload()

    async def test_routing_reads_presence_only_for_eligible_opted_in_reviewers(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot(ready=False)
            support = mock.Mock(
                report_operational_error=mock.AsyncMock(),
                report_global_error=mock.AsyncMock(),
                handle_command_error=mock.AsyncMock(),
            )
            cog = modules.githubtickets.GitHubTickets(bot, support)
            await cog.store.initialize()
            try:
                await cog.config.guild_from_id(10).set_raw("participant_role_ids", value=[99])
                cog._participant_roles[10] = frozenset({99})
                now = datetime.now(timezone.utc)
                gh = modules.github_app
                team = gh.GitHubTeam(1, "rendering-review", "Rendering Review", 0)
                unrelated = gh.GitHubTeam(2, "mixins-review", "Mixins Review", 0)
                members = [
                    PresenceMember(30),
                    PresenceMember(200, status="online"),
                    PresenceMember(201),
                    PresenceMember(202),
                    PresenceMember(203),
                    PresenceMember(204, eligible=False),
                    PresenceMember(205),
                    PresenceMember(206),
                    PresenceMember(207),
                    PresenceMember(208),
                    PresenceMember(209, eligible=False, manager=True, status="idle"),
                    PresenceMember(210),
                ]
                await cog.store.sync_teams(
                    10,
                    [
                        (
                            team,
                            [
                                gh.GitHubUser(1000 + m.id, f"dev{m.id}")
                                for m in members
                                if m.id != 203
                            ],
                        ),
                        (unrelated, [gh.GitHubUser(1203, "dev203")]),
                    ],
                    now,
                )
                guild = RoutingGuild(members)
                bot.guild_map[10] = guild
                for member in members:
                    if member.id == 202:
                        continue
                    await cog.store.save_profile(
                        guild_id=10,
                        user_id=member.id,
                        github_user_id=1000 + member.id,
                        github_username=f"dev{member.id}",
                        automatic_pings=member.id != 201,
                        updated_at=now,
                    )
                histories = [
                    SimpleNamespace(
                        user_id=user_id,
                        was_pinged=user_id == 205,
                        timed_out=user_id == 206,
                        declined=user_id == 207,
                        unassigned=user_id == 208,
                        active_assignment_count=0,
                        last_ping_at=None,
                    )
                    for user_id in (200, 205, 206, 207, 208, 209)
                ]
                cog.store.candidate_history = mock.AsyncMock(return_value=histories)
                ticket = SimpleNamespace(
                    guild_id=10,
                    ticket_id=1,
                    author_id=30,
                    team_ids=(team.team_id,),
                    github_author_id=None,
                    github_author_login=None,
                )

                candidates = await cog._get_candidates(ticket)

                self.assertEqual({candidate.user_id for candidate in candidates}, {200, 209})
                self.assertEqual(modules.routing.select_reviewer(candidates).user_id, 200)
                self.assertEqual(set(guild.lookups), {200, 204, 205, 206, 207, 208, 209, 210})
                cog.store.candidate_history.assert_awaited_once_with(
                    1, frozenset({200, 205, 206, 207, 208, 209, 210}),
                )
                for member in members:
                    self.assertEqual(member.status_reads, int(member.id in (200, 209)))
                self.assertEqual(bot.fetch_calls, 0)

                async def member_left(*_args):
                    guild._members.pop(200)
                    guild.member_count -= 1
                    return histories

                cog.store.candidate_history.side_effect = member_left
                self.assertEqual([c.user_id for c in await cog._get_candidates(ticket)], [209])
                self.assertEqual(members[1].status_reads, 1)
            finally:
                cog.store.close()

    async def test_missing_presence_grant_or_partial_cache_is_not_an_empty_candidate_pool(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot(ready=False)
            bot.intents = SimpleNamespace(members=True, presences=True)
            member = PresenceMember(200, status="online")
            guild = RoutingGuild([member])
            bot.guild_map[10] = guild
            cog = modules.githubtickets.GitHubTickets(bot, mock.Mock())
            await cog.store.initialize()
            try:
                ticket = SimpleNamespace(
                    guild_id=10,
                    ticket_id=1,
                    author_id=30,
                    team_ids=(),
                    github_author_id=None,
                    github_author_login=None,
                )
                bot._nhcogs_gateway_grants = {"presences": False}
                with self.assertRaises(modules.githubtickets.GatewayCapabilityUnavailable):
                    await cog._get_candidates(ticket)
                bot._nhcogs_gateway_grants = {"presences": True}
                for field, value in (
                    ("unavailable", True), ("chunked", False),
                    ("member_count", None), ("member_count", 2),
                ):
                    with (
                        self.subTest(field=field, value=value),
                        mock.patch.object(guild, field, value),
                    ):
                        with self.assertRaises(modules.githubtickets.GatewayCapabilityUnavailable):
                            await cog._get_candidates(ticket)
                self.assertEqual(await cog._get_candidates(ticket), ())

                async def lose_cache(*_args):
                    guild.chunked = False
                    return ()

                cog.store.candidate_history = lose_cache
                with self.assertRaises(modules.githubtickets.GatewayCapabilityUnavailable):
                    await cog._get_candidates(ticket)
                self.assertEqual(member.status_reads, 0)
                self.assertEqual(bot.fetch_calls, 0)
            finally:
                cog.store.close()

    async def test_member_remove_deletes_only_the_departed_guild_profile(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            support = mock.Mock(
                report_operational_error=mock.AsyncMock(),
                report_global_error=mock.AsyncMock(),
                handle_command_error=mock.AsyncMock(),
            )
            cog = modules.githubtickets.GitHubTickets(FakeBot(ready=False), support)
            await cog.store.initialize()
            try:
                now = datetime.now(timezone.utc)
                for guild_id, user_id in ((10, 200), (11, 300), (11, 200)):
                    await cog.store.save_profile(
                        guild_id=guild_id,
                        user_id=user_id,
                        github_user_id=1000 + user_id,
                        github_username=f"dev{user_id}",
                        automatic_pings=True,
                        updated_at=now,
                    )

                await cog.on_member_remove(
                    SimpleNamespace(id=200, guild=SimpleNamespace(id=10))
                )

                self.assertIsNone(await cog.store.get_profile(10, 200))
                self.assertIsNotNone(await cog.store.get_profile(11, 200))
                self.assertIsNotNone(await cog.store.get_profile(11, 300))
                self.assertEqual(support.report_operational_error.await_count, 0)
            finally:
                cog.store.close()

    async def test_channel_role_and_guild_deletions_cleanup_only_their_scopes(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot(ready=False)
            cog = modules.githubtickets.GitHubTickets(bot, mock.Mock(report_operational_error=mock.AsyncMock(), report_global_error=mock.AsyncMock(), handle_command_error=mock.AsyncMock()))
            guild_config = cog.config.guild_from_id(10)
            await guild_config.set_raw("ticket_channel_id", value=20)
            await guild_config.set_raw("participant_role_ids", value=[99, 100])
            cog.support.config.githubtickets_guild_id = mock.AsyncMock(return_value=10)
            await cog.cog_load()
            now = datetime.now(timezone.utc)
            team = modules.github_app.GitHubTeam(1, "rendering-review", "Rendering Review", 0)
            await cog.store.sync_teams(10, [(team, [])], now)
            await cog.store.save_profile(
                guild_id=10,
                user_id=200,
                github_user_id=1200,
                github_username="dev200",
                automatic_pings=True,
                updated_at=now,
            )
            ticket = await cog.store.create_ticket(
                modules.models.NewTicket(
                    guild_id=10,
                    channel_id=20,
                    author_id=30,
                    pr_title="Improve rendering",
                    pr_url="https://example.test/pull/1",
                    team_display="Rendering Review",
                    routing_mode=modules.models.RoutingMode.NONE,
                    direct_target_id=None,
                    team_ids=(team.team_id,),
                    created_at=now,
                )
            )
            await cog.store.activate_ticket(
                ticket.ticket_id,
                message_id=40,
                thread_id=50,
                protection_until=now,
                next_action=None,
                next_action_at=None,
                updated_at=now,
            )
            guild = SimpleNamespace(id=10)
            try:
                await cog.on_guild_role_delete(SimpleNamespace(id=99, guild=guild))
                self.assertEqual(
                    await guild_config.get_raw("participant_role_ids"),
                    [100],
                )

                await cog.on_guild_channel_delete(
                    SimpleNamespace(id=20, guild=guild)
                )
                self.assertIsNone(await guild_config.get_raw("ticket_channel_id"))
                self.assertIsNone(await cog.store.get_ticket(ticket.ticket_id))
                self.assertIsNotNone(await cog.store.get_profile(10, 200))

                await cog.on_guild_remove(guild)
                self.assertIsNone(await cog.store.get_profile(10, 200))
                self.assertEqual(await cog.store.list_teams(10), ())
                self.assertEqual(
                    await guild_config.get_raw("participant_role_ids"),
                    [],
                )
            finally:
                await cog.cog_unload()

    async def test_deleted_ticket_channel_is_cleared_even_when_ticket_cleanup_fails(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot(ready=False)
            cog = modules.githubtickets.GitHubTickets(bot, mock.Mock(report_operational_error=mock.AsyncMock(), report_global_error=mock.AsyncMock(), handle_command_error=mock.AsyncMock()))
            guild_config = cog.config.guild_from_id(10)
            await guild_config.set_raw("ticket_channel_id", value=20)
            cog.support.config.githubtickets_guild_id = mock.AsyncMock(return_value=10)
            await cog.cog_load()

            async def fail_cleanup(_guild_id, _channel_id, _now):
                raise RuntimeError("database unavailable")

            cog.store.delete_tickets_for_channel = fail_cleanup
            try:
                with self.assertRaisesRegex(RuntimeError, "database unavailable"):
                    await cog._handle_guild_channel_delete(
                        SimpleNamespace(id=20, guild=SimpleNamespace(id=10))
                    )
                self.assertIsNone(await guild_config.get_raw("ticket_channel_id"))
            finally:
                await cog.cog_unload()

    async def test_deleted_channel_ticket_cleanup_runs_even_when_config_fails(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot(ready=False)
            cog = modules.githubtickets.GitHubTickets(bot, mock.Mock(report_operational_error=mock.AsyncMock(), report_global_error=mock.AsyncMock(), handle_command_error=mock.AsyncMock()))
            cog.support.config.githubtickets_guild_id = mock.AsyncMock(return_value=10)
            await cog.cog_load()
            now = datetime.now(timezone.utc)
            created = await cog.store.create_ticket(
                modules.models.NewTicket(
                    guild_id=10,
                    channel_id=20,
                    author_id=30,
                    pr_title="Improve rendering",
                    pr_url="https://example.test/pull/1",
                    team_display="",
                    routing_mode=modules.models.RoutingMode.NONE,
                    direct_target_id=None,
                    team_ids=(),
                    created_at=now,
                )
            )

            class FailingGuildConfig:
                async def get_raw(self, _key, *, default=None):
                    del default
                    raise RuntimeError("config unavailable")

            cog.config.guild_from_id = lambda _guild_id: FailingGuildConfig()
            try:
                with self.assertRaisesRegex(RuntimeError, "config unavailable"):
                    await cog._handle_guild_channel_delete(
                        SimpleNamespace(id=20, guild=SimpleNamespace(id=10))
                    )
                self.assertIsNone(await cog.store.get_ticket(created.ticket_id))
            finally:
                await cog.cog_unload()

    async def test_red_privacy_deletion_removes_authored_projection_and_reopens_assignments(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot(ready=False)
            cog = modules.githubtickets.GitHubTickets(bot, mock.Mock(report_operational_error=mock.AsyncMock(), report_global_error=mock.AsyncMock(), handle_command_error=mock.AsyncMock()))
            cog.support.config.githubtickets_guild_id = mock.AsyncMock(return_value=10)
            await cog.cog_load()
            now = datetime.now(timezone.utc)
            channel = CachedChannel()
            authored_thread = CachedThread(50)
            assigned_thread = CachedThread(51)
            bot.channels = {20: channel, 50: authored_thread, 51: assigned_thread}

            async def active(
                author_id,
                message_id,
                thread_id,
                *,
                direct_target_id=None,
            ):
                created = await cog.store.create_ticket(
                    modules.models.NewTicket(
                        guild_id=10,
                        channel_id=20,
                        author_id=author_id,
                        pr_title="Improve rendering",
                        pr_url="https://example.test/pull/1",
                        team_display="",
                        routing_mode=modules.models.RoutingMode.AUTOMATIC,
                        direct_target_id=direct_target_id,
                        team_ids=(),
                        created_at=now,
                    )
                )
                await cog.store.activate_ticket(
                    created.ticket_id,
                    message_id=message_id,
                    thread_id=thread_id,
                    protection_until=now,
                    next_action=None,
                    next_action_at=None,
                    updated_at=now,
                )
                return await cog.store.get_ticket(created.ticket_id)

            authored = await active(500, 40, 50)
            assigned = await active(30, 41, 51)
            await cog.store.claim(assigned.ticket_id, 500, now, now)
            obsolete_direct = await active(
                30,
                42,
                52,
                direct_target_id=500,
            )
            await cog.store.claim(obsolete_direct.ticket_id, 600, now, now)
            await cog.store.claim(obsolete_direct.ticket_id, 500, now, now)
            await cog.store.save_profile(
                guild_id=10,
                user_id=500,
                github_user_id=5001,
                github_username="private-name",
                automatic_pings=False,
                updated_at=now,
            )
            try:
                await cog.red_delete_data_for_user(requester="user", user_id=500)

                self.assertIsNone(await cog.store.get_ticket(authored.ticket_id))
                reopened = await cog.store.get_ticket(assigned.ticket_id)
                self.assertEqual(reopened.state, modules.models.TicketState.OPEN)
                self.assertFalse(reopened.assigned)
                self.assertEqual(
                    reopened.next_action,
                    modules.models.NextAction.AUTOMATIC_PING,
                )
                unchanged = await cog.store.get_ticket(obsolete_direct.ticket_id)
                self.assertEqual(unchanged.state, modules.models.TicketState.CLAIMED)
                self.assertEqual([r.user_id for r in unchanged.assigned], [600])
                self.assertIsNone(unchanged.direct_target_id)
                self.assertIsNone(await cog.store.get_profile(10, 500))
                self.assertEqual(await cog.store.user_reference_guild_ids(500), ())
                self.assertEqual(authored_thread.delete_calls, 1)
                self.assertEqual(channel.message.delete_calls, 1)
                self.assertEqual(len(channel.message.edit_calls), 2)
                self.assertNotIn("<@500>", str(channel.message.edit_calls))
                self.assertEqual(bot.fetch_calls, 0)
            finally:
                await cog.cog_unload()

    async def test_red_privacy_deletion_keeps_existing_finishing_cleanup_ids(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            bot = FakeBot(ready=False)
            channel = CachedChannel()
            bot.channels = {20: channel}
            cog = modules.githubtickets.GitHubTickets(bot, mock.Mock(report_operational_error=mock.AsyncMock(), report_global_error=mock.AsyncMock(), handle_command_error=mock.AsyncMock()))
            await cog.store.initialize()
            try:
                now = datetime.now(timezone.utc)
                created = await cog.store.create_ticket(
                    modules.models.NewTicket(
                        guild_id=10,
                        channel_id=20,
                        author_id=500,
                        pr_title="private title",
                        pr_url="https://example.test/private",
                        team_display="private team",
                        routing_mode=modules.models.RoutingMode.AUTOMATIC,
                        direct_target_id=501,
                        team_ids=(),
                        created_at=now,
                    )
                )
                await cog.store.activate_ticket(
                    created.ticket_id,
                    message_id=40,
                    thread_id=50,
                    protection_until=now,
                    next_action=None,
                    next_action_at=None,
                    updated_at=now,
                )
                self.assertTrue(await cog.store.begin_finishing(created.ticket_id, now))

                await cog.red_delete_data_for_user(requester="user", user_id=500)

                cleanup = await cog.store.get_ticket(created.ticket_id)
                self.assertEqual(cleanup.state, modules.models.TicketState.FINISHING)
                self.assertIsNone(cleanup.author_id)
                self.assertEqual(cleanup.pr_title, "")
                self.assertEqual(cleanup.pr_url, "")
                self.assertEqual(cleanup.team_display, "")
                self.assertEqual(cleanup.message_id, 40)
                self.assertEqual(cleanup.thread_id, 50)
                self.assertEqual(channel.message.delete_calls, 0)
                self.assertEqual(bot.fetch_calls, 0)

                thread = CachedThread(50)
                bot.channels[50] = thread
                result = await cog.coordinator.recover_projection_cleanup(
                    created.ticket_id
                )

                self.assertTrue(result.success)
                self.assertIsNone(await cog.store.get_ticket(created.ticket_id))
                self.assertEqual(thread.delete_calls, 1)
                self.assertEqual(channel.message.delete_calls, 1)
                self.assertEqual(bot.fetch_calls, 0)
            finally:
                cog.store.close()
