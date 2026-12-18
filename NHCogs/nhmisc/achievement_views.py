from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord

from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as discord_text

if TYPE_CHECKING:
    from .achievement_definitions import AchievementDefinition
    from .achievement_store import AchievementDeletionPreview
    from .nhmisc import NHMisc


class AchievementProfileView(discord.ui.View):
    IDS_PER_PAGE = 15

    def __init__(
        self,
        embed: discord.Embed,
        requester_id: int,
        command_mention: str,
        definitions: tuple[AchievementDefinition, ...],
    ) -> None:
        super().__init__(timeout=300)
        self.embed = embed
        self.requester_id = requester_id
        self.command_mention = command_mention
        self.publishing = False
        self.grantable = tuple(d for d in definitions if d.grantable)
        self.id_page: int | None = None
        self.remove_item(self.previous_ids)
        self.remove_item(self.next_ids)
        if not self.grantable:
            self.remove_item(self.achievement_ids)

    async def _show_ids(self, interaction: discord.Interaction, page: int) -> None:
        last_page = (len(self.grantable) - 1) // self.IDS_PER_PAGE
        self.id_page = min(max(page, 0), last_page)
        start = self.id_page * self.IDS_PER_PAGE
        entries = self.grantable[start:start + self.IDS_PER_PAGE]
        self.previous_ids.disabled = start == 0
        self.next_ids.disabled = start + len(entries) >= len(self.grantable)
        lines = [discord_text('nhmisc_achievements.achievement_views.ids_hint'), ""]
        for definition in entries:
            lines.append(discord_text(
                'nhmisc_achievements.achievement_views.id_entry',
                public_id=definition.public_id, name=definition.display_name[:100],
            ))
        embed = discord.Embed(
            title=discord_text('nhmisc_achievements.achievement_views.ids'),
            description="\n".join(lines),
        )
        await interaction.response.edit_message(embed=embed, view=self, allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label=discord_text('nhmisc_achievements.achievement_views.ids'))
    async def achievement_ids(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.id_page is None:
            button.label = discord_text('nhmisc_achievements.achievement_views.back')
            self.remove_item(self.send_publicly)
            if len(self.grantable) > self.IDS_PER_PAGE:
                self.add_item(self.previous_ids)
                self.add_item(self.next_ids)
            await self._show_ids(interaction, 0)
            return
        self.id_page = None
        button.label = discord_text('nhmisc_achievements.achievement_views.ids')
        self.remove_item(self.previous_ids)
        self.remove_item(self.next_ids)
        self.add_item(self.send_publicly)
        await interaction.response.edit_message(embed=self.embed, view=self, allowed_mentions=discord.AllowedMentions.none())

    @discord.ui.button(label=discord_text('nhmisc_achievements.achievement_views.previous'))
    async def previous_ids(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.id_page is None:
            return await interaction.response.defer()
        await self._show_ids(interaction, self.id_page - 1)

    @discord.ui.button(label=discord_text('nhmisc_achievements.achievement_views.next'))
    async def next_ids(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if self.id_page is None:
            return await interaction.response.defer()
        await self._show_ids(interaction, self.id_page + 1)

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.achievement_views.send_publicly'),
        style=discord.ButtonStyle.secondary,
    )
    async def send_publicly(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        if self.publishing:
            await interaction.response.send_message(
                discord_text('nhmisc_achievements.achievement_views.this_profile_is_already_being_published'),
                ephemeral=True,
            )
            return
        if interaction.channel is None:
            await interaction.response.send_message(
                discord_text('nhmisc_achievements.achievement_views.this_profile_cannot_be_published_here'),
                ephemeral=True,
            )
            return

        self.publishing = True
        button.disabled = True
        await interaction.response.edit_message(view=self)
        try:
            await for_bot(interaction.client).send_message(Priority.REPLY, interaction.channel,
                content=(
                    discord_text(
                        'nhmisc_achievements.achievement_views.used',
                        requester_id=self.requester_id,
                        command_mention=self.command_mention,
                    )
                ),
                embed=self.embed,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            self.publishing = False
            button.disabled = False
            await interaction.edit_original_response(
                content=discord_text('nhmisc_achievements.achievement_views.i_couldn_t_send_this_profile_in'),
                view=self,
            )
            return

        self.stop()
        await interaction.delete_original_response()


class AchievementGrantView(discord.ui.View):
    def __init__(
        self,
        cog: NHMisc,
        source_message: discord.Message,
        opener_id: int,
        candidates: tuple[Any, ...],
        definitions: tuple[AchievementDefinition, ...],
    ) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.source_message = source_message
        self.opener_id = opener_id
        self.candidates = candidates
        self.definitions = definitions
        self.selected_user_ids = {member.id for member in candidates}
        self.selected_keys: set[str] = set()
        self.message: discord.Message | None = None
        self._configure_selects()

    @property
    def candidate_ids(self) -> tuple[int, ...]:
        return tuple(member.id for member in self.candidates)

    def replace_candidates(self, candidates: tuple[Any, ...]) -> None:
        previous_ids = set(self.candidate_ids)
        previous_selected = set(self.selected_user_ids)
        self.candidates = candidates
        self.selected_user_ids = {
            member.id
            for member in candidates
            if member.id in previous_selected or member.id not in previous_ids
        }
        self._configure_selects()

    def render_embed(self, *, notice: str | None = None) -> discord.Embed:
        user_lines = [
            f"<@{member.id}>"
            for member in self.candidates
            if member.id in self.selected_user_ids
        ] or [discord_text('nhmisc_achievements.achievement_views.none')]
        achievement_lines = [
            definition.display_name
            for definition in self.definitions
            if definition.key in self.selected_keys
        ] or [discord_text('nhmisc_achievements.achievement_views.none')]
        lines = [
            discord_text('nhmisc_achievements.achievement_views.source_open_message', jump_url=self.source_message.jump_url),
            "",
            discord_text('nhmisc_achievements.achievement_views.recipients'),
            *user_lines,
            "",
            discord_text('nhmisc_achievements.achievement_views.achievements'),
            *achievement_lines,
        ]
        if notice:
            lines.extend(("", notice))
        return discord.Embed(
            title=discord_text('nhmisc_achievements.achievement_views.grant_achievements'),
            description="\n".join(lines),
            color=discord.Color.blue(),
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.opener_id:
            return True
        await interaction.response.send_message(
            discord_text('nhmisc_achievements.achievement_views.only_the_moderator_who_opened_this_review'),
            ephemeral=True,
        )
        return False

    async def on_timeout(self) -> None:
        self._disable_controls()
        if self.message is not None:
            try:
                await for_bot(self.cog.bot).run(Priority.REPLY, self.message.edit, view=self)
            except discord.HTTPException:
                pass

    @discord.ui.select(
        placeholder=discord_text('nhmisc_achievements.achievement_views.choose_recipients'),
        min_values=0,
        max_values=1,
        row=0,
    )
    async def recipient_select(
        self,
        interaction: discord.Interaction,
        select: discord.ui.Select,
    ) -> None:
        self.selected_user_ids = {int(value) for value in select.values}
        self._configure_confirm()
        await interaction.response.edit_message(
            embed=self.render_embed(),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.select(
        placeholder=discord_text('nhmisc_achievements.achievement_views.choose_achievements'),
        min_values=0,
        max_values=1,
        row=1,
    )
    async def achievement_select(
        self,
        interaction: discord.Interaction,
        select: discord.ui.Select,
    ) -> None:
        self.selected_keys = set(select.values)
        self._configure_confirm()
        await interaction.response.edit_message(
            embed=self.render_embed(),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.achievement_views.grant_achievements'),
        style=discord.ButtonStyle.green,
        row=2,
    )
    async def confirm(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        await self.cog._confirm_achievement_grant(interaction, self)

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.achievement_views.cancel'),
        style=discord.ButtonStyle.danger,
        row=2,
    )
    async def cancel(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        self.stop()
        await interaction.response.edit_message(
            content=discord_text('nhmisc_achievements.achievement_views.achievement_grant_cancelled'),
            embed=None,
            view=None,
        )

    def _configure_selects(self) -> None:
        self.recipient_select.options = [
            discord.SelectOption(
                label=member.display_name[:100],
                value=str(member.id),
                default=member.id in self.selected_user_ids,
            )
            for member in self.candidates
        ]
        self.recipient_select.max_values = len(self.candidates)
        self.achievement_select.options = [
            discord.SelectOption(
                label=definition.display_name[:100],
                value=definition.key,
                default=definition.key in self.selected_keys,
            )
            for definition in self.definitions
        ]
        self.achievement_select.max_values = len(self.definitions)
        self._configure_confirm()

    def _configure_confirm(self) -> None:
        self.confirm.disabled = not self.selected_user_ids or not self.selected_keys

    def _disable_controls(self) -> None:
        for child in self.children:
            child.disabled = True


class AchievementRevokeView(discord.ui.View):
    def __init__(
        self,
        cog: NHMisc,
        opener_id: int,
        members: tuple[Any, ...],
        definitions: tuple[AchievementDefinition, ...],
    ) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.opener_id = opener_id
        self.members = members
        self.definitions = definitions
        self.selected_keys: set[str] = set()
        self._confirming = False
        self.message: discord.Message | None = None
        self.achievement_select.options = [
            discord.SelectOption(
                label=definition.display_name[:100],
                value=definition.key,
            )
            for definition in definitions
        ]
        self.achievement_select.max_values = len(definitions)
        self.confirm.disabled = True

    def render_embed(self, *, notice: str | None = None) -> discord.Embed:
        selected = [
            definition
            for definition in self.definitions
            if definition.key in self.selected_keys
        ]
        role_lines = [
            f"{definition.display_name}: <@&{definition.role_id}>"
            for definition in selected
            if definition.role_id is not None
        ]
        lines = [
            discord_text('nhmisc_achievements.achievement_views.recipients'),
            *(f"<@{member.id}>" for member in self.members),
            "",
            discord_text('nhmisc_achievements.achievement_views.achievements_to_revoke'),
            *(definition.display_name for definition in selected),
        ]
        if role_lines:
            lines.extend(("", discord_text('nhmisc_achievements.achievement_views.roles_to_remove'), *role_lines))
        if notice:
            lines.extend(("", notice))
        return discord.Embed(
            title=discord_text('nhmisc_achievements.achievement_views.revoke_achievements'),
            description="\n".join(lines),
            color=discord.Color.orange(),
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.opener_id:
            return True
        await interaction.response.send_message(
            discord_text('nhmisc_achievements.achievement_views.only_the_moderator_who_opened_this_review'),
            ephemeral=True,
        )
        return False

    async def on_timeout(self) -> None:
        if self.message is None:
            return
        try:
            await for_bot(self.cog.bot).run(Priority.REPLY, self.message.delete)
        except discord.HTTPException:
            pass

    @discord.ui.select(
        placeholder=discord_text('nhmisc_achievements.achievement_views.choose_achievements_to_revoke'),
        min_values=0,
        max_values=1,
        row=0,
    )
    async def achievement_select(
        self,
        interaction: discord.Interaction,
        select: discord.ui.Select,
    ) -> None:
        self.selected_keys = set(select.values)
        self.confirm.disabled = not self.selected_keys
        await interaction.response.edit_message(
            embed=self.render_embed(),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.achievement_views.revoke_achievements'),
        style=discord.ButtonStyle.danger,
        row=1,
    )
    async def confirm(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        if self._confirming or self.is_finished():
            await interaction.response.defer()
            return
        self._confirming = True
        try:
            await self.cog._confirm_achievement_revoke(interaction, self)
        finally:
            self._confirming = False

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.achievement_views.cancel'),
        style=discord.ButtonStyle.secondary,
        row=1,
    )
    async def cancel(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        self.stop()
        await interaction.response.defer()
        if self.message is not None:
            try:
                await for_bot(self.cog.bot).run(Priority.REPLY, self.message.delete)
            except discord.HTTPException:
                pass


class GateRevokeView(discord.ui.View):
    def __init__(
        self,
        cog: NHMisc,
        opener_id: int,
        member: discord.Member,
        awards: tuple[Any, ...],
    ) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.opener_id = opener_id
        self.member = member
        self.awards = awards
        self.selected_award_id: int | None = None
        self.message: discord.Message | None = None
        self._configure_select()
        self._configure_actions()

    @property
    def selected_award(self) -> Any | None:
        return next(
            (
                award
                for award in self.awards
                if award.award_id == self.selected_award_id
            ),
            None,
        )

    def render_embed(self, *, notice: str | None = None) -> discord.Embed:
        return self.cog._build_gate_revoke_embed(
            self.awards[0].guild_id,
            self.member,
            self.awards,
            self.selected_award,
            notice=notice,
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.opener_id:
            return True
        await interaction.response.send_message(
            discord_text('nhmisc_achievements.achievement_views.only_the_moderator_who_opened_this_review'),
            ephemeral=True,
        )
        return False

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        if self.message is not None:
            try:
                await for_bot(self.cog.bot).run(Priority.REPLY, self.message.edit, view=self)
            except discord.HTTPException:
                pass

    @discord.ui.select(
        placeholder=discord_text('nhmisc_achievements.achievement_views.choose_a_stargate_to_revoke'),
        min_values=1,
        max_values=1,
        row=0,
    )
    async def gate_select(
        self,
        interaction: discord.Interaction,
        select: discord.ui.Select,
    ) -> None:
        self.selected_award_id = int(select.values[0])
        self._configure_select()
        self._configure_actions()
        await interaction.response.edit_message(
            embed=self.render_embed(),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.achievement_views.shift_to_fill_gap'),
        style=discord.ButtonStyle.danger,
        row=1,
    )
    async def shift(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        await self.cog._confirm_gate_revoke(interaction, self, compact=True)

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.achievement_views.leave_gap'),
        style=discord.ButtonStyle.danger,
        row=1,
    )
    async def leave_gap(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        await self.cog._confirm_gate_revoke(interaction, self, compact=False)

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.achievement_views.cancel'),
        style=discord.ButtonStyle.secondary,
        row=1,
    )
    async def cancel(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        self.stop()
        await interaction.response.defer()
        await interaction.delete_original_response()

    def _configure_select(self) -> None:
        self.gate_select.options = [
            discord.SelectOption(
                label=discord_text('nhmisc_achievements.achievement_views.stargate', ordinal=award.ordinal),
                value=str(award.award_id),
                description=(
                    discord_text('nhmisc_achievements.achievement_views.proof_stored')
                    if award.source_channel_id is not None
                    and award.source_message_id is not None
                    else discord_text('nhmisc_achievements.achievement_views.no_proof_stored')
                ),
                default=award.award_id == self.selected_award_id,
            )
            for award in self.awards
        ]

    def _configure_actions(self) -> None:
        for action in (self.shift, self.leave_gap):
            if action in self.children:
                self.remove_item(action)
        selected = self.selected_award
        if selected is None:
            return
        latest_ordinal = max(int(award.ordinal) for award in self.awards)
        if selected.ordinal == latest_ordinal:
            self.shift.label = discord_text('nhmisc_achievements.achievement_views.revoke_stargate', ordinal=selected.ordinal)
        else:
            self.shift.label = discord_text('nhmisc_achievements.achievement_views.shift_to_fill_gap')
        self.add_item(self.shift)
        if selected.ordinal != latest_ordinal:
            self.add_item(self.leave_gap)


class AchievementRoleBindView(discord.ui.View):
    def __init__(
        self,
        cog: NHMisc,
        opener_id: int,
        role: discord.Role,
        holder_ids: tuple[int, ...],
        definitions: tuple[AchievementDefinition, ...],
    ) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.opener_id = opener_id
        self.role = role
        self.holder_ids = holder_ids
        self.definitions = definitions
        self.selected_key: str | None = None
        self.message: discord.Message | None = None
        self.achievement_select.options = [
            discord.SelectOption(
                label=definition.display_name[:100],
                value=definition.key,
            )
            for definition in definitions
        ]
        self.confirm.disabled = True

    def render_embed(self, *, notice: str | None = None) -> discord.Embed:
        selected = next(
            (
                definition.display_name
                for definition in self.definitions
                if definition.key == self.selected_key
            ),
            discord_text('nhmisc_achievements.achievement_views.select_an_achievement'),
        )
        embed = discord.Embed(title=discord_text('nhmisc_achievements.achievement_views.bind_achievement_role'))
        embed.add_field(name=discord_text('nhmisc_achievements.achievement_views.achievement'), value=selected, inline=False)
        embed.add_field(name=discord_text('nhmisc_achievements.achievement_views.discord_role'), value=self.role.mention, inline=False)
        embed.add_field(
            name=discord_text('nhmisc_achievements.achievement_views.current_role_holders'),
            value=str(len(self.holder_ids)),
            inline=False,
        )
        embed.add_field(
            name=discord_text('nhmisc_achievements.achievement_views.achievements_to_import_without_proof'),
            value=str(len(self.holder_ids)),
            inline=False,
        )
        if notice:
            embed.description = notice
        return embed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.opener_id:
            return True
        await interaction.response.send_message(
            discord_text('nhmisc_achievements.achievement_views.only_the_moderator_who_opened_this_can'),
            ephemeral=True,
        )
        return False

    async def on_timeout(self) -> None:
        self.achievement_select.disabled = True
        self.confirm.disabled = True
        self.cancel.disabled = True
        if self.message is not None:
            try:
                await for_bot(self.cog.bot).run(Priority.REPLY, self.message.edit, view=self)
            except discord.HTTPException:
                pass
    @discord.ui.select(placeholder=discord_text('nhmisc_achievements.achievement_views.select_achievement'), min_values=1, max_values=1)
    async def achievement_select(
        self,
        interaction: discord.Interaction,
        select: discord.ui.Select,
    ) -> None:
        self.selected_key = select.values[0]
        self.confirm.disabled = False
        await interaction.response.edit_message(embed=self.render_embed(), view=self)

    @discord.ui.button(label=discord_text('nhmisc_achievements.achievement_views.confirm'), style=discord.ButtonStyle.success, row=1)
    async def confirm(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        await self.cog._confirm_achievement_role_bind(interaction, self)

    @discord.ui.button(label=discord_text('nhmisc_achievements.achievement_views.cancel'), style=discord.ButtonStyle.secondary, row=1)
    async def cancel(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        self.stop()
        await interaction.response.defer()
        if self.message is not None:
            try:
                await for_bot(self.cog.bot).run(Priority.REPLY, self.message.delete)
            except discord.HTTPException:
                pass


class AchievementRoleReplaceView(discord.ui.View):
    def __init__(
        self,
        cog: NHMisc,
        opener_id: int,
        definition: AchievementDefinition,
        old_role: discord.Role,
        new_role: discord.Role,
        *,
        stored_holder_ids: tuple[int, ...],
        old_holder_ids: tuple[int, ...],
        new_holder_ids: tuple[int, ...],
    ) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.opener_id = opener_id
        self.definition = definition
        self.old_role = old_role
        self.new_role = new_role
        self.stored_holder_ids = stored_holder_ids
        self.old_holder_ids = old_holder_ids
        self.new_holder_ids = new_holder_ids
        self.message: discord.Message | None = None

    def render_embed(self, *, notice: str | None = None) -> discord.Embed:
        imported_count = len(
            (set(self.old_holder_ids) | set(self.new_holder_ids))
            - set(self.stored_holder_ids)
        )
        embed = discord.Embed(
            title=discord_text('nhmisc_achievements.achievement_views.replace_achievement_role'),
            description=(
                discord_text('nhmisc_achievements.achievement_views.choose_whether_members_keep_the_old_role')
            ),
            color=discord.Color.orange(),
        )
        embed.add_field(
            name=discord_text('nhmisc_achievements.achievement_views.achievement'),
            value=f"{self.definition.display_name} (`{self.definition.key}`)",
            inline=False,
        )
        embed.add_field(name=discord_text('nhmisc_achievements.achievement_views.old_role'), value=self.old_role.mention, inline=True)
        embed.add_field(name=discord_text('nhmisc_achievements.achievement_views.new_role'), value=self.new_role.mention, inline=True)
        embed.add_field(
            name=discord_text('nhmisc_achievements.achievement_views.stored_achievement_holders'),
            value=str(len(self.stored_holder_ids)),
            inline=True,
        )
        embed.add_field(
            name=discord_text('nhmisc_achievements.achievement_views.current_old_role_holders'),
            value=str(len(self.old_holder_ids)),
            inline=True,
        )
        embed.add_field(
            name=discord_text('nhmisc_achievements.achievement_views.current_new_role_holders'),
            value=str(len(self.new_holder_ids)),
            inline=True,
        )
        embed.add_field(
            name=discord_text('nhmisc_achievements.achievement_views.achievements_to_import_without_proof'),
            value=str(imported_count),
            inline=True,
        )
        if notice:
            embed.add_field(name=discord_text('nhmisc_achievements.achievement_views.cannot_replace'), value=notice, inline=False)
        return embed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.opener_id:
            return True
        await interaction.response.send_message(
            discord_text('nhmisc_achievements.achievement_views.only_the_moderator_who_opened_this_review'),
            ephemeral=True,
        )
        return False

    async def on_timeout(self) -> None:
        self.replacement_mode.disabled = True
        self.cancel.disabled = True
        if self.message is not None:
            try:
                await for_bot(self.cog.bot).run(Priority.REPLY, self.message.edit, view=self)
            except discord.HTTPException:
                pass

    @discord.ui.select(
        placeholder=discord_text('nhmisc_achievements.achievement_views.choose_replacement_behavior'),
        min_values=1,
        max_values=1,
        options=(
            discord.SelectOption(
                label=discord_text('nhmisc_achievements.achievement_views.move_members_to_the_new_role'),
                value="move",
                description=discord_text('nhmisc_achievements.achievement_views.remove_the_old_role_from_its_current'),
            ),
            discord.SelectOption(
                label=discord_text('nhmisc_achievements.achievement_views.keep_the_old_role_on_members'),
                value="keep",
                description=discord_text('nhmisc_achievements.achievement_views.leave_the_old_role_assigned_but_stop'),
            ),
        ),
    )
    async def replacement_mode(
        self,
        interaction: discord.Interaction,
        select: discord.ui.Select,
    ) -> None:
        await self.cog._confirm_achievement_role_replace(
            interaction,
            self,
            remove_old=select.values[0] == "move",
        )

    @discord.ui.button(label=discord_text('nhmisc_achievements.achievement_views.cancel'), style=discord.ButtonStyle.secondary, row=1)
    async def cancel(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        self.stop()
        await interaction.response.edit_message(
            content=discord_text('nhmisc_achievements.achievement_views.achievement_role_replacement_cancelled'),
            embed=None,
            view=None,
        )


class AchievementDeleteView(discord.ui.View):
    def __init__(
        self,
        cog: NHMisc,
        opener_id: int,
        preview: AchievementDeletionPreview,
    ) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.opener_id = opener_id
        self.preview = preview
        self.message: discord.Message | None = None

    def render_embed(self, *, notice: str | None = None) -> discord.Embed:
        embed = discord.Embed(
            title=discord_text('nhmisc_achievements.achievement_views.delete_achievement'),
            description=(
                discord_text('nhmisc_achievements.achievement_views.this_permanently_deletes_the_achievement_and_every')
            ),
            color=discord.Color.red(),
        )
        embed.add_field(
            name=discord_text('nhmisc_achievements.achievement_views.achievement'),
            value=self.preview.definition.display_name,
            inline=False,
        )
        embed.add_field(
            name=discord_text('nhmisc_achievements.achievement_views.key'),
            value=f"`{self.preview.definition.key}`",
            inline=False,
        )
        embed.add_field(
            name=discord_text('nhmisc_achievements.achievement_views.stored_awards'),
            value=str(self.preview.award_count),
            inline=False,
        )
        if notice:
            embed.add_field(name=discord_text('nhmisc_achievements.achievement_views.cannot_delete'), value=notice, inline=False)
        return embed

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.opener_id:
            return True
        await interaction.response.send_message(
            discord_text('nhmisc_achievements.achievement_views.only_the_moderator_who_opened_this_review'),
            ephemeral=True,
        )
        return False

    async def on_timeout(self) -> None:
        self.confirm.disabled = True
        self.cancel.disabled = True
        if self.message is not None:
            try:
                await for_bot(self.cog.bot).run(Priority.REPLY, self.message.edit, view=self)
            except discord.HTTPException:
                pass

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.achievement_views.delete_achievement'),
        style=discord.ButtonStyle.danger,
    )
    async def confirm(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        await self.cog._confirm_achievement_delete(interaction, self)

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.achievement_views.cancel'),
        style=discord.ButtonStyle.secondary,
    )
    async def cancel(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        self.stop()
        await interaction.response.edit_message(
            content=discord_text('nhmisc_achievements.achievement_views.achievement_deletion_cancelled'),
            embed=None,
            view=None,
        )


class _GateProofSelect(discord.ui.Select):
    def __init__(
        self,
        proof_view: GateProofView,
        candidate: Any,
        *,
        row: int,
    ) -> None:
        self.proof_view = proof_view
        self.user_id = candidate.member.id
        selected = proof_view.assignments[self.user_id]
        display_name = candidate.member.display_name
        if candidate.missing_ordinals:
            options = [
                discord.SelectOption(
                    label=discord_text("nhmisc_achievements.achievement_views.skip_proof_option", display_name=display_name)[:100],
                    value="none",
                    default=selected is None,
                ),
                *(
                    discord.SelectOption(
                        label=discord_text("nhmisc_achievements.achievement_views.gate_proof_option", display_name=display_name, ordinal=ordinal)[:100],
                        value=str(ordinal),
                        default=selected == ordinal,
                    )
                    for ordinal in candidate.missing_ordinals
                ),
            ]
            disabled = False
        else:
            options = [
                discord.SelectOption(
                    label=discord_text("nhmisc_achievements.achievement_views.no_missing_proofs_option", display_name=display_name)[:100],
                    value="none",
                    default=True,
                )
            ]
            disabled = True
        super().__init__(
            placeholder=display_name[:100],
            min_values=1,
            max_values=1,
            options=options,
            disabled=disabled,
            row=row,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        value = self.values[0]
        self.proof_view.assignments[self.user_id] = (
            None if value == "none" else int(value)
        )
        self.proof_view._configure_page()
        await interaction.response.edit_message(
            embed=self.proof_view.render_embed(),
            view=self.proof_view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class GateProofView(discord.ui.View):
    PAGE_SIZE = 4

    def __init__(
        self,
        cog: NHMisc,
        source_message: discord.Message,
        opener_id: int,
        candidates: tuple[Any, ...],
    ) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.source_message = source_message
        self.opener_id = opener_id
        self.candidates = candidates
        self.assignments: dict[int, int | None] = {
            candidate.member.id: None for candidate in candidates
        }
        self.page_index = 0
        self.reviewing = False
        self.message: discord.Message | None = None
        self._user_selects: list[_GateProofSelect] = []
        self._configure_page()

    @property
    def candidate_ids(self) -> tuple[int, ...]:
        return tuple(candidate.member.id for candidate in self.candidates)

    @property
    def selected_assignments(self) -> dict[int, int]:
        return {
            user_id: ordinal
            for user_id, ordinal in self.assignments.items()
            if ordinal is not None
        }

    @property
    def page_count(self) -> int:
        return max(1, (len(self.candidates) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)

    def render_embed(self, *, notice: str | None = None) -> discord.Embed:
        if self.reviewing:
            assignments = self.selected_assignments
            selection_lines = [
                discord_text('nhmisc_achievements.achievement_views.gate', user_id=user_id, ordinal=ordinal)
                for user_id, ordinal in assignments.items()
            ] or [discord_text('nhmisc_achievements.achievement_views.no_proofs_selected')]
            description = [
                discord_text('nhmisc_achievements.achievement_views.source_open_message', jump_url=self.source_message.jump_url),
                "",
                discord_text('nhmisc_achievements.achievement_views.proofs_to_attach'),
                *selection_lines,
            ]
        else:
            start = self.page_index * self.PAGE_SIZE
            page_candidates = self.candidates[start : start + self.PAGE_SIZE]
            selection_lines = []
            for candidate in page_candidates:
                ordinal = self.assignments[candidate.member.id]
                if not candidate.missing_ordinals:
                    selection = discord_text('nhmisc_achievements.achievement_views.no_gate_proofs_missing')
                elif ordinal is None:
                    selection = discord_text('nhmisc_achievements.achievement_views.don_t_add_proof')
                else:
                    selection = discord_text('nhmisc_achievements.achievement_views.gate_2', ordinal=ordinal)
                selection_lines.append(f"<@{candidate.member.id}>: {selection}")
            description = [
                discord_text('nhmisc_achievements.achievement_views.source_open_message', jump_url=self.source_message.jump_url),
                discord_text(
                    'nhmisc_achievements.achievement_views.page',
                    page_index=self.page_index + 1,
                    page_count=self.page_count,
                ),
                "",
                *selection_lines,
            ]
        if notice:
            description.extend(("", notice))
        return discord.Embed(
            title=discord_text('nhmisc_achievements.achievement_views.add_gate_proof'),
            description="\n".join(description),
            color=discord.Color.blue(),
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.opener_id:
            return True
        await interaction.response.send_message(
            discord_text('nhmisc_achievements.achievement_views.only_the_moderator_who_opened_this_review'),
            ephemeral=True,
        )
        return False

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        if self.message is not None:
            try:
                await for_bot(self.cog.bot).run(Priority.REPLY, self.message.edit, view=self)
            except discord.HTTPException:
                pass

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.achievement_views.previous'),
        style=discord.ButtonStyle.secondary,
        row=4,
    )
    async def previous(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        if self.reviewing:
            self.reviewing = False
        else:
            self.page_index -= 1
        self._configure_page()
        await interaction.response.edit_message(
            embed=self.render_embed(),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.achievement_views.next'),
        style=discord.ButtonStyle.secondary,
        row=4,
    )
    async def next(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        self.page_index += 1
        self._configure_page()
        await interaction.response.edit_message(
            embed=self.render_embed(),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.achievement_views.review'),
        style=discord.ButtonStyle.primary,
        row=4,
    )
    async def review(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        if self.reviewing:
            await self.cog._confirm_gate_proofs(interaction, self)
            return
        self.reviewing = True
        self._configure_page()
        await interaction.response.edit_message(
            embed=self.render_embed(),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.achievement_views.cancel'),
        style=discord.ButtonStyle.danger,
        row=4,
    )
    async def cancel(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        self.stop()
        await interaction.response.edit_message(
            content=discord_text('nhmisc_achievements.achievement_views.gate_proof_attachment_cancelled'),
            embed=None,
            view=None,
        )

    def _configure_page(self) -> None:
        for select in self._user_selects:
            self.remove_item(select)
        self._user_selects.clear()
        if not self.reviewing:
            start = self.page_index * self.PAGE_SIZE
            for row, candidate in enumerate(
                self.candidates[start : start + self.PAGE_SIZE]
            ):
                select = _GateProofSelect(self, candidate, row=row)
                self._user_selects.append(select)
                self.add_item(select)
        self._configure_controls()

    def _configure_controls(self) -> None:
        self.previous.label = discord_text('nhmisc_achievements.achievement_views.back') if self.reviewing else discord_text('nhmisc_achievements.achievement_views.previous')
        self.previous.disabled = not self.reviewing and self.page_index == 0
        self.next.disabled = self.reviewing or self.page_index >= self.page_count - 1
        self.review.label = discord_text('nhmisc_achievements.achievement_views.attach_proofs') if self.reviewing else discord_text('nhmisc_achievements.achievement_views.review')
        self.review.style = (
            discord.ButtonStyle.green
            if self.reviewing
            else discord.ButtonStyle.primary
        )
        self.review.disabled = not self.selected_assignments


class GateProofBatchFallbackView(discord.ui.View):
    def __init__(
        self,
        cog: NHMisc,
        source_message: discord.Message,
        opener_id: int,
        error_message: str,
    ) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.source_message = source_message
        self.opener_id = opener_id
        self.error_message = error_message
        self.message: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.opener_id:
            return True
        await interaction.response.send_message(
            discord_text('nhmisc_achievements.achievement_views.only_the_moderator_who_opened_this_review'),
            ephemeral=True,
        )
        return False

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        if self.message is not None:
            try:
                await for_bot(self.cog.bot).run(Priority.REPLY, self.message.edit, view=self)
            except discord.HTTPException:
                pass

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.achievement_views.use_normal_gate_proof'),
        style=discord.ButtonStyle.primary,
    )
    async def use_normal(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        await self.cog._open_normal_gate_proof_fallback(interaction, self)

    @discord.ui.button(label=discord_text('nhmisc_achievements.achievement_views.cancel'), style=discord.ButtonStyle.danger)
    async def cancel(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        self.stop()
        await interaction.response.edit_message(
            content=discord_text('nhmisc_achievements.achievement_views.gate_proof_attachment_cancelled'),
            embed=None,
            view=None,
        )


class GateProofBatchView(discord.ui.View):
    def __init__(
        self,
        cog: NHMisc,
        source_message: discord.Message,
        opener_id: int,
        members: dict[int, discord.Member],
        entries: tuple[Any, ...],
        *,
        existing_proofs: dict[tuple[int, int], Any],
    ) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.source_message = source_message
        self.opener_id = opener_id
        self.members = members
        self.entries = entries
        self.existing_proofs = existing_proofs
        self.message: discord.Message | None = None
        if existing_proofs:
            self.attach.label = discord_text('nhmisc_achievements.achievement_views.replace_and_add_all')
            self.add_missing.disabled = all(
                (entry.user_id, entry.ordinal) in existing_proofs
                for entry in entries
            )
        else:
            self.remove_item(self.add_missing)

    def render_embed(self, *, notice: str | None = None) -> discord.Embed:
        proof_lines: list[str] = []
        replacement_lines: list[str] = []
        for entry in self.entries:
            key = (entry.user_id, entry.ordinal)
            target = (
                replacement_lines if key in self.existing_proofs else proof_lines
            )
            player_prefix = discord_text('nhmisc_achievements.achievement_views.gate_3', user_id=entry.user_id, ordinal=entry.ordinal)
            existing = self.existing_proofs.get(key)
            if existing is None:
                target.append(discord_text(
                    'nhmisc_achievements.achievement_views.open_proof',
                    player_prefix=player_prefix,
                    jump_url=entry.jump_url,
                ))
                continue
            guild_id = self.source_message.guild.id
            current_url = (
                "https://discord.com/channels/"
                f"{guild_id}/{existing.source_channel_id}/"
                f"{existing.source_message_id}"
            )
            target.append(
                discord_text(
                    'nhmisc_achievements.achievement_views.current_proof_new_proof',
                    player_prefix=player_prefix,
                    current_url=current_url,
                    jump_url=entry.jump_url,
                )
            )
        description = [
            discord_text('nhmisc_achievements.achievement_views.this_only_attaches_proofs_to_existing_gates'),
            "",
            discord_text(
                'nhmisc_achievements.achievement_views.players',
                value=', '.join(f'<@{member_id}>' for member_id in self.members),
            ),
            discord_text('nhmisc_achievements.achievement_views.request_open_message', jump_url=self.source_message.jump_url),
        ]
        if replacement_lines:
            description.extend(
                (
                    "",
                    discord_text('nhmisc_achievements.achievement_views.choose_whether_to_replace_existing_proofs_and'),
                )
            )
        if replacement_lines:
            description.extend(("", discord_text('nhmisc_achievements.achievement_views.proofs_to_replace'), *replacement_lines))
        if proof_lines:
            description.extend(("", discord_text('nhmisc_achievements.achievement_views.proofs_to_attach'), *proof_lines))
        if notice:
            description.extend(("", notice))
        return discord.Embed(
            title=discord_text('nhmisc_achievements.achievement_views.batch_gate_proof_import_detected'),
            description="\n".join(description),
            color=discord.Color.blue(),
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.opener_id:
            return True
        await interaction.response.send_message(
            discord_text('nhmisc_achievements.achievement_views.only_the_moderator_who_opened_this_review'),
            ephemeral=True,
        )
        return False

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        if self.message is not None:
            try:
                await for_bot(self.cog.bot).run(Priority.REPLY, self.message.edit, view=self)
            except discord.HTTPException:
                pass

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.achievement_views.attach_proofs'),
        style=discord.ButtonStyle.green,
    )
    async def attach(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        await self.cog._confirm_gate_proof_batch(
            interaction,
            self,
            replace_existing=bool(self.existing_proofs),
        )

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.achievement_views.add_missing_only'),
        style=discord.ButtonStyle.primary,
    )
    async def add_missing(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        await self.cog._confirm_gate_proof_batch(
            interaction,
            self,
            replace_existing=False,
        )

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.achievement_views.cancel'),
        style=discord.ButtonStyle.danger,
    )
    async def cancel(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        self.stop()
        await interaction.response.edit_message(
            content=discord_text('nhmisc_achievements.achievement_views.gate_proof_batch_cancelled'),
            embed=None,
            view=None,
        )


class AchievementActionsView(discord.ui.View):
    def __init__(self, cog: NHMisc, opener_id: int, source_message: discord.Message) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.opener_id = opener_id
        self.source_message = source_message

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.opener_id and interaction.permissions.manage_messages:
            return True
        await interaction.response.send_message(discord_text('nhmisc_achievements.achievement_views.only_the_moderator_who_opened_this_menu'), ephemeral=True)
        return False

    @discord.ui.button(label=discord_text('nhmisc_achievements.achievement_views.increment_gate_roles'), style=discord.ButtonStyle.primary, row=0)
    async def increment(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._gate_increment_context_action(interaction, self.source_message)

    @discord.ui.button(label=discord_text('nhmisc_achievements.achievement_views.grant_achievements'), style=discord.ButtonStyle.secondary, row=0)
    async def grant(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._grant_achievements_context_action(interaction, self.source_message)

    @discord.ui.button(label=discord_text('nhmisc_achievements.achievement_views.add_gate_proof'), style=discord.ButtonStyle.secondary, row=1)
    async def add_proof(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._add_gate_proof_context_action(interaction, self.source_message)

    @discord.ui.button(label=discord_text('nhmisc_achievements.achievement_views.restore_historical_gates'), style=discord.ButtonStyle.secondary, row=1)
    async def restore(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self.cog._restore_historical_gates_action(interaction, self.source_message)


class HistoricalGateRestoreView(discord.ui.View):
    def __init__(self, cog, opener_id, source_message, reviews, skipped):
        super().__init__(timeout=300)
        self.cog = cog
        self.opener_id = opener_id
        self.source_message = source_message
        self.reviewed_content = source_message.content
        self.reviews = reviews
        self.skipped = skipped
        self.submitted = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.opener_id and interaction.permissions.manage_messages:
            return True
        await interaction.response.send_message(discord_text('nhmisc_achievements.achievement_views.only_the_reviewing_moderator_can_confirm'), ephemeral=True)
        return False

    @discord.ui.button(label=discord_text('nhmisc_achievements.achievement_views.restore_historical_gates'), style=discord.ButtonStyle.green)
    async def confirm(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        if self.submitted:
            await interaction.response.send_message(discord_text('nhmisc_achievements.achievement_views.this_review_was_already_submitted'), ephemeral=True)
            return
        self.submitted = True
        self.stop()
        await self.cog._confirm_historical_gates(interaction, self)

    @discord.ui.button(label=discord_text('nhmisc_achievements.achievement_views.cancel'), style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        self.stop()
        await interaction.response.edit_message(content=discord_text('nhmisc_achievements.achievement_views.restoration_cancelled'), attachments=[], view=None)
