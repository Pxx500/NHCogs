"""Parse removal commands and hand each target to the sanction service."""

from __future__ import annotations

import random
import re
from collections.abc import Collection
from datetime import datetime, timezone
from urllib.parse import urlsplit

import discord
from redbot.core import commands

from ..command_feedback import (
    is_local_check_failure,
    send_command_feedback,
    user_facing_command_message,
)
from ..command_overview import (
    MAX_FIELD_VALUE_LENGTH,
    group_overview_is_private,
    public_usage,
    send_group_overview,
)
from ..command_reply import send_private_reply, send_reply
from ..discord_admission import Priority, for_bot
from ..messages import message, message_variants, users_message
from ..operational_support import stored_user_id
from .case_messages import MESSAGE_LIMIT, pack
from .case_messages import text as case_text
from .mute_commands import parse_duration

REMOVAL_COMMANDS = frozenset({"kick", "ban", "massban", "tempban", "unban"})
REFUSAL_POOLS = {
    "ban": "ban", "tempban": "ban", "massban": "ban", "kick": "kick",
    "warn": "warning", "masswarn": "warning", "mute": "smute",
    "voiceban": "voiceban", "voicemute": "voicemute",
}
DEFAULT_BAN_DAYS = 0
MAX_BAN_DAYS = 7
UNKNOWN_MEMBER_CODE = 10007
DISCORD_ID = re.compile(r"[0-9]{15,20}")
SQLITE_ID_LIMIT = 1 << 63
INTEGER = re.compile(r"[+-]?[0-9]+")
MAX_INVITE_URL_LENGTH = 512
SETTING_DEFAULTS = {
    "ban_days": DEFAULT_BAN_DAYS,
    "ban_replies": [],
    "voiceban_replies": [],
    "invite_url": None,
    "dm_enabled": True,
    "dm_showmoderator": True,
}


def parse_user_id(value: str) -> int:
    if DISCORD_ID.fullmatch(value) or re.fullmatch(r"<@!?[0-9]{15,20}>", value):
        user_id = stored_user_id(value)
        if 0 < user_id < SQLITE_ID_LIMIT:
            return user_id
    raise commands.BadArgument(message("shared.operational_support.invalid_user"))


def parse_days(value: str) -> int:
    if INTEGER.fullmatch(value):
        days = int(value)
        if DEFAULT_BAN_DAYS <= days <= MAX_BAN_DAYS:
            return days
    raise commands.BadArgument(message("removal.invalid_days", maximum=MAX_BAN_DAYS))


def parse_ban_arguments(arguments: str, default_days: int) -> tuple[int, str | None]:
    parts = arguments.split(maxsplit=1)
    if parts and INTEGER.fullmatch(parts[0]):
        return parse_days(parts[0]), parts[1] if len(parts) > 1 else None
    return default_days, arguments.strip() or None


def parse_group_targets(first: str, arguments: str) -> tuple[list[int], str]:
    targets = [parse_user_id(first)]
    while parts := arguments.split(maxsplit=1):
        token = parts[0]
        if not (DISCORD_ID.fullmatch(token) or token.startswith("<@") and not token.startswith("<@&")):
            break
        targets.append(parse_user_id(token))
        arguments = parts[1] if len(parts) > 1 else ""
    return list(dict.fromkeys(targets)), arguments


def parse_invite_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        if (
            len(value) <= MAX_INVITE_URL_LENGTH
            and not re.search(r"[\s\x00-\x1f\x7f<>\\]", value)
            and parsed.scheme in {"http", "https"}
            and parsed.hostname
            and parsed.username is None
            and parsed.password is None
            and parsed.port != 0
        ):
            return value
    except ValueError:
        pass
    raise commands.BadArgument(message("removal.invalid_invite_url"))


async def resolve_target(ctx: commands.Context, user_id: int, action: str) -> discord.Member | discord.Object:
    if action == "unban":
        return discord.Object(id=user_id)
    member = await resolve_member(ctx.bot, ctx.guild, user_id)
    if member is not None:
        return member
    if action in {"ban", "warning"}:
        return discord.Object(id=user_id)
    raise commands.UserFeedbackCheckFailure(message("removal.member_required"))


