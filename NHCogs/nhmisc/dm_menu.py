"""The shared DM menu and its original-message ownership."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import discord

from ..command_reply import INTERACTIVE_VIEW_TIMEOUT_SECONDS, send_interaction_reply
from ..discord_admission import Priority, for_bot
from ..messages import message

NO_MENTIONS = discord.AllowedMentions.none()
DISCORD_REQUEST_ERRORS = (discord.HTTPException, OSError, asyncio.TimeoutError)


def text(key):
    return message(f"nhmoderation_reports.{key}")


@dataclass
class Menu:
    original: discord.Message
    expires_at: float
    content: str
    attachments: tuple
    message: discord.Message | None = None
    view: discord.ui.View | None = None
    timer: asyncio.TimerHandle | None = None


class DMMenu:
    def __init__(self, bot):
        self.bot = bot
        self.entries: dict[int, Menu] = {}
        self.tasks: set[asyncio.Task] = set()

    def _reports(self):
        reports = getattr(self.bot.get_cog("NHModeration"), "reports", None)
        return reports if reports and reports.active else None

    def _github_tickets(self, user_id: int):
        cog = self.bot.get_cog("GitHubTickets")
        if cog is None:
            return None, ()
        eligible = getattr(cog, "eligible_dm_guilds", None)
        if not callable(eligible):
            return cog, ()
        return cog, tuple(eligible(user_id))

    async def on_message(self, original):
        reports = self._reports()
        if reports is not None and await reports.intake.receive(original):
            return
        _github_cog, eligible_guilds = self._github_tickets(original.author.id)
        if reports is None and not eligible_guilds:
            return
        if original.reference is not None or not (original.content or original.attachments):
            return
        ctx = await self.bot.get_context(original)
        if ctx.valid:
            return
        entry = self.entries.get(original.author.id)
        loop = asyncio.get_running_loop()
        if entry and loop.time() < entry.expires_at:
            return
        if entry:
            self.forget(original.author.id, entry)
            self._schedule_retired_edit(entry)

        entry = Menu(
            original, loop.time() + INTERACTIVE_VIEW_TIMEOUT_SECONDS, original.content, tuple(original.attachments)
        )
        self.entries[original.author.id] = entry
        view = discord.ui.View(timeout=None)
        if reports is not None:
            report = discord.ui.Button(label=text("menu_report"), style=discord.ButtonStyle.primary)

            async def open_report(interaction):
                await self._open_report(entry, interaction)

            report.callback = open_report
            view.add_item(report)
        if eligible_guilds:
            developer_profile = discord.ui.Button(
                label=message("githubtickets.ui.developer_profile"),
                style=discord.ButtonStyle.secondary,
            )

            async def open_developer_profile(interaction):
                await self._open_developer_profile(entry, interaction)

            developer_profile.callback = open_developer_profile
            view.add_item(developer_profile)
        entry.view = view
        entry.timer = loop.call_at(entry.expires_at, self._schedule_expiry, entry)
        try:
            entry.message = await for_bot(self.bot).send_message(
                Priority.REPLY,
                original.channel,
                embed=discord.Embed(title=text("menu_title"), description=text("menu_body")),
                view=view,
                allowed_mentions=NO_MENTIONS,
            )
        except DISCORD_REQUEST_ERRORS:
            self.forget(original.author.id, entry)
            return
        if self.entries.get(original.author.id) is not entry and entry.view.is_finished():
            await self._disable(entry)

    async def _open_report(self, entry, interaction):
        user_id = entry.original.author.id
        if (
            interaction.user.id != user_id
            or self.entries.get(user_id) is not entry
            or asyncio.get_running_loop().time() >= entry.expires_at
        ):
            await self._tell(interaction, "expired")
            return
        self.forget(user_id, entry)
        await interaction.response.defer(ephemeral=True)
        await self._disable(entry)
        reports = self._reports()
        if reports is None:
            await self._tell(interaction, "unavailable")
            return
        try:
            await reports.intake.start_menu(entry.original, entry.content, entry.attachments)
        except DISCORD_REQUEST_ERRORS:
            await self._tell(interaction, "unavailable")

    async def _open_developer_profile(self, entry, interaction):
        user_id = entry.original.author.id
        if (
            interaction.user.id != user_id
            or self.entries.get(user_id) is not entry
            or asyncio.get_running_loop().time() >= entry.expires_at
        ):
            await self._tell(interaction, "expired")
            return
        self.forget(user_id, entry)
        await interaction.response.defer(ephemeral=True)
        await self._disable(entry)
        cog, eligible_guilds = self._github_tickets(user_id)
        if cog is None or not eligible_guilds:
            await send_interaction_reply(
                interaction,
                message("githubtickets.ui.cannot_use_action"),
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
            return
        try:
            await cog.open_dm_profile_menu(entry.original.channel, user_id, eligible_guilds)
        except DISCORD_REQUEST_ERRORS:
            await send_interaction_reply(
                interaction,
                message("githubtickets.ui.could_not_complete_action"),
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )

    @staticmethod
    async def _tell(interaction, key):
        await send_interaction_reply(
            interaction, text(key), ephemeral=True, allowed_mentions=NO_MENTIONS
        )

    async def _disable(self, entry, expired=False):
        if entry.message is None:
            return
        kwargs = {"view": None, "allowed_mentions": NO_MENTIONS}
        if expired:
            kwargs.update(content=text("expired"), embed=None)
        try:
            await for_bot(self.bot).run_scoped(
                Priority.REPLY,
                ("edit-message", entry.original.channel.id),
                entry.message.edit,
                **kwargs,
            )
        except DISCORD_REQUEST_ERRORS:
            if expired:
                try:
                    await for_bot(self.bot).send_message(
                        Priority.REPLY,
                        entry.original.channel,
                        text("expired"),
                        allowed_mentions=NO_MENTIONS,
                    )
                except DISCORD_REQUEST_ERRORS:
                    pass

    def _schedule_retired_edit(self, entry):
        self._schedule(self._disable(entry, expired=True))

    def _schedule_expiry(self, entry):
        self._schedule(self._expire(entry))

    def _schedule(self, operation):
        task = asyncio.create_task(operation)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _expire(self, entry):
        if self.forget(entry.original.author.id, entry):
            await self._disable(entry, expired=True)

    def forget(self, user_id, entry=None):
        current = self.entries.get(user_id)
        if current is None or entry is not None and current is not entry:
            return False
        del self.entries[user_id]
        if current.timer:
            current.timer.cancel()
        if current.view:
            current.view.stop()
        return True

    async def stop(self):
        for user_id in list(self.entries):
            self.forget(user_id)
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
