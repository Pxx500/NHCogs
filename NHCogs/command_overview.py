from __future__ import annotations

import typing

import discord
from redbot.core import commands

from NHCogs.command_reply import send_reply
from NHCogs.messages import message as discord_text

ConfigurationSender = typing.Callable[[], typing.Awaitable[None]]
MAX_FIELD_VALUE_LENGTH = 1024


def channel_is_private(guild: typing.Any, channel: typing.Any) -> bool:
    default_role = getattr(guild, "default_role", None)
    permissions_for = getattr(channel, "permissions_for", None)
    if default_role is None or not callable(permissions_for):
        return False
    try:
        permissions = permissions_for(default_role)
    except (AttributeError, TypeError):
        return False
    return not bool(getattr(permissions, "view_channel", True))


def group_overview_is_private(ctx: commands.Context) -> bool:
    return channel_is_private(
        getattr(ctx, "guild", None),
        getattr(ctx, "channel", None),
    )


def _is_hidden(command: typing.Any) -> bool:
    return bool(getattr(command, "hidden", False))


def _visible_children(command: typing.Any) -> list[typing.Any]:
    return [
        child
        for child in getattr(command, "commands", ())
        if not _is_hidden(child)
    ]


def public_usage(command: typing.Any) -> str:
    """Return the usage string shown to moderators."""
    usage = getattr(command, "usage", None)
    if isinstance(usage, str) and usage.strip():
        return usage.strip()
    signature = getattr(command, "signature", "") or ""
    return signature.strip() if isinstance(signature, str) else ""


def overview_commands(parent: commands.Group) -> typing.Iterator[typing.Any]:
    """Follow each visible path up to its next branch."""
    for child in _visible_children(parent):
        command = child
        while len(children := _visible_children(command)) == 1:
            if public_usage(command):
                yield command
            command = children[0]
        yield command


def _leaf_commands(parent: commands.Group) -> typing.Iterator[typing.Any]:
    for child in _visible_children(parent):
        if _visible_children(child):
            yield from _leaf_commands(child)
        else:
            yield child


def overview_embeds(
    title: str,
    description: str,
    fields: list[tuple[str, str]],
) -> list[discord.Embed]:
    max_fields = 25
    max_embed_text = 6000
    embeds: list[discord.Embed] = []
    field_index = 0
    while field_index < len(fields) or not embeds:
        embed = discord.Embed(
            title=title,
            description=description if not embeds else None,
        )
        text_length = len(title) + (len(description) if not embeds else 0)
        field_count = 0
        while field_index < len(fields):
            field_name, field_value = fields[field_index]
            field_length = len(field_name) + len(field_value)
            if field_count and (
                field_count >= max_fields
                or text_length + field_length > max_embed_text
            ):
                break
            embed.add_field(
                name=field_name,
                value=field_value,
                inline=False,
            )
            field_index += 1
            field_count += 1
            text_length += field_length
        embeds.append(embed)
    return embeds


async def send_group_overview(
    ctx: commands.Context,
    config_sender: ConfigurationSender | None = None,
    *,
    title: str | None = None,
    extra_fields: typing.Sequence[tuple[str, str]] = (),
    include_descendants: bool = False,
) -> None:
    private = group_overview_is_private(ctx)
    if private and config_sender is not None:
        await config_sender()

    command = ctx.command
    overview_title = title or command.name.replace("_", " ").title()
    description = getattr(command, "short_doc", "") or ""
    children = list(_leaf_commands(command) if include_descendants else overview_commands(command))
    if any(len(_visible_children(child)) > 1 for child in children):
        description = discord_text("shared.command_overview.open_category", description=description)
    fields: list[tuple[str, str]] = []
    if not private and config_sender is not None:
        fields.append(
            (
                discord_text("shared.command_overview.current_configuration"),
                discord_text("shared.command_overview.private_configuration"),
            )
        )

    fields.extend(extra_fields)
    command_lines = []
    for child in children:
        signature = public_usage(child)
        short_doc = getattr(child, "short_doc", "") or ""
        usage = f"{ctx.clean_prefix}{child.qualified_name}"
        read_help = getattr(child, "extras", {}).get("read_help")
        if read_help:
            read_usage = getattr(child, "extras", {}).get("read_usage")
            command_lines.append(
                discord_text(
                    "shared.command_overview.invocation",
                    usage=f"{usage} {read_usage}" if read_usage else usage,
                    description=read_help,
                )
            )
        if isinstance(signature, str) and signature.strip():
            usage = f"{usage} {signature.strip()}"
        command_lines.append(
            discord_text("shared.command_overview.invocation", usage=usage, description=short_doc)
        )

    chunks: list[str] = []
    current: list[str] = []
    for line in command_lines:
        candidate = "\n".join((*current, line))
        if current and len(candidate) > MAX_FIELD_VALUE_LENGTH:
            chunks.append("\n".join(current))
            current = [line]
        else:
            current.append(line)
    if current:
        chunks.append("\n".join(current))

    for index, chunk in enumerate(chunks):
        fields.append(
            (
                discord_text("shared.command_overview.commands")
                if index == 0
                else discord_text("shared.command_overview.commands_continued"),
                chunk,
            )
        )

    for embed in overview_embeds(overview_title, description, fields):
        await send_reply(
            ctx, embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )
