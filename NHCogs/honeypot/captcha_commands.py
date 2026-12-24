"""Moderator CAPTCHA setup, with effects delegated to JoinWatch."""

from __future__ import annotations

import asyncio
import reprlib

import discord
from redbot.core import commands
from redbot.core.utils.chat_formatting import pagify

from NHCogs.approved_guilds import add_persistent_view
from NHCogs.command_reply import expire_message, send_private_reply, send_reply
from NHCogs.discord_admission import Priority, for_bot
from NHCogs.messages import message as discord_text

from .captcha import TEST_MODES
from .captcha_views import (
    INVITATION_LIFETIME_SECONDS,
    PANEL_TEXT,
    VERIFY_CUSTOM_ID,
    CaptchaPracticeView,
    VerifyPanelView,
)
from .settings import GuildSettings


def _private(cog, ctx) -> bool:
    return cog._channel_is_private(ctx.guild, ctx.channel)


async def config_captcha(cog, ctx) -> None:
    configured = GuildSettings.from_mapping(await cog.config.guild(ctx.guild).all())
    await cog._send_config_dump(ctx, discord_text("honeypot_captcha.commands.captcha"), [
        (discord_text("honeypot_captcha.commands.configuration"), "\n".join((
            discord_text("honeypot_captcha.commands.new_joins", lower=str(configured.joinwatch_captcha_enabled).lower()),
            discord_text("honeypot_captcha.commands.role_joinwatch", role_setting=cog._format_role_setting(ctx.guild, configured.joinwatch_auto_role_id)),
            discord_text("honeypot_captcha.commands.channel", channel_setting=cog._format_channel_setting(ctx.guild, configured.captcha_channel)),
            discord_text("honeypot_captcha.commands.moderator_log", channel_setting=cog._format_channel_setting(ctx.guild, configured.captcha_log_channel)),
            discord_text("honeypot_captcha.commands.panel", value=discord_text("honeypot_captcha.commands.published") if configured.captcha_panel_message_id else discord_text("honeypot_captcha.commands.not_configured")),
            discord_text("honeypot_captcha.commands.two_full_attempts_two_questions_per_attempt"),
        )))
    ])


async def check_configuration(cog, guild) -> None:
    try:
        await cog._joinwatch_verification.check_configuration(guild)
    except ValueError as error:
        raise commands.UserFeedbackCheckFailure(str(error)) from error


async def panel(cog, ctx) -> None:
    if not _private(cog, ctx):
        await send_reply(ctx, discord_text("honeypot_captcha.commands.run_this_command_in_a_private_moderator"))
        return
    config = cog.config.guild(ctx.guild)
    channel_id = await config.captcha_channel()
    channel = cog._get_text_channel_or_thread(ctx.guild, channel_id)
    if channel is None:
        raise commands.UserFeedbackCheckFailure(discord_text("honeypot_captcha.commands.configure_a_captcha_channel_first"))
    missing = cog._missing_channel_permissions(ctx.guild, channel, send_messages=True, read_history=True)
    if missing:
        raise commands.UserFeedbackCheckFailure(missing)
    old_channel_id = await config.captcha_panel_channel_id()
    old_message_id = await config.captcha_panel_message_id()
    view = VerifyPanelView(cog)
    if old_message_id:
        old_channel = cog._get_text_channel_or_thread(ctx.guild, old_channel_id)
        try:
            old_message = await for_bot(ctx.bot).run(Priority.REPLY, old_channel.fetch_message, old_message_id) if old_channel else None
        except discord.NotFound:
            old_message = None
        if old_message is not None:
            if old_channel_id != channel_id:
                raise commands.UserFeedbackCheckFailure(discord_text("honeypot_captcha.commands.the_existing_panel_is_in_another_channel"))
            await for_bot(ctx.bot).run(Priority.REPLY, old_message.edit, content=PANEL_TEXT, view=view, allowed_mentions=discord.AllowedMentions.none())
            await send_reply(ctx, discord_text("honeypot_captcha.commands.the_existing_captcha_panel_is_ready"), allowed_mentions=discord.AllowedMentions.none())
            return
    message = await for_bot(cog.bot).send_message(Priority.REPLY, channel, PANEL_TEXT, view=view, allowed_mentions=discord.AllowedMentions.none())
    await config.captcha_panel_channel_id.set(channel.id)
    await config.captcha_panel_message_id.set(message.id)
    await send_reply(ctx, discord_text("honeypot_captcha.commands.captcha_panel_published"), allowed_mentions=discord.AllowedMentions.none())


async def restore_panels(cog) -> None:
    # Message-bound handlers win over the global handler, even after a cog reload.
    for view in cog.bot.persistent_views:
        if any(getattr(item, "custom_id", None) == VERIFY_CUSTOM_ID for item in view.children):
            view.stop()
    # A global persistent handler also restores invitation buttons after restart.
    add_persistent_view(cog.bot, VerifyPanelView(cog))