async def resolve_member(bot, guild, user_id: int, *, priority=Priority.ENFORCEMENT) -> discord.Member | None:
    member = guild.get_member(user_id)
    if member is not None:
        return member
    try:
        return await for_bot(bot).run(priority, guild.fetch_member, user_id)
    except discord.NotFound as error:
        if error.code == UNKNOWN_MEMBER_CODE:
            return None
        raise commands.UserFeedbackCheckFailure(message("removal.member_lookup_failed")) from error
    except (discord.HTTPException, discord.RateLimited) as error:
        raise commands.UserFeedbackCheckFailure(message("removal.member_lookup_failed")) from error


async def _execute(ctx, execute, action: str, user_id: int, confirmed_peers, *, reason: str | None,
                   days: int = 0, expires_at: float | None = None, group_key: str | None = None):
    target = await resolve_target(ctx, user_id, action)
    return await execute(
        guild=ctx.guild, target=target, actor=ctx.author, action=action, reason=reason,
        confirmed_peers=confirmed_peers,
        expires_at=expires_at, days=days, request_id=f"command:{ctx.message.id}:{user_id}", group_key=group_key,
    )


def refusal_reply(pool: str, *, self_target: bool) -> str:
    kind = "self_target" if self_target else "denied_target"
    return random.choice(message_variants(f"nhmoderation.cases.{kind}.{pool}"))


async def reply_to_denied_command(cog, ctx, error: commands.CommandError) -> bool:
    """Read only the target tokens left unparsed when Red denied the command."""
    if not is_local_check_failure(error) or ctx.guild is None:
        return False
    name = ctx.command.qualified_name
    pool = REFUSAL_POOLS.get(name)
    if not pool or ctx.permissions.manage_messages:
        return False
    parts = ctx.view.buffer[ctx.view.index:].split(maxsplit=1)
    if not parts:
        return False
    try:
        if name in {"massban", "masswarn", "mute"} and len(parts) > 1:
            targets, _ = parse_group_targets(*parts)
        else:
            targets = [parse_user_id(parts[0])]
    except commands.BadArgument:
        return False
    if cog.denial_cooldown.update_rate_limit(ctx) is None:
        await send_command_feedback(ctx, refusal_reply(pool, self_target=targets == [ctx.author.id]))
    return True


class PeerConfirmation(discord.ui.View):
    def __init__(self, ctx):
        super().__init__(timeout=30)
        self.ctx = ctx
        self.confirmed = False
        self.answered = False
        for label, style, callback in (
            ("peer_confirm", discord.ButtonStyle.danger, self.confirm),
            ("cancel", discord.ButtonStyle.secondary, self.cancel),
        ):
            button = discord.ui.Button(label=case_text(label), style=style)
            button.callback = callback
            self.add_item(button)

    async def ask(self, targets, case_number):
        ctx = self.ctx
        command = ctx.clean_prefix + ctx.command.qualified_name
        if case_number is not None:
            prompt = case_text("peer_case_prompt", command=command, number=case_number)
        else:
            mentions = " ".join(f"<@{uid}>" for uid in targets)
            key = "peer_prompt" if len(targets) == 1 else "peer_group_prompt"
            prompt = case_text(key, command=command, targets=mentions)
        if len(prompt) > MESSAGE_LIMIT:
            raise commands.UserFeedbackCheckFailure(case_text("peer_too_many"))
        reply = await send_reply(ctx, prompt, view=self, allowed_mentions=discord.AllowedMentions.none())
        if not await self.wait():
            return self.confirmed
        try:
            await for_bot(ctx.bot).run_message(
                Priority.REPLY, ctx.channel.id, reply.edit, content=case_text("expired"), view=None,
            )
        except discord.NotFound:
            pass
        return False

    async def interaction_check(self, interaction):
        if (interaction.user.id != self.ctx.author.id or interaction.guild_id != self.ctx.guild.id
                or interaction.channel_id != self.ctx.channel.id):
            await interaction.response.send_message(case_text("denied"), ephemeral=True)
            return False
        if self.answered or self.is_finished():
            await interaction.response.send_message(case_text("expired"), ephemeral=True)
            return False
        self.answered = True
        return True

    async def confirm(self, interaction):
        await self.finish(interaction, True)

    async def cancel(self, interaction):
        await self.finish(interaction, False)

    async def finish(self, interaction, confirmed):
        status = case_text("peer_confirmed" if confirmed else "peer_cancelled")
        await interaction.response.edit_message(content=status, view=None)
        self.confirmed = confirmed
        self.stop()


async def review_targets(cog, ctx, targets: Collection[int]) -> frozenset[int] | None:
    """Return the peers approved for this command, or None to stop the whole command."""
    if await refuse_self_target(cog, ctx, targets):
        return None
    return await review_peers(cog, ctx, targets)


