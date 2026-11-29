import importlib.util
import inspect
import sqlite3
import sys
import types
import unittest
from contextlib import closing
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.storage_loader import load_shared_storage

PACKAGE_PATH = Path(__file__).parents[1] / "NHCogs" / "custom_commands"


def load_catalog_modules():
    load_shared_storage()
    package_name = "custom_commands_catalog_subject"
    package = types.ModuleType(package_name)
    package.__path__ = [str(PACKAGE_PATH)]
    sys.modules[package_name] = package
    discord = types.ModuleType("discord")
    commands = types.ModuleType("redbot.core.commands")
    commands.Parameter = inspect.Parameter
    core = types.ModuleType("redbot.core")
    core.commands = commands
    temporary_modules = {
        "discord": discord,
        "redbot": types.ModuleType("redbot"),
        "redbot.core": core,
        "redbot.core.commands": commands,
    }
    previous = {name: sys.modules.get(name) for name in temporary_modules}
    sys.modules.update(temporary_modules)
    try:
        for module_name in ("migration_state", "arguments", "catalog"):
            qualified_name = f"{package_name}.{module_name}"
            spec = importlib.util.spec_from_file_location(
                qualified_name,
                PACKAGE_PATH / f"{module_name}.py",
            )
            assert spec is not None
            assert spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            sys.modules[qualified_name] = module
            spec.loader.exec_module(module)
    finally:
        for name, old_module in previous.items():
            if old_module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old_module
    return (
        sys.modules[f"{package_name}.catalog"],
        sys.modules[f"{package_name}.migration_state"],
    )


catalog, migration_state = load_catalog_modules()


