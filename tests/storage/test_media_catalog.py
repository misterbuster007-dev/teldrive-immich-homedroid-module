import hashlib
import http.client
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

MODULE = Path(__file__).resolve().parents[2] / "teldrive-module-zip"
sys.path.insert(0, str(MODULE))

from media_read_catalog import (CatalogError, MediaCatalog, MediaReadService, ReadError,
                           version_for_stat)
import media_read_mount
import media_read_server


def write_file(root, rel, data, mtime_ns=1_700_000_000_000_000_000):
    path = Path(root) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, ns=(mtime_ns, mtime_ns))
    return path, version_for_stat(os.stat(path))


class MediaCatalogTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.base = Path(tmp)
        self.catalog_path = self.base / "media-catalog.sqlite"
        self.catalog = MediaCatalog(self.catalog_path)
        self.root_a = self.base / "root-a"
        self.root_b = self.base / "root-b"
        self.root_c = self.base / "root-c"
        for root in (self.root_a, self.root_b, self.root_c):
            root.mkdir()
        self.data = hashlib.shake_256(b"primary").digest(300_000)
        self.sha = hashlib.sha256(self.data).hexdigest()

    def add_primary(self, rel="u/f.bin", data=None):
        data = self.data if data is None else data
        _path, version = write_file(self.root_a, rel, data)
        self.catalog.put_primary(rel, hashlib.sha256(data).hexdigest(), len(data),
                                 "acc-a", "teldrive-a", rel, version)
        return version

    def add_replica(self, account, root, rel="u/f.bin", data=None):
        data = self.data if data is None else data
        _path, version = write_file(root, rel, data)
        self.catalog.put_replica(rel, hashlib.sha256(data).hexdigest(), len(data),
                                 account, "teldrive-" + account, rel, version)
        return version

    def service(self, **kwargs):
        return MediaReadService(self.catalog, {"acc-a": str(self.root_a),
                                               "acc-b": str(self.root_b),
                                               "acc-c": str(self.root_c)}, **kwargs)

    def test_replica_must_match_original_content(self):
        self.add_primary()
        wrong = b"z" * len(self.data)
        with self.assertRaises(CatalogError):
            self.catalog.put_replica("u/f.bin", hashlib.sha256(wrong).hexdigest(),
                                     len(wrong), "acc-b", "teldrive-b", "u/f.bin", "1:1")
        self.assertEqual([row["account"] for row in self.catalog.locations("u/f.bin")], ["acc-a"])

    def test_replica_needs_primary(self):
        with self.assertRaises(CatalogError):
            self.catalog.put_replica("u/missing.bin", self.sha, len(self.data),
                                     "acc-b", "teldrive-b", "u/missing.bin", "1:1")

    def test_primary_identity_cannot_change(self):
        self.add_primary()
        other = b"q" * len(self.data)
        with self.assertRaises(CatalogError):
            self.catalog.put_primary("u/f.bin", hashlib.sha256(other).hexdigest(),
                                     len(other), "acc-a", "teldrive-a", "u/f.bin", "1:1")

    def test_stale_version_falls_back_to_replica(self):
        self.add_primary()
        self.add_replica("acc-b", self.root_b)
        # Primary file is replaced with different bytes and a new version.
        primary = self.root_a / "u/f.bin"
        primary.write_bytes(b"x" * len(self.data))
        os.utime(primary, ns=(1_800_000_000_000_000_000, 1_800_000_000_000_000_000))
        service = self.service()
        self.assertEqual(service.read_range("u/f.bin", 1000, 64), self.data[1000:1064])

    def test_primary_failure_after_open_reads_replica_at_offset(self):
        self.add_primary()
        self.add_replica("acc-b", self.root_b)
        service = self.service()
        self.assertEqual(service.read_range("u/f.bin", 0, 128), self.data[:128])
        (self.root_a / "u/f.bin").unlink()
        self.assertEqual(service.read_range("u/f.bin", 250_000, 4096),
                         self.data[250_000:254_096])

    def test_two_backups_only_one_readable(self):
        self.add_primary()
        self.add_replica("acc-b", self.root_b)
        self.add_replica("acc-c", self.root_c)
        (self.root_a / "u/f.bin").unlink()
        (self.root_b / "u/f.bin").unlink()
        service = self.service()
        self.assertEqual(service.read_range("u/f.bin", 1234, 99), self.data[1234:1333])

    def test_both_sources_missing_reports_bounded_error(self):
        self.add_primary()
        self.add_replica("acc-b", self.root_b)
        (self.root_a / "u/f.bin").unlink()
        (self.root_b / "u/f.bin").unlink()
        started = time.monotonic()
        with self.assertRaises(ReadError) as caught:
            self.service(timeout=0.5).read_range("u/f.bin", 0, 10)
        self.assertLess(time.monotonic() - started, 2)
        message = str(caught.exception)
        self.assertIn("acc-a", message)
        self.assertIn("acc-b", message)

    def test_hung_primary_does_not_consume_backup_read_budget(self):
        self.add_primary()
        self.add_replica("acc-b", self.root_b)
        service = self.service(timeout=0.25)
        original = service._read_location
        entered = threading.Event()
        release = threading.Event()
        def held_read(path, location, offset, length):
            if location["account"] == "acc-a":
                entered.set()
                release.wait(2)
            return original(path, location, offset, length)
        service._read_location = held_read
        started = time.monotonic()
        try:
            self.assertEqual(service.read_range("u/f.bin", 250_000, 10), self.data[250_000:250_010])
            self.assertTrue(entered.is_set())
            self.assertLess(time.monotonic() - started, 0.6)
        finally:
            release.set()

    def test_concurrent_reads_return_identical_ranges(self):
        self.add_primary()
        self.add_replica("acc-b", self.root_b)
        service = self.service()
        expected = [(offset, self.data[offset:offset + 4096])
                    for offset in (0, 1000, 100_000, 250_000)]
        errors = []

        def worker(offset, wanted):
            try:
                for _ in range(20):
                    if service.read_range("u/f.bin", offset, len(wanted)) != wanted:
                        errors.append(offset)
                        return
            except Exception as error:  # noqa: BLE001
                errors.append(repr(error))

        threads = [threading.Thread(target=worker, args=item) for item in expected]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])

    def test_unknown_file_and_bad_path_fail(self):
        with self.assertRaises(ReadError):
            self.service().read_range("u/none.bin", 0, 1)
        with self.assertRaises(ReadError):
            self.service().read_range("../escape", 0, 1)
        with self.assertRaises(ReadError):
            self.service().read_range("u/f.bin", 0, 1)

    def test_export_import_roundtrip(self):
        self.add_primary()
        self.add_replica("acc-b", self.root_b)
        exported = self.catalog.export_data()
        second = MediaCatalog(self.base / "copy.sqlite")
        self.assertEqual(second.import_data(json.loads(json.dumps(exported))),
                         {"files": 1, "locations": 2})
        self.assertEqual(second.export_data(), exported)
        with self.assertRaises(CatalogError):
            second.import_data({"format": 1, "files": exported["files"], "locations": []} | {"format": 2})
        broken = json.loads(json.dumps(exported))
        broken["files"][0]["sha256"] = "bad"
        with self.assertRaises(CatalogError):
            second.import_data(broken)

    def test_http_range_server_serves_verified_fallback(self):
        rel = "u/f.bin"
        self.add_primary(rel)
        self.add_replica("acc-b", self.root_b, rel)
        server = media_read_server.make_server(
            str(self.catalog_path), {"acc-a": str(self.root_a), "acc-b": str(self.root_b)})
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        port = server.server_address[1]

        def request(method, path, headers=None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request(method, path, headers=headers or {})
                response = conn.getresponse()
                return response.status, response.headers, response.read()
            finally:
                conn.close()

        try:
            status, _headers, body = request("GET", "/")
            self.assertEqual(status, 200)
            self.assertIn("u/", body.decode())
            status, _headers, body = request("GET", "/u/")
            self.assertIn("f.bin", body.decode())
            status, headers, body = request("HEAD", "/u/f.bin")
            self.assertEqual(status, 200)
            self.assertEqual(int(headers.get("Content-Length")), len(self.data))
            self.assertEqual(headers.get("Accept-Ranges"), "bytes")
            self.assertEqual(body, b"")

            status, headers, body = request("GET", "/u/f.bin", {"Range": "bytes=10-19"})
            self.assertEqual(status, 206)
            self.assertEqual(headers.get("Content-Range"), f"bytes 10-19/{len(self.data)}")
            self.assertEqual(body, self.data[10:20])

            (self.root_a / rel).unlink()
            status, headers, body = request("GET", "/u/f.bin", {"Range": "bytes=100-199"})
            self.assertEqual(status, 206)
            self.assertEqual(body, self.data[100:200])

            (self.root_b / rel).unlink()
            status, _headers, _body = request("GET", "/u/f.bin", {"Range": "bytes=1-2"})
            self.assertEqual(status, 503)

            status, _headers, _body = request("GET", "/u/missing.bin")
            self.assertEqual(status, 404)
        finally:
            server.shutdown()
            server.server_close()


class StableMountTest(unittest.TestCase):
    def test_backup_mount_removes_only_empty_legacy_scaffolding(self):
        accounts = {"accounts": [
            {"id": "c", "role": "backup", "rclone_remote": "teldrive-c"},
            {"id": "d", "role": "backup", "rclone_remote": "teldrive-d"},
        ]}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = media_read_mount.StableManager(str(root), str(root), str(root), str(root / "accounts"))
            empty = root / ".stable-backups" / "c"
            occupied = root / ".stable-backups" / "d"
            for path in (empty, occupied):
                (path / "immich" / "upload").mkdir(parents=True)
            kept = occupied / "immich" / "upload" / "keep.txt"
            kept.write_text("original")
            with mock.patch.object(media_read_mount, "is_rclone_mount", return_value=False), \
                    mock.patch.object(media_read_mount.subprocess, "run", return_value=mock.Mock(returncode=1)):
                manager._ensure_backup_mounts(accounts)
            self.assertEqual(list(empty.iterdir()), [])
            self.assertEqual(kept.read_text(), "original")

    def test_existing_mount_with_old_server_port_is_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = media_read_mount.StableManager(str(root), str(root), str(root), str(root / "accounts"))
            (root / "media-read-mounted-port").write_text("1234")
            with mock.patch.object(media_read_mount, "is_rclone_mount", side_effect=[True, False, True]), \
                    mock.patch.object(media_read_mount, "_stop_mount") as stop, \
                    mock.patch.object(media_read_mount.subprocess, "run", return_value=mock.Mock(returncode=0)) as run:
                manager._ensure_stable_mount(5678)
            stop.assert_called_once_with(str(root / media_read_mount.STABLE_NAME))
            self.assertIn("http://127.0.0.1:5678/", run.call_args.args[0])
            self.assertEqual((root / "media-read-mounted-port").read_text(), "5678")

    def test_build_roots_maps_primaries_and_backups(self):
        accounts = {"accounts": [
            {"id": "a", "role": "primary", "mount": "teldrive-a", "rclone_remote": "teldrive-a"},
            {"id": "c", "role": "backup", "rclone_remote": "teldrive-c"},
        ]}
        roots = media_read_mount.build_roots(accounts, "/storage", "/home")
        self.assertEqual(roots["a"], "/storage/teldrive-a/immich/upload")
        self.assertEqual(roots["c"], "/home/.stable-backups/c/immich/upload")

    def test_stable_path_refuses_ordinary_nonempty_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = Path(tmp)
            (storage / media_read_mount.STABLE_NAME).mkdir()
            (storage / media_read_mount.STABLE_NAME / "file").write_text("x")
            manager = media_read_mount.StableManager(
                home=str(storage / "home"), state=str(storage / "state"),
                storage=str(storage), accounts_file=str(storage / "accounts.json"))
            with mock.patch.object(media_read_mount, "is_rclone_mount", return_value=False):
                with self.assertRaises(RuntimeError):
                    manager._ensure_stable_mount(1234)

    def test_empty_ordinary_directory_fails_if_mount_does_not_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = Path(tmp)
            (storage / media_read_mount.STABLE_NAME).mkdir()
            manager = media_read_mount.StableManager(
                home=str(storage / "home"), state=str(storage / "state"),
                storage=str(storage), accounts_file=str(storage / "accounts.json"),
                rclone="/bin/false")
            with mock.patch.object(media_read_mount, "is_rclone_mount", return_value=False):
                with self.assertRaises(RuntimeError):
                    manager._ensure_stable_mount(1234)

    def test_server_process_writes_port_file_and_serves(self):
        import subprocess
        import sys as _sys
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "root-a"
            source.mkdir()
            data = b"server start check"
            rel = "u/f.bin"
            _file_path, version = write_file(source, rel, data)
            catalog = MediaCatalog(root / "cat.sqlite")
            catalog.put_primary(rel, hashlib.sha256(data).hexdigest(), len(data),
                                "acc-a", "teldrive-a", rel, version)
            roots_file = root / "roots.json"
            roots_file.write_text(json.dumps({"acc-a": str(source)}))
            port_file = root / "port"
            process = subprocess.Popen(
                [_sys.executable, str(MODULE / "media_read_server.py"),
                 "--catalog", str(root / "cat.sqlite"), "--roots", str(roots_file),
                 "--port-file", str(port_file)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                for _ in range(100):
                    if port_file.exists() and port_file.read_text().strip():
                        break
                    time.sleep(0.05)
                else:
                    self.fail("The server did not write its port file")
                port = int(port_file.read_text())
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/" + rel, headers={"Range": "bytes=0-5"})
                response = conn.getresponse()
                self.assertEqual(response.status, 206)
                self.assertEqual(response.read(), data[:6])
                conn.close()
            finally:
                process.terminate()
                process.wait(timeout=5)

    def test_readable_as_immich_checks_size(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "file"
            path.write_bytes(b"hello")
            self.assertTrue(media_read_mount.readable_as_immich(str(path), 5))
            self.assertFalse(media_read_mount.readable_as_immich(str(path), 4))
            self.assertFalse(media_read_mount.readable_as_immich(str(path) + ".missing", 5))


if __name__ == "__main__":
    unittest.main()
