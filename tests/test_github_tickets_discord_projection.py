from __future__ import annotations

import asyncio
import importlib
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_NAME = "NHCogs"
PACKAGE_PATH = ROOT / PACKAGE_NAME
GITHUBTICKETS_PACKAGE_NAME = f"{PACKAGE_NAME}.githubtickets"
GITHUBTICKETS_PACKAGE_PATH = PACKAGE_PATH / "githubtickets"


def _install_discord_stub():
    discord = types.ModuleType("discord")

    class NotFound(Exception):
        pass

    class AllowedMentions:
        def __init__(
            self,
            *,
            everyone=True,
            users=True,
            roles=True,
            replied_user=True,
        ):
            self.everyone = everyone
            self.users = users
            self.roles = roles
            self.replied_user = replied_user

        @classmethod
        def none(cls):
            return cls(everyone=False, users=False, roles=False, replied_user=False)

    class Object:
        def __init__(self, *, id):
            self.id = id

    class Color:
        def __init__(self, value):
            self.value = value

    class Embed:
        def __init__(self, *, title=None, url=None, description=None, color=None):
            self.title = title
            self.url = url
            self.description = description
            self.color = color
            self.author_name = None

        def set_author(self, *, name):
            self.author_name = name

    ui = types.ModuleType("discord.ui")
    ui.View = type("View", (), {})
    utils = types.ModuleType("discord.utils")
    utils.escape_mentions = lambda text: text
    utils.escape_markdown = lambda text: text
    discord.ui = ui
    discord.utils = utils
    discord.NotFound = NotFound
    discord.AllowedMentions = AllowedMentions
    discord.Object = Object
    discord.Color = Color
    discord.Embed = Embed
    sys.modules["discord"] = discord
    sys.modules["discord.ui"] = ui
    sys.modules["discord.utils"] = utils
    return discord


discord = _install_discord_stub()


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

    models = importlib.import_module(f"{GITHUBTICKETS_PACKAGE_NAME}.models")
    presentation = importlib.import_module(f"{GITHUBTICKETS_PACKAGE_NAME}.presentation")
    projection = importlib.import_module(f"{GITHUBTICKETS_PACKAGE_NAME}.projection")
    adapter = importlib.import_module(f"{GITHUBTICKETS_PACKAGE_NAME}.discord_projection")
    return models, presentation, projection, adapter


models, presentation, projection_module, adapter_module = _load_modules()


def ticket(**changes):
    now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
    values = {
        "ticket_id": 7,
        "guild_id": 10,
        "channel_id": 20,
        "message_id": None,
        "thread_id": None,
        "author_id": 30,
        "pr_title": "Fix shader cache invalidation",
        "pr_url": "https://github.com/example/repository/pull/123",
        "team_display": "rendering, performance",
        "routing_mode": models.RoutingMode.AUTOMATIC,
        "state": models.TicketState.CREATING,
        "direct_target_id": None,
        "current_target_id": None,
        "ping_count": 0,
        "protection_until": None,
        "next_action": None,
        "next_action_at": None,
        "pending_target_id": None,
        "pending_presence_tier": None,
        "pending_ping_automatic": None,
        "pending_response_deadline": None,
        "created_at": now,
        "updated_at": now,
        "transition_version": 0,
        "team_ids": (1, 2),
    }
    values.update(changes)
    return models.Ticket(**values)


class FakeThread:
    def __init__(self, thread_id):
        self.id = thread_id
        self.send_calls = []
        self.delete_calls = 0
        self.error = None

    async def send(self, content, **kwargs):
        if self.error is not None:
            raise self.error
        self.send_calls.append((content, kwargs))

    async def delete(self):
        if self.error is not None:
            raise self.error
        self.delete_calls += 1


class FakeMessage:
    def __init__(self, message_id=55):
        self.id = message_id
        self.created_thread_names = []
        self.edit_calls = []
        self.delete_calls = 0
        self.error = None
        self.delete_error = None
        self.edit_result = None

    async def create_thread(self, *, name):
        if self.error is not None:
            raise self.error
        self.created_thread_names.append(name)
        return FakeThread(66)

    async def edit(self, **kwargs):
        if self.error is not None:
            raise self.error
        self.edit_calls.append(kwargs)
        return self.edit_result

    async def delete(self):
        if self.delete_error is not None:
            raise self.delete_error
        if self.error is not None:
            raise self.error
        self.delete_calls += 1


class FakeChannel:
    def __init__(self, channel_id=20):
        self.id = channel_id
        self.message = FakeMessage()
        self.send_calls = []
        self.fetch_calls = 0
        self.partial_calls = []
        self.error = None
        self.guild = types.SimpleNamespace(me=object())
        self.history_messages = []
        self.history_after = []
        self.fetched_message = None

    async def send(self, content=None, **kwargs):
        if self.error is not None:
            raise self.error
        self.send_calls.append((content, kwargs))
        return self.message

    def get_partial_message(self, message_id):
        self.partial_calls.append(message_id)
        self.message.id = message_id
        return self.message

    async def fetch_message(self, _message_id):
        self.fetch_calls += 1
        if self.fetched_message is not None:
            return self.fetched_message
        raise AssertionError("fetch_message must not be called")

    def permissions_for(self, member):
        return types.SimpleNamespace(view_channel=True, read_message_history=True)

    async def history(self, *, after, oldest_first, limit):
        self.history_after.append(after)
        assert oldest_first
        available = (
            [message for message in self.history_messages if message.created_at > after]
            if isinstance(after, datetime)
            else [message for message in self.history_messages if message.id > after.id]
        )
        for message in available[:limit]:
            yield message


class FakeBot:
    def __init__(self, channels):
        self.channels = channels
        self.fetch_calls = 0
        self.partial_messageables = {}
        self.fetched_channels = {}
        self.user = types.SimpleNamespace(id=999)

    def get_channel(self, channel_id):
        return self.channels.get(channel_id)

    def get_partial_messageable(self, channel_id):
        if channel_id in self.channels:
            return self.channels[channel_id]
        return self.partial_messageables.setdefault(channel_id, FakeThread(channel_id))

    async def fetch_channel(self, channel_id):
        self.fetch_calls += 1
        if channel_id in self.fetched_channels:
            return self.fetched_channels[channel_id]
        raise AssertionError("fetch_channel must not be called")


class DiscordTicketProjectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_rebuild_only_replaces_messages_from_another_bot(self):
        channel = FakeChannel()
        bot = FakeBot({channel.id: channel})
        adapter = adapter_module.DiscordTicketProjection(bot, lambda _ticket: object())
        for author_id, is_bot, expected in ((999, True, False), (10, False, False), (10, True, True)):
            channel.fetched_message = types.SimpleNamespace(author=types.SimpleNamespace(id=author_id, bot=is_bot))
            self.assertEqual(await adapter.from_previous_bot(ticket(message_id=55)), expected)
        bot.user = None
        with self.assertRaises(adapter_module.ProjectionUnavailable):
            await adapter.from_previous_bot(ticket(message_id=55))

    async def test_recovery_history_uses_lookback_but_keeps_exact_correlations(self):
        now = datetime(2026, 8, 26, 10, 0, tzinfo=timezone.utc)
        channel = FakeChannel()
        thread = FakeChannel(66)
        bot = FakeBot({channel.id: channel, thread.id: thread})
        adapter = adapter_module.DiscordTicketProjection(bot, lambda _ticket: object())
        current = ticket(created_at=now, public_token="opaque-token")
        main = types.SimpleNamespace(
            id=77,
            created_at=now - timedelta(seconds=2),
            author=types.SimpleNamespace(id=bot.user.id),
            components=(
                types.SimpleNamespace(
                    children=(
                        types.SimpleNamespace(
                            custom_id="githubtickets:opaque-token:claim"
                        ),
                    )
                ),
            ),
            content="unrelated visible copy",
        )
        ping = types.SimpleNamespace(
            id=78,
            created_at=now - timedelta(seconds=2),
            author=types.SimpleNamespace(id=bot.user.id),
            components=(),
            content=presentation.automatic_review_notification("<@41>"),
        )
        channel.history_messages = [main]
        thread.history_messages = [ping]

        message_id = await adapter.find_ticket_message(current)
        ping_at = await adapter.find_ping(66, 41, True, now)

        self.assertEqual(message_id, 77)
        self.assertEqual(ping_at, ping.created_at)
        self.assertLess(channel.history_after[0], now)
        self.assertLess(thread.history_after[0], now)

    async def test_ping_recovery_pages_by_message_id_and_propagates_incomplete_history(self):
        now = datetime(2026, 8, 26, 10, 0, tzinfo=timezone.utc)
        thread = FakeChannel(66)
        bot = FakeBot({thread.id: thread})
        adapter = adapter_module.DiscordTicketProjection(bot, lambda _ticket: object())
        thread.history_messages = [
            types.SimpleNamespace(id=i, created_at=now, author=bot.user, content="Other ping")
            for i in range(1, 202)
        ]
        thread.history_messages[-1].content = presentation.automatic_review_notification("<@41>")
        self.assertEqual(await adapter.find_ping(thread.id, 41, True, now), now)
        self.assertEqual([cursor.id for cursor in thread.history_after[1:]], [100, 200])
        self.assertIsNone(await adapter.find_ping(thread.id, 42, True, now))

        original = thread.history

        async def interrupted(**kwargs):
            if not isinstance(kwargs["after"], datetime):
                raise ConnectionError("history unavailable")
            async for message in original(**kwargs):
                yield message

        thread.history = interrupted
        with self.assertRaises(ConnectionError):
            await adapter.find_ping(thread.id, 41, True, now)

    async def test_fetched_thread_without_cached_membership_defers_recovery(self):
        thread = FakeChannel(66)
        thread.guild = None
        bot = FakeBot({})
        bot.fetched_channels[thread.id] = thread
        adapter = adapter_module.DiscordTicketProjection(bot, lambda _ticket: object())
        with self.assertRaises(adapter_module.ProjectionUnavailable):
            await adapter.find_ping(thread.id, 41, True, datetime.now(timezone.utc))
        self.assertEqual(thread.history_after, [])

    async def test_ping_recovery_rechecks_history_permission_before_accepting_an_empty_page(self):
        now = datetime(2026, 8, 26, 10, 0, tzinfo=timezone.utc)
        thread = FakeChannel(66)
        bot = FakeBot({thread.id: thread})
        adapter = adapter_module.DiscordTicketProjection(bot, lambda _ticket: object())
        thread.history_messages = [
            types.SimpleNamespace(id=i, created_at=now, author=bot.user, content="Other ping")
            for i in range(1, 101)
        ]
        thread.permissions_for = lambda me: types.SimpleNamespace(
            view_channel=True, read_message_history=not thread.history_after,
        )
        with self.assertRaises(adapter_module.ProjectionUnavailable):
            await adapter.find_ping(thread.id, 41, True, now)

    async def test_thread_recovery_fetches_saved_message_only_in_recovery_path(self):
        channel = FakeChannel()
        channel.fetched_message = types.SimpleNamespace(
            thread=types.SimpleNamespace(id=88)
        )
        adapter = adapter_module.DiscordTicketProjection(
            FakeBot({channel.id: channel}),
            lambda _ticket: object(),
        )

        thread_id = await adapter.find_ticket_thread(ticket(message_id=55))

        self.assertEqual(thread_id, 88)
        self.assertEqual(channel.fetch_calls, 1)

    async def test_send_and_thread_creation_use_exact_projection_without_fetches(self):
        channel = FakeChannel()
        bot = FakeBot({channel.id: channel})
        view = object()
        view_tickets = []

        def view_factory(current):
            view_tickets.append((current.ticket_id, current.state is models.TicketState.CLAIMED))
            return view

        adapter = adapter_module.DiscordTicketProjection(bot, view_factory)
        current = ticket(
            pr_title="x" * 101,
            repository_full_name="GTNewHorizons/GT5-Unofficial",
            pr_number=5261,
        )

        message_id = await adapter.send_ticket(current)
        thread_id = await adapter.create_thread(current, message_id)

        self.assertEqual(message_id, 55)
        self.assertEqual(thread_id, 66)
        self.assertEqual(view_tickets, [(current.ticket_id, False)])
        self.assertEqual(len(channel.send_calls), 1)
        content, kwargs = channel.send_calls[0]
        self.assertIsNone(content)
        expected = presentation.ticket_embed(
            title=current.pr_title,
            url=current.pr_url,
            author_mention="<@30>",
            repository_full_name=current.repository_full_name,
            pr_number=current.pr_number,
            teams=("rendering, performance",),
            status=adapter_module.ticket_status_of(current),
        )
        embed = kwargs["embed"]
        self.assertEqual(embed.author_name, expected.author_name)
        self.assertEqual(embed.title, expected.title)
        self.assertEqual(embed.url, expected.url)
        self.assertEqual(embed.description, expected.description)
        self.assertEqual(embed.color.value, presentation.TICKET_OPEN_COLOR)
        self.assertIs(kwargs["view"], view)
        allowed_mentions = kwargs["allowed_mentions"]
        self.assertFalse(allowed_mentions.everyone)
        self.assertFalse(allowed_mentions.users)
        self.assertFalse(allowed_mentions.roles)
        self.assertFalse(allowed_mentions.replied_user)
        self.assertEqual(
            channel.message.created_thread_names,
            [
                presentation.thread_name(
                    current.pr_title,
                    repository_full_name=current.repository_full_name,
                    pr_url=current.pr_url,
                )
            ],
        )
        self.assertTrue(channel.message.created_thread_names[0].startswith("[GT5-Unofficial] "))
        self.assertEqual(channel.fetch_calls, 0)
        self.assertEqual(bot.fetch_calls, 0)

    async def test_create_thread_falls_back_to_pr_url_repository_name(self):
        channel = FakeChannel()
        bot = FakeBot({channel.id: channel})
        adapter = adapter_module.DiscordTicketProjection(bot, lambda _ticket: object())
        current = ticket(
            pr_title="Fix cache",
            repository_full_name="",
            pr_url="https://github.com/GTNewHorizons/AE2/pull/77",
        )

        await adapter.create_thread(current, 55)

        self.assertEqual(channel.message.created_thread_names, ["[AE2] Fix cache"])

    async def test_edit_uses_one_partial_message_mutation_with_claimed_copy_and_view(self):
        channel = FakeChannel()
        bot = FakeBot({channel.id: channel})
        view = object()
        view_tickets = []

        def view_factory(current):
            view_tickets.append((current.ticket_id, current.state is models.TicketState.CLAIMED))
            return view

        adapter = adapter_module.DiscordTicketProjection(bot, view_factory)
        current = ticket(
            message_id=55,
            state=models.TicketState.CLAIMED,
            assigned=(models.AssignedReviewer(40, ticket().created_at, models.ReviewProgress(), "nova-dev"),),
            repository_full_name="GTNewHorizons/GT5-Unofficial",
            pr_number=5261,
        )

        await adapter.edit_ticket(current)

        self.assertEqual(channel.partial_calls, [55])
        self.assertEqual(len(channel.message.edit_calls), 1)
        edit_kwargs = channel.message.edit_calls[0]
        self.assertIsNone(edit_kwargs["content"])
        expected = presentation.ticket_embed(
            title=current.pr_title,
            url=current.pr_url,
            author_mention="<@30>",
            repository_full_name=current.repository_full_name,
            pr_number=current.pr_number,
            teams=("rendering, performance",),
            assigned=current.assigned,
            status=adapter_module.ticket_status_of(current),
        )
        embed = edit_kwargs["embed"]
        self.assertEqual(embed.author_name, expected.author_name)
        self.assertEqual(embed.title, expected.title)
        self.assertEqual(embed.url, expected.url)
        self.assertEqual(embed.description, expected.description)
        self.assertEqual(embed.color.value, presentation.TICKET_WAITING_COLOR)
        self.assertIs(edit_kwargs["view"], view)
        allowed_mentions = edit_kwargs["allowed_mentions"]
        self.assertFalse(allowed_mentions.users)
        self.assertFalse(allowed_mentions.roles)
        self.assertFalse(allowed_mentions.everyone)
        self.assertEqual(view_tickets, [(current.ticket_id, True)])
        self.assertEqual(channel.fetch_calls, 0)
        self.assertEqual(bot.fetch_calls, 0)

    def test_grouped_reviewers_color_priority_and_description_limit(self):
        now = ticket().created_at
        status = models.ReviewStatus
        request = models.RequestedReviewer(44, now, "ola-gh", 804)
        assigned = ()
        for state, color in (
            (None, 0xF0B232), (status.WAITING, 0x5865F2), (status.APPROVED, 0x23A55A),
            (status.REREVIEW_REQUESTED, 0x5865F2), (status.CHANGES_REQUESTED, 0xF23F43),
        ):
            if state:
                assigned += (models.AssignedReviewer(
                    40 + len(assigned), now, models.ReviewProgress(state, now), "dev"
                ),)
            current = ticket(assigned=assigned, review_requests=(request,), has_conflicts=True)
            embed = adapter_module.DiscordTicketProjection._ticket_embed(current)
            self.assertEqual(embed.color.value, color)
            self.assertIn("\n⚠️ **Has conflicts**\n", embed.description)
            self.assertIn("**Review requested**\n📨 <@44> (`ola-gh`)", embed.description)
            self.assertEqual("**Assigned**" in embed.description, bool(assigned))
        large = ticket(
            assigned=tuple(models.AssignedReviewer(i, now, models.ReviewProgress()) for i in range(150)),
            review_requests=tuple(models.RequestedReviewer(i, now, "dev", 800+i) for i in range(200, 400)),
        )
        description = adapter_module.DiscordTicketProjection._ticket_embed(large).description
        self.assertLessEqual(len(description), 4096)
        self.assertEqual(description.count(" more"), 2)
        self.assertIn("<@0>", description)
        self.assertIn("<@200>", description)

    async def test_open_ticket_edit_does_not_display_the_pinged_target_as_reviewer(self):
        channel = FakeChannel()
        bot = FakeBot({channel.id: channel})
        adapter = adapter_module.DiscordTicketProjection(
            bot,
            lambda _ticket: object(),
        )
        current = ticket(
            message_id=55,
            state=models.TicketState.OPEN,
            current_target_id=41,
        )

        await adapter.edit_ticket(current)

        edit_kwargs = channel.message.edit_calls[0]
        self.assertIsNone(edit_kwargs["content"])
        expected = presentation.ticket_embed(
            title=current.pr_title,
            url=current.pr_url,
            author_mention="<@30>",
            repository_full_name=current.repository_full_name,
            pr_number=current.pr_number,
            teams=("rendering, performance",),
            status=adapter_module.ticket_status_of(current),
        )
        embed = edit_kwargs["embed"]
        self.assertEqual(embed.author_name, expected.author_name)
        self.assertEqual(embed.description, expected.description)
        self.assertEqual(embed.color.value, presentation.TICKET_OPEN_COLOR)

    async def test_ping_uses_exact_copy_and_allows_only_the_new_target_mention(self):
        thread = FakeThread(66)
        bot = FakeBot({thread.id: thread})
        adapter = adapter_module.DiscordTicketProjection(bot, lambda _ticket: object())

        await adapter.ping_reviewer(66, 41, False)
        await adapter.ping_reviewer(66, 42, True)

        self.assertEqual(
            [content for content, _kwargs in thread.send_calls],
            [
                presentation.direct_review_notification("<@41>"),
                presentation.automatic_review_notification("<@42>"),
            ],
        )
        for expected_id, (_content, kwargs) in zip((41, 42), thread.send_calls, strict=True):
            allowed_mentions = kwargs["allowed_mentions"]
            self.assertFalse(allowed_mentions.everyone)
            self.assertFalse(allowed_mentions.roles)
            self.assertFalse(allowed_mentions.replied_user)
            self.assertEqual([user.id for user in allowed_mentions.users], [expected_id])
        self.assertEqual(bot.fetch_calls, 0)

    async def test_cancelled_automatic_ping_settles_before_restart_checks_history(self):
        coordinator = importlib.import_module(f"{GITHUBTICKETS_PACKAGE_NAME}.coordinator")
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "tickets.sqlite"
        store = coordinator.GitHubTicketsStore(path)
        self.addCleanup(store.close)
        await store.initialize()
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        channel = FakeChannel()
        thread = FakeChannel(66)
        bot = FakeBot({channel.id: channel, thread.id: thread})
        current = await store.create_ticket(models.NewTicket(
            guild_id=10, channel_id=channel.id, author_id=30, pr_title="Fix rendering",
            pr_url="https://github.com/example/repository/pull/123", team_display="",
            routing_mode=models.RoutingMode.AUTOMATIC, direct_target_id=None,
            team_ids=(), created_at=now,
        ))
        await store.activate_ticket(
            current.ticket_id, message_id=55, thread_id=thread.id, protection_until=None,
            next_action=models.NextAction.AUTOMATIC_PING, next_action_at=now, updated_at=now,
        )
        candidate = coordinator.CandidateFacts(
            user_id=41, is_cached_member=True, has_participant_role=True,
            can_manage_messages=False, matches_profile=True, was_pinged=False,
            timed_out=False, declined=False, unassigned=False,
            presence_tier=models.PresenceTier.ONLINE, active_assignment_count=0, last_ping_at=None,
        )

        def start(database):
            return coordinator.TicketCoordinator(
                database, adapter_module.DiscordTicketProjection(bot, lambda _ticket: object()),
                support=mock.AsyncMock(),
                get_settings=mock.AsyncMock(return_value=coordinator.GuildSettings.from_mapping({})),
                get_candidates=mock.AsyncMock(return_value=(candidate,)),
                wake_deadlines=mock.Mock(), clock=lambda: now,
            )

        started = asyncio.Event()
        release = asyncio.Event()

        async def send(content, **kwargs):
            started.set()
            await release.wait()
            thread.history_messages.append(types.SimpleNamespace(
                author=bot.user, content=content, created_at=now,
            ))

        thread.send = send
        due = asyncio.create_task(start(store).process_due(current.ticket_id))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            for _ in range(2):
                due.cancel()
                await asyncio.sleep(0)
                self.assertFalse(due.done())
        finally:
            release.set()
        with self.assertRaises(asyncio.CancelledError):
            await due
        self.assertEqual(len(thread.history_messages), 1)

        store.close()
        reopened = coordinator.GitHubTicketsStore(path)
        self.addCleanup(reopened.close)
        await reopened.initialize()
        self.assertTrue((await start(reopened).process_due(current.ticket_id)).success)
        self.assertEqual(len(thread.history_after), 1)
        self.assertEqual(len(thread.history_messages), 1)
        ping, = await reopened.list_pings(current.ticket_id)
        self.assertEqual((ping.target_user_id, ping.sent_at), (41, now))

    async def test_cancelled_queued_automatic_ping_never_sends(self):
        thread = FakeThread(66)
        bot = FakeBot({thread.id: thread})
        adapter = adapter_module.DiscordTicketProjection(bot, lambda _ticket: object())
        gate = adapter_module.for_bot(bot)
        started = asyncio.Event()
        release = asyncio.Event()

        async def hold_channel():
            started.set()
            await release.wait()

        blocker = asyncio.create_task(gate.run_message(
            adapter_module.Priority.REPLY, thread.id, hold_channel,
        ))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            queued = asyncio.create_task(adapter.ping_reviewer(thread.id, 41, True))
            await asyncio.sleep(0)
            queued.cancel()
            await asyncio.sleep(0)
            self.assertTrue(queued.cancelled())
        finally:
            release.set()
            await blocker
        await adapter.ping_reviewer(thread.id, 42, True)
        self.assertEqual([content for content, _ in thread.send_calls], [
            presentation.automatic_review_notification("<@42>"),
        ])

    async def test_activity_message_mentions_only_its_target(self):
        thread = FakeThread(66)
        adapter = adapter_module.DiscordTicketProjection(
            FakeBot({thread.id: thread}), lambda _ticket: object()
        )

        await adapter.send_thread_activity_ping(66, 41, "<@41> hello")
        await adapter.send_thread_activity_ping(66, None, "Alice (pings disabled)")

        pinged, unpinged = (kwargs["allowed_mentions"] for _, kwargs in thread.send_calls)
        self.assertEqual([user.id for user in pinged.users], [41])
        for mentions in (pinged, unpinged):
            self.assertFalse(mentions.everyone or mentions.roles or mentions.replied_user)
        self.assertIs(unpinged.users, False)
        await adapter.send_thread_activity_ping(66, (41, 42), "<@41> <@42> hello")
        allowed = thread.send_calls[-1][1]["allowed_mentions"]
        self.assertEqual([user.id for user in allowed.users], [41, 42])
        self.assertFalse(allowed.everyone or allowed.roles or allowed.replied_user)

    async def test_deletes_use_saved_ids_partial_message_and_cached_thread(self):
        channel = FakeChannel()
        thread = FakeThread(66)
        bot = FakeBot({channel.id: channel, thread.id: thread})
        adapter = adapter_module.DiscordTicketProjection(bot, lambda _ticket: object())

        await adapter.delete_message(channel.id, 55)
        await adapter.delete_thread(thread.id)

        self.assertEqual(channel.partial_calls, [55])
        self.assertEqual(channel.message.delete_calls, 1)
        self.assertEqual(thread.delete_calls, 1)
        self.assertEqual(channel.fetch_calls, 0)
        self.assertEqual(bot.fetch_calls, 0)

    async def test_required_mutation_not_found_is_mapped_to_projection_not_found(self):
        error = discord.NotFound("controlled absence")

        with self.subTest(operation="send"):
            channel = FakeChannel()
            channel.error = error
            adapter = adapter_module.DiscordTicketProjection(
                FakeBot({channel.id: channel}), lambda _ticket: object()
            )
            with self.assertRaises(projection_module.ProjectionNotFound):
                await adapter.send_ticket(ticket())

        for operation in ("create_thread", "edit_ticket", "delete_message"):
            with self.subTest(operation=operation):
                channel = FakeChannel()
                channel.message.error = error
                adapter = adapter_module.DiscordTicketProjection(
                    FakeBot({channel.id: channel}), lambda _ticket: object()
                )
                if operation == "create_thread":
                    with self.assertRaises(projection_module.ProjectionNotFound):
                        await adapter.create_thread(ticket(), 55)
                elif operation == "edit_ticket":
                    with self.assertRaises(projection_module.ProjectionNotFound):
                        await adapter.edit_ticket(ticket(message_id=55))
                else:
                    with self.assertRaises(projection_module.ProjectionNotFound):
                        await adapter.delete_message(channel.id, 55)

        for operation in ("ping_reviewer", "delete_thread"):
            with self.subTest(operation=operation):
                thread = FakeThread(66)
                thread.error = error
                adapter = adapter_module.DiscordTicketProjection(
                    FakeBot({thread.id: thread}), lambda _ticket: object()
                )
                if operation == "ping_reviewer":
                    with self.assertRaises(projection_module.ProjectionNotFound):
                        await adapter.ping_reviewer(thread.id, 41, True)
                else:
                    with self.assertRaises(projection_module.ProjectionNotFound):
                        await adapter.delete_thread(thread.id)

    async def test_cache_miss_uses_partial_ping_and_targeted_thread_delete_fetch(self):
        bot = FakeBot({})
        archived = FakeThread(66)
        bot.fetched_channels[66] = archived
        adapter = adapter_module.DiscordTicketProjection(bot, lambda _ticket: object())

        with self.assertRaises(projection_module.ProjectionUnavailable):
            await adapter.send_ticket(ticket())
        await adapter.ping_reviewer(67, 41, True)
        await adapter.delete_thread(66)

        self.assertEqual(len(bot.partial_messageables[67].send_calls), 1)
        self.assertEqual(archived.delete_calls, 1)
        self.assertEqual(bot.fetch_calls, 1)

    async def test_send_and_edit_ticket_reject_missing_embed_links_permission(self):
        me = object()
        seen_members = []
        channel = FakeChannel()
        channel.guild = types.SimpleNamespace(me=me)

        def deny_embed_links(member):
            seen_members.append(member)
            return types.SimpleNamespace(embed_links=False)

        channel.permissions_for = deny_embed_links
        adapter = adapter_module.DiscordTicketProjection(
            FakeBot({channel.id: channel}), lambda _ticket: object()
        )

        with self.assertRaisesRegex(
            projection_module.ProjectionUnavailable, "Embed Links"
        ):
            await adapter.send_ticket(ticket())
        self.assertEqual(channel.send_calls, [])

        with self.assertRaisesRegex(
            projection_module.ProjectionUnavailable, "Embed Links"
        ):
            await adapter.edit_ticket(ticket(message_id=55))
        self.assertEqual(channel.message.edit_calls, [])
        self.assertEqual(seen_members, [me, me])

    async def test_send_and_edit_ticket_recheck_embed_links_after_admission(self):
        allowed = True
        channel = FakeChannel()
        channel.guild = types.SimpleNamespace(me=object())
        channel.permissions_for = lambda _member: types.SimpleNamespace(
            embed_links=allowed
        )
        bot = FakeBot({channel.id: channel})
        adapter = adapter_module.DiscordTicketProjection(bot, lambda _ticket: object())

        class FlipOnAdmit:
            async def run_message(self, _priority, _channel_id, callback):
                nonlocal allowed
                allowed = False
                return await callback()

            async def run_scoped(self, _priority, _scope, callback):
                nonlocal allowed
                allowed = False
                return await callback()

        orig_for_bot = adapter_module.for_bot
        adapter_module.for_bot = lambda _bot: FlipOnAdmit()
        try:
            with self.assertRaisesRegex(
                projection_module.ProjectionUnavailable, "Embed Links"
            ):
                await adapter.send_ticket(ticket())
            self.assertEqual(channel.send_calls, [])

            allowed = True
            with self.assertRaisesRegex(
                projection_module.ProjectionUnavailable, "Embed Links"
            ):
                await adapter.edit_ticket(ticket(message_id=55))
            self.assertEqual(channel.message.edit_calls, [])
        finally:
            adapter_module.for_bot = orig_for_bot

    async def test_send_and_edit_ticket_reject_empty_embeds_response(self):
        channel = FakeChannel()
        channel.message.embeds = []
        channel.message.edit_result = types.SimpleNamespace(embeds=[])
        adapter = adapter_module.DiscordTicketProjection(
            FakeBot({channel.id: channel}), lambda _ticket: object()
        )

        with self.assertRaisesRegex(
            projection_module.ProjectionUnavailable, "omitted the ticket embed"
        ):
            await adapter.send_ticket(ticket())
        self.assertEqual(channel.message.delete_calls, 1)
        self.assertNotIn(55, adapter._sent_messages)

        channel.message.delete_error = discord.NotFound("already gone")
        with self.assertRaisesRegex(
            projection_module.ProjectionUnavailable, "omitted the ticket embed"
        ):
            await adapter.send_ticket(ticket())

        with self.assertRaisesRegex(
            projection_module.ProjectionUnavailable, "omitted the ticket embed"
        ):
            await adapter.edit_ticket(ticket(message_id=55))

    async def test_send_and_edit_ticket_succeed_with_embed_links_and_embeds(self):
        channel = FakeChannel()
        channel.guild = types.SimpleNamespace(me=object())
        channel.permissions_for = lambda _member: types.SimpleNamespace(embed_links=True)
        channel.message.embeds = [object()]
        channel.message.edit_result = types.SimpleNamespace(embeds=[object()])
        adapter = adapter_module.DiscordTicketProjection(
            FakeBot({channel.id: channel}), lambda _ticket: object()
        )

        message_id = await adapter.send_ticket(ticket())
        await adapter.edit_ticket(ticket(message_id=message_id))

        self.assertEqual(message_id, 55)
        self.assertEqual(len(channel.send_calls), 1)
        self.assertEqual(len(channel.message.edit_calls), 1)
