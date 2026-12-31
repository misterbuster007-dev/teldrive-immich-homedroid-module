import hashlib
import importlib.util
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest import mock

MODULE = Path(__file__).resolve().parents[2] / "teldrive-module-zip"
sys.path.insert(0, str(MODULE))

from media_read_catalog import MediaCatalog, version_for_stat
from media_migration import LinkMigration, MigrationError


def write_bytes(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class MigrationTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(tmp)
        self.storage = self.base / "storage"
        self.upload = self.storage / "upload"
        self.state = self.base / "state"
        self.state.mkdir()
        self.catalog_path = self.state / "media-catalog.sqlite"
        self.accounts = {"accounts": [
            {"id": "acc-a", "role": "primary", "mount": "teldrive-a",
             "rclone_remote": "teldrive-a"}]}
        self.data = {}
        for index in range(3):
            rel = f"u{index}/f{index}.bin"
            data = hashlib.shake_256(f"file {index}".encode()).digest(10_000 + index)
            self.data[rel] = data
            write_bytes(self.storage / "teldrive-a" / "immich" / "upload" / rel, data)
            write_bytes(self.storage / ".teldrive-stable" / rel, data)
            link = self.upload / rel
            link.parent.mkdir(parents=True, exist_ok=True)
            target = self.storage / "teldrive-a" / "immich" / "upload" / rel
            link.symlink_to(os.path.relpath(target, link.parent))

    def migration(self, **kwargs):
        defaults = dict(
            storage=str(self.storage), upload=str(self.upload), state=str(self.state),
            catalog_path=str(self.catalog_path), accounts=self.accounts,
            verify_stable=lambda path, rel, size: (
                os.path.exists(path) and (size is None or os.stat(path).st_size == size)),
            check_mounted=lambda: True,
        )
        defaults.update(kwargs)
        return LinkMigration(**defaults)

    def test_migrate_enrolls_catalog_and_converts_links(self):
        result = self.migration().migrate()
        self.assertEqual((result["converted"], result["failed"]), (3, 0))
        catalog = MediaCatalog(self.catalog_path)
        for rel, data in self.data.items():
            link = self.upload / rel
            self.assertTrue(link.is_symlink())
            target = os.path.normpath(os.path.join(link.parent, os.readlink(link)))
            self.assertEqual(target, str(self.storage / ".teldrive-stable" / rel))
            entry = catalog.get_file(rel)
            self.assertEqual(entry["sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual(catalog.locations(rel)[0]["kind"], "primary")
            # Immich's upload-relative path is unchanged.
            self.assertEqual(os.path.relpath(link, self.upload), rel)
        snapshot = json.loads((self.state / "stable-migration.json").read_text())
        self.assertEqual(set(snapshot["links"]), set(self.data))
        # The snapshot keeps the catalog state from before the switch.
        self.assertEqual(snapshot["catalog"]["format"], 1)

    def test_unreadable_stable_path_keeps_legacy_link(self):
        def never(path, rel, size):
            return False
        result = self.migration(verify_stable=never).migrate()
        self.assertEqual((result["converted"], result["failed"]), (0, 3))
        for rel in self.data:
            link = self.upload / rel
            self.assertTrue(link.is_symlink())
            target = os.path.normpath(os.path.join(link.parent, os.readlink(link)))
            self.assertIn("/teldrive-a/immich/upload/", target)

    def test_limit_converts_batch_and_resume_finishes_rest(self):
        first = self.migration().migrate(limit=1)
        self.assertEqual((first["converted"], first["failed"]), (1, 0))
        snapshot = json.loads((self.state / "stable-migration.json").read_text())
        self.assertEqual(len(snapshot["links"]), 1)
        second = self.migration().migrate()
        self.assertEqual((second["converted"], second["already"], second["failed"]), (2, 1, 0))
        snapshot = json.loads((self.state / "stable-migration.json").read_text())
        self.assertEqual(len(snapshot["links"]), 3)
        self.assertEqual(set(snapshot["links"]), set(self.data))

    def test_interruption_between_catalog_and_link_keeps_legacy_and_resumes(self):
        rel = "u1/f1.bin"
        first = self.migration(
            before_swap=lambda changed: (_ for _ in ()).throw(OSError("power loss"))
            if changed == rel else None).migrate()
        self.assertEqual(first["failed"], 1)
        link = self.upload / rel
        target = os.path.normpath(os.path.join(link.parent, os.readlink(link)))
        self.assertIn("/teldrive-a/immich/upload/", target)
        catalog = MediaCatalog(self.catalog_path)
        self.assertIsNotNone(catalog.get_file(rel))
        second = self.migration().migrate()
        self.assertEqual((second["failed"], second["already"]), (0, 2))
        self.assertIn(".teldrive-stable", os.path.normpath(
            os.path.join(link.parent, os.readlink(link))))

    def test_rollback_restores_old_links_and_owner(self):
        catalog = MediaCatalog(self.catalog_path)
        self.assertEqual(self.migration().migrate()["converted"], 3)
        old_targets = {}
        for rel in self.data:
            link = self.upload / rel
            old_targets[rel] = os.readlink(link)  # placeholder; check after rollback
        result = self.migration().rollback()
        self.assertEqual((result["restored"], result["failed"]), (3, 0))
        for rel in self.data:
            link = self.upload / rel
            self.assertTrue(link.is_symlink())
            target = os.path.normpath(os.path.join(link.parent, os.readlink(link)))
            self.assertEqual(target, str(self.storage / "teldrive-a" / "immich" / "upload" / rel))
            info = os.lstat(link)
            self.assertEqual((info.st_uid, info.st_gid), (os.getuid(), os.getgid()))
        snapshot = json.loads((self.state / "stable-migration.json").read_text())
        self.assertIn("rolled_back", snapshot)
        # Legacy files still work and the catalog kept their identities.
        for rel, data in self.data.items():
            self.assertEqual((self.upload / rel).read_bytes(), data)
            self.assertIsNotNone(catalog.get_file(rel))

    def test_migration_requires_active_stable_mount(self):
        with self.assertRaises(MigrationError):
            self.migration(check_mounted=lambda: False).migrate()

    def test_plan_makes_no_changes(self):
        result = self.migration().migrate(plan=True)
        self.assertTrue(result["plan"])
        self.assertGreater(result["converted"], 0)
        self.assertFalse(Path(self.catalog_path).exists())
        self.assertFalse((self.state / "stable-migration.json").exists())
        for rel in self.data:
            link = self.upload / rel
            target = os.path.normpath(os.path.join(link.parent, os.readlink(link)))
            self.assertIn("/teldrive-a/immich/upload/", target)


class BackupBundleCatalogTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(tmp)
        self.home = self.base / "home"
        self.state = self.home / ".state"
        self.state.mkdir(parents=True)
        self.env = mock.patch.dict(os.environ, {
            "TD_HOME": str(self.home), "TD_STATE": str(self.state),
            "TD_ACCOUNTS": str(self.home / "accounts.json"),
            "TD_CONFIG": str(self.home / ".teldrive" / "config.toml"),
            "TD_RCONF": str(self.home / "etc" / "rclone.conf"),
        })
        self.enterContext(self.env)
        spec = importlib.util.spec_from_file_location(
            "backup_engine_under_test", MODULE / "backup-engine.py")
        self.engine = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.engine)

    def test_export_and_restore_catalog_and_old_bundle_without_catalog(self):
        self.assertIsNone(self.engine.export_catalog_data())
        catalog = MediaCatalog(self.state / "media-catalog.sqlite")
        data = b"catalog file"
        rel = "u/f.bin"
        catalog.put_primary(rel, hashlib.sha256(data).hexdigest(), len(data),
                            "acc-a", "teldrive-a", rel, "12:34")
        exported = self.engine.export_catalog_data()
        self.assertEqual(exported["files"][0]["path"], rel)
        self.assertEqual(exported["locations"][0]["account"], "acc-a")

        # An old bundle has no media-catalog.json: restore reports nothing to import.
        self.assertFalse(self.engine.restore_catalog_snapshot({}))
        # A new bundle imports the catalog into a fresh device state.
        bundle = self.base / "media-catalog.json"
        bundle.write_text(json.dumps(exported))
        catalog.import_data({"format": 1, "files": [], "locations": []})
        self.assertTrue(self.engine.restore_catalog_snapshot({"media-catalog.json": str(bundle)}))
        restored = MediaCatalog(self.state / "media-catalog.sqlite")
        self.assertEqual(restored.export_data(), exported)

    def test_old_bundle_keeps_legacy_links(self):
        storage = self.base / "storage"
        upload = storage / "upload"
        rel = "u/f.bin"
        link = upload / rel
        link.parent.mkdir(parents=True)
        target = storage / "teldrive-a" / "immich" / "upload" / rel
        write_bytes(target, b"legacy")
        link.symlink_to(os.path.relpath(target, link.parent))
        with mock.patch.object(self.engine, "_media_root", lambda: str(storage)):
            self.assertFalse(self.engine.restore_catalog_snapshot({}))
        current = os.path.normpath(os.path.join(link.parent, os.readlink(link)))
        self.assertEqual(current, str(target))
        self.assertFalse((self.state / "media-catalog.sqlite").exists())


if __name__ == "__main__":
    unittest.main()
