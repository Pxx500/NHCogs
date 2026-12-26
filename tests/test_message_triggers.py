import importlib.util
import sys
import unittest
from dataclasses import replace
from pathlib import Path


def rules():
    path = Path(__file__).resolve().parents[1] / "NHCogs" / "trigger" / "rules.py"
    spec = importlib.util.spec_from_file_location("_message_trigger_rules", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TriggerTests(unittest.TestCase):
    def test_deleted_last_channel_disables_and_invalidates_the_open_editor(self):
        model = rules()
        catalog = model.Catalog()
        draft = model.Rule(
            name="atlas", phrase="mapę złóż", response="Open the atlas", channels=(12,)
        )
        saved = catalog.save(draft)
        self.assertTrue(saved.enabled)
        self.assertEqual(catalog.winner(12, "Where? MAPĘ   ZŁÓŻ!"), saved)
        self.assertEqual(catalog.forget_channel(12), [saved])
        restored = model.Catalog.from_data(catalog.data())
        self.assertIsNone(restored.winner(13, "mapę złóż"))
        self.assertEqual(restored.resolve("id:1").channels, (12,))
        with self.assertRaises(ValueError):
            restored.save(saved)
        self.assertEqual(restored.forget_channel(12), [])

    def test_orphaned_rule_keeps_its_scope_across_edits_and_reload(self):
        model = rules()
        catalog = model.Catalog()
        global_rule = catalog.save(model.Rule(name="guide", phrase="map", response="Guide"))
        for channel, enabled in ((7, True), (8, False)):
            catalog.save(model.Rule(
                name=f"local{channel}", phrase="MAP", response="Local",
                channels=(channel,), enabled=enabled,
            ))
            catalog.forget_channel(channel)

        restored = model.Catalog.from_data(catalog.data())
        updated = restored.save(replace(global_rule, response="New guide"))
        for channel in (7, 8):
            local = restored.resolve(f"local{channel}")
            self.assertFalse(local.enabled)
            self.assertEqual(local.channels, (channel,))
            restored.forget_channel(channel)
            changed = restored.save(replace(local, response="New local"))
            with self.assertRaisesRegex(ValueError, "already exists"):
                restored.save(replace(changed, channels=(), enabled=True))
        self.assertEqual(restored.winner(9, "map"), updated)
        selected = restored.save(replace(restored.resolve("local8"), channels=(9,), enabled=True))
        self.assertEqual(restored.winner(9, "map"), selected)
        self.assertEqual(restored.winner(10, "map"), updated)

    def test_local_rule_beats_longer_global_only_inside_shared_filter(self):
        model = rules()
        catalog = model.Catalog()
        global_rule = catalog.save(model.Rule(name="guide", phrase="ore map", response="Guide"))
        local = catalog.save(model.Rule(name="42", phrase="map", response="Local", channels=(7, 9)))
        self.assertEqual(catalog.resolve("42"), local)
        self.assertEqual(catalog.winner(8, "ORE  MAP!"), global_rule)
        self.assertEqual(catalog.winner(7, "ORE  MAP!"), local)
        self.assertIsNone(catalog.winner(7, "map_2"))
        catalog.change_filter("blacklist", 7, add=True)
        self.assertIsNone(catalog.winner(7, "map"))
        with self.assertRaises(ValueError):
            catalog.change_filter("whitelist", 11, add=True)
        self.assertEqual(catalog.forget_channel(7), [])
        self.assertEqual(catalog.winner(9, "map"), replace(local, channels=(9,), revision=2))
        self.assertFalse(catalog.blacklist)

    def test_duplicate_scope_and_stale_edits_cannot_replace_the_current_rule(self):
        model = rules()
        catalog = model.Catalog()
        rule = catalog.save(model.Rule(name="help", phrase="map", response="Map", channels=(3, 1)))
        edited = catalog.save(replace(rule, name="atlas"))
        with self.assertRaises(ValueError):
            catalog.save(replace(rule, response="stale"))
        with self.assertRaises(ValueError):
            catalog.save(
                model.Rule(name="other", phrase=" MAP ", response="Other", channels=(1, 3))
            )
        with self.assertRaises(ValueError):
            catalog.delete(rule)
        self.assertEqual(catalog.resolve("atlas"), edited)
        self.assertIsNone(catalog.resolve("help"))
        catalog.delete(edited)
        with self.assertRaises(ValueError):
            catalog.save(edited)

    def test_both_cooldowns_belong_to_the_server_and_are_saved_together(self):
        model = rules()
        catalog = model.Catalog()
        self.assertEqual((catalog.any_reply, catalog.same_trigger), (0, 0))
        catalog.set_cooldowns(10, 86400)
        restored = model.Catalog.from_data(catalog.copy().data())
        for invalid in ((86401, 0), (0, -1), (0, 0.5)):
            with self.assertRaises(ValueError):
                restored.set_cooldowns(*invalid)
        self.assertEqual((restored.any_reply, restored.same_trigger), (10, 86400))

    def test_deleting_last_server_whitelisted_channel_keeps_other_channels_blocked(self):
        model = rules()
        catalog = model.Catalog()
        saved = catalog.save(model.Rule(name="map", phrase="map", response="Guide"))
        catalog.change_filter("whitelist", 10, add=True)
        self.assertEqual(catalog.forget_channel(10), [])
        self.assertIsNone(catalog.winner(12, "map"))
        catalog.change_filter("whitelist", 10, add=False)
        self.assertEqual(catalog.winner(12, "map"), saved)
