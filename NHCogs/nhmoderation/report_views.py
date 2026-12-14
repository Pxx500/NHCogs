"""Report prompts and restart-safe component routing."""

from __future__ import annotations

import discord

from ..command_reply import send_interaction_reply
from ..messages import message

NO_MENTIONS = discord.AllowedMentions.none()


def report_text(key, **fields):
    return message(f"nhmoderation_reports.{key}", **fields)


async def tell(interaction, key, **fields):
    return await send_interaction_reply(
        interaction, report_text(key, **fields), ephemeral=True, allowed_mentions=NO_MENTIONS
    )


def current_reports(interaction):
    cog = interaction.client.get_cog("NHModeration")
    return getattr(cog, "reports", None)


class StaffReportView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label=report_text("report_reply"),
        custom_id="nhreports:staff-reply",
        style=discord.ButtonStyle.primary,
    )
    async def reply(self, interaction, _button):
        reports = current_reports(interaction)
        if reports is None:
            await tell(interaction, "unavailable")
            return
        await reports.begin_staff_reply(interaction)

    @discord.ui.button(
        label=report_text("report_close"),
        custom_id="nhreports:staff-close",
        style=discord.ButtonStyle.secondary,
    )
    async def close(self, interaction, _button):
        reports = current_reports(interaction)
        if reports is None:
            await tell(interaction, "unavailable")
            return
        await reports.begin_close(interaction)


class ReporterReplyView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label=report_text("report_reply"),
        custom_id="nhreports:reporter-reply",
        style=discord.ButtonStyle.primary,
    )
    async def reply(self, interaction, _button):
        reports = current_reports(interaction)
        if reports is None:
            await tell(interaction, "unavailable")
            return
        await reports.intake.reply_button(interaction)


class ReplyChoice(discord.ui.View):
    def __init__(self, reports, report, token):
        super().__init__(timeout=300)
        self.reports = reports
        self.report = report
        self.token = token

    @discord.ui.button(label=report_text("reply_as_self"), style=discord.ButtonStyle.primary)
    async def signed(self, interaction, _button):
        await self.reports.open_reply_form(interaction, self.report, self.token, True)

    @discord.ui.button(label=report_text("reply_as_team"), style=discord.ButtonStyle.secondary)
    async def team(self, interaction, _button):
        await self.reports.open_reply_form(interaction, self.report, self.token, False)

    @discord.ui.button(label=report_text("cancel"), style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction, _button):
        await self.reports.cancel_staff_reply(interaction, self.report, self.token)


class StaffReplyForm(discord.ui.Modal):
    def __init__(self, reports, report, token, sender, timeout):
        title = report_text("reply_form", sender=sender)
        super().__init__(title=title[:45], timeout=timeout)
        self.reports = reports
        self.report = report
        self.token = token
        self.sender = sender
        self.body = discord.ui.TextInput(
            label=report_text("reply_label"), style=discord.TextStyle.paragraph, max_length=1600
        )
        self.add_item(self.body)

    async def on_submit(self, interaction):
        await self.reports.send_staff_reply(
            interaction, self.report, self.token, self.sender, self.body.value
        )


class CloseReportForm(discord.ui.Modal):
    def __init__(self, reports, report):
        super().__init__(title=report_text("close_form", number=report["number"]), timeout=300)
        self.reports = reports
        self.report = report
        self.outgoing = discord.ui.TextInput(
            label=report_text("close_message"),
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=1600,
        )
        self.note = discord.ui.TextInput(
            label=report_text("close_note"),
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=1600,
        )
        self.add_item(self.outgoing)
        self.add_item(self.note)

    async def on_submit(self, interaction):
        await self.reports.close_report(
            interaction, self.report, self.outgoing.value, self.note.value
        )
