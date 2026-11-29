"""Attribution for public slash responses."""

from __future__ import annotations

import discord


def slash_response_header(command: str, user: discord.abc.User) -> str:
    username = discord.utils.escape_markdown(user.name)
    return f"-# {username} ({user.id}) used /{command.removeprefix('/')}"
