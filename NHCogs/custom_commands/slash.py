from __future__ import annotations

import asyncio
from functools import partial

import discord

PAGE_SIZE = 6


class CommandResults(discord.ui.LayoutView):
    """Private, paged results. Resolve a selected name again at click time."""

    def __init__(self, cog, origin, query, names, arguments, *, page=0):
        super().__init__(timeout=180)
        self.cog = cog
        self.origin = origin
        self.message_interaction = origin
        self.lock = asyncio.Lock()
        self.query = query
        self.arguments = arguments
        pages = (len(names) + PAGE_SIZE - 1) // PAGE_SIZE
        page = min(page, pages - 1)
        self.add_item(discord.ui.TextDisplay(f"**Custom commands** · {len(names)} results · {page + 1}/{pages}"))
        for name in names[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
            button = discord.ui.Button(label="Use", style=discord.ButtonStyle.primary)
            button.callback = partial(self.use, name=name)
            self.add_item(discord.ui.Section(discord.utils.escape_markdown(name), accessory=button))
        if pages > 1:
            navigation = discord.ui.ActionRow()
            for label, target in (("Previous", page - 1), ("Next", page + 1)):
                button = discord.ui.Button(label=label, disabled=not 0 <= target < pages)
                button.callback = partial(self.turn, page=target)
                navigation.add_item(button)
            self.add_item(navigation)

    async def interaction_check(self, interaction):
        if interaction.user.id != self.origin.user.id:
            await interaction.response.send_message("These results belong to another user.", ephemeral=True)
            return False
        if not await self.cog.bot.tree.interaction_check(interaction):
            return False
        await interaction.response.defer()
        return await self.cog.cc_available(interaction)

    async def turn(self, interaction, *, page):
        async with self.lock:
            if self.is_finished():
                return
            names = await self.cog.cc_names(interaction, self.query)
            if names:
                view = CommandResults(self.cog, self.origin, self.query, names, self.arguments, page=page)
                view.message_interaction = interaction
            else:
                view = discord.ui.LayoutView()
                view.add_item(discord.ui.TextDisplay("No matching custom commands."))
            await interaction.edit_original_response(view=view, allowed_mentions=discord.AllowedMentions.none())
            self.message_interaction = None
            self.stop()

    async def use(self, interaction, *, name):
        async with self.lock:
            if self.is_finished():
                return
            self.stop()
            self.message_interaction = None
        cleanup = asyncio.create_task(self.cog.remove_cc_message(interaction))
        try:
            command = await self.cog.cc_lookup(interaction, name)
            if command is None:
                await interaction.followup.send("No matching custom command.", ephemeral=True)
            else:
                await self.cog.run_cc(interaction, self.origin, command, self.arguments)
        finally:
            await cleanup

    async def on_timeout(self):
        async with self.lock:
            if self.message_interaction is not None:
                await self.cog.remove_cc_message(self.message_interaction)

    async def on_error(self, interaction, error, item):
        await self.cog.cc_error(interaction, error)
