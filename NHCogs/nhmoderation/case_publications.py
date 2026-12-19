"""Confirm case deletions and deliver committed edits and removals to Discord."""

from __future__ import annotations

import asyncio
import logging
import secrets
from http import HTTPStatus

import aiohttp
import discord

from ..command_reply import INTERACTIVE_VIEW_TIMEOUT_SECONDS, channel_is_private
from ..discord_admission import DeletionReason, Priority, for_bot
from .case_messages import original_post, text, transparency_payload

log = logging.getLogger("red.NHModeration")
UNKNOWN_MESSAGE = 10008
RETRY_SECONDS = 60


class DeleteCaseView(discord.ui.View):
    def __init__(self, cog, ctx, case: dict, reason: str | None):
        super().__init__(timeout=INTERACTIVE_VIEW_TIMEOUT_SECONDS)
        self.cog = cog
        self.ctx = ctx
        self.case = case
        self.reason = reason
        self.prompt = None
        self.closed = False
        for label, style, callback in (
            ("delete", discord.ButtonStyle.danger, self.confirm),
            ("cancel", discord.ButtonStyle.secondary, self.cancel),
        ):
            button = discord.ui.Button(label=text(label), style=style)
            button.callback = callback
            self.add_item(button)

    async def interaction_check(self, interaction):
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message(text("denied"), ephemeral=True)
            return False
        return True

    def _authorized(self, interaction) -> bool:
        guild = self.cog.bot.get_guild(self.case["guild_id"])
        if not guild or guild.unavailable or interaction.guild_id != guild.id:
            return False
        member = guild.get_member(interaction.user.id)
        channel = guild.get_channel_or_thread(interaction.channel_id)
        return (
            member is not None and member.id == self.ctx.author.id
            and channel is not None and channel.id == self.ctx.channel.id
            and channel_is_private(guild, channel)
            and channel.permissions_for(member).manage_messages
            and self.cog.bot.get_cog("NHModeration") is self.cog
        )

    async def confirm(self, interaction):
        if self.closed or not self._authorized(interaction):
            await interaction.response.send_message(text("denied"), ephemeral=True)
            return
        self.closed = True
        self.stop()
        await interaction.response.defer()
        if not self._authorized(interaction):
            await self._finish(text("cancelled"))
            return
        deleted = await self.cog.history.delete_case(self.case, self.ctx.author.id, self.reason)
        if deleted:
            self.cog.case_publications.wake()
        status = text("success", number=self.case["case_number"], prefix=self.ctx.clean_prefix)
        await self._finish(status if deleted else text("changed"))

    async def cancel(self, interaction):
        if self.closed:
            await interaction.response.send_message(text("expired"), ephemeral=True)
            return
        self.closed = True
        self.stop()
        await interaction.response.edit_message(content=text("cancelled"), embed=None, view=None)

    async def _finish(self, status: str):
        if self.prompt is None:
            return

        async def edit():
            guild = self.cog.bot.get_guild(self.ctx.guild.id)
            channel = guild.get_channel_or_thread(self.ctx.channel.id) if guild else None
            if not channel or not channel_is_private(guild, channel):
                return
            await self.prompt.edit(
                content=status, embed=None, view=None, allowed_mentions=discord.AllowedMentions.none()
            )

        await for_bot(self.cog.bot).run_message(Priority.REPLY, self.ctx.channel.id, edit)

    async def on_timeout(self):
        if not self.closed:
            self.closed = True
            await self._finish(text("expired"))

    async def on_error(self, interaction, error, item):
        await self.cog._report_background_error(self.ctx.guild, "delete case", error)
        await self._finish(text("error"))


class CasePublications:
    """Resume pending changes on startup and whenever the ledger or destination changes."""

    def __init__(self, cog):
        self.cog = cog
        self._wake = asyncio.Event()
        self.collecting: set[str] = set()

    def wake(self):
        self._wake.set()

    async def run(self):
        await self.cog.bot.wait_until_red_ready()
        recovering = True
        while True:
            self._wake.clear()
            retry = False
            try:
                if recovering:
                    await asyncio.to_thread(self.cog.history.ledger.recover_posts)
                    recovering = False
                for post in await self.cog.history.pending_publications():
                    try:
                        state = await self.deliver(post)
                        if state is None:
                            retry = True
                        elif state != "paused":
                            await self.cog.history.finish_publication(post, state)
                    except Exception:
                        log.exception("Failed to deliver case %s in guild %s", post["number"], post["guild_id"])
                        retry = True
            except Exception:
                log.exception("Failed to load pending case publications")
                retry = True
            try:
                await asyncio.wait_for(self._wake.wait(), RETRY_SECONDS if retry else None)
            except asyncio.TimeoutError:
                continue

    async def receipt(self, guild_id, channel_id, nonce, message_id):
        if await asyncio.to_thread(
            self.cog.history.ledger.post_result, guild_id, channel_id, nonce, message_id,
        ):
            self.wake()

    async def _current_case(self, guild, post):
        case = await self.cog.history.case_detail(guild.id, post["number"])
        if not case or case.get("group_key") in self.collecting:
            return None
        for current in case["publications"]:
            # Let an earlier send finish first so later entries can link to the original
            if (post["state"] == "creating" and current["event_id"] < post["event_id"]
                    and current["channel_id"] == post["channel_id"] and current["state"] in ("creating", "sending")):
                return None
            if (current["event_id"] == post["event_id"] and current["state"] == post["state"]
                    and current["desired_revision"] == post["desired_revision"]):
                return case
        return None

    async def _create(self, guild, post):
        case = await self._current_case(guild, post)
        channel_id = post["channel_id"]
        if not case or await self.cog.transparency_channel_id(guild) != channel_id:
            return "paused"
        if post["kind"] == "reason":
            original = original_post(case, post["number"])
            if not original or not original["message_id"]:
                # An uncertain send can still receive a Discord receipt
                return "paused" if original and original["state"] == "uncertain" else "missing"
        channel = guild.get_channel(channel_id)
        if not channel or channel.guild.id != guild.id:
            return "post_failed"
        payload = transparency_payload(self.cog.bot, guild, case, post)
        if payload is None:
            return "post_failed"
        nonce = "nhc-" + secrets.token_hex(10)
        ledger = self.cog.history.ledger
        if not await asyncio.to_thread(ledger.claim_post, post, nonce):
            return "paused"
        return await self._send_claimed(guild, channel, payload, nonce)

    async def _send_claimed(self, guild, channel, payload, nonce):
        channel_id = channel.id
        ledger = self.cog.history.ledger
        if await self.cog.transparency_channel_id(guild) != channel_id:
            await asyncio.to_thread(ledger.post_result, guild.id, channel_id, nonce, failure="creating")
            return "paused"
        if not self._can_publish(guild, channel):
            failure = "post_failed"
        else:
            try:
                sent = await channel.send(**payload, nonce=nonce, allowed_mentions=discord.AllowedMentions.none())
            except discord.RateLimited:
                failure = "creating"
            except discord.HTTPException as error:
                if error.status == HTTPStatus.TOO_MANY_REQUESTS:
                    failure = "creating"
                elif error.status >= HTTPStatus.INTERNAL_SERVER_ERROR:
                    failure = "uncertain"
                else:
                    failure = "post_failed"
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
                failure = "uncertain"
            else:
                await self.receipt(guild.id, channel_id, nonce, sent.id)
                return "paused"
        await asyncio.to_thread(ledger.post_result, guild.id, channel_id, nonce, failure=failure)
        return None if failure == "creating" else "paused"

    @staticmethod
    def _can_publish(guild, channel):
        permissions = channel.permissions_for(guild.me)
        return permissions.view_channel and permissions.send_messages and permissions.embed_links

    async def _edit(self, guild, post) -> str:
        case = await self._current_case(guild, post)
        if not case:
            return "paused"
        if await self.cog.transparency_channel_id(guild) != post["channel_id"]:
            return "paused"
        channel = guild.get_channel(post["channel_id"])
        if not channel or channel.guild.id != guild.id:
            return "edit_failed"
        if not self._can_publish(guild, channel):
            return "edit_failed"
        payload = transparency_payload(self.cog.bot, guild, case, post)
        if payload is None:
            return "edit_failed"
        message = channel.get_partial_message(post["message_id"])
        await message.edit(
            content=None, **payload,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return "updated"

    async def _remove(self, guild, post) -> str:
        channel = guild.get_channel_or_thread(post["channel_id"])
        if not channel or channel.guild.id != guild.id:
            return "failed"
        message = channel.get_partial_message(post["message_id"])
        await for_bot(self.cog.bot).delete_message(
            Priority.BACKGROUND, message, reason=DeletionReason.OUTDATED, scope=("messages", channel.id),
        )
        return "removed"

    async def deliver(self, post) -> str | None:
        guild = self.cog.bot.get_guild(post["guild_id"])
        if guild is None or guild.unavailable:
            # A test instance can hold a snapshot of a different guild
            return None
        if post["state"] == "creating":
            return await for_bot(self.cog.bot).run_message(
                Priority.AUDIT, post["channel_id"], self._create, guild, post,
            )
        return await self._change_post(guild, post)

    async def _change_post(self, guild, post):
        editing = post["state"] == "editing"
        failure = "edit_failed" if editing else "failed"
        try:
            if editing:
                return await for_bot(self.cog.bot).run_message(
                    Priority.BACKGROUND, post["channel_id"], self._edit, guild, post,
                )
            return await self._remove(guild, post)
        except discord.NotFound as error:
            return "absent" if error.code == UNKNOWN_MESSAGE else failure
        except discord.HTTPException as error:
            transient = error.status >= HTTPStatus.INTERNAL_SERVER_ERROR or error.status == HTTPStatus.TOO_MANY_REQUESTS
            return None if transient else failure
        except (discord.RateLimited, aiohttp.ClientError, OSError, asyncio.TimeoutError):
            return None
