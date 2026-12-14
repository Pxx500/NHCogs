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

from ..command_reply import channel_is_private
from ..discord_admission import Priority, for_bot
from ..storage import finish_worker
from .report_intake import ReportIntake
from .report_store import MIRROR_UNDELIVERABLE, ReportEligibility, ReportStore
from .report_views import (
    NO_MENTIONS,
    CloseReportForm,
    ReplyChoice,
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
    return all(safe_member(member) for member in guild.members if member.timed_out_until is not None)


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
    form_open: bool = False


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

    async def eligibility(self, guild, reporter_id):
        result = await self.store.io(self.store.eligibility, guild.id, reporter_id, self._time())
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
        return await self._submit_new(guild, session.user_id, parts, fields)

    async def _submit_new(self, guild, reporter_id, parts, fields):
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
        success = await self._finish(self._publish_new(report, parts))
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

    async def _live_thread(self, report):
        guild = self.bot.get_guild(report["guild_id"])
        if (
            guild is not None
            and not guild.unavailable
            and guild.get_channel(report["channel_id"]) is None
        ):
            raise DestinationGone
        parent = self._parent(report["guild_id"], report["channel_id"])
        if parent is None or not report["thread_id"]:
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

    def _summary(self, report, state):
        marker = report_text("summary_reference", reference=report["summary_marker"])
        return discord.Embed(
            title=report_text("report_title", number=report["number"]),
            description=report_text(
                "report_subtitle",
                reporter=f"<@{report['reporter_id']}>",
                status=report_text(f"status_{state}"),
            ),
        ).set_footer(text=marker)

    async def _publish_new(self, report, parts):
        key = self._key(report)
        async with self._lock(report):
            try:

                async def publish():
                    destination = await self._active_destination(report)
                    await self.store.io(self.store.start_summary, *key, self._time())
                    if self._parent(report["guild_id"], report["channel_id"]) is None:
                        await self.store.io(self.store.start_summary, *key, None)
                        raise DestinationUnavailable
                    view = StaffReportView()
                    try:
                        return await destination.send(
                            embed=self._summary(report, "open"),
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
                    self.store.add_reporter_messages, report, parts, self._time(), intake=True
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
            marker = report_text("summary_reference", reference=report["summary_marker"])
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
                    embed.footer.text and embed.footer.text.endswith(marker)
                    for embed in message.embeds
                ):
                    return message.id
            if len(messages) < MIRROR_HISTORY_PAGE:
                return None
            after = discord.Object(id=messages[-1].id)

    async def _mirror_one(self, report, entry, *, intake=False):
        pending = await self.store.io(self.store.mirror, entry)
        if pending is None or pending[0]["delivery"] == "sending":
            return pending is None
        row, files = pending
        marker = report_text("mirror_reference", number=entry)
        try:
            thread = await self._live_thread(report)
            started_at = row["mirror_started_at"]
            if started_at is not None and started_at + MIRROR_NONCE_SECONDS <= self._time():
                confirmed = await self._find_receipt(report, thread, marker, started_at)
                if confirmed is not None:
                    await self.store.io(self.store.record_mirror, entry, confirmed)
                    return True
                await self.store.io(self.store.reset_mirror, entry)
            heading = report_text(
                f"mirror_{row['kind']}",
                reporter=f"<@{report['reporter_id']}>",
                moderator=f"<@{row['actor_id']}>"
                if row["actor_id"]
                else report_text("deleted_actor"),
                sender=discord.utils.escape_markdown(row["sender"]) if row["sender"] else None,
            )
            footer = marker
            if row["delivery"] in {"failed", "uncertain"}:
                outcome = report_text("mirror_" + row["delivery"])
                footer = f"{outcome} | {marker}"
            embeds = [discord.Embed(description=heading).set_footer(text=footer)]
            if row["content"].strip():
                embeds.append(discord.Embed(description=row["content"]))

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
                        embeds=embeds,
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
                await self.store.io(self.store.record_mirror, entry, MIRROR_UNDELIVERABLE)
            return terminal
        except (*DISCORD_REQUEST_ERRORS, DestinationUnavailable):
            return False
        await self.store.io(self.store.record_mirror, entry, mirror.id)
        return True

    async def _mirror_report(self, report):
        entries = await self.store.io(self.store.report_mirrors, *self._key(report))
        for entry in entries:
            if not await self._mirror_one(report, entry):
                return False
        return True

    async def _staff_can_act(self, interaction, report):
        guild = self.bot.get_guild(report["guild_id"])
        if guild is None or not self._running or interaction.guild_id != guild.id:
            return False
        member = guild.get_member(interaction.user.id)
        parent = self._parent(guild.id, report["channel_id"])
        if member is None or parent is None or interaction.channel_id != parent.id:
            return False
        permissions = parent.permissions_for(member)
        return permissions.view_channel and permissions.manage_messages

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
        if report is None or not await self._staff_can_act(interaction, report):
            await tell(interaction, "forbidden")
            return
        if report["state"] != "open":
            await tell(interaction, "staff_preparing" if report["state"] == "pending" else "closed")
            return
        lock = self._reply_lock(report)
        if lock:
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
            await interaction.response.send_message(
                report_text("reply_choice"),
                view=ReplyChoice(self, report, lock.token),
                ephemeral=True,
            )
        except DISCORD_REQUEST_ERRORS:
            self._release_reply(report, lock.token)
            raise

    async def open_reply_form(self, interaction, report, token, signed):
        lock = self._reply_lock(report)
        if (
            lock is None
            or lock.token != token
            or lock.actor_id != interaction.user.id
            or lock.form_open
        ):
            await tell(interaction, "reply_expired")
            return
        if not await self._staff_can_act(interaction, report):
            self._release_reply(report, token)
            await tell(interaction, "forbidden")
            return
        lock.form_open = True
        sender = interaction.user.display_name if signed else report_text("team_name")
        try:
            await interaction.response.send_modal(
                StaffReplyForm(
                    self, report, token, sender, max(0.01, lock.deadline - self._monotonic())
                ),
            )
        except DISCORD_REQUEST_ERRORS:
            self._release_reply(report, token)
            raise

    async def cancel_staff_reply(self, interaction, report, token):
        lock = self._reply_lock(report)
        if (
            lock is None
            or lock.token != token
            or lock.actor_id != interaction.user.id
            or lock.sending
        ):
            await tell(interaction, "reply_expired")
            return
        self._release_reply(report, token)
        await interaction.response.edit_message(content=report_text("cancelled"), view=None)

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
            if not await self._staff_can_act(interaction, report):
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
        if report is None or not await self._staff_can_act(interaction, report):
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
            if not await self._staff_can_act(interaction, report):
                return "forbidden"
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
            embed = discord.Embed(description=heading)

            async def publish():
                if not await self._staff_can_act(interaction, report):
                    raise DestinationUnavailable
                view = ReporterReplyView() if sender is not None else None
                try:
                    return await channel.send(
                        body or None,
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

            async def update_summary():
                guild = self.bot.get_guild(report["guild_id"])
                if (
                    guild is not None
                    and not guild.unavailable
                    and guild.get_channel(report["channel_id"]) is None
                ):
                    raise DestinationGone
                channel = self._parent(report["guild_id"], report["channel_id"])
                if channel is None:
                    raise DestinationUnavailable
                return await channel.get_partial_message(report["summary_id"]).edit(
                    embed=self._summary(report, "closed"),
                    view=None,
                    allowed_mentions=NO_MENTIONS,
                )

            try:
                await gate.run_scoped(
                    Priority.REPLY, ("edit-message", report["channel_id"]), update_summary
                )
            except discord.NotFound:
                pass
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
