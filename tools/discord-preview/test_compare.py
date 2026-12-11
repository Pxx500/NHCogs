import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


class SnapshotComparisonTests(unittest.TestCase):
    def compare_files(self, previous, proposed):
        with TemporaryDirectory() as directory:
            paths = [Path(directory) / name for name in ("previous.json", "proposed.json")]
            for path, events in zip(paths, (previous, proposed), strict=True):
                path.write_text(json.dumps({"events": events}), encoding="utf-8")
            return subprocess.run(
                [sys.executable, Path(__file__).with_name("compare.py"), *paths],
                capture_output=True, text=True, check=False,
            )

    def test_equal_snapshots(self):
        events = {"ignored": [], "join": {"content": "Mira joined"}}
        self.assertEqual(self.compare_files(events, events).returncode, 0)

    def test_detects_layout_and_scenario_changes(self):
        def message(inline):
            return {"embeds": [{"fields": [{"name": "Member", "value": "Mira", "inline": inline}]}]}

        result = self.compare_files(
            {"join": message(True), "removed": []},
            {"join": message(False), "added": []},
        )
        self.assertEqual(result.returncode, 1)
        for marker in ("inline", "added", "removed", "3 changed"):
            self.assertIn(marker, result.stdout)
