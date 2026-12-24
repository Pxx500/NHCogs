"""Allow isolated cog modules to import shared helpers without starting Red."""

import sys
from importlib import import_module
from pathlib import Path
from types import ModuleType

if "NHCogs" not in sys.modules:
    suite = ModuleType("NHCogs")
    suite.__path__ = [str(Path(__file__).resolve().parents[1] / "NHCogs")]
    sys.modules["NHCogs"] = suite

# Tests invent server IDs, so every server is approved unless a test restores the real list
_discord = ModuleType("discord")
_discord.Guild = type("Guild", (), {})
_previous_discord = sys.modules.get("discord")
sys.modules["discord"] = _discord
approved_guilds = import_module("NHCogs.approved_guilds")
if _previous_discord is None:
    del sys.modules["discord"]
else:
    sys.modules["discord"] = _previous_discord


class _EveryGuild:
    def __contains__(self, guild_id):
        return True


approved_guilds.APPROVED_GUILD_IDS = _EveryGuild()