async def review_peers(cog, ctx, targets, *, case_number=None):
    guild = ctx.guild
    if (not await cog.bot.is_owner(ctx.author) or ctx.author.id == guild.owner_id
            or ctx.author.top_role >= guild.me.top_role):
        return frozenset()
    peers = []
    for uid in targets:
        if uid in (ctx.author.id, guild.me.id, guild.owner_id):
            continue
        try:
            member = await resolve_member(ctx.bot, guild, uid)
        except commands.UserFeedbackCheckFailure:
            if len(targets) == 1:
                raise
            # The normal per-target check still runs and cannot approve an unseen peer
            continue
        if member is not None and member.top_role == ctx.author.top_role:
            peers.append(uid)
    if not peers:
        return frozenset()

    if not await PeerConfirmation(ctx).ask(targets, case_number):
        return None

    actor = guild.get_member(ctx.author.id)
    channel = guild.get_channel_or_thread(ctx.channel.id)
    if (ctx.bot.get_guild(guild.id) is not guild or guild.unavailable
            or ctx.bot.get_cog("NHModeration") is not cog or not actor or not channel
            or not channel.permissions_for(actor).manage_messages or not await ctx.bot.is_owner(actor)):
        raise commands.UserFeedbackCheckFailure(message("shared.command_feedback.denied"))
    if ctx.command.qualified_name == "duration":
        cog._require_private_channel(ctx)
    return frozenset(peers)


async def refuse_self_target(cog, ctx, targets: Collection[int]) -> bool:
    """Handle a solo self-target before the command builds a failure summary."""
    if len(targets) != 1 or ctx.author.id not in targets:
        return False
    if ctx.author.id == ctx.guild.me.id or not cog.sanctions.enabled(ctx.guild.id):
        return False
    pool = REFUSAL_POOLS.get(ctx.command.qualified_name)
    if not pool:
        return False
    await send_command_feedback(ctx, refusal_reply(pool, self_target=True))
    return True


async def run_removal(cog, ctx, action: str, user: str, arguments: str, *, duration: str | None = None) -> None:
    user_id = parse_user_id(user)
    delay = None
    if duration is not None:
        try:
            delay = parse_duration(duration)
        except (ValueError, OverflowError) as error:
            raise commands.BadArgument(message("removal.invalid_duration")) from error
    reason = arguments.strip() or None
    days = 0
    if action in {"ban", "tempban"}:
        default_days = await current_setting(cog, ctx.guild, "ban_days")
        days, reason = parse_ban_arguments(arguments, default_days)
    peers = await review_targets(cog, ctx, (user_id,))
    if peers is None:
        return
    try:
        expires_at = (datetime.now(timezone.utc) + delay).timestamp() if delay else None
    except (ValueError, OverflowError, OSError) as error:
        raise commands.BadArgument(message("removal.invalid_duration")) from error
    await _execute(ctx, cog.sanctions.execute, action, user_id, peers, reason=reason, days=days, expires_at=expires_at)
    await send_success(cog, ctx, action)


async def send_success(cog, ctx, action: str) -> None:
    reply = message(f"removal.success.{action}")
    if action in {"ban", "voiceban"}:
        replies = await current_setting(cog, ctx.guild, f"{action}_replies")
        if replies:
            reply = random.choice(replies)
    await send_reply(ctx, reply, allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)


async def run_massban(cog, ctx, user: str, arguments: str) -> None:
    targets, arguments = parse_group_targets(user, arguments)
    default_days = await current_setting(cog, ctx.guild, "ban_days")
    days, reason = parse_ban_arguments(arguments, default_days)
    peers = await review_targets(cog, ctx, targets)
    if peers is None:
        return
    failures = []
    converted = 0
    group_key = f"massban:{ctx.message.id}"
    async with cog.sanctions.massban(ctx.guild, group_key):
        for user_id in targets:
            try:
                _, action = await _execute(
                    ctx, cog.sanctions.execute_with_action, "ban", user_id, peers,
                    reason=reason, days=days, group_key=group_key,
                )
                if action == "duration":
                    converted += 1
            except commands.UserFeedbackCheckFailure as error:
                failures.append((user_id, user_facing_command_message(error)))
    banned = len(targets) - len(failures) - converted
    if converted:
        summary = message("removal.massban_converted", banned=banned, converted=converted, failed=len(failures))
    else:
        summary = users_message("removal.massban_result", banned, len(targets))
    await send_reply(ctx, summary, allowed_mentions=discord.AllowedMentions.none())
    if group_overview_is_private(ctx):
        lines = (message("removal.massban_failure", user_id=user_id, error=error) for user_id, error in failures)
        for page in pack(lines):
            await send_private_reply(ctx, page, allowed_mentions=discord.AllowedMentions.none())


