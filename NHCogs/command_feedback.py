"""One user-facing reply for every failed command invocation."""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable

import discord
from redbot.core import commands

from NHCogs.command_reply import send_reply
from NHCogs.messages import message as discord_text

log = logging.getLogger("red.NHCogs")
UNEXPECTED_COMMAND_MESSAGE = discord_text("shared.command_feedback.unexpected_logged")
_NO_REPLY = object()
_LOCAL_CHECK_FAILURE = re.compile(r"^The check functions for command .+ failed\.$")
_GLOBAL_CHECK_FAILURE = re.compile(r"^The global check functions for command .+ failed\.$")
_IGNORED_ERROR_BASES = frozenset({BaseException, Exception, object})
_STATIC_MESSAGES = (
    ("NoPrivateMessage", discord_text("shared.command_feedback.guild_only")),
    ("PrivateMessageOnly", discord_text("shared.command_feedback.dm_only")),
    ("NSFWChannelRequired", discord_text("shared.command_feedback.nsfw_only")),
    ("MaxConcurrencyReached", discord_text("shared.command_feedback.already_running")),
    ("DisabledCommand", discord_text("shared.command_feedback.disabled")),
)
_PERMISSION_TYPES = (
    "MissingPermissions",
    "MissingRole",
    "MissingAnyRole",
    "BotMissingRole",
    "BotMissingAnyRole",
    "NotOwner",
)
_ARGUMENT_TYPES = (
    "BadArgument",
    "BadUnionArgument",
    "BadLiteralArgument",
    "ConversionError",
    "ArgumentParsingError",
    "UnexpectedQuoteError",
    "InvalidEndOfQuotedStringError",
    "ExpectedClosingQuoteError",
    "TooManyArguments",
    "UserInputError",
)
ErrorReporter = Callable[[BaseException], Awaitable[None]]


def _error_type(name: str) -> type | None:
    kind = getattr(commands, name, None)
    if isinstance(kind, type) and kind not in _IGNORED_ERROR_BASES:
        return kind
    return None


def _matches(error: BaseException, name: str) -> bool:
    kind = _error_type(name)
    return kind is not None and isinstance(error, kind)


def _error_text(error: BaseException) -> str:
    message = getattr(error, "message", None)
    if isinstance(message, str) and message.strip():
        return message.strip()
    args = getattr(error, "args", ())
    if args and isinstance(args[0], str) and args[0].strip():
        return args[0].strip()
    return ""


def _is_permissions(value: object) -> bool:
    permissions_type = getattr(discord, "Permissions", None)
    if not isinstance(permissions_type, type) or permissions_type is object:
        return False
    return isinstance(value, permissions_type)


def _flag_label(name: object) -> str:
    return str(name).replace("_", " ").title()


def _names_from_sequence(missing: object) -> list[str]:
    if missing is None or isinstance(missing, str | bytes) or _is_permissions(missing):
        return []
    try:
        items = list(missing)
    except TypeError:
        return []
    names = []
    for permission in items:
        if isinstance(permission, tuple):
            return []
        names.append(_flag_label(getattr(permission, "name", permission)))
    return names


def _names_from_permissions(missing: object) -> list[str]:
    if not _is_permissions(missing):
        return []
    try:
        pairs = list(missing)
    except TypeError:
        return []
    names = []
    for item in pairs:
        if not isinstance(item, tuple):
            continue
        try:
            name, enabled = item
        except ValueError:
            continue
        if enabled:
            names.append(_flag_label(name))
    return names


def _permission_names(error: BaseException) -> str:
    names = _names_from_sequence(getattr(error, "missing_permissions", None))
    if not names:
        names = _names_from_permissions(getattr(error, "missing", None))
    return ", ".join(names)


def _specific_feedback(error: BaseException) -> str | None:
    message = None
    if _matches(error, "UserFeedbackCheckFailure"):
        message = _error_text(error) or discord_text("shared.command_feedback.check_failed")
    elif _matches(error, "MissingRequiredArgument"):
        param = getattr(error, "param", None)
        name = getattr(param, "name", None) or discord_text("shared.command_feedback.unnamed_argument")
        message = discord_text("shared.command_feedback.missing_argument", name=name)
    elif _matches(error, "BotMissingPermissions"):
        names = _permission_names(error)
        message = (
            discord_text("shared.command_feedback.missing_bot_permissions", names=names)
            if names
            else discord_text("shared.command_feedback.missing_bot_permissions_unspecified")
        )
    elif _matches(error, "CommandOnCooldown"):
        retry_after = getattr(error, "retry_after", None)
        message = (
            discord_text("shared.command_feedback.cooldown_retry", retry_after=retry_after)
            if isinstance(retry_after, int | float)
            else discord_text("shared.command_feedback.cooldown")
        )
    else:
        for name, static_message in _STATIC_MESSAGES:
            if _matches(error, name):
                message = static_message
                break
    return message


def _argument_message(error: BaseException) -> str | None:
    for name in _ARGUMENT_TYPES:
        if _matches(error, name):
            return _error_text(error) or discord_text("shared.command_feedback.bad_argument")
    return None


def is_local_check_failure(error: BaseException) -> bool:
    """Identify Red's standard command check failure, excluding global blocks."""
    return _matches(error, "CheckFailure") and bool(_LOCAL_CHECK_FAILURE.fullmatch(_error_text(error)))


def _check_message(error: BaseException) -> str | object | None:
    for name in _PERMISSION_TYPES:
        if _matches(error, name):
            return discord_text("shared.command_feedback.denied")
    if not _matches(error, "CheckFailure"):
        return None
    text = _error_text(error)
    if _GLOBAL_CHECK_FAILURE.fullmatch(text):
        return _NO_REPLY
    if not text or is_local_check_failure(error):
        return discord_text("shared.command_feedback.denied")
    return text


def _message_for_error(error: BaseException) -> str | object | None:
    for resolver in (_specific_feedback, _argument_message, _check_message):
        message = resolver(error)
        if message is not None:
            return message
    return None


def user_facing_command_message(error: BaseException) -> str | object | None:
    """Return the reply, ``_NO_REPLY`` for a quiet global check, or None when unexpected."""
    message = _message_for_error(error)
    if message is not None:
        return message
    original = getattr(error, "original", None)
    if isinstance(original, BaseException) and original is not error:
        return _message_for_error(original)
    return None


async def send_command_feedback(ctx, content: str) -> None:
    send = getattr(ctx, "send", None)
    if not callable(send):
        log.error("Could not send command error feedback")
        return
    try:
        await send_reply(ctx, content, allowed_mentions=discord.AllowedMentions.none())
    except Exception:
        log.exception("Could not send command error feedback")


async def respond_to_command_error(ctx, error: BaseException, *, report: ErrorReporter | None = None) -> None:
    """Send one reply. Global ignore and blacklist checks stay quiet."""
    message = user_facing_command_message(error)
    if message is _NO_REPLY:
        return
    if message is None:
        original = getattr(error, "original", None)
        reported = original if isinstance(original, BaseException) else error
        guild = getattr(ctx, "guild", None)
        if report is not None and guild is not None:
            await report(reported)
            message = UNEXPECTED_COMMAND_MESSAGE
        else:
            message = discord_text("shared.command_feedback.unexpected")
    await send_command_feedback(ctx, message)
