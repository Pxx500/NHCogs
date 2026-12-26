"""Private, explicitly submitted multi-message report drafts."""

from __future__ import annotations

import asyncio
import math
import re
from dataclasses import dataclass, field, replace

import aiohttp
import discord
from redbot.core import commands

from NHCogs.approved_guilds import is_approved

from ..command_reply import INTERACTIVE_VIEW_TIMEOUT_SECONDS
from ..discord_admission import Priority, for_bot
from .removal_commands import parse_user_id
from .report_views import NO_MENTIONS, ReporterReplyView, report_text, tell

MAX_PARTS = 20
PREVIEW_PAGE = 1800
MAX_ACCOUNTS = 10
MAX_TEXT = 16000
MAX_FILES = 10
MAX_FILE_BYTES = 10 * 1024 * 1024
GUILD_PAGE = 25
DISCORD_REQUEST_ERRORS = (
    discord.HTTPException,
    discord.RateLimited,
    aiohttp.ClientError,
    OSError,
    asyncio.TimeoutError,
)


@dataclass(frozen=True)
class DraftPart:
    content: str
    attachments: tuple

    @classmethod
    def from_message(cls, message):
        return cls(message.content, tuple(message.attachments))


@dataclass(frozen=True)
class ReportPart:
    content: str
    files: tuple


@dataclass
class Session:
    user_id: int
    channel: discord.DMChannel
    source: DraftPart | None
    guilds: tuple
    guild_id: int | None = None
    number: int | None = None
    user_report: bool = False
    form_part: DraftPart | None = None
    subject: str = ""
    accounts: tuple[int, ...] = ()
    phase: str = "choose"
    page: int = 0
    generation: int = 0
    parts: list[DraftPart] = field(default_factory=list)
    prompt: discord.Message | None = None
    view: discord.ui.View | None = None
    timer: asyncio.TimerHandle | None = None
    deadline: float = 0.0
    working: bool = False

    @property
    def title(self):
        return self.subject or report_text("user_subject" if self.user_report else "other_subject")


class ReportForm(discord.ui.Modal):
    def __init__(self, intake, session, users):
        super().__init__(
            title=report_text("report_users" if users else "report_other"), timeout=INTERACTIVE_VIEW_TIMEOUT_SECONDS
        )
        self.intake = intake
        self.session = session
        self.generation = session.generation
        self.accounts = None
        original = session.form_part
        if users:
            self.accounts = discord.ui.TextInput(
                required=False,
                max_length=500,
                style=discord.TextStyle.paragraph,
                default=" ".join(map(str, session.accounts)),
            )
            self.add_item(
                discord.ui.Label(
                    text=report_text("ids"),
                    description=report_text("ids_hint"),
                    component=self.accounts,
                )
            )
        self.subject = discord.ui.TextInput(required=False, max_length=85, default=session.subject)
        self.body = discord.ui.TextInput(
            required=False,
            max_length=4000,
            style=discord.TextStyle.paragraph,
            default=original.content if original else None,
        )
        self.files = discord.ui.FileUpload(required=False, min_values=0, max_values=MAX_FILES)
        includes_source = session.parts and session.parts[0] is session.source
        for key, component in (
            ("subject", self.subject),
            ("extra_details" if includes_source else "body", self.body),
            ("attachments", self.files),
        ):
            hint = (
                report_text("replace_files")
                if key == "attachments" and original and original.attachments
                else None
            )
            self.add_item(
                discord.ui.Label(text=report_text(key), component=component, description=hint)
            )

    async def on_submit(self, interaction):
        await self.intake.action(interaction, self.session, self.generation, "details", self)


class MessageForm(discord.ui.Modal):
    def __init__(self, intake, title):
        super().__init__(title=title, timeout=INTERACTIVE_VIEW_TIMEOUT_SECONDS)
        self.intake = intake
        self.body = discord.ui.TextInput(
            required=False, max_length=4000, style=discord.TextStyle.paragraph
        )
        self.files = discord.ui.FileUpload(required=False, min_values=0, max_values=MAX_FILES)
        for key, component in (("reply_label", self.body), ("attachments", self.files)):
            self.add_item(discord.ui.Label(text=report_text(key), component=component))

    def part(self):
        return DraftPart(self.body.value, tuple(self.files.values))


