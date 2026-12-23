from __future__ import annotations

import asyncio
import importlib
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_NAME = "NHCogs"
PACKAGE_PATH = ROOT / PACKAGE_NAME
GITHUBTICKETS_PACKAGE_NAME = f"{PACKAGE_NAME}.githubtickets"
GITHUBTICKETS_PACKAGE_PATH = PACKAGE_PATH / "githubtickets"


def _install_discord_exceptions(discord):
    class HTTPException(Exception):
        def __init__(self, message="HTTP error", *, status=500, code=0):
            super().__init__(message)
            self.status = status
            self.code = code

    class NotFound(HTTPException):
        def __init__(self, message="Not found", *, code=10008):
            super().__init__(message, status=404, code=code)

    discord.HTTPException = HTTPException
    discord.NotFound = NotFound


def _install_discord_stub():
    discord = types.ModuleType("discord")
    ui = types.ModuleType("discord.ui")

    class ButtonStyle:
        primary = "primary"
        secondary = "secondary"
        danger = "danger"
        link = "link"

    class AllowedMentions:
        def __init__(self, *, everyone=True, users=True, roles=True, replied_user=True):
            self.everyone = everyone
            self.users = users
            self.roles = roles
            self.replied_user = replied_user

        @classmethod
        def none(cls):
            return cls(everyone=False, users=False, roles=False, replied_user=False)

    class Embed:
        def __init__(self, *, description=None):
            self.description = description

    class Item:
        pass

    class View:
        def __init__(self, *, timeout=180):
            self.timeout = timeout
            self.children = []
            self._finished = False

        def add_item(self, item):
            self.children.append(item)

        def stop(self):
            self._finished = True

        def is_finished(self):
            return self._finished

    class Modal(View):
        def __init__(self, *, title, timeout=None, custom_id=None):
            super().__init__(timeout=timeout)
            self.title = title
            self.custom_id = custom_id

    class Button(Item):
        def __init__(self, *, label=None, style=None, disabled=False, url=None, row=None):
            self.label = label
            self.style = style
            self.disabled = disabled
            self.url = url
            self.row = row
            self.callback = None

    class Label(Item):
        def __init__(self, *, text, component, description=None):
            self.text = text
            self.component = component
            self.description = description

    class TextInput(Item):
        def __init__(self, *, placeholder=None, default=None, required=True, max_length=None):
            self.placeholder = placeholder
            self.default = default
            self.value = default or ""
            self.required = required
            self.max_length = max_length

    class SelectOption:
        def __init__(self, *, label, value, description=None, default=False):
            self.label = label
            self.value = value
            self.description = description
            self.default = default

    class Select(Item):
        def __init__(
            self,
            *,
            placeholder=None,
            options=(),
            min_values=1,
            max_values=1,
            required=True,
            disabled=False,
        ):
            self.placeholder = placeholder
            self.options = list(options)
            self.min_values = min_values
            self.max_values = max_values
            self.required = required
            self.disabled = disabled
            self.values = [option.value for option in self.options if option.default]
            self.callback = None

    class UserSelect(Item):
        def __init__(
            self,
            *,
            placeholder=None,
            min_values=1,
            max_values=1,
            required=True,
            default_values=None,
        ):
            self.placeholder = placeholder
            self.min_values = min_values
            self.max_values = max_values
            self.required = required
            self.default_values = list(default_values or ())
            self.values = list(self.default_values)

    class Checkbox(Item):
        def __init__(self, *, default=False):
            self.default = default
            self.value = default

    class RadioGroupOption:
        def __init__(self, *, label, value, default=False):
            self.label = label
            self.value = value
            self.default = default

    class RadioGroup(Item):
        def __init__(self, *, options, required=True):
            self.options = list(options)
            self.required = required
            defaults = [option.value for option in self.options if option.default]
            self.value = defaults[0] if defaults else None

    ui.View = View
    ui.Modal = Modal
    ui.Item = Item
    ui.Button = Button
    ui.Label = Label
    ui.TextInput = TextInput
    ui.Select = Select
    ui.UserSelect = UserSelect
    ui.Checkbox = Checkbox
    ui.RadioGroup = RadioGroup
    _install_discord_exceptions(discord)
    discord.ui = ui
    discord.ButtonStyle = ButtonStyle
    discord.AllowedMentions = AllowedMentions
    discord.Embed = Embed
    discord.SelectOption = SelectOption
    discord.RadioGroupOption = RadioGroupOption
    discord.Interaction = type("Interaction", (), {})
    discord.Member = type("Member", (), {})
    discord.Object = lambda *, id: types.SimpleNamespace(id=id)
    discord.utils = types.SimpleNamespace(
        escape_markdown=lambda value: value.replace("_", r"\_"),
        escape_mentions=lambda value: value.replace("@", "@\u200b"),
    )
    sys.modules["discord"] = discord
    sys.modules["discord.ui"] = ui

    if "redbot.core" not in sys.modules:
        redbot = types.ModuleType("redbot")
        redbot_core = types.ModuleType("redbot.core")
        redbot_commands = types.ModuleType("redbot.core.commands")
        redbot_commands.Context = type("Context", (), {})
        redbot_core.commands = redbot_commands
        redbot.core = redbot_core
        sys.modules["redbot"] = redbot
        sys.modules["redbot.core"] = redbot_core
        sys.modules["redbot.core.commands"] = redbot_commands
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

    github_app = importlib.import_module(f"{GITHUBTICKETS_PACKAGE_NAME}.github_app")
    dashboard = importlib.import_module(f"{GITHUBTICKETS_PACKAGE_NAME}.dashboard")
    coordinator = importlib.import_module(f"{GITHUBTICKETS_PACKAGE_NAME}.coordinator")
    models = importlib.import_module(f"{GITHUBTICKETS_PACKAGE_NAME}.models")
    presentation = importlib.import_module(f"{GITHUBTICKETS_PACKAGE_NAME}.presentation")
    return github_app, dashboard, coordinator, models, presentation


github_app_module, dashboard_module, coordinator, models, presentation = _load_modules()


class FakeResponse:
    def __init__(self):
        self.messages = []
        self.modals = []
        self.edits = []
        self.defer_calls = 0
        self.defer_kwargs = []

    async def send_message(self, content=None, **kwargs):
        self.messages.append((content, kwargs))

    def is_done(self):
        return self.defer_calls > 0 or bool(self.messages) or bool(self.modals)

    async def send_modal(self, modal):
        self.modals.append(modal)

    async def edit_message(self, **kwargs):
        self.edits.append(kwargs)

    async def defer(self, **kwargs):
        self.defer_calls += 1
        self.defer_kwargs.append(kwargs)


class FakeInteraction:
    def __init__(self, user_id=10):
        self.user = types.SimpleNamespace(id=user_id)
        self.response = FakeResponse()
        self.client = types.SimpleNamespace()
        self.followup = types.SimpleNamespace(
            send=mock.AsyncMock(return_value=types.SimpleNamespace(id=555)),
            edit_message=mock.AsyncMock(),
        )
        self.guild_id = 100
        self.channel_id = 200
        self.deleted_original_responses = 0
        self.original_edits = []

    async def edit_original_response(self, **kwargs):
        self.original_edits.append(kwargs)

    async def delete_original_response(self):
        self.deleted_original_responses += 1


class FakeGuild:
    def __init__(self, members=()):
        self._members = {member.id: member for member in members}

    def get_member(self, user_id):
        return self._members.get(user_id)


class FakeStore:
    def __init__(self):
        self.teams = []
        self.profiles = {}
        self.profile_teams = {}
        self.team_profiles = {}
        self.search_results = {}
        self.save_calls = []
        self.ping_pref_calls = []
        self.save_error = None

    async def list_teams(self, _guild_id, *, include_excluded=False):
        if include_excluded:
            return tuple(self.teams)
        return tuple(team for team in self.teams if not team.excluded)

    async def get_profile(self, guild_id, user_id):
        return self.profiles.get((guild_id, user_id))

    async def save_profile(self, **kwargs):
        if self.save_error is not None:
            raise self.save_error
        self.save_calls.append(kwargs)
        profile = models.Profile(
            guild_id=kwargs["guild_id"],
            user_id=kwargs["user_id"],
            github_user_id=kwargs["github_user_id"],
            github_username=kwargs["github_username"],
            automatic_pings=kwargs["automatic_pings"],
            updated_at=kwargs["updated_at"],
            notify_pr_reviews=kwargs.get("notify_pr_reviews", True),
            notify_pr_review_comments=kwargs.get("notify_pr_review_comments", True),
            notify_author_pushes=kwargs.get("notify_author_pushes", True),
            github_verified=kwargs.get("github_verified", False),
        )
        if profile.github_username is None and not profile.automatic_pings:
            self.profiles.pop((profile.guild_id, profile.user_id), None)
            return None
        self.profiles[(profile.guild_id, profile.user_id)] = profile
        return profile

    async def update_profile_ping_preferences(self, **kwargs):
        if self.save_error is not None:
            raise self.save_error
        self.ping_pref_calls.append(kwargs)
        key = (kwargs["guild_id"], kwargs["user_id"])
        existing = self.profiles.get(key)
        if existing is not None and (
            existing.github_username is not None or existing.github_user_id is not None
        ):
            profile = models.Profile(
                guild_id=existing.guild_id,
                user_id=existing.user_id,
                github_user_id=existing.github_user_id,
                github_username=existing.github_username,
                automatic_pings=kwargs["automatic_pings"],
                updated_at=kwargs["updated_at"],
                notify_pr_reviews=kwargs["notify_pr_reviews"],
                notify_pr_review_comments=kwargs["notify_pr_review_comments"],
                notify_author_pushes=kwargs["notify_author_pushes"],
                github_verified=existing.github_verified,
            )
            self.profiles[key] = profile
            return profile
        if not kwargs["automatic_pings"]:
            self.profiles.pop(key, None)
            return None
        profile = models.Profile(
            guild_id=kwargs["guild_id"],
            user_id=kwargs["user_id"],
            github_user_id=None,
            github_username=None,
            automatic_pings=True,
            updated_at=kwargs["updated_at"],
            notify_pr_reviews=kwargs["notify_pr_reviews"],
            notify_pr_review_comments=kwargs["notify_pr_review_comments"],
            notify_author_pushes=kwargs["notify_author_pushes"],
            github_verified=False,
        )
        self.profiles[key] = profile
        return profile

    async def link_verified_github_account(self, **kwargs):
        if self.save_error is not None:
            raise self.save_error
        self.save_calls.append({**kwargs, "github_verified": True})
        existing = self.profiles.get((kwargs["guild_id"], kwargs["user_id"]))
        profile = models.Profile(
            guild_id=kwargs["guild_id"],
            user_id=kwargs["user_id"],
            github_user_id=kwargs["github_user_id"],
            github_username=kwargs["github_username"],
            automatic_pings=existing.automatic_pings if existing else False,
            updated_at=kwargs["updated_at"],
            notify_pr_reviews=existing.notify_pr_reviews if existing else True,
            notify_pr_review_comments=(
                existing.notify_pr_review_comments if existing else True
            ),
            notify_author_pushes=existing.notify_author_pushes if existing else True,
            github_verified=True,
        )
        self.profiles[(profile.guild_id, profile.user_id)] = profile
        return profile

    async def list_teams_for_profile(self, guild_id, profile, *, include_excluded=False):
        del include_excluded
        return tuple(self.profile_teams.get((guild_id, profile.user_id), ()))

    async def list_profiles_for_team(self, guild_id, team_id):
        return tuple(self.team_profiles.get((guild_id, team_id), ()))

    async def search_profiles_by_github_username(self, guild_id, query, *, limit=10):
        del limit
        return tuple(self.search_results.get((guild_id, query.strip().casefold()), ()))


