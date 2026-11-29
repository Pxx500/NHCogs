"""Attribution shared by public slash responses and gallery moderation."""

from __future__ import annotations

import discord

_USER_PREFIX = "-# [@"


def _command_prefix(user_id: int) -> str:
    return f"](<https://discord.com/users/{user_id}>) used /"


def slash_response_header(command: str, user: discord.abc.User, argument: str = "") -> str:
    """Sign a public response with the slash command and an optional public argument."""
    username = discord.utils.escape_markdown(user.name)
    header = f"{_USER_PREFIX}{username}{_command_prefix(user.id)}{command.removeprefix('/')}"
    if argument:
        header += " " + discord.utils.escape_mentions(discord.utils.escape_markdown(argument, ignore_links=False))
    return header


def signed_slash_body(content: str, user_id: int) -> str | None:
    """Return the body when the header identifies the interaction's user."""
    header, newline, body = content.partition("\n")
    if newline and header.startswith(_USER_PREFIX):
        username, separator, command = header[len(_USER_PREFIX):].partition(_command_prefix(user_id))
        if username and separator and command and not command[0].isspace():
            return body
    return None
