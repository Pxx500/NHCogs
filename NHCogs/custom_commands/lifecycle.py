from __future__ import annotations

import asyncio
import logging
from typing import Any

from redbot.core.data_manager import cog_data_path

from NHCogs.storage import close_sqlite_async

from .catalog import CustomCommandCatalog
from .cog import CustomCommands

log = logging.getLogger("red.NHCogs.CustomCommands.Lifecycle")
OFFICIAL_EXTENSION_MODULE = "redbot.cogs.customcom"
OFFICIAL_COG_MODULE = "redbot.cogs.customcom.customcom"


class CustomCommandsActivationError(RuntimeError):
    """Raised when Custom Commands cannot safely take ownership of its commands."""


def assert_safe_to_replace(bot: Any) -> None:
    """Reject every unknown owner before the suite performs startup effects."""
    active = bot.get_cog("CustomCommands")
    if active is not None:
        module = type(active).__module__
        if module != OFFICIAL_COG_MODULE and not isinstance(active, CustomCommands):
            raise CustomCommandsActivationError("Another cog owns the CustomCommands name")
    extension = bot.extensions.get("customcom")
    if extension is not None:
        module_name = getattr(extension, "__name__", None)
        spec_name = getattr(getattr(extension, "__spec__", None), "name", None)
        if OFFICIAL_EXTENSION_MODULE not in {module_name, spec_name}:
            raise CustomCommandsActivationError(
                "The active customcom extension is not Red's official package"
            )
    for name in ("customcom", "cc"):
        command = bot.get_command(name)
        if command is not None and command.cog is not active:
            raise CustomCommandsActivationError(f"Another cog owns the {name} command")


class ReplacementActivator:
    """Make the managed Custom Commands cog the permanent runtime owner."""

    def __init__(self, bot: Any, support: Any, catalog: CustomCommandCatalog):
        self.bot = bot
        self.support = support
        self.catalog = catalog
        self._activation_lock = asyncio.Lock()

    async def activate(self) -> CustomCommands:
        async with self._activation_lock:
            assert_safe_to_replace(self.bot)
            await self.bot.add_loaded_package("NHCogs")
            await self.bot.remove_loaded_package("customcom")
            packages = await self.bot._config.packages()
            if "customcom" in packages:
                raise CustomCommandsActivationError("customcom remains in Red's package list")
            await self.remove_official_extension()
            active = self.bot.get_cog("CustomCommands")
            if active is not None:
                module = type(active).__module__
                if module == OFFICIAL_COG_MODULE:
                    raise CustomCommandsActivationError("Official CustomCommands cog is still active")
                if isinstance(active, CustomCommands):
                    self.verify_public_commands(active)
                    return active
                raise CustomCommandsActivationError("Another cog owns the CustomCommands name")
            runtime = CustomCommands(self.bot, self.support, catalog=self.catalog)
            try:
                await self.bot.add_cog(runtime)
                self.verify_public_commands(runtime)
            except Exception:
                if self.bot.get_cog("CustomCommands") is runtime:
                    try:
                        await self.bot.remove_cog(runtime.qualified_name)
                    except Exception as cleanup_error:
                        raise CustomCommandsActivationError(
                            "Partial Custom Commands replacement could not be removed"
                        ) from cleanup_error
                raise
            return runtime

    async def remove_official_extension(self) -> None:
        extension = self.bot.extensions.get("customcom")
        if extension is None:
            return
        module_name = getattr(extension, "__name__", None)
        spec_name = getattr(getattr(extension, "__spec__", None), "name", None)
        if OFFICIAL_EXTENSION_MODULE not in {module_name, spec_name}:
            raise CustomCommandsActivationError(
                "The active customcom extension is not Red's official package"
            )
        await self.bot.unload_extension("customcom")
        if self.bot.extensions.get("customcom") is not None:
            raise CustomCommandsActivationError("Official customcom extension did not unload")

    def verify_public_commands(self, runtime: CustomCommands) -> None:
        for name in ("customcom", "cc", "commands"):
            command = self.bot.get_command(name)
            if command is None or command.cog is not runtime:
                raise CustomCommandsActivationError(
                    f"Replacement does not own the {name} command"
                )


async def build_custom_commands_component(bot: Any, support: Any) -> CustomCommands:
    catalog: CustomCommandCatalog | None = None
    try:
        database_path = (
            cog_data_path(raw_name="CustomCommands") / "custom_commands.sqlite"
        )
        catalog = CustomCommandCatalog(database_path)
        await catalog.initialize()
        activator = ReplacementActivator(bot, support, catalog)
        return await activator.activate()
    except Exception as error:
        if catalog is not None:
            try:
                await close_sqlite_async(catalog.close)
            except Exception:
                log.exception("Failed to close Custom Commands catalog after startup error")
        log.exception("Custom Commands replacement startup failed")
        guilds = tuple(bot.guilds)
        if guilds:
            await support.report_operational_error(
                guild_id=guilds[0].id,
                source="CustomCommands",
                action="activate replacement startup",
                error=error,
            )
        raise
