"""Moderator CAPTCHA setup, with effects delegated to JoinWatch."""

from __future__ import annotations

import discord
from redbot.core import commands
from redbot.core.utils.chat_formatting import pagify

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
    await cog._send_config_dump(ctx, "CAPTCHA", [
        ("Configuration", "\n".join((
            f"New joins: {str(configured.joinwatch_captcha_enabled).lower()}",
            f"Role (JoinWatch): {cog._format_role_setting(ctx.guild, configured.joinwatch_auto_role_id)}",
            f"Channel: {cog._format_channel_setting(ctx.guild, configured.captcha_channel)}",
            f"Moderator log: {cog._format_channel_setting(ctx.guild, configured.captcha_log_channel)}",
            f"Panel: {'Published' if configured.captcha_panel_message_id else 'Not configured'}",
            "Two full attempts, two questions per attempt. Existing deadlines still apply",
        )))
    ])


async def check_configuration(cog, guild) -> None:
    try:
        await cog._joinwatch_verification.check_configuration(guild)
    except ValueError as error:
        raise commands.UserFeedbackCheckFailure(str(error)) from error


async def panel(cog, ctx) -> None:
    if not _private(cog, ctx):
        await ctx.send("Run this command in a private moderator channel")
        return
    config = cog.config.guild(ctx.guild)
    channel_id = await config.captcha_channel()
    channel = cog._get_text_channel_or_thread(ctx.guild, channel_id)
    if channel is None:
        raise commands.UserFeedbackCheckFailure("Configure a CAPTCHA channel first")
    missing = cog._missing_channel_permissions(ctx.guild, channel, send_messages=True, read_history=True)
    if missing:
        raise commands.UserFeedbackCheckFailure(missing)
    old_channel_id = await config.captcha_panel_channel_id()
    old_message_id = await config.captcha_panel_message_id()
    view = VerifyPanelView(cog)
    if old_message_id:
        old_channel = cog._get_text_channel_or_thread(ctx.guild, old_channel_id)
        try:
            old_message = await old_channel.fetch_message(old_message_id) if old_channel else None
        except discord.NotFound:
            old_message = None
        if old_message is not None:
            if old_channel_id != channel_id:
                raise commands.UserFeedbackCheckFailure("The existing panel is in another channel. Move it deliberately before publishing another panel")
            await old_message.edit(content=PANEL_TEXT, view=view, allowed_mentions=discord.AllowedMentions.none())
            await ctx.send("The existing CAPTCHA panel is ready", allowed_mentions=discord.AllowedMentions.none())
            return
    message = await channel.send(PANEL_TEXT, view=view, allowed_mentions=discord.AllowedMentions.none())
    await config.captcha_panel_channel_id.set(channel.id)
    await config.captcha_panel_message_id.set(message.id)
    await ctx.send("CAPTCHA panel published", allowed_mentions=discord.AllowedMentions.none())


async def restore_panels(cog) -> None:
    # Message-bound handlers win over the global handler, even after a cog reload.
    for view in cog.bot.persistent_views:
        if any(getattr(item, "custom_id", None) == VERIFY_CUSTOM_ID for item in view.children):
            view.stop()
    # A global persistent handler also restores invitation buttons after restart.
    cog.bot.add_view(VerifyPanelView(cog))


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
        raise commands.UserFeedbackCheckFailure("Configure a CAPTCHA channel and restriction role first")
    return channel, role


async def _require_member(cog, ctx, member_id, private, route) -> str:
    member = await cog._get_member_or_fetch(ctx.guild, member_id)
    if member is None:
        raise commands.UserFeedbackCheckFailure("Couldn't find that member on this server")
    channel, role = route
    if not can_read_panel_after_assignment(channel, member, role):
        if private:
            raise commands.UserFeedbackCheckFailure("This member is denied access to the CAPTCHA panel")
        return "Verification is unavailable"
    result = await cog._joinwatch_verification.enroll_member(member, source="manual", moderator_id=ctx.author.id)
    if result.status != "enrolled":
        if not private:
            return "No new verification was started"
        statuses = {
            "active": "An existing check is active or being prepared. Its deadline and penalty are unchanged",
            "pending": "A restriction is already pending. Inspect it with the CAPTCHA status command",
            "protected": "This member is protected or is a bot",
            "ambiguous": "This member already has a separate restriction",
            "verified": "This member is already verified",
            "dry_run": "Dry-run mode is enabled",
            "preparing": "Question preparation is busy. Try again shortly",
        }
        detail = statuses.get(result.status, "Check the moderator log and role permissions")
        if result.status == "active":
            entry = await cog._joinwatch_verification.inspect(member)
            if entry and entry.get("test"):
                detail = "This member has an active CAPTCHA test. That test cannot ban them"
        return f"No new ban deadline was confirmed. {detail}"
    deadline = f"<t:{int(result.deadline.timestamp())}:R>"
    sent = await send_invitation(channel, member, deadline)
    notice = "Invitation sent" if sent else "Couldn't confirm delivery of the invitation. Please notify the member"
    return f"Verification is active. {notice}"


