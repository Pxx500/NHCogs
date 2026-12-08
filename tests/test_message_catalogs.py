"""Check the lookup keys and named placeholders used by the installed extension."""

import ast
import json
import unittest
from pathlib import Path
from string import Formatter
from unittest.mock import patch

from NHCogs import messages

PACKAGE = Path(__file__).resolve().parents[1] / "NHCogs"


def unique_entries(pairs):
    entries = {}
    for key, value in pairs:
        if key in entries:
            raise ValueError(f"Duplicate language entry: {key}")
        entries[key] = value
    return entries


class MessageCatalogTests(unittest.TestCase):
    def test_literal_lookups_match_the_language_files(self):
        templates = {}
        for path in (PACKAGE / "locales" / "en-US").glob("*.json"):
            catalog = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_entries)
            for key, value in catalog.items():
                self.assertIsInstance(value, str, f"{path.name}: {key}")
                templates[f"{path.stem}.{key}"] = value

        for path in PACKAGE.rglob("*.py"):
            tree = ast.parse(path.read_bytes())
            aliases = {
                alias.asname or alias.name
                for statement in ast.walk(tree)
                if isinstance(statement, ast.ImportFrom)
                and statement.module in {"messages", "NHCogs.messages"}
                for alias in statement.names
                if alias.name in {"message", "message_doc"}
            }
            for call in ast.walk(tree):
                if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name):
                    continue
                if call.func.id not in aliases or not call.args or not isinstance(call.args[0], ast.Constant):
                    continue
                key = call.args[0].value
                location = f"{path.relative_to(PACKAGE)}:{call.lineno} ({key})"
                self.assertIn(key, templates, location)
                if call.keywords:
                    fields = {
                        field.partition(".")[0].partition("[")[0]
                        for _, field, _, _ in Formatter().parse(templates[key])
                        if field is not None
                    }
                    self.assertEqual(fields, {kw.arg for kw in call.keywords}, location)

    def test_translated_order_keeps_mentions_and_user_text_literal(self):
        template = "{count:,} for <@{user_id}>: **{label}**"
        with patch.object(messages, "_catalog", return_value={"summary": template}):
            self.assertEqual(
                messages.message("example.summary", label="{count}", user_id=42, count=1200),
                "1,200 for <@42>: **{count}**",
            )
