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
        unassign: TicketAction,
    ) -> None:
        super().__init__(timeout=None)
        self._support = support
        self._guild_id = guild_id
        self.ticket_id = ticket_id
        self.public_token = public_token
        self._actor_factory = actor_factory
        if claimed:
            actions = [
                (presentation.UNASSIGN, "unassign", discord.ButtonStyle.secondary, unassign),
            ]
        else:
            actions = [
                (presentation.ASSIGN, "claim", discord.ButtonStyle.primary, claim),
                (presentation.DECLINE, "decline", discord.ButtonStyle.secondary, decline),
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
                await send_followup(interaction, result.response, ephemeral=True)

            button.callback = callback
            self.add_item(button)


    async def on_error(self, interaction: discord.Interaction, error: Exception, _item) -> None:
        await self._support.report_operational_error(
            guild_id=self._guild_id, source="GitHubTickets", action="ticket control feedback", error=error,
            channel_id=getattr(interaction, "channel_id", None),
        )
