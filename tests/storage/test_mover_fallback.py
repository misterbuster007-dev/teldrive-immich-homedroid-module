import hashlib
import fcntl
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

    def test_reuses_only_verified_local_backups_missing_from_primary_backup(self):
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
                src, target = args[-2:]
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

    def test_demoted_primary_retries_through_verified_move_to_current_primary(self):
        rel = "u/f.bin"
        src = self.storage / "upload" / rel
        src.parent.mkdir(parents=True)
        src.write_bytes(self.data)
        catalog = MediaCatalog(self.mover.CATALOG_FILE)
        journal = {rel: ["teldrive-b", "teldrive-b"]}
        saved = []
        seen = []
        fake_run, fake_output = self._fake_rclone()
        with mock.patch.object(self.mover, "run_upload", fake_run), \
             mock.patch.object(self.mover.subprocess, "check_output", fake_output), \
             mock.patch.object(self.mover, "verify_mounted_file", lambda *a, **k: None), \
             mock.patch.object(self.mover, "_fix_symlink_label", lambda *a: True), \
             mock.patch.object(self.mover.os, "chown", lambda *a, **k: None), \
             mock.patch.object(self.mover, "readable_as_immich",
                               lambda path, size: seen.append((path, size)) or True):
            primary = ("acc-a", "teldrive-a", "teldrive-a")
            self.mover.move_pending([(str(src), len(self.data))], [primary], 1, 1, journal, {},
                                    lambda: saved.append(dict(journal)), lambda: None, catalog=catalog,
                                    configured_primaries=[primary])
        self.assertEqual(saved, [{rel: ["teldrive-a", "teldrive-a"]}, {}])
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
        with mock.patch.object(self.mover, "run_upload", fake_run), \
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

    def test_without_catalog_keeps_legacy_primary_link(self):
        rel = "u/f.bin"
        src = self.storage / "upload" / rel
        src.parent.mkdir(parents=True)
        src.write_bytes(self.data)
        original = os.stat(src, follow_symlinks=False)
        fake_run, fake_output = self._fake_rclone()
        with mock.patch.object(self.mover, "run_upload", fake_run), \
             mock.patch.object(self.mover.subprocess, "check_output", fake_output), \
             mock.patch.object(self.mover, "verify_mounted_file", lambda *a, **k: None), \
             mock.patch.object(self.mover, "_fix_symlink_label", lambda *a: True), \
             mock.patch.object(self.mover.os, "chown", lambda *a, **k: None):
            self.mover.move_verified(src, rel, "teldrive-a", "teldrive-a", original)
        destination = self.storage / "teldrive-a" / "immich" / "upload" / rel
        self.assertEqual(os.readlink(src), os.path.relpath(destination, src.parent))

    def test_upload_progress_keeps_a_slow_process_alive(self):
        worker = ("import json, sys, time\n"
                  "for n in range(1, 7):\n"
                  " print(json.dumps({'stats': {'bytes': n}}), file=sys.stderr, flush=True)\n"
                  " time.sleep(0.08)\n")
        self.mover.run_upload([sys.executable, "-c", worker], idle_seconds=0.3)

    def test_upload_timeout_detects_repeated_stats_without_progress(self):
        worker = ("import sys, time\n"
                  "while True:\n"
                  " print('{\"stats\":{\"bytes\":10}}', file=sys.stderr, flush=True)\n"
                  " time.sleep(0.04)\n")
        with self.assertRaisesRegex(TimeoutError, "No upload byte progress"):
            self.mover.run_upload([sys.executable, "-c", worker], idle_seconds=0.25)

    def test_upload_reports_error_and_redacts_credentials(self):
        worker = ("import json, sys\n"
                  "print(json.dumps({'level': 'error', 'msg': "
                  "'session expired for tdk_example at https://private.invalid/a'}), file=sys.stderr)\n"
                  "sys.exit(4)\n")
        with self.assertRaisesRegex(OSError, r"rclone exit 4: session expired for \[key\] at \[URL\]"):
            self.mover.run_upload([sys.executable, "-c", worker], idle_seconds=3)

    def test_backup_runs_while_mover_holds_its_lock(self):
        self.mover.ACCOUNTS = str(self.home / "accounts.json")
        Path(self.mover.ACCOUNTS).write_text(json.dumps({"accounts": [
            {"id": "a", "role": "primary", "mount": "teldrive-a", "rclone_remote": "a"},
            {"id": "c", "role": "backup", "rclone_remote": "c"},
        ]}))
        (self.storage / "upload" / ".immich").touch()
        mounts = f"remote {self.storage}/teldrive-a fuse.rclone rw 0 0\n"
        def fake_open(path, *args, **kwargs):
            return mock.mock_open(read_data=mounts)() if path == "/proc/mounts" else open(path, *args, **kwargs)
        settings = {"copyIntervalSeconds": 300}
        engine = {"mover_settings": lambda: settings, "drives_needing_sign_in": lambda drives: []}
        with open(self.mover.LOCK, "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with mock.patch.object(self.mover, "open", fake_open, create=True), \
                 mock.patch.object(self.mover.runpy, "run_path", return_value=engine), \
                 mock.patch.object(self.mover, "copy_backups", return_value=0) as backup:
                self.assertEqual(self.mover.main(backup_only=True), 0)
        backup.assert_called_once_with([("a", "teldrive-a", "a")], [("c", "c")], settings)

    def test_drain_finishes_active_upload_without_starting_another(self):
        first = self.storage / "upload" / "first.mp4"
        second = first.with_name("second.mp4")
        for path in (first, second):
            path.write_bytes(b"video")
        started = []

        def finish_current(src, *args, **kwargs):
            started.append(src)
            Path(self.mover.STORAGE_DRAIN).touch()

        with mock.patch.object(self.mover, "move_verified", side_effect=finish_current):
            self.mover.move_pending([(str(first), 5), (str(second), 5)],
                                    [("a", "teldrive-a", "a")], 1, 1, {}, {},
                                    lambda: None, lambda: None)
        self.assertEqual(started, [str(first)])
        self.assertTrue(second.is_file())

    def test_replication_resumes_after_pause_without_primary_session(self):
        self.mover.ACCOUNTS = str(self.home / "accounts.json")
        Path(self.mover.ACCOUNTS).write_text(json.dumps({"accounts": [
            {"id": "a", "role": "primary", "mount": "teldrive-a", "rclone_remote": "a"},
            {"id": "c", "role": "backup", "rclone_remote": "c"},
            {"id": "d", "role": "backup", "rclone_remote": "d"},
        ]}))
        (self.storage / "upload" / ".immich").touch()
        pause = Path(self.mover.STORAGE_DRAIN)
        pause.parent.mkdir(parents=True, exist_ok=True)
        settings = {"telegramReplication": 1}
        engine = {"mover_settings": lambda: settings, "drives_needing_sign_in": lambda drives: ["a"]}
        with mock.patch.object(self.mover.runpy, "run_path", return_value=engine), \
                mock.patch.object(self.mover, "copy_backups", return_value=0) as backup:
            pause.touch()
            self.assertEqual(self.mover.main(backup_only=True), 0)
            backup.assert_not_called()
            pause.unlink()
            self.assertEqual(self.mover.main(backup_only=True), 0)
        backup.assert_called_once_with([], [("c", "c"), ("d", "d")], settings)

    def test_eligible_primaries_skip_missing_session_drives(self):
        active = [("a", "teldrive-a", "teldrive-a"), ("b", "teldrive-b", "teldrive-b")]
        backups = [("c", "teldrive-c"), ("d", "teldrive-d")]
        kept_active, kept_backups = self.mover.eligible_primaries(
            active, backups, ["teldrive-b", "teldrive-d"])
        self.assertEqual(kept_active, [("a", "teldrive-a", "teldrive-a")])
        self.assertEqual(kept_backups, [("c", "teldrive-c")])
        kept_active, kept_backups = self.mover.eligible_primaries(
            active, backups, ["teldrive-a", "teldrive-b", "teldrive-c", "teldrive-d"])
        self.assertEqual((kept_active, kept_backups), ([], []))

    def test_journal_retry_tied_to_unavailable_primary_stays_put(self):
        rel = "u/f.bin"
        src = self.storage / "upload" / rel
        src.parent.mkdir(parents=True)
        src.write_bytes(self.data)
        journal = {rel: ["teldrive-a", "teldrive-a"]}
        saved = []
        self.mover.move_pending(
            [(src, len(self.data))],
            [("b", "teldrive-b", "teldrive-b")], 1, 2, journal, {},
            lambda: saved.append(dict(journal)), lambda: None, catalog=None,
            configured_primaries=[("a", "teldrive-a", "teldrive-a"), ("b", "teldrive-b", "teldrive-b")])
        self.assertEqual(journal, {rel: ["teldrive-a", "teldrive-a"]})
        self.assertTrue(src.is_file() and not src.is_symlink())

    def test_retired_primary_journal_entry_is_reassigned_without_removing_original(self):
        rel = "u/f.bin"
        src = self.storage / "upload" / rel
        src.parent.mkdir(parents=True)
        src.write_bytes(self.data)
        journal = {rel: ["teldrive-a", "teldrive-a"]}
        calls = []

        def fake_move(src_path, rel_path, mount, remote, original, account_id=None, catalog=None):
            calls.append((rel_path, mount, remote, account_id))
            self.assertTrue(src_path.is_file() and not src_path.is_symlink())
            self.assertEqual(journal[rel_path], ["teldrive-b", "teldrive-b"])

        with mock.patch.object(self.mover, "move_verified", fake_move):
            self.mover.move_pending(
                [(src, len(self.data))],
                [("b", "teldrive-b", "teldrive-b")], 1, 2, journal, {},
                lambda: None, lambda: None, catalog=None,
                configured_primaries=[("b", "teldrive-b", "teldrive-b")])
        self.assertEqual(calls, [(rel, "teldrive-b", "teldrive-b", "b")])
        self.assertTrue(src.exists())

    def test_healthy_primary_continues_when_other_is_unavailable(self):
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
