"""Discord CAPTCHA presentation, with all decisions owned by JoinWatch."""

from __future__ import annotations

import asyncio
import io
import logging
import reprlib
import secrets
import time
from datetime import datetime, timezone

import discord

from NHCogs.messages import message as discord_text

from .captcha import QUESTION_TIMEOUT, render_challenge, test_challenges

VERIFY_CUSTOM_ID = "honeypot:captcha:verify"
INVITATION_LIFETIME_SECONDS = 25
PANEL_TEXT = discord_text("honeypot_captcha.verification.complete_the_quick_check_below_to_lift")
log = logging.getLogger("red.Honeypot.captcha")


async def _acknowledge(interaction, *, thinking=False) -> None:
    started = time.perf_counter()
    age_ms = (datetime.now(timezone.utc) - interaction.created_at).total_seconds() * 1000
    log.info("CAPTCHA received: interaction=%s guild=%s user=%s age_ms=%.0f",
             interaction.id, interaction.guild_id, interaction.user.id, age_ms)
    try:
        await interaction.response.defer(ephemeral=True, thinking=thinking)
    except Exception:
        log.exception("CAPTCHA acknowledgement failed: interaction=%s elapsed_ms=%.0f",
                      interaction.id, (time.perf_counter() - started) * 1000)
        raise
    log.info("CAPTCHA acknowledged: interaction=%s elapsed_ms=%.0f",
             interaction.id, (time.perf_counter() - started) * 1000)


async def _edit_response(interaction, **payload) -> None:
    started = time.perf_counter()
    log.info("CAPTCHA reply sending: interaction=%s", interaction.id)
    try:
        await interaction.edit_original_response(**payload)
    except Exception:
        log.exception("CAPTCHA reply failed: interaction=%s elapsed_ms=%.0f",
                      interaction.id, (time.perf_counter() - started) * 1000)
        raise
    log.info("CAPTCHA reply sent: interaction=%s elapsed_ms=%.0f",
             interaction.id, (time.perf_counter() - started) * 1000)


def _question_payload(question, stage: int, test_round: int, test_count: int) -> dict:
    embed = discord.Embed()
    embed.set_image(url="attachment://quick-check.webp")
    if test_count > 1:
        content = discord_text(
            "honeypot_captcha.verification.test_round",
            current=reprlib.repr(test_round), total=reprlib.repr(test_count), stage=stage + 1, prompt=question.prompt,
        )
    else:
        content = discord_text("honeypot_captcha.verification.quick_check_of_2", stage=stage + 1, prompt=question.prompt)
    return {
        "content": content,
        "attachments": [discord.File(io.BytesIO(question.image_webp), filename="quick-check.webp")],
        "embed": embed,
    }


def _deadline_text(result) -> str:
    deadline = result.deadline
    if deadline is None:
        return ""
    return (
        discord_text("honeypot_captcha.verification.your_existing_ban_deadline_still_applies_t", timestamp=int(deadline.timestamp()))
    )


async def show_result(cog, interaction, result) -> None:  # noqa: PLR0912 - explicit participant-facing outcomes
    """Update the same private reply without exposing operational metadata."""
    view = None
    embed = None
    attachments = []
    if result.status == "question":
        payload = _question_payload(result.question, result.stage, result.test_round, result.test_count)
        content, attachments = payload["content"], payload["attachments"]
        embed = payload["embed"]
        view = CaptchaQuestionView(cog, interaction.guild.id, interaction.user.id, result)
    elif result.status == "test_expired":
        content = discord_text("honeypot_joinwatch.verification.test_expired")
    elif result.status == "incorrect":
        content = discord_text("honeypot_captcha.verification.that_answer_wasn_t_correct_but_you")
        view = CaptchaRetryView(cog, interaction.guild.id, interaction.user.id)
    elif result.status == "locked":
        content = discord_text("honeypot_captcha.verification.you_ve_used_both_attempts_dm_a") + _deadline_text(result)
    elif result.status == "preparing":
        content = discord_text("honeypot_captcha.verification.we_re_preparing_your_check_try_again")
        view = CaptchaRetryView(cog, interaction.guild.id, interaction.user.id, label=discord_text("honeypot_captcha.verification.check_again"))
    elif result.status == "complete" and result.test_failed:
        content = discord_text("honeypot_captcha.verification.test_failed_removed")
    elif result.status == "complete":
        try:
            await interaction.delete_original_response()
        except discord.NotFound:
            pass
        except discord.HTTPException:
            log.warning("Could not dismiss completed CAPTCHA: interaction=%s", interaction.id, exc_info=True)
        return
    elif result.status == "complete_restricted":
        content = (
            discord_text("honeypot_captcha.verification.test_failed_retained")
            if result.test_failed else discord_text("honeypot_captcha.verification.you_passed_the_check_dm_a_moderator")
        )
    elif result.status == "release_pending":
        content = (
            discord_text("honeypot_captcha.verification.test_failed_pending")
            if result.test_failed else discord_text("honeypot_captcha.verification.your_answers_are_correct_but_your_restriction")
        )
        view = CaptchaRetryView(cog, interaction.guild.id, interaction.user.id, label=discord_text("honeypot_captcha.verification.check_again"))
    elif result.status == "dry_run":
        content = discord_text("honeypot_captcha.verification.preview_mode_leaves_your_roles_unchanged")
    elif result.status == "stale":
        content = discord_text("honeypot_captcha.verification.use_verify_to_open_your_current_check")
    elif result.status in {"error", "protected", "ambiguous"}:
        content = discord_text("honeypot_captcha.verification.we_couldn_t_complete_your_check_dm") + _deadline_text(result)
    else:
        content = discord_text("honeypot_captcha.verification.a_check_isn_t_available_for_your")
    await _edit_response(interaction,
        content=content,
        embed=embed,
        attachments=attachments,
        view=view,
        allowed_mentions=discord.AllowedMentions.none(),
    )


