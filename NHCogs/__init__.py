import asyncio
import logging
from importlib import import_module

from redbot.core.bot import Red
from redbot.core.utils import get_end_user_data_statement

from . import approved_guilds, discord_admission, loop_lag

__red_end_user_data_statement__ = get_end_user_data_statement(file=__file__)
log = logging.getLogger("red.NHCogs")


async def _report_suite_failure(bot, name: str, action: str, error: BaseException) -> None:
    # An observer failure must not generate the outbound traffic it monitors
    if name == "DiscordTraffic":
        return
    support = bot.get_cog("OperationalSupport")
    if support is not None:
        await support.report_global_error(source=name, action=action, error=error)


class _LifecycleTracker:
    def __init__(self, cog) -> None:
        self.cog = cog
        self.load_started = False
        self.unload_started = False
        self._original_load = cog.cog_load
        self._original_unload = cog.cog_unload

    async def load(self) -> None:
        self.load_started = True
        await self._original_load()

    async def unload(self) -> None:
        self.unload_started = True
        await self._original_unload()

    def install(self) -> None:
        self.cog.cog_load = self.load
        self.cog.cog_unload = self.unload

    def restore(self) -> None:
        self.cog.cog_load = self._original_load
        self.cog.cog_unload = self._original_unload


async def _cleanup_failed_subcog(
    bot: Red,
    cog,
    name: str,
    lifecycle: _LifecycleTracker,
) -> None:
    try:
        if bot.get_cog(cog.qualified_name) is cog:
            await bot.remove_cog(cog.qualified_name)
        elif lifecycle.load_started and not lifecycle.unload_started:
            await lifecycle.unload()
    except Exception as error:
        log.exception("NHCogs subcog %s cleanup failed", name)
        await _report_suite_failure(bot, name, "clean up failed startup", error)


async def _add_subcog(bot: Red, cog, name: str) -> bool:
    approved_guilds.gate_listeners(cog)
    lifecycle = _LifecycleTracker(cog)
    lifecycle.install()
    try:
        await bot.add_cog(cog)
    except asyncio.CancelledError:
        await _cleanup_failed_subcog(bot, cog, name, lifecycle)
        raise
    except Exception as error:
        log.exception("NHCogs subcog %s failed during startup", name)
        await _report_suite_failure(bot, name, "start cog", error)
        await _cleanup_failed_subcog(bot, cog, name, lifecycle)
        return False
    finally:
        lifecycle.restore()
    return True


async def _load_subcog(bot: Red, module_name: str, class_name: str, *dependencies):
    try:
        module = import_module(module_name, __name__)
        cog = getattr(module, class_name)(bot, *dependencies)
    except Exception as error:
        log.exception("NHCogs subcog %s failed during startup", class_name)
        await _report_suite_failure(bot, class_name, "construct cog", error)
        return None
    if not await _add_subcog(bot, cog, class_name):
        return None
    return cog


async def _load_custom_commands(bot: Red, support):
    if support is None:
        log.error("NHCogs subcog CustomCommands skipped because operational support is unavailable")
        return None
    custom_commands = None
    try:
        module = import_module(".custom_commands", __name__)
        module.assert_safe_to_replace(bot)
        custom_commands = await module.build_custom_commands_component(bot, support)
    except Exception as error:
        log.exception("NHCogs subcog CustomCommands failed during startup")
        await _report_suite_failure(bot, "CustomCommands", "construct cog", error)
        return None
    if bot.get_cog(custom_commands.qualified_name) is custom_commands:
        return custom_commands
    if not await _add_subcog(bot, custom_commands, "CustomCommands"):
        return None
    return custom_commands


async def _load_nhmoderation(bot: Red, support):
    try:
        module = import_module(".nhmoderation", __name__)
        runtime = module.NHModeration(bot, support)
    except Exception as error:
        log.exception("NHCogs subcog NHModeration failed during startup")
        await _report_suite_failure(bot, "NHModeration", "construct cog", error)
        return None

    # Honeypot needs sanctions at startup, but cleanup needs Honeypot's message registry.
    runtime.disable_cleanup_commands()
    return runtime if await _add_subcog(bot, runtime, "NHModeration") else None


async def _register_cleanup(bot: Red, runtime) -> None:
    cleanup = import_module(".cleanup", __name__)
    try:
        await cleanup.register_cleanup_owner(bot, runtime)
    except cleanup.CleanupRollbackError as error:
        log.exception("NHCogs could not restore official Cleanup after replacement failed")
        await _report_suite_failure(bot, "Cleanup", "restore official Cleanup", error)
    except Exception as error:
        log.warning("NHCogs cannot register Cleanup commands: %s", error)
        await _report_suite_failure(bot, "Cleanup", "replace official Cleanup", error)


async def _cleanup_cancelled_setup(bot: Red, loaded: list) -> None:
    for cog in reversed(loaded):
        if bot.get_cog(cog.qualified_name) is not cog:
            continue
        try:
            await bot.remove_cog(cog.qualified_name)
        except Exception:
            log.exception("NHCogs subcog %s cancellation cleanup failed", cog.qualified_name)


def _stop_shared_services(bot: Red) -> None:
    bot.remove_check(approved_guilds.command_allowed)
    discord_admission.close_for_bot(bot)


async def setup(bot: Red) -> None:
    discord_admission.start_for_bot(bot)
    bot.add_check(approved_guilds.command_allowed)
    loaded = []
    try:
        support = await _load_subcog(bot, ".operational_support", "OperationalSupport")
        if support is None:
            _stop_shared_services(bot)
            return
        loaded.append(support)
        if consoledump := await _load_subcog(bot, ".consoledump", "ConsoleDump", support):
            loaded.append(consoledump)
        if traffic := await _load_subcog(bot, ".traffic.cog", "DiscordTraffic"):
            loaded.append(traffic)
        if nhmisc := await _load_subcog(bot, ".nhmisc", "NHMisc", support):
            loaded.append(nhmisc)
        if nhmoderation := await _load_nhmoderation(bot, support):
            loaded.append(nhmoderation)
        honeypot = await _load_subcog(bot, ".honeypot", "Honeypot", support)
        if honeypot is not None:
            loaded.append(honeypot)
            if nhmoderation is not None:
                await _register_cleanup(bot, nhmoderation)
        if githubtickets := await _load_subcog(bot, ".githubtickets", "GitHubTickets", support):
            loaded.append(githubtickets)
        if triggers := await _load_subcog(bot, ".trigger", "MessageTriggers", support):
            loaded.append(triggers)
        if custom_commands := await _load_custom_commands(bot, support):
            loaded.append(custom_commands)
        await loop_lag.note_suite_loaded(bot)
    except asyncio.CancelledError:
        await _cleanup_cancelled_setup(bot, loaded)
        _stop_shared_services(bot)
        raise


async def teardown(bot: Red) -> None:
    _stop_shared_services(bot)
    cog = bot.get_cog("CustomCommands")
    if cog is not None and type(cog).__module__.startswith("NHCogs.custom_commands"):
        await bot.remove_cog("CustomCommands")
