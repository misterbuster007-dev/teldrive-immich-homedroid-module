import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

MODULE = Path(__file__).resolve().parents[2] / "teldrive-module-zip"
sys.path.insert(0, str(MODULE))

from media_read_catalog import MediaCatalog, version_for_stat


def load_mover(home, state, storage):
    env = {
        "TD_HOME": str(home),
        "TD_STATE": str(state),
        "TD_STORAGE": str(storage),
        "TD_ACCOUNTS": str(home / "accounts.json"),
        "TD_RCONF": str(home / "etc" / "rclone.conf"),
        "TD_RCLONE": "/bin/false",
    }
    spec = importlib.util.spec_from_file_location("mover_under_test", MOVER)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, env):
        spec.loader.exec_module(module)
    return module


MOVER = MODULE / "immich-teldrive-mover.py"


class MoverStableLinkTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(tmp)
        self.home = self.base / "home"
        self.state = self.home / ".state"
        self.storage = self.base / "storage"
        self.state.mkdir(parents=True)
        (self.storage / "upload").mkdir(parents=True)
        (self.storage / "teldrive-a" / "immich" / "upload").mkdir(parents=True)
        (self.storage / ".teldrive-stable").mkdir(parents=True)
        self.mover = load_mover(self.home, self.state, self.storage)
        self.data = hashlib.shake_256(b"mover fixture").digest(200_000)

    def test_reuses_only_verified_local_backups_missing_from_split_backup(self):
        names = ["match.mp4", "different.mp4", "already.mp4", "smaller.mp4", "missing-hash.mp4"]
        rows = [{"Path": name, "Size": 100, "Hashes": {"teldrive": "a" * 64}} for name in names]
        early = [rows[0], dict(rows[1], Hashes={"teldrive": "b" * 64}), rows[2],
                 dict(rows[3], Size=50), dict(rows[4], Hashes={})]
        copies = []

        def fake_run(args, **kwargs):
            if "lsjson" in args:
                root = args[-1]
                result = {"a:immich/upload": rows,
                          "c:immich-local/upload": early,
                          "c:immich/upload": [rows[2]]}[root]
                return mock.Mock(stdout=json.dumps(result).encode())
            self.assertIn("copyto", args)
            copies.append(args[args.index("copyto") + 1:])
            return mock.Mock(stdout=b"")

        with mock.patch.object(self.mover.subprocess, "run", fake_run):
            self.assertEqual(self.mover.reuse_local_backup("a", "c"), 1)
        self.assertEqual(len(copies), 1)
        self.assertEqual(copies[0][:2], ["c:immich-local/upload/match.mp4", "c:immich/upload/match.mp4"])
        self.assertIn("--immutable", copies[0])
        self.assertEqual(copies[0][copies[0].index("--max-transfer") + 1], "1B")

    def _fake_rclone(self, copy_result=None):
        dest_holder = {}

        def fake_run(args, **kwargs):
            if "copyto" in args:
                src = args[args.index("copyto") + 3]
                target = args[args.index("copyto") + 4]
                rel = target.split(":immich/upload/", 1)[1]
                mount = "teldrive-a"
                dest = self.storage / mount / "immich" / "upload" / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(Path(src).read_bytes())
                stable = self.storage / ".teldrive-stable" / rel
                stable.parent.mkdir(parents=True, exist_ok=True)
                stable.write_bytes(Path(src).read_bytes())
                dest_holder["dest"] = dest
            return mock.Mock(returncode=0)

        def fake_check_output(args, **kwargs):
            return json.dumps({"Size": len(self.data)}).encode()

        return fake_run, fake_check_output

    def test_move_verified_registers_primary_and_links_to_stable_mount(self):
        rel = "u/f.bin"
        src = self.storage / "upload" / rel
        src.parent.mkdir(parents=True)
        src.write_bytes(self.data)
        original = os.stat(src, follow_symlinks=False)
        catalog = MediaCatalog(self.mover.CATALOG_FILE)
        seen = []
        fake_run, fake_output = self._fake_rclone()
        with mock.patch.object(self.mover.subprocess, "run", fake_run), \
             mock.patch.object(self.mover.subprocess, "check_output", fake_output), \
             mock.patch.object(self.mover, "verify_mounted_file", lambda *a, **k: None), \
             mock.patch.object(self.mover, "_fix_symlink_label", lambda *a: True), \
             mock.patch.object(self.mover.os, "chown", lambda *a, **k: None), \
             mock.patch.object(self.mover, "readable_as_immich",
                               lambda path, size: seen.append((path, size)) or True):
            self.mover.move_verified(src, rel, "teldrive-a", "teldrive-a", original,
                                     account_id="acc-a", catalog=catalog)
        self.assertTrue(src.is_symlink())
        stable = self.storage / ".teldrive-stable" / rel
        self.assertEqual(os.readlink(src), os.path.relpath(stable, src.parent))
        self.assertEqual(seen, [(str(stable), len(self.data))])
        entry = catalog.get_file(rel)
        self.assertEqual(entry["sha256"], hashlib.sha256(self.data).hexdigest())
        locations = catalog.locations(rel)
        self.assertEqual([(row["account"], row["kind"], row["remote"]) for row in locations],
                         [("acc-a", "primary", "teldrive-a")])

    def test_unreadable_stable_path_keeps_local_original(self):
        rel = "u/f.bin"
        src = self.storage / "upload" / rel
        src.parent.mkdir(parents=True)
        src.write_bytes(self.data)
        original = os.stat(src, follow_symlinks=False)
        catalog = MediaCatalog(self.mover.CATALOG_FILE)
        fake_run, fake_output = self._fake_rclone()
        with mock.patch.object(self.mover.subprocess, "run", fake_run), \
             mock.patch.object(self.mover.subprocess, "check_output", fake_output), \
             mock.patch.object(self.mover, "verify_mounted_file", lambda *a, **k: None), \
             mock.patch.object(self.mover.os, "chown", lambda *a, **k: None), \
             mock.patch.object(self.mover, "readable_as_immich", lambda *a: False):
            with self.assertRaises(OSError):
                self.mover.move_verified(src, rel, "teldrive-a", "teldrive-a", original,
                                         account_id="acc-a", catalog=catalog)
        self.assertFalse(src.is_symlink())
        self.assertEqual(src.read_bytes(), self.data)
        # The primary entry stays enrolled; a retry only needs the stable path.
        self.assertEqual(catalog.get_file(rel)["sha256"],
                         hashlib.sha256(self.data).hexdigest())

    def test_without_catalog_keeps_legacy_split_link(self):
        rel = "u/f.bin"
        src = self.storage / "upload" / rel
        src.parent.mkdir(parents=True)
        src.write_bytes(self.data)
        original = os.stat(src, follow_symlinks=False)
        fake_run, fake_output = self._fake_rclone()
        with mock.patch.object(self.mover.subprocess, "run", fake_run), \
             mock.patch.object(self.mover.subprocess, "check_output", fake_output), \
             mock.patch.object(self.mover, "verify_mounted_file", lambda *a, **k: None), \
             mock.patch.object(self.mover, "_fix_symlink_label", lambda *a: True), \
             mock.patch.object(self.mover.os, "chown", lambda *a, **k: None):
            self.mover.move_verified(src, rel, "teldrive-a", "teldrive-a", original)
        destination = self.storage / "teldrive-a" / "immich" / "upload" / rel
        self.assertEqual(os.readlink(src), os.path.relpath(destination, src.parent))

    def test_eligible_splits_skip_missing_session_drives(self):
        active = [("a", "teldrive-a", "teldrive-a"), ("b", "teldrive-b", "teldrive-b")]
        backups = [("c", "teldrive-c"), ("d", "teldrive-d")]
        kept_active, kept_backups = self.mover.eligible_splits(
            active, backups, ["teldrive-b", "teldrive-d"])
        self.assertEqual(kept_active, [("a", "teldrive-a", "teldrive-a")])
        self.assertEqual(kept_backups, [("c", "teldrive-c")])
        kept_active, kept_backups = self.mover.eligible_splits(
            active, backups, ["teldrive-a", "teldrive-b", "teldrive-c", "teldrive-d"])
        self.assertEqual((kept_active, kept_backups), ([], []))

    def test_journal_retry_tied_to_unavailable_split_stays_put(self):
        rel = "u/f.bin"
        src = self.storage / "upload" / rel
        src.parent.mkdir(parents=True)
        src.write_bytes(self.data)
        journal = {rel: ["teldrive-a", "teldrive-a"]}
        saved = []
        self.mover.move_pending(
            [(src, len(self.data))],
            [("b", "teldrive-b", "teldrive-b")], 1, 2, journal, {},
            lambda: saved.append(dict(journal)), lambda: None, catalog=None)
        self.assertEqual(journal, {rel: ["teldrive-a", "teldrive-a"]})
        self.assertTrue(src.is_file() and not src.is_symlink())

    def test_retired_split_journal_entry_is_reassigned_without_removing_original(self):
        rel = "u/f.bin"
        src = self.storage / "upload" / rel
        src.parent.mkdir(parents=True)
        src.write_bytes(self.data)
        # Retirement cleanup removes the journal entry tied to the retired remote.
        journal = {}
        calls = []

        def fake_move(src_path, rel_path, mount, remote, original, account_id=None, catalog=None):
            calls.append((rel_path, mount, remote, account_id))
            self.assertTrue(src_path.is_file() and not src_path.is_symlink())

        with mock.patch.object(self.mover, "move_verified", fake_move):
            self.mover.move_pending(
                [(src, len(self.data))],
                [("b", "teldrive-b", "teldrive-b")], 1, 2, journal, {},
                lambda: None, lambda: None, catalog=None)
        self.assertEqual(calls, [(rel, "teldrive-b", "teldrive-b", "b")])
        self.assertTrue(src.exists())

    def test_healthy_split_continues_when_other_is_unavailable(self):
        rel = "u/f.bin"
        src = self.storage / "upload" / rel
        src.parent.mkdir(parents=True)
        src.write_bytes(self.data)
        journal = {}
        calls = []

        def fake_move(src_path, rel_path, mount, remote, original, account_id=None, catalog=None):
            calls.append((rel_path, mount, remote, account_id))

        moves = []
        self.mover.rotate(self.mover.LOG)
        with mock.patch.object(self.mover, "move_verified", fake_move):
            self.mover.move_pending(
                [(src, len(self.data))],
                [("b", "teldrive-b", "teldrive-b")], 1, 2, journal, {},
                lambda: moves.append(dict(journal)), lambda: None, catalog=None)
        self.assertEqual(calls, [(rel, "teldrive-b", "teldrive-b", "b")])
        self.assertEqual(journal, {})


class MoverReplicaVerificationTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(tmp)
        self.home = self.base / "home"
        self.state = self.home / ".state"
        self.storage = self.base / "storage"
        self.state.mkdir(parents=True)
        (self.storage / "upload").mkdir(parents=True)
        self.mover = load_mover(self.home, self.state, self.storage)
        self.catalog = MediaCatalog(self.mover.CATALOG_FILE)
        self.data = hashlib.shake_256(b"backup fixture").digest(200_000)
        self.sha = hashlib.sha256(self.data).hexdigest()
        self.catalog.put_primary("u/f.bin", self.sha, len(self.data),
                                 "acc-a", "teldrive-a", "u/f.bin", "1:1")

    def _backup_root(self, name, content):
        root = self.base / name
        path = root / "u" / "f.bin"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return root

    def test_matching_backup_copy_is_registered(self):
        root = self._backup_root("root-c", self.data)
        version = version_for_stat(os.stat(root / "u/f.bin"))
        listing = [{"Path": "u/f.bin", "Size": len(self.data)}]
        with mock.patch.object(self.mover.subprocess, "check_output",
                               return_value=json.dumps(listing).encode()):
            count = self.mover.verify_backup_replicas(
                [("acc-c", "teldrive-c")], self.catalog, root_for=lambda _bid: str(root))
        self.assertEqual(count, 1)
        location = self.catalog.get_location("u/f.bin", "acc-c")
        self.assertEqual((location["kind"], location["version"], location["size"]),
                         ("replica", version, len(self.data)))

    def test_same_size_wrong_backup_copy_is_rejected(self):
        wrong = b"x" * len(self.data)
        root = self._backup_root("root-c", wrong)
        listing = [{"Path": "u/f.bin", "Size": len(self.data)}]
        with mock.patch.object(self.mover.subprocess, "check_output",
                               return_value=json.dumps(listing).encode()):
            count = self.mover.verify_backup_replicas(
                [("acc-c", "teldrive-c")], self.catalog, root_for=lambda _bid: str(root))
        self.assertEqual(count, 0)
        self.assertIsNone(self.catalog.get_location("u/f.bin", "acc-c"))

    def test_truncated_backup_copy_is_rejected(self):
        root = self._backup_root("root-c", self.data[:1000])
        listing = [{"Path": "u/f.bin", "Size": 1000}]
        with mock.patch.object(self.mover.subprocess, "check_output",
                               return_value=json.dumps(listing).encode()):
            count = self.mover.verify_backup_replicas(
                [("acc-c", "teldrive-c")], self.catalog, root_for=lambda _bid: str(root))
        self.assertEqual(count, 0)
        self.assertIsNone(self.catalog.get_location("u/f.bin", "acc-c"))

    def test_replaced_backup_copy_loses_eligibility(self):
        root = self._backup_root("root-c", self.data)
        listing = [{"Path": "u/f.bin", "Size": len(self.data)}]
        with mock.patch.object(self.mover.subprocess, "check_output",
                               return_value=json.dumps(listing).encode()):
            self.assertEqual(self.mover.verify_backup_replicas(
                [("acc-c", "teldrive-c")], self.catalog, root_for=lambda _bid: str(root)), 1)
            path = root / "u" / "f.bin"
            path.write_bytes(b"y" * len(self.data))
            os.utime(path, ns=(1_800_000_000_000_000_000, 1_800_000_000_000_000_000))
            count = self.mover.verify_backup_replicas(
                [("acc-c", "teldrive-c")], self.catalog, root_for=lambda _bid: str(root))
        self.assertEqual(count, 0)
        self.assertIsNone(self.catalog.get_location("u/f.bin", "acc-c"))

    def test_two_backups_register_only_the_verified_one(self):
        good = self._backup_root("root-c", self.data)
        bad = self._backup_root("root-d", b"w" * len(self.data))
        listing = [{"Path": "u/f.bin", "Size": len(self.data)}]
        with mock.patch.object(self.mover.subprocess, "check_output",
                               return_value=json.dumps(listing).encode()):
            count = self.mover.verify_backup_replicas(
                [("acc-c", "teldrive-c"), ("acc-d", "teldrive-d")], self.catalog,
                root_for=lambda bid: str(good if bid == "acc-c" else bad))
        self.assertEqual(count, 1)
        self.assertIsNotNone(self.catalog.get_location("u/f.bin", "acc-c"))
        self.assertIsNone(self.catalog.get_location("u/f.bin", "acc-d"))


if __name__ == "__main__":
    unittest.main()
