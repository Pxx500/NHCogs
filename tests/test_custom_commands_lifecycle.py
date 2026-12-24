import importlib.util
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.storage_loader import load_shared_storage

PACKAGE_PATH = Path(__file__).parents[1] / "NHCogs" / "custom_commands"


def load_lifecycle_module():
    package_name = "custom_commands_lifecycle_subject"
    package = types.ModuleType(package_name)
    package.__path__ = [str(PACKAGE_PATH)]
    sys.modules[package_name] = package

    catalog = types.ModuleType(f"{package_name}.catalog")
    catalog.CustomCommandCatalog = object

    cog = types.ModuleType(f"{package_name}.cog")

    class CustomCommands:
        qualified_name = "CustomCommands"
        __cog_listeners__ = ()

        def __init__(self, bot, support, *, catalog):
            self.bot = bot
            self.support = support
            self.catalog = catalog

    cog.CustomCommands = CustomCommands
    sys.modules[catalog.__name__] = catalog
    sys.modules[cog.__name__] = cog

    redbot = types.ModuleType("redbot")
    redbot_core = types.ModuleType("redbot.core")
    data_manager = types.ModuleType("redbot.core.data_manager")
    data_manager.cog_data_path = lambda raw_name=None: Path("custom-commands-data")
    redbot_core.data_manager = data_manager
    redbot.core = redbot_core
    temporary = {
        "redbot": redbot,
        "redbot.core": redbot_core,
        "redbot.core.data_manager": data_manager,
    }
    previous = {name: sys.modules.get(name) for name in temporary}
    sys.modules.update(temporary)
    load_shared_storage()
    try:
        lifecycle_name = f"{package_name}.lifecycle"
        lifecycle_spec = importlib.util.spec_from_file_location(
            lifecycle_name,
            PACKAGE_PATH / "lifecycle.py",
        )
        assert lifecycle_spec is not None
        assert lifecycle_spec.loader is not None
        lifecycle = importlib.util.module_from_spec(lifecycle_spec)
        sys.modules[lifecycle_name] = lifecycle
        lifecycle_spec.loader.exec_module(lifecycle)
    finally:
        for name, old_module in previous.items():
            if old_module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old_module
    return cog, lifecycle


cog, lifecycle = load_lifecycle_module()


class _PackageConfig:
    def __init__(self, packages):
        self._packages = packages

    async def packages(self):
        return list(self._packages)


class _Bot:
    def __init__(self):
        official = types.ModuleType("redbot.cogs.customcom")
        self.extensions = {"customcom": official}
        official_cog_type = type("OfficialCustomCommands", (), {})
        official_cog_type.__module__ = "redbot.cogs.customcom.customcom"
        official_cog = official_cog_type()
        self.cogs = {"CustomCommands": official_cog}
        self.packages = ["NHCogs", "customcom"]
        self._config = _PackageConfig(self.packages)
        self.events = []
        self.commands = {
            "customcom": SimpleNamespace(cog=official_cog),
            "cc": SimpleNamespace(cog=official_cog),
        }
        self._cog_mgr = SimpleNamespace(
            find_cog=mock.AsyncMock(
                return_value=SimpleNamespace(name="redbot.cogs.customcom")
            )
        )

    async def unload_extension(self, name):
        self.events.append(("unload", name))
        self.extensions.pop(name, None)
        self.cogs.pop("CustomCommands", None)
        self.commands.clear()

    async def remove_loaded_package(self, name):
        self.events.append(("remove package", name))
        while name in self.packages:
            self.packages.remove(name)

    async def add_cog(self, runtime):
        self.events.append(("add cog", runtime.qualified_name))
        self.cogs[runtime.qualified_name] = runtime
        self.commands = {
            "customcom": SimpleNamespace(cog=runtime),
            "cc": SimpleNamespace(cog=runtime),
            "commands": SimpleNamespace(cog=runtime),
        }

    async def remove_cog(self, name):
        self.cogs.pop(name, None)

    async def load_extension(self, spec):
        self.events.append(("load", spec))

    async def add_loaded_package(self, name):
        self.events.append(("add package", name))
        if name not in self.packages:
            self.packages.append(name)

    def get_cog(self, name):
        return self.cogs.get(name)

    def get_command(self, name):
        return self.commands.get(name)