class DashboardTests(unittest.IsolatedAsyncioTestCase):
    def make_dashboard(
        self,
        store=None,
        *,
        guild=None,
        member_actor_factory=None,
        start_device_flow=None,
        get_github_client=None,
        begin_unverified_link=None,
        on_profile_cleared=None,
    ):
        store = store or FakeStore()
        actor = coordinator.TicketActor(10, True, False)
        guild = guild or FakeGuild()
        member_actor_factory = member_actor_factory or (
            lambda member: coordinator.TicketActor(member.id, True, False)
        )

        async def default_start(_interaction, *, on_linked=None):
            del on_linked

        view = dashboard_module.GitHubTicketsDashboard(
            store,
            support=mock.Mock(report_operational_error=mock.AsyncMock()),
            guild_id=100,
            member_lookup=guild.get_member,
            actor_factory=lambda _interaction: actor,
            member_actor_factory=member_actor_factory,
            start_device_flow=start_device_flow or default_start,
            get_github_client=get_github_client or mock.AsyncMock(return_value=None),
            begin_unverified_link=begin_unverified_link or (lambda _guild, _user: lambda: True),
            on_profile_cleared=on_profile_cleared,
            clock=lambda: datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc),
        )
        return view, store, actor

    async def open_ticket_modal(
        self,
        store=None,
        actor=None,
        create_ticket=None,
    ):
        store = store or FakeStore()
        actor = actor or coordinator.TicketActor(10, True, False)

        async def successful_create(_request, _actor):
            return coordinator.TicketResult(True)

        interaction = FakeInteraction()
        await dashboard_module.send_new_ticket_modal(
            interaction,
            store,
            support=mock.Mock(report_operational_error=mock.AsyncMock()),
            guild_id=100,
            create_ticket=create_ticket or successful_create,
            actor_factory=lambda _interaction: actor,
        )
        return interaction.response.modals[0]

    async def test_dashboard_is_exact_ephemeral_profile_interface(self):
        view, _store, _actor = self.make_dashboard()
        interaction = FakeInteraction()

        await view.send(interaction)

        content, kwargs = interaction.response.messages[0]
        self.assertEqual(
            content,
            "Developer Profile\n"
            "GitHub: Not linked\n"
            "Review teams: None\n"
            "Pings: Automatic review assignments, PR approvals and change requests, "
            "PR review comments, Author pushes on claimed PRs",
        )
        self.assertTrue(kwargs["ephemeral"])
        self.assertEqual(
            [child.label for child in view.children],
            [
                "Link GitHub",
                "Ping Settings",
                "Browse Teams",
                "Find by GitHub username",
                "Clear Profile",
                "Link without verification",
            ],
        )
        self.assertEqual(view.children[0].style, discord.ButtonStyle.primary)
        self.assertTrue(view.children[4].disabled)

    async def test_dashboard_adapts_link_button_and_summary_for_profile_states_and_back(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        store = FakeStore()
        store.teams = [
            models.ReviewTeam(1, 100, "perf", "Performance Review", False, now),
            models.ReviewTeam(2, 100, "mb", "Multiblock Review", False, now),
        ]
        store.profiles[(100, 10)] = models.Profile(
            100, 10, 501, "mira-dev", False, now, github_verified=False
        )
        unverified_view, _s, _a = self.make_dashboard(store)
        unverified_interaction = FakeInteraction()
        await unverified_view.send(unverified_interaction)
        self.assertEqual(
            unverified_interaction.response.messages[0][0],
            "Developer Profile\n"
            "GitHub: `mira-dev` (unverified)\n"
            "Review teams: None\n"
            "Pings: PR approvals and change requests, PR review comments, Author pushes on claimed PRs",
        )
        self.assertEqual(unverified_view.children[0].label, "Verify GitHub")
        self.assertEqual(unverified_view.children[0].style, discord.ButtonStyle.primary)
        self.assertFalse(unverified_view.children[4].disabled)

        # Open TeamBrowser, update profile to verified with teams, and click Back.
        browse_interaction = FakeInteraction()
        await unverified_view.children[2].callback(browse_interaction)
        browser = browse_interaction.original_edits[0]["view"]
        store.profiles[(100, 10)] = models.Profile(
            100,
            10,
            501,
            "Pxx500",
            True,
            now,
            notify_pr_reviews=True,
            notify_pr_review_comments=False,
            notify_author_pushes=True,
            github_verified=True,
        )
        store.profile_teams[(100, 10)] = tuple(store.teams)
        back_interaction = FakeInteraction()
        await browser.children[3].callback(back_interaction)
        self.assertEqual(
            back_interaction.response.edits[0]["content"],
            "Developer Profile\n"
            "GitHub: `Pxx500` (verified)\n"
            "Review teams: Performance Review, Multiblock Review\n"
            "Pings: Automatic review assignments, PR approvals and change requests, Author pushes on claimed PRs",
        )
        self.assertIs(back_interaction.response.edits[0]["view"], unverified_view)
        self.assertEqual(unverified_view.children[0].label, "Change GitHub")
        self.assertEqual(unverified_view.children[0].style, discord.ButtonStyle.secondary)
        self.assertFalse(unverified_view.children[4].disabled)

        # Fresh dashboard open on verified profile shows the same state.
        verified_view, _s, _a = self.make_dashboard(store)
        verified_interaction = FakeInteraction()
        await verified_view.send(verified_interaction)
        self.assertEqual(
            verified_interaction.response.messages[0][0],
            "Developer Profile\n"
            "GitHub: `Pxx500` (verified)\n"
            "Review teams: Performance Review, Multiblock Review\n"
            "Pings: Automatic review assignments, PR approvals and change requests, Author pushes on claimed PRs",
        )
        self.assertEqual(verified_view.children[0].label, "Change GitHub")
        self.assertEqual(verified_view.children[0].style, discord.ButtonStyle.secondary)
        self.assertFalse(verified_view.children[4].disabled)

    async def test_github_username_lookup_returns_only_cached_participants_without_pinging(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        store = FakeStore()
        store.search_results[(100, "nov")] = (
            models.Profile(100, 10, 501, "Nova", True, now),
            models.Profile(100, 11, 502, "nova-extra", True, now),
            models.Profile(100, 12, 503, "NovaUnCached", True, now),
        )
        guild = FakeGuild(
            members=(
                types.SimpleNamespace(id=10, name="nova_dev"),
                types.SimpleNamespace(id=11, name="former_dev"),
            )
        )
        view, _store, _actor = self.make_dashboard(
            store,
            guild=guild,
            member_actor_factory=lambda member: coordinator.TicketActor(
                member.id, member.id == 10, False
            ),
        )
        open_interaction = FakeInteraction()
        await view.children[3].callback(open_interaction)
        modal = open_interaction.response.modals[0]
        modal.github_username.value = "nov"
        submit_interaction = FakeInteraction()
        await modal.on_submit(submit_interaction)

        content, kwargs = submit_interaction.response.messages[0]
        self.assertEqual(content, "<@10> | nova\\_dev | Nova (unverified)")
        self.assertTrue(kwargs["ephemeral"])
        self.assertFalse(kwargs["allowed_mentions"].users)

    async def test_github_username_lookup_reports_no_profile(self):
        view, _store, _actor = self.make_dashboard()
        open_interaction = FakeInteraction()
        await view.children[3].callback(open_interaction)
        modal = open_interaction.response.modals[0]
        modal.github_username.value = "missing"
        submit_interaction = FakeInteraction()
        await modal.on_submit(submit_interaction)
        self.assertEqual(submit_interaction.response.messages[0][0], "No profile")

    async def test_ping_settings_modal_preserves_verified_github_link_without_api_call(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        store = FakeStore()
        store.profiles[(100, 10)] = models.Profile(
            100, 10, 501, "OldName", False, now, github_verified=True
        )
        view, _store, _actor = self.make_dashboard(store)
        open_interaction = FakeInteraction()
        await view.children[1].callback(open_interaction)
        modal = open_interaction.response.modals[0]
        self.assertEqual(modal.title, "Ping Settings")
        self.assertEqual([child.text for child in modal.children], ["Ping notifications"])

        # Simulate concurrent Device Flow verification completing before submit.
        store.profiles[(100, 10)] = models.Profile(
            100, 10, 777, "VerifiedName", False, now, github_verified=True
        )
        modal.ping_preferences.values = [
            "automatic_pings",
            "notify_pr_reviews",
            "notify_author_pushes",
        ]
        submit = FakeInteraction()
        await modal.on_submit(submit)

        self.assertEqual(submit.response.defer_calls, 1)
        submit.followup.send.assert_not_awaited()
        self.assertEqual(store.save_calls, [])
        self.assertEqual(
            store.ping_pref_calls,
            [
                {
                    "guild_id": 100,
                    "user_id": 10,
                    "automatic_pings": True,
                    "notify_pr_reviews": True,
                    "notify_pr_review_comments": False,
                    "notify_author_pushes": True,
                    "updated_at": now,
                }
            ],
        )
        saved = store.profiles[(100, 10)]
        self.assertEqual(saved.github_user_id, 777)
        self.assertEqual(saved.github_username, "VerifiedName")
        self.assertTrue(saved.github_verified)
        self.assertTrue(saved.automatic_pings)
        self.assertFalse(saved.notify_pr_review_comments)

    async def test_link_without_verification_modal(self):
        user = github_app_module.GitHubUser(501, "Octocat")
        store = FakeStore()
        store.link_unverified_github_account = mock.AsyncMock()
        client = mock.Mock(get_user=mock.AsyncMock(return_value=user))
        view, _store, _actor = self.make_dashboard(
            store, get_github_client=mock.AsyncMock(return_value=client)
        )
        await view.render_content(10)
        button = view.children[5]
        self.assertEqual(button.label, "Link without verification")
        self.assertFalse(button.disabled)

        async def submit():
            opened = FakeInteraction()
            await button.callback(opened)
            modal = opened.response.modals[0]
            modal.github_username.value = "@octocat"
            interaction = FakeInteraction()
            await modal.on_submit(interaction)
            return interaction.followup.send.await_args.args[0]

        self.assertIn("linked as `Octocat` without verification", await submit())
        client.get_user.assert_awaited_with("@octocat")
        call = store.link_unverified_github_account.await_args.kwargs
        self.assertEqual((call["guild_id"], call["user_id"], call["github_user"]), (100, 10, user))

        for error, expected in (
            (models.GitHubAccountAlreadyLinked("501"), "already linked to another"),
            (models.GitHubAccountAlreadyVerified("10"), "already verified"),
        ):
            store.link_unverified_github_account.side_effect = error
            self.assertIn(expected, await submit())

        store.link_unverified_github_account.reset_mock()
        client.get_user.return_value = None
        self.assertIn("No GitHub user found", await submit())
        client.get_user.side_effect = github_app_module.GitHubRequestError("read user")
        self.assertIn("Could not look up", await submit())
        store.link_unverified_github_account.assert_not_awaited()

        store.profiles[(100, 10)] = models.Profile(
            100, 10, 501, "Octocat", False, datetime.now(timezone.utc), github_verified=True
        )
        await view.render_content(10)
        self.assertTrue(button.disabled)

    async def test_unverified_link_is_dropped_when_profile_is_cleared_during_lookup(self):
        for cancel in ("cancel", "cancel_user", None):
            with self.subTest(cancel=cancel):
                flows = dashboard_module.DeviceFlowManager()
                store = FakeStore()
                store.link_unverified_github_account = mock.AsyncMock()

                async def get_user(_login, flows=flows, cancel=cancel):
                    if cancel == "cancel":
                        await flows.cancel(100, 10)
                    elif cancel == "cancel_user":
                        await flows.cancel_user(10)
                    return github_app_module.GitHubUser(501, "Octocat")

                view, _store, _actor = self.make_dashboard(
                    store,
                    get_github_client=mock.AsyncMock(
                        return_value=mock.Mock(get_user=get_user)
                    ),
                    begin_unverified_link=flows.begin_unverified_link,
                )
                opened = FakeInteraction()
                await view.children[5].callback(opened)
                interaction = FakeInteraction()
                await opened.response.modals[0].on_submit(interaction)
                reply = interaction.followup.send.await_args.args[0]
                if cancel is None:
                    self.assertIn("without verification", reply)
                    store.link_unverified_github_account.assert_awaited_once()
                else:
                    self.assertIn("cancelled", reply)
                    store.link_unverified_github_account.assert_not_awaited()

    async def test_device_flow_links_account_and_offers_org_invite(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        store = FakeStore()
        manager = dashboard_module.DeviceFlowManager()
        session = github_app_module.DeviceFlowSession(
            device_code="dev-code",
            user_code="WXYZ-1234",
            verification_uri="https://github.com/login/device",
            expires_at=now + timedelta(minutes=15),
            interval_seconds=5,
        )
        polls = [
            github_app_module.DeviceFlowPollResult("pending", interval_seconds=5),
            github_app_module.DeviceFlowPollResult("pending", interval_seconds=10),
            github_app_module.DeviceFlowPollResult("authorized", access_token="ghu_ok"),
        ]
        sleep_calls = []

        async def fake_sleep(seconds):
            sleep_calls.append(seconds)

        client = mock.Mock()
        client.start_device_flow = mock.AsyncMock(return_value=session)
        client.poll_device_flow_token = mock.AsyncMock(side_effect=polls)
        client.get_authenticated_user = mock.AsyncMock(
            return_value=github_app_module.GitHubUser(777, "octocat")
        )
        invite_check = mock.AsyncMock(return_value="GTNewHorizons")
        invite_send = mock.AsyncMock(return_value="invite sent")

        interaction = FakeInteraction()
        await manager.start(
            interaction,
            guild_id=100,
            store=store,
            support=mock.Mock(report_operational_error=mock.AsyncMock()),
            actor_factory=lambda _i: coordinator.TicketActor(10, True, False),
            get_github_client=mock.AsyncMock(return_value=client),
            clock=lambda: now,
            check_org_invite_eligibility=invite_check,
            send_org_invite_request=invite_send,
            sleep=fake_sleep,
        )
        self.assertEqual(interaction.response.defer_calls, 1)
        prompt_text = interaction.followup.send.await_args.args[0]
        prompt_view = interaction.followup.send.await_args.kwargs["view"]
        self.assertIn("WXYZ-1234", prompt_text)
        self.assertEqual(prompt_view.children[0].label, "Open GitHub")
        self.assertEqual(prompt_view.children[0].style, discord.ButtonStyle.link)
        self.assertEqual(prompt_view.children[0].url, "https://github.com/login/device")
        self.assertEqual(prompt_view.children[1].label, "Cancel")

        task = manager._tasks[(100, 10)]
        await task
        self.assertEqual(sleep_calls, [5, 5, 10])
        self.assertEqual(store.profiles[(100, 10)].github_user_id, 777)
        self.assertEqual(store.profiles[(100, 10)].github_username, "octocat")
        self.assertTrue(store.profiles[(100, 10)].github_verified)
        edit_kwargs = interaction.followup.edit_message.await_args.kwargs
        self.assertIn("octocat", edit_kwargs["content"])
        self.assertIn("GTNewHorizons", edit_kwargs["content"])
        self.assertIsInstance(edit_kwargs["view"], dashboard_module.OrgInviteRequestView)

    async def test_device_flow_cancel_restart_denied_expired_and_already_linked(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        support = mock.Mock(report_operational_error=mock.AsyncMock())

        def actor_fn(_i):
            return coordinator.TicketActor(10, True, False)

        # Cancel stops polling and edits message.
        manager = dashboard_module.DeviceFlowManager()
        session = github_app_module.DeviceFlowSession(
            "d1", "CODE-1", "https://github.com/login/device", now + timedelta(minutes=15), 5
        )
        client = mock.Mock(
            start_device_flow=mock.AsyncMock(return_value=session),
            poll_device_flow_token=mock.AsyncMock(
                return_value=github_app_module.DeviceFlowPollResult("pending", interval_seconds=5)
            ),
        )
        started = asyncio.Event()

        async def blocking_sleep(_seconds):
            started.set()
            await asyncio.sleep(60)

        i1 = FakeInteraction()
        await manager.start(
            i1, guild_id=100, store=FakeStore(), support=support, actor_factory=actor_fn,
            get_github_client=mock.AsyncMock(return_value=client), clock=lambda: now, sleep=blocking_sleep,
        )
        await started.wait()
        view = i1.followup.send.await_args.kwargs["view"]
        cancel_i = FakeInteraction()
        await view.children[1].callback(cancel_i)
        self.assertEqual(cancel_i.response.edits[0]["content"], "GitHub verification cancelled")
        self.assertIsNone(cancel_i.response.edits[0]["view"])
        self.assertNotIn((100, 10), manager._tasks)

        # Restart cancels previous flow for same (guild_id, user_id), close() cancels all.
        started2 = asyncio.Event()

        async def sleep2(_seconds):
            started2.set()
            await asyncio.sleep(60)

        await manager.start(
            FakeInteraction(), guild_id=100, store=FakeStore(), support=support, actor_factory=actor_fn,
            get_github_client=mock.AsyncMock(return_value=client), clock=lambda: now, sleep=sleep2,
        )
        await started2.wait()
        first_task = manager._tasks[(100, 10)]
        await manager.start(
            FakeInteraction(), guild_id=100, store=FakeStore(), support=support, actor_factory=actor_fn,
            get_github_client=mock.AsyncMock(return_value=client), clock=lambda: now, sleep=sleep2,
        )
        self.assertTrue(first_task.cancelled())
        second_task = manager._tasks[(100, 10)]
        await manager.close()
        self.assertTrue(second_task.cancelled())
        self.assertEqual(manager._tasks, {})

        # Denied / expired / already linked
        terminal_manager = dashboard_module.DeviceFlowManager()
        for poll_result, save_err, expected in (
            (github_app_module.DeviceFlowPollResult("denied"), None, "cancelled on GitHub"),
            (github_app_module.DeviceFlowPollResult("expired"), None, "expired"),
            (
                github_app_module.DeviceFlowPollResult("authorized", access_token="t"),
                models.GitHubAccountAlreadyLinked("777"),
                "already linked",
            ),
        ):
            st = FakeStore()
            st.save_error = save_err
            cli = mock.Mock(
                start_device_flow=mock.AsyncMock(return_value=session),
                poll_device_flow_token=mock.AsyncMock(return_value=poll_result),
                get_authenticated_user=mock.AsyncMock(
                    return_value=github_app_module.GitHubUser(777, "octocat")
                ),
            )
            inter = FakeInteraction()
            await terminal_manager.start(
                inter, guild_id=100, store=st, support=support, actor_factory=actor_fn,
                get_github_client=mock.AsyncMock(return_value=cli), clock=lambda: now,
                sleep=lambda _s: asyncio.sleep(0),
            )
            await terminal_manager._tasks[(100, 10)]
            self.assertIn(expected, inter.followup.edit_message.await_args.kwargs["content"])

    async def test_device_flow_rejects_when_participant_role_revoked_mid_flow(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        store = FakeStore()
        support = mock.Mock(report_operational_error=mock.AsyncMock())
        eligible = True

        def actor_fn(_i):
            return coordinator.TicketActor(10, eligible, False)

        session = github_app_module.DeviceFlowSession(
            "d1",
            "CODE-1",
            "https://github.com/login/device",
            now + timedelta(minutes=15),
            5,
        )
        client = mock.Mock(
            start_device_flow=mock.AsyncMock(return_value=session),
            poll_device_flow_token=mock.AsyncMock(
                return_value=github_app_module.DeviceFlowPollResult(
                    "authorized", access_token="ghu_ok"
                )
            ),
            get_authenticated_user=mock.AsyncMock(
                return_value=github_app_module.GitHubUser(777, "octocat")
            ),
        )

        async def revoke_during_sleep(_seconds):
            nonlocal eligible
            eligible = False

        manager = dashboard_module.DeviceFlowManager()
        interaction = FakeInteraction()
        await manager.start(
            interaction,
            guild_id=100,
            store=store,
            support=support,
            actor_factory=actor_fn,
            get_github_client=mock.AsyncMock(return_value=client),
            clock=lambda: now,
            sleep=revoke_during_sleep,
        )
        await manager._tasks[(100, 10)]
        self.assertNotIn((100, 10), store.profiles)
        self.assertEqual(store.save_calls, [])
        self.assertEqual(
            interaction.followup.edit_message.await_args.kwargs["content"],
            presentation.CANNOT_USE_ACTION,
        )

    async def test_clear_profile_and_team_browser_interaction_check_guild_and_dm(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        store = FakeStore()
        store.teams = [models.ReviewTeam(1, 100, "perf", "Performance", False, now)]

        def make_actor(interaction):
            return coordinator.TicketActor(interaction.user.id, True, False)

        # Guild context (user_id=None)
        guild_view = dashboard_module.GitHubTicketsDashboard(
            store,
            support=mock.Mock(report_operational_error=mock.AsyncMock()),
            guild_id=100,
            member_lookup=lambda _id: None,
            actor_factory=make_actor,
            member_actor_factory=lambda member: coordinator.TicketActor(
                member.id, True, False
            ),
            start_device_flow=mock.AsyncMock(),
            get_github_client=mock.AsyncMock(return_value=None),
            begin_unverified_link=mock.Mock(),
            clock=lambda: now,
            user_id=None,
        )
        browse_guild = FakeInteraction(user_id=10)
        await guild_view.children[2].callback(browse_guild)
        guild_browser = browse_guild.original_edits[0]["view"]
        self.assertIsNone(guild_browser._user_id)
        self.assertTrue(await guild_browser.interaction_check(FakeInteraction(user_id=10)))
        self.assertTrue(await guild_browser.interaction_check(FakeInteraction(user_id=99)))

        clear_guild = FakeInteraction(user_id=10)
        await guild_view.children[4].callback(clear_guild)
        guild_confirm = clear_guild.response.messages[0][1]["view"]
        self.assertIsNone(guild_confirm._user_id)
        self.assertTrue(await guild_confirm.interaction_check(FakeInteraction(user_id=10)))
        self.assertTrue(await guild_confirm.interaction_check(FakeInteraction(user_id=99)))

        # DM context (user_id=10)
        dm_view = dashboard_module.GitHubTicketsDashboard(
            store,
            support=mock.Mock(report_operational_error=mock.AsyncMock()),
            guild_id=100,
            member_lookup=lambda _id: None,
            actor_factory=make_actor,
            member_actor_factory=lambda member: coordinator.TicketActor(
                member.id, True, False
            ),
            start_device_flow=mock.AsyncMock(),
            get_github_client=mock.AsyncMock(return_value=None),
            begin_unverified_link=mock.Mock(),
            clock=lambda: now,
            user_id=10,
            guild_name="Alpha Guild",
        )
        browse_dm = FakeInteraction(user_id=10)
        await dm_view.children[2].callback(browse_dm)
        dm_browser = browse_dm.original_edits[0]["view"]
        self.assertEqual(dm_browser._user_id, 10)
        self.assertTrue(await dm_browser.interaction_check(FakeInteraction(user_id=10)))
        wrong_browser_user = FakeInteraction(user_id=99)
        self.assertFalse(await dm_browser.interaction_check(wrong_browser_user))
        self.assertEqual(
            wrong_browser_user.response.messages[0][0], presentation.CANNOT_USE_ACTION
        )

        clear_dm = FakeInteraction(user_id=10)
        await dm_view.children[4].callback(clear_dm)
        dm_confirm = clear_dm.response.messages[0][1]["view"]
        self.assertEqual(dm_confirm._user_id, 10)
        self.assertTrue(await dm_confirm.interaction_check(FakeInteraction(user_id=10)))
        wrong_confirm_user = FakeInteraction(user_id=99)
        self.assertFalse(await dm_confirm.interaction_check(wrong_confirm_user))
        self.assertEqual(
            wrong_confirm_user.response.messages[0][0], presentation.CANNOT_USE_ACTION
        )

    async def test_dm_guild_select_view_paginates_over_25_guilds(self):
        guilds = [
            types.SimpleNamespace(id=idx, name=f"Guild {idx:02d}")
            for idx in range(1, 31)
        ]
        picker = dashboard_module.DMGuildSelectView(
            support=mock.Mock(report_operational_error=mock.AsyncMock()),
            user_id=10,
            guilds=guilds,
            is_eligible=lambda _gid, _uid: True,
            build_dashboard=mock.Mock(),
        )
        self.assertEqual(len(picker.guild_select.options), 25)
        self.assertEqual(picker.guild_select.options[0].label, "Guild 01")
        self.assertEqual(picker.guild_select.options[-1].label, "Guild 25")
        self.assertIsNotNone(picker.previous)
        self.assertIsNotNone(picker.next)
        self.assertTrue(picker.previous.disabled)
        self.assertFalse(picker.next.disabled)
        self.assertIn("Page 1 of 2", picker.prompt_text())

        next_click = FakeInteraction(user_id=10)
        await picker.next.callback(next_click)
        self.assertEqual(len(picker.guild_select.options), 5)
        self.assertEqual(picker.guild_select.options[0].label, "Guild 26")
        self.assertEqual(picker.guild_select.options[-1].label, "Guild 30")
        self.assertFalse(picker.previous.disabled)
        self.assertTrue(picker.next.disabled)
        self.assertIn("Page 2 of 2", next_click.response.edits[0]["content"])

        prev_click = FakeInteraction(user_id=10)
        await picker.previous.callback(prev_click)
        self.assertEqual(len(picker.guild_select.options), 25)
        self.assertTrue(picker.previous.disabled)
        self.assertFalse(picker.next.disabled)
        self.assertIn("Page 1 of 2", prev_click.response.edits[0]["content"])

        small_picker = dashboard_module.DMGuildSelectView(
            support=mock.Mock(report_operational_error=mock.AsyncMock()),
            user_id=10,
            guilds=guilds[:2],
            is_eligible=lambda _gid, _uid: True,
            build_dashboard=mock.Mock(),
        )
        self.assertIsNone(small_picker.previous)
        self.assertIsNone(small_picker.next)
        self.assertNotIn("Page ", small_picker.prompt_text())

    async def test_clear_profile_uses_one_button_confirmation_and_clears_silently(self):
        view, store, _actor = self.make_dashboard()
        open_interaction = FakeInteraction()
        await view.children[4].callback(open_interaction)
        content, kwargs = open_interaction.response.messages[0]
        self.assertEqual(content, "Are you sure?")
        confirmation = kwargs["view"]
        confirm_interaction = FakeInteraction()
        await confirmation.children[0].callback(confirm_interaction)
        self.assertEqual(confirm_interaction.deleted_original_responses, 1)
        self.assertEqual(store.save_calls[0]["github_user_id"], None)
        self.assertEqual(store.save_calls[0]["github_username"], None)
        self.assertEqual(store.save_calls[0]["automatic_pings"], False)

    async def test_browse_teams_reports_empty_catalog_and_paginates_visible_members(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        view, store, _actor = self.make_dashboard()
        empty_interaction = FakeInteraction()
        await view.children[2].callback(empty_interaction)
        self.assertEqual(
            empty_interaction.followup.send.await_args.args[0],
            "No review teams synced",
        )

        team = models.ReviewTeam(1, 100, "ae2-review", "AE2 Review", False, now)
        store.teams = [team]
        store.team_profiles[(100, 1)] = tuple(
            models.Profile(100, uid, 500 + uid, f"gh{uid}", True, now)
            for uid in range(1, 13)
        )
        guild = FakeGuild(
            members=tuple(types.SimpleNamespace(id=uid, name=f"dev{uid}") for uid in range(1, 12))
        )
        view2, _s, _a = self.make_dashboard(store, guild=guild)
        browse_interaction = FakeInteraction()
        await view2.children[2].callback(browse_interaction)
        browser = browse_interaction.original_edits[0]["view"]
        browser.team_select.values = ["1"]
        select_interaction = FakeInteraction()
        await browser.team_select.callback(select_interaction)
        page1 = select_interaction.response.edits[0]["content"]
        self.assertIn("AE2 Review", page1)
        self.assertIn("Page 1 of 2", page1)
        self.assertFalse(browser.next.disabled)

        next_interaction = FakeInteraction()
        await browser.next.callback(next_interaction)
        self.assertIn("Page 2 of 2", next_interaction.response.edits[0]["content"])

    async def test_developer_profile_helper_shows_synced_teams_and_embed_fallback(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        store = FakeStore()
        store.profiles[(100, 10)] = models.Profile(
            100, 10, 501, "mira", True, now, github_verified=True
        )
        store.profile_teams[(100, 10)] = (
            models.ReviewTeam(1, 100, "rendering-review", "Rendering Review", False, now),
        )
        interaction = FakeInteraction()
        await dashboard_module.send_developer_profile(
            interaction, store, guild_id=100, user_id=10
        )
        self.assertEqual(
            interaction.original_edits[0]["content"],
            "<@10> | mira\nRendering Review",
        )

        # Unverified profile shows (unverified).
        store.profiles[(100, 10)] = models.Profile(
            100, 10, 501, "mira", True, now, github_verified=False
        )
        unverified_interaction = FakeInteraction()
        await dashboard_module.send_developer_profile(
            unverified_interaction, store, guild_id=100, user_id=10
        )
        self.assertEqual(
            unverified_interaction.original_edits[0]["content"],
            "<@10> | mira (unverified)\nRendering Review",
        )

        # Long content switches to an embed.
        store.profile_teams[(100, 10)] = tuple(
            models.ReviewTeam(i, 100, f"team-{i}", f"Team {'x' * 90} {i}", False, now)
            for i in range(25)
        )
        long_interaction = FakeInteraction()
        await dashboard_module.send_developer_profile(
            long_interaction, store, guild_id=100, user_id=10
        )
        self.assertIsNone(long_interaction.original_edits[0]["content"])
        self.assertIsNotNone(long_interaction.original_edits[0]["embed"])

    async def test_new_ticket_modal_has_four_components_and_submits_teams(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        store = FakeStore()
        store.teams = [
            models.ReviewTeam(5, 100, "ae2-review", "AE2 Review", False, now),
            models.ReviewTeam(6, 100, "rendering-review", "Rendering Review", False, now),
        ]
        captured = []

        async def create_ticket(request, actor):
            captured.append((request, actor))
            return coordinator.TicketResult(True)

        modal = await self.open_ticket_modal(store=store, create_ticket=create_ticket)
        self.assertEqual(
            [child.text for child in modal.children],
            ["PR link", "Review teams", "Ping behavior", "Direct reviewer"],
        )

        modal.pr_link.value = "  https://github.com/GTNewHorizons/GT5-Unofficial/pull/1  "
        modal.teams.values = ["5"]
        modal.ping_behavior.value = models.RoutingMode.AUTOMATIC.value
        modal.direct_reviewer.values = [types.SimpleNamespace(id=10)]
        submit = FakeInteraction()
        await modal.on_submit(submit)

        self.assertEqual(len(captured), 1)
        req, _actor = captured[0]
        self.assertEqual(req.pr_url, "https://github.com/GTNewHorizons/GT5-Unofficial/pull/1")
        self.assertEqual(req.team_ids, (5,))
        self.assertIsNone(req.direct_target_id)

    async def test_new_ticket_modal_allows_selecting_all_visible_teams_with_long_names(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        empty_modal = await self.open_ticket_modal(store=FakeStore())
        self.assertEqual(empty_modal.teams.max_values, 1)
        self.assertTrue(empty_modal.teams.disabled)

        store = FakeStore()
        store.teams = [
            models.ReviewTeam(1, 100, "ui", "UI", False, now),
            models.ReviewTeam(2, 100, "qa", "QA", False, now),
            *[
                models.ReviewTeam(
                    idx,
                    100,
                    f"long-{idx}",
                    f"Team-{idx:02d}-" + "x" * 72,
                    False,
                    now,
                )
                for idx in range(3, 10)
            ],
        ]
        captured = []

        async def create_ticket(request, actor):
            captured.append((request, actor))
            return coordinator.TicketResult(True)

        modal = await self.open_ticket_modal(store=store, create_ticket=create_ticket)
        self.assertEqual(modal.teams.max_values, 9)
        modal.pr_link.value = "https://github.com/GTNewHorizons/GT5-Unofficial/pull/2"
        modal.teams.values = ["1", "2", "3"]
        modal.ping_behavior.value = models.RoutingMode.AUTOMATIC.value
        await modal.on_submit(FakeInteraction())
        self.assertEqual(captured[0][0].team_ids, (1, 2, 3))

        store_many = FakeStore()
        store_many.teams = [
            models.ReviewTeam(
                idx,
                100,
                f"team-{idx}",
                f"Team-{idx:02d}-" + "x" * 72,
                False,
                now,
            )
            for idx in range(1, 31)
        ]
        capped_modal = await self.open_ticket_modal(store=store_many)
        self.assertEqual(len(capped_modal.teams.options), 25)
        self.assertEqual(capped_modal.teams.max_values, 25)

    async def test_new_ticket_rejects_missing_direct_reviewer_and_self_review(self):
        modal = await self.open_ticket_modal()
        modal.pr_link.value = "https://github.com/GTNewHorizons/GT5-Unofficial/pull/1"
        modal.ping_behavior.value = models.RoutingMode.DIRECT_WAIT.value
        modal.direct_reviewer.values = []
        missing_submit = FakeInteraction()
        await modal.on_submit(missing_submit)
        self.assertEqual(
            missing_submit.response.messages[0][0],
            "Select a reviewer for direct pings",
        )

        modal.direct_reviewer.values = [types.SimpleNamespace(id=10)]
        self_submit = FakeInteraction()
        await modal.on_submit(self_submit)
        self.assertEqual(
            self_submit.response.messages[0][0],
            "You cannot select yourself as the reviewer",
        )

    async def test_device_flow_overlapping_start_and_close_prevent_stale_tasks(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        support = mock.Mock(report_operational_error=mock.AsyncMock())
        manager = dashboard_module.DeviceFlowManager()
        session = github_app_module.DeviceFlowSession(
            "d1", "CODE-1", "https://github.com/login/device", now + timedelta(minutes=15), 5
        )
        first_entered = asyncio.Event()
        release_first = asyncio.Event()
        started_poller = asyncio.Event()
        poll_calls = []

        async def get_client_first():
            first_entered.set()
            await release_first.wait()
            return client_first

        async def poll_first(_code, *, current_interval):
            poll_calls.append("first")
            return github_app_module.DeviceFlowPollResult("pending", interval_seconds=current_interval)

        async def poll_second(_code, *, current_interval):
            poll_calls.append("second")
            started_poller.set()
            await asyncio.sleep(60)
            return github_app_module.DeviceFlowPollResult("pending", interval_seconds=current_interval)

        client_first = mock.Mock(
            start_device_flow=mock.AsyncMock(return_value=session),
            poll_device_flow_token=mock.AsyncMock(side_effect=poll_first),
        )
        client_second = mock.Mock(
            start_device_flow=mock.AsyncMock(return_value=session),
            poll_device_flow_token=mock.AsyncMock(side_effect=poll_second),
        )
        actor_fn = lambda _i: coordinator.TicketActor(10, True, False)  # noqa: E731

        t1 = asyncio.create_task(
            manager.start(
                FakeInteraction(),
                guild_id=100,
                store=FakeStore(),
                support=support,
                actor_factory=actor_fn,
                get_github_client=get_client_first,
                clock=lambda: now,
                sleep=lambda _s: asyncio.sleep(0),
            )
        )
        await first_entered.wait()

        await manager.start(
            FakeInteraction(),
            guild_id=100,
            store=FakeStore(),
            support=support,
            actor_factory=actor_fn,
            get_github_client=mock.AsyncMock(return_value=client_second),
            clock=lambda: now,
            sleep=lambda _s: asyncio.sleep(0),
        )
        await started_poller.wait()
        release_first.set()
        await t1

        self.assertEqual(poll_calls, ["second"])
        self.assertEqual(len(manager._tasks), 1)

        # close() during start() prevents task registration and subsequent start() reports unavailable.
        close_entered = asyncio.Event()
        release_close = asyncio.Event()

        async def slow_send_followup(*_args, **_kwargs):
            close_entered.set()
            await release_close.wait()
            return types.SimpleNamespace(id=999)

        slow_interaction = FakeInteraction()
        slow_interaction.followup.send = mock.AsyncMock(side_effect=slow_send_followup)
        t_close = asyncio.create_task(
            manager.start(
                slow_interaction,
                guild_id=100,
                store=FakeStore(),
                support=support,
                actor_factory=actor_fn,
                get_github_client=mock.AsyncMock(return_value=client_second),
                clock=lambda: now,
                sleep=lambda _s: asyncio.sleep(0),
            )
        )
        await close_entered.wait()
        await manager.close()
        release_close.set()
        await t_close
        self.assertEqual(manager._tasks, {})
        self.assertEqual(manager._generations, {})

        after_close = FakeInteraction()
        await manager.start(
            after_close,
            guild_id=100,
            store=FakeStore(),
            support=support,
            actor_factory=actor_fn,
            get_github_client=mock.AsyncMock(return_value=client_second),
            clock=lambda: now,
            sleep=lambda _s: asyncio.sleep(0),
        )
        self.assertEqual(
            after_close.followup.send.await_args.args[0],
            dashboard_module.catalog_text("githubtickets.device_flow.unavailable"),
        )
        self.assertEqual(manager._tasks, {})

    async def test_device_flow_cancel_invalidates_even_when_edit_fails(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        support = mock.Mock(report_operational_error=mock.AsyncMock())
        manager = dashboard_module.DeviceFlowManager()
        session = github_app_module.DeviceFlowSession(
            "d1", "CODE-1", "https://github.com/login/device", now + timedelta(minutes=15), 5
        )
        client = mock.Mock(
            start_device_flow=mock.AsyncMock(return_value=session),
            poll_device_flow_token=mock.AsyncMock(
                return_value=github_app_module.DeviceFlowPollResult("pending", interval_seconds=5)
            ),
        )
        started = asyncio.Event()

        async def blocking_sleep(_seconds):
            started.set()
            await asyncio.sleep(60)

        i1 = FakeInteraction()
        await manager.start(
            i1,
            guild_id=100,
            store=FakeStore(),
            support=support,
            actor_factory=lambda _i: coordinator.TicketActor(10, True, False),
            get_github_client=mock.AsyncMock(return_value=client),
            clock=lambda: now,
            sleep=blocking_sleep,
        )
        await started.wait()
        task = manager._tasks[(100, 10)]
        view = i1.followup.send.await_args.kwargs["view"]

        cancel_i = FakeInteraction()
        cancel_i.response.edit_message = mock.AsyncMock(
            side_effect=discord.HTTPException("boom", status=500, code=50000)
        )
        with self.assertRaises(discord.HTTPException):
            await view.children[1].callback(cancel_i)

        self.assertTrue(task.cancelled())
        self.assertNotIn((100, 10), manager._tasks)
        self.assertNotIn((100, 10), manager._generations)

    async def test_clear_profile_and_cancel_user_prevent_inflight_authorization_write(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        support = mock.Mock(report_operational_error=mock.AsyncMock())
        session = github_app_module.DeviceFlowSession(
            "d1", "CODE-1", "https://github.com/login/device", now + timedelta(minutes=15), 5
        )

        # Case 1: ClearProfileConfirmation invokes on_profile_cleared before saving cleared profile.
        manager = dashboard_module.DeviceFlowManager()
        store = FakeStore()
        auth_entered = asyncio.Event()
        release_auth = asyncio.Event()

        async def slow_get_user(_token):
            auth_entered.set()
            await release_auth.wait()
            return github_app_module.GitHubUser(777, "octocat")

        client = mock.Mock(
            start_device_flow=mock.AsyncMock(return_value=session),
            poll_device_flow_token=mock.AsyncMock(
                return_value=github_app_module.DeviceFlowPollResult("authorized", access_token="tok")
            ),
            get_authenticated_user=mock.AsyncMock(side_effect=slow_get_user),
        )
        await manager.start(
            FakeInteraction(),
            guild_id=100,
            store=store,
            support=support,
            actor_factory=lambda _i: coordinator.TicketActor(10, True, False),
            get_github_client=mock.AsyncMock(return_value=client),
            clock=lambda: now,
            sleep=lambda _s: asyncio.sleep(0),
        )
        await auth_entered.wait()
        task = manager._tasks[(100, 10)]

        view, _s, _a = self.make_dashboard(store, on_profile_cleared=manager.cancel)
        open_i = FakeInteraction()
        await view.children[4].callback(open_i)
        confirm = open_i.response.messages[0][1]["view"]
        await confirm.children[0].callback(FakeInteraction())
        release_auth.set()
        await asyncio.gather(task, return_exceptions=True)
        self.assertNotIn((100, 10), store.profiles)

        # Case 2: cancel_user cancels flows across multiple guilds.
        started_guilds = set()
        both_started = asyncio.Event()

        async def guild_sleep(_s):
            await asyncio.sleep(60)

        for gid in (100, 200):
            async def get_cli(gid=gid):
                started_guilds.add(gid)
                if len(started_guilds) == 2:
                    both_started.set()
                return client

            await manager.start(
                FakeInteraction(),
                guild_id=gid,
                store=FakeStore(),
                support=support,
                actor_factory=lambda _i: coordinator.TicketActor(10, True, False),
                get_github_client=get_cli,
                clock=lambda: now,
                sleep=guild_sleep,
            )
        await both_started.wait()
        await manager.cancel_user(10)
        self.assertEqual(manager._tasks, {})
        self.assertEqual(manager._generations, {})

    async def test_update_prompt_uses_scheduler_and_logs_unexpected_http_errors(self):
        interaction = FakeInteraction()
        with mock.patch.object(dashboard_module, "for_bot") as for_bot_mock:
            scheduler = mock.Mock(run_interaction_reply=mock.AsyncMock())
            for_bot_mock.return_value = scheduler
            await dashboard_module.DeviceFlowManager._update_prompt(
                interaction, 555, "Done"
            )
            scheduler.run_interaction_reply.assert_awaited_once()
            args, kwargs = scheduler.run_interaction_reply.await_args
            self.assertIs(args[0], interaction.followup.edit_message)
            self.assertEqual(args[1], 555)
            self.assertEqual(kwargs["content"], "Done")

        # Expected expired-interaction errors (NotFound / code 50027) are silent.
        with mock.patch.object(dashboard_module.log, "warning") as warn_mock:
            interaction.followup.edit_message = mock.AsyncMock(
                side_effect=discord.NotFound("gone", code=10008)
            )
            await dashboard_module.DeviceFlowManager._update_prompt(
                interaction, 555, "Done"
            )
            interaction.followup.edit_message = mock.AsyncMock(
                side_effect=discord.HTTPException("expired", status=401, code=50027)
            )
            await dashboard_module.DeviceFlowManager._update_prompt(
                interaction, 555, "Done"
            )
            warn_mock.assert_not_called()

            interaction.followup.edit_message = mock.AsyncMock(
                side_effect=discord.HTTPException("server err", status=500, code=50000)
            )
            await dashboard_module.DeviceFlowManager._update_prompt(
                interaction, 555, "Done"
            )
            warn_mock.assert_called_once()

    async def test_device_flow_retries_transient_errors_and_clamps_deadline_and_copy(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        clock_box = [now]
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            clock_box[0] += timedelta(seconds=seconds)

        # 15-minute GitHub session is capped to 14 minutes and advertises 14 minutes.
        session = github_app_module.DeviceFlowSession(
            "d1", "CODE-14", "https://github.com/login/device", now + timedelta(minutes=15), 5
        )
        manager = dashboard_module.DeviceFlowManager()
        store = FakeStore()
        support = mock.Mock(report_operational_error=mock.AsyncMock())
        poll_effects = [
            github_app_module.GitHubRequestError(
                "poll device flow token",
                429,
                retryable=True,
                rate_limited=True,
                retry_at=now + timedelta(seconds=20),
            ),
            github_app_module.GitHubRequestError(
                "poll device flow token", 500, retryable=True
            ),
            github_app_module.DeviceFlowPollResult("pending", interval_seconds=5),
            github_app_module.DeviceFlowPollResult("authorized", access_token="ghu_ok"),
        ]
        client = mock.Mock(
            start_device_flow=mock.AsyncMock(return_value=session),
            poll_device_flow_token=mock.AsyncMock(side_effect=poll_effects),
            get_authenticated_user=mock.AsyncMock(
                return_value=github_app_module.GitHubUser(777, "octocat")
            ),
        )
        interaction = FakeInteraction()
        await manager.start(
            interaction,
            guild_id=100,
            store=store,
            support=support,
            actor_factory=lambda _i: coordinator.TicketActor(10, True, False),
            get_github_client=mock.AsyncMock(return_value=client),
            clock=lambda: clock_box[0],
            sleep=fake_sleep,
        )
        prompt_text = interaction.followup.send.await_args.args[0]
        self.assertIn("14 minutes", prompt_text)
        await manager._tasks[(100, 10)]
        self.assertEqual(sleeps, [5.0, 15.0, 5.0, 5.0])
        self.assertEqual(store.profiles[(100, 10)].github_username, "octocat")

        # Five consecutive transient errors abort as unavailable.
        clock_box[0] = now
        fail_client = mock.Mock(
            start_device_flow=mock.AsyncMock(return_value=session),
            poll_device_flow_token=mock.AsyncMock(
                side_effect=github_app_module.GitHubRequestError(
                    "poll device flow token", 503, retryable=True
                )
            ),
        )
        fail_i = FakeInteraction()
        await manager.start(
            fail_i,
            guild_id=100,
            store=FakeStore(),
            support=support,
            actor_factory=lambda _i: coordinator.TicketActor(10, True, False),
            get_github_client=mock.AsyncMock(return_value=fail_client),
            clock=lambda: clock_box[0],
            sleep=fake_sleep,
        )
        await manager._tasks[(100, 10)]
        self.assertEqual(fail_client.poll_device_flow_token.await_count, 5)
        self.assertEqual(
            fail_i.followup.edit_message.await_args.kwargs["content"],
            dashboard_module.catalog_text("githubtickets.device_flow.unavailable"),
        )

        # Sleep duration is clamped to remaining time before deadline.
        short_clock = [now]
        short_sleeps = []

        async def short_sleep(seconds):
            short_sleeps.append(seconds)
            short_clock[0] += timedelta(seconds=seconds)

        short_client = mock.Mock(
            poll_device_flow_token=mock.AsyncMock(
                return_value=github_app_module.DeviceFlowPollResult("pending", interval_seconds=30)
            )
        )
        status, token = await manager._poll_until_terminal(
            client=short_client,
            device_code="d1",
            initial_interval=30,
            deadline=now + timedelta(seconds=12),
            clock=lambda: short_clock[0],
            sleep=short_sleep,
        )
        self.assertEqual((status, token), ("expired", None))
        self.assertEqual(short_sleeps, [12.0])

    async def test_server_dashboard_refreshes_in_place_on_ping_link_and_clear(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        store = FakeStore()
        manager = dashboard_module.DeviceFlowManager()
        session = github_app_module.DeviceFlowSession(
            "d1",
            "CODE-1",
            "https://github.com/login/device",
            now + timedelta(minutes=15),
            5,
        )
        client = mock.Mock(
            start_device_flow=mock.AsyncMock(return_value=session),
            poll_device_flow_token=mock.AsyncMock(
                return_value=github_app_module.DeviceFlowPollResult(
                    "authorized", access_token="ghu_ok"
                )
            ),
            get_authenticated_user=mock.AsyncMock(
                return_value=github_app_module.GitHubUser(777, "octocat")
            ),
        )
        support = mock.Mock(report_operational_error=mock.AsyncMock())
        actor = coordinator.TicketActor(10, True, False)

        async def start_flow(flow_interaction, *, on_linked=None):
            await manager.start(
                flow_interaction,
                guild_id=100,
                store=store,
                support=support,
                actor_factory=lambda _i: actor,
                get_github_client=mock.AsyncMock(return_value=client),
                clock=lambda: now,
                on_linked=on_linked,
                sleep=lambda _s: asyncio.sleep(0),
            )

        view, _s, _a = self.make_dashboard(store, start_device_flow=start_flow)
        origin = FakeInteraction(user_id=10)
        await view.send(origin)
        self.assertEqual(view.children[0].label, "Link GitHub")
        self.assertTrue(view.children[4].disabled)

        # Ping Settings refreshes original dashboard message in place.
        open_ping = FakeInteraction(user_id=10)
        await view.children[1].callback(open_ping)
        modal = open_ping.response.modals[0]
        modal.ping_preferences.values = ["automatic_pings", "notify_pr_reviews"]
        await modal.on_submit(FakeInteraction(user_id=10))
        self.assertEqual(len(origin.original_edits), 1)
        self.assertIn(
            "Pings: Automatic review assignments, PR approvals and change requests",
            origin.original_edits[-1]["content"],
        )
        self.assertIs(origin.original_edits[-1]["view"], view)
        self.assertFalse(view.children[4].disabled)

        # Link GitHub Device Flow completion refreshes dashboard and updates buttons.
        link_click = FakeInteraction(user_id=10)
        await view.children[0].callback(link_click)
        await manager._tasks[(100, 10)]
        self.assertEqual(len(origin.original_edits), 2)
        self.assertIn("GitHub: `octocat` (verified)", origin.original_edits[-1]["content"])
        self.assertEqual(view.children[0].label, "Change GitHub")
        self.assertEqual(view.children[0].style, discord.ButtonStyle.secondary)
        self.assertFalse(view.children[4].disabled)

        # Clear Profile refreshes dashboard back to unlinked state.
        clear_open = FakeInteraction(user_id=10)
        await view.children[4].callback(clear_open)
        confirm = clear_open.response.messages[0][1]["view"]
        await confirm.children[0].callback(FakeInteraction(user_id=10))
        self.assertEqual(len(origin.original_edits), 3)
        self.assertEqual(
            origin.original_edits[-1]["content"],
            "Developer Profile\n"
            "GitHub: Not linked\n"
            "Review teams: None\n"
            "Pings: Automatic review assignments, PR approvals and change requests, "
            "PR review comments, Author pushes on claimed PRs",
        )
        self.assertEqual(view.children[0].label, "Link GitHub")
        self.assertEqual(view.children[0].style, discord.ButtonStyle.primary)
        self.assertTrue(view.children[4].disabled)

    async def test_dashboard_refresh_ignores_expired_interactions_and_logs_unexpected(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        store = FakeStore()
        manager = dashboard_module.DeviceFlowManager()
        session = github_app_module.DeviceFlowSession(
            "d1",
            "CODE-1",
            "https://github.com/login/device",
            now + timedelta(minutes=15),
            5,
        )
        client = mock.Mock(
            start_device_flow=mock.AsyncMock(return_value=session),
            poll_device_flow_token=mock.AsyncMock(
                return_value=github_app_module.DeviceFlowPollResult(
                    "authorized", access_token="ghu_ok"
                )
            ),
            get_authenticated_user=mock.AsyncMock(
                return_value=github_app_module.GitHubUser(777, "octocat")
            ),
        )
        support = mock.Mock(report_operational_error=mock.AsyncMock())
        actor = coordinator.TicketActor(10, True, False)

        async def start_flow(flow_interaction, *, on_linked=None):
            await manager.start(
                flow_interaction,
                guild_id=100,
                store=store,
                support=support,
                actor_factory=lambda _i: actor,
                get_github_client=mock.AsyncMock(return_value=client),
                clock=lambda: now,
                on_linked=on_linked,
                sleep=lambda _s: asyncio.sleep(0),
            )

        for error in (
            discord.NotFound("gone", code=10008),
            discord.HTTPException("expired", status=401, code=50027),
        ):
            view, _s, _a = self.make_dashboard(store, start_device_flow=start_flow)
            origin = FakeInteraction(user_id=10)
            origin.edit_original_response = mock.AsyncMock(side_effect=error)
            await view.send(origin)

            with mock.patch.object(dashboard_module.log, "warning") as warn_mock:
                # Ping Settings modal must succeed cleanly.
                open_ping = FakeInteraction(user_id=10)
                await view.children[1].callback(open_ping)
                modal = open_ping.response.modals[0]
                modal.ping_preferences.values = ["automatic_pings"]
                await modal.on_submit(FakeInteraction(user_id=10))

                # Device Flow must still post linked confirmation.
                link_click = FakeInteraction(user_id=10)
                await view.children[0].callback(link_click)
                await manager._tasks[(100, 10)]
                self.assertIn(
                    "octocat",
                    link_click.followup.edit_message.await_args.kwargs["content"],
                )

                # Clear Profile confirmation must succeed cleanly.
                clear_open = FakeInteraction(user_id=10)
                await view.children[4].callback(clear_open)
                confirm = clear_open.response.messages[0][1]["view"]
                await confirm.children[0].callback(FakeInteraction(user_id=10))
                warn_mock.assert_not_called()

        # Unexpected HTTP error logs a warning instead of crashing.
        view, _s, _a = self.make_dashboard(store, start_device_flow=start_flow)
        origin = FakeInteraction(user_id=10)
        origin.edit_original_response = mock.AsyncMock(
            side_effect=discord.HTTPException("boom", status=500, code=50000)
        )
        await view.send(origin)
        with mock.patch.object(dashboard_module.log, "warning") as warn_mock:
            await view.refresh(10)
            warn_mock.assert_called_once()

        # DeviceFlowManager catches arbitrary on_linked exceptions without failing verification.
        broken_flow = FakeInteraction(user_id=10)
        with mock.patch.object(dashboard_module.log, "warning") as warn_mock:
            await manager.start(
                broken_flow,
                guild_id=100,
                store=store,
                support=support,
                actor_factory=lambda _i: actor,
                get_github_client=mock.AsyncMock(return_value=client),
                clock=lambda: now,
                on_linked=mock.AsyncMock(side_effect=RuntimeError("boom")),
                sleep=lambda _s: asyncio.sleep(0),
            )
            await manager._tasks[(100, 10)]
            self.assertIn(
                "octocat",
                broken_flow.followup.edit_message.await_args.kwargs["content"],
            )
            warn_mock.assert_called_once()

    async def test_refresh_suppressed_while_browsing_teams_and_back_renders_latest(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        store = FakeStore()
        store.teams = [
            models.ReviewTeam(1, 100, "perf", "Performance Review", False, now)
        ]
        view, _s, _a = self.make_dashboard(store)
        origin = FakeInteraction(user_id=10)
        await view.send(origin)

        # Open Browse Teams.
        browse_click = FakeInteraction(user_id=10)
        await view.children[2].callback(browse_click)
        self.assertTrue(view._browsing_teams)
        browser = browse_click.original_edits[0]["view"]

        # Update profile while browsing; refresh must be suppressed.
        store.profiles[(100, 10)] = models.Profile(
            100, 10, 501, "octocat", True, now, github_verified=True
        )
        await view.refresh(10)
        self.assertEqual(origin.original_edits, [])

        # Back clears _browsing_teams and renders the latest profile state.
        back_click = FakeInteraction(user_id=10)
        await browser.children[3].callback(back_click)
        self.assertFalse(view._browsing_teams)
        self.assertIn("GitHub: `octocat` (verified)", back_click.response.edits[0]["content"])
        self.assertIs(back_click.response.edits[0]["view"], view)
        self.assertEqual(view.children[0].label, "Change GitHub")

        # Subsequent refresh works again.
        store.profiles[(100, 10)] = models.Profile(
            100, 10, 501, "octocat-2", True, now, github_verified=True
        )
        await view.refresh(10)
        self.assertEqual(len(origin.original_edits), 1)
        self.assertIn("GitHub: `octocat-2` (verified)", origin.original_edits[0]["content"])

    async def test_browse_teams_resets_flag_on_edit_error_and_skips_when_finished(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        store = FakeStore()
        store.teams = [
            models.ReviewTeam(1, 100, "perf", "Performance Review", False, now)
        ]
        view, _s, _a = self.make_dashboard(store)
        failing_browse = FakeInteraction(user_id=10)
        failing_browse.edit_original_response = mock.AsyncMock(
            side_effect=discord.HTTPException("boom", status=500, code=50000)
        )
        with self.assertRaises(discord.HTTPException):
            await view.children[2].callback(failing_browse)
        self.assertFalse(view._browsing_teams)

        view.stop()
        finished_browse = FakeInteraction(user_id=10)
        await view.children[2].callback(finished_browse)
        self.assertFalse(view._browsing_teams)
        self.assertEqual(finished_browse.original_edits, [])

    async def test_team_browser_back_never_reattaches_finished_view(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        store = FakeStore()
        store.teams = [
            models.ReviewTeam(1, 100, "perf", "Performance Review", False, now)
        ]
        view, _s, _a = self.make_dashboard(store)
        browse_click = FakeInteraction(user_id=10)
        await view.children[2].callback(browse_click)
        browser = browse_click.original_edits[0]["view"]

        view.stop()
        back_click = FakeInteraction(user_id=10)
        await browser.children[3].callback(back_click)
        self.assertFalse(view._browsing_teams)
        self.assertTrue(browser.is_finished())
        self.assertIsNone(back_click.response.edits[0]["view"])

    async def test_refresh_skips_when_finished_or_ineligible_before_and_at_admission(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        store = FakeStore()
        store.profiles[(100, 10)] = models.Profile(
            100, 10, 501, "octocat", True, now, github_verified=True
        )
        eligible = True
        actor = coordinator.TicketActor(10, True, False)

        # Finished before refresh -> skips edit.
        finished_view = dashboard_module.GitHubTicketsDashboard(
            store,
            support=mock.Mock(report_operational_error=mock.AsyncMock()),
            guild_id=100,
            member_lookup=lambda _id: None,
            actor_factory=lambda _i: actor,
            member_actor_factory=lambda m: coordinator.TicketActor(m.id, True, False),
            start_device_flow=mock.AsyncMock(),
            get_github_client=mock.AsyncMock(return_value=None),
            begin_unverified_link=mock.Mock(),
            clock=lambda: now,
            is_eligible=lambda _uid: eligible,
        )
        origin = FakeInteraction(user_id=10)
        await finished_view.send(origin)
        finished_view.stop()
        await finished_view.refresh(10)
        self.assertEqual(origin.original_edits, [])

        # Ineligible before refresh -> skips edit.
        eligible = False
        ineligible_view = dashboard_module.GitHubTicketsDashboard(
            store,
            support=mock.Mock(report_operational_error=mock.AsyncMock()),
            guild_id=100,
            member_lookup=lambda _id: None,
            actor_factory=lambda _i: actor,
            member_actor_factory=lambda m: coordinator.TicketActor(m.id, True, False),
            start_device_flow=mock.AsyncMock(),
            get_github_client=mock.AsyncMock(return_value=None),
            begin_unverified_link=mock.Mock(),
            clock=lambda: now,
            is_eligible=lambda _uid: eligible,
        )
        origin2 = FakeInteraction(user_id=10)
        await ineligible_view.send(origin2)
        await ineligible_view.refresh(10)
        self.assertEqual(origin2.original_edits, [])

        # Finished while waiting for admission -> skips interaction edit.
        eligible = True
        origin3 = FakeInteraction(user_id=10)
        await ineligible_view.send(origin3)

        def finish_on_admit(_bot):
            class _Adapter:
                async def run_interaction_reply(self, callback):
                    ineligible_view.stop()
                    return await callback()

            return _Adapter()

        with mock.patch.object(dashboard_module, "for_bot", side_effect=finish_on_admit):
            await ineligible_view.refresh(10)
        self.assertEqual(origin3.original_edits, [])

        # Loses eligibility while waiting for admission -> skips DM and interaction edits.
        dm_channel = types.SimpleNamespace(id=90)
        dm_message = types.SimpleNamespace(
            id=501, channel=dm_channel, edit=mock.AsyncMock()
        )
        dm_view = dashboard_module.GitHubTicketsDashboard(
            store,
            support=mock.Mock(report_operational_error=mock.AsyncMock()),
            guild_id=100,
            member_lookup=lambda _id: None,
            actor_factory=lambda _i: actor,
            member_actor_factory=lambda m: coordinator.TicketActor(m.id, True, False),
            start_device_flow=mock.AsyncMock(),
            get_github_client=mock.AsyncMock(return_value=None),
            begin_unverified_link=mock.Mock(),
            clock=lambda: now,
            bot=types.SimpleNamespace(),
            user_id=10,
            is_eligible=lambda _uid: eligible,
        )
        dm_view.attach_dm_message(dm_message)

        def revoke_on_admit(_bot):
            class _Adapter:
                async def run_scoped(self, _priority, _scope, callback):
                    nonlocal eligible
                    eligible = False
                    return await callback()

            return _Adapter()

        with mock.patch.object(dashboard_module, "for_bot", side_effect=revoke_on_admit):
            await dm_view.refresh(10)
        dm_message.edit.assert_not_awaited()

    async def test_modal_and_clear_isolate_callback_and_delete_errors(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        store = FakeStore()
        actor = coordinator.TicketActor(10, True, False)

        for err in (OSError("network down"), asyncio.TimeoutError()):
            with mock.patch.object(dashboard_module.log, "warning") as warn_mock:
                modal = dashboard_module.EditProfileModal(
                    store,
                    mock.Mock(report_operational_error=mock.AsyncMock()),
                    guild_id=100,
                    profile=None,
                    actor_factory=lambda _i: actor,
                    clock=lambda: now,
                    on_updated=mock.AsyncMock(side_effect=err),
                )
                modal.ping_preferences.values = ["automatic_pings"]
                submit = FakeInteraction(user_id=10)
                await modal.on_submit(submit)
                self.assertTrue(store.profiles[(100, 10)].automatic_pings)
                warn_mock.assert_called_once()

            with mock.patch.object(dashboard_module.log, "warning") as warn_mock:
                confirm = dashboard_module.ClearProfileConfirmation(
                    store,
                    mock.Mock(report_operational_error=mock.AsyncMock()),
                    guild_id=100,
                    actor_factory=lambda _i: actor,
                    clock=lambda: now,
                    on_updated=mock.AsyncMock(side_effect=err),
                )
                clear_i = FakeInteraction(user_id=10)
                clear_i.delete_original_response = mock.AsyncMock(
                    side_effect=discord.NotFound("gone", code=10008)
                )
                await confirm.children[0].callback(clear_i)
                self.assertNotIn((100, 10), store.profiles)
                warn_mock.assert_called_once()

        # Refresh catches OSError and TimeoutError on both DM and interaction edits.
        view, _s, _a = self.make_dashboard(store)
        origin = FakeInteraction(user_id=10)
        await view.send(origin)
        for err in (OSError("reset"), asyncio.TimeoutError()):
            origin.edit_original_response = mock.AsyncMock(side_effect=err)
            with mock.patch.object(dashboard_module.log, "warning") as warn_mock:
                await view.refresh(10)
                warn_mock.assert_called_once()

        dm_channel = types.SimpleNamespace(id=91)
        dm_message = types.SimpleNamespace(id=502, channel=dm_channel)
        view._bot = types.SimpleNamespace()
        view.attach_dm_message(dm_message)
        for err in (OSError("reset"), asyncio.TimeoutError()):
            dm_message.edit = mock.AsyncMock(side_effect=err)
            with mock.patch.object(dashboard_module.log, "warning") as warn_mock:
                await view.refresh(10)
                warn_mock.assert_called_once()

    async def test_concurrent_refreshes_are_serialized_with_matching_button_state(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        store = FakeStore()
        unlinked_entered = asyncio.Event()
        release_first = asyncio.Event()
        get_calls = 0

        orig_get = store.get_profile

        async def gated_get(guild_id, user_id):
            nonlocal get_calls
            get_calls += 1
            if get_calls == 2:
                result = await orig_get(guild_id, user_id)
                unlinked_entered.set()
                await release_first.wait()
                return result
            return await orig_get(guild_id, user_id)

        store.get_profile = gated_get
        view, _s, _a = self.make_dashboard(store)
        origin = FakeInteraction(user_id=10)
        await view.send(origin)

        snapshots = []

        async def record_edit(**kwargs):
            snapshots.append(
                (
                    kwargs["content"],
                    kwargs["view"].children[0].label,
                    kwargs["view"].children[0].style,
                    kwargs["view"].children[4].disabled,
                )
            )

        origin.edit_original_response = mock.AsyncMock(side_effect=record_edit)
        t1 = asyncio.create_task(view.refresh(10))
        await unlinked_entered.wait()

        store.profiles[(100, 10)] = models.Profile(
            100, 10, 501, "octocat", True, now, github_verified=True
        )
        t2 = asyncio.create_task(view.refresh(10))
        await asyncio.sleep(0)
        self.assertEqual(get_calls, 2)
        release_first.set()
        await asyncio.gather(t1, t2)

        self.assertEqual(len(snapshots), 2)
        self.assertIn("GitHub: Not linked", snapshots[0][0])
        self.assertEqual(snapshots[0][1:], ("Link GitHub", discord.ButtonStyle.primary, True))
        self.assertIn("GitHub: `octocat` (verified)", snapshots[1][0])
        self.assertEqual(
            snapshots[1][1:], ("Change GitHub", discord.ButtonStyle.secondary, False)
        )


if __name__ == "__main__":
    unittest.main()
