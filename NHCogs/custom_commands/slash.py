from __future__ import annotations

import asyncio
from functools import partial

import discord

CATALOG_PAGE_SIZE = 20
MATCH_PAGE_SIZE = 6
STALE_PAGE_MESSAGE = "Open /cc list again because this catalog page has changed or expired"


def clip_markdown(text, budget):
    encoded = text.encode("utf-16-le")
    if len(encoded) <= budget * 2:
        return text
    prefix = encoded[: (budget - 1) * 2].decode("utf-16-le", errors="ignore")
    # Keep a Markdown escape and the character it escapes together
    if (len(prefix) - len(prefix.rstrip("\\"))) % 2:
        prefix = prefix[:-1]
    return prefix + "…"


def preview_line(name, preview, *, budget):
    label = discord.utils.escape_markdown(name)
    text = discord.utils.escape_markdown(preview)
    gap = "\u2003"
    line = f"**{label}**{gap}{text}"
    if len(line.encode("utf-16-le")) <= budget * 2:
        return line
    available = budget - 4 - len(gap)
    label = clip_markdown(label, available - min(24, len(text.encode("utf-16-le")) // 2))
    remaining = available - len(label.encode("utf-16-le")) // 2
    if preview.lower().startswith(("http://", "https://")) and " " not in preview:
        encoded = preview.replace("`", "%60").encode("utf-16-le")
        if len(encoded) > remaining * 2:
            # Keep the destination recognizable without making a shortened URL clickable
            head = (remaining - 3) // 2
            tail = remaining - 3 - head
            prefix = encoded[:2 * head].decode("utf-16-le", errors="ignore")
            suffix = encoded[-2 * tail:].decode("utf-16-le", errors="ignore")
            return f"**{label}**{gap}`{prefix}…{suffix}`"
    return f"**{label}**{gap}{clip_markdown(text, remaining)}"



class CatalogSearch(discord.ui.Modal):
    def __init__(self, results):
        super().__init__(title="Search custom commands", timeout=900)
        self.results = results
        self.term = discord.ui.TextInput(default=results.query, max_length=100, required=False)
        self.add_item(discord.ui.Label(text="Name or response text", component=self.term))

    async def on_submit(self, interaction):
        if await self.results.interaction_check(interaction):
            await self.results.turn(interaction, page=0, query=self.term.value.strip())

    async def on_error(self, interaction, error):
        await self.results.cog.cc_error(interaction, error)


class CommandResults(discord.ui.LayoutView):
    """Private, paged results. Resolve a selected name again at click time."""

    def __init__(self, cog, origin, query, entries, arguments, *, page=0, catalog=False, ping=None):
        super().__init__(timeout=180)
        self.cog = cog
        self.origin = origin
        self.message_interaction = origin
        self.lock = asyncio.Lock()
        self.query = query
        self.catalog = catalog
        self.arguments = arguments
        self.ping = ping
        size = CATALOG_PAGE_SIZE if catalog else MATCH_PAGE_SIZE
        pages = max(1, (len(entries) + size - 1) // size)
        page = min(page, pages - 1)
        visible = entries[page * size:(page + 1) * size]
        heading = f"**Custom commands** · {len(entries)} results · {page + 1}/{pages}"
        if catalog and query:
            heading += f"\nSearch: {discord.utils.escape_markdown(query)}"
        self.add_item(discord.ui.TextDisplay(heading if entries else heading + "\nNo matching custom commands"))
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
                previous = discord.ui.Button(label="Previous", disabled=page == 0)
                previous.callback = partial(self.turn, page=page - 1)
                navigation.add_item(previous)
            if catalog:
                search = discord.ui.Button(label="Search", style=discord.ButtonStyle.primary)
                search.callback = self.search
                navigation.add_item(search)
            if pages > 1:
                next_page = discord.ui.Button(label="Next", disabled=page == pages - 1)
                next_page.callback = partial(self.turn, page=page + 1)
                navigation.add_item(next_page)
            if catalog and query:
                clear = discord.ui.Button(label="Clear search")
                clear.callback = partial(self.turn, page=0, query="")
                navigation.add_item(clear)
            self.add_item(navigation)

    async def interaction_check(self, interaction):
        if interaction.user.id != self.origin.user.id:
            await interaction.response.send_message("These results belong to another user", ephemeral=True)
            return False
        if not await self.cog.bot.tree.interaction_check(interaction):
            return False
        return await self.cog.cc_available(interaction)

    async def page_available(self, interaction):
        if self.is_finished() or self.lock.locked():
            await interaction.response.send_message(STALE_PAGE_MESSAGE, ephemeral=True)
            return False
        return True

    async def search(self, interaction):
        if await self.page_available(interaction):
            await interaction.response.send_modal(CatalogSearch(self))

    async def run_selected(self, interaction):
        await self.use(interaction, name=self.select.values[0])

    async def turn(self, interaction, *, page, query=None):
        if not await self.page_available(interaction):
            return
        async with self.lock:
            await interaction.response.defer()
            query = self.query if query is None else query
            entries = await self.cog.cc_entries(interaction, query, catalog=self.catalog)
            view = CommandResults(self.cog, self.origin, query, entries, self.arguments,
                                  page=page, catalog=self.catalog, ping=self.ping)
            view.message_interaction = interaction
            if self.is_finished():
                await interaction.followup.send(STALE_PAGE_MESSAGE, ephemeral=True)
                return
            # Retire this view before discord.py registers its replacement for the same message
            self.stop()
            self.message_interaction = None
            try:
                await interaction.edit_original_response(view=view, allowed_mentions=discord.AllowedMentions.none())
            except discord.NotFound:
                await interaction.followup.send(STALE_PAGE_MESSAGE, ephemeral=True)
            except discord.HTTPException:
                await self.cog.remove_cc_message(interaction)
                raise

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
                await interaction.followup.send("No matching custom command", ephemeral=True)
            else:
                await self.cog.run_cc(interaction, self.origin, command, self.arguments, self.ping)
        finally:
            await cleanup

    async def on_timeout(self):
        async with self.lock:
            if self.message_interaction is not None:
                await self.cog.remove_cc_message(self.message_interaction)

    async def on_error(self, interaction, error, item):
        await self.cog.cc_error(interaction, error)
