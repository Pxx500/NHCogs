import importlib.util
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
from unittest import mock

from tests.harness import moderator_context
from tests.test_gatecount import nhmisc


class GateProofBatchParserTests(unittest.TestCase):
    def test_batch_id_survives_rename_and_distinguishes_matching_names(self):
        solo = nhmisc.SOLO_GATER_DEFINITION
        other = replace(solo, key="achievement_123", role_id=None)
        renamed = replace(other, display_name="Renamed", display_order=42, role_id=432)
        self.assertEqual(other.public_id, renamed.public_id)
        batch = f"3 https://discord.com/channels/1/20/30 10\n{other.public_id} x2"
        for definition in (other, renamed):
            _, totals = nhmisc._parse_historical_batch(batch, 1, (solo, definition))
            self.assertEqual(totals, {10: {definition: 2}})
        with self.assertRaises(ValueError):
            nhmisc._parse_historical_batch(batch, 1, (solo, replace(other, grantable=False)))

    def test_historical_totals_are_per_member_and_independent_of_gate_numbers(self):
        solo = nhmisc.SOLO_GATER_DEFINITION
        grouped, totals = nhmisc._parse_historical_batch(
            "3 https://discord.com/channels/1/20/30 10 <@11>\n"
            "2 https://discord.com/channels/1/20/31 12\n"
            "#B8423556 x2 <@10> 11\n#b8423556 ×1 12",
            1, (solo,),
        )
        self.assertEqual(grouped[10], [nhmisc.StargateProof(3, 20, 30)])
        self.assertEqual(totals, {10: {solo: 2}, 11: {solo: 2}, 12: {solo: 1}})

    def test_rejects_bad_totals_before_review_and_keeps_proof_only_parser_strict(self):
        gate = "3 https://discord.com/channels/1/20/30 10\n"
        solo = nhmisc.SOLO_GATER_DEFINITION
        for line in ("#B8423556 x0 10", "#B8423556 x1000 10", "#B8423556 x-2 10",
                     "#B8423556 x2 nobody", "#B8423556 x1 12", "Solo Gater x2 10", "#B8423557 x2 10", "solo_gater x2 10",
                     "#B8423556 x1 10\n#B8423556 x2 <@10>"):
            with self.subTest(line=line), self.assertRaises(ValueError):
                nhmisc._parse_historical_batch(gate + line, 1, (solo,))
        with self.assertRaises(ValueError):
            nhmisc._parse_historical_batch("3 https://discord.com/channels/1/20/30 10 11\n#B8423556 x2", 1, (solo,))
        with self.assertRaises(ValueError):
            nhmisc._parse_historical_batch(gate + "#B8423556 x2 10", 1, (solo, solo))
        with self.assertRaises(ValueError):
            nhmisc._parse_gate_proof_batch(gate + "#B8423556 x2 10", expected_guild_id=1)

    def test_mentions_ids_and_flexible_spacing_expand_to_user_assignments(self):
        try:
            parsed = nhmisc._parse_gate_proof_batch(
                "1 https://discord.com/channels/10/20/30 "
                "<@111><@!222>     333<@444>",
                expected_guild_id=10,
            )
        except ValueError as error:
            self.fail(f"Valid multi-user batch was rejected: {error}")

        self.assertEqual(
            tuple(
                (
                    getattr(proof, "user_id", None),
                    proof.ordinal,
                    proof.source_channel_id,
                    proof.source_message_id,
                )
                for proof in parsed
            ),
            (
                (111, 1, 20, 30),
                (222, 1, 20, 30),
                (333, 1, 20, 30),
                (444, 1, 20, 30),
            ),
        )

    def test_same_gate_is_allowed_for_different_users(self):
        try:
            parsed = nhmisc._parse_gate_proof_batch(
                "\n".join(
                    (
                        "1 https://discord.com/channels/10/20/30 <@111>",
                        "1 https://discord.com/channels/10/21/31 222",
                    )
                ),
                expected_guild_id=10,
            )
        except ValueError as error:
            self.fail(f"Distinct user assignments were rejected: {error}")

        self.assertEqual(
            tuple((proof.user_id, proof.ordinal) for proof in parsed),
            ((111, 1), (222, 1)),
        )

    def test_duplicate_user_and_gate_rejects_the_whole_batch(self):
        for content in (
            "1 https://discord.com/channels/10/20/30 <@111><@111>",
            "\n".join(
                (
                    "1 https://discord.com/channels/10/20/30 111",
                    "1 https://discord.com/channels/10/21/31 <@!111>",
                )
            ),
        ):
            with self.subTest(content=content):
                with self.assertRaisesRegex(ValueError, "Gate 1.*111"):
                    nhmisc._parse_gate_proof_batch(
                        content,
                        expected_guild_id=10,
                    )

    def test_invalid_target_tokens_reject_the_whole_batch(self):
        for targets in ("@name", "<@&111>", "<@111>, <@222>"):
            with self.subTest(targets=targets):
                with self.assertRaisesRegex(ValueError, "line 1"):
                    nhmisc._parse_gate_proof_batch(
                        "1 https://discord.com/channels/10/20/30 " + targets,
                        expected_guild_id=10,
                    )

    def test_exact_number_space_link_format_parses_distinct_proofs(self):
        parsed = nhmisc._parse_gate_proof_batch(
            "\n".join(
                (
                    "1 https://discord.com/channels/10/20/30",
                    "2 https://discord.com/channels/10/21/31",
                )
            ),
            expected_guild_id=10,
        )

        self.assertEqual(
            tuple(
                (
                    proof.ordinal,
                    proof.source_channel_id,
                    proof.source_message_id,
                )
                for proof in parsed
            ),
            ((1, 20, 30), (2, 21, 31)),
        )

    def test_non_batch_syntax_uses_normal_review(self):
        for content in (
            "Here are the old proof links",
            "1: https://discord.com/channels/10/20/30",
            "1st: https://discord.com/channels/10/20/30",
        ):
            with self.subTest(content=content):
                self.assertIsNone(nhmisc._parse_gate_proof_batch(content, expected_guild_id=10))

    def test_invalid_batches_report_the_offending_input(self):
        first = "1 https://discord.com/channels/10/20/30"
        for content, error in (
            (first + "\n2  https://discord.com/channels/10/21/31", "line 2"),
            (first + "\n1 https://discord.com/channels/10/21/31", "Gate 1 appears more than once"),
            ("1 https://discord.com/channels/99/20/30", "current server"),
        ):
            with self.subTest(content=content), self.assertRaisesRegex(ValueError, error):
                nhmisc._parse_gate_proof_batch(content, expected_guild_id=10)


def _load_achievement_views():
    class FakeButton:
        def __init__(self, **kwargs):
            self.disabled = False
            for key, value in kwargs.items():
                setattr(self, key, value)

    class FakeSelect(FakeButton):
        def __init__(self, **kwargs):
            self.values = []
            super().__init__(**kwargs)

    class FakeView:
        def __init__(self, **_kwargs):
            self.children = []
            for parent in reversed(type(self).__mro__):
                for name, method in parent.__dict__.items():
                    component = getattr(method, "__component__", None)
                    if component is None:
                        continue
                    kind, kwargs = component
                    item = (FakeButton if kind == "button" else FakeSelect)(
                        **kwargs
                    )
                    bound = method.__get__(self, type(self))

                    async def callback(
                        interaction,
                        *,
                        _bound=bound,
                        _item=item,
                    ):
                        await _bound(interaction, _item)

                    item.callback = callback
                    setattr(self, name, item)
                    self.children.append(item)

        def add_item(self, item):
            self.children.append(item)

        def remove_item(self, item):
            self.children.remove(item)

        def stop(self):
            pass

    def component(kind, **kwargs):
        def decorator(function):
            function.__component__ = (kind, kwargs)
            return function

        return decorator

    class FakeEmbed:
        def __init__(self, *, title=None, description=None, color=None):
            self.title = title
            self.description = description
            self.color = color
            self.fields = []

        def add_field(self, *, name, value, inline=True):
            self.fields.append(SimpleNamespace(name=name, value=value, inline=inline))

    class FakeSelectOption(SimpleNamespace):
        pass

    discord = ModuleType("discord")
    discord.ui = SimpleNamespace(
        View=FakeView,
        Button=FakeButton,
        Select=FakeSelect,
        button=lambda **kwargs: component("button", **kwargs),
        select=lambda **kwargs: component("select", **kwargs),
    )
    discord.ButtonStyle = SimpleNamespace(
        danger="danger",
        green="green",
        primary="primary",
        secondary="secondary",
        success="success",
    )
    discord.Color = SimpleNamespace(
        blue=lambda: "blue",
        orange=lambda: "orange",
        red=lambda: "red",
    )
    discord.AllowedMentions = SimpleNamespace(none=lambda: "no-mentions")
    discord.SelectOption = FakeSelectOption
    discord.Embed = FakeEmbed
    discord.HTTPException = RuntimeError
    discord.Interaction = object
    discord.Member = object
    discord.Message = object
    discord.Role = object

    path = Path(__file__).resolve().parents[1] / "NHCogs" / "nhmisc" / "achievement_views.py"
    spec = importlib.util.spec_from_file_location("_gate_proof_views", path)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(sys.modules, {"discord": discord}):
        assert spec.loader is not None
        spec.loader.exec_module(module)
    return module, FakeSelect


class AchievementProfileViewTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_id_list_pages_and_returns_to_the_publishable_profile(self):
        views, _ = _load_achievement_views()
        solo = nhmisc.SOLO_GATER_DEFINITION
        definitions = tuple(
            replace(solo, key=f"achievement_{i}", display_name=f"Award {i}") for i in range(16)
        )
        profile = object()
        view = views.AchievementProfileView(
            profile, 99, "/achievements", (*definitions, replace(solo, grantable=False))
        )
        interaction = SimpleNamespace(response=SimpleNamespace(edit_message=mock.AsyncMock()))
        await view.achievement_ids.callback(interaction)
        first = interaction.response.edit_message.await_args.kwargs
        self.assertIn(f"`{definitions[0].public_id} x1` · Award 0", first["embed"].description)
        self.assertNotIn("achievement_", first["embed"].description)
        self.assertEqual(first["allowed_mentions"], "no-mentions")
        self.assertNotIn(view.send_publicly, view.children)
        self.assertTrue(view.previous_ids.disabled)
        await view.next_ids.callback(interaction)
        last = interaction.response.edit_message.await_args.kwargs["embed"]
        self.assertIn("Award 15", last.description)
        self.assertNotIn("Solo Gater", last.description)
        self.assertTrue(view.next_ids.disabled)
        await view.previous_ids.callback(interaction)
        await view.achievement_ids.callback(interaction)
        self.assertIs(interaction.response.edit_message.await_args.kwargs["embed"], profile)
        self.assertIn(view.send_publicly, view.children)
        self.assertNotIn(view.next_ids, view.children)

    async def test_publish_sends_compact_attribution_then_removes_ephemeral(self):
        views, _fake_select = _load_achievement_views()
        embed = object()
        view = views.AchievementProfileView(
            embed,
            requester_id=99,
            command_mention="</achievements:123>",
            definitions=(),
        )
        interaction = SimpleNamespace(
            client=SimpleNamespace(),
            channel=SimpleNamespace(id=20, send=mock.AsyncMock()),
            response=SimpleNamespace(edit_message=mock.AsyncMock()),
            delete_original_response=mock.AsyncMock(),
        )

        await view.send_publicly.callback(interaction)

        interaction.response.edit_message.assert_awaited_once_with(view=view)
        interaction.channel.send.assert_awaited_once_with(
            content="-# <@99> used </achievements:123>",
            embed=embed,
            allowed_mentions="no-mentions",
        )
        interaction.delete_original_response.assert_awaited_once_with()

    async def test_publish_failure_keeps_ephemeral_and_reenables_button(self):
        views, _fake_select = _load_achievement_views()
        view = views.AchievementProfileView(
            object(),
            requester_id=99,
            command_mention="</achievements:123>",
            definitions=(),
        )
        interaction = SimpleNamespace(
            client=SimpleNamespace(),
            channel=SimpleNamespace(
                id=20, send=mock.AsyncMock(side_effect=RuntimeError("forbidden"))
            ),
            response=SimpleNamespace(edit_message=mock.AsyncMock()),
            edit_original_response=mock.AsyncMock(),
            delete_original_response=mock.AsyncMock(),
        )

        await view.send_publicly.callback(interaction)

        interaction.edit_original_response.assert_awaited_once_with(
            content="I couldn't send this profile in the current channel",
            view=view,
        )
        interaction.delete_original_response.assert_not_awaited()
        self.assertFalse(view.publishing)
        self.assertFalse(view.send_publicly.disabled)


class GateProofCandidateTests(unittest.TestCase):
    def test_author_and_mentions_keep_individual_missing_gate_ordinals(self):
        members = {
            10: SimpleNamespace(id=10, display_name="Author", bot=False),
            11: SimpleNamespace(id=11, display_name="Second", bot=False),
            12: SimpleNamespace(id=12, display_name="Bot", bot=True),
        }
        source_message = SimpleNamespace(
            webhook_id=None,
            author=members[10],
            raw_mentions=(11, 10, 12, 11),
            guild=SimpleNamespace(get_member=members.get),
        )

        candidates = nhmisc._build_gate_proof_candidates(
            source_message,
            {10: (2, 5), 11: (1,), 12: (3,)},
        )

        self.assertEqual(
            tuple(
                (candidate.member.id, candidate.missing_ordinals)
                for candidate in candidates
            ),
            ((10, (2, 5)), (11, (1,))),
        )


class GateProofViewTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_batch_fallback_is_limited_to_its_opener(self):
        views, _fake_select = _load_achievement_views()
        cog = SimpleNamespace(_open_normal_gate_proof_fallback=mock.AsyncMock())
        source_message = SimpleNamespace()
        view = views.GateProofBatchFallbackView(
            cog,
            source_message,
            opener_id=99,
            error_message="Invalid Gate proof batch line 1",
        )
        rejected = SimpleNamespace(
            user=SimpleNamespace(id=100),
            response=SimpleNamespace(send_message=mock.AsyncMock()),
        )

        self.assertFalse(await view.interaction_check(rejected))
        rejected.response.send_message.assert_awaited_once_with(
            "Only the moderator who opened this review can control it",
            ephemeral=True,
        )

        accepted = SimpleNamespace(
            user=SimpleNamespace(id=99),
            response=SimpleNamespace(),
        )
        await view.use_normal.callback(accepted)

        cog._open_normal_gate_proof_fallback.assert_awaited_once_with(
            accepted,
            view,
        )

    def test_four_users_per_page_preserves_individual_default_and_selection(self):
        views, fake_select = _load_achievement_views()
        candidates = tuple(
            SimpleNamespace(
                member=SimpleNamespace(id=user_id, display_name=f"Player {user_id}"),
                missing_ordinals=(() if user_id == 11 else (1, 2)),
            )
            for user_id in range(10, 16)
        )
        view = views.GateProofView(
            SimpleNamespace(),
            SimpleNamespace(jump_url="https://discord.example/message"),
            99,
            candidates,
        )

        first_page_selects = [
            child for child in view.children if isinstance(child, fake_select)
        ]
        self.assertEqual(view.page_count, 2)
        self.assertEqual(len(first_page_selects), 4)
        self.assertTrue(first_page_selects[0].options[0].default)
        self.assertIn("Don't add proof", first_page_selects[0].options[0].label)
        self.assertTrue(first_page_selects[1].disabled)
        self.assertTrue(view.review.disabled)

        view.assignments[10] = 2
        view._configure_controls()
        view.page_index = 1
        view._configure_page()

        second_page_selects = [
            child for child in view.children if isinstance(child, fake_select)
        ]
        self.assertEqual(len(second_page_selects), 2)
        self.assertEqual(view.assignments[10], 2)
        self.assertFalse(view.review.disabled)

        view.reviewing = True
        view._configure_page()

        self.assertFalse(
            any(isinstance(child, fake_select) for child in view.children)
        )
        self.assertEqual(view.previous.label, "Back")
        self.assertEqual(view.review.label, "Attach proofs")

    async def test_selected_gate_remains_the_rendered_dropdown_default(self):
        views, fake_select = _load_achievement_views()
        candidate = SimpleNamespace(
            member=SimpleNamespace(id=10, display_name="Player"),
            missing_ordinals=(1, 2),
        )
        view = views.GateProofView(
            SimpleNamespace(),
            SimpleNamespace(jump_url="https://discord.example/message"),
            99,
            (candidate,),
        )
        select = next(
            child for child in view.children if isinstance(child, fake_select)
        )
        select.values = ["2"]
        interaction = SimpleNamespace(
            response=SimpleNamespace(edit_message=mock.AsyncMock())
        )

        await select.callback(interaction)

        refreshed = next(
            child for child in view.children if isinstance(child, fake_select)
        )
        defaults = {
            option.value: option.default for option in refreshed.options
        }
        self.assertEqual(view.assignments[10], 2)
        self.assertEqual(defaults, {"none": False, "1": False, "2": True})

    def test_batch_review_clearly_explains_that_gate_progress_will_not_change(self):
        views, _fake_select = _load_achievement_views()
        view = views.GateProofBatchView(
            SimpleNamespace(),
            SimpleNamespace(
                jump_url="https://discord.example/request",
                guild=SimpleNamespace(id=1),
            ),
            99,
            {10: SimpleNamespace(id=10), 11: SimpleNamespace(id=11)},
            (
                SimpleNamespace(
                    user_id=10,
                    ordinal=1,
                    jump_url="https://discord.example/proof-one",
                ),
                SimpleNamespace(
                    user_id=10,
                    ordinal=2,
                    jump_url="https://discord.example/proof-two",
                ),
                SimpleNamespace(
                    user_id=11,
                    ordinal=1,
                    jump_url="https://discord.example/proof-one",
                ),
            ),
            existing_proofs={},
        )

        embed = view.render_embed()
        self.assertEqual(embed.title, "Batch Gate proof import detected")
        self.assertIn(
            "does not add or increment any Gate",
            embed.description,
        )
        self.assertIn("<@10>", embed.description)
        self.assertIn("<@11> Gate 1: [Open proof]", embed.description)
        self.assertIn("Gate 1: [Open proof]", embed.description)
        self.assertIn("Gate 2: [Open proof]", embed.description)

    def test_batch_review_offers_replace_or_missing_only_for_existing_proofs(self):
        views, _fake_select = _load_achievement_views()
        old_proof = nhmisc.StargateProof(1, 20, 30)
        view = views.GateProofBatchView(
            SimpleNamespace(),
            SimpleNamespace(
                jump_url="https://discord.example/request",
                guild=SimpleNamespace(id=1),
            ),
            99,
            {10: SimpleNamespace(id=10)},
            (
                SimpleNamespace(
                    user_id=10,
                    ordinal=1,
                    jump_url="https://discord.example/new-proof",
                ),
                SimpleNamespace(
                    user_id=10,
                    ordinal=2,
                    jump_url="https://discord.example/missing-proof",
                ),
            ),
            existing_proofs={(10, 1): old_proof},
        )

        embed = view.render_embed()
        labels = {child.label for child in view.children}
        self.assertIn("Proofs to replace:", embed.description)
        self.assertIn("Proofs to attach:", embed.description)
        self.assertEqual(
            labels,
            {"Replace and add all", "Add missing only", "Cancel"},
        )

    async def test_batch_replacement_buttons_select_the_requested_write_mode(self):
        views, _fake_select = _load_achievement_views()
        content = (
            "1 https://discord.com/channels/1/20/30 <@10>\n"
            "2 https://discord.com/channels/1/20/31 <@10>"
        )
        entries = nhmisc._parse_gate_proof_batch(content, expected_guild_id=1)
        member = SimpleNamespace(id=10, bot=False)
        guild = SimpleNamespace(id=1, get_member=lambda user_id: member if user_id == 10 else None)
        source = SimpleNamespace(
            id=40,
            content=content,
            jump_url="https://discord.com/channels/1/20/40",
            guild=guild,
            channel=SimpleNamespace(id=20),
            author=member,
            webhook_id=None,
        )
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=99),
            response=SimpleNamespace(defer=mock.AsyncMock()),
            edit_original_response=mock.AsyncMock(),
            delete_original_response=mock.AsyncMock(),
        )

        async def press(button_name):
            with TemporaryDirectory() as directory:
                store = nhmisc.AchievementStore(Path(directory) / "achievements.sqlite")
                await store.initialize()
                await store.bootstrap_guild(
                    1, gate_tiers={}, boolean_definitions=(), boolean_users={}
                )
                await store.import_gate_progress(1, 10, 2)
                await store.attach_stargate_proofs(
                    1, {10: 1}, source_channel_id=8, source_message_id=9
                )
                existing = (await store.get_profile(1, 10)).stargate_proofs[0]
                cog = object.__new__(nhmisc.NHMisc)
                cog.bot = SimpleNamespace()
                cog._achievement_store = store
                cog._fetch_gate_increment_source = mock.AsyncMock(return_value=source)
                cog._require_private_moderation_log_channel = mock.AsyncMock()
                cog._send_moderation_log = mock.AsyncMock(return_value=True)
                view = views.GateProofBatchView(
                    cog,
                    source,
                    99,
                    {10: member},
                    entries,
                    existing_proofs={(10, 1): existing},
                )
                await getattr(view, button_name).callback(interaction)
                profile = await store.get_profile(1, 10)
                proofs = {
                    proof.ordinal: proof.source_message_id
                    for proof in profile.stargate_proofs
                }
                return proofs, cog._send_moderation_log.await_args.args[1]

        added_proofs, added_log = await press("add_missing")
        replaced_proofs, replaced_log = await press("attach")

        self.assertEqual(added_proofs, {1: 9, 2: 31})
        self.assertIn("Gate 2", added_log)
        self.assertNotIn("Gate 1", added_log)
        self.assertEqual(replaced_proofs, {1: 30, 2: 31})
        self.assertIn("Gate 1", replaced_log)
        self.assertIn("Gate 2", replaced_log)