async def send_command_usage(ctx, error: commands.UserInputError) -> None:
    command = ctx.command
    usage = f"{ctx.clean_prefix}{command.qualified_name} {public_usage(command)}"
    format_key = "shared.command_overview.invocation"
    invocation = message(format_key, usage=usage, description=command.short_doc)
    feedback = user_facing_command_message(error)
    if isinstance(feedback, str) and not isinstance(error, commands.MissingRequiredArgument):
        invocation = f"{feedback}\n{invocation}"
    await send_command_feedback(ctx, invocation)


async def current_setting(cog, guild: discord.Guild, key: str):
    return await cog.config.guild(guild).get_raw(key, default=SETTING_DEFAULTS[key])


def setting_display(key: str, value) -> str:
    if key == "ban_days":
        if value == 0:
            return message("removal.days_zero")
        if value == 1:
            return message("removal.days_one")
        return message("removal.days_value", days=value)
    if key in {"ban_replies", "voiceban_replies"}:
        return str(len(value))
    if key == "invite_url":
        return f"<{value}>" if value else message("removal.not_configured")
    return message("removal.enabled") if value else message("removal.disabled")


async def setting_fields(cog, guild: discord.Guild, *keys: str) -> list[tuple[str, str]]:
    return [(message(f"removal.setting.{key}"), setting_display(key, await current_setting(cog, guild, key)))
            for key in keys]


async def show_replies(cog, ctx, action: str) -> None:
    cog._require_private_channel(ctx)
    replies = await current_setting(cog, ctx.guild, f"{action}_replies")
    fields = [(message("removal.reply_number", number=i), text) for i, text in enumerate(replies, start=1)]
    if not fields:
        fields.append((message("removal.reply_default"), message(f"removal.success.{action}")))
    await send_group_overview(
        ctx, title=message(f"removal.setting.{action}_replies"), extra_fields=fields, private_fields=True,
    )


async def add_reply(cog, ctx, action: str, text: str) -> None:
    cog._require_private_channel(ctx)
    text = text.strip()
    if not text or len(text) > MAX_FIELD_VALUE_LENGTH:
        raise commands.BadArgument(message("removal.reply_length", maximum=MAX_FIELD_VALUE_LENGTH))
    async with getattr(cog.config.guild(ctx.guild), f"{action}_replies")() as replies:
        if text in replies:
            raise commands.BadArgument(message("removal.reply_duplicate", number=replies.index(text) + 1))
        replies.append(text)
        result = message("removal.reply_added", action=action, number=len(replies))
    await send_private_reply(ctx, result, allowed_mentions=discord.AllowedMentions.none())


async def remove_reply(cog, ctx, action: str, number: int) -> None:
    cog._require_private_channel(ctx)
    async with getattr(cog.config.guild(ctx.guild), f"{action}_replies")() as replies:
        if not 1 <= number <= len(replies):
            raise commands.BadArgument(message(
                "removal.reply_unknown", prefix=ctx.clean_prefix, command=ctx.command.parent.qualified_name,
            ))
        replies.pop(number - 1)
        result = message("removal.reply_removed", action=action, number=number)
        if not replies:
            result = message("removal.reply_reset", action=action, default=message(f"removal.success.{action}"))
    await send_private_reply(ctx, result, allowed_mentions=discord.AllowedMentions.none())


async def configure_setting(cog, ctx, key: str, argument: str | bool | None) -> None:
    cog._require_private_channel(ctx)
    label = message(f"removal.setting.{key}")
    if argument is None:
        usage = f"{ctx.clean_prefix}{ctx.command.qualified_name} {public_usage(ctx.command)}"
        current = setting_display(key, await current_setting(cog, ctx.guild, key))
        reply = message("removal.setting_read", label=label, value=current, usage=usage)
    else:
        value = argument
        if key == "ban_days":
            value = parse_days(argument)
        elif key == "invite_url":
            value = None if argument.casefold() == "clear" else parse_invite_url(argument)
        await cog.config.guild(ctx.guild).set_raw(key, value=value)
        reply = message("removal.setting_saved", label=label, value=setting_display(key, value))
    await send_private_reply(ctx, reply, suppress_embeds=True, allowed_mentions=discord.AllowedMentions.none())
