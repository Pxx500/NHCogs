from __future__ import annotations

import re
from dataclasses import dataclass

from NHCogs.messages import message as msg

PLACEHOLDER_PATTERN = re.compile(r"{([^{}]+)}")
NUMERIC_PREFIX_PATTERN = re.compile(r"^(\d+)(.*)$")
BUILTIN_CONVERTERS = {
    "bool",
    "complex",
    "float",
    "frozenset",
    "int",
    "list",
    "query",
    "set",
    "str",
    "tuple",
}
MEMBER_FIELDS = frozenset(
    {
        "avatar",
        "color",
        "colour",
        "created_at",
        "display_avatar",
        "display_name",
        "global_name",
        "guild_avatar",
        "id",
        "joined_at",
        "mention",
        "name",
        "nick",
    }
)
# discord.py resolves types such as Message, Guild and User across every server the bot can see.
# Only add types and fields that are safe to show to anyone who can run a custom command.
DISCORD_ARGUMENT_FIELDS = {
    "Member": MEMBER_FIELDS,
    "PartialEmoji": frozenset({"animated", "id", "name", "url"}),
    "Role": frozenset({"color", "colour", "created_at", "id", "mention", "name"}),
}
GUILD_FIELDS = frozenset({"created_at", "icon", "id", "member_count", "name"})
CONTEXT_FIELDS = {
    "author": MEMBER_FIELDS,
    "channel": frozenset({"id", "mention", "name"}),
    "guild": GUILD_FIELDS,
    "message": frozenset({"content", "created_at", "id", "jump_url"}),
    "server": GUILD_FIELDS,
}
CONVERTER_NAMES = {
    name.casefold(): name for name in (*BUILTIN_CONVERTERS, *DISCORD_ARGUMENT_FIELDS)
}
MAX_ARGUMENT_INDEX = 9
MAX_QUOTED_NAME_LENGTH = 50


class ArgumentSignatureError(ValueError):
    pass


@dataclass(frozen=True)
class NumericPlaceholder:
    token: str
    index: int
    converter: str | None
    attribute: str | None


def numeric_placeholders(response: str) -> tuple[NumericPlaceholder, ...]:
    placeholders: list[NumericPlaceholder] = []
    for match in PLACEHOLDER_PATTERN.finditer(response):
        token = match.group(1)
        field, separator, format_spec = token.partition(":")
        numeric = NUMERIC_PREFIX_PATTERN.match(field)
        if numeric is None:
            continue
        raw_index, field_suffix = numeric.groups()
        attribute = field_suffix if field_suffix.startswith(".") else None
        converter = None
        if separator:
            converter, dot, format_attribute = format_spec.partition(".")
            if attribute is None and dot:
                attribute = f".{format_attribute}"
        placeholders.append(
            NumericPlaceholder(
                token=token,
                index=int(raw_index),
                converter=converter or None,
                attribute=attribute,
            )
        )
    return tuple(placeholders)


def _quoted(name: str) -> str:
    clipped = name[:MAX_QUOTED_NAME_LENGTH].replace("`", "'")
    return f"`{clipped}`"


def _normalized_converter_name(raw: str | None) -> str | None:
    if raw is None:
        return None
    name = raw.casefold().removesuffix("converter")
    if name not in CONVERTER_NAMES:
        raise ArgumentSignatureError(
            msg(
                "custom_commands.arguments.unsupported_type",
                converter=_quoted(raw),
                supported=", ".join(sorted(CONVERTER_NAMES.values(), key=str.casefold)),
            )
        )
    return name


def _check_argument_field(converter: str | None, attribute: str) -> None:
    name = CONVERTER_NAMES[converter] if converter is not None else "str"
    if name not in DISCORD_ARGUMENT_FIELDS:
        raise ArgumentSignatureError(
            msg(
                "custom_commands.arguments.type_without_fields",
                field=_quoted(attribute.removeprefix(".")),
                supported=", ".join(DISCORD_ARGUMENT_FIELDS),
            )
        )
    field = attribute.removeprefix(".")
    if field not in DISCORD_ARGUMENT_FIELDS[name]:
        raise ArgumentSignatureError(
            msg(
                "custom_commands.arguments.unsupported_field",
                owner=name,
                field=_quoted(field),
                supported=", ".join(sorted(DISCORD_ARGUMENT_FIELDS[name])),
            )
        )


def argument_signature(response: str) -> tuple[str | None, ...]:
    """Return the converter for each position after checking every numeric placeholder."""
    placeholders = numeric_placeholders(response)
    if not placeholders:
        return ()

    first_index = min(item.index for item in placeholders)
    relative_indices = {item.index - first_index for item in placeholders}
    final_index = max(relative_indices)
    if final_index > MAX_ARGUMENT_INDEX:
        raise ArgumentSignatureError(msg("custom_commands.arguments.too_many"))
    expected_indices = set(range(final_index + 1))
    missing = expected_indices - relative_indices
    if missing:
        rendered = ", ".join(str(index + first_index) for index in sorted(missing))
        raise ArgumentSignatureError(msg("custom_commands.arguments.missing", rendered=rendered))

    signature: list[str | None] = [None] * (final_index + 1)
    for placeholder in placeholders:
        position = placeholder.index - first_index
        converter = _normalized_converter_name(placeholder.converter)
        existing = signature[position]
        if existing is not None and converter is not None and existing != converter:
            raise ArgumentSignatureError(
                msg(
                    "custom_commands.arguments.conflicting_converters",
                    index=placeholder.index,
                    existing=existing,
                    converter=converter,
                )
            )
        if converter is not None:
            signature[position] = converter
    # The type can be set by any placeholder for the same argument
    for placeholder in placeholders:
        if placeholder.attribute is not None:
            _check_argument_field(signature[placeholder.index - first_index], placeholder.attribute)
    return tuple(signature)