async def _current_cog(interaction):
    cog = interaction.client.get_cog("Honeypot")
    if cog is None:
        await _edit_response(interaction, content=discord_text("honeypot_captcha.verification.verification_is_temporarily_unavailable_please_try_verify"), view=None, attachments=[], embed=None)
    return cog


async def _start(interaction) -> None:
    cog = await _current_cog(interaction)
    if cog is None:
        return
    result = await cog._joinwatch_verification.start(interaction.user)
    await show_result(cog, interaction, result)


class CaptchaView(discord.ui.View):
    """Keep unexpected failures private while reporting them to maintainers."""

    async def on_timeout(self) -> None:
        log.info("CAPTCHA controls expired: view=%s guild=%s user=%s",
                 type(self).__name__, self.guild_id, self.user_id)

    async def on_error(self, interaction, error, item) -> None:
        log.error("CAPTCHA handler failed: interaction=%s", interaction.id,
                  exc_info=(type(error), error, error.__traceback__))
        self.cog._support.schedule_error(source="Honeypot", action="CAPTCHA interaction", error=error)
        await _edit_response(interaction, content=discord_text("honeypot_captcha.verification.we_couldn_t_complete_your_check_dm"), view=None, attachments=[], embed=None, allowed_mentions=discord.AllowedMentions.none())

        if self.timeout is not None and interaction.user.id == self.user_id:
            self.stop()


