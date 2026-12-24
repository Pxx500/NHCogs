"""A moderator may only choose bot-assigned roles below their own highest role."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from tests.harness import _Bot, _isolated_honeypot_modules, _operational_support
from tests.test_chatchart import load_nhmisc_module
from tests.test_nhmoderation_cog import loaded_nhmoderation

nhmisc = load_nhmisc_module()
TOO_HIGH = "Choose a role below your highest role"


class FakeRole:
    def __init__(self, role_id, position):
        self.id = role_id
        self.position = position
        self.name = f"role {role_id}"
        self.mention = f"<@&{role_id}>"

    def __gt__(self, other):
        return self.position > other.position

    def is_assignable(self):
        return True


HIGH_ROLE = FakeRole(500, 9)


def moderator_setup(*, bot_owner=False):
    bot = SimpleNamespace(
        is_owner=mock.AsyncMock(return_value=bot_owner), get_cog=lambda name: None
    )
    guild = SimpleNamespace(
        id=1, owner_id=2, me=object(), get_role={HIGH_ROLE.id: HIGH_ROLE}.get
    )
    author = SimpleNamespace(id=3, top_role=FakeRole(50, 5), guild=guild)
    ctx = SimpleNamespace(bot=bot, guild=guild, author=author, send=mock.AsyncMock())
    return bot, ctx


class RoleBelowMemberTests(unittest.IsolatedAsyncioTestCase):
    async def check(self, position, **options):
        bot, ctx = moderator_setup(**options)
        await nhmisc.require_role_below_member(
            bot, ctx.guild, ctx.author, FakeRole(60, position)
        )

    async def test_allows_only_roles_below_the_highest_role(self):
        await self.check(4)
        for position in (5, 6):
            with self.subTest(position=position), self.assertRaisesRegex(
                nhmisc.commands.UserFeedbackCheckFailure, TOO_HIGH
            ):
                await self.check(position)

    async def test_guild_and_bot_owners_can_choose_any_role(self):
        await self.check(9, bot_owner=True)
        bot, ctx = moderator_setup()
        ctx.author.id = ctx.guild.owner_id
        await nhmisc.require_role_below_member(bot, ctx.guild, ctx.author, HIGH_ROLE)


class RoleCommandTests(unittest.IsolatedAsyncioTestCase):
    def nhmisc_cog(self, bot):
        cog = object.__new__(nhmisc.NHMisc)
        cog.bot = bot
        cog._achievement_store = mock.AsyncMock()
        cog._sticky_roles = mock.AsyncMock()
        return cog

    async def test_achievement_and_sticky_commands_save_nothing(self):
        bot, ctx = moderator_setup()
        cog = self.nhmisc_cog(bot)
        cog._can_restore_role = mock.Mock(return_value=True)
        cog._require_manage_guild = mock.AsyncMock()
        old_role = FakeRole(60, 1)
        for command, arguments in (
            (cog.achievement_role_bind, (HIGH_ROLE,)),
            (cog.achievement_role_replace, (old_role, HIGH_ROLE)),
            (cog.nhmisc_stickyroles_add, (str(HIGH_ROLE.id),)),
        ):
            with self.subTest(command=command.qualified_name), self.assertRaisesRegex(
                nhmisc.commands.UserFeedbackCheckFailure, TOO_HIGH
            ):
                await command.callback(cog, ctx, *arguments)
        cog._sticky_roles.add_sticky_role.assert_not_awaited()
        ctx.send.assert_not_awaited()

    async def test_confirmations_check_the_role_again(self):
        definition = type(nhmisc.SOLO_GATER_DEFINITION)(
            key="all_quests", display_name="All Quests",
            kind=nhmisc.SOLO_GATER_DEFINITION.kind,
        )
        bound = type(definition)(
            key=definition.key, display_name=definition.display_name,
            kind=definition.kind, role_id=60,
        )
        for replace in (False, True):
            with self.subTest(replace=replace):
                bot, ctx = moderator_setup()
                cog = self.nhmisc_cog(bot)
                cog._achievement_store.list_definitions.return_value = (
                    bound if replace else definition,
                )
                cog._role_analytics_users_with_roles = mock.AsyncMock(
                    return_value=((10,), ()) if replace else ((10,),)
                )
                old_role = FakeRole(60, 1)
                ctx.guild.get_role = {60: old_role, HIGH_ROLE.id: HIGH_ROLE}.get
                interaction = SimpleNamespace(
                    guild=ctx.guild, user=ctx.author,
                    response=SimpleNamespace(defer=mock.AsyncMock()),
                    edit_original_response=mock.AsyncMock(),
                )
                view = SimpleNamespace(
                    definition=bound, selected_key=definition.key, role=HIGH_ROLE,
                    old_role=old_role, new_role=HIGH_ROLE, holder_ids=(10,),
                    old_holder_ids=(10,), new_holder_ids=(), render_embed=mock.Mock(),
                )
                if replace:
                    await cog._confirm_achievement_role_replace(interaction, view, remove_old=True)
                else:
                    await cog._confirm_achievement_role_bind(interaction, view)
                view.render_embed.assert_called_once_with(notice=TOO_HIGH)
                interaction.edit_original_response.assert_awaited_once()
                cog._achievement_store.bind_role.assert_not_awaited()
                cog._achievement_store.replace_role.assert_not_awaited()

    async def test_sticky_prompt_change_keeps_the_old_role(self):
        bot, ctx = moderator_setup()
        cog = self.nhmisc_cog(bot)
        cog._can_restore_role = mock.Mock(return_value=True)
        channel = SimpleNamespace(id=44, send=mock.AsyncMock())
        await cog._handle_sticky_role_db_change(channel, ctx.author, 60, str(HIGH_ROLE.id))
        channel.send.assert_awaited_once_with(f"{TOO_HIGH}\nNo changes were made")
        cog._sticky_roles.replace_sticky_role.assert_not_awaited()

    async def test_moderation_mute_roles_are_not_saved(self):
        with loaded_nhmoderation() as module:
            bot, ctx = moderator_setup()
            cog = object.__new__(module.NHModeration)
            cog.bot = bot
            config = SimpleNamespace(set_raw=mock.AsyncMock())
            cog.config = SimpleNamespace(guild=lambda guild: config)
            cog._require_private_channel = mock.Mock()
            for command in (cog.nhmod_mute_role, cog.nhmod_mute_voicerole):
                with self.subTest(command=command.qualified_name), self.assertRaisesRegex(
                    module.commands.UserFeedbackCheckFailure, TOO_HIGH
                ):
                    await command.callback(cog, ctx, HIGH_ROLE)
            config.set_raw.assert_not_awaited()

    async def test_honeypot_roles_are_not_saved(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(
            Path(directory)
        ) as honeypot:
            bot, ctx = moderator_setup()
            cog = honeypot.Honeypot(_Bot(), _operational_support())
            cog.bot = bot
            setting = mock.Mock(set=mock.AsyncMock())
            cog.config = SimpleNamespace(
                guild=lambda guild: SimpleNamespace(
                    mute_role=setting, joinwatch_auto_role_id=setting,
                    manual_punishment_roles=setting,
                )
            )
            cog._missing_role_assignment_permission = mock.Mock(return_value=None)
            channels = [SimpleNamespace(id=100, name="french")]
            for command, arguments in (
                (cog.punishment_mute_role, (HIGH_ROLE,)),
                (cog.joinwatch_autorole_role, (HIGH_ROLE,)),
                (cog.punishment_role_nt_add, (HIGH_ROLE, channels)),
            ):
                with self.subTest(command=command), self.assertRaisesRegex(
                    honeypot.commands.UserFeedbackCheckFailure, TOO_HIGH
                ):
                    await command(ctx, *arguments)
            setting.set.assert_not_awaited()
