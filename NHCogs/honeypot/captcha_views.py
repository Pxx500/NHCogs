"""Discord CAPTCHA presentation, with all decisions owned by JoinWatch."""

from __future__ import annotations

import asyncio
import io
import logging
import secrets
import time
from datetime import datetime, timezone

import discord

from .captcha import generate_challenge, render_challenge

VERIFY_CUSTOM_ID = "honeypot:captcha:verify"
PANEL_TEXT = "Complete the quick check below to lift your account restriction"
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


def _question_payload(question, stage: int) -> dict:
    embed = discord.Embed()
    embed.set_image(url="attachment://quick-check.webp")
    return {
        "content": f"Quick check: {stage + 1} of 2\n{question.prompt}",
        "attachments": [discord.File(io.BytesIO(question.image_webp), filename="quick-check.webp")],
        "embed": embed,
    }


def _deadline_text(result) -> str:
    deadline = result.deadline
    if deadline is None:
        return ""
    return (
        f"\nYour existing ban deadline still applies: <t:{int(deadline.timestamp())}:F>,"
        " even if you contact a moderator"
    )


async def show_result(cog, interaction, result) -> None:  # noqa: PLR0912 - explicit participant-facing outcomes
    """Update the same private reply without exposing operational metadata."""
    view = None
    embed = None
    attachments = []
    if result.status == "question":
        payload = _question_payload(result.question, result.stage)
        content, attachments = payload["content"], payload["attachments"]
        embed = payload["embed"]
        view = CaptchaQuestionView(cog, interaction.guild.id, interaction.user.id, result)
    elif result.status == "incorrect":
        content = "That answer wasn't correct, but you can try one more full check"
        view = CaptchaRetryView(cog, interaction.guild.id, interaction.user.id)
    elif result.status == "locked":
        content = "You've used both attempts, so please DM a moderator for help" + _deadline_text(result)
    elif result.status == "preparing":
        content = "We're preparing your check, so please try again shortly"
        view = CaptchaRetryView(cog, interaction.guild.id, interaction.user.id, label="Check again")
    elif result.status == "complete":
        try:
            await interaction.delete_original_response()
        except discord.NotFound:
            pass
        except discord.HTTPException:
            log.warning("Could not dismiss completed CAPTCHA: interaction=%s", interaction.id, exc_info=True)
        return
    elif result.status == "complete_restricted":
        content = "You passed the check, but your restriction still requires moderator review. Please DM a moderator"
    elif result.status == "release_pending":
        content = "Your answers are correct, but we couldn't finish lifting the restriction yet. Please try again shortly"
        view = CaptchaRetryView(cog, interaction.guild.id, interaction.user.id, label="Check again")
    elif result.status == "dry_run":
        content = "This test is running in preview mode, so your roles haven't changed"
    elif result.status == "stale":
        content = "Use Verify to open your current check because this one is no longer active"
    elif result.status in {"error", "protected", "ambiguous"}:
        content = "We couldn't complete your check, so please DM a moderator for help" + _deadline_text(result)
    else:
        content = "A check isn't available for your restriction, so please DM a moderator for help"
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
        await _edit_response(interaction, content="Verification is temporarily unavailable. Please try Verify again shortly", view=None, attachments=[], embed=None)
    return cog


async def _start(interaction) -> None:
    cog = await _current_cog(interaction)
    if cog is None:
        return
    result = await cog._joinwatch_verification.start(interaction.user)
    await show_result(cog, interaction, result)


class CaptchaView(discord.ui.View):
    """Keep unexpected failures private while reporting them to maintainers."""

    async def on_error(self, interaction, error, item) -> None:
        log.error("CAPTCHA handler failed: interaction=%s", interaction.id,
                  exc_info=(type(error), error, error.__traceback__))
        self.cog._support.schedule_error(source="Honeypot", action="CAPTCHA interaction", error=error)
        await _edit_response(interaction, content="We couldn't complete your check, so please DM a moderator for help", view=None, attachments=[], embed=None, allowed_mentions=discord.AllowedMentions.none())


