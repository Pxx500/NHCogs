"""One execution path for moderator commands, automated actions and expiry."""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from time import time
from weakref import WeakValueDictionary

import aiohttp
import discord
from redbot.core import commands

from ..discord_admission import Priority, for_bot
from .case_ledger import BAN_SCOPE, LIFTS, CaseConflict, Decision
from .case_messages import text
from .models import ROLE_SANCTIONS
from .mute_commands import parse_duration
from .mute_commands import text as mute_text
from .removal_commands import resolve_member, review_peers
from .sanction_events import SanctionEvents

log = logging.getLogger("red.NHModeration")
EXPIRY_INTERVAL = 15
RETRY_DELAY = 300
ACTION_WINDOW = 30
CLOCK_SKEW = 2
UNKNOWN_BAN = 10026
UNKNOWN_MEMBER = 10007
NOT_IN_VOICE = 40032
MAX_AUDIT_REASON = 512
MAX_POINTS = (1 << 63) - 1


def warning_arguments(arguments):
    parts = arguments.split(maxsplit=1)
    if not parts or not re.fullmatch(r"[+-]?[0-9]+", parts[0]):
        return 0, arguments.strip() or None
    points = int(parts[0])
    if not 0 <= points <= MAX_POINTS:
        raise commands.BadArgument(text("invalid_points"))
    return points, parts[1] if len(parts) > 1 else None


def revised_expiry(case, value, now, prefix):
    current = case["expires_at"]
    if value.casefold() == "permanent":
        if current is None:
            raise commands.BadArgument(text("already_indefinite"))
        return None
    sign = value[0] if value and value[0] in "+-" else ""
    if sign == "-" and current is None:
        raise commands.BadArgument(text("cannot_shorten"))
    try:
        seconds = parse_duration(value[1:] if sign else value).total_seconds()
        start = (current or now) if sign else case["started_at"]
        result = start - seconds if sign == "-" else start + seconds
        datetime.fromtimestamp(result, timezone.utc)
    except (ValueError, OverflowError, OSError) as exc:
        raise commands.BadArgument(text("invalid_duration")) from exc
    if result <= now:
        command = {"smute": "unmute", "voicemute": "voiceunmute"}.get(case["action"], "unban")
        raise commands.BadArgument(text("elapsed", command=prefix + command))
    return result


class SanctionRejected(commands.UserFeedbackCheckFailure):
    """The operation was refused before any sanction took effect."""


def require_ban_deadline_permissions(guild):
    permissions = guild.me.guild_permissions
    if not permissions.ban_members or not permissions.view_audit_log:
        raise SanctionRejected(text("ban_deadline_permissions"))


def _joined_at(member):
    joined = getattr(member, "joined_at", None)
    return joined.timestamp() if joined else None


async def check_hierarchy(bot, guild, actor, target, confirmed_peers=frozenset()):
    if target.id in (actor.id, guild.me.id, guild.owner_id):
        raise SanctionRejected(text("protected"))
    if not hasattr(target, "top_role"):
        if target.id in confirmed_peers:
            raise SanctionRejected(text("hierarchy"))
        return
    if target.top_role >= guild.me.top_role:
        raise SanctionRejected(text("hierarchy"))
    if actor.id in (guild.owner_id, guild.me.id):
        return
    if not hasattr(actor, "top_role") or actor.top_role < target.top_role:
        raise SanctionRejected(text("hierarchy"))
    if actor.top_role == target.top_role and (
        target.id not in confirmed_peers or not await bot.is_owner(actor)
    ):
        raise SanctionRejected(text("hierarchy"))


class SanctionUnconfirmed(commands.UserFeedbackCheckFailure):
    """Discord may have accepted the action."""


class VoiceActionIncomplete(commands.UserFeedbackCheckFailure):
    """The role and case are committed, but the live voice request failed."""


