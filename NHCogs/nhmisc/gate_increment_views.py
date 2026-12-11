from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord

from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as discord_text

if TYPE_CHECKING:
    from .nhmisc import NHMisc

WARNING_USER_LIMIT = 25

class GateIncrementReviewView(discord.ui.View):
    def __init__(
        self,
        cog: NHMisc,
        source_message: discord.Message,
        opener_id: int,
        candidates: tuple[Any, ...],
        *,
        custom_achievements: tuple[Any, ...] = (),
        snapshot: Any = None,
        ephemeral: bool,
    ) -> None:
        super().__init__(timeout=300)
        self.cog = cog
        self.source_message = source_message
        self.opener_id = opener_id
        self.ephemeral = ephemeral
        self.message: discord.Message | None = None
        self.candidates = candidates
        self.custom_achievements = custom_achievements
        self.selected_custom_achievement_keys: set[str] = set()
        self.selected_user_ids = {
            candidate.user_id
            for candidate in candidates
            if candidate.target_role_id is not None
        }
        self.solo_gater_enabled = False
        self.replace_snapshot(snapshot)
        self._configure_select()
        self._configure_achievement_select()
        self._configure_solo_toggle()

    @property
    def candidate_ids(self) -> tuple[int, ...]:
        return tuple(candidate.user_id for candidate in self.candidates)

    def replace_candidates(self, candidates: tuple[Any, ...]) -> None:
        previous_candidate_ids = set(self.candidate_ids)
        previous_selected_ids = set(self.selected_user_ids)
        previously_selected = set(self.selected_user_ids)
        self.candidates = candidates
        self.selected_user_ids = {
            candidate.user_id
            for candidate in candidates
            if candidate.target_role_id is not None
            and (
                candidate.user_id in previous_selected_ids
                or candidate.user_id not in previous_candidate_ids
            )
        }
        if self.selected_user_ids != previously_selected:
            self.solo_gater_enabled = False
        self._configure_select()
        self._configure_solo_toggle()

    def replace_custom_achievements(self, achievements: tuple[Any, ...]) -> None:
        self.custom_achievements = achievements
        live_keys = {achievement.key for achievement in achievements}
        self.selected_custom_achievement_keys.intersection_update(live_keys)
        self._configure_achievement_select()

    def replace_snapshot(self, snapshot: Any) -> None:
        self.snapshot = snapshot
        can_retry = snapshot is not None and snapshot.operation.state != "completed"
        if can_retry and self.retry not in self.children:
            self.add_item(self.retry)
        elif not can_retry and self.retry in self.children:
            self.remove_item(self.retry)

    def render_embed(self, *, notice: str | None = None) -> discord.Embed:
        selectable_count = sum(
            candidate.target_role_id is not None for candidate in self.candidates
        )
        lines = [
            discord_text('nhmisc_achievements.gate_increment_views.source_open_message', jump_url=self.source_message.jump_url),
            discord_text(
                'nhmisc_achievements.gate_increment_views.selected_of_users',
                selected_user_ids_count=len(self.selected_user_ids),
                selectable_count=selectable_count,
            ),
            "",
        ]
        for candidate in self.candidates:
            if candidate.target_role_id is None or candidate.user_id not in self.selected_user_ids:
                continue
            lines.extend(self._candidate_lines(candidate))
        if len(self.selected_user_ids) == 1:
            selected = next(
                candidate
                for candidate in self.candidates
                if candidate.user_id in self.selected_user_ids
            )
            if selected.has_solo_gater:
                lines.extend(("", discord_text('nhmisc_achievements.gate_increment_views.solo_gater_already_assigned')))
            elif self.solo_gater_enabled:
                lines.extend(("", discord_text('nhmisc_achievements.gate_increment_views.solo_gater_will_be_assigned')))
        if self.selected_custom_achievement_keys:
            lines.extend(
                (
                    "",
                    discord_text(
                        'nhmisc_achievements.gate_increment_views.achievements_selected',
                        selected_custom_achievement_keys_count=len(self.selected_custom_achievement_keys),
                    ),
                )
            )
        if notice:
            lines.extend(("", notice))
        embed = discord.Embed(
            title=discord_text('nhmisc_achievements.gate_increment_views.gate_increment_review'),
            description="\n".join(lines),
            color=discord.Color.blue(),
        )
        self._add_unavailable_fields(embed)
        return embed

    def _add_unavailable_fields(self, embed: discord.Embed) -> None:
        warnings: dict[str, list[int]] = {}
        for candidate in self.candidates:
            if candidate.target_role_id is not None:
                continue
            if candidate.previous_state == "completed":
                label = discord_text('nhmisc_achievements.gate_increment_views.already_received_a_gate_from_this_message')
            elif candidate.previous_state is not None:
                label = discord_text('nhmisc_achievements.gate_increment_views.unfinished_grants_from_this_message')
            else:
                label = discord_text('nhmisc_achievements.gate_increment_views.maximum_gate_tier')
            warnings.setdefault(label, []).append(candidate.user_id)
        for label, user_ids in warnings.items():
            value = ", ".join(f"<@{user_id}>" for user_id in user_ids[:WARNING_USER_LIMIT])
            if len(user_ids) > WARNING_USER_LIMIT:
                value += discord_text(
                    'nhmisc_achievements.gate_increment_views.and_more',
                    user_ids_count=len(user_ids) - WARNING_USER_LIMIT,
                )
            embed.add_field(name=label, value=value, inline=False)

    @staticmethod
    def _candidate_lines(candidate: Any) -> list[str]:
        current = (
            f"<@&{candidate.current_gate_role_ids[-1]}>"
            if candidate.current_gate_role_ids else discord_text('nhmisc_achievements.gate_increment_views.no_gate')
        )
        lines = [f"<@{candidate.user_id}> {current} → <@&{candidate.target_role_id}>"]
        if candidate.target_ordinal is not None and candidate.target_ordinal != candidate.highest_ordinal + 1:
            lines.append(
                discord_text(
                    'nhmisc_achievements.gate_increment_views.will_fill_missing_stargate_instead_of_adding',
                    target_ordinal=candidate.target_ordinal,
                    highest_ordinal=candidate.highest_ordinal + 1,
                )
            )
        return lines

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.opener_id:
            return True
        await interaction.response.send_message(
            discord_text('nhmisc_achievements.gate_increment_views.only_the_moderator_who_opened_this_review'),
            ephemeral=True,
        )
        return False

    async def on_timeout(self) -> None:
        if self.message is None:
            return
        if not self.ephemeral:
            try:
                await for_bot(self.cog.bot).run(Priority.REPLY, self.message.delete)
                return
            except discord.HTTPException:
                pass
        self._disable_controls()
        try:
            await for_bot(self.cog.bot).run(Priority.REPLY, self.message.edit, view=self)
        except discord.HTTPException:
            pass

    @discord.ui.select(
        placeholder=discord_text('nhmisc_achievements.gate_increment_views.choose_users_to_increment'),
        min_values=0,
        max_values=1,
        row=0,
    )
    async def candidate_select(
        self,
        interaction: discord.Interaction,
        select: discord.ui.Select,
    ) -> None:
        selected_user_ids = {int(value) for value in select.values}
        if selected_user_ids != self.selected_user_ids:
            self.solo_gater_enabled = False
        self.selected_user_ids = selected_user_ids
        self.confirm.disabled = not self.selected_user_ids
        self._configure_solo_toggle()
        await interaction.response.edit_message(
            embed=self.render_embed(),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.select(
        placeholder=discord_text('nhmisc_achievements.gate_increment_views.choose_additional_achievements'),
        min_values=0,
        max_values=1,
        row=1,
    )
    async def achievement_select(
        self,
        interaction: discord.Interaction,
        select: discord.ui.Select,
    ) -> None:
        self.selected_custom_achievement_keys = set(select.values)
        await interaction.response.edit_message(
            embed=self.render_embed(),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.gate_increment_views.confirm_increment'),
        style=discord.ButtonStyle.green,
        row=2,
    )
    async def confirm(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        await self.cog._confirm_gate_increment_review(interaction, self)

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.gate_increment_views.refresh'),
        style=discord.ButtonStyle.secondary,
        row=2,
    )
    async def refresh(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        await self.cog._refresh_gate_increment_review(interaction, self)

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.gate_increment_views.retry_unfinished_users'),
        style=discord.ButtonStyle.primary,
        row=2,
    )
    async def retry(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        await self.cog._resume_gate_increment_review(interaction, self)

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.gate_increment_views.solo_gater'),
        style=discord.ButtonStyle.secondary,
        row=3,
    )
    async def solo_gater(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        self.solo_gater_enabled = not self.solo_gater_enabled
        self._configure_solo_toggle()
        await interaction.response.edit_message(
            embed=self.render_embed(),
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @discord.ui.button(
        label=discord_text('nhmisc_achievements.gate_increment_views.cancel'),
        style=discord.ButtonStyle.danger,
        row=2,
    )
    async def cancel(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button,
    ) -> None:
        self.stop()
        if self.ephemeral:
            await interaction.response.edit_message(
                content=discord_text('nhmisc_achievements.gate_increment_views.gate_increment_cancelled'),
                embed=None,
                view=None,
            )
            return
        await interaction.response.defer()
        if self.message is not None:
            try:
                await for_bot(self.cog.bot).run(Priority.REPLY, self.message.delete)
            except discord.HTTPException:
                pass

    def _configure_select(self) -> None:
        options = []
        for candidate in self.candidates:
            if candidate.target_role_id is None:
                continue
            current = (
                discord_text('nhmisc_achievements.gate_increment_views.gate', current_tier=candidate.current_tier)
                if candidate.current_tier is not None
                else discord_text('nhmisc_achievements.gate_increment_views.no_gate')
            )
            target = discord_text(
                'nhmisc_achievements.gate_increment_views.gate',
                current_tier=candidate.current_tier + 1 if candidate.current_tier else 1,
            )
            options.append(
                discord.SelectOption(
                    label=candidate.display_name[:100],
                    value=str(candidate.user_id),
                    description=f"{current} → {target}"[:100],
                    default=candidate.user_id in self.selected_user_ids,
                )
            )
        if options:
            self.candidate_select.options = options
            self.candidate_select.max_values = len(options)
            self.candidate_select.disabled = False
        else:
            self.candidate_select.options = [
                discord.SelectOption(
                    label=discord_text('nhmisc_achievements.gate_increment_views.no_incrementable_users'),
                    value="none",
                )
            ]
            self.candidate_select.max_values = 1
            self.candidate_select.disabled = True
        self.confirm.disabled = not self.selected_user_ids

    def _configure_solo_toggle(self) -> None:
        if len(self.selected_user_ids) != 1:
            self.solo_gater_enabled = False
            if self.solo_gater in self.children:
                self.remove_item(self.solo_gater)
            return
        selected = next(
            candidate
            for candidate in self.candidates
            if candidate.user_id in self.selected_user_ids
        )
        if self.solo_gater not in self.children:
            self.add_item(self.solo_gater)
        if selected.has_solo_gater:
            self.solo_gater_enabled = False
            self.solo_gater.label = discord_text('nhmisc_achievements.gate_increment_views.solo_gater_already_assigned_2')
            self.solo_gater.disabled = True
            self.solo_gater.style = discord.ButtonStyle.secondary
            return
        self.solo_gater.label = (
            discord_text('nhmisc_achievements.gate_increment_views.solo_gater_2') if self.solo_gater_enabled else discord_text('nhmisc_achievements.gate_increment_views.solo_gater')
        )
        self.solo_gater.disabled = False
        self.solo_gater.style = (
            discord.ButtonStyle.primary
            if self.solo_gater_enabled
            else discord.ButtonStyle.secondary
        )

    def _configure_achievement_select(self) -> None:
        options = [
            discord.SelectOption(
                label=achievement.display_name[:100],
                value=achievement.key,
                default=achievement.key in self.selected_custom_achievement_keys,
            )
            for achievement in self.custom_achievements
        ]
        if options:
            self.achievement_select.options = options
            self.achievement_select.max_values = len(options)
            self.achievement_select.disabled = False
            return
        self.achievement_select.options = [
            discord.SelectOption(
                label=discord_text('nhmisc_achievements.gate_increment_views.no_additional_achievements_available'),
                value="none",
            )
        ]
        self.achievement_select.max_values = 1
        self.achievement_select.disabled = True

    def _disable_controls(self) -> None:
        for child in self.children:
            child.disabled = True