class FollowupForm(MessageForm):
    def __init__(self, intake, report):
        super().__init__(intake, report_text("reply_form", number=report["number"]))
        self.report = report
        self.more = discord.ui.Checkbox(default=False)
        self.add_item(discord.ui.Label(text=report_text("more_before_send"), component=self.more))

    async def on_submit(self, interaction):
        await self.intake.followup(interaction, self.report, self.part(), self.more.value)


class AddMessageForm(MessageForm):
    def __init__(self, intake, session):
        super().__init__(intake, report_text("add_more"))
        self.session = session
        self.generation = session.generation

    async def on_submit(self, interaction):
        await self.intake.action(interaction, self.session, self.generation, "append", self.part())


class DraftControls(discord.ui.View):
    def __init__(self, intake, session, phase):
        super().__init__(timeout=None)
        self.intake = intake
        self.session = session
        self.generation = session.generation + 1
        self._populate(phase)

    def _button(self, key, *, primary=False):
        button = discord.ui.Button(
            label=report_text(key),
            style=discord.ButtonStyle.primary if primary else discord.ButtonStyle.secondary,
        )

        async def click(interaction):
            await self.intake.action(interaction, self.session, self.generation, key)

        button.callback = click
        self.add_item(button)

    def _populate(self, phase):
        session = self.session
        if phase == "guild":
            start = session.page * GUILD_PAGE
            select = discord.ui.Select(
                placeholder=report_text("choose_guild"),
                options=[
                    discord.SelectOption(label=guild.name[:100], value=str(guild.id))
                    for guild in session.guilds[start : start + GUILD_PAGE]
                ],
            )

            async def choose(interaction):
                await self.intake.action(
                    interaction, self.session, self.generation, "guild", select.values[0]
                )

            select.callback = choose
            self.add_item(select)
            if session.page:
                self._button("earlier_servers")
            if start + GUILD_PAGE < len(session.guilds):
                self._button("more_servers")
        elif phase == "choose":
            self._button("use_message", primary=True)
            self._button("write_new")
        elif phase == "topic":
            self._button("report_users", primary=True)
            self._button("report_other")
        elif phase == "compose":
            self._button("preview", primary=True)
            self._button("start_over")
        elif phase == "preview":
            self._button("submit", primary=True)
            if session.number is None:
                self._button("edit")
            self._button("add_more")
            self._button("start_over")
        self._button("cancel")


