from __future__ import annotations

import asyncio
from functools import partial
from itertools import chain

import discord

from NHCogs.command_reply import INTERACTIVE_VIEW_TIMEOUT_SECONDS, send_followup
from NHCogs.messages import message as msg

from .catalog import PREVIEW_LENGTH
from .preview import preview_links

CATALOG_PAGE_SIZE = 20
MATCH_PAGE_SIZE = 6
STALE_PAGE_MESSAGE = msg("custom_commands.slash.stale_page")


def clip_markdown(text, budget):
    encoded = text.encode("utf-16-le")
    if len(encoded) <= budget * 2:
        return text
    prefix = encoded[: (budget - 1) * 2].decode("utf-16-le", errors="ignore")
    # Keep a Markdown escape and the character it escapes together
    if (len(prefix) - len(prefix.rstrip("\\"))) % 2:
        prefix = prefix[:-1]
    return prefix + "…"


def utf16_length(text):
    return len(text.encode("utf-16-le")) // 2


def preview_line(name, preview, *, budget, text_row_budget=None):
    links = iter(preview_links(preview))
    first = next(links, None)
    name = discord.utils.escape_markdown(name)
    if first is None:
        budget = min(budget, text_row_budget or budget)
        text = discord.utils.escape_markdown(preview)
        name = clip_markdown(name, budget - 5 - min(24, utf16_length(text)))
        return f"**{name}**\u2003{clip_markdown(text, budget - 5 - utf16_length(name))}"

    # Keep room for the first destination when a long command name competes with it.
    preceding = min(utf16_length(preview[:first.start]), PREVIEW_LENGTH)
    name_space = budget - preceding - utf16_length(first.target) - 12
    if name_space > 0:
        name = clip_markdown(name, name_space)
    prefix = f"**{name}**\u2003"
    remaining = budget - utf16_length(prefix)
    visible = PREVIEW_LENGTH
    pieces = [prefix]
    offset = 0
    for link in chain((first,), links):
        before = discord.utils.escape_markdown(preview[offset:link.start])
        if utf16_length(before) >= min(remaining, visible):
            pieces.append(clip_markdown(before + "…", min(remaining, visible)))
            return "".join(pieces)
        pieces.append(before)
        remaining -= utf16_length(before)
        visible -= utf16_length(before)
        # Angle brackets delimit destinations with parentheses unambiguously.
        target = link.target
        if "(" in target or ")" in target or preview[link.start:link.end].endswith(">)"):
            target = f"<{target}>"
        overhead = 4 + utf16_length(target)
        allowance = min(visible, remaining - overhead)
        if allowance < 1:
            text = discord.utils.escape_markdown(link.label)
            pieces.append(clip_markdown(text, min(remaining, visible)))
            return "".join(pieces)
        label = link.label
        if not link.authored:
            label = label.replace("\\", r"\\").replace("[", r"\[").replace("]", r"\]")
        caption = clip_markdown(label, allowance)
        pieces.append(f"[{caption}]({target})")
        visible -= utf16_length(caption)
        remaining -= overhead + utf16_length(caption)
        offset = link.end
        if not visible or not remaining:
            break
    if remaining and visible:
        pieces.append(clip_markdown(discord.utils.escape_markdown(preview[offset:]), min(remaining, visible)))
    return "".join(pieces)


def catalog_pages(entries, heading):
    # Each entry could occupy its own page, so reserve that many counter digits
    digits = len(str(len(entries)))
    capacity = 4000 - utf16_length(heading) - 2 * digits - 4
    pages = []
    rows = []
    used = 0
    text_row_budget = capacity // max(1, min(len(entries), CATALOG_PAGE_SIZE)) - 1
    for name, preview in entries:
        line = preview_line(name, preview, budget=capacity, text_row_budget=text_row_budget)
        cost = utf16_length(line) + bool(rows)
        if rows and (len(rows) == CATALOG_PAGE_SIZE or used + cost > capacity):
            pages.append(rows)
            rows = []
            used = 0
        used += utf16_length(line) + bool(rows)
        rows.append((name, line))
    if rows:
        pages.append(rows)
    return pages


class CatalogSearch(discord.ui.Modal):
    def __init__(self, results):
        super().__init__(title=msg("custom_commands.slash.search_modal"), timeout=900)
        self.results = results
        self.term = discord.ui.TextInput(default=results.query, max_length=100, required=False)
        self.add_item(
            discord.ui.Label(text=msg("custom_commands.slash.search_input"), component=self.term)
        )

    async def on_submit(self, interaction):
        if await self.results.interaction_check(interaction):
            await self.results.turn(interaction, page=0, query=self.term.value.strip())

    async def on_error(self, interaction, error):
        await self.results.cog.cc_error(interaction, error)


class CommandResults(discord.ui.LayoutView):
    """Private, paged results. Resolve a selected name again at click time."""

    def __init__(self, cog, origin, query, entries, arguments, *, page=0, catalog=False, ping=None):
        super().__init__(timeout=INTERACTIVE_VIEW_TIMEOUT_SECONDS)
        self.cog = cog
        self.origin = origin
        self.message_interaction = origin
        self.lock = asyncio.Lock()
        self.query = query
        self.catalog = catalog
        self.arguments = arguments
        self.ping = ping
        title = msg("custom_commands.slash.results_title", entries_count=len(entries))
        search = (
            msg("custom_commands.slash.search_query", query=discord.utils.escape_markdown(query))
            if catalog and query
            else ""
        )
        if catalog:
            grouped = catalog_pages(entries, title + search)
        else:
            grouped = [entries[i:i + MATCH_PAGE_SIZE] for i in range(0, len(entries), MATCH_PAGE_SIZE)]
        pages = max(1, len(grouped))
        page = min(page, pages - 1)
        visible = grouped[page] if grouped else []
        heading = msg(
            "custom_commands.slash.page_heading",
            title=title,
            page=page + 1,
            pages=pages,
            search=search,
        )
        self.add_item(
            discord.ui.TextDisplay(
                heading if entries else heading + msg("custom_commands.slash.empty_results")
            )
        )
        if catalog and visible:
            self.add_item(discord.ui.TextDisplay("\n".join(line for _, line in visible)))
            self.select = discord.ui.Select(
                placeholder=msg("custom_commands.slash.select_command"),
                options=[discord.SelectOption(label=name, value=name) for name, _ in visible],
            )
            self.select.callback = self.run_selected
            row = discord.ui.ActionRow()
            row.add_item(self.select)
            self.add_item(row)
        elif not catalog:
            for name, preview in visible:
                button = discord.ui.Button(
                    label=msg("custom_commands.slash.use"), style=discord.ButtonStyle.primary
                )
                button.callback = partial(self.use, name=name)
                self.add_item(discord.ui.Section(preview_line(name, preview, budget=500), accessory=button))
        if pages > 1 or catalog:
            navigation = discord.ui.ActionRow()
            if pages > 1:
                previous = discord.ui.Button(
                    label=msg("custom_commands.slash.previous"), disabled=page == 0
                )
                previous.callback = partial(self.turn, page=page - 1)
                navigation.add_item(previous)
            if catalog:
                search = discord.ui.Button(
                    label=msg("custom_commands.slash.search_button"),
                    style=discord.ButtonStyle.primary,
                )
                search.callback = self.search
                navigation.add_item(search)
            if pages > 1:
                next_page = discord.ui.Button(
                    label=msg("custom_commands.slash.next"), disabled=page == pages - 1
                )
                next_page.callback = partial(self.turn, page=page + 1)
                navigation.add_item(next_page)
            if catalog and query:
                clear = discord.ui.Button(label=msg("custom_commands.slash.clear_search"))
                clear.callback = partial(self.turn, page=0, query="")
                navigation.add_item(clear)
            self.add_item(navigation)

    async def interaction_check(self, interaction):
        if interaction.user.id != self.origin.user.id:
            await interaction.response.send_message(
                msg("custom_commands.slash.not_requester"), ephemeral=True
            )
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
                await send_followup(interaction, STALE_PAGE_MESSAGE, ephemeral=True)
                return
            # Retire this view before discord.py registers its replacement for the same message
            self.stop()
            self.message_interaction = None
            try:
                await interaction.edit_original_response(view=view, allowed_mentions=discord.AllowedMentions.none())
            except discord.NotFound:
                await send_followup(interaction, STALE_PAGE_MESSAGE, ephemeral=True)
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
                await send_followup(
                    interaction,
                    msg("custom_commands.slash.no_match"), ephemeral=True
                )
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
