import tempfile
from pathlib import Path
import os
import sys
import unittest

MODULE = Path(__file__).resolve().parents[2] / "teldrive-module-zip"
sys.path.insert(0, str(MODULE))

import storage_progress


class StorageProgressTest(unittest.TestCase):
    def test_summarize_reports_backup_coverage_and_missing_size(self):
        accounts = [
            {"id": "c", "role": "primary"},
            {"id": "a", "role": "backup"},
            {"id": "b", "role": "backup"},
        ]
        files = {
            "c": {"one.jpg": 10, "two.jpg": 20, "three.jpg": 30},
            "a": {"one.jpg": 10, "two.jpg": 20},
            "b": {"one.jpg": 10, "three.jpg": 31},
        }
        result = storage_progress.summarize(accounts, files, {"files": 2, "bytes": 7})
        self.assertEqual(result["primary"], {"files": 3, "bytes": 60})
        self.assertEqual(result["local"], {"files": 2, "bytes": 7})
        self.assertEqual(result["accounts"]["a"]["coveredFiles"], 2)
        self.assertEqual(result["accounts"]["a"]["missingFiles"], 1)
        self.assertEqual(result["accounts"]["a"]["missingBytes"], 30)
        self.assertEqual(result["accounts"]["a"]["percent"], 66.7)
        self.assertEqual(result["accounts"]["b"]["coveredFiles"], 1)
        self.assertEqual(result["accounts"]["b"]["missingBytes"], 50)

    def test_load_returns_stale_cache_and_refreshes_in_background(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "storage-progress.json"
            stale = {"ts": 1, "primary": {"files": 2, "bytes": 8}, "accounts": {}, "local": None}
            cache.write_text(__import__("json").dumps(stale))
            calls = []
            original_compute = storage_progress.compute
            original_save = storage_progress._save
            started = __import__("threading").Event()
            release = __import__("threading").Event()

            def slow_compute(*args):
                calls.append(args)
                started.set()
                release.wait(2)
                return dict(stale, ts=999)

            def fake_save(state_dir, result):
                cache.write_text(__import__("json").dumps(result))

            storage_progress.compute = slow_compute
            storage_progress._save = fake_save
            try:
                result = storage_progress.load([], "cfg", "rclone", tmp, tmp, "engine")
                self.assertEqual(result, stale)
                self.assertTrue(started.wait(2))
                release.set()
            finally:
                storage_progress.compute = original_compute
                storage_progress._save = original_save
                deadline = __import__("time").time() + 2
                while storage_progress._REFRESHING and __import__("time").time() < deadline:
                    __import__("time").sleep(0.01)
            self.assertEqual(len(calls), 1)

    def test_local_upload_queue_counts_only_real_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            upload = Path(tmp) / "upload"
            sub = upload / "user" / "file"
            sub.mkdir(parents=True)
            (sub / "photo.jpg").write_bytes(b"1234")
            (upload / ".immich").write_bytes(b"")
            os.symlink(sub / "photo.jpg", upload / "linked.jpg")
            self.assertEqual(storage_progress.local_upload_queue(tmp),
                             {"files": 1, "bytes": 4})


if __name__ == "__main__":
    unittest.main()
