"""Report intake, private Discord delivery and moderation actions."""

from __future__ import annotations

import asyncio
import io
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from http import HTTPStatus
from uuid import uuid4
from weakref import WeakValueDictionary

import discord
from redbot.core import commands

from ..command_reply import channel_is_private
from ..discord_admission import Priority, for_bot
from ..storage import finish_worker
from .report_intake import MAX_ACCOUNTS, ReportIntake
from .report_store import MIRROR_UNDELIVERABLE, ReportEligibility, ReportStore
from .report_views import (
    NO_MENTIONS,
    ActionForm,
    ActionReview,
    CloseReportForm,
    ReportAction,
    ReporterReplyView,
    StaffReplyForm,
    StaffReportView,
    report_text,
    tell,
)

log = logging.getLogger("red.NHModeration.reports")
SHORTCUT_SOURCE_TTL = 900
REPLY_SECONDS = 300
DELIVERY_RECHECK = 10
MIRROR_NONCE_SECONDS = 30
MIRROR_HISTORY_PAGE = 100
FIELD_LIMIT = 1024
DESCRIPTION_LIMIT = 4096
EMBED_LIMIT = 6000
REQUIRED_DESTINATION_PERMISSIONS = (
    "view_channel",
    "send_messages",
    "embed_links",
    "attach_files",
    "create_public_threads",
    "send_messages_in_threads",
    "manage_threads",
    "read_message_history",
)
DISCORD_REQUEST_ERRORS = (discord.HTTPException, OSError, asyncio.TimeoutError)


class DestinationUnavailable(Exception):
    """Report projection is paused until its destination can be safely used."""


class DestinationGone(DestinationUnavailable):
    """The saved report destination was deleted."""


def report_channel_private(guild, channel):
    if not isinstance(channel, discord.TextChannel) or not channel_is_private(guild, channel):
        return False

    overwrites = channel.overwrites
    role_denies_manage = any(
        isinstance(role, discord.Role)
        and role != guild.default_role
        and overwrite.manage_messages is False
        for role, overwrite in overwrites.items()
    )
    for role in guild.roles:
        permissions = channel.permissions_for(role)
        if not permissions.view_channel or permissions.administrator:
            continue
        if not permissions.manage_messages:
            return False
        # A second role's deny can remove Manage Messages unless a role grants it in this channel
        if role_denies_manage and channel.overwrites_for(role).manage_messages is not True:
            return False
    # Only member overwrites and timeouts can remove the guarantees checked for roles above
    bot_member = guild.me

    def safe_member(member):
        if member == bot_member:
            return True
        permissions = channel.permissions_for(member)
        return not permissions.view_channel or permissions.manage_messages

    for target, overwrite in overwrites.items():
        if isinstance(target, discord.Object) and (
            target.type is discord.Role
            or overwrite.view_channel is True
            or overwrite.manage_messages is False
        ):
            return False
        if isinstance(target, discord.Member) and not safe_member(target):
            return False
    return all(
        safe_member(member) for member in guild.members if member.timed_out_until is not None
    )


def report_channel_ready(guild, channel):
    if (
        guild is None
        or guild.unavailable
        or guild.me is None
        or not report_channel_private(guild, channel)
    ):
        return False
    permissions = channel.permissions_for(guild.me)
    return all(getattr(permissions, permission) for permission in REQUIRED_DESTINATION_PERMISSIONS)


@dataclass
class ReplyLock:
    actor_id: int
    display_name: str
    token: str
    deadline: float
    sending: bool = False


