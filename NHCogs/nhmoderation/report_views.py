"""Report prompts and restart-safe component routing."""

from __future__ import annotations

from dataclasses import dataclass

import discord
from redbot.core import commands

from ..command_reply import INTERACTIVE_VIEW_TIMEOUT_SECONDS, send_interaction_reply
from ..messages import message
from .removal_commands import MAX_BAN_DAYS, parse_days, parse_user_id
from .sanctions import MAX_POINTS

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
    def __init__(self, *, has_targets=True):
        super().__init__(timeout=None)
        self.warn.disabled = self.ban.disabled = not has_targets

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

    async def _open(self, interaction, action):
        reports = current_reports(interaction)
        if reports is None:
            await tell(interaction, "unavailable")
            return
        await reports.begin_action(interaction, action)

    @discord.ui.button(label=report_text("warning"), custom_id="nhreports:warn")
    async def warn(self, interaction, _button):
        await self._open(interaction, "warning")

    @discord.ui.button(
        label=report_text("ban"), custom_id="nhreports:ban", style=discord.ButtonStyle.danger
    )
    async def ban(self, interaction, _button):
        await self._open(interaction, "ban")

    @discord.ui.button(label=report_text("link"), custom_id="nhreports:link")
    async def link(self, interaction, _button):
        await self._open(interaction, "link")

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


class StaffReplyForm(discord.ui.Modal):
    def __init__(self, reports, report, lock, timeout):
        super().__init__(title=report_text("reply_form", number=report["number"]), timeout=timeout)
        self.reports = reports
        self.report = report
        self.token = lock.token
        self.display_name = lock.display_name
        self.body = discord.ui.TextInput(style=discord.TextStyle.paragraph, max_length=1600)
        self.signed = discord.ui.Checkbox(default=False)
        self.add_item(discord.ui.Label(text=report_text("reply_label"), component=self.body))
        self.add_item(
            discord.ui.Label(
                text=report_text("reply_as_self"),
                component=self.signed,
                description=report_text(
                    "signature", sender=lock.display_name, team=report_text("team_name")
                ),
            )
        )

    @property
    def sender(self):
        return self.display_name if self.signed.value else report_text("team_name")

    async def on_submit(self, interaction):
        await self.reports.send_staff_reply(
            interaction, self.report, self.token, self.sender, self.body.value
        )


class CloseReportForm(discord.ui.Modal):
    def __init__(self, reports, report):
        super().__init__(title=report_text("close_form", number=report["number"]), timeout=INTERACTIVE_VIEW_TIMEOUT_SECONDS)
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


@dataclass(frozen=True)
class ReportAction:
    kind: str
    targets: tuple[int, ...] = ()
    reason: str = ""
    amount: int = 0
    close: bool = False
    outgoing: str = ""


class BanDays(discord.ui.Select):
    def __init__(self, days):
        super().__init__(
            options=[
                discord.SelectOption(
                    label=report_text("keep" if not n else "day" if n == 1 else "days", days=n),
                    value=str(n),
                    default=n == days,
                )
                for n in range(MAX_BAN_DAYS + 1)
            ]
        )

    def to_component_dict(self):
        # Discord rejects the message-only disabled field in a modal
        data = super().to_component_dict()
        data.pop("disabled", None)
        return data