def can_read_panel_after_assignment(channel, member, restriction_role):
    # Configuration validation already checked access with the restriction role alone
    personal = channel.overwrites_for(member)
    role_overwrites = [channel.overwrites_for(role) for role in (*member.roles, restriction_role)
                       if role.id != member.guild.id]
    for permission in ("view_channel", "read_message_history"):
        personal_value = getattr(personal, permission)
        if personal_value is False:
            return False
        if personal_value is None:
            role_values = [getattr(overwrite, permission) for overwrite in role_overwrites]
            if False in role_values and True not in role_values:
                return False
    return True


async def verification_route(cog, guild):
    await check_configuration(cog, guild)
    if missing := cog._missing_action_permission(guild, "ban"):
        raise commands.UserFeedbackCheckFailure(missing)
    config = cog.config.guild(guild)
    channel = cog._get_text_channel_or_thread(guild, await config.captcha_channel())
    role = guild.get_role(await config.get_raw("joinwatch_auto_role_id"))
    if channel is None or role is None:
        raise commands.UserFeedbackCheckFailure(discord_text("honeypot_captcha.commands.configure_a_captcha_channel_and_restriction_role"))
    return channel, role


async def _require_member(cog, ctx, member_id, private, route) -> str:
    member = await cog._get_member_or_fetch(ctx.guild, member_id)
    if member is None:
        raise commands.UserFeedbackCheckFailure(discord_text("honeypot_captcha.commands.couldn_t_find_that_member_on_this"))
    channel, role = route
    if not can_read_panel_after_assignment(channel, member, role):
        if private:
            raise commands.UserFeedbackCheckFailure(discord_text("honeypot_captcha.commands.this_member_is_denied_access_to_the"))
        return discord_text("honeypot_captcha.commands.verification_is_unavailable")
    result = await cog._joinwatch_verification.enroll_member(member, source="manual", moderator_id=ctx.author.id)
    if result.status != "enrolled":
        if not private:
            return discord_text("honeypot_captcha.commands.no_new_verification_was_started")
        statuses = {
            "active": discord_text("honeypot_captcha.commands.this_check_is_already_active_or_being"),
            "pending": discord_text("honeypot_captcha.commands.a_restriction_is_already_pending_so_check"),
            "protected": discord_text("honeypot_captcha.commands.this_member_is_protected_or_is_a"),
            "ambiguous": discord_text("honeypot_captcha.commands.this_member_already_has_a_separate_restriction"),
            "verified": discord_text("honeypot_captcha.commands.this_member_is_already_verified"),
            "dry_run": discord_text("honeypot_captcha.commands.dry_run_mode_is_enabled"),
            "preparing": discord_text("honeypot_captcha.commands.captcha_questions_are_being_prepared_so_try"),
        }
        detail = statuses.get(result.status, discord_text("honeypot_captcha.commands.couldn_t_confirm_a_new_ban_deadline"))
        if result.status == "active":
            entry = await cog._joinwatch_verification.inspect(member)
            if entry and entry.get("test"):
                detail = discord_text("honeypot_captcha.commands.this_member_already_has_a_captcha_test")
        return detail
    deadline = f"<t:{int(result.deadline.timestamp())}:R>"
    if await send_invitation(cog, channel, member, deadline):
        return discord_text("honeypot_captcha.commands.captcha_is_active_ping_sent")
    return discord_text("honeypot_captcha.commands.verification_is_active_but_i_couldn_t")


async def send_invitation(cog, channel, member, deadline, *, ban_on_expiry=True):
    consequence = discord_text("honeypot_captcha.commands.to_avoid_a_ban") if ban_on_expiry else ""
    try:
        invitation = await for_bot(cog.bot).send_message(Priority.REPLY, channel,
            discord_text("honeypot_captcha.commands.please_use_verify_in_this_channel_before", member_id=member.id, deadline=deadline, consequence=consequence),
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[member], replied_user=False),
        )
        expire_message(cog.bot, invitation, INVITATION_LIFETIME_SECONDS)
    except (discord.HTTPException, discord.RateLimited, OSError, asyncio.TimeoutError):
        return False
    return True


async def require(cog, ctx, member_id, *others):
    private = _private(cog, ctx)
    try:
        route = await verification_route(cog, ctx.guild)
    except commands.UserFeedbackCheckFailure:
        if private:
            raise
        await send_reply(ctx, discord_text("honeypot_captcha.commands.verification_is_unavailable"))
        return
    ids = tuple(dict.fromkeys((member_id, *others)))
    lines = []
    for uid in ids:
        try:
            notice = await _require_member(cog, ctx, uid, private, route)
        except commands.UserFeedbackCheckFailure as error:
            if len(ids) == 1:
                raise
            notice = str(error)
        lines.append(f"<@{uid}> {notice}" if len(ids) > 1 else notice)
    send = send_private_reply if private else send_reply
    for page in pagify("\n".join(lines), page_length=1900):
        await send(ctx, page, allowed_mentions=discord.AllowedMentions.none())


PRACTICE_FLAG = "--no-shadowban"
TEST_USAGE = "<member> [count]"
if TEST_MODES:
    TEST_USAGE += f" [{'|'.join(TEST_MODES)}]"
