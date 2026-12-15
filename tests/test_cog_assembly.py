"""Honeypot help and command registration."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from tests.harness import _isolated_honeypot_modules


class HoneypotMetadataTests(unittest.TestCase):
    def test_runtime_help_identifies_current_cog_and_repository(self):
        with TemporaryDirectory() as directory:
            with _isolated_honeypot_modules(Path(directory)) as honeypot:
                cog = object.__new__(honeypot.Honeypot)
                default_help = cog.format_help_for_context(SimpleNamespace())

        self.assertIn(f"Cog version: {honeypot.Honeypot.__version__}", default_help)
        self.assertIn("https://github.com/Pxx500/NHCogs", default_help)


class CogAssemblyContractTests(unittest.TestCase):

    def test_channel_categories_and_gif_controls_are_registered(self):
        with TemporaryDirectory() as directory, _isolated_honeypot_modules(Path(directory)) as hp:
            commands = {command.qualified_name for command in hp.Honeypot.__cog_commands__}
            categories = hp.channel_routing.CHANNEL_CATEGORIES

        self.assertIn("honeypot gifdetector debug toggle", commands)
        self.assertIn("honeypot channels", commands)
        for name in ("review", "manual-evidence", "joinwatch", "bait-role", "gif-debug"):
            self.assertIn(f"honeypot channels {name}", commands)
        for category in categories:
            with self.subTest(category=category.key):
                self.assertIn(f"honeypot channels {category.central_command}", commands)
                if category.module_command:
                    self.assertIn(f"honeypot {category.module_command}", commands)