class ReportIntake:
    def __init__(self, reports):
        self.reports = reports
        self.sessions: dict[int, Session] = {}
        self._expiry_tasks: set[asyncio.Task] = set()

    def _send(self, channel, content, **kwargs):
        return for_bot(self.reports.bot).send_message(
            Priority.REPLY,
            channel,
            content,
            allowed_mentions=NO_MENTIONS,
            suppress_embeds=True,
            **kwargs,
        )

    def _touch(self, session):
        if session.timer:
            session.timer.cancel()
        loop = asyncio.get_running_loop()
        session.deadline = loop.time() + INTERACTIVE_VIEW_TIMEOUT_SECONDS
        session.timer = loop.call_at(session.deadline, self._schedule_expiry, session)

    def _schedule_expiry(self, session):
        task = asyncio.create_task(self._expire(session))
        self._expiry_tasks.add(task)
        task.add_done_callback(self._expiry_tasks.discard)

    def _live(self, session):
        return (
            self.sessions.get(session.user_id) is session
            and asyncio.get_running_loop().time() < session.deadline
        )

    def _forget(self, session):
        if self.sessions.get(session.user_id) is session:
            del self.sessions[session.user_id]
        if session.timer:
            session.timer.cancel()
        if session.view:
            session.view.stop()

    async def _expire(self, session):
        if (
            self.sessions.get(session.user_id) is not session
            or self._live(session)
            or session.working
        ):
            return
        self._forget(session)
        await self._disable(session, "expired")

    async def _disable(self, session, notice=None, *, prompt=None):
        prompt = prompt or session.prompt
        if prompt is None:
            return
        try:
            values = {"view": None, "allowed_mentions": NO_MENTIONS}
            if notice:
                values["content"] = report_text(notice)
            await for_bot(self.reports.bot).run_scoped(
                Priority.REPLY,
                ("edit-message", session.channel.id),
                prompt.edit,
                **values,
            )
        except DISCORD_REQUEST_ERRORS:
            if notice:
                try:
                    await self._send(session.channel, report_text(notice))
                except DISCORD_REQUEST_ERRORS:
                    pass

    async def stop(self):
        for session in list(self.sessions.values()):
            self._forget(session)
        for task in self._expiry_tasks:
            task.cancel()
        await asyncio.gather(*self._expiry_tasks, return_exceptions=True)

    def delete_user(self, user_id):
        session = self.sessions.get(user_id)
        if session is not None:
            self._forget(session)

    def delete_guild(self, guild_id):
        for session in list(self.sessions.values()):
            if session.guild_id == guild_id:
                self._forget(session)

    def _compose_prompt(self, session):
        return report_text(
            "compose",
            target=self._target(session),
            messages=len(session.parts),
            files=sum(len(part.attachments) for part in session.parts),
        )

    async def _show(self, session, phase, *, preview="", draft=None):
        old_prompt, old_view = session.prompt, session.view
        draft = draft or session
        if phase == "guild":
            content = report_text("pick_guild")
        elif phase == "choose":
            content = report_text("choose_source", guild=self._guild_name(session))
        elif phase == "topic":
            key = "topic_with_message" if draft.parts else "topic"
            content = report_text(key, guild=self._guild_name(session))
        elif phase == "preview":
            content = report_text("preview_choose", preview=preview)
        else:
            content = self._compose_prompt(draft)
        if old_prompt is None and phase == "topic":
            content = report_text("draft_intro", prompt=content)
        view = DraftControls(self, session, phase)
        try:
            session.prompt = await self._send(session.channel, content, view=view)
        except BaseException:
            view.stop()
            raise
        # Commit the reviewed content and its controls together, before retiring the old prompt
        session.parts = draft.parts
        session.form_part = draft.form_part
        session.subject = draft.subject
        session.accounts = draft.accounts
        session.user_report = draft.user_report
        session.generation = view.generation
        session.phase = phase
        session.view = view
        if old_view is not None:
            old_view.stop()
            await self._disable(session, prompt=old_prompt)

    def _guild_name(self, session):
        guild = self.reports.bot.get_guild(session.guild_id)
        return discord.utils.escape_markdown(guild.name) if guild else str(session.guild_id)

    def _target(self, session):
        key = "target_new" if session.number is None else "target_reply"
        return report_text(key, guild=self._guild_name(session), number=session.number)

    def _active_draft(self, user_id):
        session = self.sessions.get(user_id)
        return session is not None and (session.working or self._live(session))

    async def _start(self, session, *, quick_reply=None):
        if self._active_draft(session.user_id):
            await self._send(session.channel, report_text("active"))
            return
        if old := self.sessions.get(session.user_id):
            self._forget(old)
        session.working = True
        self.sessions[session.user_id] = session
        self._touch(session)
        try:
            if quick_reply:
                await self._submit(quick_reply, session)
            elif session.guild_id is None:
                await self._show(session, "guild")
            elif session.number is not None:
                await self._show(session, "compose")
            else:
                await self._show(session, "choose" if session.source else "topic")
        except DISCORD_REQUEST_ERRORS:
            self._forget(session)
            raise
        finally:
            session.working = False
            if quick_reply:
                self._forget(session)
            elif not self._live(session):
                self._schedule_expiry(session)

    async def _send_status(self, channel, guild_id, user_id, key, fields):
        content = report_text(key, **fields)
        if key not in {"intake_received", "exists"}:
            await self._send(channel, content)
            return
        view = ReporterReplyView()
        try:
            message = await self._send(channel, content, view=view)
        finally:
            view.stop()
        await self.reports.store.io(
            self.reports.store.record_receipt,
            guild_id,
            fields["number"],
            user_id,
            message.id,
            self.reports._time(),
        )

    async def _may_start(self, channel, guild, user_id, *, selection=None):
        result = await self.reports.eligibility(guild, user_id)
        if result.state == "ready":
            return True
        key, fields = self.eligibility_message(result, guild.name)
        await self._send_status(channel, guild.id, user_id, key, fields)
        if result.state == "open" and selection is not None:
            self._forget(selection)
            await self._disable(selection)
        return False

    @staticmethod
    def eligibility_message(result, guild_name):
        if result.state == "limited":
            return "limited", {"when": math.ceil(result.retry_at)}
        if result.state == "open":
            return "exists", {
                "guild": discord.utils.escape_markdown(guild_name),
                "number": result.number,
            }
        return {"paused": "unavailable", "pending": "held", "blocked": "blocked"}.get(
            result.state, "unavailable"
        ), {}

    async def start_menu(self, original, content, attachments):
        user = original.author
        source = DraftPart(content, attachments)
        active = await self.reports.store.io(self.reports.store.active_guilds, user.id)
        guilds = tuple(
            sorted(
                [
                    guild
                    for guild in user.mutual_guilds
                    if is_approved(guild.id)
                    and (guild.id in active or await self.reports.destination(guild))
                ],
                key=lambda guild: (guild.name.casefold(), guild.id),
            )
        )
        if len(guilds) == 1:
            (guild,) = guilds
            if await self._may_start(original.channel, guild, user.id):
                await self._start(
                    Session(user.id, original.channel, source, guilds, guild_id=guild.id)
                )
        elif guilds:
            await self._start(Session(user.id, original.channel, source, guilds))
        else:
            await self._send(original.channel, report_text("no_servers"))

    async def start_shortcut(self, guild, user):
        channel = user.dm_channel
        if channel is None:
            channel = await for_bot(self.reports.bot).run_scoped(
                Priority.REPLY,
                ("create-dm", user.id),
                user.create_dm,
            )
        if await self._may_start(channel, guild, user.id):
            await self._start(Session(user.id, channel, None, (guild,), guild_id=guild.id))

    async def reply_button(self, interaction):
        if interaction.guild is not None or interaction.message is None:
            await tell(interaction, "stale")
            return
        if not self.reports.dm_available:
            await tell(interaction, "unavailable")
            return
        report = await self.reports.store.io(
            self.reports.store.dm_report,
            interaction.message.id,
            interaction.user.id,
        )
        if report is None or report["state"] != "open":
            await tell(interaction, "closed" if report else "stale")
            return
        if self._active_draft(interaction.user.id):
            await tell(interaction, "active")
            return
        await interaction.response.send_modal(FollowupForm(self, report))

    async def followup(self, interaction, report, part, more):
        if interaction.guild is not None or interaction.user.id != report["reporter_id"]:
            await tell(interaction, "stale")
            return
        guild = self.reports.bot.get_guild(report["guild_id"])
        if guild is None or not self.reports.dm_available:
            await tell(interaction, "unavailable")
            return
        await interaction.response.defer(ephemeral=True)
        if more:
            current = await self.reports.store.io(
                self.reports.store.report, guild.id, report["number"]
            )
            if (
                not current
                or current["state"] != "open"
                or current["reporter_id"] != interaction.user.id
            ):
                await tell(interaction, "closed")
                return
        session = Session(
            interaction.user.id,
            interaction.channel,
            None,
            (guild,),
            guild_id=guild.id,
            number=report["number"],
        )
        if (part.content.strip() or part.attachments) and not self._append(session, part):
            await tell(interaction, "draft_too_large", size=MAX_FILE_BYTES >> 20)
        elif not more and not session.parts:
            await tell(interaction, "empty_reply")
        else:
            try:
                await self._start(session, quick_reply=None if more else interaction)
            except DISCORD_REQUEST_ERRORS:
                await tell(interaction, "followup_failed" if more else "followup_uncertain")

    async def receive(self, message):
        if message.reference and message.reference.message_id:
            report = await self.reports.store.io(
                self.reports.store.dm_report,
                message.reference.message_id,
                message.author.id,
            )
            if report is not None:
                await self._send(
                    message.channel,
                    report_text(
                        "closed" if report["state"] == "closed" else "select_reply",
                        number=report["number"],
                    ),
                )
                return True
        session = self.sessions.get(message.author.id)
        if session is None:
            return False
        if not self._live(session) and not session.working:
            await self._expire(session)
            return False
        if session.working:
            await self._send(message.channel, report_text("active"))
            return True
        if message.reference and message.reference.message_id != session.prompt.id:
            return True
        self._touch(session)
        if session.phase == "preview":
            await self._send(message.channel, report_text("preview_reply_hint"))
        elif session.phase == "compose" and (message.content or message.attachments):
            if not self._append(session, DraftPart.from_message(message)):
                await self._send(
                    message.channel, report_text("draft_too_large", size=MAX_FILE_BYTES >> 20)
                )
            else:
                await self._update_count(session)
        else:
            await self._send(message.channel, report_text("choose_first"))
        return True

    async def _update_count(self, session):
        prompt = session.prompt
        try:
            await for_bot(self.reports.bot).run_scoped(
                Priority.REPLY,
                ("edit-message", session.channel.id),
                prompt.edit,
                content=self._compose_prompt(session),
                allowed_mentions=NO_MENTIONS,
            )
        except DISCORD_REQUEST_ERRORS:
            # A failed counter edit does not affect the saved draft or its preview
            pass

    @staticmethod
    def _append(session, part, *, replace=None):
        parts = [part if item is replace else item for item in session.parts]
        if replace is None:
            parts.append(part)
        attachments = [attachment for item in parts for attachment in item.attachments]
        if (
            len(parts) > MAX_PARTS
            or sum(len(item.content) for item in parts) > MAX_TEXT
            or len(attachments) > MAX_FILES
            or sum(attachment.size for attachment in attachments) > MAX_FILE_BYTES
        ):
            return False
        session.parts = parts
        return True

    async def _preview(self, session, interaction=None, *, draft=None):
        draft = draft or session
        if not draft.parts:
            await tell(interaction, "empty")
            return
        lines = [report_text("preview_title", target=self._target(session))]
        if session.number is None:
            lines.append(discord.utils.escape_markdown(draft.title))
        if draft.accounts:
            lines.append(
                report_text("preview_accounts", accounts=", ".join(map(str, draft.accounts)))
            )
        for part in draft.parts:
            if part.content:
                lines.append(part.content)
            lines.extend(discord.utils.escape_markdown(item.filename) for item in part.attachments)
        content = "\n".join(lines)
        while len(content) > PREVIEW_PAGE:
            await self._send(session.channel, content[:PREVIEW_PAGE])
            content = content[PREVIEW_PAGE:]
        await self._show(session, "preview", preview=content, draft=draft)

    async def _materials(self, session):
        size = 0
        items = []
        for part in session.parts:
            files = []
            for attachment in part.attachments:
                data = await attachment.read()
                size += len(data)
                if size > MAX_FILE_BYTES:
                    raise ValueError("Report attachment exceeded the accepted size")
                files.append((attachment.filename, data))
            items.append(ReportPart(part.content, tuple(files)))
        return tuple(items)

    async def action(self, interaction, session, generation, key, value=None):
        if interaction.user.id != session.user_id or session.generation != generation:
            await tell(interaction, "stale")
            return
        if not self._live(session):
            await tell(interaction, "expired")
            return
        if session.working:
            await tell(interaction, "active")
            return
        session.working = True
        self._touch(session)
        try:
            if key == "add_more":
                await interaction.response.send_modal(AddMessageForm(self, session))
                return
            if key in {"report_users", "report_other", "edit"}:
                users = session.user_report if key == "edit" else key == "report_users"
                await interaction.response.send_modal(ReportForm(self, session, users))
                return
            await interaction.response.defer(ephemeral=True)
            await self._apply_action(interaction, session, key, value)
        except DISCORD_REQUEST_ERRORS:
            await tell(interaction, "intake_failed")
        finally:
            session.working = False
            if not self._live(session):
                self._schedule_expiry(session)

    async def _apply_action(self, interaction, session, key, value):
        if key == "cancel":
            self._forget(session)
            await self._disable(session, "cancelled")
        elif key in {"earlier_servers", "more_servers"}:
            session.page += 1 if key == "more_servers" else -1
            await self._show(session, "guild")
        elif key == "guild":
            guild = next((guild for guild in session.guilds if str(guild.id) == value), None)
            if guild and await self._may_start(
                session.channel, guild, session.user_id, selection=session
            ):
                session.guild_id = guild.id
                await self._show(session, "choose")
        elif key in {"use_message", "write_new"}:
            draft = replace(session, parts=[])
            if key == "use_message" and not self._append(draft, session.source):
                await tell(interaction, "draft_too_large", size=MAX_FILE_BYTES >> 20)
                return
            await self._show(session, "topic", draft=draft)
        elif key == "details":
            await self._details(interaction, session, value)
        elif key == "start_over":
            draft = replace(
                session, parts=[], form_part=None, subject="", accounts=(), user_report=False
            )
            await self._show(session, "compose" if session.number else "topic", draft=draft)
        elif key == "append":
            await self._add_message(interaction, session, value)
        elif key == "preview":
            await self._preview(session, interaction)
        elif key == "submit":
            await self._submit(interaction, session)

    async def _add_message(self, interaction, session, part):
        if not part.content.strip() and not part.attachments:
            await tell(interaction, "empty_reply")
            return
        draft = replace(session)
        if not self._append(draft, part):
            await tell(interaction, "draft_too_large", size=MAX_FILE_BYTES >> 20)
            return
        await self._preview(session, draft=draft)

    async def _details(self, interaction, session, value):
        try:
            tokens = re.split(r"[,\s]+", value.accounts.value) if value.accounts else ()
            accounts = tuple(dict.fromkeys(parse_user_id(token) for token in tokens if token))
        except commands.BadArgument:
            await tell(interaction, "invalid_user")
            return
        if len(accounts) > MAX_ACCOUNTS:
            await tell(interaction, "too_many")
            return
        original = session.form_part
        draft = replace(
            session,
            user_report=value.accounts is not None,
            subject=value.subject.value.strip(),
            accounts=accounts,
        )
        uploads = tuple(value.files.values) or (original.attachments if original else ())
        part = DraftPart(value.body.value, uploads)
        if part.content.strip() or uploads:
            if not self._append(draft, part, replace=original):
                await tell(interaction, "draft_too_large", size=MAX_FILE_BYTES >> 20)
                return
            draft.form_part = part
        elif original:
            draft.parts = [item for item in session.parts if item is not original]
            draft.form_part = None
        if draft.parts:
            await self._preview(session, draft=draft)
        else:
            await self._show(session, "compose", draft=draft)

    async def _submit(self, interaction, session):
        try:
            parts = await self._materials(session)
        except (*DISCORD_REQUEST_ERRORS, ValueError):
            await tell(interaction, "files_failed")
            return
        if self.sessions.get(session.user_id) is not session:
            return
        key, fields, accepted = await self.reports.submit(session, parts)
        if accepted or key == "closed":
            self._forget(session)
            await self._disable(session)
        if session.prompt is None:
            await tell(interaction, key, **fields)
            return
        try:
            await self._send_status(session.channel, session.guild_id, session.user_id, key, fields)
        except DISCORD_REQUEST_ERRORS:
            await tell(interaction, key, **fields)