async def send_invitation(channel, member, deadline, *, ban_on_expiry=True):
    consequence = " to avoid a ban" if ban_on_expiry else ""
    try:
        await channel.send(
            f"<@{member.id}> Please use Verify in this channel before the deadline ({deadline}){consequence}",
            delete_after=INVITATION_LIFETIME_SECONDS,
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[member], replied_user=False),
        )
    except discord.HTTPException:
        return False
    return True


async def require(cog, ctx, member_id, *others):
    private = _private(cog, ctx)
    try:
        route = await verification_route(cog, ctx.guild)
    except commands.UserFeedbackCheckFailure:
        if private:
            raise
        await ctx.send("Verification is unavailable")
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
    for page in pagify("\n".join(lines), page_length=1900):
        await ctx.send(page, allowed_mentions=discord.AllowedMentions.none())


async def test(cog, ctx, member) -> None:
    if member.bot:
        await ctx.send("Bots can't take the CAPTCHA test", allowed_mentions=discord.AllowedMentions.none())
        return
    if await cog._is_protected_member(member):
        await ctx.send(
            "This member is protected from restrictions, but can still try the CAPTCHA",
            view=CaptchaPracticeView(cog, ctx.guild.id, member.id),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return
    result = await cog._joinwatch_verification.enroll_test(member, moderator_id=ctx.author.id)
    descriptions = {
        "active": "This member already has an active check. It hasn't been reset",
        "pending": "This member has a pending role assignment. It hasn't been reset",
        "ambiguous": "This member already has a restriction outside this check. It hasn't been changed",
        "unavailable": "The test can't start. Check the configured JoinWatch role and the bot's role permissions",
        "protected": "This member is now protected from restrictions. Run the command again to try the CAPTCHA without role changes",
        "preparing": "Test check registered. The member can use Verify while the questions prepare",
        "enrolled": "Test check registered. The member can use Verify",
        "question": "Test check ready. The member can use Verify",
        "complete": "Test check ready. The member can use Verify",
        "dry_run": "Test is in dry-run mode. No role changes were made",
    }
    await ctx.send(descriptions.get(result.status, "The test couldn't be started"), allowed_mentions=discord.AllowedMentions.none())


async def status(cog, ctx, member) -> None:
    if not _private(cog, ctx):
        await ctx.send("Run this command in a private moderator channel")
        return
    result = await cog._joinwatch_verification.inspect(member, include_interrupted=True)
    if not result:
        await ctx.send("No active check for this member", allowed_mentions=discord.AllowedMentions.none())
        return
    rows = [f"{key.replace('_', ' ').capitalize()}: {value}" for key, value in result.items()]
    await cog._send_config_dump(ctx, "Member check", [("Current state", "\n".join(rows))])


async def resolve(cog, ctx, member, reason: str) -> None:
    if not _private(cog, ctx):
        await ctx.send("Run this command in a private moderator channel")
        return
    result = await cog._joinwatch_verification.release(member, outcome="manual", moderator_id=ctx.author.id, reason=reason)
    messages = {
        "complete": "The member's check is resolved",
        "complete_restricted": "The check is resolved, but an independent restriction remains",
        "role_review": "Check who assigned the restriction role. If it belongs only to this interrupted check, remove it and run resolve again",
    }
    await ctx.send(messages.get(result.status, "The check couldn't be resolved. Review the current restriction"), allowed_mentions=discord.AllowedMentions.none())
