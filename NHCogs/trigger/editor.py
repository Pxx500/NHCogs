"""Thread editor for a single moderator's trigger draft."""

import asyncio
from dataclasses import asdict, replace

import discord
from redbot.core import commands

from NHCogs.command_reply import send_interaction_reply
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as msg

from ..editor_threads import (
    EDITOR_TIMEOUT_SECONDS,
    EditorThreadActivity,
    complete_editor_save,
    delete_editor_thread,
    record_editor_save,
)
from .rules import MAX_RESPONSE

QUIET = discord.AllowedMentions.none()
NAME_LIMIT = 100
PHRASE_LIMIT = 2000


def channel_list(guild, channels):
    entries = (
        channel.mention if (channel := guild.get_channel(item)) else f"`{item}`"
        for item in sorted(channels)
    )
    return ", ".join(entries) or msg("trigger.editor.no_channels")


async def notice(interaction, text):
    await send_interaction_reply(interaction, text, ephemeral=True, allowed_mentions=QUIET)


def rule_embed(guild, rule):
    embed = discord.Embed(title=rule.name or msg("trigger.editor.new_trigger"))
    if rule.id:
        embed.add_field(
            name=msg("trigger.editor.id"), value=msg("trigger.editor.id_value", id=rule.id)
        )
    embed.add_field(
        name=msg("trigger.editor.state"),
        value=msg("trigger.editor.enabled") if rule.enabled else msg("trigger.editor.disabled"),
    )
    embed.add_field(
        name=msg("trigger.editor.phrase"),
        value=(rule.phrase or msg("trigger.editor.not_set"))[:1024],
        inline=False,
    )
    embed.add_field(
        name=msg("trigger.editor.channel_whitelist"),
        value=channel_list(guild, rule.channels)[:1024],
        inline=False,
    )
    embed.description = rule.response or msg("trigger.editor.no_response")
    return embed


class FieldModal(discord.ui.Modal):
    def __init__(self, editor, field, label, maximum):
        super().__init__(title=label, timeout=EDITOR_TIMEOUT_SECONDS)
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
        super().__init__(timeout=None)
        self.cog = cog
        self.owner = owner
        self.thread = thread
        self.draft = draft
        self.original = asdict(draft) if draft.id else None
        self.message = None
        self.thread_activity = EditorThreadActivity(cog.bot)
        self.closed = False
        self.submitting = False
        self.deadline = None
        for field, label, maximum in (
            ("name", msg("trigger.editor.name"), NAME_LIMIT),
            ("phrase", msg("trigger.editor.phrase"), PHRASE_LIMIT),
            ("response", msg("trigger.editor.response"), MAX_RESPONSE),
        ):
            button = discord.ui.Button(label=label, row=0)

            async def open_field(interaction, f=field, title=label, limit=maximum):
                await interaction.response.send_modal(FieldModal(self, f, title, limit))

            button.callback = open_field
            self.add_item(button)
        if not draft.id:
            self.remove_item(self.state)

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner:
            await notice(interaction, msg("trigger.editor.not_owner"))
            return False
        if not await self.cog.authorized(interaction):
            return False
        if self.closed or self.is_finished():
            await notice(interaction, msg("trigger.editor.closed"))
            return False
        if self.submitting:
            await notice(interaction, msg("trigger.editor.busy"))
            return False
        self.touch()
        self.thread_activity.touch(self.thread)
        return True

    async def refresh(self, interaction):
        await interaction.response.edit_message(
            embed=self.dashboard_embed(), view=self, allowed_mentions=QUIET
        )

    def dashboard_embed(self):
        return discord.Embed(
            title=msg("trigger.editor.editor_title")
            if self.original
            else msg("trigger.editor.new_trigger")
        )

    @discord.ui.button(label=msg("trigger.editor.view_draft"), row=2)
    async def preview(self, interaction, button):
        await interaction.response.send_message(
            embed=rule_embed(self.thread.guild, self.draft), ephemeral=True, allowed_mentions=QUIET
        )

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        placeholder=msg("trigger.editor.select_channels"),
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

    @discord.ui.button(label=msg("trigger.editor.clear_channels"), row=2)
    async def clear(self, interaction, button):
        self.draft = replace(self.draft, channels=())
        await self.refresh(interaction)

    @discord.ui.button(label=msg("trigger.editor.change_state"), row=2)
    async def state(self, interaction, button):
        self.draft = replace(self.draft, enabled=not self.draft.enabled)
        await self.refresh(interaction)

    @discord.ui.button(label=msg("trigger.editor.save"), style=discord.ButtonStyle.success, row=3)
    async def save(self, interaction, button):
        if self.closed or self.submitting:
            return
        self.submitting = True
        draft = self.draft
        try:
            await interaction.response.defer()
            subject = msg("trigger.editor.subject", name=draft.name)
            async with record_editor_save(
                self.cog.support, self.thread, self.owner, subject,
                before=self.original,
                after={key: value for key, value in asdict(draft).items() if key not in {"id", "revision"}},
            ) as receipt:
                saved = await self.cog.save(interaction.guild, draft)
        except (ValueError, commands.UserFeedbackCheckFailure) as error:
            await notice(interaction, str(error))
        else:
            self._close()
            retained = await complete_editor_save(
                self.thread,
                receipt,
                msg("trigger.editor.saved_subject", subject=subject, id=saved.id),
                self.owner,
                saved.revision,
                support=self.cog.support,
            )
            if retained:
                await self._archive(retained)
        finally:
            self.submitting = False
            self.touch()

    @discord.ui.button(label=msg("trigger.editor.cancel"), row=3)
    async def cancel(self, interaction, button):
        if self.submitting or self.closed:
            return
        self.submitting = True
        try:
            await interaction.response.defer()
            self._close()
            if not await delete_editor_thread(self.cog.bot, self.thread, msg("trigger.editor.cancel_reason")):
                await self._archive(msg("trigger.editor.archive_error"))
        finally:
            self.submitting = False
            self.touch()

    def _close(self):
        self.closed = True
        self.thread_activity.stop()
        self.stop()
        if self.deadline:
            self.deadline.cancel()
        self.cog.editors.discard(self)

    async def finish(self, result):
        if not self.closed:
            self._close()
            await self._archive(result)

    async def _archive(self, result):
        try:
            if self.message:
                await for_bot(self.cog.bot).run(Priority.REPLY, self.message.edit,
                    content=result, embed=None, view=None, allowed_mentions=QUIET
                )
        finally:
            await for_bot(self.cog.bot).run(Priority.BACKGROUND, self.thread.edit, archived=True, locked=True)

    def touch(self):
        if self.closed:
            return
        if self.deadline:
            self.deadline.cancel()
        loop = asyncio.get_running_loop()
        self.deadline = loop.call_later(
            EDITOR_TIMEOUT_SECONDS, lambda: loop.create_task(self.on_timeout())
        )

    async def on_timeout(self):
        if self.submitting:
            self.touch()
            return
        try:
            await self.finish(msg("trigger.editor.timed_out"))
        except discord.HTTPException as error:
            self.cog.support.schedule_error(
                source="MessageTriggers",
                action="close expired trigger editor",
                guild_id=self.thread.guild.id,
                error=error,
            )
