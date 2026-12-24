from __future__ import annotations

import asyncio
import logging
from typing import Any

from redbot.core.data_manager import cog_data_path

from NHCogs.approved_guilds import approved_guilds, gate_listeners
from NHCogs.messages import message as msg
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
            raise CustomCommandsActivationError(msg("custom_commands.lifecycle.name_taken"))
    extension = bot.extensions.get("customcom")
    if extension is not None:
        module_name = getattr(extension, "__name__", None)
        spec_name = getattr(getattr(extension, "__spec__", None), "name", None)
        if OFFICIAL_EXTENSION_MODULE not in {module_name, spec_name}:
            raise CustomCommandsActivationError(
                msg("custom_commands.lifecycle.unofficial_extension")
            )
    for name in ("customcom", "cc"):
        command = bot.get_command(name)
        if command is not None and command.cog is not active:
            raise CustomCommandsActivationError(
                msg("custom_commands.lifecycle.command_taken", name=name)
            )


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
                raise CustomCommandsActivationError(
                    msg("custom_commands.lifecycle.package_still_loaded")
                )
            await self.remove_official_extension()
            active = self.bot.get_cog("CustomCommands")
            if active is not None:
                module = type(active).__module__
                if module == OFFICIAL_COG_MODULE:
                    raise CustomCommandsActivationError(
                        msg("custom_commands.lifecycle.cog_still_loaded")
                    )
                if isinstance(active, CustomCommands):
                    self.verify_public_commands(active)
                    return active
                raise CustomCommandsActivationError(msg("custom_commands.lifecycle.name_taken"))
            runtime = CustomCommands(self.bot, self.support, catalog=self.catalog)
            try:
                gate_listeners(runtime)
                await self.bot.add_cog(runtime)
                self.verify_public_commands(runtime)
            except Exception:
                if self.bot.get_cog("CustomCommands") is runtime:
                    try:
                        await self.bot.remove_cog(runtime.qualified_name)
                    except Exception as cleanup_error:
                        raise CustomCommandsActivationError(
                            msg("custom_commands.lifecycle.rollback_failed")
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
                msg("custom_commands.lifecycle.unofficial_extension")
            )
        await self.bot.unload_extension("customcom")
        if self.bot.extensions.get("customcom") is not None:
            raise CustomCommandsActivationError(msg("custom_commands.lifecycle.unload_failed"))

    def verify_public_commands(self, runtime: CustomCommands) -> None:
        for name in ("customcom", "cc", "commands"):
            command = self.bot.get_command(name)
            if command is None or command.cog is not runtime:
                raise CustomCommandsActivationError(
                    msg("custom_commands.lifecycle.missing_command", name=name)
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
        guilds = approved_guilds(bot)
        if guilds:
            await support.report_operational_error(
                guild_id=guilds[0].id,
                source="CustomCommands",
                action="activate replacement startup",
                error=error,
            )
        raise
