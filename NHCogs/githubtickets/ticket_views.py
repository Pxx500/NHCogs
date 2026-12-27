from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

import discord

from NHCogs.command_reply import send_followup

from . import presentation

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .coordinator import TicketActor, TicketResult
    from .models import AssignedReviewer

TicketAction = Callable[[str, "TicketActor"], Awaitable["TicketResult"]]
ActorFactory = Callable[[discord.Interaction], "TicketActor"]


class TicketControls(discord.ui.View):
    CUSTOM_ID_PREFIX = "githubtickets:"

    @classmethod
    def retire_registered(cls, bot) -> None:
        """Remove message-bound handlers before restoring the selected server's controls."""
        for view in bot.persistent_views:
            if view.children and all(
                (getattr(item, "custom_id", None) or "").startswith(cls.CUSTOM_ID_PREFIX)
                for item in view.children
            ):
                view.stop()

    def __init__(
        self,
        ticket_id: int,
        public_token: str,
        *,
        support,
        guild_id: int,
        claimed: bool,
        actor_factory: ActorFactory,
        claim: TicketAction,
        decline: TicketAction,
        unassign: Callable[..., Awaitable[TicketResult]],
    ) -> None:
        super().__init__(timeout=None)
        self._support = support
        self._guild_id = guild_id
        self.ticket_id = ticket_id
        self.public_token = public_token
        self._actor_factory = actor_factory
        self._unassign = unassign
        actions = [
            (presentation.ASSIGN, "claim", discord.ButtonStyle.primary, claim),
            (presentation.UNASSIGN, "unassign", discord.ButtonStyle.secondary, unassign)
            if claimed else (presentation.DECLINE, "decline", discord.ButtonStyle.secondary, decline),
        ]

        for label, action_name, style, action in actions:
            button = discord.ui.Button(
                label=label,
                style=style,
                custom_id=f"{self.CUSTOM_ID_PREFIX}{public_token}:{action_name}",
            )

            async def callback(interaction, selected_action=action):
                await interaction.response.defer()
                try:
                    actor = self._actor_factory(interaction)
                    result = await selected_action(self.public_token, actor)
                except Exception as error:
                    await self._support.report_operational_error(
                        guild_id=self._guild_id, source="GitHubTickets", action="ticket control", error=error,
                        channel_id=getattr(interaction, "channel_id", None),
                        message_id=getattr(getattr(interaction, "message", None), "id", None),
                    )
                    log.exception("GitHub Tickets control callback failed")
                    await send_followup(
                        interaction,
                        presentation.COULD_NOT_COMPLETE_ACTION,
                        ephemeral=True,
                    )
                    return
                if result.success:
                    return
                if result.unassign_choices:
                    await self._choose_reviewer(interaction, result.unassign_choices)
                else:
                    await send_followup(interaction, result.response, ephemeral=True)

            button.callback = callback
            self.add_item(button)


    async def _choose_reviewer(
        self, interaction: discord.Interaction, choices: tuple[AssignedReviewer, ...]
    ) -> None:
        view = discord.ui.View(timeout=120)
        page = choices[:25]
        options = []
        for reviewer in page:
            member = interaction.guild.get_member(reviewer.user_id) if interaction.guild else None
            name = member.display_name if member else reviewer.github_username
            options.append(discord.SelectOption(
                label=(name or str(reviewer.user_id))[:100],
                description=reviewer.github_username or str(reviewer.user_id),
                value=str(reviewer.user_id),
            ))
        select = discord.ui.Select(placeholder=presentation.SELECT_REVIEWER, options=options)

        async def choose(click: discord.Interaction) -> None:
            await click.response.defer()
            result = await self._unassign(
                self.public_token, self._actor_factory(click), selected_id=int(select.values[0])
            )
            if not result.success:
                await send_followup(click, result.response, ephemeral=True)

        select.callback = choose
        view.add_item(select)
        if len(choices) > len(page):
            more = discord.ui.Button(label=presentation.MORE_REVIEWERS)

            async def next_page(click: discord.Interaction) -> None:
                await click.response.defer()
                await self._choose_reviewer(click, choices[len(page):])

            more.callback = next_page
            view.add_item(more)
        await send_followup(interaction, presentation.SELECT_REVIEWER, view=view, ephemeral=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception, _item) -> None:
        await self._support.report_operational_error(
            guild_id=self._guild_id, source="GitHubTickets", action="ticket control feedback", error=error,
            channel_id=getattr(interaction, "channel_id", None),
        )
