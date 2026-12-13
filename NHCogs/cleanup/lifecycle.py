from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from NHCogs.messages import message as msg

OFFICIAL_EXTENSION_MODULE = "redbot.cogs.cleanup"
OFFICIAL_COG_MODULE = "redbot.cogs.cleanup.cleanup"


class CleanupReplacementError(RuntimeError):
    pass


def assert_safe_to_replace(bot: Any, runtime: Any) -> None:
    active = bot.get_cog("Cleanup")
    if active is not None and type(active).__module__ != OFFICIAL_COG_MODULE:
        raise CleanupReplacementError(msg("cleanup.lifecycle.name_taken"))
    extension = bot.extensions.get("cleanup")
    if extension is not None:
        module_name = getattr(extension, "__name__", None)
        spec_name = getattr(getattr(extension, "__spec__", None), "name", None)
        if OFFICIAL_EXTENSION_MODULE not in {module_name, spec_name}:
            raise CleanupReplacementError(msg("cleanup.lifecycle.unofficial_extension"))
    command = bot.get_command("cleanup")
    if command is not None and command.cog is not runtime and (
        active is None or command.cog is not active
    ):
        raise CleanupReplacementError(msg("cleanup.lifecycle.command_taken"))


async def register_cleanup_owner(
    bot: Any, runtime: Any, add_cog: Callable[[], Awaitable[bool]]
) -> bool:
    """Replace Red Cleanup only if its commands can be registered on NHModeration."""
    assert_safe_to_replace(bot, runtime)
    if bot.get_cog(runtime.qualified_name) is runtime:
        _verify_command(bot, runtime)
        return True

    package_was_loaded = "cleanup" in await bot._config.packages()
    extension_was_loaded = bot.extensions.get("cleanup") is not None
    try:
        await bot.add_loaded_package("NHCogs")
        await bot.remove_loaded_package("cleanup")
        if "cleanup" in await bot._config.packages():
            raise CleanupReplacementError(msg("cleanup.lifecycle.package_still_loaded"))
        if extension_was_loaded:
            await bot.unload_extension("cleanup")
            if bot.extensions.get("cleanup") is not None:
                raise CleanupReplacementError(msg("cleanup.lifecycle.unload_failed"))
        if await add_cog():
            _verify_command(bot, runtime)
            return True
    except BaseException:
        await _rollback(bot, runtime, package_was_loaded, extension_was_loaded)
        raise
    await _rollback(bot, runtime, package_was_loaded, extension_was_loaded)
    return False


async def _rollback(bot, runtime, package_was_loaded, extension_was_loaded) -> None:
    try:
        if bot.get_cog(runtime.qualified_name) is runtime:
            await bot.remove_cog(runtime.qualified_name)
        if extension_was_loaded and bot.extensions.get("cleanup") is None:
            await bot.load_extension("cleanup")
        if package_was_loaded and "cleanup" not in await bot._config.packages():
            await bot.add_loaded_package("cleanup")
    except Exception as error:
        raise CleanupReplacementError(msg("cleanup.lifecycle.rollback_failed")) from error


def _verify_command(bot, runtime) -> None:
    command = bot.get_command("cleanup")
    if command is None or command.cog is not runtime:
        raise CleanupReplacementError(msg("cleanup.lifecycle.missing_command"))
