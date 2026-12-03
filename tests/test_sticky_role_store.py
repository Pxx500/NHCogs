import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from tests.storage_loader import load_nhmisc_module

sticky_roles = load_nhmisc_module("sticky_roles")


class StickyRoleStoreDataDeletionTests(unittest.IsolatedAsyncioTestCase):
    async def test_delete_user_everywhere_removes_roles_from_every_guild(self):
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "sticky_roles.sqlite3"
            store = sticky_roles.StickyRoleStore(db_path)
            await store.initialize()
            with closing(sqlite3.connect(db_path)) as conn:
                self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
            await store.replace_member_roles(1, 42, {100, 200})
            await store.replace_member_roles(2, 42, {300})
            await store.replace_member_roles(1, 99, {400})

            await store.delete_user_everywhere(42)

            self.assertEqual(await store.get_member_roles(1, 42), set())
            self.assertEqual(await store.get_member_roles(2, 42), set())
            self.assertEqual(await store.get_member_roles(1, 99), {400})


if __name__ == "__main__":
    unittest.main()
