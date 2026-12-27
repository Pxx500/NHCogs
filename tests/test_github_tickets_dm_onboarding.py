import asyncio
import importlib.util
import sys
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from tests.githubtickets_loader import isolated_githubtickets_modules
from tests.harness import _MISSING

NHMISC_DIR = Path(__file__).resolve().parents[1] / "NHCogs" / "nhmisc"


@contextmanager
def _isolated_dm_and_tickets(data_path: Path):
    with isolated_githubtickets_modules(data_path) as modules:
        previous_pkg = sys.modules.get("NHCogs.nhmisc", _MISSING)
        previous_menu = sys.modules.get("NHCogs.nhmisc.dm_menu", _MISSING)
        pkg = ModuleType("NHCogs.nhmisc")
        pkg.__path__ = [str(NHMISC_DIR)]
        sys.modules["NHCogs.nhmisc"] = pkg
        spec = importlib.util.spec_from_file_location(
            "NHCogs.nhmisc.dm_menu", NHMISC_DIR / "dm_menu.py"
        )
        assert spec is not None and spec.loader is not None
        dm_menu = importlib.util.module_from_spec(spec)
        sys.modules["NHCogs.nhmisc.dm_menu"] = dm_menu
        spec.loader.exec_module(dm_menu)
        discord = sys.modules["discord"]
        previous_embed = discord.Embed

        class _MenuEmbed:
            def __init__(self, *, title=None, description=None, color=None):
                self.title = title
                self.description = description
                self.color = color

        discord.Embed = _MenuEmbed
        try:
            yield modules, dm_menu, discord
        finally:
            discord.Embed = previous_embed
            if previous_menu is _MISSING:
                sys.modules.pop("NHCogs.nhmisc.dm_menu", None)
            else:
                sys.modules["NHCogs.nhmisc.dm_menu"] = previous_menu
            if previous_pkg is _MISSING:
                sys.modules.pop("NHCogs.nhmisc", None)
            else:
                sys.modules["NHCogs.nhmisc"] = previous_pkg


class GitHubTicketsDMOnboardingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data_path = Path(temp.name)

    def _make_member(
        self,
        member_id: int,
        name: str,
        *,
        role_ids=(),
        manage_messages: bool = False,
        bot: bool = False,
        send_side_effect=None,
    ):
        roles = [SimpleNamespace(id=rid) for rid in role_ids]
        return SimpleNamespace(
            id=member_id,
            name=name,
            display_name=name,
            mention=f"<@{member_id}>",
            bot=bot,
            roles=roles,
            guild_permissions=SimpleNamespace(manage_messages=manage_messages),
            send=AsyncMock(
                side_effect=send_side_effect,
                return_value=SimpleNamespace(id=member_id + 10000, edit=AsyncMock()),
            ),
        )

    def _make_guild(self, guild_id: int, name: str, members=()):
        member_map = {m.id: m for m in members}
        guild = SimpleNamespace(
            id=guild_id,
            name=name,
            members=list(members),
            get_member=member_map.get,
            get_channel=lambda _cid: None,
            unavailable=False,
        )
        for member in members:
            member.guild = guild
        return guild

    async def _make_cog(self, modules, guilds):
        guild_map = {g.id: g for g in guilds}
        bot = SimpleNamespace(
            guilds=list(guilds),
            get_guild=guild_map.get,
            get_cog=lambda _name: None,
            get_context=AsyncMock(return_value=SimpleNamespace(valid=False)),
            user=SimpleNamespace(id=999, bot=True),
            is_owner=AsyncMock(return_value=False),
            tree=SimpleNamespace(
                get_command=lambda *_args, **_kwargs: None,
                add_command=lambda *_args, **_kwargs: None,
                remove_command=lambda *_args, **_kwargs: None,
            ),
            wait_until_red_ready=AsyncMock(),
        )
        support = SimpleNamespace(
            report_operational_error=AsyncMock(),
            report_global_error=AsyncMock(),
            schedule_error=MagicMock(),
            handle_command_error=AsyncMock(),
        )
        cog = modules.githubtickets.GitHubTickets(bot, support)
        cog.store.runtime_guild_id = min(guild_map, default=None)
        cog.store.open()
        await cog.store.initialize()
        self.addAsyncCleanup(cog.cog_unload)
        return cog, bot, support

    def _make_interaction(
        self,
        user,
        *,
        guild_id=None,
        channel_id=500,
        message=None,
        manage_messages=True,
    ):
        response = SimpleNamespace(
            defer=AsyncMock(),
            send_message=AsyncMock(),
            send_modal=AsyncMock(),
            edit_message=AsyncMock(),
        )
        response.is_done = lambda: bool(
            response.defer.await_count
            or response.send_message.await_count
            or response.edit_message.await_count
        )
        followup = SimpleNamespace(
            send=AsyncMock(return_value=SimpleNamespace(id=777)),
            edit_message=AsyncMock(),
        )
        return SimpleNamespace(
            user=user,
            guild_id=guild_id,
            channel_id=channel_id,
            message=message,
            permissions=SimpleNamespace(manage_messages=manage_messages),
            response=response,
            followup=followup,
            edit_original_response=AsyncMock(),
            delete_original_response=AsyncMock(),
            client=SimpleNamespace(http=None),
        )

    def _make_dm_message(self, author, dm_channel, content="hello"):
        return SimpleNamespace(
            author=author,
            channel=dm_channel,
            content=content,
            attachments=(),
            reference=None,
        )

    def _make_ctx(self, guild, author, *, bot, prefix="!"):
        sent = []

        async def send(content=None, **kwargs):
            message = SimpleNamespace(
                id=len(sent) + 1,
                content=content,
                kwargs=kwargs,
                channel=SimpleNamespace(id=888),
                edit=AsyncMock(),
            )
            sent.append(message)
            return message

        return SimpleNamespace(
            guild=guild,
            author=author,
            bot=bot,
            clean_prefix=prefix,
            channel=SimpleNamespace(id=888),
            send=AsyncMock(side_effect=send),
            reply=AsyncMock(side_effect=send),
            sent=sent,
        )

    def _button(self, discord, view, label: str):
        for child in view.children:
            if isinstance(child, discord.ui.Button) and child.label == label:
                return child
        raise AssertionError(
            f"Button {label!r} not found in {[getattr(c, 'label', None) for c in view.children]}"
        )

    async def test_dm_menu_without_other_cogs_links_policy_without_retaining_a_dm(self):
        with _isolated_dm_and_tickets(self.data_path) as (_, dm_menu_mod, discord):
            bot = SimpleNamespace(
                get_cog=lambda _name: None,
                get_context=AsyncMock(return_value=SimpleNamespace(valid=False)),
            )
            menu = dm_menu_mod.DMMenu(bot)
            self.addAsyncCleanup(menu.stop)
            channel = SimpleNamespace(id=90, send=AsyncMock())
            dm = self._make_dm_message(self._make_member(20, "Outsider"), channel)
            await menu.on_message(dm)
            channel.send.assert_awaited_once()
            sent = channel.send.await_args.kwargs
            self.assertEqual(sent["embed"].title, "DM Menu")
            self.assertIsNone(sent["embed"].description)
            (policy,) = sent["view"].children
            self.assertEqual(policy.label, "Privacy Policy")
            self.assertEqual(policy.style, discord.ButtonStyle.link)
            self.assertEqual(policy.url, "https://github.com/Pxx500/NHCogs/blob/master/PRIVACY.md")
            self.assertIsNone(policy.callback)
            self.assertFalse(menu.entries)

            dm.reference = SimpleNamespace(message_id=100)
            await menu.on_message(dm)
            dm.reference = None
            bot.get_context.return_value = SimpleNamespace(valid=True, command=SimpleNamespace(qualified_name="help"))
            await menu.on_message(dm)
            channel.send.assert_awaited_once()

    async def test_dm_menu_button_visibility_and_report_precedence(self):
        with _isolated_dm_and_tickets(self.data_path) as (modules, dm_menu_mod, discord):
            dev = self._make_member(10, "Dev", role_ids=(100,))
            outsider = self._make_member(20, "Outsider", role_ids=())
            guild = self._make_guild(1, "Alpha Guild", (dev, outsider))
            cog, bot, _support = await self._make_cog(modules, (guild,))
            cog._participant_roles[1] = frozenset({100})

            dm_posts = []

            async def dm_send(content=None, **kwargs):
                msg = SimpleNamespace(
                    id=len(dm_posts) + 1, content=content, edit=AsyncMock(), **kwargs
                )
                dm_posts.append(msg)
                return msg

            dm_channel = SimpleNamespace(id=90, send=AsyncMock(side_effect=dm_send))
            reports = SimpleNamespace(
                active=False,
                intake=SimpleNamespace(
                    receive=AsyncMock(return_value=False), start_menu=AsyncMock()
                ),
            )
            bot.get_cog = lambda name: (
                cog
                if name == "GitHubTickets"
                else SimpleNamespace(reports=reports)
                if name == "NHModeration"
                else None
            )
            menu = dm_menu_mod.DMMenu(bot)
            self.addAsyncCleanup(menu.stop)

            # Eligible participants also get Developer Profile
            await menu.on_message(self._make_dm_message(dev, dm_channel))
            self.assertEqual(len(dm_posts), 1)
            labels = [c.label for c in dm_posts[-1].view.children]
            self.assertEqual(labels, ["Developer Profile", "Privacy Policy"])
            self.assertNotIn("drafts", dm_posts[-1].embed.description)

            # Clicking Developer Profile opens single-guild dashboard directly
            menu_msg = dm_posts[-1]
            click = self._make_interaction(
                dev, guild_id=None, channel_id=90, message=menu_msg
            )
            await self._button(discord, menu_msg.view, "Developer Profile").callback(
                click
            )
            self.assertEqual(len(dm_posts), 2)
            self.assertIn("Developer Profile · Alpha Guild", dm_posts[-1].content)
            self.assertIsInstance(
                dm_posts[-1].view, modules.dashboard.GitHubTicketsDashboard
            )

            # With reports active, both Report and Developer Profile are shown
            reports.active = True
            await menu.on_message(self._make_dm_message(dev, dm_channel))
            self.assertEqual(len(dm_posts), 3)
            labels = [c.label for c in dm_posts[-1].view.children]
            self.assertEqual(labels, ["Report", "Developer Profile", "Privacy Policy"])

            # Active report intake takes precedence over menu
            reports.intake.receive = AsyncMock(return_value=True)
            draft = self._make_dm_message(outsider, dm_channel)
            await menu.on_message(draft)
            reports.intake.receive.assert_awaited_once_with(draft)
            self.assertEqual(len(dm_posts), 3)

            reports.intake.receive.return_value = False
            original = self._make_dm_message(outsider, dm_channel, "first message")
            await menu.on_message(original)
            await menu.on_message(self._make_dm_message(outsider, dm_channel, "second message"))
            self.assertEqual(len(dm_posts), 4)
            report_menu = dm_posts[-1]
            self.assertEqual([c.label for c in report_menu.view.children], ["Report", "Privacy Policy"])
            original.content = "edited message"
            click = self._make_interaction(outsider, guild_id=None, channel_id=90, message=report_menu)
            await self._button(discord, report_menu.view, "Report").callback(click)
            reports.intake.start_menu.assert_awaited_once_with(original, "first message", ())

    async def test_dm_menu_only_offers_selected_guild_and_rechecks_eligibility(self):
        with _isolated_dm_and_tickets(self.data_path) as (modules, _dm_menu_mod, _discord):
            dev_a = self._make_member(10, "Dev", role_ids=(100,))
            dev_b = self._make_member(10, "Dev", role_ids=(200,))
            guild_a = self._make_guild(1, "Alpha Guild", (dev_a,))
            guild_b = self._make_guild(2, "Beta Guild", (dev_b,))
            cog, _bot, _support = await self._make_cog(modules, (guild_b, guild_a))
            cog._participant_roles[1] = frozenset({100})
            cog._participant_roles[2] = frozenset({200})

            dm_posts = []

            async def dm_send(content=None, **kwargs):
                msg = SimpleNamespace(
                    id=len(dm_posts) + 1, content=content, edit=AsyncMock(), **kwargs
                )
                dm_posts.append(msg)
                return msg

            dm_channel = SimpleNamespace(id=90, send=AsyncMock(side_effect=dm_send))
            eligible = cog.eligible_dm_guilds(10)
            self.assertEqual([g.name for g in eligible], ["Alpha Guild"])

            await cog.open_dm_profile_menu(dm_channel, 10, eligible)
            self.assertEqual(len(dm_posts), 1)
            dashboard = dm_posts[-1].view
            self.assertIn("Alpha Guild", dm_posts[-1].content)
            self.assertNotIn("Beta Guild", dm_posts[-1].content)
            self.assertIsInstance(dashboard, modules.dashboard.GitHubTicketsDashboard)

            # Live guild role check revokes dashboard actions if role is lost after opening
            dev_a.roles = []
            action_click = self._make_interaction(
                dev_a, guild_id=None, channel_id=90, message=dm_posts[-1]
            )
            self.assertFalse(await dashboard.interaction_check(action_click))
            self.assertEqual(
                action_click.response.send_message.await_args.args[0],
                modules.presentation.CANNOT_USE_ACTION,
            )

    async def test_dm_dashboard_on_error_falls_back_to_target_guild_id(self):
        with _isolated_dm_and_tickets(self.data_path) as (modules, _dm_menu_mod, _discord):
            dev = self._make_member(10, "Dev", role_ids=(100,))
            guild = self._make_guild(7, "Alpha Guild", (dev,))
            cog, _bot, support = await self._make_cog(modules, (guild,))
            cog._participant_roles[7] = frozenset({100})
            dashboard = cog._build_dashboard(
                7, actor_factory=cog._actor_factory_for_guild(7), user_id=10
            )
            dm_interaction = self._make_interaction(dev, guild_id=None, channel_id=90)
            await dashboard.on_error(dm_interaction, RuntimeError("boom"), None)
            support.report_operational_error.assert_awaited()
            self.assertEqual(
                support.report_operational_error.await_args.kwargs["guild_id"], 7
            )

    async def test_onboarding_dm_command_and_backfill_workflow(self):
        with _isolated_dm_and_tickets(self.data_path) as (modules, _dm_menu_mod, discord):
            mod = self._make_member(1, "Mod", role_ids=(100,), manage_messages=True)
            unverified = self._make_member(2, "Unverified", role_ids=(100,))
            blocked = self._make_member(
                3,
                "Blocked",
                role_ids=(100,),
                send_side_effect=discord.Forbidden("DMs closed"),
            )
            failed = self._make_member(
                4,
                "Failed",
                role_ids=(100,),
                send_side_effect=discord.HTTPException("boom"),
            )
            verified = self._make_member(5, "Verified", role_ids=(100,))
            bot_member = self._make_member(6, "Bot", role_ids=(100,), bot=True)
            will_lose_role = self._make_member(7, "Leaving", role_ids=(100,))
            guild = self._make_guild(
                1,
                "Alpha Guild",
                (mod, unverified, blocked, failed, verified, bot_member, will_lose_role),
            )
            cog, bot, _support = await self._make_cog(modules, (guild,))
            cog._participant_roles[1] = frozenset({100})
            await cog.store.link_verified_github_account(
                guild_id=1,
                user_id=verified.id,
                github_user_id=500,
                github_username="verified-dev",
                updated_at=datetime.now(timezone.utc),
            )

            # Read default status
            ctx = self._make_ctx(guild, mod, bot=bot, prefix="!")
            await cog.githubtickets_onboardingdm(ctx)
            self.assertIn("Onboarding DMs: Disabled", ctx.sent[-1].content)
            self.assertIn("!githubtickets onboardingdm <on|off>", ctx.sent[-1].content)

            # Invalid arg
            await cog.githubtickets_onboardingdm(ctx, "maybe")
            self.assertEqual(
                ctx.sent[-1].content, "Use `!githubtickets onboardingdm <on|off>`"
            )

            # Enable with unverified participants -> confirmation prompt (5 members)
            await cog.githubtickets_onboardingdm(ctx, "on")
            prompt = ctx.sent[-1]
            self.assertIn(
                "5 participants do not have a verified GitHub account yet",
                prompt.content,
            )
            view = prompt.kwargs["view"]
            self.assertIsInstance(view, modules.dashboard.OnboardingBackfillView)

            # Skip cancels cleanly
            await self._verify_skip_and_non_owner(discord, view, mod, unverified, prompt)

            # Re-enable and confirm backfill
            await cog.githubtickets_onboardingdm(ctx, "on")
            prompt2 = ctx.sent[-1]
            view2 = prompt2.kwargs["view"]
            will_lose_role.roles = []
            confirm_click = self._make_interaction(
                mod, guild_id=1, message=prompt2, manage_messages=True
            )
            self.assertTrue(await view2.interaction_check(confirm_click))
            await self._button(discord, view2, "Send to 5 participants").callback(
                confirm_click
            )
            confirm_click.response.edit_message.assert_awaited_once()

            # Duplicate backfill prevented while running
            await cog.githubtickets_onboardingdm(ctx, "on")
            self.assertIn("already in progress", ctx.sent[-1].content)

            run = cog._onboarding_backfills.get(1)
            if run is not None:
                await run.task

            # mod + unverified = 2 sent, blocked = 1, will_lose_role = 1 skipped, failed = 1
            prompt2.edit.assert_awaited_once()
            result_text = prompt2.edit.await_args.kwargs["content"]
            self.assertEqual(
                result_text,
                "Onboarding DMs finished · Sent 2 · DMs closed 1 · Skipped 1 · Failed 1",
            )
            verified.send.assert_not_awaited()
            bot_member.send.assert_not_awaited()

            # Disable
            await cog.githubtickets_onboardingdm(ctx, "off")
            self.assertEqual(ctx.sent[-1].content, "Onboarding DMs disabled")
            self.assertFalse((await cog._get_guild_settings(1)).onboarding_dm)

    async def _verify_skip_and_non_owner(self, discord, view, mod, unverified, prompt):
        stranger_click = self._make_interaction(
            unverified, guild_id=1, message=prompt, manage_messages=True
        )
        self.assertFalse(await view.interaction_check(stranger_click))
        stranger_click.response.send_message.assert_awaited_once()

        skip_click = self._make_interaction(
            mod, guild_id=1, message=prompt, manage_messages=True
        )
        self.assertTrue(await view.interaction_check(skip_click))
        await self._button(discord, view, "Skip").callback(skip_click)
        self.assertIn(
            "Skipped sending onboarding DMs",
            skip_click.response.edit_message.await_args.kwargs["content"],
        )

    async def test_onboarding_dm_enable_with_zero_candidates_enables_immediately(self):
        with _isolated_dm_and_tickets(self.data_path) as (modules, _dm_menu_mod, _discord):
            verified = self._make_member(
                5, "Verified", role_ids=(100,), manage_messages=True
            )
            guild = self._make_guild(1, "Alpha Guild", (verified,))
            cog, bot, _support = await self._make_cog(modules, (guild,))
            cog._participant_roles[1] = frozenset({100})
            await cog.store.link_verified_github_account(
                guild_id=1,
                user_id=verified.id,
                github_user_id=500,
                github_username="verified-dev",
                updated_at=datetime.now(timezone.utc),
            )
            ctx = self._make_ctx(guild, verified, bot=bot)
            await cog.githubtickets_onboardingdm(ctx, "on")
            self.assertEqual(ctx.sent[-1].content, "Onboarding DMs enabled")
            self.assertNotIn("view", ctx.sent[-1].kwargs)

    async def test_on_member_update_triggers_onboarding_dm_only_when_appropriate(self):
        with _isolated_dm_and_tickets(self.data_path) as (modules, _dm_menu_mod, discord):
            member = self._make_member(10, "NewDev", role_ids=(100,))
            before = self._make_member(10, "NewDev", role_ids=())
            guild = self._make_guild(1, "Alpha Guild", (member,))
            before.guild = guild
            cog, _bot, _support = await self._make_cog(modules, (guild,))
            cog._participant_roles[1] = frozenset({100, 101})

            # Disabled -> no DM
            await cog.on_member_update(before, member)
            member.send.assert_not_awaited()

            # Enable setting
            await cog.config.guild(guild).onboarding_dm.set(True)

            # Bot member -> no DM
            bot_before = self._make_member(11, "Bot", role_ids=(), bot=True)
            bot_after = self._make_member(11, "Bot", role_ids=(100,), bot=True)
            bot_before.guild = guild
            bot_after.guild = guild
            await cog.on_member_update(bot_before, bot_after)
            bot_after.send.assert_not_awaited()

            # Already had a participant role -> no DM
            already_before = self._make_member(12, "Existing", role_ids=(100,))
            already_after = self._make_member(12, "Existing", role_ids=(100, 101))
            already_before.guild = guild
            already_after.guild = guild
            await cog.on_member_update(already_before, already_after)
            already_after.send.assert_not_awaited()

            # Already verified -> no DM
            verified_before = self._make_member(13, "Verified", role_ids=())
            verified_after = self._make_member(13, "Verified", role_ids=(100,))
            verified_before.guild = guild
            verified_after.guild = guild
            await cog.store.link_verified_github_account(
                guild_id=1,
                user_id=13,
                github_user_id=1300,
                github_username="v-dev",
                updated_at=datetime.now(timezone.utc),
            )
            await cog.on_member_update(verified_before, verified_after)
            verified_after.send.assert_not_awaited()

            # New unlinked participant -> sends DM with dashboard view
            await cog.on_member_update(before, member)
            member.send.assert_awaited_once()
            sent_args = member.send.await_args
            self.assertIn("Alpha Guild", sent_args.args[0])
            self.assertIn("Developer Profile", sent_args.args[0])
            self.assertIn("/developerprofile", sent_args.args[0])
            self.assertEqual(
                sent_args.args[0].splitlines()[0],
                "You now have access to GitHub Tickets on Alpha Guild. Link your GitHub account and choose your ping notifications below. You can return here anytime by messaging me in DMs or running `/developerprofile` on the server",
            )
            self.assertIsInstance(
                sent_args.kwargs["view"], modules.dashboard.GitHubTicketsDashboard
            )
            self.assertIsNotNone(sent_args.kwargs["view"]._dm_message)

            # Forbidden DM is silently ignored
            closed_member = self._make_member(
                14,
                "Closed",
                role_ids=(100,),
                send_side_effect=discord.Forbidden("DMs closed"),
            )
            guild_with_closed = self._make_guild(1, "Alpha Guild", (member, closed_member))
            cog.bot.get_guild = {1: guild_with_closed}.get
            closed_before = self._make_member(14, "Closed", role_ids=())
            closed_before.guild = guild_with_closed
            await cog.on_member_update(closed_before, closed_member)
            closed_member.send.assert_awaited_once()

    async def test_backfill_task_cancelled_cleanly_on_unload(self):
        with _isolated_dm_and_tickets(self.data_path) as (modules, _dm_menu_mod, _discord):
            gate = asyncio.Event()

            async def slow_send(*_args, **_kwargs):
                await gate.wait()

            member = self._make_member(
                2, "Slow", role_ids=(100,), send_side_effect=slow_send
            )
            guild = self._make_guild(1, "Alpha Guild", (member,))
            cog, _bot, _support = await self._make_cog(modules, (guild,))
            cog._participant_roles[1] = frozenset({100})
            ready = asyncio.Event()
            ready.set()
            gen = cog._onboarding_generations.get(1, 0)
            task = asyncio.create_task(
                cog._run_onboarding_backfill(
                    1, (member.id,), None, ready, generation=gen
                )
            )
            cog._onboarding_backfills[1] = modules.githubtickets._OnboardingBackfillRun(
                generation=gen, task=task, message=None, started=True
            )
            await asyncio.sleep(0)
            await cog.cog_unload()
            self.assertTrue(task.done())
            self.assertFalse(cog._onboarding_backfills)
            self.assertFalse(cog._onboarding_inflight)
            self.assertFalse(cog._onboarding_sent)

    async def test_onboarding_disable_invalidates_pending_prompts_and_sequential_prompts(self):
        with _isolated_dm_and_tickets(self.data_path) as (modules, _dm_menu_mod, discord):
            mod = self._make_member(1, "Mod", role_ids=(100,), manage_messages=True)
            dev = self._make_member(2, "Dev", role_ids=(100,))
            guild = self._make_guild(1, "Alpha Guild", (mod, dev))
            cog, bot, _support = await self._make_cog(modules, (guild,))
            cog._participant_roles[1] = frozenset({100})
            ctx = self._make_ctx(guild, mod, bot=bot)

            # Prompt 1 invalidated by off -> clicking confirm does not run backfill
            await cog.githubtickets_onboardingdm(ctx, "on")
            prompt1 = ctx.sent[-1]
            view1 = prompt1.kwargs["view"]
            await cog.githubtickets_onboardingdm(ctx, "off")

            click1 = self._make_interaction(
                mod, guild_id=1, message=prompt1, manage_messages=True
            )
            self.assertTrue(await view1.interaction_check(click1))
            await self._button(discord, view1, "Send to 2 participants").callback(click1)
            self.assertEqual(
                click1.response.edit_message.await_args.kwargs["content"],
                "Skipped sending onboarding DMs to existing participants",
            )
            dev.send.assert_not_awaited()
            self.assertFalse(cog._onboarding_backfills)

            # Sequential prompts: second prompt invalidates the first
            await cog.githubtickets_onboardingdm(ctx, "on")
            prompt_old = ctx.sent[-1]
            view_old = prompt_old.kwargs["view"]
            await cog.githubtickets_onboardingdm(ctx, "on")
            prompt_new = ctx.sent[-1]
            view_new = prompt_new.kwargs["view"]

            click_old = self._make_interaction(
                mod, guild_id=1, message=prompt_old, manage_messages=True
            )
            self.assertTrue(await view_old.interaction_check(click_old))
            await self._button(discord, view_old, "Send to 2 participants").callback(
                click_old
            )
            self.assertEqual(
                click_old.response.edit_message.await_args.kwargs["content"],
                "Skipped sending onboarding DMs to existing participants",
            )
            dev.send.assert_not_awaited()

            # Newer prompt still works
            click_new = self._make_interaction(
                mod, guild_id=1, message=prompt_new, manage_messages=True
            )
            self.assertTrue(await view_new.interaction_check(click_new))
            await self._button(discord, view_new, "Send to 2 participants").callback(
                click_new
            )
            run = cog._onboarding_backfills.get(1)
            if run is not None:
                await run.task
            dev.send.assert_awaited_once()

    async def test_onboarding_dedup_listener_backfill_and_rapid_role_toggle(self):
        with _isolated_dm_and_tickets(self.data_path) as (modules, _dm_menu_mod, _discord):
            gate = asyncio.Event()
            send_started = asyncio.Event()
            send_count = 0

            async def slow_send(*_args, **_kwargs):
                nonlocal send_count
                send_count += 1
                send_started.set()
                await gate.wait()

            dev = self._make_member(2, "Dev", role_ids=(100,), send_side_effect=slow_send)
            before = self._make_member(2, "Dev", role_ids=())
            guild = self._make_guild(1, "Alpha Guild", (dev,))
            before.guild = guild
            cog, _bot, _support = await self._make_cog(modules, (guild,))
            cog._participant_roles[1] = frozenset({100})
            await cog.config.guild(guild).onboarding_dm.set(True)

            # Listener starts sending; concurrent backfill skips inflight member
            listener_task = asyncio.create_task(cog.on_member_update(before, dev))
            await send_started.wait()
            backfill_outcome = await cog._send_onboarding_dm(1, 2)
            self.assertEqual(backfill_outcome, "skipped")
            gate.set()
            await listener_task
            self.assertEqual(send_count, 1)

            # Rapid role remove + re-add in same session does not send a second DM
            await cog.on_member_update(before, dev)
            self.assertEqual(send_count, 1)

            # Leaving server clears sent marker so rejoining can receive onboarding DM
            await cog.on_member_remove(dev)
            dev.send.side_effect = None
            await cog.on_member_update(before, dev)
            self.assertEqual(dev.send.await_count, 2)

            # red_delete_data_for_user also clears sent marker
            await cog.red_delete_data_for_user(requester="user", user_id=dev.id)
            self.assertNotIn((1, dev.id), cog._onboarding_sent)

    async def test_onboarding_off_cancels_running_backfill_and_edit_message_race(self):
        with _isolated_dm_and_tickets(self.data_path) as (modules, _dm_menu_mod, discord):
            mod = self._make_member(1, "Mod", role_ids=(100,), manage_messages=True)
            dev1 = self._make_member(2, "Dev1", role_ids=(100,))
            dev2 = self._make_member(3, "Dev2", role_ids=(100,))
            guild = self._make_guild(1, "Alpha Guild", (mod, dev1, dev2))
            cog, bot, _support = await self._make_cog(modules, (guild,))
            cog._participant_roles[1] = frozenset({100})
            ctx = self._make_ctx(guild, mod, bot=bot)

            # Case 1: disable while running cancels worker and edits prompt message
            gate = asyncio.Event()
            started = asyncio.Event()

            async def blocking_send(*_args, **_kwargs):
                started.set()
                await gate.wait()

            dev1.send.side_effect = blocking_send
            await cog.githubtickets_onboardingdm(ctx, "on")
            prompt = ctx.sent[-1]
            view = prompt.kwargs["view"]
            click = self._make_interaction(
                mod, guild_id=1, message=prompt, manage_messages=True
            )
            await view.interaction_check(click)
            await self._button(discord, view, "Send to 3 participants").callback(click)
            await started.wait()
            running_task = cog._onboarding_backfills[1].task

            await cog.githubtickets_onboardingdm(ctx, "off")
            self.assertTrue(running_task.done())
            self.assertFalse(cog._onboarding_backfills)
            self.assertEqual(
                prompt.edit.await_args.kwargs["content"],
                "Skipped sending onboarding DMs to existing participants",
            )

            # Case 2: edit_message race during disable does not leave "Sending..." stuck
            edit_started = asyncio.Event()
            allow_edit = asyncio.Event()

            async def slow_edit(**_kwargs):
                edit_started.set()
                await allow_edit.wait()

            dev1.send.reset_mock()
            dev2.send.reset_mock()
            dev1.send.side_effect = None
            await cog.githubtickets_onboardingdm(ctx, "on")
            prompt2 = ctx.sent[-1]
            view2 = prompt2.kwargs["view"]
            click2 = self._make_interaction(
                mod, guild_id=1, message=prompt2, manage_messages=True
            )
            click2.response.edit_message = AsyncMock(side_effect=slow_edit)
            await view2.interaction_check(click2)
            confirm_task = asyncio.create_task(
                self._button(discord, view2, "Send to 3 participants").callback(click2)
            )
            await edit_started.wait()
            await cog.githubtickets_onboardingdm(ctx, "off")
            allow_edit.set()
            await confirm_task

            self.assertFalse(cog._onboarding_backfills)
            self.assertEqual(
                prompt2.edit.await_args_list[-1].kwargs["content"],
                "Skipped sending onboarding DMs to existing participants",
            )
            dev1.send.assert_not_awaited()
            dev2.send.assert_not_awaited()

    async def test_onboarding_backfill_identity_checked_cleanup_preserves_newer_run(self):
        with _isolated_dm_and_tickets(self.data_path) as (modules, _dm_menu_mod, _discord):
            guild = self._make_guild(1, "Alpha Guild", ())
            cog, _bot, _support = await self._make_cog(modules, (guild,))

            old_task = asyncio.create_task(asyncio.sleep(0))
            new_task = asyncio.create_task(asyncio.sleep(10))
            old_run = modules.githubtickets._OnboardingBackfillRun(
                generation=1, task=old_task, message=None
            )
            new_run = modules.githubtickets._OnboardingBackfillRun(
                generation=2, task=new_task, message=None
            )
            cog._onboarding_backfills[1] = new_run
            self.assertIsNone(
                await cog._cancel_onboarding_backfill(1, expected_run=old_run)
            )
            self.assertIs(cog._onboarding_backfills.get(1), new_run)
            new_task.cancel()
            try:
                await new_task
            except asyncio.CancelledError:
                pass
            await old_task

    async def test_onboarding_admission_time_recheck_skips_ineligible_members(self):
        with _isolated_dm_and_tickets(self.data_path) as (modules, _dm_menu_mod, _discord):
            dev = self._make_member(2, "Dev", role_ids=(100,))
            guild = self._make_guild(1, "Alpha Guild", (dev,))
            cog, _bot, _support = await self._make_cog(modules, (guild,))
            cog._participant_roles[1] = frozenset({100})
            await cog.config.guild(guild).onboarding_dm.set(True)

            # Hook get_guild_settings via store/scheduler by monkeypatching for_bot run_message
            orig_for_bot = modules.githubtickets.for_bot

            def delayed_admission(mutate):
                class _Adapter:
                    async def run_message(self, _priority, _target_id, operation):
                        await mutate()
                        return await operation()

                return _Adapter()

            # 1) Loses role while waiting for P2 admission
            async def remove_role():
                dev.roles = []

            modules.githubtickets.for_bot = lambda _bot: delayed_admission(remove_role)
            try:
                self.assertEqual(await cog._send_onboarding_dm(1, 2), "skipped")
                dev.send.assert_not_awaited()

                # 2) Verifies account while waiting for P2 admission
                dev.roles = [SimpleNamespace(id=100)]

                async def verify_account():
                    await cog.store.link_verified_github_account(
                        guild_id=1,
                        user_id=2,
                        github_user_id=200,
                        github_username="dev-gh",
                        updated_at=datetime.now(timezone.utc),
                    )

                modules.githubtickets.for_bot = lambda _bot: delayed_admission(
                    verify_account
                )
                self.assertEqual(await cog._send_onboarding_dm(1, 2), "skipped")
                dev.send.assert_not_awaited()

                # 3) Setting disabled while waiting for P2 admission
                await cog.store.delete_profile(1, 2)

                async def disable_setting():
                    await cog.config.guild(guild).onboarding_dm.set(False)

                modules.githubtickets.for_bot = lambda _bot: delayed_admission(
                    disable_setting
                )
                self.assertEqual(await cog._send_onboarding_dm(1, 2), "skipped")
                dev.send.assert_not_awaited()
            finally:
                modules.githubtickets.for_bot = orig_for_bot

    async def test_onboarding_transport_errors_and_unexpected_worker_failure(self):
        with _isolated_dm_and_tickets(self.data_path) as (modules, _dm_menu_mod, _discord):
            os_err = self._make_member(
                2, "OSErr", role_ids=(100,), send_side_effect=OSError("reset")
            )
            timeout_err = self._make_member(
                3,
                "Timeout",
                role_ids=(100,),
                send_side_effect=asyncio.TimeoutError(),
            )
            ok = self._make_member(4, "Ok", role_ids=(100,))
            guild = self._make_guild(1, "Alpha Guild", (os_err, timeout_err, ok))
            cog, _bot, support = await self._make_cog(modules, (guild,))
            cog._participant_roles[1] = frozenset({100})
            await cog.config.guild(guild).onboarding_dm.set(True)

            prompt = SimpleNamespace(
                id=50, channel=SimpleNamespace(id=888), edit=AsyncMock()
            )
            ready = asyncio.Event()
            ready.set()
            await cog._run_onboarding_backfill(
                1,
                (os_err.id, timeout_err.id, ok.id),
                prompt,
                ready,
                generation=0,
            )
            self.assertEqual(
                prompt.edit.await_args.kwargs["content"],
                "Onboarding DMs finished · Sent 1 · Failed 2",
            )
            ok.send.assert_awaited_once()

            # Unexpected worker error edits prompt with generic failure text
            prompt_fail = SimpleNamespace(
                id=51, channel=SimpleNamespace(id=888), edit=AsyncMock()
            )
            cog.store.get_profile = AsyncMock(side_effect=RuntimeError("db down"))
            await cog._run_onboarding_backfill(
                1, (ok.id,), prompt_fail, ready, generation=0
            )
            support.report_operational_error.assert_awaited()
            self.assertEqual(
                prompt_fail.edit.await_args.kwargs["content"],
                modules.presentation.COULD_NOT_COMPLETE_ACTION,
            )

    async def test_onboarding_incomplete_member_cache_and_chunking(self):
        with _isolated_dm_and_tickets(self.data_path) as (modules, _dm_menu_mod, _discord):
            mod = self._make_member(1, "Mod", role_ids=(100,), manage_messages=True)
            dev = self._make_member(2, "Dev", role_ids=(100,))
            guild = self._make_guild(1, "Alpha Guild", (mod,))
            guild.chunked = False
            guild.member_count = 2
            guild.chunk = AsyncMock(side_effect=asyncio.TimeoutError())
            cog, bot, _support = await self._make_cog(modules, (guild,))
            cog._participant_roles[1] = frozenset({100})
            ctx = self._make_ctx(guild, mod, bot=bot)

            await cog.githubtickets_onboardingdm(ctx, "on")
            self.assertEqual(
                ctx.sent[-1].content,
                "Onboarding DMs enabled. The server member list is not fully loaded yet, so existing participants could not be checked",
            )

            # Successful chunk returning incomplete list also reports incomplete_cache
            guild.chunk = AsyncMock(return_value=[mod])
            await cog.githubtickets_onboardingdm(ctx, "on")
            self.assertIn("not fully loaded yet", ctx.sent[-1].content)

            # Successful chunk returning full member list finds all candidates
            guild.chunk = AsyncMock(return_value=[mod, dev])
            await cog.githubtickets_onboardingdm(ctx, "on")
            self.assertIn(
                "2 participants do not have a verified GitHub account yet",
                ctx.sent[-1].content,
            )

    async def test_dm_dashboard_refreshes_in_place_and_preserves_intro(self):
        with _isolated_dm_and_tickets(self.data_path) as (modules, _dm_menu_mod, discord):
            now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
            dev = self._make_member(10, "Dev", role_ids=(100,))
            guild = self._make_guild(1, "Alpha Guild", (dev,))
            cog, _bot, _support = await self._make_cog(modules, (guild,))
            cog._participant_roles[1] = frozenset({100})
            await cog.store.upsert_team(
                1,
                modules.github_app.GitHubTeam(1, "perf", "Performance Review"),
                now,
            )
            session = modules.github_app.DeviceFlowSession(
                "d1", "CODE-1", "https://github.com/login/device", now.replace(year=2030), 5
            )
            client = MagicMock(
                start_device_flow=AsyncMock(return_value=session),
                poll_device_flow_token=AsyncMock(
                    return_value=modules.github_app.DeviceFlowPollResult(
                        "authorized", access_token="ghu_ok"
                    )
                ),
                get_authenticated_user=AsyncMock(
                    return_value=modules.github_app.GitHubUser(777, "octocat")
                ),
            )
            cog._get_github_client = AsyncMock(return_value=client)

            dm_channel = SimpleNamespace(id=90)
            dm_message = SimpleNamespace(id=500, channel=dm_channel, edit=AsyncMock())
            dm_channel.send = AsyncMock(return_value=dm_message)
            intro = modules.dashboard.catalog_text(
                "githubtickets.onboarding.dm_intro", guild="Alpha Guild"
            )
            self.assertIn("/developerprofile", intro)
            dashboard = cog._build_dashboard(
                1,
                actor_factory=cog._actor_factory_for_guild(1),
                user_id=10,
                guild_name="Alpha Guild",
            )
            returned = await dashboard.send_dm(dm_channel, 10, intro=intro)
            self.assertIs(returned, dm_message)

            # Browse Teams -> Back keeps onboarding intro.
            browse_click = self._make_interaction(
                dev, guild_id=None, channel_id=90, message=dm_message
            )
            await self._button(discord, dashboard, "Browse Teams").callback(browse_click)
            browser = browse_click.edit_original_response.await_args.kwargs["view"]
            back_click = self._make_interaction(
                dev, guild_id=None, channel_id=90, message=dm_message
            )
            await self._button(discord, browser, "Back").callback(back_click)
            self.assertTrue(
                back_click.response.edit_message.await_args.kwargs["content"].startswith(
                    f"{intro}\n\nDeveloper Profile · Alpha Guild"
                )
            )

            # Ping Settings, Link GitHub, and Clear Profile refresh DM message in place.
            open_ping = self._make_interaction(dev, channel_id=90, message=dm_message)
            await self._button(discord, dashboard, "Ping Settings").callback(open_ping)
            modal = open_ping.response.send_modal.await_args.args[0]
            modal.ping_preferences.values = ["automatic_pings"]
            await modal.on_submit(self._make_interaction(dev, channel_id=90))
            edit_content = dm_message.edit.await_args.kwargs["content"]
            self.assertTrue(edit_content.startswith(f"{intro}\n\n"))
            self.assertIn("Pings: Automatic review assignments", edit_content)

            orig_start = cog._device_flows.start
            cog._device_flows.start = lambda flow_i, **kw: orig_start(
                flow_i, sleep=lambda _s: asyncio.sleep(0), **kw
            )
            await self._button(discord, dashboard, "Link GitHub").callback(
                self._make_interaction(dev, channel_id=90, message=dm_message)
            )
            await cog._device_flows._tasks[(1, 10)]
            edit_content = dm_message.edit.await_args.kwargs["content"]
            self.assertTrue(edit_content.startswith(f"{intro}\n\n"))
            self.assertIn("GitHub: `octocat` (verified)", edit_content)
            self.assertEqual(dashboard._link_button.label, "Change GitHub")

            clear_open = self._make_interaction(dev, channel_id=90, message=dm_message)
            await self._button(discord, dashboard, "Clear Profile").callback(clear_open)
            confirm = clear_open.response.send_message.await_args.kwargs["view"]
            await self._button(discord, confirm, "Clear Profile").callback(
                self._make_interaction(dev, channel_id=90)
            )
            edit_content = dm_message.edit.await_args.kwargs["content"]
            self.assertTrue(edit_content.startswith(f"{intro}\n\n"))
            self.assertIn("GitHub: Not linked", edit_content)
            self.assertEqual(dashboard._link_button.label, "Link GitHub")
            self.assertTrue(dashboard._clear_button.disabled)

    async def test_dm_menu_discards_stale_guild_choices_and_attaches_message_for_refresh(self):
        with _isolated_dm_and_tickets(self.data_path) as (modules, _dm_menu_mod, discord):
            dev = self._make_member(10, "Dev", role_ids=(100,))
            guild = self._make_guild(1, "Alpha Guild", (dev,))
            guild_b = self._make_guild(2, "Beta Guild", (dev,))
            cog, _bot, _support = await self._make_cog(modules, (guild, guild_b))
            cog._participant_roles[1] = frozenset({100})
            cog._participant_roles[2] = frozenset({100})

            dm_channel = SimpleNamespace(id=90)
            picker_msg = SimpleNamespace(id=600, channel=dm_channel, edit=AsyncMock())
            dm_channel.send = AsyncMock(return_value=picker_msg)
            await cog.open_dm_profile_menu(dm_channel, 10, (guild, guild_b))
            selected_dashboard = dm_channel.send.await_args.kwargs["view"]
            self.assertIs(selected_dashboard._dm_message, picker_msg)

            open_ping = self._make_interaction(dev, channel_id=90, message=picker_msg)
            await self._button(discord, selected_dashboard, "Ping Settings").callback(
                open_ping
            )
            modal = open_ping.response.send_modal.await_args.args[0]
            modal.ping_preferences.values = ["automatic_pings", "notify_pr_reviews"]
            await modal.on_submit(self._make_interaction(dev, channel_id=90))
            picker_msg.edit.assert_awaited_once()
            self.assertIn(
                "Pings: Automatic review assignments, PR approvals and change requests",
                picker_msg.edit.await_args.kwargs["content"],
            )

    async def test_dm_onboarding_intro_with_long_teams_fits_discord_message_limit(self):
        with _isolated_dm_and_tickets(self.data_path) as (modules, _dm_menu_mod, _discord):
            now = datetime(2026, 8, 26, 12, 0, tzinfo=timezone.utc)
            dev = self._make_member(10, "Dev", role_ids=(100,))
            guild = self._make_guild(1, "Alpha Guild", (dev,))
            cog, _bot, _support = await self._make_cog(modules, (guild,))
            cog._participant_roles[1] = frozenset({100})
            await cog.store.link_verified_github_account(
                guild_id=1,
                user_id=10,
                github_user_id=777,
                github_username="octocat",
                updated_at=now,
            )
            gh_user = modules.github_app.GitHubUser(777, "octocat")
            teams = [
                modules.github_app.GitHubTeam(
                    idx + 1,
                    f"team-{idx:02d}",
                    f"Team-{idx:02d}-" + "x" * 72,
                )
                for idx in range(20)
            ]
            await cog.store.sync_teams(
                1,
                [(team, (gh_user,)) for team in teams],
                now,
            )
            intro = modules.dashboard.catalog_text(
                "githubtickets.onboarding.dm_intro", guild="Alpha Guild"
            )
            dm_channel = SimpleNamespace(id=90)
            dm_message = SimpleNamespace(id=501, channel=dm_channel, edit=AsyncMock())
            dm_channel.send = AsyncMock(return_value=dm_message)
            dashboard = cog._build_dashboard(
                1,
                actor_factory=cog._actor_factory_for_guild(1),
                user_id=10,
                guild_name="Alpha Guild",
            )
            await dashboard.send_dm(dm_channel, 10, intro=intro)
            content = dm_channel.send.await_args.args[0]
            self.assertLessEqual(len(content), modules.presentation.DISCORD_MESSAGE_LIMIT)
            self.assertTrue(content.startswith(f"{intro}\n\n"))
            self.assertIn("GitHub: `octocat` (verified)", content)
            self.assertTrue(content.splitlines()[-1].startswith("Pings: "))
            self.assertIn("...", content)
