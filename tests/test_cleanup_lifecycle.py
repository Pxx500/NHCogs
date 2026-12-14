import importlib.util
import sys
import types
import unittest
from importlib.machinery import ModuleSpec
from pathlib import Path
from types import SimpleNamespace

CLEANUP_PATH = Path(__file__).parents[1] / "NHCogs" / "cleanup"


def load_lifecycle_module():
    package_name = "cleanup_lifecycle_subject"
    package = types.ModuleType(package_name)
    package.__path__ = [str(CLEANUP_PATH)]
    sys.modules[package_name] = package

    name = f"{package_name}.lifecycle"
    spec = importlib.util.spec_from_file_location(name, CLEANUP_PATH / "lifecycle.py")
    assert spec is not None
    assert spec.loader is not None
    lifecycle = importlib.util.module_from_spec(spec)
    sys.modules[name] = lifecycle
    spec.loader.exec_module(lifecycle)
    return lifecycle


lifecycle = load_lifecycle_module()


class ModerationCog:
    qualified_name = "NHModeration"

    def __init__(self, bot):
        self.bot = bot
        bot.cogs[self.qualified_name] = self
        self.cleanup_enabled = False

    def enable_cleanup_commands(self):
        self.bot.events.append(("add command", "cleanup"))
        self.bot.commands["cleanup"] = SimpleNamespace(cog=self)
        self.cleanup_enabled = True

    def disable_cleanup_commands(self):
        self.cleanup_enabled = False


class PackageConfig:
    def __init__(self, packages):
        self.packages_value = packages

    async def packages(self):
        return list(self.packages_value)


class Bot:
    def __init__(self):
        official_extension = types.ModuleType("redbot.cogs.cleanup")
        official_extension.__spec__ = ModuleSpec(official_extension.__name__, None)
        official_type = type("OfficialCleanup", (), {})
        official_type.__module__ = "redbot.cogs.cleanup.cleanup"
        official = official_type()
        self.extensions = {"cleanup": official_extension}
        self.cogs = {"Cleanup": official}
        self.commands = {"cleanup": SimpleNamespace(cog=official)}
        self.packages = ["NHCogs", "cleanup"]
        self._config = PackageConfig(self.packages)
        self.events = []

    async def add_loaded_package(self, name):
        self.events.append(("add package", name))
        if name not in self.packages:
            self.packages.append(name)

    async def remove_loaded_package(self, name):
        self.events.append(("remove package", name))
        while name in self.packages:
            self.packages.remove(name)

    async def unload_extension(self, name):
        self.events.append(("unload", name))
        self.extensions.pop(name, None)
        self.cogs.pop("Cleanup", None)
        self.commands.pop("cleanup", None)

    async def load_extension(self, spec):
        name = spec.name.split(".")[-1]
        self.events.append(("load", name))
        official_extension = types.ModuleType(spec.name)
        official_extension.__spec__ = spec
        official_type = type("OfficialCleanup", (), {})
        official_type.__module__ = "redbot.cogs.cleanup.cleanup"
        official = official_type()
        self.extensions[name] = official_extension
        self.cogs["Cleanup"] = official
        self.commands["cleanup"] = SimpleNamespace(cog=official)

    def remove_command(self, name):
        self.commands.pop(name, None)

    def get_cog(self, name):
        return self.cogs.get(name)

    def get_command(self, name):
        return self.commands.get(name)


class CleanupReplacementTests(unittest.IsolatedAsyncioTestCase):
    async def test_activation_removes_official_package_before_registering_replacement(self):
        bot = Bot()
        runtime = ModerationCog(bot)
        await lifecycle.register_cleanup_owner(bot, runtime)
        self.assertNotIn("cleanup", bot.packages)
        self.assertIs(bot.get_cog("NHModeration"), runtime)
        self.assertIs(bot.get_command("cleanup").cog, runtime)
        self.assertEqual(
            bot.events,
            [
                ("remove package", "cleanup"),
                ("unload", "cleanup"),
                ("add command", "cleanup"),
            ],
        )

    async def test_activation_is_idempotent_for_the_managed_owner(self):
        bot = Bot()
        runtime = ModerationCog(bot)
        await lifecycle.register_cleanup_owner(bot, runtime)
        await lifecycle.register_cleanup_owner(bot, runtime)
        self.assertIs(bot.get_command("cleanup").cog, runtime)

    async def test_unknown_cleanup_owner_is_never_removed(self):
        bot = Bot()
        bot.extensions.clear()
        unknown = object()
        bot.cogs["Cleanup"] = unknown
        bot.commands["cleanup"] = SimpleNamespace(cog=unknown)

        with self.assertRaisesRegex(
            lifecycle.CleanupReplacementError,
            "Another cog owns the Cleanup name",
        ):
            await lifecycle.register_cleanup_owner(bot, ModerationCog(bot))

        self.assertIs(bot.get_cog("Cleanup"), unknown)
        self.assertEqual(bot.events, [])

    async def test_missing_registered_command_restores_official_cleanup(self):
        bot = Bot()

        runtime = ModerationCog(bot)
        runtime.enable_cleanup_commands = lambda: None

        with self.assertRaisesRegex(
            lifecycle.CleanupReplacementError,
            "Replacement does not own the cleanup command",
        ):
            await lifecycle.register_cleanup_owner(bot, runtime)

        self.assertEqual(
            type(bot.get_cog("Cleanup")).__module__,
            "redbot.cogs.cleanup.cleanup",
        )
        self.assertIn("cleanup", bot.packages)

    async def test_registration_failure_restores_official_cleanup_and_autoload(self):
        bot = Bot()

        runtime = ModerationCog(bot)
        register = runtime.enable_cleanup_commands

        def fail_registration():
            register()
            raise RuntimeError("registration failed")

        runtime.enable_cleanup_commands = fail_registration

        with self.assertRaisesRegex(RuntimeError, "registration failed"):
            await lifecycle.register_cleanup_owner(bot, runtime)

        self.assertIs(bot.get_cog("NHModeration"), runtime)
        self.assertFalse(runtime.cleanup_enabled)
        self.assertIn("cleanup", bot.packages)
        self.assertIn("cleanup", bot.extensions)
        self.assertEqual(
            type(bot.get_cog("Cleanup")).__module__,
            "redbot.cogs.cleanup.cleanup",
        )
        self.assertIs(bot.get_command("cleanup").cog, bot.get_cog("Cleanup"))

    async def test_autoload_returns_even_if_restoring_runtime_fails(self):
        bot = Bot()
        bot.packages.remove("NHCogs")

        def fail_registration():
            raise RuntimeError("registration failed")

        async def fail_restore(spec):
            self.assertEqual(spec.name, "redbot.cogs.cleanup")
            raise RuntimeError("runtime restore failed")

        runtime = ModerationCog(bot)
        runtime.enable_cleanup_commands = fail_registration
        bot.load_extension = fail_restore
        with self.assertRaises(lifecycle.CleanupRollbackError):
            await lifecycle.register_cleanup_owner(bot, runtime)
        self.assertIn("cleanup", bot.packages)
        self.assertNotIn("NHCogs", bot.packages)


if __name__ == "__main__":
    unittest.main()