class ReplacementActivatorTests(unittest.IsolatedAsyncioTestCase):
    async def test_activation_repairs_missing_nhcogs_package_and_replaces_official(self):
        bot = _Bot()
        bot.packages.remove("NHCogs")
        activator = lifecycle.ReplacementActivator(bot, object(), object())

        runtime = await activator.activate()

        self.assertIsInstance(runtime, cog.CustomCommands)
        self.assertIn("NHCogs", bot.packages)
        self.assertNotIn("customcom", bot.packages)
        self.assertIs(bot.get_cog("CustomCommands"), runtime)
        self.assertIs(bot.get_command("customcom").cog, runtime)
        self.assertIs(bot.get_command("cc").cog, runtime)
        self.assertEqual(
            bot.events,
            [
                ("add package", "NHCogs"),
                ("remove package", "customcom"),
                ("unload", "customcom"),
                ("add cog", "CustomCommands"),
            ],
        )

    async def test_activation_is_idempotent_after_replacement_owns_commands(self):
        bot = _Bot()
        activator = lifecycle.ReplacementActivator(bot, object(), object())

        first = await activator.activate()
        second = await activator.activate()

        self.assertIs(second, first)
        self.assertIs(bot.get_command("customcom").cog, first)
        self.assertIs(bot.get_command("cc").cog, first)
        self.assertIs(bot.get_command("commands").cog, first)

    async def test_activation_refuses_to_remove_an_unknown_custom_commands_owner(self):
        bot = _Bot()
        bot.extensions.clear()
        unknown = object()
        bot.cogs["CustomCommands"] = unknown
        activator = lifecycle.ReplacementActivator(bot, object(), object())

        with self.assertRaisesRegex(
            lifecycle.CustomCommandsActivationError,
            "Another cog owns the CustomCommands name",
        ):
            await activator.activate()

        self.assertIs(bot.get_cog("CustomCommands"), unknown)
        self.assertEqual(bot.packages, ["NHCogs", "customcom"])
        self.assertEqual(bot.events, [])

    async def test_activation_refuses_unknown_command_owner(self):
        bot = _Bot()
        bot.extensions.clear()
        bot.cogs.clear()
        unknown = object()
        bot.commands["customcom"] = SimpleNamespace(cog=unknown)
        activator = lifecycle.ReplacementActivator(bot, object(), object())

        with self.assertRaisesRegex(
            lifecycle.CustomCommandsActivationError,
            "Another cog owns the customcom command",
        ):
            await activator.activate()

        self.assertIs(bot.get_command("customcom").cog, unknown)
        self.assertEqual(bot.packages, ["NHCogs", "customcom"])
        self.assertEqual(bot.events, [])

    async def test_activation_refuses_unknown_extension(self):
        bot = _Bot()
        unknown = types.ModuleType("third_party.customcom")
        bot.extensions["customcom"] = unknown
        activator = lifecycle.ReplacementActivator(bot, object(), object())

        with self.assertRaisesRegex(
            lifecycle.CustomCommandsActivationError,
            "not Red's official package",
        ):
            await activator.activate()

        self.assertIs(bot.extensions["customcom"], unknown)
        self.assertEqual(bot.packages, ["NHCogs", "customcom"])
        self.assertEqual(bot.events, [])

    async def test_failed_command_registration_removes_partial_replacement(self):
        bot = _Bot()

        async def add_without_commands(runtime):
            bot.events.append(("add cog", runtime.qualified_name))
            bot.cogs[runtime.qualified_name] = runtime

        bot.add_cog = add_without_commands
        activator = lifecycle.ReplacementActivator(bot, object(), object())

        with self.assertRaisesRegex(
            lifecycle.CustomCommandsActivationError,
            "Replacement does not own the customcom command",
        ):
            await activator.activate()

        self.assertIsNone(bot.get_cog("CustomCommands"))


if __name__ == "__main__":
    unittest.main()