class GateProofEntryPointTests(unittest.IsolatedAsyncioTestCase):
    async def test_achievements_menu_opens_each_review_for_the_selected_message(self):
        views, _ = _load_achievement_views()
        cog = object.__new__(nhmisc.NHMisc)
        cog.bot = SimpleNamespace(tree=mock.Mock())
        constructors = SimpleNamespace(ContextMenu=SimpleNamespace, Command=SimpleNamespace)
        with mock.patch.object(nhmisc.discord, "app_commands", constructors, create=True), mock.patch.object(
            nhmisc.discord, "Permissions", SimpleNamespace, create=True
        ):
            cog._init_gate_commands()
            cog._register_achievement_commands()
        registered = {call.args[0].name: call.args[0] for call in cog.bot.tree.add_command.call_args_list}
        self.assertEqual(set(registered), {"Achievements", "gaterevoke", "Revoke Gate", "achievements", "View achievements"})
        command = registered["Achievements"]
        self.assertTrue(command.default_permissions.manage_messages)
        self.assertTrue(command.guild_only)
        message = SimpleNamespace(id=100, author=SimpleNamespace(id=101), jump_url="https://discord.com/channels/1/2/100")
        opener = SimpleNamespace(
            guild=object(), user=SimpleNamespace(id=99), permissions=SimpleNamespace(manage_messages=True),
            response=SimpleNamespace(send_message=mock.AsyncMock()),
        )
        with mock.patch.dict(sys.modules, {"_gatecount_root.nhmisc.achievement_views": views}):
            await command.callback(opener, message)
        self.assertIn(message.jump_url, opener.response.send_message.await_args.args[0])
        self.assertEqual(opener.response.send_message.await_args.kwargs["allowed_mentions"], "no-mentions")
        self.assertIn("<@101>", opener.response.send_message.await_args.args[0])
        response = opener.response.send_message.await_args.kwargs
        self.assertTrue(response["ephemeral"])
        view = response["view"]
        click = SimpleNamespace(user=opener.user, permissions=opener.permissions, response=opener.response)
        self.assertTrue(await view.interaction_check(click))
        buttons = {button.label: button for button in view.children}
        actions = {
            "Increment Gate roles": "_gate_increment_context_action",
            "Grant achievements": "_grant_achievements_context_action",
            "Add Gate Proof": "_add_gate_proof_context_action",
            "Restore historical Gates": "_restore_historical_gates_action",
        }
        self.assertEqual(list(buttons), list(actions))
        self.assertEqual([button.style for button in view.children], ["primary", "secondary", "secondary", "secondary"])
        for label, handler in actions.items():
            with mock.patch.object(cog, handler, new_callable=mock.AsyncMock) as review:
                await buttons[label].callback(click)
                review.assert_awaited_once_with(click, message)
        click.user = SimpleNamespace(id=1000)
        self.assertFalse(await view.interaction_check(click))
        click.user = opener.user
        click.permissions = SimpleNamespace(manage_messages=False)
        self.assertFalse(await view.interaction_check(click))

    async def test_historical_batch_restores_roles_and_proofs_only_after_confirmation(self):
        views, _ = _load_achievement_views()
        member = SimpleNamespace(id=10, bot=False, roles=[], add_roles=mock.AsyncMock())
        roles = {role_id: SimpleNamespace(id=role_id, position=1, managed=False)
                 for role_id in nhmisc.GATE_TIER_ROLE_IDS}
        guild = SimpleNamespace(
            id=1, me=SimpleNamespace(guild_permissions=SimpleNamespace(manage_roles=True),
                                     top_role=SimpleNamespace(position=2)),
            get_role=roles.get, get_member=lambda uid: member if uid == 10 else None,
            fetch_member=mock.AsyncMock(side_effect=lambda uid: member if uid == 10 else self._missing_member()),
            default_role=SimpleNamespace(id=1),
        )
        message = SimpleNamespace(
            id=100, channel=SimpleNamespace(id=20), guild=guild, jump_url="batch-url",
            content="2 https://discord.com/channels/1/30/40 10 11",
        )
        interaction = SimpleNamespace(guild=guild, user=SimpleNamespace(id=99),
                                     permissions=SimpleNamespace(manage_messages=True),
                                     response=SimpleNamespace(defer=mock.AsyncMock()),
                                     edit_original_response=mock.AsyncMock())
        cog = object.__new__(nhmisc.NHMisc)
        cog.bot = SimpleNamespace()
        cog._gate_revoke_locks = {}
        cog._require_private_moderation_log_channel = mock.AsyncMock()
        cog._fetch_gate_increment_source = mock.AsyncMock(return_value=message)
        cog._send_moderation_log = mock.AsyncMock(return_value=True)
        with TemporaryDirectory() as directory, mock.patch.dict(
            sys.modules, {"_gatecount_root.nhmisc.achievement_views": views}
        ):
            store = cog._achievement_store = nhmisc.AchievementStore(Path(directory) / "gates.sqlite")
            await store.initialize()
            await store.bootstrap_guild(1, gate_tiers={}, boolean_definitions=(), boolean_users={})
            await cog._restore_historical_gates_action(interaction, message)
            preview = interaction.edit_original_response.await_args.kwargs
            self.assertIn("11: skipped", preview["content"])
            self.assertEqual((await store.get_profile(1, 10)).stargate_count, 0)
            member.add_roles.side_effect = nhmisc.discord.Forbidden("role temporarily unavailable")
            await preview["view"].confirm.callback(interaction)
            self.assertIn("history saved; reopen to retry role", interaction.edit_original_response.await_args.kwargs["content"])
            member.add_roles.side_effect = None
            await cog._restore_historical_gates_action(interaction, message)
            await interaction.edit_original_response.await_args.kwargs["view"].confirm.callback(interaction)
            self.assertEqual((await store.get_profile(1, 10)).stargate_count, 2)
            self.assertEqual((await store.get_profile(1, 10)).stargate_proofs, (nhmisc.StargateProof(2, 30, 40),))
            self.assertEqual(member.add_roles.await_args.args, (roles[nhmisc.GATE_TIER_ROLE_IDS[1]],))
            self.assertIn("10: Gate 2 confirmed", interaction.edit_original_response.await_args.kwargs["content"])

            quest = await store.create_boolean_definition(1, "Quest Master")
            await store.bind_role(1, quest.key, role_id=77, user_ids=())
            roles[77] = SimpleNamespace(id=77, position=1, managed=False)
            member.roles = [roles[nhmisc.GATE_TIER_ROLE_IDS[1]]]
            message.content = f"3 https://discord.com/channels/1/30/50 10\n{quest.public_id} x2"
            cog._authorized_gate_role_edits = {}
            member.remove_roles = mock.AsyncMock()
            await cog._restore_historical_gates_action(interaction, message)
            preview = interaction.edit_original_response.await_args.kwargs
            self.assertIn(f"10: Quest Master (`{quest.public_id}`) 0 → 2", preview["content"])
            self.assertEqual((await store.get_profile(1, 10)).award_counts, {})
            member.add_roles.side_effect = [None, nhmisc.discord.Forbidden("missing role")]
            await preview["view"].confirm.callback(interaction)
            self.assertIn("history saved", interaction.edit_original_response.await_args.kwargs["content"])
            self.assertIn(f"Quest Master (`{quest.public_id}`) 0 → 2", cog._send_moderation_log.await_args.args[1])
            self.assertEqual((await store.get_profile(1, 10)).award_counts, {quest.key: 2})

            member.add_roles.reset_mock(side_effect=True)
            member.roles = [roles[nhmisc.GATE_TIER_ROLE_IDS[2]]]
            await cog._restore_historical_gates_action(interaction, message)
            preview = interaction.edit_original_response.await_args.kwargs
            self.assertIn(f"Quest Master (`{quest.public_id}`) 2 → 2", preview["content"])
            await preview["view"].confirm.callback(interaction)
            self.assertEqual(member.add_roles.await_count, 1)
            self.assertEqual(member.add_roles.await_args.args, (roles[77],))
            profile = await store.get_profile(1, 10)
            self.assertEqual(profile.stargate_count, 3)
            self.assertEqual(profile.award_counts, {quest.key: 2})

    @staticmethod
    def _missing_member():
        raise nhmisc.discord.NotFound("Member left")

    async def test_text_command_checks_private_channel_before_proof_work(self):
        cog = object.__new__(nhmisc.NHMisc)
        cog._require_private_achievement_channel = mock.Mock(
            side_effect=RuntimeError("public channel")
        )
        cog._achievement_store = SimpleNamespace(
            is_bootstrapped=mock.AsyncMock()
        )
        cog._resolve_gate_proof_message_link = mock.AsyncMock()
        guild = SimpleNamespace(id=1)
        ctx = SimpleNamespace(bot=SimpleNamespace(), guild=guild, channel=SimpleNamespace(), send=mock.AsyncMock())

        with self.assertRaisesRegex(RuntimeError, "public channel"):
            await nhmisc.NHMisc.achievement_proof(
                cog,
                ctx,
                "https://discord.com/channels/1/20/30",
            )

        cog._achievement_store.is_bootstrapped.assert_not_awaited()
        cog._resolve_gate_proof_message_link.assert_not_awaited()

    async def test_text_command_resolves_an_uncached_archived_thread(self):
        source_message = SimpleNamespace()
        thread = SimpleNamespace(fetch_message=mock.AsyncMock(return_value=source_message))
        guild = SimpleNamespace(
            id=1,
            get_channel_or_thread=mock.Mock(return_value=None),
            fetch_channel=mock.AsyncMock(return_value=thread),
        )
        cog = object.__new__(nhmisc.NHMisc)
        ctx = SimpleNamespace(bot=SimpleNamespace(), guild=guild)

        resolved = await cog._resolve_gate_proof_message_link(
            ctx,
            "https://discord.com/channels/1/20/30",
        )

        self.assertIs(resolved, source_message)
        guild.fetch_channel.assert_awaited_once_with(20)
        thread.fetch_message.assert_awaited_once_with(30)

    async def test_text_command_rejects_a_message_from_another_guild(self):
        guild = SimpleNamespace(
            id=1,
            get_channel_or_thread=mock.Mock(),
            fetch_channel=mock.AsyncMock(),
        )
        cog = object.__new__(nhmisc.NHMisc)
        ctx = SimpleNamespace(bot=SimpleNamespace(), guild=guild)

        with self.assertRaisesRegex(
            nhmisc.commands.UserFeedbackCheckFailure,
            "current server",
        ):
            await cog._resolve_gate_proof_message_link(
                ctx,
                "https://discord.com/channels/2/20/30",
            )

        guild.get_channel_or_thread.assert_not_called()
        guild.fetch_channel.assert_not_awaited()

    async def test_proof_command_selects_batch_or_normal_review(self):
        guild = SimpleNamespace(id=1)
        source = SimpleNamespace(guild=guild)
        for mode in ("batch", "normal"):
            with self.subTest(mode=mode):
                ctx = moderator_context(guild=guild, author=SimpleNamespace(id=99), send=mock.AsyncMock())
                view = SimpleNamespace(render_embed=mock.Mock(return_value=mode), message=None)
                cog = object.__new__(nhmisc.NHMisc)
                cog._require_private_achievement_channel = mock.Mock()
                cog._achievement_store = SimpleNamespace(is_bootstrapped=mock.AsyncMock(return_value=True))
                cog._resolve_gate_proof_message_link = mock.AsyncMock(return_value=source)
                cog._build_gate_proof_batch_view = mock.AsyncMock(return_value=view if mode == "batch" else None)
                cog._build_normal_gate_proof_view = mock.AsyncMock(return_value=view)

                await nhmisc.NHMisc.achievement_proof(cog, ctx, "https://discord.com/channels/1/20/30")

                cog._build_gate_proof_batch_view.assert_awaited_once_with(guild, source, 99)
                if mode == "batch":
                    cog._build_normal_gate_proof_view.assert_not_awaited()
                else:
                    cog._build_normal_gate_proof_view.assert_awaited_once_with(guild, source, 99)
                ctx.send.assert_awaited_once_with(embed=mode, view=view, allowed_mentions="no-mentions")
                self.assertIs(view.message, ctx.send.return_value)

    async def test_text_command_offers_fallback_for_an_invalid_batch(self):
        guild = SimpleNamespace(id=1)
        source_message = SimpleNamespace(guild=guild)
        sent_message = SimpleNamespace()
        ctx = moderator_context(
            guild=guild,
            author=SimpleNamespace(id=99),
            send=mock.AsyncMock(return_value=sent_message),
        )
        cog = object.__new__(nhmisc.NHMisc)
        cog._require_private_achievement_channel = mock.Mock()
        cog._achievement_store = SimpleNamespace(
            is_bootstrapped=mock.AsyncMock(return_value=True)
        )
        cog._resolve_gate_proof_message_link = mock.AsyncMock(
            return_value=source_message
        )
        cog._build_gate_proof_batch_view = mock.AsyncMock(
            side_effect=ValueError("Invalid Gate proof batch line 2")
        )

        class FakeFallbackView:
            def __init__(self, cog, source_message, opener_id, error_message):
                self.error_message = error_message
                self.message = None

        package = ModuleType("_gatecount_root.nhmisc")
        package.__path__ = []
        views = ModuleType("_gatecount_root.nhmisc.achievement_views")
        views.GateProofBatchFallbackView = FakeFallbackView
        with mock.patch.dict(
            sys.modules,
            {
                "_gatecount_root.nhmisc": package,
                "_gatecount_root.nhmisc.achievement_views": views,
            },
        ):
            await nhmisc.NHMisc.achievement_proof(
                cog,
                ctx,
                "https://discord.com/channels/1/20/30",
            )

        kwargs = ctx.send.await_args.kwargs
        self.assertEqual(
            kwargs["content"],
            "Gate proof batch failed\nInvalid Gate proof batch line 2",
        )
        self.assertIsInstance(kwargs["view"], FakeFallbackView)
        self.assertIs(kwargs["view"].message, sent_message)

    async def test_batch_targets_resolve_cached_and_uncached_current_members(self):
        cached = SimpleNamespace(id=11, bot=False)
        fetched = SimpleNamespace(id=12, bot=False)
        guild = SimpleNamespace(
            get_member=lambda user_id: cached if user_id == 11 else None,
            fetch_member=mock.AsyncMock(return_value=fetched),
        )
        source_message = SimpleNamespace(
            author=SimpleNamespace(id=10),
            webhook_id=None,
        )
        entries = (
            nhmisc.GateProofBatchEntry(11, 1, 1, 20, 30),
            nhmisc.GateProofBatchEntry(12, 1, 1, 20, 30),
        )
        cog = object.__new__(nhmisc.NHMisc)
        cog.bot = SimpleNamespace()

        normalized, members = await cog._resolve_gate_proof_batch_members(
            guild,
            source_message,
            entries,
        )

        self.assertEqual(normalized, entries)
        self.assertEqual(tuple(members), (11, 12))
        guild.fetch_member.assert_awaited_once_with(12)

    async def test_batch_member_http_failure_remains_operational(self):
        guild = SimpleNamespace(
            get_member=lambda _user_id: None,
            fetch_member=mock.AsyncMock(
                side_effect=nhmisc.discord.HTTPException("Discord unavailable")
            ),
        )
        source_message = SimpleNamespace(
            author=SimpleNamespace(id=10),
            webhook_id=None,
        )
        entries = (nhmisc.GateProofBatchEntry(12, 1, 1, 20, 30),)
        cog = object.__new__(nhmisc.NHMisc)
        cog.bot = SimpleNamespace()

        with self.assertRaises(nhmisc.discord.HTTPException):
            await cog._resolve_gate_proof_batch_members(
                guild,
                source_message,
                entries,
            )

    async def test_text_command_bootstrap_error_uses_the_active_prefix(self):
        guild = SimpleNamespace(id=1)
        cog = object.__new__(nhmisc.NHMisc)
        cog._require_private_achievement_channel = mock.Mock()
        cog._achievement_store = SimpleNamespace(
            is_bootstrapped=mock.AsyncMock(return_value=False)
        )
        cog._resolve_gate_proof_message_link = mock.AsyncMock()
        ctx = moderator_context(
            guild=guild,
            clean_prefix="?",
            send=mock.AsyncMock(),
        )

        with self.assertRaisesRegex(
            nhmisc.commands.UserFeedbackCheckFailure,
            r"\?rolesync discord",
        ):
            await nhmisc.NHMisc.achievement_proof(
                cog,
                ctx,
                "https://discord.com/channels/1/20/30",
            )

        cog._resolve_gate_proof_message_link.assert_not_awaited()

    async def test_fallback_opens_the_shared_normal_review(self):
        guild = SimpleNamespace(id=1)
        source_message = SimpleNamespace()
        fallback_view = SimpleNamespace(
            source_message=source_message,
            opener_id=99,
            stop=mock.Mock(),
        )
        normal_view = SimpleNamespace(
            render_embed=mock.Mock(return_value="normal"),
            message=None,
        )
        interaction = SimpleNamespace(
            guild=guild,
            message=SimpleNamespace(),
            response=SimpleNamespace(defer=mock.AsyncMock()),
            edit_original_response=mock.AsyncMock(),
        )
        cog = object.__new__(nhmisc.NHMisc)
        cog._build_normal_gate_proof_view = mock.AsyncMock(
            return_value=normal_view
        )

        await cog._open_normal_gate_proof_fallback(interaction, fallback_view)

        interaction.response.defer.assert_awaited_once_with()
        cog._build_normal_gate_proof_view.assert_awaited_once_with(
            guild,
            source_message,
            99,
        )
        fallback_view.stop.assert_called_once_with()
        interaction.edit_original_response.assert_awaited_once_with(
            content=None,
            embed="normal",
            view=normal_view,
            allowed_mentions="no-mentions",
        )
        self.assertIs(normal_view.message, interaction.message)

    async def test_action_requires_manage_messages_at_runtime(self):
        interaction = SimpleNamespace(
            guild=SimpleNamespace(id=1),
            user=SimpleNamespace(id=99),
            permissions=SimpleNamespace(manage_messages=False),
            response=SimpleNamespace(
                send_message=mock.AsyncMock(),
                defer=mock.AsyncMock(),
            ),
        )
        cog = object.__new__(nhmisc.NHMisc)

        await cog._add_gate_proof_context_action(
            interaction,
            SimpleNamespace(),
        )

        interaction.response.send_message.assert_awaited_once_with(
            "You need Manage Messages permission",
            ephemeral=True,
        )
        interaction.response.defer.assert_not_awaited()

    async def test_action_opens_private_review_for_every_message_candidate(self):
        members = {
            user_id: SimpleNamespace(
                id=user_id,
                display_name=f"Player {user_id}",
                bot=False,
            )
            for user_id in range(10, 17)
        }
        guild = SimpleNamespace(id=1, get_member=members.get)
        source_message = SimpleNamespace(
            id=30,
            channel=SimpleNamespace(id=20),
            guild=guild,
            content="Ordinary proof message",
            webhook_id=None,
            author=members[10],
            raw_mentions=tuple(range(11, 17)),
        )
        response_message = SimpleNamespace()
        interaction = SimpleNamespace(
            guild=guild,
            user=SimpleNamespace(id=99),
            permissions=SimpleNamespace(manage_messages=True),
            response=SimpleNamespace(
                send_message=mock.AsyncMock(),
                defer=mock.AsyncMock(),
            ),
            edit_original_response=mock.AsyncMock(return_value=response_message),
        )
        store = SimpleNamespace(
            is_bootstrapped=mock.AsyncMock(return_value=True),
            missing_stargate_proofs=mock.AsyncMock(
                return_value={
                    user_id: (1, user_id - 8) for user_id in members
                }
            ),
        )
        cog = object.__new__(nhmisc.NHMisc)
        cog._achievement_store = store
        cog._log_achievement_interaction_start = mock.Mock()

        class FakeGateProofView:
            def __init__(self, cog, source_message, opener_id, candidates):
                self.cog = cog
                self.source_message = source_message
                self.opener_id = opener_id
                self.candidates = candidates
                self.message = None

            def render_embed(self):
                return "gate-proof-review"

        package = ModuleType("_gatecount_root.nhmisc")
        package.__path__ = []
        views = ModuleType("_gatecount_root.nhmisc.achievement_views")
        views.GateProofView = FakeGateProofView
        with mock.patch.dict(
            sys.modules,
            {
                "_gatecount_root.nhmisc": package,
                "_gatecount_root.nhmisc.achievement_views": views,
            },
        ):
            await cog._add_gate_proof_context_action(
                interaction,
                source_message,
            )

        interaction.response.defer.assert_awaited_once_with(
            ephemeral=True,
            thinking=False,
        )
        store.missing_stargate_proofs.assert_awaited_once_with(
            1,
            tuple(range(10, 17)),
        )
        kwargs = interaction.edit_original_response.await_args.kwargs
        self.assertEqual(len(kwargs["view"].candidates), 7)
        self.assertEqual(kwargs["embed"], "gate-proof-review")
        self.assertEqual(kwargs["allowed_mentions"], "no-mentions")
        self.assertIsNone(kwargs["content"])
        self.assertIs(kwargs["view"].message, response_message)

    async def test_action_detects_batch_for_author_and_includes_existing_proofs(self):
        author = SimpleNamespace(id=10, display_name="Author", bot=False)
        mentioned = SimpleNamespace(id=11, display_name="Mentioned", bot=False)
        members = {10: author, 11: mentioned}
        guild = SimpleNamespace(id=1, get_member=members.get)
        source_message = SimpleNamespace(
            id=30,
            channel=SimpleNamespace(id=20),
            guild=guild,
            content="\n".join(
                (
                    "1 https://discord.com/channels/1/50/60",
                    "2 https://discord.com/channels/1/51/61",
                )
            ),
            webhook_id=None,
            author=author,
            raw_mentions=(11,),
        )
        response_message = SimpleNamespace()
        interaction = SimpleNamespace(
            guild=guild,
            user=SimpleNamespace(id=99),
            permissions=SimpleNamespace(manage_messages=True),
            response=SimpleNamespace(
                send_message=mock.AsyncMock(),
                defer=mock.AsyncMock(),
            ),
            edit_original_response=mock.AsyncMock(return_value=response_message),
        )
        old_proof = nhmisc.StargateProof(1, 70, 80)
        profile = SimpleNamespace(stargate_count=2, stargate_proofs=(old_proof,))
        store = SimpleNamespace(
            is_bootstrapped=mock.AsyncMock(return_value=True),
            get_profile=mock.AsyncMock(return_value=profile),
            missing_stargate_proofs=mock.AsyncMock(),
        )
        cog = object.__new__(nhmisc.NHMisc)
        cog._achievement_store = store
        cog._log_achievement_interaction_start = mock.Mock()

        class FakeGateProofBatchView:
            def __init__(
                self,
                cog,
                source_message,
                opener_id,
                members,
                entries,
                *,
                existing_proofs,
            ):
                self.cog = cog
                self.source_message = source_message
                self.opener_id = opener_id
                self.members = members
                self.entries = entries
                self.existing_proofs = existing_proofs
                self.message = None

            def render_embed(self):
                return "gate-proof-batch-review"

        package = ModuleType("_gatecount_root.nhmisc")
        package.__path__ = []
        views = ModuleType("_gatecount_root.nhmisc.achievement_views")
        views.GateProofBatchView = FakeGateProofBatchView
        with mock.patch.dict(
            sys.modules,
            {
                "_gatecount_root.nhmisc": package,
                "_gatecount_root.nhmisc.achievement_views": views,
            },
        ):
            await cog._add_gate_proof_context_action(
                interaction,
                source_message,
            )

        store.get_profile.assert_awaited_once_with(1, 10)
        store.missing_stargate_proofs.assert_not_awaited()
        kwargs = interaction.edit_original_response.await_args.kwargs
        self.assertEqual(kwargs["embed"], "gate-proof-batch-review")
        self.assertEqual(tuple(kwargs["view"].members), (10,))
        self.assertEqual(
            tuple(entry.ordinal for entry in kwargs["view"].entries),
            (1, 2),
        )
        self.assertEqual(kwargs["view"].existing_proofs, {(10, 1): old_proof})
        self.assertIsNone(kwargs["content"])
        self.assertIs(kwargs["view"].message, response_message)

    async def test_failed_batch_offers_normal_gate_proof_without_writing(self):
        author = SimpleNamespace(id=10, display_name="Author", bot=False)
        guild = SimpleNamespace(id=1, get_member=lambda user_id: author)
        source_message = SimpleNamespace(
            guild=guild,
            content="2 https://discord.com/channels/1/50/60",
            webhook_id=None,
            author=author,
            raw_mentions=(),
        )
        interaction = SimpleNamespace(
            guild=guild,
            user=SimpleNamespace(id=99),
            permissions=SimpleNamespace(manage_messages=True),
            response=SimpleNamespace(
                send_message=mock.AsyncMock(),
                defer=mock.AsyncMock(),
            ),
            edit_original_response=mock.AsyncMock(),
            original_response=mock.AsyncMock(return_value=SimpleNamespace()),
        )
        cog = object.__new__(nhmisc.NHMisc)
        cog._achievement_store = SimpleNamespace(
            is_bootstrapped=mock.AsyncMock(return_value=True),
            get_profile=mock.AsyncMock(
                return_value=SimpleNamespace(
                    stargate_count=1,
                    stargate_proofs=(),
                )
            ),
        )
        cog._log_achievement_interaction_start = mock.Mock()

        class FakeFallbackView:
            def __init__(self, cog, source_message, opener_id, error_message):
                self.cog = cog
                self.source_message = source_message
                self.opener_id = opener_id
                self.error_message = error_message
                self.message = None

        package = ModuleType("_gatecount_root.nhmisc")
        package.__path__ = []
        views = ModuleType("_gatecount_root.nhmisc.achievement_views")
        views.GateProofBatchFallbackView = FakeFallbackView

        with mock.patch.dict(
            sys.modules,
            {
                "_gatecount_root.nhmisc": package,
                "_gatecount_root.nhmisc.achievement_views": views,
            },
        ):
            await cog._add_gate_proof_context_action(interaction, source_message)

        kwargs = interaction.edit_original_response.await_args.kwargs
        self.assertEqual(
            kwargs["content"],
            "Gate proof batch failed\nGate 2 does not exist for <@10>",
        )
        self.assertIsInstance(kwargs["view"], FakeFallbackView)
        self.assertEqual(kwargs["view"].opener_id, 99)
        self.assertEqual(kwargs["view"].source_message, source_message)

    async def test_invalid_later_batch_line_offers_fallback_atomically(self):
        author = SimpleNamespace(id=10, display_name="Author", bot=False)
        guild = SimpleNamespace(id=1, get_member=lambda _user_id: author)
        source_message = SimpleNamespace(
            guild=guild,
            content="\n".join(
                (
                    "1 https://discord.com/channels/1/50/60",
                    "ordinary text",
                )
            ),
            webhook_id=None,
            author=author,
            raw_mentions=(),
        )
        interaction = SimpleNamespace(
            guild=guild,
            user=SimpleNamespace(id=99),
            permissions=SimpleNamespace(manage_messages=True),
            response=SimpleNamespace(
                send_message=mock.AsyncMock(),
                defer=mock.AsyncMock(),
            ),
            edit_original_response=mock.AsyncMock(),
            original_response=mock.AsyncMock(return_value=SimpleNamespace()),
        )
        store = SimpleNamespace(is_bootstrapped=mock.AsyncMock(return_value=True))
        cog = object.__new__(nhmisc.NHMisc)
        cog._achievement_store = store
        cog._log_achievement_interaction_start = mock.Mock()

        class FakeFallbackView:
            def __init__(self, cog, source_message, opener_id, error_message):
                self.error_message = error_message
                self.message = None

        package = ModuleType("_gatecount_root.nhmisc")
        package.__path__ = []
        views = ModuleType("_gatecount_root.nhmisc.achievement_views")
        views.GateProofBatchFallbackView = FakeFallbackView
        with mock.patch.dict(
            sys.modules,
            {
                "_gatecount_root.nhmisc": package,
                "_gatecount_root.nhmisc.achievement_views": views,
            },
        ):
            await cog._add_gate_proof_context_action(interaction, source_message)

        kwargs = interaction.edit_original_response.await_args.kwargs
        self.assertIn("line 2", kwargs["content"])
        self.assertIsInstance(kwargs["view"], FakeFallbackView)