class Sanctions:
    Unconfirmed = SanctionUnconfirmed
    Rejected = SanctionRejected

    def __init__(self, cog):
        self.cog = cog
        self.ledger = cog.history.ledger
        self.events = SanctionEvents(self)
        self._locks = WeakValueDictionary()
        self._wake = asyncio.Event()
        self._retry_after = {}
        self._voice_restore_after = {}
        self._voice_releases = {}
        self._release_retry_after = {}
        self._started_at = time()

    def enabled(self, guild_id):
        return self.cog.cases_active and guild_id in self.cog.history.imported_guilds

    def lock(self, guild_id, target_id):
        return self._locks.setdefault((guild_id, target_id), asyncio.Lock())

    async def presence(self, member, *, joined, restored_role_id=None):
        if not self.enabled(member.guild.id) or await self.cog.bot.cog_disabled_in_guild(self.cog, member.guild):
            return
        async with self.lock(member.guild.id, member.id):
            if joined:
                await self._record_return(member, restored_role_id)
            else:
                self._voice_restore_after.pop((member.guild.id, member.id), None)
                await asyncio.to_thread(self.ledger.member_presence, member.guild.id, member.id, False, time())

    async def _record_return(self, member, restored_role_id=None):
        roles = {role.id for role in member.roles}
        if restored_role_id is not None:
            roles.add(restored_role_id)
        channel_id = await self.cog.transparency_channel_id(member.guild)
        mute_role_id = await self.cog.config.guild(member.guild).get_raw("mute_role_id", default=None)
        queued, voice_mute = await asyncio.to_thread(
            self.ledger.member_presence, member.guild.id, member.id, True, time(),
            joined_at=_joined_at(member), role_ids=roles, mute_role_id=mute_role_id, channel_id=channel_id,
        )
        if queued:
            self.cog.case_publications.wake()
        # Voice mutes retain their original deadline across rejoins
        if restored_role_id is not None:
            return
        key = member.guild.id, member.id
        if voice_mute and voice_mute not in roles:
            try:
                role = member.guild.get_role(voice_mute)
                if not role or not role.is_assignable():
                    raise SanctionRejected(text("role_missing"))
                with self.events.sticky_restore(member, role.id):
                    await for_bot(self.cog.bot).run(
                        Priority.ENFORCEMENT, member.add_roles, role, reason=text("rejoin_reason"),
                    )
            except Exception:
                self._voice_restore_after[key] = time() + EXPIRY_INTERVAL
                raise
            await self._live_voice(member, "voicemute")
        self._voice_restore_after.pop(key, None)

    async def _retry_voice_restores(self):
        for key, retry_at in tuple(self._voice_restore_after.items()):
            if retry_at > time():
                continue
            guild_id, target_id = key
            guild = self.cog.bot.get_guild(guild_id)
            if guild and guild.unavailable:
                continue
            self._voice_restore_after.pop(key, None)
            member = guild.get_member(target_id) if guild else None
            if member:
                try:
                    # Re-read the active case and deadline under the member lock.
                    await self.presence(member, joined=True)
                except Exception as error:
                    await self.cog._report_background_error(guild, "restore voice mute", error)

    async def _matching_pending(self, guild_id, target_id, action, role_id, occurred_at):
        pending = await asyncio.to_thread(self.ledger.pending_operations, guild_id, target_id)
        return [
            row for row in pending
            if (row.action == action or (action == "ban" and row.action == "tempban"))
            and row.role_id == role_id and -CLOCK_SKEW <= occurred_at - row.started_at <= ACTION_WINDOW
        ]

    async def confirm_bot_event(self, guild, target_id, action, entry, role_id):
        async with self.lock(guild.id, target_id):
            matches = await self._matching_pending(guild.id, target_id, action, role_id, entry.created_at.timestamp())
            if len(matches) != 1:
                return
            decision = matches[0]
            if (entry.reason or "") != (decision.reason or "")[:MAX_AUDIT_REASON]:
                return
            await self._settle_pending(guild, decision)

    async def observe(
        self, guild, *, target_id, action, request_id, occurred_at, actor_id=None,
        reason=None, expires_at=None, role_id=None,
    ):
        if not self.enabled(guild.id):
            return
        async with self.lock(guild.id, target_id):
            operation = await asyncio.to_thread(self.ledger.operation, guild.id, request_id)
            if operation:
                if actor_id and operation["actor_id"] is None:
                    await asyncio.to_thread(self.ledger.attribute, operation, actor_id, reason, occurred_at)
                    self.cog.case_publications.wake()
                    if action == "ban":
                        await self.cog.history.rebuild(guild.id)
                return
            if actor_id is None and await self._matching_pending(guild.id, target_id, action, role_id, occurred_at):
                return
            decision = Decision(
                guild.id, request_id, target_id, actor_id, action, occurred_at, reason, expires_at, role_id=role_id,
                joined_at=_joined_at(guild.get_member(target_id)) if role_id else None,
            )
            if action == "kick":
                await self.commit(guild, decision)
                return
            await self._observe_change(guild, decision)

    async def _observe_change(self, guild, decision):
        action = decision.action
        current = await self.active_case(guild.id, decision.target_id, LIFTS.get(action, action))
        if current:
            if decision.role_id and current["role_id"] not in (None, decision.role_id):
                return
            if current["started_at"] > decision.started_at and action in LIFTS:
                return
            if action == "timeout" and decision.expires_at != current["expires_at"]:
                decision = replace(decision, action="duration")
            elif action not in LIFTS:
                return
            decision = replace(decision, case_number=current["case_number"], expected_revision=current["revision"])
        elif action in LIFTS:
            # Duplicate removals often arrive after the initiating command has committed
            return
        await self.commit(guild, decision)

    async def active_role_ids(self, guild_id, target_id):
        return await asyncio.to_thread(self.ledger.active_role_ids, guild_id, target_id)

    async def active_mutes(self, guild_id):
        return await asyncio.to_thread(self.ledger.active, guild_id, "smute")

    async def active_case(self, guild_id, target_id, action):
        rows = await asyncio.to_thread(self.ledger.active, guild_id, action, target_id)
        if len(rows) > 1:
            raise commands.UserFeedbackCheckFailure(text("ambiguous"))
        return rows[0] if rows else None

    async def commit(self, guild, decision, *, reserved=False):
        channel_id = await self.cog.transparency_channel_id(guild)
        try:
            number = await asyncio.to_thread(
                self.ledger.apply, decision, channel_id, guild.me.id, reserved=reserved,
            )
        except CaseConflict as exc:
            raise commands.UserFeedbackCheckFailure(text("changed")) from exc
        if decision.action == "ban" and decision.group_key in self.cog.case_publications.collecting:
            return number
        self.cog.case_publications.wake()
        self._wake.set()
        if decision.action in (*BAN_SCOPE, "unban"):
            await self._refresh_bans(guild)
        elif decision.action == "voiceunmute":
            self._voice_releases[guild.id, decision.target_id] = number
            await self._release_voice(guild, decision.target_id)
        elif decision.action in ("voicemute", "voiceban"):
            if decision.action == "voicemute":
                self._forget_release((guild.id, decision.target_id))
            member = guild.get_member(decision.target_id)
            if reserved and member:
                await self._live_voice(member, decision.action)
        return number

    async def _refresh_bans(self, guild):
        try:
            await self.cog.history.rebuild(guild.id, full=False)
        except Exception as error:
            await self.cog._report_background_error(guild, "refresh ban statistics", error)

    @asynccontextmanager
    async def massban(self, guild, key):
        # Each successful HTTP action commits immediately. Only delivery and statistics wait.
        publisher = self.cog.case_publications
        if key in publisher.collecting:
            raise commands.UserFeedbackCheckFailure(text("changed"))
        publisher.collecting.add(key)
        try:
            yield
        finally:
            publisher.collecting.discard(key)
            publisher.wake()
            await self._refresh_bans(guild)

    async def operation_state(self, guild_id, request_id, target_id):
        row = await asyncio.to_thread(self.ledger.operation, guild_id, request_id)
        return row["state"] if row and row["target_id"] == target_id else None

    async def completed_case(self, guild_id, request_id, target_id):
        row = await asyncio.to_thread(self.ledger.operation, guild_id, request_id)
        if row and row["state"] == "done" and row["target_id"] == target_id:
            return row["case_number"]
        return None

    async def _existing(self, guild_id, request_id, target_id):
        row = await asyncio.to_thread(self.ledger.operation, guild_id, request_id)
        if row is None or row["state"] == "failed":
            return None
        if row["state"] == "done" and row["target_id"] == target_id:
            return row["case_number"], row["action"]
        raise SanctionUnconfirmed(text("unconfirmed"))

    async def execute(self, **request) -> int:
        number, _ = await self.execute_with_action(**request)
        return number

    async def execute_with_action(
        self, *, guild, target, actor, action, request_id, reason=None, expires_at=None,
        days=0, points=None, group_key=None, authorized=None, confirmed_peers=frozenset(),
    ) -> tuple[int, str]:
        """Return the case number and the action actually recorded, including on replay."""
        if not self.enabled(guild.id):
            raise commands.UserFeedbackCheckFailure(text("not_ready"))
        async with self.lock(guild.id, target.id):
            previous = await self._existing(guild.id, request_id, target.id)
            if previous is not None:
                return previous
            target = guild.get_member(target.id) or target
            actor = guild.get_member(actor.id) or actor
            await check_hierarchy(self.cog.bot, guild, actor, target, confirmed_peers)
            if authorized is not None and (not authorized() or guild.get_member(target.id) is None):
                raise SanctionRejected(text("denied"))
            decision = Decision(guild.id, request_id, target.id, actor.id, action, time(), reason, expires_at, points,
                                group_key=group_key)
            if action == "warning":
                return await self.commit(guild, replace(decision, points=points or 0)), action
            if action == "kick":
                return await self._enforce(guild, target, decision, days), action
            return await self._apply_sanction(guild, target, decision, days)

    async def _apply_sanction(self, guild, target, decision, days):
        action = decision.action
        scope = LIFTS.get(action, action)
        current = await self.active_case(guild.id, target.id, scope)
        if current and action in BAN_SCOPE and not await self._is_banned(guild, target):
            await self.commit(guild, Decision(
                guild.id, f"absent:{current['case_number']}:{target.id}", target.id, None, "unban", time(),
                case_number=current["case_number"], expected_revision=current["revision"],
            ))
            current = None
            decision = replace(decision, started_at=time())
        if action in LIFTS:
            if current:
                decision = replace(
                    decision, case_number=current["case_number"], expected_revision=current["revision"],
                )
            elif action != "unban":
                raise commands.UserFeedbackCheckFailure(text("no_active"))
        elif current:
            return await self._repeat_sanction(guild, decision, current)
        if action in BAN_SCOPE and decision.expires_at is not None:
            require_ban_deadline_permissions(guild)
        if scope in ROLE_SANCTIONS:
            role_id = current["role_id"] if current else None
            if not role_id:
                role_id = await self.cog.config.guild(guild).get_raw(ROLE_SANCTIONS[scope].setting, default=None)
            if not role_id:
                raise SanctionRejected(text("role_missing"))
            decision = replace(decision, role_id=role_id, joined_at=_joined_at(target))
            if current and guild.get_role(role_id) not in target.roles:
                # A cached member can lag behind a preceding add_roles call
                target = await for_bot(self.cog.bot).run(Priority.ENFORCEMENT, guild.fetch_member, target.id)
                if target.get_role(role_id) is None:
                    return await self.commit(guild, decision), action
        return await self._enforce(guild, target, decision, days), action

    async def _repeat_sanction(self, guild, decision, current):
        action = decision.action
        if (action == "ban" and current["expires_at"] is not None
                and not decision.request_id.startswith("report:")):
            decision = replace(
                decision, action="duration", case_number=current["case_number"],
                expected_revision=current["revision"], expires_at=None, group_key=None,
            )
            return await self.commit(guild, decision), decision.action
        if action == "ban" and decision.request_id.startswith("honeypot:"):
            return await asyncio.to_thread(self.ledger.link_existing_ban, decision, current), action
        raise SanctionRejected(text("already_active"))

    @staticmethod
    def _enforcement_request(guild, target, decision, days):
        action = decision.action
        reason = decision.reason[:MAX_AUDIT_REASON] if decision.reason else None
        kwargs = {"reason": reason}
        if action in ("ban", "tempban"):
            operation, argument = guild.ban, target
            kwargs["delete_message_seconds"] = days * 86400
        elif action in ("unban", "kick"):
            operation, argument = getattr(guild, action), target
        elif decision.role_id:
            role = guild.get_role(decision.role_id)
            if not role or not role.is_assignable():
                raise SanctionRejected(text("role_missing"))
            lifting = action in LIFTS
            if (role in target.roles) != lifting:
                raise SanctionRejected(text("role_unchanged"))
            operation, argument = (target.remove_roles if lifting else target.add_roles), role
        else:
            raise ValueError(f"Unknown sanction {action}")
        return operation, argument, kwargs

    async def _enforce(self, guild, target, decision, days=0):
        operation, argument, kwargs = self._enforcement_request(guild, target, decision, days)
        try:
            await asyncio.to_thread(self.ledger.begin, decision)
        except CaseConflict as exc:
            raise commands.UserFeedbackCheckFailure(text("changed")) from exc
        try:
            await for_bot(self.cog.bot).run(Priority.ENFORCEMENT, operation, argument, **kwargs)
        except discord.RateLimited as error:
            await asyncio.to_thread(self.ledger.rejected, decision)
            raise commands.UserFeedbackCheckFailure(text("rejected")) from error
        except discord.HTTPException as error:
            if error.status < HTTPStatus.INTERNAL_SERVER_ERROR:
                await asyncio.to_thread(self.ledger.rejected, decision)
                if error.status == HTTPStatus.TOO_MANY_REQUESTS:
                    raise commands.UserFeedbackCheckFailure(text("rejected")) from error
                raise SanctionRejected(text("rejected")) from error
            raise SanctionUnconfirmed(text("unconfirmed")) from error
        except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as error:
            raise SanctionUnconfirmed(text("unconfirmed")) from error
        try:
            number = await self.commit(guild, decision, reserved=True)
        except VoiceActionIncomplete:
            raise
        except Exception as error:
            await self.cog._report_background_error(guild, "record accepted moderation action", error)
            raise SanctionUnconfirmed(text("unconfirmed")) from error
        return number

    async def _live_voice(self, member, action):
        async def change():
            # Recheck after admission. The member could have left or switched channels.
            voice = member.voice
            if not voice or voice.channel is None:
                return False
            # Server mute follows members onto Stage. Leave speaker suppression alone.
            if action != "voiceunmute" and not isinstance(voice.channel, discord.VoiceChannel):
                return False
            if action == "voiceban":
                await member.move_to(None, reason=mute_text("live.voiceban"))
            elif voice.mute != (action == "voicemute"):
                await member.edit(mute=action == "voicemute", reason=mute_text(f"live.{action}"))
            return True

        if not member.voice:
            return False
        try:
            return await for_bot(self.cog.bot).run(Priority.ENFORCEMENT, change)
        except (discord.HTTPException, discord.RateLimited, aiohttp.ClientError, OSError, asyncio.TimeoutError) as error:
            if getattr(error, "code", None) == NOT_IN_VOICE:
                return False
            await self.cog._report_background_error(member.guild, f"apply live {action}", error)
            raise VoiceActionIncomplete(mute_text(f"partial.{action}")) from error

    def forget_voice(self, *, guild_id=None, target_id=None):
        for key in self._voice_releases.keys() | self._voice_restore_after.keys():
            if key[0] == guild_id or key[1] == target_id:
                self._forget_release(key)
                self._voice_restore_after.pop(key, None)

    def _forget_release(self, key):
        self._voice_releases.pop(key, None)
        self._release_retry_after.pop(key, None)

    async def _release_voice(self, guild, target_id):
        key = guild.id, target_id
        member = guild.get_member(target_id)
        self._release_retry_after.pop(key, None)
        if not member:
            return
        try:
            if await self._live_voice(member, "voiceunmute"):
                number = self._voice_releases.get(key)
                if number is not None:
                    await asyncio.to_thread(self.ledger.finish_voice_release, *key, number)
                    self._forget_release(key)
        except VoiceActionIncomplete:
            self._release_retry_after[key] = time() + RETRY_DELAY
            raise

    async def _retry_voice_releases(self):
        for (guild_id, target_id), retry_at in tuple(self._release_retry_after.items()):
            if retry_at <= time() and (guild := self.cog.bot.get_guild(guild_id)):
                await self.resume_voice_release(guild, target_id)

    async def resume_voice_release(self, guild, target_id):
        key = guild.id, target_id
        if key not in self._voice_releases or not self.enabled(guild.id) or guild.unavailable:
            return
        if await self.cog.bot.cog_disabled_in_guild(self.cog, guild):
            return
        async with self.lock(*key):
            if key not in self._voice_releases:
                return
            try:
                pending = await asyncio.to_thread(self.ledger.pending_voice_releases, *key)
                if pending.get(target_id) != self._voice_releases[key]:
                    self._forget_release(key)
                    return
                await self._release_voice(guild, target_id)
            except VoiceActionIncomplete:
                # The request failure was reported and the release remains pending.
                return
            except sqlite3.Error as error:
                self._release_retry_after[key] = time() + RETRY_DELAY
                await self.cog._report_background_error(guild, "release server mute", error)

    async def _commit_warnings(self, guild, decisions):
        if not self.enabled(guild.id):
            raise commands.UserFeedbackCheckFailure(text("not_ready"))
        channel_id = await self.cog.transparency_channel_id(guild)
        try:
            result = await asyncio.to_thread(self.ledger.apply_warnings, decisions, channel_id)
        except CaseConflict as exc:
            raise commands.UserFeedbackCheckFailure(text("changed")) from exc
        self.cog.case_publications.wake()
        return result

    async def warn_group(
        self, guild, actor, requests, group_key, reason, *, points=0, members_only=False, authorized=None,
        confirmed_peers=frozenset(),
    ):
        if not self.enabled(guild.id):
            raise commands.UserFeedbackCheckFailure(text("not_ready"))
        decisions = []
        now = time()
        for target_id, request_id in requests.items():
            try:
                member = await resolve_member(self.cog.bot, guild, target_id, priority=Priority.REPLY)
                if member is None and members_only:
                    continue
                await check_hierarchy(
                    self.cog.bot, guild, guild.get_member(actor.id) or actor,
                    member or discord.Object(id=target_id), confirmed_peers,
                )
            except commands.UserFeedbackCheckFailure:
                continue
            decisions.append(Decision(guild.id, request_id, target_id, actor.id, "warning", now,
                                      reason, points=points, group_key=group_key))
        if authorized is not None and not authorized():
            raise commands.UserFeedbackCheckFailure(text("denied"))
        if not decisions:
            return None, 0
        return await self._commit_warnings(guild, decisions)

    async def unwarn_group(self, ctx, number, target_ids, reason):
        if not self.enabled(ctx.guild.id):
            raise commands.UserFeedbackCheckFailure(text("not_ready"))
        case = await self.cog.history.case_detail(ctx.guild.id, number)
        if not case or case["action"] != "warning" or not case.get("members"):
            raise commands.UserFeedbackCheckFailure(text("not_warning"))
        active = {m["target_id"] for m in case["members"] if m["target_id"] and not m["lifted_event_id"]}
        if not target_ids or not active.issuperset(target_ids):
            raise commands.UserFeedbackCheckFailure(text("no_active"))
        peers = await review_peers(self.cog, ctx, target_ids, case_number=number)
        if peers is None:
            return None, 0
        decisions = []
        now = time()
        for target_id in target_ids:
            member = await resolve_member(self.cog.bot, ctx.guild, target_id, priority=Priority.REPLY)
            await check_hierarchy(
                self.cog.bot, ctx.guild, ctx.guild.get_member(ctx.author.id) or ctx.author,
                member or discord.Object(id=target_id), peers,
            )
            decisions.append(Decision(
                ctx.guild.id, f"command:{ctx.message.id}:{target_id}", target_id, ctx.author.id, "unwarned",
                now, reason, case_number=number, expected_revision=case["revision"],
            ))
        return await self._commit_warnings(ctx.guild, decisions)

    async def amend(self, ctx, number, action, reason, duration=None):
        if not self.enabled(ctx.guild.id):
            raise commands.UserFeedbackCheckFailure(text("not_ready"))
        case = await self.cog.history.case_detail(ctx.guild.id, number)
        if not case or case["case_number"] != number or not case["target_id"]:
            raise commands.UserFeedbackCheckFailure(text("not_found"))
        peers = await review_peers(self.cog, ctx, (case["target_id"],), case_number=number)
        if peers is None:
            return None
        async with self.lock(ctx.guild.id, case["target_id"]):
            current = await self.cog.history.case_detail(ctx.guild.id, number)
            if not current or current["status"] != "active":
                raise commands.UserFeedbackCheckFailure(text("no_active"))
            if peers and current["revision"] != case["revision"]:
                raise SanctionRejected(text("changed"))
            member = await resolve_member(self.cog.bot, ctx.guild, current["target_id"])
            target = member or discord.Object(id=current["target_id"])
            actor = ctx.guild.get_member(ctx.author.id) or ctx.author
            await check_hierarchy(self.cog.bot, ctx.guild, actor, target, peers)
            expires = None
            if action == "duration":
                if current["action"] not in (*BAN_SCOPE, "smute", "voicemute"):
                    raise commands.UserFeedbackCheckFailure(text("duration_scope"))
                expires = revised_expiry(current, duration, time(), ctx.clean_prefix)
                if current["action"] in BAN_SCOPE and expires is not None:
                    require_ban_deadline_permissions(ctx.guild)
            elif current["action"] != "warning":
                raise commands.UserFeedbackCheckFailure(text("not_warning"))
            decision = Decision(
                ctx.guild.id, f"command:{ctx.message.id}:{case['target_id']}", current["target_id"],
                ctx.author.id, action, time(), reason, expires, case_number=number,
                expected_revision=current["revision"], joined_at=_joined_at(target),
            )
            return await self.commit(ctx.guild, decision)

    async def _recover_request(self, guild, decision):
        # A missing response cannot justify repeating a kick or a ban
        action = "member_role_update" if decision.role_id else decision.action
        if action == "tempban":
            action = "ban"
        start = datetime.fromtimestamp(decision.started_at, timezone.utc)
        entries = guild.audit_logs(
            action=getattr(discord.AuditLogAction, action), user=guild.me, limit=None,
            after=start - timedelta(seconds=CLOCK_SKEW), before=start + timedelta(seconds=ACTION_WINDOW),
        )
        matches = []
        async for page in self.cog._history_pages(guild, "audit-log", entries):
            for entry in page:
                if getattr(entry.target, "id", None) != decision.target_id:
                    continue
                if decision.role_id:
                    delta = entry.before if decision.action in LIFTS else entry.after
                    if decision.role_id not in {role.id for role in getattr(delta, "roles", ())}:
                        continue
                if entry.reason == (decision.reason or "")[:MAX_AUDIT_REASON] or not (entry.reason or decision.reason):
                    matches.append(entry)
        if len(matches) != 1:
            raise SanctionUnconfirmed(text("unconfirmed"))
        async with self.lock(guild.id, decision.target_id):
            await self._settle_pending(guild, decision)

    async def _settle_pending(self, guild, decision):
        if await self.operation_state(guild.id, decision.request_id, decision.target_id) != "pending":
            return
        if decision.action not in LIFTS and decision.action != "kick":
            current = await self.active_case(guild.id, decision.target_id, decision.action)
            if current:
                raise SanctionUnconfirmed(text("unconfirmed"))
        await self.commit(guild, decision, reserved=True)

    async def _recover_guild(self, guild):
        pending = await asyncio.to_thread(self.ledger.pending_operations, guild.id)
        for decision in pending:
            if decision.started_at >= self._started_at:
                continue
            try:
                # A single audit entry must not settle two overlapping attempts
                if any(
                    other.target_id == decision.target_id and other.request_id != decision.request_id
                    and (other.action == decision.action or {other.action, decision.action} <= set(BAN_SCOPE))
                    and abs(other.started_at - decision.started_at) <= ACTION_WINDOW + 2
                    for other in pending
                ):
                    raise SanctionUnconfirmed(text("unconfirmed"))
                await self._recover_request(guild, decision)
            except Exception as error:
                await self.cog._report_background_error(guild, "reconcile moderation action", error)
        for action in ROLE_SANCTIONS:
            await self.recover_returns(guild, action)
        if guild.me.guild_permissions.ban_members:
            bans = await self.cog._fetch_ban_snapshot(guild)
            await asyncio.to_thread(self.ledger.confirm_bans, guild.id, {ban.user.id for ban in bans})
            self.cog.case_publications.wake()

    async def recover_returns(self, guild, action):
        if guild.unavailable or not self.enabled(guild.id) or await self.cog.bot.cog_disabled_in_guild(self.cog, guild):
            return
        if action == "voicemute":
            pending = await asyncio.to_thread(self.ledger.pending_voice_releases, guild.id)
            for target_id, number in pending.items():
                self._voice_releases.setdefault((guild.id, target_id), number)
                member = guild.get_member(target_id)
                if member and member.voice:
                    await self.resume_voice_release(guild, target_id)
        for row in await asyncio.to_thread(self.ledger.active, guild.id, action):
            member = guild.get_member(row["target_id"])
            if not member or not (row["departed_at"] or row["restore_pending"]
                                  or (_joined_at(member) or 0) > (row["joined_at"] or row["started_at"])):
                continue
            if action == "voicemute" and member.get_role(row["role_id"]):
                continue
            try:
                await self.presence(member, joined=True)
            except Exception as error:
                await self.cog._report_background_error(guild, "restore moderation roles", error)

    async def run(self):
        await self.cog.bot.wait_until_red_ready()
        for guild_id in tuple(self.cog.history.imported_guilds):
            guild = self.cog.bot.get_guild(guild_id)
            if guild and not guild.unavailable and not await self.cog.bot.cog_disabled_in_guild(self.cog, guild):
                try:
                    await self._recover_guild(guild)
                except Exception as error:
                    await self.cog._report_background_error(guild, "reconcile active sanctions", error)
        while True:
            self._wake.clear()
            try:
                due = await asyncio.to_thread(self.ledger.due)
            except sqlite3.Error:
                log.exception("Could not load active moderation deadlines")
                due = []
            for row in due:
                guild = self.cog.bot.get_guild(row["guild_id"])
                if not guild or guild.unavailable or not self.enabled(guild.id):
                    continue
                key = guild.id, row["case_number"], row["revision"]
                if self._retry_after.get(key, 0) > time() or await self.cog.bot.cog_disabled_in_guild(self.cog, guild):
                    continue
                try:
                    await self.expire(guild, row)
                    self._retry_after.pop(key, None)
                except VoiceActionIncomplete:
                    # Only the live operation remains. The deadline was already settled.
                    self._retry_after.pop(key, None)
                except Exception as error:
                    self._retry_after[key] = time() + RETRY_DELAY
                    await self.cog._report_background_error(guild, "expire moderation case", error)
            await self._retry_voice_restores()
            await self._retry_voice_releases()
            try:
                await asyncio.wait_for(self._wake.wait(), EXPIRY_INTERVAL)
            except asyncio.TimeoutError:
                continue

    async def _is_banned(self, guild, target):
        gate = for_bot(self.cog.bot)
        try:
            await gate.run(Priority.ENFORCEMENT, guild.fetch_ban, target)
        except discord.NotFound as error:
            if error.code == UNKNOWN_BAN:
                return False
            raise commands.UserFeedbackCheckFailure(text("rejected")) from error
        except (discord.HTTPException, discord.RateLimited, aiohttp.ClientError, OSError, asyncio.TimeoutError) as error:
            raise commands.UserFeedbackCheckFailure(text("rejected")) from error
        return True

    async def _verify_ban(self, guild, target, current):
        if not await self._is_banned(guild, target):
            return False
        if not guild.me.guild_permissions.view_audit_log:
            raise SanctionUnconfirmed(text("ban_expiry_audit"))
        # A re-ban can replace an old timer while the bot is disconnected
        start = datetime.fromtimestamp(current["started_at"], timezone.utc)
        try:
            entries = guild.audit_logs(action=discord.AuditLogAction.unban, after=start, limit=None)
            async for page in self.cog._history_pages(guild, "audit-log", entries):
                if any(getattr(entry.target, "id", None) == target.id for entry in page):
                    raise SanctionUnconfirmed(text("superseded"))
        except discord.Forbidden as error:
            raise SanctionUnconfirmed(text("ban_expiry_audit")) from error
        return True

    async def expire(self, guild, row):
        target_id = row["target_id"]
        if not target_id:
            return None
        async with self.lock(guild.id, target_id):
            current = await self.cog.history.case_detail(guild.id, row["case_number"])
            if (not current or current["revision"] != row["revision"] or current["status"] != "active"
                    or current["expires_at"] is None or current["expires_at"] > time() or current["departed_at"]):
                return None
            role = ROLE_SANCTIONS.get(current["action"])
            action = role.lift if role else "untimeout" if current["action"] == "timeout" else "unban"
            decision = Decision(
                guild.id, f"expiry:{row['case_number']}:{row['revision']}", target_id, guild.me.id,
                action, time(), text("expired_sanction"), case_number=row["case_number"],
                expected_revision=row["revision"],
            )
            if action == "untimeout":
                return await self.commit(guild, decision)
            if role:
                return await self._expire_role(guild, current, decision)
            target = discord.Object(id=target_id)
            if not await self._verify_ban(guild, target, current):
                return await self._finish_absent(guild, decision)
            return await self._retry_expiry(guild, target, decision)

    async def _finish_absent(self, guild, decision):
        state = await self.operation_state(guild.id, decision.request_id, decision.target_id)
        return await self.commit(guild, replace(decision, actor_id=None, reason=None), reserved=state == "pending")

    async def _retry_expiry(self, guild, target, decision):
        # The exact sanction is still present after the previous attempt lost its confirmation
        if await self.operation_state(guild.id, decision.request_id, target.id) == "pending":
            await asyncio.to_thread(self.ledger.rejected, decision)
        return await self._enforce(guild, target, decision)

    async def _expire_role(self, guild, current, decision):
        target_id = decision.target_id
        role_id = current["role_id"] or await self.cog.config.guild(guild).get_raw(
            ROLE_SANCTIONS[current["action"]].setting, default=None,
        )
        if not role_id:
            raise SanctionRejected(text("role_missing"))
        try:
            target = await for_bot(self.cog.bot).run(Priority.ENFORCEMENT, guild.fetch_member, target_id)
        except discord.NotFound as error:
            if error.code != UNKNOWN_MEMBER:
                raise
            if current["action"] == "voicemute":
                return await self._finish_absent(guild, decision)
            await asyncio.to_thread(self.ledger.member_presence, guild.id, target_id, False, time())
            return None
        if target.get_role(role_id) is None:
            return await self._finish_absent(guild, decision)
        if (current["action"] != "voicemute" and target.joined_at
                and target.joined_at.timestamp() > (current["joined_at"] or current["started_at"])):
            await self._record_return(target)
            return None
        decision = replace(decision, role_id=role_id)
        return await self._retry_expiry(guild, target, decision)
