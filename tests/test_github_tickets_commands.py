import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from tests.githubtickets_loader import isolated_githubtickets_modules

COMMAND_SIGNATURES = {
    "githubtickets channel": "[channel|clear]",
    "githubtickets invite channel": "[channel|clear]",
    "githubtickets invite ping": "[role|member|clear]",
    "githubtickets role add": "<role>",
    "githubtickets role remove": "<role>",
    "githubtickets onboardingdm": "<on|off>",
    "githubtickets team parent": "[slug]",
    "githubtickets team exclude": "<team>",
    "githubtickets team include": "<team>",
    "githubtickets maxpings": "<count>",
    "githubtickets timing protection": "<duration>",
    "githubtickets timing volunteer": "<duration>",
    "githubtickets timing online": "<duration>",
    "githubtickets timing idle": "<duration>",
    "githubtickets timing donotdisturb": "<duration>",
    "githubtickets timing offline": "<duration>",
    "githubtickets timing direct": "<duration>",
    "githubtickets profile clear": "<user_id>",
}


class _OverviewEmbed:
    def __init__(self, *, title=None, description=None):
        self.title = title
        self.description = description
        self.fields = []

    def add_field(self, *, name, value, inline):
        self.fields.append(SimpleNamespace(name=name, value=value, inline=inline))


def _registered_command_tree(cog_type, root):
    commands = tuple(cog_type.__cog_commands__)

    def clone(command):
        docstring = command.callback.__doc__ or ""
        return SimpleNamespace(
            name=command.name,
            qualified_name=command.qualified_name,
            signature=COMMAND_SIGNATURES.get(command.qualified_name, "")
            or getattr(command, "usage", "")
            or "",
            hidden=getattr(command, "hidden", False),
            short_doc=docstring.strip().splitlines()[0] if docstring.strip() else "",
            extras=dict(getattr(command, "extras", {}) or {}),
            commands=[
                clone(child)
                for child in commands
                if getattr(child, "parent", None) is command
                and not getattr(child, "hidden", False)
            ],
        )

    return clone(root)


def _leaf_command_names(command):
    if not command.commands:
        return [command.qualified_name]
    return [
        leaf
        for child in command.commands
        for leaf in _leaf_command_names(child)
    ]


class FakeContext:
    def __init__(self, guild_id=42, *, manage_messages=True, private=True):
        self.bot = SimpleNamespace()
        default_role = object()
        self.guild = (
            SimpleNamespace(id=guild_id, default_role=default_role, unavailable=False)
            if guild_id is not None
            else None
        )
        self.author = SimpleNamespace(id=20)

        def permissions_for(target):
            if target is default_role:
                return SimpleNamespace(view_channel=not private)
            return SimpleNamespace(manage_messages=manage_messages)

        self.channel = SimpleNamespace(id=30, permissions_for=permissions_for)
        self.bot.get_guild = lambda _id: self.guild
        if self.guild is not None:
            self.guild.get_channel_or_thread = {self.channel.id: self.channel}.get
            self.guild.get_member = {self.author.id: self.author}.get
        self.clean_prefix = "??"
        self.command = None
        self.send = mock.AsyncMock()


class GitHubTicketsCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temporary_directory = TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.data_path = Path(self.temporary_directory.name)

    async def test_public_rebuild_reports_missing_channel_and_empty_queue(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            ctx = FakeContext(private=False)
            cog = modules.githubtickets.GitHubTickets(ctx.bot, mock.Mock())
            cog.store.list_active_tickets = mock.AsyncMock(return_value=[])
            await cog.githubtickets_rebuild(ctx)
            ctx.send.assert_awaited_once_with(modules.githubtickets.presentation.TICKET_CHANNEL_NOT_CONFIGURED)
            cog.store.list_active_tickets.assert_not_awaited()
            await cog.config.guild_from_id(42).set_raw("ticket_channel_id", value=100)
            await cog.githubtickets_rebuild(ctx)
            self.assertIn("no active tickets", ctx.send.await_args.args[0])

    async def test_cancelling_rebuild_consumes_the_confirmation(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            ctx = FakeContext()
            rebuild = mock.AsyncMock()
            view = modules.dashboard.RebuildConfirmation(mock.Mock(), ctx.author.id, rebuild)
            click = SimpleNamespace(
                user=ctx.author, permissions=SimpleNamespace(manage_messages=True),
                response=mock.AsyncMock(),
            )
            self.assertTrue(await view.interaction_check(click))
            await view.children[1].callback(click)
            self.assertFalse(await view.interaction_check(click))
            click.response.edit_message.assert_awaited_once_with(content="Ticket rebuild cancelled", view=None)
            rebuild.assert_not_awaited()

    async def test_rebuild_requires_embed_links_permission(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            ctx = FakeContext(private=False)
            cog = modules.githubtickets.GitHubTickets(ctx.bot, mock.Mock())
            all_perms = {
                "view_channel": True,
                "read_message_history": True,
                "send_messages": True,
                "embed_links": True,
                "create_public_threads": True,
                "send_messages_in_threads": True,
                "manage_messages": True,
                "manage_threads": True,
            }
            me = object()
            full_channel = SimpleNamespace(
                guild=SimpleNamespace(me=me),
                mention="<#100>",
                permissions_for=lambda _target: SimpleNamespace(**all_perms),
            )
            missing_embed_channel = SimpleNamespace(
                guild=SimpleNamespace(me=me),
                mention="<#100>",
                permissions_for=lambda _target: SimpleNamespace(**{**all_perms, "embed_links": False}),
            )
            self.assertTrue(cog._can_rebuild(full_channel))
            self.assertFalse(cog._can_rebuild(missing_embed_channel))
            ctx.guild.get_channel = {100: missing_embed_channel}.get
            await cog.config.guild_from_id(42).set_raw("ticket_channel_id", value=100)
            cog.store.list_active_tickets = mock.AsyncMock(
                return_value=(SimpleNamespace(guild_id=42, channel_id=100),)
            )
            await cog.githubtickets_rebuild(ctx)
            self.assertIn("Embed Links", ctx.send.await_args.args[0])

    async def test_public_rebuild_is_scoped_confirmed_and_single_use(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            ctx = FakeContext(private=False)
            cog = modules.githubtickets.GitHubTickets(ctx.bot, mock.Mock())
            cog.store.runtime_guild_id = 42
            self.assertTrue(await cog.cog_check(ctx))
            self.assertFalse(await cog.cog_check(FakeContext(private=False, manage_messages=False)))
            channel = SimpleNamespace(
                guild=SimpleNamespace(me=object()), mention="<#100>",
                permissions_for=mock.Mock(return_value=mock.Mock()),
            )
            ctx.guild.get_channel = {100: channel}.get
            await cog.config.guild_from_id(42).set_raw("ticket_channel_id", value=100)
            target = SimpleNamespace(guild_id=42, channel_id=100)
            cog.store.list_active_tickets = mock.AsyncMock(return_value=(
                target, SimpleNamespace(guild_id=42, channel_id=101), SimpleNamespace(guild_id=24, channel_id=100),
            ))
            cog.coordinator.rebuild = mock.AsyncMock(return_value="rebuilt")
            await cog.githubtickets_rebuild(ctx)
            view = ctx.send.await_args.kwargs["view"]
            self.assertIn("Active tickets in <#100> · 1", ctx.send.await_args.args[0])
            self.assertIn("permanently deletes", ctx.send.await_args.args[0])
            cog.coordinator.rebuild.assert_not_awaited()
            click = SimpleNamespace(
                guild=ctx.guild, channel=ctx.channel,
                client=ctx.bot, channel_id=30, user=SimpleNamespace(id=21), permissions=SimpleNamespace(manage_messages=True),
                response=mock.AsyncMock(), message=SimpleNamespace(edit=mock.AsyncMock()),
            )
            self.assertFalse(await view.interaction_check(click))
            click.user = ctx.author
            click.permissions.manage_messages = False
            self.assertFalse(await view.interaction_check(click))
            click.permissions.manage_messages = True
            self.assertTrue(await view.interaction_check(click))
            await view.children[0].callback(click)
            self.assertFalse(await view.interaction_check(click))
            cog.coordinator.rebuild.assert_awaited_once_with(target)
            self.assertIn("Rebuilt 1", click.message.edit.await_args.kwargs["content"])

    async def test_cog_check_guards_every_prefix_command_in_guilds(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            cog = modules.githubtickets.GitHubTickets(SimpleNamespace(), mock.Mock(report_operational_error=mock.AsyncMock(), report_global_error=mock.AsyncMock(), handle_command_error=mock.AsyncMock()))
            cog.store.runtime_guild_id = 42
            commands = modules.githubtickets.GitHubTickets.__cog_commands__

            for command in commands:
                with self.subTest(command=command.qualified_name):
                    self.assertFalse(
                        await cog.cog_check(FakeContext(manage_messages=False))
                    )
                    self.assertFalse(await cog.cog_check(FakeContext(guild_id=None)))
                    self.assertTrue(
                        await cog.cog_check(FakeContext(manage_messages=True))
                    )

    async def test_bare_group_renders_the_accepted_overview_without_mentions(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            cog = modules.githubtickets.GitHubTickets(SimpleNamespace(), mock.Mock(report_operational_error=mock.AsyncMock(), report_global_error=mock.AsyncMock(), handle_command_error=mock.AsyncMock()))
            await cog.store.initialize()
            await cog.config.guild_from_id(42).set_raw(
                "ticket_channel_id", value=100
            )
            await cog.config.guild_from_id(42).set_raw(
                "participant_role_ids", value=[200, 201]
            )
            await cog.store.sync_teams(
                42,
                [
                    (
                        modules.github_app.GitHubTeam(
                            1, "rendering-review", "Rendering Review", 0
                        ),
                        [],
                    )
                ],
                datetime.now(timezone.utc),
            )
            ctx = FakeContext()
            ctx.command = _registered_command_tree(
                modules.githubtickets.GitHubTickets,
                modules.githubtickets.GitHubTickets.githubtickets,
            )

            with mock.patch.object(
                modules.githubtickets.discord,
                "Embed",
                _OverviewEmbed,
            ):
                await cog.githubtickets(ctx)

        self.assertEqual(ctx.send.await_count, 2)
        configuration = ctx.send.await_args_list[0].args[0]
        self.assertIn("GitHub App: Not configured", configuration)
        self.assertIn("Parent team: developers", configuration)
        self.assertIn("Ticket channel: <#100>", configuration)
        self.assertIn("Participant roles: <@&200>, <@&201>", configuration)
        self.assertIn("Review teams: Rendering Review", configuration)
        self.assertIn("Maximum automatic pings: 3", configuration)

        command_embed = ctx.send.await_args_list[1].kwargs["embed"]
        self.assertEqual(command_embed.title, "GitHub Tickets")
        rendered_commands = "\n".join(field.value for field in command_embed.fields)
        direct_names = [child.qualified_name for child in ctx.command.commands]
        deep_names = [
            leaf
            for child in ctx.command.commands
            for leaf in _leaf_command_names(child)
            if leaf not in direct_names
        ]
        for qualified_name in direct_names:
            self.assertIn(f"??{qualified_name}", rendered_commands)
        for qualified_name in deep_names:
            self.assertNotIn(f"??{qualified_name}", rendered_commands)
        self.assertIn("??githubtickets maxpings <count>", rendered_commands)
        self.assertIn("??githubtickets channel [channel|clear]", rendered_commands)
        self.assertIn("`??githubtickets onboardingdm`", rendered_commands)
        self.assertIn("`??githubtickets onboardingdm <on|off>`", rendered_commands)
        self.assertIn("Run a category below", command_embed.description)

        for call in ctx.send.await_args_list:
            allowed_mentions = call.kwargs["allowed_mentions"]
            self.assertFalse(allowed_mentions.users)
            self.assertFalse(allowed_mentions.roles)
            self.assertFalse(allowed_mentions.everyone)

    async def test_public_bare_group_hides_configuration_without_reading_it(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            cog = modules.githubtickets.GitHubTickets(SimpleNamespace(), mock.Mock(report_operational_error=mock.AsyncMock(), report_global_error=mock.AsyncMock(), handle_command_error=mock.AsyncMock()))
            await cog.store.initialize()
            await cog.config.guild_from_id(42).set_raw("ticket_channel_id", value=100)
            ctx = FakeContext(private=False)
            ctx.command = _registered_command_tree(
                modules.githubtickets.GitHubTickets,
                modules.githubtickets.GitHubTickets.githubtickets,
            )

            with mock.patch.object(
                modules.githubtickets.discord,
                "Embed",
                _OverviewEmbed,
            ):
                await cog.githubtickets(ctx)

        self.assertEqual(ctx.send.await_count, 1)
        embed = ctx.send.await_args.kwargs["embed"]
        rendered = "\n".join(field.value for field in embed.fields)
        fields = {field.name: field.value for field in embed.fields}
        self.assertIn("Current configuration", fields)
        self.assertIn("hidden", fields["Current configuration"])
        self.assertIn("Commands", fields)
        self.assertNotIn("<#100>", rendered)

    async def test_every_bare_subgroup_shows_its_commands(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            cog_type = modules.githubtickets.GitHubTickets
            cog = cog_type(SimpleNamespace(), mock.Mock(report_operational_error=mock.AsyncMock(), report_global_error=mock.AsyncMock(), handle_command_error=mock.AsyncMock()))
            await cog.store.initialize()
            commands = tuple(cog_type.__cog_commands__)
            groups = [
                command
                for command in commands
                if command.qualified_name
                not in {"githubtickets", "githubtickets channel"}
                and any(
                    getattr(child, "parent", None) is command
                    and not getattr(child, "hidden", False)
                    for child in commands
                )
            ]

            with mock.patch.object(
                modules.githubtickets.discord,
                "Embed",
                _OverviewEmbed,
            ):
                for group in groups:
                    with self.subTest(group=group.qualified_name):
                        ctx = FakeContext()
                        ctx.command = _registered_command_tree(cog_type, group)
                        await group.callback(cog, ctx)

                        embeds = [
                            call.kwargs["embed"]
                            for call in ctx.send.await_args_list
                            if "embed" in call.kwargs
                        ]
                        texts = [call.args[0] for call in ctx.send.await_args_list if call.args]
                        self.assertEqual(len(embeds), 1)
                        self.assertTrue(any("Ticket channel:" in text for text in texts))
                        rendered = "\n".join(
                            field.value for field in embeds[0].fields
                        )
                        if group.qualified_name == "githubtickets profile":
                            self.assertIn("`??githubtickets profile pings`", rendered)
                            self.assertIn("`??githubtickets profile github`", rendered)
                            self.assertNotIn("profile pings summary", rendered)
                            self.assertNotIn("profile github summary", rendered)
                            expected_commands = ["githubtickets profile clear"]
                        else:
                            expected_commands = _leaf_command_names(ctx.command)
                        for leaf_name in expected_commands:
                            self.assertIn(f"??{leaf_name}", rendered)
                            signature = COMMAND_SIGNATURES.get(leaf_name)
                            if signature is not None:
                                self.assertIn(
                                    f"??{leaf_name} {signature}",
                                    rendered,
                                )

    async def test_ping_summary_counts_all_stored_profiles_and_handles_empty_guild(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            cog = modules.githubtickets.GitHubTickets(SimpleNamespace(), mock.Mock())
            await cog.store.initialize()
            now = datetime.now(timezone.utc)
            for user_id, enabled in ((10, True), (20, False), (30, False)):
                await cog.store.save_profile(
                    guild_id=42,
                    user_id=user_id,
                    github_user_id=1000 + user_id,
                    github_username=f"dev{user_id}",
                    automatic_pings=enabled,
                    updated_at=now,
                )
            ctx = FakeContext()
            await cog.githubtickets_profile_pings_summary(ctx)
            content = ctx.send.await_args.args[0]
            self.assertIn("Total developer profiles: 3", content)
            self.assertIn("Enabled: 1 (33.3%)", content)
            self.assertIn("Disabled: 2 (66.7%)", content)
            mentions = ctx.send.await_args.kwargs["allowed_mentions"]
            self.assertFalse(mentions.users)
            self.assertFalse(mentions.roles)
            self.assertFalse(mentions.everyone)

            empty_ctx = FakeContext(guild_id=99)
            await cog.githubtickets_profile_pings_summary(empty_ctx)
            empty_content = empty_ctx.send.await_args.args[0]
            self.assertIn("Total developer profiles: 0", empty_content)
            self.assertIn("Enabled: 0 (0.0%)", empty_content)
            self.assertIn("Disabled: 0 (0.0%)", empty_content)

    async def test_ping_lists_filter_sort_paginate_and_keep_uncached_profiles(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            cog = modules.githubtickets.GitHubTickets(SimpleNamespace(), mock.Mock())
            await cog.store.initialize()
            now = datetime.now(timezone.utc)
            members = {
                user_id: SimpleNamespace(name=f"developer{100 - user_id:03}-long-discord-name")
                for user_id in range(1, 61)
            }
            for user_id in range(1, 62):
                enabled = user_id != 1
                await cog.store.save_profile(
                    guild_id=42,
                    user_id=user_id,
                    github_user_id=2000 + user_id if enabled else None,
                    github_username=f"github{user_id}" if enabled else None,
                    automatic_pings=enabled,
                    updated_at=now,
                )
            ctx = FakeContext()
            ctx.guild.get_member = members.get
            with (
                mock.patch.object(modules.githubtickets.discord.utils, "escape_markdown", str, create=True),
                mock.patch.object(modules.githubtickets.discord.utils, "escape_mentions", str, create=True),
            ):
                await cog.githubtickets_profile_pings_enabled(ctx)
                pages = [call.args[0] for call in ctx.send.await_args_list]
                self.assertGreater(len(pages), 1)
                self.assertTrue(all(len(page) <= 2000 for page in pages))
                content = "\n".join(pages)
                self.assertIn("Automatic pings enabled: 60", content)
                self.assertNotIn("<@1>", content)
                self.assertIn("<@61> | Discord username unavailable | github61 (unverified)", content)
                self.assertLess(content.index("<@60>"), content.index("<@2>"))
                for user_id in range(2, 62):
                    self.assertEqual(content.count(f"<@{user_id}>"), 1)
                for call in ctx.send.await_args_list:
                    mentions = call.kwargs["allowed_mentions"]
                    self.assertFalse(mentions.users)
                    self.assertFalse(mentions.roles)
                    self.assertFalse(mentions.everyone)

                ctx.send.reset_mock()
                await cog.githubtickets_profile_pings_disabled(ctx)
                ctx.send.assert_awaited_once()
                content = ctx.send.await_args.args[0]
                self.assertIn("Automatic pings disabled: 0", content)
                self.assertIn("No users found", content)
                self.assertNotIn("<@2>", content)

                empty_ctx = FakeContext(guild_id=99)
                empty_ctx.guild.get_member = members.get
                await cog.githubtickets_profile_pings_disabled(empty_ctx)
                self.assertIn("No users found", empty_ctx.send.await_args.args[0])

    async def test_ping_reports_reject_public_channels_before_reading_profiles(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            cog = modules.githubtickets.GitHubTickets(SimpleNamespace(), mock.Mock())
            await cog.store.initialize()
            now = datetime.now(timezone.utc)
            await cog.store.save_profile(
                guild_id=42,
                user_id=10,
                github_user_id=501,
                github_username="developer",
                automatic_pings=True,
                updated_at=now,
            )
            list_profiles = cog.store.list_profiles
            cog.store.list_profiles = mock.AsyncMock(wraps=list_profiles)
            for name in ("summary", "enabled", "disabled"):
                with self.subTest(command=name):
                    ctx = FakeContext(private=False)
                    with self.assertRaisesRegex(
                        modules.githubtickets.commands.UserFeedbackCheckFailure,
                        "channel hidden from `@everyone`",
                    ):
                        await getattr(cog, f"githubtickets_profile_pings_{name}")(ctx)
                    self.assertEqual(ctx.send.await_count, 0)
                    cog.store.list_profiles.assert_not_awaited()
                    profiles = await list_profiles(42)
                    self.assertEqual(tuple(profile.user_id for profile in profiles), (10,))

    async def test_github_verification_reports_reject_public_channels_before_reads_or_chunk(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            cog = modules.githubtickets.GitHubTickets(SimpleNamespace(), mock.Mock())
            await cog.store.initialize()
            cog._participant_roles[42] = frozenset({200})
            list_profiles = cog.store.list_profiles
            cog.store.list_profiles = mock.AsyncMock(wraps=list_profiles)
            for name in ("summary", "verified", "unverified"):
                with self.subTest(command=name):
                    ctx = FakeContext(private=False)
                    ctx.guild.chunked = False
                    ctx.guild.member_count = 1
                    ctx.guild.members = []
                    ctx.guild.chunk = mock.AsyncMock(return_value=[])
                    with self.assertRaisesRegex(
                        modules.githubtickets.commands.UserFeedbackCheckFailure,
                        "channel hidden from `@everyone`",
                    ):
                        await getattr(cog, f"githubtickets_profile_github_{name}")(ctx)
                    self.assertEqual(ctx.send.await_count, 0)
                    cog.store.list_profiles.assert_not_awaited()
                    ctx.guild.chunk.assert_not_awaited()

    async def test_github_verification_reports_classify_sort_escape_and_suppress_mentions(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            cog = modules.githubtickets.GitHubTickets(SimpleNamespace(), mock.Mock())
            await cog.store.initialize()
            now = datetime.now(timezone.utc)
            participant_role = SimpleNamespace(id=200)
            other_role = SimpleNamespace(id=300)
            cog._participant_roles[42] = frozenset({200})

            verified_member = SimpleNamespace(
                id=10, name="zoe_dev", bot=False, roles=(participant_role,)
            )
            legacy_unverified = SimpleNamespace(
                id=20, name="Alice@here", bot=False, roles=(participant_role,)
            )
            no_profile = SimpleNamespace(
                id=30, name="bob", bot=False, roles=(participant_role,)
            )
            verified_empty_username = SimpleNamespace(
                id=35, name="charlie", bot=False, roles=(participant_role,)
            )
            same_name_high_id = SimpleNamespace(
                id=50, name="amy", bot=False, roles=(participant_role,)
            )
            same_name_low_id = SimpleNamespace(
                id=40, name="amy", bot=False, roles=(participant_role,)
            )
            bot_member = SimpleNamespace(
                id=60, name="bot_user", bot=True, roles=(participant_role,)
            )
            non_participant = SimpleNamespace(
                id=70, name="outsider", bot=False, roles=(other_role,)
            )

            await cog.store.save_profile(
                guild_id=42,
                user_id=10,
                github_user_id=1010,
                github_username="zoe_gh",
                github_verified=True,
                automatic_pings=True,
                updated_at=now,
            )
            await cog.store.save_profile(
                guild_id=42,
                user_id=20,
                github_user_id=1020,
                github_username="alice_@everyone",
                github_verified=False,
                automatic_pings=False,
                updated_at=now,
            )
            await cog.store.save_profile(
                guild_id=42,
                user_id=35,
                github_user_id=None,
                github_username="",
                github_verified=True,
                automatic_pings=False,
                updated_at=now,
            )
            await cog.store.save_profile(
                guild_id=42,
                user_id=50,
                github_user_id=1050,
                github_username="amy50",
                github_verified=True,
                automatic_pings=False,
                updated_at=now,
            )
            await cog.store.save_profile(
                guild_id=42,
                user_id=40,
                github_user_id=1040,
                github_username="amy40",
                github_verified=True,
                automatic_pings=False,
                updated_at=now,
            )
            await cog.store.save_profile(
                guild_id=42,
                user_id=60,
                github_user_id=1060,
                github_username="bot_gh",
                github_verified=True,
                automatic_pings=False,
                updated_at=now,
            )
            await cog.store.save_profile(
                guild_id=42,
                user_id=70,
                github_user_id=1070,
                github_username="outsider_gh",
                github_verified=True,
                automatic_pings=False,
                updated_at=now,
            )

            ctx = FakeContext()
            ctx.guild.members = (
                verified_member,
                legacy_unverified,
                no_profile,
                verified_empty_username,
                same_name_high_id,
                same_name_low_id,
                bot_member,
                non_participant,
            )

            def fake_escape_markdown(text):
                return text.replace("_", r"\_")

            def fake_escape_mentions(text):
                return text.replace("@", "@\u200b")

            with (
                mock.patch.object(
                    modules.githubtickets.discord.utils,
                    "escape_markdown",
                    fake_escape_markdown,
                    create=True,
                ),
                mock.patch.object(
                    modules.githubtickets.discord.utils,
                    "escape_mentions",
                    fake_escape_mentions,
                    create=True,
                ),
            ):
                await cog.githubtickets_profile_github_summary(ctx)
                summary = ctx.send.await_args.args[0]
                self.assertEqual(
                    summary,
                    "GitHub account verification\n"
                    "Total participants: 6\n"
                    "Verified: 3 (50.0%)\n"
                    "Unverified: 3 (50.0%)\n"
                    "Unverified link: 1 · Not linked: 2",
                )
                mentions = ctx.send.await_args.kwargs["allowed_mentions"]
                self.assertFalse(mentions.users)
                self.assertFalse(mentions.roles)
                self.assertFalse(mentions.everyone)

                ctx.send.reset_mock()
                await cog.githubtickets_profile_github_verified(ctx)
                verified_text = ctx.send.await_args.args[0]
                self.assertEqual(
                    verified_text,
                    "Verified GitHub accounts: 3\n"
                    "<@40> | amy | amy40\n"
                    "<@50> | amy | amy50\n"
                    "<@10> | zoe\\_dev | zoe\\_gh",
                )
                mentions = ctx.send.await_args.kwargs["allowed_mentions"]
                self.assertFalse(mentions.users)
                self.assertFalse(mentions.roles)
                self.assertFalse(mentions.everyone)

                ctx.send.reset_mock()
                await cog.githubtickets_profile_github_unverified(ctx)
                unverified_text = ctx.send.await_args.args[0]
                self.assertEqual(
                    unverified_text,
                    "Unverified GitHub accounts: 3\n"
                    "<@20> | Alice@\u200bhere | alice\\_@\u200beveryone (unverified)\n"
                    "<@30> | bob\n"
                    "<@35> | charlie",
                )
                mentions = ctx.send.await_args.kwargs["allowed_mentions"]
                self.assertFalse(mentions.users)
                self.assertFalse(mentions.roles)
                self.assertFalse(mentions.everyone)

    async def test_github_verification_reports_paginate_long_lists(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            cog = modules.githubtickets.GitHubTickets(SimpleNamespace(), mock.Mock())
            await cog.store.initialize()
            role = SimpleNamespace(id=200)
            cog._participant_roles[42] = frozenset({200})
            ctx = FakeContext()
            ctx.guild.members = tuple(
                SimpleNamespace(
                    id=user_id,
                    name=f"participant-{100 - user_id:03}-long-discord-name",
                    bot=False,
                    roles=(role,),
                )
                for user_id in range(1, 61)
            )
            with (
                mock.patch.object(
                    modules.githubtickets.discord.utils, "escape_markdown", str, create=True
                ),
                mock.patch.object(
                    modules.githubtickets.discord.utils, "escape_mentions", str, create=True
                ),
            ):
                await cog.githubtickets_profile_github_unverified(ctx)
            pages = [call.args[0] for call in ctx.send.await_args_list]
            self.assertGreater(len(pages), 1)
            self.assertTrue(all(len(page) <= 2000 for page in pages))
            combined = "\n".join(pages)
            self.assertIn("Unverified GitHub accounts: 60", combined)
            self.assertLess(combined.index("<@60>"), combined.index("<@1>"))
            for call in ctx.send.await_args_list:
                mentions = call.kwargs["allowed_mentions"]
                self.assertFalse(mentions.users)
                self.assertFalse(mentions.roles)
                self.assertFalse(mentions.everyone)

    async def test_github_verification_reports_handle_empty_roles_and_incomplete_cache(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            cog = modules.githubtickets.GitHubTickets(SimpleNamespace(), mock.Mock())
            await cog.store.initialize()
            ctx = FakeContext()
            ctx.guild.chunked = False
            ctx.guild.member_count = 1
            ctx.guild.members = ()
            ctx.guild.chunk = mock.AsyncMock(return_value=[])

            # Empty participant roles: returns 0 / No users found without chunking
            await cog.githubtickets_profile_github_summary(ctx)
            self.assertEqual(
                ctx.send.await_args.args[0],
                "GitHub account verification\n"
                "Total participants: 0\n"
                "Verified: 0 (0.0%)\n"
                "Unverified: 0 (0.0%)\n"
                "Unverified link: 0 · Not linked: 0",
            )
            await cog.githubtickets_profile_github_verified(ctx)
            self.assertEqual(
                ctx.send.await_args.args[0],
                "Verified GitHub accounts: 0\nNo users found",
            )
            await cog.githubtickets_profile_github_unverified(ctx)
            self.assertEqual(
                ctx.send.await_args.args[0],
                "Unverified GitHub accounts: 0\nNo users found",
            )
            ctx.guild.chunk.assert_not_awaited()

            # Configured role + incomplete member cache: reports incomplete message, not 0%
            cog._participant_roles[42] = frozenset({200})
            ctx.guild.chunk = mock.AsyncMock(side_effect=TimeoutError())
            for name in ("summary", "verified", "unverified"):
                with self.subTest(command=name):
                    ctx.send.reset_mock()
                    await getattr(cog, f"githubtickets_profile_github_{name}")(ctx)
                    self.assertEqual(
                        ctx.send.await_args.args[0],
                        "The server member list is not fully loaded yet, so participant verification status could not be checked",
                    )
                    mentions = ctx.send.await_args.kwargs["allowed_mentions"]
                    self.assertFalse(mentions.users)
                    self.assertFalse(mentions.roles)
                    self.assertFalse(mentions.everyone)

    async def test_resource_commands_store_values_and_use_accepted_confirmations(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            cog = modules.githubtickets.GitHubTickets(SimpleNamespace(), mock.Mock(report_operational_error=mock.AsyncMock(), report_global_error=mock.AsyncMock(), handle_command_error=mock.AsyncMock()))
            await cog.store.initialize()
            ctx = FakeContext()
            class FakeTextChannel:
                id = 100
                mention = "#github-tickets"

            modules.githubtickets.discord.TextChannel = FakeTextChannel
            channel = FakeTextChannel()
            role = SimpleNamespace(id=200, mention="@GT:NH Devs")

            await cog.store.sync_teams(
                42,
                [
                    (
                        modules.github_app.GitHubTeam(
                            7, "game-balance-leads", "Game Balance Leads", 0
                        ),
                        [],
                    )
                ],
                datetime.now(timezone.utc),
            )
            await cog.githubtickets_channel(ctx, channel)
            await cog.githubtickets_role_add(ctx, role)
            await cog.githubtickets_team_parent(ctx, slug=None)
            await cog.githubtickets_team_parent(ctx, slug="reviewers")
            await cog.githubtickets_team_exclude(ctx, team="Game Balance Leads")
            await cog.githubtickets_team_include(ctx, team="game-balance-leads")
            await cog.githubtickets_maxpings(ctx, count=5)
            await cog.githubtickets_timing_donotdisturb(ctx, duration="8h")

            config = await cog.config.guild_from_id(42).all()
            teams = await cog.store.list_teams(42)

        self.assertEqual(config["ticket_channel_id"], 100)
        self.assertEqual(config["participant_role_ids"], [200])
        self.assertEqual(config["parent_team_slug"], "reviewers")
        self.assertEqual(config["max_pings"], 5)
        self.assertEqual(config["dnd_response_seconds"], 8 * 60 * 60)
        self.assertEqual(tuple(team.name for team in teams), ("Game Balance Leads",))
        messages = [call.args[0] for call in ctx.send.await_args_list]
        self.assertEqual(
            messages,
            [
                "Ticket channel set to #github-tickets",
                "Participant role added: @GT:NH Devs",
                "Parent GitHub team: developers\nChange it with `??githubtickets team parent <slug>`",
                "Parent GitHub team set to reviewers",
                "Excluded review team: Game Balance Leads",
                "Included review team: Game Balance Leads",
                "Maximum automatic pings set to 5",
                "Do Not Disturb response time set to 8 hours",
            ],
        )

    async def test_profile_clear_accepts_mention_or_digits_and_rejects_letters(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            cog = modules.githubtickets.GitHubTickets(
                SimpleNamespace(),
                mock.Mock(
                    report_operational_error=mock.AsyncMock(),
                    report_global_error=mock.AsyncMock(),
                    handle_command_error=mock.AsyncMock(),
                ),
            )
            await cog.store.initialize()
            ctx = FakeContext()
            now = datetime.now(timezone.utc)
            for user_id in (20, 21, 22):
                await cog.store.save_profile(
                    guild_id=42,
                    user_id=user_id,
                    github_user_id=3000 + user_id,
                    github_username=f"dev{user_id}",
                    automatic_pings=False,
                    updated_at=now,
                )

            await cog.githubtickets_profile_clear(ctx, "set")
            await cog.githubtickets_profile_clear(ctx, "alice")
            await cog.githubtickets_profile_clear(ctx, "0")
            self.assertIsNotNone(await cog.store.get_profile(42, 20))

            await cog.githubtickets_profile_clear(ctx, "<@20>")
            await cog.githubtickets_profile_clear(ctx, "21")
            await cog.githubtickets_profile_clear(ctx, "<@!22>")

        self.assertIsNone(await cog.store.get_profile(42, 20))
        self.assertIsNone(await cog.store.get_profile(42, 21))
        self.assertIsNone(await cog.store.get_profile(42, 22))
        self.assertEqual(
            [call.args[0] for call in ctx.send.await_args_list],
            [
                "Invalid user ID",
                "Invalid user ID",
                "Invalid user ID",
                "Profile cleared: 20",
                "Profile cleared: 21",
                "Profile cleared: 22",
            ],
        )

    async def test_channel_set_rejects_a_non_text_guild_channel_with_accepted_copy(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            cog = modules.githubtickets.GitHubTickets(SimpleNamespace(), mock.Mock(report_operational_error=mock.AsyncMock(), report_global_error=mock.AsyncMock(), handle_command_error=mock.AsyncMock()))
            await cog.store.initialize()
            ctx = FakeContext()

            class FakeTextChannel:
                pass

            modules.githubtickets.discord.TextChannel = FakeTextChannel
            await cog.githubtickets_channel(
                ctx,
                SimpleNamespace(id=100, mention="#voice"),
            )
            await cog.githubtickets_channel_set(
                ctx,
                SimpleNamespace(id=100, mention="#voice"),
            )

            config = await cog.config.guild_from_id(42).all()

        self.assertIsNone(config["ticket_channel_id"])
        self.assertEqual(
            [call.args[0] for call in ctx.send.await_args_list],
            [
                "Ticket channel must be a text channel",
                "Ticket channel must be a text channel",
            ],
        )

    async def test_configuration_errors_use_only_the_accepted_copy(self):
        with isolated_githubtickets_modules(self.data_path) as modules:
            cog = modules.githubtickets.GitHubTickets(SimpleNamespace(), mock.Mock(report_operational_error=mock.AsyncMock(), report_global_error=mock.AsyncMock(), handle_command_error=mock.AsyncMock()))
            await cog.store.initialize()
            ctx = FakeContext()
            role = SimpleNamespace(id=200, mention="@GT:NH Devs")
            await cog.githubtickets_role_remove(ctx, role)
            await cog.githubtickets_team_exclude(ctx, team="missing-team")
            await cog.githubtickets_team_include(ctx, team="missing-team")
            await cog.githubtickets_maxpings(ctx, count=-1)
            await cog.githubtickets_timing_direct(ctx, duration="later")

        self.assertEqual(
            [call.args[0] for call in ctx.send.await_args_list],
            [
                "Participant role is not configured",
                "Synced review team not found",
                "Synced review team not found",
                "Maximum automatic pings cannot be negative",
                "Invalid duration",
            ],
        )


if __name__ == "__main__":
    unittest.main()
