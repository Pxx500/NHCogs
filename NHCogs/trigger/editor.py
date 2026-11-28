"""Public thread editor for a single moderator's trigger draft."""

import asyncio
from dataclasses import replace

import discord

from .rules import MAX_RESPONSE

QUIET = discord.AllowedMentions.none()
EDITOR_SECONDS = 1800
NAME_LIMIT = 100
PHRASE_LIMIT = 2000


def channel_list(guild, channels):
    entries = (
        channel.mention if (channel := guild.get_channel(item)) else f"`{item}`"
        for item in sorted(channels)
    )
    return ", ".join(entries) or "No channels"


async def notice(interaction, text):
    sender = (
        interaction.followup.send
        if interaction.response.is_done()
        else interaction.response.send_message
    )
    await sender(text, ephemeral=True, allowed_mentions=QUIET)


def rule_embed(guild, rule):
    embed = discord.Embed(title=rule.name or "New trigger")
    if rule.id:
        embed.add_field(name="ID", value=f"id:{rule.id}")
    embed.add_field(name="State", value="Enabled" if rule.enabled else "Disabled")
    embed.add_field(name="Phrase", value=(rule.phrase or "Not set")[:1024], inline=False)
    embed.add_field(
        name="Channel whitelist", value=channel_list(guild, rule.channels)[:1024], inline=False
    )
    embed.description = rule.response or "No response set"
    return embed


class FieldModal(discord.ui.Modal):
    def __init__(self, editor, field, label, maximum):
        super().__init__(title=label, timeout=EDITOR_SECONDS)
        self.editor = editor
        self.field = field
        self.entry = discord.ui.TextInput(
            label=label,
            max_length=maximum,
            default=str(getattr(editor.draft, field)),
            style=discord.TextStyle.paragraph if field == "response" else discord.TextStyle.short,
        )
        self.add_item(self.entry)

    async def on_submit(self, interaction):
        if not await self.editor.interaction_check(interaction):
            return
        self.editor.draft = replace(self.editor.draft, **{self.field: self.entry.value})
        await self.editor.refresh(interaction)


class Editor(discord.ui.View):
    def __init__(self, cog, owner, thread, draft):
        super().__init__(timeout=EDITOR_SECONDS)
        self.cog = cog
        self.owner = owner
        self.thread = thread
        self.draft = draft
        self.message = None
        self.closed = False
        self.submitting = False
        self.deadline = None
        for field, label, maximum in (
            ("name", "Name", NAME_LIMIT),
            ("phrase", "Phrase", PHRASE_LIMIT),
            ("response", "Response", MAX_RESPONSE),
        ):
            button = discord.ui.Button(label=label, row=0)

            async def open_field(interaction, f=field, title=label, limit=maximum):
                await interaction.response.send_modal(FieldModal(self, f, title, limit))

            button.callback = open_field
            self.add_item(button)
        if not draft.id:
            self.remove_item(self.state)

    async def interaction_check(self, interaction):
        if self.closed or self.submitting or self.is_finished():
            await notice(interaction, "This editor has closed")
            return False
        if interaction.user.id != self.owner:
            await notice(interaction, "Only the moderator who opened this editor can change it")
            return False
        return await self.cog.authorized(interaction)

    async def refresh(self, interaction):
        await interaction.response.edit_message(
            embed=rule_embed(self.thread.guild, self.draft), view=self, allowed_mentions=QUIET
        )

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        placeholder="Add or remove channels",
        channel_types=[discord.ChannelType.text, discord.ChannelType.news],
        min_values=1,
        max_values=25,
        row=1,
    )
    async def channels(self, interaction, select):
        selected = {channel.id for channel in select.values}
        self.draft = replace(
            self.draft, channels=tuple(sorted(set(self.draft.channels) ^ selected))
        )
        await self.refresh(interaction)

    @discord.ui.button(label="Clear channels", row=2)
    async def clear(self, interaction, button):
        self.draft = replace(self.draft, channels=())
        await self.refresh(interaction)

    @discord.ui.button(label="Change state", row=2)
    async def state(self, interaction, button):
        self.draft = replace(self.draft, enabled=not self.draft.enabled)
        await self.refresh(interaction)

    @discord.ui.button(label="Save", style=discord.ButtonStyle.success, row=3)
    async def save(self, interaction, button):
        if self.closed or self.submitting:
            return
        self.submitting = True
        draft = self.draft
        try:
            await interaction.response.defer()
            saved = await self.cog.save(interaction.guild, draft)
        except ValueError as error:
            await notice(interaction, str(error))
            return
        finally:
            self.submitting = False
        await self.finish(f"Saved `{saved.name}` (id:{saved.id})")

    @discord.ui.button(label="Cancel", row=3)
    async def cancel(self, interaction, button):
        if self.submitting or self.closed:
            return
        self.submitting = True
        try:
            await interaction.response.defer()
            await self.finish("Changes discarded")
        finally:
            self.submitting = False

    async def finish(self, result):
        if self.closed:
            return
        self.closed = True
        self.stop()
        if self.deadline:
            self.deadline.cancel()
        self.cog.editors.discard(self)
        try:
            if self.message:
                await self.message.edit(
                    content=result, embed=None, view=None, allowed_mentions=QUIET
                )
        finally:
            await self.thread.edit(archived=True, locked=True)

    def start_deadline(self):
        loop = asyncio.get_running_loop()
        self.deadline = loop.call_later(EDITOR_SECONDS, lambda: loop.create_task(self.on_timeout()))

    async def on_timeout(self):
        if self.submitting:
            self.deadline = asyncio.get_running_loop().call_later(
                1, lambda: asyncio.create_task(self.on_timeout())
            )
            return
        try:
            await self.finish("Editor expired")
        except discord.HTTPException as error:
            self.cog.support.schedule_error(
                source="MessageTriggers",
                action="close expired trigger editor",
                guild_id=self.thread.guild.id,
                error=error,
            )
