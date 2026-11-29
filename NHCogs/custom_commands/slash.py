from __future__ import annotations

import asyncio
from functools import partial

import discord

CATALOG_PAGE_SIZE = 20
MATCH_PAGE_SIZE = 6


def preview_line(name, preview, *, budget):
    label = discord.utils.escape_markdown(name)
    text = discord.utils.escape_markdown(preview)
    line = f"**{label}** · {text}"
    if len(line.encode("utf-16-le")) <= budget * 2:
        return line
    return line.encode("utf-16-le")[: (budget - 1) * 2].decode("utf-16-le", errors="ignore") + "…"


class CatalogSearch(discord.ui.Modal):
    def __init__(self, results):
        super().__init__(title="Search custom commands")
        self.results = results
        self.term = discord.ui.TextInput(label="Name or response text", default=results.query, max_length=100)
        self.add_item(self.term)

    async def on_submit(self, interaction):
        if await self.results.interaction_check(interaction):
            await self.results.turn(interaction, page=0, query=self.term.value.strip())

    async def on_error(self, interaction, error):
        await self.results.cog.cc_error(interaction, error)


class CommandResults(discord.ui.LayoutView):
    """Private, paged results. Resolve a selected name again at click time."""

    def __init__(self, cog, origin, query, entries, arguments, *, page=0, catalog=False):
        super().__init__(timeout=180)
        self.cog = cog
        self.origin = origin
        self.message_interaction = origin
        self.lock = asyncio.Lock()
        self.query = query
        self.catalog = catalog
        self.arguments = arguments
        size = CATALOG_PAGE_SIZE if catalog else MATCH_PAGE_SIZE
        pages = max(1, (len(entries) + size - 1) // size)
        page = min(page, pages - 1)
        visible = entries[page * size:(page + 1) * size]
        heading = f"**Custom commands** · {len(entries)} results · {page + 1}/{pages}"
        if catalog and query:
            heading += f"\nSearch: {discord.utils.escape_markdown(query)}"
        self.add_item(discord.ui.TextDisplay(heading if entries else heading + "\nNo matching custom commands."))
        if catalog and visible:
            budget = (4000 - len(heading.encode("utf-16-le")) // 2 - len(visible)) // len(visible)
            lines = [preview_line(name, preview, budget=budget) for name, preview in visible]
            self.add_item(discord.ui.TextDisplay("\n".join(lines)))
            self.select = discord.ui.Select(
                placeholder="Run a command from this page",
                options=[discord.SelectOption(label=name, value=name) for name, _ in visible],
            )
            self.select.callback = self.run_selected
            row = discord.ui.ActionRow()
            row.add_item(self.select)
            self.add_item(row)
        elif not catalog:
            for name, preview in visible:
                button = discord.ui.Button(label="Use", style=discord.ButtonStyle.primary)
                button.callback = partial(self.use, name=name)
                self.add_item(discord.ui.Section(preview_line(name, preview, budget=500), accessory=button))
        if pages > 1 or catalog:
            navigation = discord.ui.ActionRow()
            if pages > 1:
                for label, target in (("Previous", page - 1), ("Next", page + 1)):
                    button = discord.ui.Button(label=label, disabled=not 0 <= target < pages)
                    button.callback = partial(self.turn, page=target)
                    navigation.add_item(button)
            if catalog:
                search = discord.ui.Button(label="Search", style=discord.ButtonStyle.primary)
                search.callback = self.search
                navigation.add_item(search)
                if query:
                    clear = discord.ui.Button(label="Clear search")
                    clear.callback = partial(self.turn, page=0, query="")
                    navigation.add_item(clear)
            self.add_item(navigation)

    async def interaction_check(self, interaction):
        if interaction.user.id != self.origin.user.id:
            await interaction.response.send_message("These results belong to another user.", ephemeral=True)
            return False
        if not await self.cog.bot.tree.interaction_check(interaction):
            return False
        return await self.cog.cc_available(interaction)

    async def search(self, interaction):
        await interaction.response.send_modal(CatalogSearch(self))

    async def run_selected(self, interaction):
        await self.use(interaction, name=self.select.values[0])

    async def turn(self, interaction, *, page, query=None):
        await interaction.response.defer()
        async with self.lock:
            if self.is_finished():
                return
            query = self.query if query is None else query
            entries = await self.cog.cc_entries(interaction, query, catalog=self.catalog)
            view = CommandResults(self.cog, self.origin, query, entries, self.arguments, page=page, catalog=self.catalog)
            view.message_interaction = interaction
            await interaction.edit_original_response(view=view, allowed_mentions=discord.AllowedMentions.none())
            self.message_interaction = None
            self.stop()

    async def use(self, interaction, *, name):
        await interaction.response.defer()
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