class Reports:
    def __init__(self, cog, database):
        self.cog = cog
        self.bot = cog.bot
        self.store = ReportStore(database)
        self._intake = None
        self._views = ()
        self._worker = None
        self._running = False
        self._pending_cleanup: set[tuple[int, int]] = set()
        self._replies: dict[tuple[int, int], ReplyLock] = {}
        self._operations: WeakValueDictionary = WeakValueDictionary()
        self._in_flight: set[asyncio.Task] = set()
        self._shortcut_sources: OrderedDict[int, float] = OrderedDict()

    @property
    def active(self):
        return self._running

    @property
    def dm_available(self):
        return self._running and self.bot.get_cog("NHMisc") is not None

    @property
    def intake(self):
        if self._intake is None:
            self._intake = ReportIntake(self)
        return self._intake

    async def start(self):
        interrupted = await self.store.io(self.store.interrupted)
        self._pending_cleanup.update(map(self._key, interrupted))
        self._running = True
        self._views = (StaffReportView(), ReporterReplyView())
        for view in self._views:
            self.bot.add_view(view)
        self._worker = asyncio.create_task(self._recover(), name="nhmoderation-report-delivery")

    async def stop(self):
        self._running = False
        if self._worker is not None:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None
        for view in self._views:
            view.stop()
        self._views = ()
        if self._intake is not None:
            await self.intake.stop()
        if self._in_flight:
            await asyncio.gather(*self._in_flight, return_exceptions=True)
        self._replies.clear()

    def _time(self):
        return time.time()

    def _monotonic(self):
        return asyncio.get_running_loop().time()

    async def _finish(self, operation):
        task = asyncio.create_task(operation)
        self._in_flight.add(task)
        try:
            return await finish_worker(task)
        finally:
            self._in_flight.discard(task)

    @staticmethod
    def _key(report):
        return report["guild_id"], report["number"]

    def _lock(self, report):
        key = self._key(report)
        lock = self._operations.get(key)
        if lock is None:
            lock = self._operations[key] = asyncio.Lock()
        return lock

    def is_shortcut_source(self, message_id: int) -> bool:
        now = self._monotonic()
        while self._shortcut_sources:
            key, deadline = next(iter(self._shortcut_sources.items()))
            if deadline > now:
                break
            self._shortcut_sources.pop(key)
        return message_id in self._shortcut_sources

    async def shortcut(self, ctx):
        self.is_shortcut_source(ctx.message.id)
        self._shortcut_sources[ctx.message.id] = self._monotonic() + SHORTCUT_SOURCE_TTL
        self._shortcut_sources.move_to_end(ctx.message.id)
        if ctx.guild.me is not None and ctx.channel.permissions_for(ctx.guild.me).manage_messages:
            try:
                await for_bot(self.bot).run_scoped(
                    Priority.REPLY,
                    ("delete-message", ctx.channel.id),
                    ctx.message.delete,
                )
            except DISCORD_REQUEST_ERRORS:
                pass
        if not self.dm_available:
            return "unavailable"
        await self.intake.start_shortcut(ctx.guild, ctx.author)
        return "use_dm"

    async def destination(self, guild):
        live_guild = self.bot.get_guild(guild.id)
        if live_guild is None or live_guild.unavailable:
            return None
        channel_id = await self.cog.config.guild(live_guild).report_channel_id()
        return self._parent(live_guild.id, channel_id)

    def _parent(self, guild_id, channel_id):
        guild = self.bot.get_guild(guild_id)
        if guild is None or not channel_id:
            return None
        channel = guild.get_channel(channel_id)
        return channel if report_channel_ready(guild, channel) else None

    async def _summary_lost(self, report):
        # The thread may still exist and have private notes waiting for delivery
        key = self._key(report)
        await self.store.io(self.store.destination_lost, key, self._time(), summary_only=True)
        self._replies.pop(key, None)

    async def _check_open_summary(self, guild, number):
        # A deletion while the bot was offline can otherwise block the next report indefinitely
        report = await self.store.io(self.store.report, guild.id, number)
        if not report or report["state"] != "open":
            return
        async with self._lock(report):
            try:
                channel = self._report_channel(report)
                await for_bot(self.bot).run_scoped(
                    Priority.REPLY,
                    ("fetch-message", channel.id),
                    channel.fetch_message,
                    report["summary_id"],
                )
            except (discord.NotFound, DestinationGone):
                await self._summary_lost(report)
            except (*DISCORD_REQUEST_ERRORS, DestinationUnavailable):
                # A temporary outage or permission change does not establish deletion
                pass

    async def eligibility(self, guild, reporter_id):
        result = await self.store.io(self.store.eligibility, guild.id, reporter_id, self._time())
        if result.state == "open":
            await self._check_open_summary(guild, result.number)
            result = await self.store.io(
                self.store.eligibility, guild.id, reporter_id, self._time()
            )
        if result.state != "ready":
            return result
        if guild.get_member(reporter_id) is None or not await self.destination(guild):
            return ReportEligibility("paused")
        return result

    async def delete_user(self, user_id, *, requester):
        if self._intake is not None:
            self.intake.delete_user(user_id)
        for key, lock in tuple(self._replies.items()):
            if lock.actor_id == user_id:
                if lock.sending:
                    lock.display_name = report_text("deleted_actor")
                else:
                    del self._replies[key]
        await self.store.io(
            self.store.delete_user,
            user_id,
            requester=requester,
            team_label=report_text("team_name"),
        )

    async def delete_guild(self, guild_id):
        if self._intake is not None:
            self.intake.delete_guild(guild_id)
        for key in list(self._replies):
            if key[0] == guild_id:
                self._replies.pop(key, None)
        await self.store.io(self.store.delete_guild, guild_id)

    async def submit(self, session, parts):
        guild = self.bot.get_guild(session.guild_id)
        if not self._running or guild is None or not parts:
            return "unavailable", {}, False
        fields = {"number": session.number, "guild": discord.utils.escape_markdown(guild.name)}
        if session.number is not None:
            report = await self.store.io(self.store.report, guild.id, session.number)
            if (
                report is None
                or report["reporter_id"] != session.user_id
                or report["state"] != "open"
            ):
                return "closed", {}, False
            return await self._finish(self._reporter_reply(report, parts, fields))
        return await self._submit_new(guild, session, parts, fields)

    async def _submit_new(self, guild, session, parts, fields):
        reporter_id = session.user_id
        destination = await self.destination(guild)
        if destination is None or guild.get_member(reporter_id) is None:
            return "unavailable", {}, False
        result = await self.store.io(
            self.store.reserve,
            guild.id,
            reporter_id,
            destination.id,
            self._time(),
        )
        if result.state != "reserved":
            key, values = self.intake.eligibility_message(result, guild.name)
            return key, values, False
        report = await self.store.io(self.store.report, guild.id, result.number)
        success = await self._finish(
            self._publish_new(report, parts, session.title, session.accounts)
        )
        if not success:
            return "intake_failed", {}, False
        return "intake_received", {**fields, "number": result.number}, True

    async def _reporter_reply(self, report, parts, fields):
        async with self._lock(report):
            ids = await self.store.io(self.store.add_reporter_messages, report, parts, self._time())
            if not ids:
                return "closed", {}, False
            complete = await self._mirror_report(report)
            if await self.store.io(self.store.undeliverable, ids):
                return "reporter_reply_failed", fields, True
            return ("reporter_reply_received" if complete else "reporter_reply_retry"), fields, True

    def _report_channel(self, report):
        guild = self.bot.get_guild(report["guild_id"])
        if (
            guild is not None
            and not guild.unavailable
            and guild.get_channel(report["channel_id"]) is None
        ):
            raise DestinationGone
        parent = self._parent(report["guild_id"], report["channel_id"])
        if parent is None:
            raise DestinationUnavailable
        return parent

    async def _live_thread(self, report):
        parent = self._report_channel(report)
        if not report["thread_id"]:
            raise DestinationUnavailable
        guild = parent.guild
        thread = guild.get_thread(report["thread_id"])
        if thread is None:
            thread = await for_bot(self.bot).run_scoped(
                Priority.REPLY,
                ("fetch-channel", report["thread_id"]),
                guild.fetch_channel,
                report["thread_id"],
            )
        if not isinstance(thread, discord.Thread) or thread.parent_id != parent.id:
            raise DestinationUnavailable
        return thread

    @staticmethod
    def _receipt_url(report, entry=None):
        # The URL survives a history fetch without adding a delivery ID to the visible text
        channel_id = report["thread_id"] if entry else report["channel_id"]
        token = entry or report["summary_marker"]
        return f"https://discord.com/channels/{report['guild_id']}/{channel_id}#report-{token}"

    @staticmethod
    def _accounts(rows):
        return tuple(
            int(row["content"]) for row in rows if row["kind"] == "account" and row["content"]
        )

    def _summary(
        self, report, *, subject, accounts, body, operations=(), closure=None, overflow=False
    ):
        closed = closure is not None
        header = report_text("report_subtitle", reporter=f"<@{report['reporter_id']}>")
        embed = discord.Embed(
            description=report_text(
                "summary_subject" if subject else "summary_body",
                header=header,
                subject=discord.utils.escape_markdown(subject),
                body=body,
            ),
            colour=0x888B99 if closed else 0x8592FF,
            url=self._receipt_url(report),
        )
        # A title would turn the recovery marker into a clickable link
        embed.set_author(
            name=report_text(
                "summary_title",
                number=report["number"],
                status=report_text("status_closed" if closed else "status_open"),
            )
        )
        if overflow:
            embed.set_footer(text=report_text("overflow"))
        if accounts:
            guild = self.bot.get_guild(report["guild_id"])
            labels = [
                f"<@{uid}>"
                if guild
                and (guild.get_member(uid) or any(op["target_id"] == uid for op in operations))
                else report_text("missing_member", user_id=uid)
                for uid in accounts
            ]
            embed.add_field(name=report_text("accounts"), value=" ".join(labels), inline=False)
        grouped = {}
        for op in operations:
            if op["state"] == "done":
                key = op["case_number"], op["action"], op["actor_id"]
                grouped.setdefault(key, []).append(op["target_id"])
        if grouped:
            lines = [
                report_text(
                    "action_result",
                    number=number,
                    action=report_text(action),
                    accounts=" ".join(f"<@{uid}>" for uid in targets),
                    moderator=f"<@{actor}>" if actor else report_text("deleted_actor"),
                )
                for (number, action, actor), targets in grouped.items()
            ]
            embed.add_field(name=report_text("results"), value="\n".join(lines), inline=False)
        pending = [f"<@{op['target_id']}>" for op in operations if op["state"] == "pending"]
        if pending:
            embed.add_field(
                name=report_text("pending_cases"), value=" ".join(pending), inline=False
            )
        if closed:
            actor = closure["actor_id"]
            footer = report_text(
                "mirror_close", moderator=f"<@{actor}>" if actor else report_text("deleted_actor")
            )
            if closure["delivery"] in {"failed", "uncertain"}:
                footer += " · " + report_text("mirror_" + closure["delivery"])
            embed.add_field(name=report_text("status_closed"), value=footer, inline=False)
        return embed

    @staticmethod
    def _closing_content(embed, closure):
        if not closure or not closure["content"]:
            return None
        outgoing = closure["content"]
        label = report_text("closing_dm")
        if len(embed) + len(outgoing) + 2 * len(label) > EMBED_LIMIT:
            return report_text("mirror_body", heading=label, body=outgoing)
        for start in range(0, len(outgoing), FIELD_LIMIT):
            embed.add_field(name=label, value=outgoing[start : start + FIELD_LIMIT], inline=False)
        return None

    async def _refresh_summary(self, report) -> str | None:
        """Return a notice for the moderator if the summary could not be updated."""
        rows, operations = await self.store.io(self.store.summary, report)
        closure = next((row for row in rows if row["kind"] == "close"), None)
        subject = next((row["content"] for row in rows if row["kind"] == "subject"), "")
        body = "\n".join(
            row["content"]
            for row in rows
            if row["kind"] == "submission"
            and row["mirror_id"] == report["summary_id"]
            and row["content"]
        )
        embed = self._summary(
            report,
            subject=subject,
            accounts=self._accounts(rows),
            body=body,
            operations=operations,
            closure=closure,
            overflow=any(
                row["kind"] == "submission" and row["mirror_id"] != report["summary_id"]
                for row in rows
            ),
        )

        content = self._closing_content(embed, closure)

        async def edit():
            channel = self._report_channel(report)
            view = None if closure else self._controls(self._accounts(rows), operations)
            try:
                await channel.get_partial_message(report["summary_id"]).edit(
                    embed=embed,
                    allowed_mentions=NO_MENTIONS,
                    content=content,
                    view=view,
                )
            finally:
                if view:
                    view.stop()

        try:
            await for_bot(self.bot).run_scoped(
                Priority.REPLY, ("edit-message", report["channel_id"]), edit
            )
        except (discord.NotFound, DestinationGone):
            await self._summary_lost(report)
            return "summary_gone"
        except (*DISCORD_REQUEST_ERRORS, DestinationUnavailable):
            return "summary_pending"
        pending = [op["entry"] for op in operations if op["state"] == "pending"]
        await self.store.io(self.store.summary_delivered, report, pending)
        return None

    @staticmethod
    def _controls(accounts, operations=()):
        handled = {op["target_id"] for op in operations}
        # Membership can change after publication. Resolve current members when opening the form
        return StaffReportView(has_targets=bool(set(accounts) - handled))

    async def _publish_new(self, report, parts, subject, accounts):
        key = self._key(report)
        body = ""
        header = self._summary(report, subject=subject, accounts=(), body="")
        budget = DESCRIPTION_LIMIT - len(header.description)
        included = 0
        for part in parts:
            combined = "\n".join(filter(None, (body, part.content)))
            if len(combined) > budget:
                break
            body = combined
            included += 1
        embed = self._summary(report, subject=subject, accounts=accounts, body=body)
        if included < len(parts):
            embed.set_footer(text=report_text("overflow"))
        async with self._lock(report):
            try:

                async def publish():
                    destination = await self._active_destination(report)
                    await self.store.io(self.store.start_summary, *key, self._time())
                    if self._parent(report["guild_id"], report["channel_id"]) is None:
                        await self.store.io(self.store.start_summary, *key, None)
                        raise DestinationUnavailable
                    view = self._controls(accounts)
                    uploads = [
                        discord.File(io.BytesIO(data), filename=name)
                        for part in parts[:included]
                        for name, data in part.files
                    ]
                    try:
                        return await destination.send(
                            embed=embed,
                            files=uploads,
                            allowed_mentions=NO_MENTIONS,
                            view=view,
                            nonce=report["summary_marker"],
                        )
                    except discord.HTTPException as error:
                        if self._definite_http_failure(error):
                            await self.store.io(self.store.start_summary, *key, None)
                        raise
                    finally:
                        view.stop()
                        for upload in uploads:
                            upload.close()

                summary = await for_bot(self.bot).run_message(
                    Priority.REPLY, report["channel_id"], publish
                )
                await self.store.io(self.store.update_destination, *key, summary.id)

                async def create():
                    await self._active_destination(report)
                    return await summary.create_thread(
                        name=report_text("report_title", number=report["number"])
                    )

                thread = await for_bot(self.bot).run_scoped(
                    Priority.REPLY,
                    ("create-thread", report["channel_id"]),
                    create,
                )
                await self.store.io(self.store.update_destination, *key, summary.id, thread.id)
                report = await self.store.io(self.store.report, *key)
                ids = await self.store.io(
                    self.store.add_reporter_messages,
                    report,
                    parts,
                    self._time(),
                    intake=True,
                    subject=subject,
                    accounts=accounts,
                    included=included,
                )
                for entry in ids:
                    if not await self._mirror_one(report, entry, intake=True):
                        raise DestinationUnavailable
                if await self.store.io(self.store.accept, *key, self._time()):
                    return True
            except (*DISCORD_REQUEST_ERRORS, DestinationUnavailable):
                pass
            current = await self.store.io(self.store.report, *key)
            if current is not None and not await self._abandon(current):
                self._pending_cleanup.add(key)
            return False

    async def _active_destination(self, report):
        guild = self.bot.get_guild(report["guild_id"])
        channel = (
            await self.destination(guild)
            if guild and guild.get_member(report["reporter_id"])
            else None
        )
        if (
            channel is None
            or channel.id != report["channel_id"]
            or not await self.store.io(self.store.reservation_active, *self._key(report))
            or self._parent(report["guild_id"], report["channel_id"]) is None
        ):
            raise DestinationUnavailable
        return channel

    async def _abandon(self, report):
        guild = self.bot.get_guild(report["guild_id"])
        channel = guild.get_channel(report["channel_id"]) if guild else None
        has_projection = report["summary_id"] or report["summary_started_at"] is not None
        if has_projection and (guild is None or guild.unavailable):
            return False
        if has_projection and channel is not None:
            try:
                cleaned = await self._delete_abandoned_projection(report, guild, channel)
            except (discord.Forbidden, DestinationUnavailable):
                return await self._release_obsolete_intake(report)
            except DISCORD_REQUEST_ERRORS:
                return False
            if not cleaned:
                return False
        await self.store.io(self.store.abandon, *self._key(report))
        return True

    async def _delete_abandoned_projection(self, report, guild, channel):
        summary_id, recorded_thread_id = report["summary_id"], report["thread_id"]
        started_at = report["summary_started_at"]
        if summary_id is None and started_at is not None:
            marker = self._receipt_url(report)
            summary_id = await self._find_receipt(report, channel, marker, started_at)
            if summary_id is None:
                return started_at + MIRROR_NONCE_SECONDS <= self._time()
        gate = for_bot(self.bot)
        try:
            # A starter message and its discussion thread share the same snowflake
            thread_id = recorded_thread_id or summary_id
            thread = guild.get_thread(thread_id)
            if thread is None and (recorded_thread_id or report["summary_id"]):
                thread = await gate.run_scoped(
                    Priority.BACKGROUND,
                    ("fetch-channel", thread_id),
                    guild.fetch_channel,
                    thread_id,
                )
            if isinstance(thread, discord.Thread) and thread.parent_id == channel.id:
                await gate.run_scoped(
                    Priority.BACKGROUND, ("delete-channel", thread.id), thread.delete
                )
        except discord.NotFound:
            pass
        try:
            message = channel.get_partial_message(summary_id)
            await gate.run_scoped(
                Priority.BACKGROUND, ("delete-message", channel.id), message.delete
            )
        except discord.NotFound:
            pass
        return True

    async def _release_obsolete_intake(self, report):
        last_attempt = report["summary_started_at"] or report["created_at"]
        if self._time() < last_attempt + MIRROR_NONCE_SECONDS:
            return False
        await self.store.io(self.store.abandon, *self._key(report))
        return True

    def _require_thread_parent(self, report, thread):
        if (
            self._parent(report["guild_id"], report["channel_id"]) is None
            or thread.parent_id != report["channel_id"]
        ):
            raise DestinationUnavailable

    async def _find_receipt(self, report, channel, marker, started_at):
        gate = for_bot(self.bot)
        bot_id = self.bot.user.id
        after = discord.Object(
            discord.utils.time_snowflake(datetime.fromtimestamp(started_at - 5, timezone.utc))
        )

        async def page(cursor):
            if isinstance(channel, discord.Thread):
                self._require_thread_parent(report, channel)
            elif self._parent(report["guild_id"], report["channel_id"]) is None:
                raise DestinationUnavailable
            return [
                message
                async for message in channel.history(
                    limit=MIRROR_HISTORY_PAGE,
                    after=cursor,
                    oldest_first=True,
                )
            ]

        while True:
            messages = await gate.run_scoped(
                Priority.BACKGROUND, ("history", channel.id), page, after
            )
            for message in messages:
                if message.author.id == bot_id and any(
                    embed.url == marker for embed in message.embeds
                ):
                    return message.id
            if len(messages) < MIRROR_HISTORY_PAGE:
                return None
            after = discord.Object(id=messages[-1].id)

    def _thread_embed(self, report, row, thread, marker):
        kind = row["kind"]
        incoming = kind in {"reporter", "submission"}
        continued = bool(
            thread.last_message_id and row["previous"] == thread.last_message_id and row["content"]
        )
        embed = discord.Embed(
            description=row["content"] or None,
            colour=0x5CC7BC if incoming else 0xE2B561 if kind == "note" else 0x909BF7,
            url=marker,
        )
        if not continued and kind == "reporter":
            guild = self.bot.get_guild(report["guild_id"])
            reporter = guild.get_member(report["reporter_id"]) if guild else None
            embed.set_author(
                name=report_text(
                    "mirror_reporter",
                    reporter=reporter.display_name if reporter else report["reporter_id"],
                )
            )
        elif not continued and kind == "submission":
            embed.set_author(name=report_text("mirror_submission"))
        elif not continued:
            if kind == "moderator" and row["sender"] != report_text("team_name"):
                kind = "signed"
            heading = report_text(
                f"mirror_{kind}",
                reporter=f"<@{report['reporter_id']}>",
                moderator=f"<@{row['actor_id']}>"
                if row["actor_id"]
                else report_text("deleted_actor"),
                sender=report_text("team_name"),
            )
            embed.description = report_text("mirror_body", heading=heading, body=row["content"])
        if row["delivery"] in {"failed", "uncertain"}:
            embed.set_footer(text=report_text("mirror_" + row["delivery"]))

        return embed

    async def _mirror_one(self, report, entry, *, intake=False):
        pending = await self.store.io(self.store.mirror, entry)
        if pending is None or pending[0]["delivery"] == "sending":
            return pending is None
        row, files = pending
        if row["kind"] in {"account", "review", "close"}:
            return await self._refresh_summary(report) != "summary_pending"
        return await self._send_thread_entry(report, row, files, intake)

    async def _send_thread_entry(self, report, row, files, intake):
        entry = row["id"]
        marker = self._receipt_url(report, entry)
        try:
            thread = await self._live_thread(report)
            started_at = row["mirror_started_at"]
            if started_at is not None and started_at + MIRROR_NONCE_SECONDS <= self._time():
                confirmed = await self._find_receipt(report, thread, marker, started_at)
                if confirmed is not None:
                    await self.store.io(self.store.record_mirror, row["entries"], confirmed)
                    return True
                await self.store.io(self.store.reset_mirror, entry)
            embed = self._thread_embed(report, row, thread, marker)

            async def reopen():
                self._require_thread_parent(report, thread)
                return await thread.edit(archived=False)

            if thread.archived:
                thread = await for_bot(self.bot).run_scoped(
                    Priority.REPLY,
                    ("edit-thread", thread.id),
                    reopen,
                )

            async def publish():
                if intake:
                    await self._active_destination(report)
                self._require_thread_parent(report, thread)
                if thread.archived:
                    raise DestinationUnavailable
                uploads = [
                    discord.File(io.BytesIO(file["content"]), filename=file["filename"])
                    for file in files
                ]
                try:
                    return await thread.send(
                        embeds=[embed],
                        files=uploads,
                        nonce=f"nhr-{entry}",
                        allowed_mentions=NO_MENTIONS,
                    )
                finally:
                    for upload in uploads:
                        upload.close()

            await self.store.io(self.store.start_mirror, entry, self._time())
            mirror = await for_bot(self.bot).run_message(Priority.REPLY, thread.id, publish)
        except (DestinationGone, discord.NotFound):
            if not intake:
                await self.store.io(self.store.destination_lost, self._key(report), self._time())
            return not intake
        except discord.HTTPException as error:
            terminal = not intake and error.status in {
                HTTPStatus.BAD_REQUEST,
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
            }
            if terminal:
                await self.store.io(self.store.record_mirror, row["entries"], MIRROR_UNDELIVERABLE)
            return terminal
        except (*DISCORD_REQUEST_ERRORS, DestinationUnavailable):
            return False
        await self.store.io(self.store.record_mirror, row["entries"], mirror.id)
        return True

    async def _mirror_report(self, report):
        entries = await self.store.io(self.store.report_mirrors, *self._key(report))
        for entry in entries:
            if not await self._mirror_one(report, entry):
                return False
        return True

    def _staff_allowed(self, interaction, report):
        guild = self.bot.get_guild(report["guild_id"])
        if guild is None or not self._running or interaction.guild_id != guild.id:
            return False
        member = guild.get_member(interaction.user.id)
        parent = self._parent(guild.id, report["channel_id"])
        if member is None or parent is None or interaction.channel_id != parent.id:
            return False
        permissions = parent.permissions_for(member)
        return permissions.view_channel and permissions.manage_messages

    async def begin_action(self, interaction, kind):
        report = await self._staff_report(interaction)
        if report is None:
            await tell(interaction, "stale")
            return
        await self.open_action(interaction, report, ReportAction(kind))

    async def _action_error(self, interaction, report, action):
        if not self._staff_allowed(interaction, report):
            return "forbidden"
        guild = interaction.guild
        if await self.bot.cog_disabled_in_guild(self.cog, guild):
            return "forbidden"
        current = await self.store.io(self.store.report, *self._key(report))
        if (
            not current
            or current["summary_id"] != report["summary_id"]
            or current["state"] != "open"
        ):
            return "closed"
        if action.kind != "link" and not self.cog.sanctions.enabled(guild.id):
            return "not_ready"
        if action.kind == "ban" and not guild.me.guild_permissions.ban_members:
            return "no_ban_permission"
        return None

    async def _targets(self, report):
        rows, operations = await self.store.io(self.store.summary, report)
        handled = {op["target_id"] for op in operations}
        return self._accounts(rows), handled

    async def open_action(self, interaction, report, action, *, review=None):
        if error := await self._action_error(interaction, report, action):
            await tell(interaction, error)
            return
        linked, handled = await self._targets(report)
        members = [
            member
            for uid in linked
            if uid not in handled and (member := interaction.guild.get_member(uid)) is not None
        ]
        if action.kind == "link" and len(linked) >= MAX_ACCOUNTS:
            await tell(interaction, "too_many")
        elif action.kind != "link" and not members:
            await tell(interaction, "no_targets")
        else:
            await interaction.response.send_modal(
                ActionForm(self, report, action, members, review=review)
            )

    async def _selection_error(self, interaction, report, action):
        if error := await self._action_error(interaction, report, action):
            return error
        linked, handled = await self._targets(report)
        if action.kind == "link":
            if action.targets[0] in linked:
                return "already_linked"
            if len(linked) >= MAX_ACCOUNTS:
                return "too_many"
        elif not set(action.targets) <= set(linked) - handled:
            return "changed"
        if any(interaction.guild.get_member(uid) is None for uid in action.targets):
            return "unverified"
        return None

    async def review_action(self, interaction, report, action, *, previous=None):
        if error := await self._selection_error(interaction, report, action):
            await tell(interaction, error)
            return
        embed = discord.Embed(
            title=report_text(
                "review_title", action=report_text(action.kind), number=report["number"]
            ),
            description="\n".join(
                report_text("review_user", account=f"<@{uid}>", user_id=uid)
                for uid in action.targets
            ),
        )
        if action.kind == "link":
            embed.set_footer(text=report_text("review_link"))
        else:
            if action.kind == "ban":
                days = action.amount
                value = report_text(
                    "keep" if not days else "day" if days == 1 else "days", days=days
                )
                embed.add_field(name=report_text("delete"), value=value, inline=False)
            else:
                embed.add_field(name=report_text("points"), value=str(action.amount), inline=False)
            if action.reason:
                embed.add_field(
                    name=report_text("review_reason"), value=action.reason, inline=False
                )
            if action.outgoing:
                for start in range(0, len(action.outgoing), FIELD_LIMIT):
                    embed.add_field(
                        name=report_text("closing_dm"),
                        value=action.outgoing[start : start + FIELD_LIMIT],
                        inline=False,
                    )
            status = report_text("review_close" if action.close else "review_open")
            if len(action.targets) > 1:
                status += " · " + report_text("review_group")
            embed.set_footer(text=status)
        view = ActionReview(self, report, action, interaction.user.id)
        if previous is None:
            await interaction.response.send_message(
                embed=embed,
                view=view,
                ephemeral=True,
                allowed_mentions=NO_MENTIONS,
            )
        elif await previous.consume(interaction):
            await interaction.response.edit_message(
                embed=embed,
                view=view,
                allowed_mentions=NO_MENTIONS,
            )

    async def confirm_action(self, interaction, report, action):
        await interaction.response.defer()
        result = await self._finish(self._apply_action(interaction, report, action))
        await for_bot(self.bot).run_interaction_reply(
            interaction.edit_original_response,
            content=result,
            embed=None,
            view=None,
            allowed_mentions=NO_MENTIONS,
        )

    async def _apply_action(self, interaction, report, action):
        async with self._lock(report):
            if error := await self._selection_error(interaction, report, action):
                return report_text(error)
            link = action.kind == "link"
            requests = await self.store.io(
                self.store.record_actions,
                report,
                interaction.user.id,
                action.targets,
                self._time(),
                link=link,
            )
            if not requests:
                return report_text("closed")
            if link:
                result = report_text(
                    "account_added", account=f"<@{action.targets[0]}>", number=report["number"]
                )
            else:
                await self._issue(interaction, report, action, requests)
                _, operations = await self.store.io(self.store.summary, report)
                successful = {
                    op["target_id"]: op["case_number"]
                    for op in operations
                    if op["state"] == "done" and op["target_id"] in requests
                }
                failed = [uid for uid in requests if uid not in successful]
                lines = []
                if successful:
                    lines.append(
                        report_text(
                            "action_result",
                            action=report_text(action.kind),
                            number=next(iter(successful.values())),
                            accounts=" ".join(f"<@{uid}>" for uid in successful),
                            moderator=f"<@{interaction.user.id}>",
                        )
                    )
                if failed:
                    lines.append(
                        report_text(
                            "failed_targets", accounts=" ".join(f"<@{uid}>" for uid in failed)
                        )
                    )
                elif action.close and self._staff_allowed(interaction, report):
                    key = await self._close_locked(interaction, report, action.outgoing, "")
                    return "\n".join([*lines, report_text(key)])
                result = "\n".join(lines)
            if notice := await self._refresh_summary(report):
                result += "\n" + report_text(notice)
            return result

    async def _issue(self, interaction, report, action, requests):
        guild = interaction.guild
        actor = guild.get_member(interaction.user.id)
        sanctions = self.cog.sanctions
        group = f"report:{interaction.id}" if len(requests) > 1 else None
        reason = action.reason or None

        def authorized():
            return self._staff_allowed(interaction, report) and (
                action.kind != "ban" or guild.me.guild_permissions.ban_members
            )

        async def issue_one(uid):
            target = guild.get_member(uid)
            if target is None or not authorized():
                return
            try:
                await sanctions.execute(
                    guild=guild,
                    target=target,
                    actor=actor,
                    action=action.kind,
                    reason=reason,
                    request_id=requests[uid],
                    group_key=group,
                    days=action.amount if action.kind == "ban" else 0,
                    points=action.amount if action.kind == "warning" else None,
                    authorized=authorized,
                )
            except commands.UserFeedbackCheckFailure:
                # The durable operation record determines which targets actually succeeded
                return

        if not actor or not authorized():
            return
        if not group:
            await issue_one(action.targets[0])
        elif action.kind == "warning":
            try:
                await sanctions.warn_group(
                    guild,
                    actor,
                    requests,
                    group,
                    reason,
                    points=action.amount,
                    members_only=True,
                    authorized=authorized,
                )
            except commands.UserFeedbackCheckFailure:
                return
        else:
            async with sanctions.massban(guild, group):
                for uid in requests:
                    await issue_one(uid)

    async def _staff_report(self, interaction):
        if interaction.guild is None or interaction.message is None:
            return None
        return await self.store.io(
            self.store.from_summary, interaction.guild.id, interaction.message.id
        )

    def _reply_lock(self, report):
        key = self._key(report)
        lock = self._replies.get(key)
        if lock is not None and not lock.sending and lock.deadline <= self._monotonic():
            del self._replies[key]
            return None
        return lock

    def _release_reply(self, report, token):
        lock = self._replies.get(self._key(report))
        if lock is not None and lock.token == token:
            self._replies.pop(self._key(report), None)

    async def begin_staff_reply(self, interaction):
        report = await self._staff_report(interaction)
        if report is None or not self._staff_allowed(interaction, report):
            await tell(interaction, "forbidden")
            return
        if report["state"] != "open":
            await tell(interaction, "staff_preparing" if report["state"] == "pending" else "closed")
            return
        lock = self._reply_lock(report)
        if lock and (lock.sending or lock.actor_id != interaction.user.id):
            await tell(
                interaction, "busy", moderator=discord.utils.escape_markdown(lock.display_name)
            )
            return
        lock = ReplyLock(
            interaction.user.id,
            interaction.user.display_name,
            uuid4().hex,
            self._monotonic() + REPLY_SECONDS,
        )
        self._replies[self._key(report)] = lock
        try:
            await interaction.response.send_modal(StaffReplyForm(self, report, lock, REPLY_SECONDS))
        except DISCORD_REQUEST_ERRORS:
            self._release_reply(report, lock.token)
            raise

    async def send_staff_reply(self, interaction, report, token, sender, body):
        lock = self._reply_lock(report)
        if (
            lock is None
            or lock.token != token
            or lock.actor_id != interaction.user.id
            or lock.sending
        ):
            await tell(interaction, "reply_expired")
            return
        body = body.strip()
        if not body:
            self._release_reply(report, token)
            await tell(interaction, "empty_staff_reply")
            return
        lock.sending = True
        try:
            await interaction.response.defer(ephemeral=True)
            key = await self._finish(
                self._deliver_staff_reply(interaction, report, token, sender, body)
            )
            await tell(interaction, key)
        finally:
            self._release_reply(report, token)

    async def _deliver_staff_reply(self, interaction, report, token, sender, body):
        async with self._lock(report):
            if not self._staff_allowed(interaction, report):
                return "forbidden"
            entry = await self.store.io(
                self.store.add_moderator_reply,
                self._key(report),
                interaction.user.id,
                sender,
                body,
                now=self._time(),
            )
            if entry is None:
                return "closed"
            state = await self._send_dm(report, entry, sender, body, interaction)
            self._release_reply(report, token)
            await self._mirror_report(report)
            return {
                "confirmed": "staff_reply_delivered",
                "failed": "staff_reply_failed",
                "uncertain": "staff_reply_uncertain",
            }[state]

    async def begin_close(self, interaction):
        report = await self._staff_report(interaction)
        if report is None or not self._staff_allowed(interaction, report):
            await tell(interaction, "forbidden")
        elif report["state"] != "open":
            await tell(interaction, "staff_preparing" if report["state"] == "pending" else "closed")
        else:
            await interaction.response.send_modal(CloseReportForm(self, report))

    async def close_report(self, interaction, report, outgoing, note):
        await interaction.response.defer(ephemeral=True)
        key = await self._finish(self._close(interaction, report, outgoing.strip(), note.strip()))
        await tell(interaction, key)

    async def _close(self, interaction, report, outgoing, note):
        async with self._lock(report):
            if not self._staff_allowed(interaction, report):
                return "forbidden"
            return await self._close_locked(interaction, report, outgoing, note)

    async def _close_locked(self, interaction, report, outgoing, note):
        key = self._key(report)
        entry = await self.store.io(
            self.store.close,
            key,
            interaction.user.id,
            self._time(),
            outgoing=outgoing,
            note=note,
        )
        if entry is None:
            return "closed"
        self._replies.pop(key, None)
        await self._send_dm(report, entry, None, outgoing, interaction)
        if await self._project_close(report):
            return "staff_close_done"
        return "staff_close_projecting"

    @staticmethod
    def _definite_http_failure(error):
        return (
            HTTPStatus.BAD_REQUEST <= error.status < HTTPStatus.INTERNAL_SERVER_ERROR
            and error.status != HTTPStatus.TOO_MANY_REQUESTS
        )

    async def _send_dm(self, report, entry, sender, body, interaction):
        guild = self.bot.get_guild(report["guild_id"])
        gate = for_bot(self.bot)
        recipient = self.bot.get_user(report["reporter_id"])
        try:
            if guild is None:
                raise DestinationUnavailable
            if recipient is None:
                recipient = await gate.run_scoped(
                    Priority.REPLY,
                    ("fetch-user", report["reporter_id"]),
                    self.bot.fetch_user,
                    report["reporter_id"],
                )
            channel = recipient.dm_channel
            if channel is None:
                channel = await gate.run_scoped(
                    Priority.REPLY, ("create-dm", recipient.id), recipient.create_dm
                )
            heading = report_text(
                "reply_heading" if sender is not None else "close_heading",
                guild=discord.utils.escape_markdown(guild.name),
                number=report["number"],
                sender=discord.utils.escape_markdown(sender) if sender else None,
            )
            embed = discord.Embed(
                description=report_text("dm_body", heading=heading, body=body) if body else heading
            )

            async def publish():
                if not self._staff_allowed(interaction, report):
                    raise DestinationUnavailable
                view = ReporterReplyView() if sender is not None else None
                try:
                    return await channel.send(
                        embed=embed,
                        allowed_mentions=NO_MENTIONS,
                        nonce=f"nhr-dm-{entry}",
                        view=view,
                    )
                finally:
                    if view is not None:
                        view.stop()

            message = await gate.run_message(Priority.REPLY, channel.id, publish)
        except DestinationUnavailable:
            state, message = "failed", None
        except discord.HTTPException as error:
            state, message = "failed" if self._definite_http_failure(error) else "uncertain", None
        except (OSError, asyncio.TimeoutError):
            state, message = "uncertain", None
        else:
            state = "confirmed"
        await self.store.io(
            self.store.finish_dm, entry, state, self._time(), message.id if message else None
        )
        return state

    async def _project_close(self, report):
        gate = for_bot(self.bot)
        try:
            if not await self._mirror_report(report):
                return False
            thread = await self._live_thread(report)
            await gate.run_scoped(
                Priority.REPLY, ("edit-thread", thread.id), thread.edit, archived=True, locked=True
            )
        except (DestinationGone, discord.NotFound):
            await self.store.io(self.store.destination_lost, self._key(report), self._time())
        except (*DISCORD_REQUEST_ERRORS, DestinationUnavailable):
            return False
        await self.store.io(self.store.close_projected, *self._key(report))
        return True

    async def _recover_abandonment(self, key):
        report = await self.store.io(self.store.report, *key)
        if report is None or report["state"] != "pending":
            return True
        async with self._lock(report):
            return await self._abandon(report)

    async def _recover(self):
        await self.bot.wait_until_ready()
        while self._running:
            try:
                for key in sorted(self._pending_cleanup, reverse=True):
                    if await self._recover_abandonment(key):
                        self._pending_cleanup.discard(key)
                for item in await self.store.io(self.store.pending_report_mirrors):
                    async with self._lock(item):
                        await self._mirror_report(item)
                for item in await self.store.io(self.store.closures):
                    async with self._lock(item):
                        await self._project_close(item)
            except Exception:
                log.exception("Private report delivery recovery failed")
            await asyncio.sleep(DELIVERY_RECHECK)
