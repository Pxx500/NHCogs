from __future__ import annotations

from redbot.core import commands

from NHCogs.messages import message as msg

SNOWFLAKE_THRESHOLD = 2**63
MIN_SNOWFLAKE_DIGITS = 17
MAX_SNOWFLAKE_DIGITS = len(str(SNOWFLAKE_THRESHOLD))
BOUNDARY_AND_COUNT_ARGUMENTS = 2
BOUNDARY_COUNT_AND_FLAG_ARGUMENTS = 3
TRUE_VALUES = frozenset({"1", "yes", "y", "true", "t", "on", "enable", "enabled"})
FALSE_VALUES = frozenset({"0", "no", "n", "false", "f", "off", "disable", "disabled"})


def parse_raw_message_id(argument: str) -> int:
    if (
        argument.isascii()
        and argument.isdigit()
        and MIN_SNOWFLAKE_DIGITS <= len(argument) <= MAX_SNOWFLAKE_DIGITS
        and int(argument) < SNOWFLAKE_THRESHOLD
    ):
        return int(argument)
    raise ValueError(msg("cleanup.converters.invalid_message_id", argument=argument))


class RawMessageId(commands.Converter):
    async def convert(self, ctx: commands.Context, argument: str) -> int:
        try:
            return parse_raw_message_id(argument)
        except ValueError as error:
            raise commands.BadArgument(str(error)) from error


def parse_before_arguments(
    ctx: commands.Context,
    arguments: str,
) -> tuple[int, int, bool]:
    parts = arguments.split()
    has_reply = getattr(getattr(ctx.message, "reference", None), "message_id", None)
    if has_reply and len(parts) == 1:
        return resolve_boundary_id(ctx, None), _parse_count(parts[0]), False
    if (
        has_reply
        and len(parts) == BOUNDARY_AND_COUNT_ARGUMENTS
        and parts[1].casefold() in TRUE_VALUES | FALSE_VALUES
    ):
        return (
            resolve_boundary_id(ctx, None),
            _parse_count(parts[0]),
            _parse_bool(parts[1]),
        )
    if len(parts) not in {
        BOUNDARY_AND_COUNT_ARGUMENTS,
        BOUNDARY_COUNT_AND_FLAG_ARGUMENTS,
    }:
        raise commands.UserFeedbackCheckFailure(msg("cleanup.cog.before_usage", prefix=ctx.clean_prefix))
    try:
        boundary_id = parse_raw_message_id(parts[0])
    except ValueError as error:
        raise commands.UserFeedbackCheckFailure(str(error)) from error
    return (
        boundary_id,
        _parse_count(parts[1]),
        _parse_bool(parts[2]) if len(parts) == BOUNDARY_COUNT_AND_FLAG_ARGUMENTS else False,
    )


def _parse_count(argument: str) -> int:
    try:
        return int(argument)
    except ValueError as error:
        raise commands.UserFeedbackCheckFailure(msg("cleanup.cog.invalid_count")) from error


def _parse_bool(argument: str) -> bool:
    normalized = argument.casefold()
    if normalized in TRUE_VALUES:
        return True
    if normalized in FALSE_VALUES:
        return False
    raise commands.UserFeedbackCheckFailure(msg("cleanup.cog.invalid_pinned"))


def resolve_boundary_id(ctx: commands.Context, supplied: int | None) -> int:
    if supplied is not None:
        return supplied
    reference = getattr(ctx.message, "reference", None)
    message_id = getattr(reference, "message_id", None)
    if message_id is None:
        raise commands.UserFeedbackCheckFailure(msg("cleanup.cog.missing_boundary"))
    return int(message_id)