class CustomCommandCatalogTests(unittest.IsolatedAsyncioTestCase):
    def test_link_previews_identify_the_destination(self):
        for url, expected in (
            ("<https://cdn.discordapp.com/attachments/123/456/boiler%20setup.gif?ex=123>", "boiler setup.gif"),
            ("https://wiki.gtnewhorizons.com/wiki/Applied_Energistics_2", "Applied Energistics 2"),
            ("https://github.com/GTNewHorizons/Example/pull/12", "github.com/GTNewHorizons/Example/pull/12"),
            ("https://example.org/", "example.org"),
        ):
            with self.subTest(url=url):
                self.assertEqual(catalog.command_preview(url), expected)

    async def test_catalog_search_orders_names_before_visible_response_matches(self):
        with TemporaryDirectory() as directory:
            store = catalog.CustomCommandCatalog(Path(directory) / "commands.sqlite")
            await store.initialize()
            for name, access in (
                ("boiler", None), ("railcraft", None), ("hidden", catalog.AccessRules(hide_preview=True)),
                ("private", catalog.AccessRules(user_ids=(3,))), ("list", None),
            ):
                await store.create(
                    guild_id=1, name=name, author_id=2, author_name="Mod", access=access,
                    responses=(catalog.ResponseDraft("first"), catalog.ResponseDraft("intro " * 20 + "Railcraft boiler")),
                )
            facts = {"user_id": 2, "role_ids": set(), "channel_id": 4, "private": False}
            await store.create(guild_id=1, name="hello", author_id=2, author_name="Mod",
                               responses=(catalog.ResponseDraft("Hi!"),))
            hits = await store.browse(1, "RAILCRAFT", search_text=True, **facts)
            self.assertEqual([name for name, _ in hits], ["railcraft", "boiler"])
            self.assertIn("Railcraft boiler", hits[1][1])
            self.assertEqual(await store.browse(1, "railcraft", search_text=False, **facts), [("railcraft", "first")])
            self.assertEqual(dict(await store.browse(1, "", search_text=True, **facts)),
                             {"boiler": "2 responses", "hello": "Hi!", "hidden": "[redacted]", "railcraft": "2 responses"})

    async def test_search_normalizes_names_and_shows_matching_response_text(self):
        with TemporaryDirectory() as directory:
            store = catalog.CustomCommandCatalog(Path(directory) / "commands.sqlite")
            await store.initialize()
            await store.create(
                guild_id=1, name="straße", author_id=2, author_name="Mod",
                responses=(catalog.ResponseDraft("https://wiki.gtnh.eu/wiki/Stargate"),
                           catalog.ResponseDraft("ß" * 75 + " Große\n Straße")),
            )
            facts = {"user_id": 2, "role_ids": set(), "channel_id": 4, "private": False}
            for term, excerpt in (("Straße", "Stargate"), ("stargate", "Stargate"),
                                  ("GROSSE  STRASSE", "Große Straße")):
                with self.subTest(query=term):
                    hits = await store.browse(1, term, search_text=True, **facts)
                    self.assertEqual([name for name, _ in hits], ["strasse"])
                    self.assertIn(excerpt, hits[0][1])

    async def test_name_search_checks_access_before_sorting_matches(self):
        with TemporaryDirectory() as directory:
            store = catalog.CustomCommandCatalog(Path(directory) / "commands.sqlite")
            await store.initialize()
            for name in ("pipes", "fluidpipes", "pip", "pipsecret", "list"):
                await store.create(
                    guild_id=1, name=name, author_id=2, author_name="Mod",
                    responses=(catalog.ResponseDraft("response"),),
                    access=catalog.AccessRules(user_ids=(3,)) if name == "pipsecret" else None,
                )
            visible = {"user_id": 2, "role_ids": set(), "channel_id": 4, "private": False}
            self.assertEqual(await store.matching_names(1, "pip", **visible),
                             ["pip", "pipes", "fluidpipes"])
            self.assertNotIn("list", await store.matching_names(1, "", **visible))

    async def test_access_rules_survive_create_edit_and_reopen(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "commands.sqlite"
            store = catalog.CustomCommandCatalog(path)
            await store.initialize()
            initial = catalog.AccessRules(user_ids=(200,), role_ids=(300,), channel_ids=(400,))
            created = await store.create(
                guild_id=100, name="locked", author_id=1, author_name="Moderator",
                responses=(catalog.ResponseDraft("secret"),), access=initial,
            )
            self.assertEqual(created.access, initial)

            updated = catalog.AccessRules(role_ids=(300,), private_only=True, hide_preview=True)
            await store.edit(
                guild_id=100, name="locked", expected_revision=created.revision,
                editor_id=1, editor_name="Moderator", access=updated,
            )
            reopened = catalog.CustomCommandCatalog(path)
            await reopened.initialize()
            self.assertEqual((await reopened.get(100, "locked")).access, updated)
            self.assertEqual((await reopened.list_commands(100))[0].access, updated)

    async def test_existing_commands_default_to_open_access(self):
        with TemporaryDirectory() as directory:
            store = catalog.CustomCommandCatalog(Path(directory) / "commands.sqlite")
            await store.initialize()
            created = await store.create(
                guild_id=100, name="open", author_id=1, author_name="Moderator",
                responses=(catalog.ResponseDraft("hello"),),
            )
            self.assertEqual(created.access, catalog.AccessRules())
            with closing(sqlite3.connect(Path(directory) / "commands.sqlite")) as connection, connection:
                connection.execute("DELETE FROM custom_command_access")
            self.assertEqual((await store.get(100, "open")).access, catalog.AccessRules())

    async def test_user_redaction_keeps_user_only_command_restricted(self):
        with TemporaryDirectory() as directory:
            store = catalog.CustomCommandCatalog(Path(directory) / "commands.sqlite")
            await store.initialize()
            created = await store.create(
                guild_id=100, name="personal", author_id=1, author_name="Moderator",
                responses=(catalog.ResponseDraft("hello"),),
                access=catalog.AccessRules(user_ids=(200,)),
            )
            await store.redact_user(200)
            command = await store.get(100, "personal")
            self.assertEqual(command.access.user_ids, (catalog.DELETED_USER_ID,))
            self.assertTrue(command.access.restricted)
            self.assertFalse(command.access.allows(
                user_id=300, role_ids=set(), channel_id=10, private=False,
            ))
            with self.assertRaises(catalog.StaleRevision):
                await store.edit(
                    guild_id=100, name="personal", expected_revision=created.revision,
                    editor_id=1, editor_name="Moderator", access=created.access,
                )

    async def test_import_retains_access_rules(self):
        with TemporaryDirectory() as directory:
            source = catalog.CustomCommandCatalog(Path(directory) / "source.sqlite")
            target = catalog.CustomCommandCatalog(Path(directory) / "target.sqlite")
            await source.initialize()
            await target.initialize()
            command = await source.create(
                guild_id=100, name="limited", author_id=1, author_name="Moderator",
                responses=(catalog.ResponseDraft("hello"),),
                access=catalog.AccessRules(channel_ids=(10,), hide_preview=True),
            )
            await target.import_all((command,))
            self.assertEqual((await target.get(100, "limited")).access, command.access)

    async def test_metadata_redaction_preserves_active_access_and_command_behavior(self):
        with TemporaryDirectory() as directory:
            store = catalog.CustomCommandCatalog(Path(directory) / "commands.sqlite")
            await store.initialize()
            created = await store.create(
                guild_id=100, name="personal", author_id=200, author_name="Creator",
                responses=(catalog.ResponseDraft("hello", weight=250),),
                cooldowns={"member": 60},
                access=catalog.AccessRules(user_ids=(200,), hide_preview=True),
            )
            edited = await store.edit(
                guild_id=100, name="personal", expected_revision=created.revision,
                editor_id=200, editor_name="Creator",
            )

            self.assertEqual(await store.redact_user(200, redact_access=False), 2)
            stored = await store.get(100, "personal")
            self.assertEqual(stored.author_id, catalog.DELETED_USER_ID)
            self.assertEqual(stored.author_name, catalog.DELETED_USER_NAME)
            self.assertEqual(stored.editors[0].user_id, catalog.DELETED_USER_ID)
            self.assertEqual(stored.editors[0].display_name, catalog.DELETED_USER_NAME)
            self.assertEqual(stored.access, edited.access)
            self.assertTrue(stored.access.allows(
                user_id=200, role_ids=set(), channel_id=10, private=False,
            ))
            self.assertFalse(stored.access.allows(
                user_id=300, role_ids=set(), channel_id=10, private=False,
            ))
            self.assertEqual(stored.responses, edited.responses)
            self.assertEqual(stored.cooldowns, edited.cooldowns)
            self.assertEqual(stored.revision, edited.revision)
            self.assertEqual(await store.redact_user(200, redact_access=False), 0)

    async def test_stale_edit_cannot_replace_response_or_access(self):
        with TemporaryDirectory() as directory:
            store = catalog.CustomCommandCatalog(Path(directory) / "commands.sqlite")
            await store.initialize()
            created = await store.create(
                guild_id=100, name="limited", author_id=1, author_name="Moderator",
                responses=(catalog.ResponseDraft("first"),),
            )
            locked = await store.edit(
                guild_id=100, name="limited", expected_revision=created.revision,
                editor_id=1, editor_name="Moderator",
                responses=(catalog.ResponseDraft("second"),),
                access=catalog.AccessRules(role_ids=(300,), hide_preview=True),
            )
            with self.assertRaises(catalog.StaleRevision):
                await store.edit(
                    guild_id=100, name="limited", expected_revision=created.revision,
                    editor_id=2, editor_name="Stale editor",
                    responses=(catalog.ResponseDraft("should not save"),),
                    access=catalog.AccessRules(),
                )
            self.assertEqual(await store.get(100, "limited"), locked)

    async def test_usage_persists_and_ranks_daily_counts_with_scope_and_window(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "commands.sqlite"
            store = catalog.CustomCommandCatalog(path)
            await store.initialize()
            for guild, channel, name, day in (
                (1, 10, "a", 1), (1, 10, "a", 2), (1, 10, "a", 2),
                (1, 10, "b", 2), (1, 20, "b", 2), (2, 10, "a", 2),
                (1, 10, "a", 3),
            ):
                await store.record_usage(
                    guild, channel, name,
                    occurred_at=datetime(2026, 9, day, tzinfo=timezone.utc),
                )
            store = catalog.CustomCommandCatalog(path)
            await store.initialize()
            self.assertEqual(await store.usage_counts(
                1, channel_id=10, start_day=date(2026, 9, 2),
                end_day=date(2026, 9, 3),
            ), [("a", 2), ("b", 1)])
            self.assertEqual(await store.usage_counts(
                1, channel_id=None, start_day=date(2026, 9, 2),
                end_day=date(2026, 9, 3),
            ), [("a", 2), ("b", 2)])

    def test_invalid_name_explains_the_actual_constraints(self):
        expected = (
            "Command names must be one word with no spaces and no more than "
            f"{catalog.MAX_NAME_LENGTH} characters"
        )

        for name in ("two words", "x" * 101):
            with self.subTest(name=name):
                with self.assertRaisesRegex(catalog.InvalidCommand, expected):
                    catalog.CustomCommandCatalog.normalize_name(name)

    def test_access_selection_has_a_hard_limit_of_25_per_kind(self):
        ids = tuple(range(1, 27))
        for field_name in ("user_ids", "role_ids", "channel_ids"):
            with self.subTest(field=field_name):
                self.assertEqual(len(getattr(catalog.AccessRules(**{field_name: ids[:25]}), field_name)), 25)
                with self.assertRaisesRegex(catalog.InvalidCommand, "at most 25"):
                    catalog.AccessRules(**{field_name: ids})

    async def test_create_normalizes_name_and_assigns_default_weight(self):
        created_at = datetime(2026, 8, 21, 12, 0, tzinfo=timezone.utc)
        with TemporaryDirectory() as directory:
            store = catalog.CustomCommandCatalog(Path(directory) / "commands.sqlite")
            await store.initialize()

            command = await store.create(
                guild_id=100,
                name="  Hello  ",
                author_id=200,
                author_name="Moderator",
                responses=(catalog.ResponseDraft("Hello {author.name}"),),
                created_at=created_at,
            )

        self.assertIsNotNone(command)
        self.assertEqual(command.name, "hello")
        self.assertEqual(command.revision, 1)
        self.assertEqual(command.created_at, created_at)
        self.assertEqual(len(command.responses), 1)
        self.assertEqual(command.responses[0].display_order, 0)
        self.assertEqual(command.responses[0].weight, 100)
        self.assertTrue(command.responses[0].response_id)

    async def test_edit_is_revision_checked_and_preserves_response_identity(self):
        with TemporaryDirectory() as directory:
            store = catalog.CustomCommandCatalog(Path(directory) / "commands.sqlite")
            await store.initialize()
            created = await store.create(
                guild_id=100,
                name="hello",
                author_id=200,
                author_name="Creator",
                responses=(catalog.ResponseDraft("first"),),
            )
            response_id = created.responses[0].response_id
            edited = await store.edit(
                guild_id=100,
                name="hello",
                expected_revision=1,
                editor_id=300,
                editor_name="Editor",
                responses=(
                    catalog.ResponseDraft(
                        "updated",
                        weight=250,
                        response_id=response_id,
                    ),
                ),
            )

            with self.assertRaises(catalog.StaleRevision):
                await store.edit(
                    guild_id=100,
                    name="hello",
                    expected_revision=1,
                    editor_id=400,
                    editor_name="Stale editor",
                    responses=(catalog.ResponseDraft("must not commit"),),
                )
            stored = await store.get(100, "hello")

        self.assertEqual(edited.revision, 2)
        self.assertEqual(edited.responses[0].response_id, response_id)
        self.assertEqual(edited.responses[0].weight, 250)
        self.assertEqual(edited.editors[0].user_id, 300)
        self.assertEqual(stored, edited)

    async def test_invalid_random_signature_never_creates_partial_command(self):
        with TemporaryDirectory() as directory:
            store = catalog.CustomCommandCatalog(Path(directory) / "commands.sqlite")
            await store.initialize()

            with self.assertRaisesRegex(
                catalog.InvalidCommand,
                "same arguments",
            ):
                await store.create(
                    guild_id=100,
                    name="broken",
                    author_id=200,
                    author_name="Creator",
                    responses=(
                        catalog.ResponseDraft("Hello {1}"),
                        catalog.ResponseDraft("Hello {1} {2}"),
                    ),
                )

            self.assertEqual(await store.list_commands(100), ())

    async def test_import_rolls_back_every_command_when_one_conflicts(self):
        now = datetime.now(timezone.utc)
        first = catalog.CustomCommand(
            guild_id=100,
            name="first",
            author_id=200,
            author_name="Creator",
            created_at=now,
            edited_at=None,
            revision=1,
            responses=(catalog.CustomResponse("response-1", 0, "first", 100),),
            cooldowns={},
            editors=(),
        )
        duplicate = catalog.CustomCommand(
            guild_id=100,
            name="first",
            author_id=300,
            author_name="Other",
            created_at=now,
            edited_at=None,
            revision=1,
            responses=(catalog.CustomResponse("response-2", 0, "second", 100),),
            cooldowns={},
            editors=(),
        )
        with TemporaryDirectory() as directory:
            store = catalog.CustomCommandCatalog(Path(directory) / "commands.sqlite")
            await store.initialize()

            with self.assertRaises(catalog.InvalidCommand):
                await store.import_all((first, duplicate))

            self.assertEqual(await store.list_commands(100), ())

    async def test_migration_import_commits_commands_and_state_together(self):
        now = datetime.now(timezone.utc)
        command = catalog.CustomCommand(
            guild_id=100,
            name="first",
            author_id=200,
            author_name="Creator",
            created_at=now,
            edited_at=None,
            revision=1,
            responses=(catalog.CustomResponse("response-1", 0, "first", 100),),
            cooldowns={},
            editors=(),
        )
        with TemporaryDirectory() as directory:
            database_path = Path(directory) / "commands.sqlite"
            store = catalog.CustomCommandCatalog(database_path)
            state_store = migration_state.MigrationStateStore(database_path)
            await store.initialize()
            await state_store.initialize()
            await state_store.save(
                migration_state.MigrationPhase.PLANNED,
                source_digest="source-digest",
                destination_digest=None,
            )

            await store.import_migration(
                (command,),
                source_digest="source-digest",
                destination_digest="destination-digest",
            )

            stored = await store.list_commands(100)
            state = await state_store.get()

        self.assertEqual(stored, (command,))
        self.assertEqual(
            state.phase,
            migration_state.MigrationPhase.IMPORTED_NOT_ACTIVE,
        )
        self.assertEqual(state.source_digest, "source-digest")
        self.assertEqual(state.destination_digest, "destination-digest")

    async def test_migration_import_rolls_back_when_plan_state_changed(self):
        now = datetime.now(timezone.utc)
        command = catalog.CustomCommand(
            guild_id=100,
            name="first",
            author_id=200,
            author_name="Creator",
            created_at=now,
            edited_at=None,
            revision=1,
            responses=(catalog.CustomResponse("response-1", 0, "first", 100),),
            cooldowns={},
            editors=(),
        )
        with TemporaryDirectory() as directory:
            database_path = Path(directory) / "commands.sqlite"
            store = catalog.CustomCommandCatalog(database_path)
            state_store = migration_state.MigrationStateStore(database_path)
            await store.initialize()
            await state_store.initialize()
            await state_store.save(
                migration_state.MigrationPhase.PLANNED,
                source_digest="original-digest",
                destination_digest=None,
            )

            with self.assertRaisesRegex(RuntimeError, "plan state changed"):
                await store.import_migration(
                    (command,),
                    source_digest="stale-digest",
                    destination_digest="destination-digest",
                )

            stored = await store.list_commands(100)
            state = await state_store.get()

        self.assertEqual(stored, ())
        self.assertEqual(state.phase, migration_state.MigrationPhase.PLANNED)
        self.assertEqual(state.source_digest, "original-digest")
        self.assertIsNone(state.destination_digest)

    async def test_migration_import_rejects_nonempty_destination_atomically(self):
        now = datetime.now(timezone.utc)
        imported = catalog.CustomCommand(
            guild_id=100,
            name="imported",
            author_id=200,
            author_name="Creator",
            created_at=now,
            edited_at=None,
            revision=1,
            responses=(catalog.CustomResponse("response-1", 0, "imported", 100),),
            cooldowns={},
            editors=(),
        )
        with TemporaryDirectory() as directory:
            database_path = Path(directory) / "commands.sqlite"
            store = catalog.CustomCommandCatalog(database_path)
            state_store = migration_state.MigrationStateStore(database_path)
            await store.initialize()
            await state_store.initialize()
            await store.create(
                guild_id=100,
                name="existing",
                author_id=300,
                author_name="Existing creator",
                responses=(catalog.ResponseDraft("existing"),),
            )
            await state_store.save(
                migration_state.MigrationPhase.PLANNED,
                source_digest="source-digest",
                destination_digest=None,
            )

            with self.assertRaisesRegex(RuntimeError, "destination is not empty"):
                await store.import_migration(
                    (imported,),
                    source_digest="source-digest",
                    destination_digest="destination-digest",
                )

            commands = await store.list_commands(100)
            state = await state_store.get()

        self.assertEqual(tuple(command.name for command in commands), ("existing",))
        self.assertEqual(state.phase, migration_state.MigrationPhase.PLANNED)

    async def test_redaction_removes_author_and_editor_identity(self):
        with TemporaryDirectory() as directory:
            store = catalog.CustomCommandCatalog(Path(directory) / "commands.sqlite")
            await store.initialize()
            created = await store.create(
                guild_id=100,
                name="hello",
                author_id=200,
                author_name="Creator",
                responses=(catalog.ResponseDraft("hello"),),
            )
            await store.edit(
                guild_id=100,
                name="hello",
                expected_revision=created.revision,
                editor_id=200,
                editor_name="Creator",
            )

            changed = await store.redact_user(200)
            stored = await store.get(100, "hello")

        self.assertEqual(changed, 2)
        self.assertEqual(stored.author_id, catalog.DELETED_USER_ID)
        self.assertEqual(stored.author_name, catalog.DELETED_USER_NAME)
        self.assertEqual(stored.editors[0].user_id, catalog.DELETED_USER_ID)
        self.assertEqual(stored.editors[0].display_name, catalog.DELETED_USER_NAME)

    async def test_multiple_deleted_editors_merge_into_one_redacted_identity(self):
        with TemporaryDirectory() as directory:
            store = catalog.CustomCommandCatalog(Path(directory) / "commands.sqlite")
            await store.initialize()
            command = await store.create(
                guild_id=100,
                name="hello",
                author_id=100,
                author_name="Creator",
                responses=(catalog.ResponseDraft("hello"),),
            )
            command = await store.edit(
                guild_id=100,
                name="hello",
                expected_revision=command.revision,
                editor_id=200,
                editor_name="First editor",
            )
            await store.edit(
                guild_id=100,
                name="hello",
                expected_revision=command.revision,
                editor_id=300,
                editor_name="Second editor",
            )

            await store.redact_user(200)
            await store.redact_user(300)
            stored = await store.get(100, "hello")

        self.assertEqual(len(stored.editors), 1)
        self.assertEqual(stored.editors[0].user_id, catalog.DELETED_USER_ID)


if __name__ == "__main__":
    unittest.main()
