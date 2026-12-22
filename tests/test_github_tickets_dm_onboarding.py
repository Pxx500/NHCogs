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

            # Non-participant with reports inactive gets no DM menu
            await menu.on_message(self._make_dm_message(outsider, dm_channel))
            self.assertFalse(dm_posts)

            # Eligible participant gets Developer Profile only when reports inactive
            await menu.on_message(self._make_dm_message(dev, dm_channel))
            self.assertEqual(len(dm_posts), 1)
            labels = [c.label for c in dm_posts[-1].view.children]
            self.assertEqual(labels, ["Developer Profile"])

            # Clicking Developer Profile opens single-guild dashboard directly
            menu_msg = dm_posts[-1]
            click = self._make_interaction(
                dev, guild_id=None, channel_id=90, message=menu_msg
            )
            await self._button(discord, menu_msg.view, "Developer Profile").callback(
                click
            )
            self.assertEqual(len(dm_posts), 2)
            self.assertIn("Developer Profile", dm_posts[-1].content)
            self.assertIsInstance(
                dm_posts[-1].view, modules.dashboard.GitHubTicketsDashboard
            )

            # With reports active, both Report and Developer Profile are shown
            reports.active = True
            await menu.on_message(self._make_dm_message(dev, dm_channel))
            self.assertEqual(len(dm_posts), 3)
            labels = [c.label for c in dm_posts[-1].view.children]
            self.assertEqual(labels, ["Report", "Developer Profile"])

            # Active report intake takes precedence over menu
            reports.intake.receive = AsyncMock(return_value=True)
            await menu.on_message(self._make_dm_message(dev, dm_channel))
            self.assertEqual(len(dm_posts), 3)

    async def test_dm_menu_multi_guild_picker_and_live_eligibility_check(self):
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
            self.assertEqual([g.name for g in eligible], ["Alpha Guild", "Beta Guild"])

            await cog.open_dm_profile_menu(dm_channel, 10, eligible)
            self.assertEqual(len(dm_posts), 1)
            picker = dm_posts[-1].view
            self.assertIsInstance(picker, modules.dashboard.DMGuildSelectView)
            select = picker.guild_select
            self.assertEqual(
                [opt.label for opt in select.options], ["Alpha Guild", "Beta Guild"]
            )

            # Revoke role in Beta Guild before selection -> rejected
            dev_b.roles = []
            click_b = self._make_interaction(
                dev_b, guild_id=None, channel_id=90, message=dm_posts[-1]
            )
            select.values = ["2"]
            await select.callback(click_b)
            click_b.response.send_message.assert_awaited_once()
            self.assertEqual(
                click_b.response.send_message.await_args.args[0],
                modules.presentation.CANNOT_USE_ACTION,
            )

            # Select Alpha Guild -> edits message into dashboard
            click_a = self._make_interaction(
                dev_a, guild_id=None, channel_id=90, message=dm_posts[-1]
            )
            select.values = ["1"]
            await select.callback(click_a)
            click_a.response.edit_message.assert_awaited_once()
            dashboard = click_a.response.edit_message.await_args.kwargs["view"]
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

            task = cog._onboarding_backfills.get(1)
            if task is not None:
                await task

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
            self.assertIsInstance(
                sent_args.kwargs["view"], modules.dashboard.GitHubTicketsDashboard
            )

            # Forbidden DM is silently ignored
            closed_before = self._make_member(14, "Closed", role_ids=())
            closed_after = self._make_member(
                14,
                "Closed",
                role_ids=(100,),
                send_side_effect=discord.Forbidden("DMs closed"),
            )
            closed_before.guild = guild
            closed_after.guild = guild
            await cog.on_member_update(closed_before, closed_after)
            closed_after.send.assert_awaited_once()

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
            task = asyncio.create_task(
                cog._run_onboarding_backfill(1, (member.id,), None, ready)
            )
            cog._onboarding_backfills[1] = task
            await asyncio.sleep(0)
            await cog.cog_unload()
            self.assertTrue(task.done())
            self.assertFalse(cog._onboarding_backfills)