class _CommandTree:
    def __init__(self):
        self.added = []
        self.removed = []

    def add_command(self, command, *, override=False):
        self.added.append((command.name, override))

    def remove_command(self, name, *, type):
        self.removed.append((name, type))


class GateProofConfirmationTests(unittest.IsolatedAsyncioTestCase):
    async def test_source_fetch_http_failure_remains_operational(self):
        channel = SimpleNamespace(
            fetch_message=mock.AsyncMock(
                side_effect=nhmisc.discord.HTTPException("Discord unavailable")
            )
        )
        guild = SimpleNamespace(get_channel=lambda _channel_id: channel)
        cog = object.__new__(nhmisc.NHMisc)
        cog.bot = SimpleNamespace(
            get_guild=lambda _guild_id: guild,
            get_channel=lambda _channel_id: None,
        )

        with self.assertRaises(nhmisc.discord.HTTPException):
            await cog._fetch_gate_increment_source(
                nhmisc.SourceMessageKey(1, 20, 30)
            )

    async def test_normal_confirmation_reports_source_fetch_http_failure(self):
        error = nhmisc.discord.HTTPException("Discord unavailable")
        interaction = SimpleNamespace(
            response=SimpleNamespace(defer=mock.AsyncMock()),
        )
        view = SimpleNamespace(
            selected_assignments={10: 1},
            source_message=SimpleNamespace(
                id=30,
                channel=SimpleNamespace(id=20),
                guild=SimpleNamespace(id=1),
            ),
        )
        cog = object.__new__(nhmisc.NHMisc)
        cog._fetch_gate_increment_source = mock.AsyncMock(side_effect=error)
        cog._handle_achievement_interaction_failure = mock.AsyncMock()

        await cog._confirm_gate_proofs(interaction, view)

        cog._handle_achievement_interaction_failure.assert_awaited_once_with(
            interaction,
            "confirm gate proofs",
            error,
            public_defer=False,
        )

    async def test_batch_confirmation_reports_source_fetch_http_failure(self):
        error = nhmisc.discord.HTTPException("Discord unavailable")
        interaction = SimpleNamespace(
            response=SimpleNamespace(defer=mock.AsyncMock()),
        )
        view = SimpleNamespace(
            source_message=SimpleNamespace(
                id=30,
                channel=SimpleNamespace(id=20),
                guild=SimpleNamespace(id=1),
            ),
        )
        cog = object.__new__(nhmisc.NHMisc)
        cog._fetch_gate_increment_source = mock.AsyncMock(side_effect=error)
        cog._handle_achievement_interaction_failure = mock.AsyncMock()

        await cog._confirm_gate_proof_batch(
            interaction,
            view,
            replace_existing=False,
        )

        cog._handle_achievement_interaction_failure.assert_awaited_once_with(
            interaction,
            "confirm gate proof batch",
            error,
            public_defer=False,
        )

    async def test_confirmation_attaches_selected_proofs_and_logs_the_mapping(self):
        members = {
            10: SimpleNamespace(id=10, bot=False),
            11: SimpleNamespace(id=11, bot=False),
        }
        guild = SimpleNamespace(id=1, get_member=members.get)
        source_message = SimpleNamespace(
            id=30,
            channel=SimpleNamespace(id=20),
            guild=guild,
            webhook_id=None,
            author=members[10],
            raw_mentions=(11,),
        )
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=99),
            response=SimpleNamespace(defer=mock.AsyncMock()),
            edit_original_response=mock.AsyncMock(),
            delete_original_response=mock.AsyncMock(),
        )
        view = SimpleNamespace(
            source_message=source_message,
            candidate_ids=(10, 11),
            selected_assignments={10: 5, 11: 2},
            stop=mock.Mock(),
            render_embed=mock.Mock(),
        )
        store = SimpleNamespace(
            attach_stargate_proofs=mock.AsyncMock(return_value=(object(), object()))
        )
        cog = object.__new__(nhmisc.NHMisc)
        cog._achievement_store = store
        cog._fetch_gate_increment_source = mock.AsyncMock(
            return_value=source_message
        )
        cog._require_private_moderation_log_channel = mock.AsyncMock(
            return_value=SimpleNamespace(id=40)
        )
        cog._send_moderation_log = mock.AsyncMock(return_value=True)

        await cog._confirm_gate_proofs(interaction, view)

        interaction.response.defer.assert_awaited_once_with()
        store.attach_stargate_proofs.assert_awaited_once_with(
            1,
            {10: 5, 11: 2},
            source_channel_id=20,
            source_message_id=30,
        )
        cog._send_moderation_log.assert_awaited_once()
        _, log_message = cog._send_moderation_log.await_args.args
        self.assertIn("Moderator: <@99>", log_message)
        self.assertIn("<@10>: Gate 5", log_message)
        self.assertIn("<@11>: Gate 2", log_message)
        self.assertIn("https://discord.com/channels/1/20/30", log_message)
        view.stop.assert_called_once_with()
        interaction.delete_original_response.assert_awaited_once_with()

    async def test_stale_proof_selection_stops_without_a_partial_success_log(self):
        member = SimpleNamespace(id=10, bot=False)
        guild = SimpleNamespace(id=1, get_member=lambda _user_id: member)
        source_message = SimpleNamespace(
            id=30,
            channel=SimpleNamespace(id=20),
            guild=guild,
            webhook_id=None,
            author=member,
            raw_mentions=(),
        )
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=99),
            response=SimpleNamespace(defer=mock.AsyncMock()),
            edit_original_response=mock.AsyncMock(),
            delete_original_response=mock.AsyncMock(),
        )
        view = SimpleNamespace(
            source_message=source_message,
            candidate_ids=(10,),
            selected_assignments={10: 1},
            stop=mock.Mock(),
            render_embed=mock.Mock(),
        )
        cog = object.__new__(nhmisc.NHMisc)
        cog._achievement_store = SimpleNamespace(
            attach_stargate_proofs=mock.AsyncMock(
                side_effect=nhmisc.GateProofConflict("stale")
            )
        )
        cog._fetch_gate_increment_source = mock.AsyncMock(
            return_value=source_message
        )
        cog._require_private_moderation_log_channel = mock.AsyncMock(
            return_value=SimpleNamespace(id=40)
        )
        cog._send_moderation_log = mock.AsyncMock(return_value=True)

        await cog._confirm_gate_proofs(interaction, view)

        cog._send_moderation_log.assert_not_awaited()
        view.stop.assert_called_once_with()
        interaction.edit_original_response.assert_awaited_once_with(
            content="Gate proof data changed. Start again",
            embed=None,
            view=None,
            allowed_mentions="no-mentions",
        )

    async def test_batch_confirmation_attaches_each_link_to_existing_gate(self):
        author = SimpleNamespace(id=10, bot=False)
        teammate = SimpleNamespace(id=11, bot=False)
        members = {10: author, 11: teammate}
        guild = SimpleNamespace(id=1, get_member=members.get)
        content = "\n".join(
            (
                "1 https://discord.com/channels/1/50/60 <@10><@11>",
                "2 https://discord.com/channels/1/51/61 10",
            )
        )
        source_message = SimpleNamespace(
            id=30,
            channel=SimpleNamespace(id=20),
            guild=guild,
            content=content,
            webhook_id=None,
            author=author,
            jump_url="https://discord.com/channels/1/20/30",
        )
        entries = nhmisc._parse_gate_proof_batch(
            content,
            expected_guild_id=1,
        )
        view = SimpleNamespace(
            source_message=source_message,
            members=members,
            entries=entries,
            existing_proofs={},
            stop=mock.Mock(),
            render_embed=mock.Mock(),
        )
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=99),
            response=SimpleNamespace(defer=mock.AsyncMock()),
            edit_original_response=mock.AsyncMock(),
            delete_original_response=mock.AsyncMock(),
        )
        store = SimpleNamespace(
            apply_stargate_proof_batch=mock.AsyncMock(
                return_value=(object(), object())
            )
        )
        cog = object.__new__(nhmisc.NHMisc)
        cog._achievement_store = store
        cog._fetch_gate_increment_source = mock.AsyncMock(
            return_value=source_message
        )
        cog._require_private_moderation_log_channel = mock.AsyncMock(
            return_value=SimpleNamespace(id=40)
        )
        cog._send_moderation_log = mock.AsyncMock(return_value=True)

        await cog._confirm_gate_proof_batch(
            interaction,
            view,
            replace_existing=False,
        )

        store.apply_stargate_proof_batch.assert_awaited_once_with(
            1,
            (
                nhmisc.StargateProofAssignment(
                    10, nhmisc.StargateProof(1, 50, 60)
                ),
                nhmisc.StargateProofAssignment(
                    11, nhmisc.StargateProof(1, 50, 60)
                ),
                nhmisc.StargateProofAssignment(
                    10, nhmisc.StargateProof(2, 51, 61)
                ),
            ),
            expected_proofs={(10, 1): None, (11, 1): None, (10, 2): None},
            replace_existing=False,
        )
        _, log_message = cog._send_moderation_log.await_args.args
        self.assertIn("Batch Gate proofs attached", log_message)
        self.assertIn("<@11>: Gate 1", log_message)
        self.assertIn("Gate 1: https://discord.com/channels/1/50/60", log_message)
        self.assertIn("Gate 2: https://discord.com/channels/1/51/61", log_message)
        interaction.delete_original_response.assert_awaited_once_with()

    async def test_batch_confirmation_reports_member_lookup_http_failure(self):
        author = SimpleNamespace(id=10, bot=False)
        guild = SimpleNamespace(id=1)
        source_message = SimpleNamespace(
            id=30,
            channel=SimpleNamespace(id=20),
            guild=guild,
            content="1 https://discord.com/channels/1/50/60 <@10>",
        )
        view = SimpleNamespace(
            source_message=source_message,
            members={10: author},
            entries=(nhmisc.GateProofBatchEntry(10, 1, 1, 50, 60),),
            existing_proofs={},
        )
        interaction = SimpleNamespace(
            response=SimpleNamespace(defer=mock.AsyncMock()),
            edit_original_response=mock.AsyncMock(),
        )
        error = nhmisc.discord.HTTPException("Discord unavailable")
        cog = object.__new__(nhmisc.NHMisc)
        cog._fetch_gate_increment_source = mock.AsyncMock(
            return_value=source_message
        )
        cog._require_private_moderation_log_channel = mock.AsyncMock()
        cog._resolve_gate_proof_batch_members = mock.AsyncMock(side_effect=error)
        cog._handle_achievement_interaction_failure = mock.AsyncMock()
        cog._achievement_store = SimpleNamespace(
            apply_stargate_proof_batch=mock.AsyncMock()
        )

        await cog._confirm_gate_proof_batch(
            interaction,
            view,
            replace_existing=False,
        )

        interaction.response.defer.assert_awaited_once_with()
        cog._handle_achievement_interaction_failure.assert_awaited_once_with(
            interaction,
            "confirm gate proof batch",
            error,
            public_defer=False,
        )
        cog._achievement_store.apply_stargate_proof_batch.assert_not_awaited()

    async def test_batch_confirmation_preserves_reviewed_proofs_and_replacement_mode(self):
        old = nhmisc.StargateProof(1, 70, 80)
        first = nhmisc.StargateProofAssignment(10, nhmisc.StargateProof(1, 50, 60))
        second = nhmisc.StargateProofAssignment(10, nhmisc.StargateProof(2, 51, 61))
        line = "1 https://discord.com/channels/1/50/60"
        for overwrite, content, assignments, expected in (
            (True, line, (first,), {(10, 1): old}),
            (False, line + "\n2 https://discord.com/channels/1/51/61", (first, second), {(10, 1): old, (10, 2): None}),
        ):
            with self.subTest(overwrite=overwrite):
                author = SimpleNamespace(id=10, bot=False)
                source = SimpleNamespace(
                    id=30, channel=SimpleNamespace(id=20), author=author,
                    guild=SimpleNamespace(id=1, get_member=mock.Mock(return_value=author)),
                    content=content, webhook_id=None, jump_url="https://discord.com/channels/1/20/30",
                )
                entries = nhmisc._parse_gate_proof_batch(content, expected_guild_id=1)
                view = SimpleNamespace(
                    source_message=source,
                    members={10: author},
                    entries=tuple(
                        nhmisc.GateProofBatchEntry(
                            10, entry.ordinal, entry.source_guild_id,
                            entry.source_channel_id, entry.source_message_id,
                        )
                        for entry in entries
                    ),
                    existing_proofs={(10, 1): old},
                    stop=mock.Mock(),
                    render_embed=mock.Mock(),
                )
                interaction = SimpleNamespace(
                    user=SimpleNamespace(id=99),
                    response=SimpleNamespace(defer=mock.AsyncMock()),
                    edit_original_response=mock.AsyncMock(),
                    delete_original_response=mock.AsyncMock(),
                )
                apply_batch = mock.AsyncMock(return_value=(object(),))
                cog = object.__new__(nhmisc.NHMisc)
                cog._achievement_store = SimpleNamespace(apply_stargate_proof_batch=apply_batch)
                cog._fetch_gate_increment_source = mock.AsyncMock(return_value=source)
                cog._require_private_moderation_log_channel = mock.AsyncMock(return_value=SimpleNamespace(id=40))
                cog._send_moderation_log = mock.AsyncMock(return_value=True)

                await cog._confirm_gate_proof_batch(interaction, view, replace_existing=overwrite)

                apply_batch.assert_awaited_once_with(
                    1, assignments, expected_proofs=expected, replace_existing=overwrite
                )
                interaction.delete_original_response.assert_awaited_once_with()


if __name__ == "__main__":
    unittest.main()
