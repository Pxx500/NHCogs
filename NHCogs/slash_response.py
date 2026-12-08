"""Attribution for public slash responses."""

from __future__ import annotations

import discord

from NHCogs.messages import message as discord_text


def slash_response_header(command: str, user: discord.abc.User, argument: str = "") -> str:
    username = discord.utils.escape_markdown(user.name)
    header = discord_text(
        "shared.slash_response.attribution",
        username=username,
        user_id=user.id,
        command=command.removeprefix("/"),
    )
    if argument:
        label = discord.utils.escape_markdown(argument, ignore_links=False).replace("://", ":\u200b//")
        header += " " + discord.utils.escape_mentions(label)
    return header