class CaptchaPracticeView(CaptchaView):
    """Short-lived practice UI with no access to JoinWatch enrollment or release."""

    def __init__(self, cog, guild_id: int, user_id: int, *, question=None, stage=0, failures=0,
                 test_round=1, test_count=1, test_mode=None, previous=None):
        super().__init__(timeout=QUESTION_TIMEOUT.total_seconds())
        self.cog, self.guild_id, self.user_id = cog, guild_id, user_id
        self.question, self.stage, self.failures = question, stage, failures
        self.test_mode, self.previous = test_mode, previous
        self.upcoming = None
        self.test_round, self.test_count = test_round, test_count
        self._consumed = False
        if question is None:
            button = discord.ui.Button(
                label=discord_text("honeypot_captcha.verification.try_captcha") if failures == 0 else discord_text("honeypot_captcha.verification.try_again"),
                style=discord.ButtonStyle.primary,
                custom_id=secrets.token_urlsafe(24),
            )
            button.callback = self.answer
            self.add_item(button)
        else:
            for choice in range(6):
                button = discord.ui.Button(label=str(choice + 1), style=discord.ButtonStyle.secondary, row=choice // 3, custom_id=secrets.token_urlsafe(24))

                async def answer(interaction, selected=choice):
                    await self.answer(interaction, selected)

                button.callback = answer
                self.add_item(button)

    async def _prepare(self, previous):
        item, = await test_challenges(self.test_mode, previous=previous, count=1)
        return item, await asyncio.to_thread(render_challenge, item)

    async def on_error(self, interaction, error, item) -> None:
        await super().on_error(interaction, error, item)
        if interaction.user.id == self.user_id:
            await self._cancel_upcoming()

    async def on_timeout(self):
        await super().on_timeout()
        await self._cancel_upcoming()

    async def _cancel_upcoming(self):
        if self.upcoming:
            self.upcoming.cancel()
            await asyncio.gather(self.upcoming, return_exceptions=True)

    async def answer(self, interaction, choice=None) -> None:
        invitation = self.question is None and self.failures == 0
        await _acknowledge(interaction, thinking=invitation)
        if interaction.guild is None or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            if invitation:
                await _edit_response(interaction, content=discord_text("honeypot_captcha.verification.this_practice_is_for_the_selected_member"))
            return
        if self._consumed:
            if invitation:
                await _edit_response(interaction, content=discord_text("honeypot_captcha.verification.this_practice_has_already_started_use_your"))
            return
        # Claim before rendering so simultaneous clicks cannot start extra attempts.
        self._consumed = True
        next_view = None
        payload = {"content": discord_text("honeypot_captcha.verification.practice_passed_no_roles_or_restrictions_were"), "attachments": [], "embed": None}
        if self.question is not None and choice != self.question[0]["answer"]:
            await self._cancel_upcoming()
            if self.failures == 0:
                payload["content"] = discord_text("honeypot_captcha.verification.that_answer_wasn_t_correct_you_can")
                next_view = CaptchaPracticeView(
                    self.cog, self.guild_id, self.user_id, failures=1,
                    test_round=self.test_round, test_count=self.test_count,
                    test_mode=self.test_mode, previous=self.question[0],
                )
            else:
                payload["content"] = discord_text("honeypot_captcha.verification.both_practice_attempts_are_used_up_run")
        elif self.question is None or self.upcoming is not None:
            question = await self.upcoming if self.upcoming else await self._prepare(self.previous)
            next_view = CaptchaPracticeView(
                self.cog, self.guild_id, self.user_id, question=question,
                stage=int(self.question is not None and self.stage == 0),
                failures=0 if self.stage else self.failures,
                test_round=self.test_round + self.stage, test_count=self.test_count, test_mode=self.test_mode,
            )
            payload = _question_payload(question[1], next_view.stage, next_view.test_round, next_view.test_count)
        await _edit_response(interaction, **payload, view=next_view, allowed_mentions=discord.AllowedMentions.none())
        if next_view and next_view.question and (next_view.stage == 0 or next_view.test_round < next_view.test_count):
            next_view.upcoming = asyncio.create_task(next_view._prepare(next_view.question[0]))
        self.stop()


class VerifyPanelView(CaptchaView):
    """One persistent public Verify handler shared by the panel and invitations."""

    def __init__(self, cog) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        button = discord.ui.Button(label=discord_text("honeypot_captcha.verification.verify"), style=discord.ButtonStyle.primary, custom_id=VERIFY_CUSTOM_ID)
        button.callback = self.verify
        self.add_item(button)

    async def verify(self, interaction) -> None:
        # thinking=True creates a private reply rather than updating the public panel.
        await _acknowledge(interaction, thinking=True)
        if interaction.guild is None:
            await _edit_response(interaction, content=discord_text("honeypot_captcha.verification.use_verify_in_the_server"))
            return
        await _start(interaction)


class CaptchaRetryView(CaptchaView):
    def __init__(self, cog, guild_id: int, user_id: int, *, label: str | None = None) -> None:
        super().__init__(timeout=QUESTION_TIMEOUT.total_seconds())
        self.cog, self.guild_id, self.user_id = cog, guild_id, user_id
        button = discord.ui.Button(
            label=label if label is not None else discord_text("honeypot_captcha.verification.try_again"),
            style=discord.ButtonStyle.primary, custom_id=secrets.token_urlsafe(24))
        button.callback = self.retry
        self.add_item(button)

    async def retry(self, interaction) -> None:
        await _acknowledge(interaction)
        if interaction.guild is None or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            return
        await _start(interaction)
        self.stop()


class CaptchaQuestionView(CaptchaView):
    """Six opaque answer buttons bound to one participant and consumed stage."""

    def __init__(self, cog, guild_id: int, user_id: int, result) -> None:
        super().__init__(timeout=QUESTION_TIMEOUT.total_seconds())
        self.cog, self.guild_id, self.user_id = cog, guild_id, user_id
        self.session_id, self.stage = result.session_id, result.stage
        self._lock = asyncio.Lock()
        self._consumed = False
        for choice in range(6):
            button = discord.ui.Button(label=str(choice + 1), style=discord.ButtonStyle.secondary, row=choice // 3, custom_id=secrets.token_urlsafe(24))

            async def answer(interaction, selected=choice):
                await self.answer(interaction, selected)

            button.callback = answer
            self.add_item(button)

    async def answer(self, interaction, choice: int) -> None:
        await _acknowledge(interaction)
        if interaction.guild is None or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            return
        async with self._lock:
            if self._consumed:
                return
            cog = await _current_cog(interaction)
            if cog is None:
                self.stop()
                return
            result = await cog._joinwatch_verification.submit(
                interaction.user, self.session_id, self.stage, choice
            )
            self._consumed = True
            await show_result(cog, interaction, result)
            self.stop()
