from __future__ import annotations

from collections.abc import Awaitable, Callable
from importlib.machinery import ModuleSpec
from typing import Any

from NHCogs.messages import message as msg

OFFICIAL_EXTENSION_MODULE = "redbot.cogs.cleanup"
OFFICIAL_COG_MODULE = "redbot.cogs.cleanup.cleanup"


class CleanupReplacementError(RuntimeError):
    pass


class CleanupRollbackError(CleanupReplacementError):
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

    packages = await bot._config.packages()
    extension = bot.extensions.get("cleanup")
    spec = None
    if extension is not None:
        spec = getattr(extension, "__spec__", None)
        if spec is None:
            spec = await bot._cog_mgr.find_cog("cleanup")
        if not isinstance(spec, ModuleSpec) or spec.name != OFFICIAL_EXTENSION_MODULE:
            raise CleanupReplacementError(msg("cleanup.lifecycle.missing_spec"))

    try:
        if "cleanup" in packages:
            await bot.remove_loaded_package("cleanup")
            if "cleanup" in await bot._config.packages():
                raise CleanupReplacementError(msg("cleanup.lifecycle.package_still_loaded"))
        if spec is not None:
            await bot.unload_extension("cleanup")
            if bot.extensions.get("cleanup") is not None:
                raise CleanupReplacementError(msg("cleanup.lifecycle.unload_failed"))
        if await add_cog():
            _verify_command(bot, runtime)
            if "NHCogs" not in packages:
                await bot.add_loaded_package("NHCogs")
            return True
    except BaseException:
        await _rollback(bot, runtime, packages, spec)
        raise
    await _rollback(bot, runtime, packages, spec)
    return False


async def _rollback(bot, runtime, packages, spec) -> None:
    failure = None
    try:
        if bot.get_cog(runtime.qualified_name) is runtime:
            await bot.remove_cog(runtime.qualified_name)
        if spec is not None and bot.extensions.get("cleanup") is None:
            await bot.load_extension(spec)
    except Exception as error:
        failure = error
    try:
        current = await bot._config.packages()
        if "cleanup" in packages and "cleanup" not in current:
            await bot.add_loaded_package("cleanup")
        if "NHCogs" not in packages and "NHCogs" in current:
            await bot.remove_loaded_package("NHCogs")
    except Exception as error:
        failure = failure or error
    if failure is not None:
        raise CleanupRollbackError(msg("cleanup.lifecycle.rollback_failed")) from failure


def _verify_command(bot, runtime) -> None:
    command = bot.get_command("cleanup")
    if command is None or command.cog is not runtime:
        raise CleanupReplacementError(msg("cleanup.lifecycle.missing_command"))