class ActionForm(discord.ui.Modal):
    def __init__(self, reports, report, action, members, *, review=None):
        super().__init__(
            title=report_text(
                "action_title", action=report_text(action.kind), number=report["number"]
            ),
            timeout=INTERACTIVE_VIEW_TIMEOUT_SECONDS,
        )
        self.reports = reports
        self.report = report
        self.review = review
        self.kind = action.kind
        self.members = members
        if self.kind == "link":
            self.account = discord.ui.TextInput(
                max_length=24, default=str(action.targets[0]) if action.targets else None
            )
            self.add_field("account", self.account)
            return
        self.accounts = discord.ui.CheckboxGroup(
            min_values=1,
            max_values=len(members),
            options=[
                discord.CheckboxGroupOption(
                    label=str(member)[:100],
                    value=str(member.id),
                    description=str(member.id),
                    default=member.id in action.targets,
                )
                for member in members
            ],
        )
        self.add_field("accounts", self.accounts)
        if self.kind == "ban":
            self.amount = BanDays(action.amount)
            self.add_field("delete", self.amount)
        else:
            self.amount = discord.ui.TextInput(
                default=str(action.amount), max_length=len(str(MAX_POINTS))
            )
            self.add_field("points", self.amount)
        self.reason = discord.ui.TextInput(
            style=discord.TextStyle.paragraph, required=False, max_length=300, default=action.reason
        )
        self.close_after = discord.ui.Checkbox(default=action.close)
        self.outgoing = discord.ui.TextInput(
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=1600,
            default=action.outgoing,
        )
        self.add_field("reason", self.reason, "reason_hint")
        self.add_field("close_after", self.close_after)
        self.add_field("close_message", self.outgoing, "closing_hint")

    def add_field(self, key, component, hint=None):
        self.add_item(
            discord.ui.Label(
                text=report_text(key),
                component=component,
                description=report_text(hint) if hint else None,
            )
        )

    async def on_submit(self, interaction):
        if self.kind == "link":
            try:
                targets = (parse_user_id(self.account.value.strip()),)
            except commands.BadArgument:
                await tell(interaction, "invalid_user")
                return
            action = ReportAction(self.kind, targets)
        else:
            ids = {str(member.id): member.id for member in self.members}
            values = self.accounts.values
            if not values or not ids.keys() >= set(values):
                await tell(interaction, "stale")
                return
            targets = tuple(ids[value] for value in dict.fromkeys(values))
            if self.kind == "ban":
                try:
                    amount = parse_days(self.amount.values[0])
                except (IndexError, commands.BadArgument, ValueError):
                    await tell(interaction, "stale")
                    return
            else:
                value = self.amount.value.strip()
                if (
                    not value.isascii()
                    or not value.isdigit()
                    or len(value) > len(str(MAX_POINTS))
                    or int(value) > MAX_POINTS
                ):
                    await tell(interaction, "invalid_points")
                    return
                amount = int(value)
            action = ReportAction(
                self.kind,
                targets,
                self.reason.value.strip(),
                amount,
                self.close_after.value,
                self.outgoing.value.strip(),
            )
            if action.outgoing and not action.close:
                await tell(interaction, "closing_hint")
                return
        await self.reports.review_action(interaction, self.report, action, previous=self.review)


class ActionReview(discord.ui.View):
    def __init__(self, reports, report, action, moderator_id):
        super().__init__(timeout=INTERACTIVE_VIEW_TIMEOUT_SECONDS)
        self.reports = reports
        self.report = report
        self.action = action
        self.moderator_id = moderator_id
        for key, style, callback in (
            (
                "confirm_" + action.kind,
                discord.ButtonStyle.danger if action.kind == "ban" else discord.ButtonStyle.primary,
                self.confirm,
            ),
            ("edit", discord.ButtonStyle.secondary, self.edit),
            ("cancel", discord.ButtonStyle.secondary, self.cancel),
        ):
            button = discord.ui.Button(label=report_text(key), style=style)
            button.callback = callback
            self.add_item(button)

    async def interaction_check(self, interaction):
        if self.is_finished() or interaction.user.id != self.moderator_id:
            await tell(interaction, "stale")
            return False
        return True

    async def consume(self, interaction):
        # A modal can outlive its review or race another moderator interaction
        if not await self.interaction_check(interaction):
            return False
        self.stop()
        return True

    async def cancel(self, interaction):
        if await self.consume(interaction):
            await interaction.response.edit_message(
                content=report_text("cancelled"), embed=None, view=None
            )

    async def edit(self, interaction):
        await self.reports.open_action(interaction, self.report, self.action, review=self)

    async def confirm(self, interaction):
        if await self.consume(interaction):
            await self.reports.confirm_action(interaction, self.report, self.action)