TEST_USAGE += f" [{PRACTICE_FLAG}]"


async def test(cog, ctx, member, count="1", *flags) -> None:
    if isinstance(count, str) and count.startswith("--"):
        count, flags = "1", (count, *flags)
    practice = PRACTICE_FLAG in flags
    modes = [flag for flag in flags if flag != PRACTICE_FLAG]
    test_mode = TEST_MODES.get(modes[0]) if modes else None
    if (
        flags.count(PRACTICE_FLAG) > 1
        or len(modes) > 1
        or (modes and test_mode is None)
        or (isinstance(count, str) and not count.isdecimal())
    ):
        raise commands.UserFeedbackCheckFailure(
            discord_text("honeypot_captcha.commands.test_usage", prefix=ctx.clean_prefix, usage=TEST_USAGE)
        )
    try:
        count = int(count)
    except ValueError:
        raise commands.UserFeedbackCheckFailure(discord_text("honeypot_captcha.commands.positive_count")) from None
    if count < 1:
        raise commands.UserFeedbackCheckFailure(discord_text("honeypot_captcha.commands.positive_count"))
    if member.bot:
        await send_reply(ctx, discord_text("honeypot_captcha.commands.bots_can_t_take_the_captcha_test"), allowed_mentions=discord.AllowedMentions.none())
        return
    if practice or await cog._is_protected_member(member):
        invitation = (
            discord_text("honeypot_captcha.commands.practice_invitation", member_id=member.id, count=reprlib.repr(count))
            if practice else discord_text("honeypot_captcha.commands.this_member_is_protected_from_restrictions_but")
        )
        await send_reply(ctx, invitation,
            view=CaptchaPracticeView(cog, ctx.guild.id, member.id, test_count=count, test_mode=test_mode),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return
    result = await cog._joinwatch_verification.enroll_test(member, moderator_id=ctx.author.id, count=count, test_mode=test_mode)
    descriptions = {
        "active": discord_text("honeypot_captcha.commands.this_member_already_has_an_active_check"),
        "pending": discord_text("honeypot_captcha.commands.this_member_has_a_pending_role_assignment"),
        "ambiguous": discord_text("honeypot_captcha.commands.this_member_already_has_a_restriction_outside"),
        "unavailable": discord_text("honeypot_captcha.commands.the_test_can_t_start_check_the"),
        "protected": discord_text("honeypot_captcha.commands.this_member_is_now_protected_from_restrictions"),
        "preparing": discord_text("honeypot_captcha.commands.test_not_started"),
        "enrolled": discord_text("honeypot_captcha.commands.test_registered", count=reprlib.repr(count)),
        "question": discord_text("honeypot_captcha.commands.test_check_ready_the_member_can_use"),
        "complete": discord_text("honeypot_captcha.commands.test_check_ready_the_member_can_use"),
        "dry_run": discord_text("honeypot_captcha.commands.test_is_in_dry_run_mode_no"),
    }
    if result.status == "enrolled" and test_mode:
        descriptions["enrolled"] = test_mode.registered(reprlib.repr(count))
    await send_reply(ctx, descriptions.get(result.status, discord_text("honeypot_captcha.commands.the_test_couldn_t_be_started")), allowed_mentions=discord.AllowedMentions.none())


async def status(cog, ctx, member) -> None:
    if not _private(cog, ctx):
        await send_reply(ctx, discord_text("honeypot_captcha.commands.run_this_command_in_a_private_moderator"))
        return
    result = await cog._joinwatch_verification.inspect(member, include_interrupted=True)
    if not result:
        await send_private_reply(ctx, discord_text("honeypot_captcha.commands.no_active_check_for_this_member"), allowed_mentions=discord.AllowedMentions.none())
        return
    rows = [f"{key.replace('_', ' ').capitalize()}: {value}" for key, value in result.items()]
    await cog._send_config_dump(ctx, discord_text("honeypot_captcha.commands.member_check"), [(discord_text("honeypot_captcha.commands.current_state"), "\n".join(rows))])


async def resolve(cog, ctx, member_id: int, reason: str) -> None:
    if not _private(cog, ctx):
        await send_reply(ctx, discord_text("honeypot_captcha.commands.run_this_command_in_a_private_moderator"))
        return
    result = await cog._joinwatch_verification.release_id(ctx.guild, member_id, outcome="manual", moderator_id=ctx.author.id, reason=reason)
    messages = {
        "complete": discord_text("honeypot_captcha.commands.the_member_s_check_is_resolved"),
        "complete_restricted": discord_text("honeypot_captcha.commands.the_check_is_resolved_but_an_independent"),
        "role_review": discord_text("honeypot_captcha.commands.check_who_assigned_the_restriction_role_if"),
    }
    await send_private_reply(ctx, messages.get(result.status, discord_text("honeypot_captcha.commands.the_check_couldn_t_be_resolved_review")), allowed_mentions=discord.AllowedMentions.none())
