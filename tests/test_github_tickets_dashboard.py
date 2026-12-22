from __future__ import annotations

import importlib
import sys
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
PACKAGE_NAME = "NHCogs"
PACKAGE_PATH = ROOT / PACKAGE_NAME
GITHUBTICKETS_PACKAGE_NAME = f"{PACKAGE_NAME}.githubtickets"
GITHUBTICKETS_PACKAGE_PATH = PACKAGE_PATH / "githubtickets"


def _install_discord_stub():
    discord = types.ModuleType("discord")
    ui = types.ModuleType("discord.ui")

    class ButtonStyle:
        primary = "primary"
        secondary = "secondary"
        danger = "danger"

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

        def add_item(self, item):
            self.children.append(item)

    class Modal(View):
        def __init__(self, *, title, timeout=None, custom_id=None):
            super().__init__(timeout=timeout)
            self.title = title
            self.custom_id = custom_id

    class Button(Item):
        def __init__(self, *, label, style, disabled=False):
            self.label = label
            self.style = style
            self.disabled = disabled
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
    def __init__(self):
        self.response = FakeResponse()
        self.client = types.SimpleNamespace()
        self.followup = types.SimpleNamespace(send=mock.AsyncMock())
        self.guild_id = 100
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
        resolve_github_user=None,
    ):
        store = store or FakeStore()
        actor = coordinator.TicketActor(10, True, False)
        guild = guild or FakeGuild()
        member_actor_factory = member_actor_factory or (
            lambda member: coordinator.TicketActor(member.id, True, False)
        )

        async def default_resolve(login):
            return "ok", github_app_module.GitHubUser(9001, login)

        view = dashboard_module.GitHubTicketsDashboard(
            store,
            support=mock.Mock(report_operational_error=mock.AsyncMock()),
            guild_id=100,
            member_lookup=guild.get_member,
            actor_factory=lambda _interaction: actor,
            member_actor_factory=member_actor_factory,
            resolve_github_user=resolve_github_user or default_resolve,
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
        self.assertEqual(content, "Developer Profile")
        self.assertTrue(kwargs["ephemeral"])
        self.assertEqual(
            [child.label for child in view.children],
            [
                "Edit Profile",
                "Browse Teams",
                "Find by GitHub username",
                "Clear Profile",
            ],
        )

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
        await view.children[2].callback(open_interaction)
        modal = open_interaction.response.modals[0]
        modal.github_username.value = "nov"
        submit_interaction = FakeInteraction()
        await modal.on_submit(submit_interaction)

        content, kwargs = submit_interaction.response.messages[0]
        self.assertEqual(content, "<@10> | nova\\_dev | Nova")
        self.assertTrue(kwargs["ephemeral"])
        self.assertFalse(kwargs["allowed_mentions"].users)

    async def test_github_username_lookup_reports_no_profile(self):
        view, _store, _actor = self.make_dashboard()
        open_interaction = FakeInteraction()
        await view.children[2].callback(open_interaction)
        modal = open_interaction.response.modals[0]
        modal.github_username.value = "missing"
        submit_interaction = FakeInteraction()
        await modal.on_submit(submit_interaction)
        self.assertEqual(submit_interaction.response.messages[0][0], "No profile")

    async def test_edit_profile_modal_resolves_github_user_and_saves_silently(self):
        now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
        store = FakeStore()
        store.profiles[(100, 10)] = models.Profile(100, 10, 501, "OldName", False, now)

        async def resolve(login):
            return "ok", github_app_module.GitHubUser(777, f"{login}-canonical")

        view, _store, _actor = self.make_dashboard(store, resolve_github_user=resolve)
        open_interaction = FakeInteraction()
        await view.children[0].callback(open_interaction)
        modal = open_interaction.response.modals[0]
        self.assertEqual(
            [child.text for child in modal.children],
            ["GitHub username", "Ping notifications"],
        )

        modal.github_username.value = "https://github.com/Pxx500/"
        modal.ping_preferences.values = [
            "automatic_pings",
            "notify_pr_reviews",
            "notify_author_pushes",
        ]
        submit = FakeInteraction()
        await modal.on_submit(submit)

        self.assertEqual(submit.response.defer_calls, 1)
        submit.followup.send.assert_not_awaited()
        self.assertEqual(
            store.save_calls,
            [
                {
                    "guild_id": 100,
                    "user_id": 10,
                    "github_user_id": 777,
                    "github_username": "Pxx500-canonical",
                    "automatic_pings": True,
                    "notify_pr_reviews": True,
                    "notify_pr_review_comments": False,
                    "notify_author_pushes": True,
                    "updated_at": now,
                }
            ],
        )

    async def test_edit_profile_validates_username_not_found_and_duplicate_binding(self):
        store = FakeStore()

        async def not_found(_login):
            return "not_found", None

        view, _store, _actor = self.make_dashboard(store, resolve_github_user=not_found)
        open_interaction = FakeInteraction()
        await view.children[0].callback(open_interaction)
        modal = open_interaction.response.modals[0]

        modal.github_username.value = "-bad-user"
        bad_submit = FakeInteraction()
        await modal.on_submit(bad_submit)
        self.assertEqual(
            bad_submit.response.messages[0][0],
            "Enter a valid GitHub username or profile link",
        )

        modal.github_username.value = "ghost-user"
        missing_submit = FakeInteraction()
        await modal.on_submit(missing_submit)
        self.assertEqual(
            missing_submit.followup.send.await_args.args[0],
            "GitHub couldn't find a user with that username",
        )

        store.save_error = models.GitHubAccountAlreadyLinked("777")
        view2, _store2, _actor2 = self.make_dashboard(store)
        open2 = FakeInteraction()
        await view2.children[0].callback(open2)
        modal2 = open2.response.modals[0]
        modal2.github_username.value = "taken-user"
        dup_submit = FakeInteraction()
        await modal2.on_submit(dup_submit)
        self.assertEqual(
            dup_submit.followup.send.await_args.args[0],
            "That GitHub account is already linked to another developer profile",
        )

    async def test_clear_profile_uses_one_button_confirmation_and_clears_silently(self):
        view, store, _actor = self.make_dashboard()
        open_interaction = FakeInteraction()
        await view.children[3].callback(open_interaction)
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
        await view.children[1].callback(empty_interaction)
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
        await view2.children[1].callback(browse_interaction)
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
        store.profiles[(100, 10)] = models.Profile(100, 10, 501, "mira", True, now)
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


if __name__ == "__main__":
    unittest.main()