class CaptchaPracticeView(CaptchaView):
    """Short-lived practice UI with no access to JoinWatch enrollment or release."""

    def __init__(self, cog, guild_id: int, user_id: int, *, questions=None, stage=0, failures=0):
        super().__init__(timeout=300)
        self.cog, self.guild_id, self.user_id = cog, guild_id, user_id
        self.questions, self.stage, self.failures = questions, stage, failures
        self._consumed = False
        if questions is None:
            button = discord.ui.Button(
                label="Try CAPTCHA" if failures == 0 else "Try again",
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

    async def answer(self, interaction, choice=None) -> None:
        invitation = self.questions is None and self.failures == 0
        await _acknowledge(interaction, thinking=invitation)
        if interaction.guild is None or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            if invitation:
                await _edit_response(interaction, content="This practice is for the selected member only")
            return
        if self._consumed:
            if invitation:
                await _edit_response(interaction, content="This practice has already started. Use your private question reply")
            return
        # Claim before rendering so simultaneous clicks cannot start extra attempts.
        self._consumed = True
        next_view = None
        payload = {"content": "Practice passed! No roles or restrictions were changed", "attachments": [], "embed": None}
        if self.questions is None:
            def prepare():
                return tuple((item["answer"], render_challenge(item)) for item in (generate_challenge(), generate_challenge()))

            questions = await asyncio.to_thread(prepare)
            next_view = CaptchaPracticeView(self.cog, self.guild_id, self.user_id, questions=questions, failures=self.failures)
        elif choice != self.questions[self.stage][0]:
            if self.failures == 0:
                payload["content"] = "That answer wasn't correct. You can try one more full practice"
                next_view = CaptchaPracticeView(self.cog, self.guild_id, self.user_id, failures=1)
            else:
                payload["content"] = "Both practice attempts are used up. Run the test command again to play again. No restrictions were changed"
        elif self.stage == 0:
            next_view = CaptchaPracticeView(self.cog, self.guild_id, self.user_id, questions=self.questions, stage=1, failures=self.failures)
        if next_view is not None and next_view.questions is not None:
            payload = _question_payload(next_view.questions[next_view.stage][1], next_view.stage)
        await _edit_response(interaction, **payload, view=next_view, allowed_mentions=discord.AllowedMentions.none())
        self.stop()


class VerifyPanelView(CaptchaView):
    """One persistent public Verify handler shared by the panel and invitations."""

    def __init__(self, cog) -> None:
        super().__init__(timeout=None)
        self.cog = cog
        button = discord.ui.Button(label="Verify", style=discord.ButtonStyle.primary, custom_id=VERIFY_CUSTOM_ID)
        button.callback = self.verify
        self.add_item(button)

    async def verify(self, interaction) -> None:
        # thinking=True creates a private reply rather than updating the public panel.
        await _acknowledge(interaction, thinking=True)
        if interaction.guild is None:
            await _edit_response(interaction, content="Use Verify in the server")
            return
        await _start(interaction)


class CaptchaRetryView(CaptchaView):
    def __init__(self, cog, guild_id: int, user_id: int, *, label="Try again") -> None:
        super().__init__(timeout=300)
        self.cog, self.guild_id, self.user_id = cog, guild_id, user_id
        button = discord.ui.Button(label=label, style=discord.ButtonStyle.primary, custom_id=secrets.token_urlsafe(24))
        button.callback = self.retry
        self.add_item(button)

    async def retry(self, interaction) -> None:
        await _acknowledge(interaction)
        if interaction.guild is None or interaction.guild.id != self.guild_id or interaction.user.id != self.user_id:
            return
        await _start(interaction)


class CaptchaQuestionView(CaptchaView):
    """Six opaque answer buttons bound to one participant and consumed stage."""

    def __init__(self, cog, guild_id: int, user_id: int, result) -> None:
        super().__init__(timeout=300)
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
                return
            result = await cog._joinwatch_verification.submit(
                interaction.user, self.session_id, self.stage, choice
            )
            self._consumed = True
            await show_result(cog, interaction, result)
