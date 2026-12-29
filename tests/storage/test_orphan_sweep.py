import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest

MODULE = Path(__file__).resolve().parents[2] / "teldrive-module-zip"
sys.path.insert(0, str(MODULE))

from media_read_catalog import MediaCatalog


class OrphanSweepTest(unittest.TestCase):
    def test_stable_link_and_catalog_protect_files_even_with_unavailable_primary(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        base = Path(tmp)
        home = base / "home"
        state = home / ".state"
        storage = base / "storage"
        upload = storage / "upload"
        state.mkdir(parents=True)
        upload.mkdir(parents=True)
        (storage / ".teldrive-stable" / "u").mkdir(parents=True)
        (storage / "teldrive-a").mkdir()

        rel = "u/f.bin"
        link = upload / rel
        link.parent.mkdir(parents=True)
        link.symlink_to(os.path.relpath(storage / ".teldrive-stable" / rel, link.parent))
        data = b"protected file"
        catalog = MediaCatalog(state / "media-catalog.sqlite")
        catalog.put_primary(rel, hashlib.sha256(data).hexdigest(), len(data),
                            "acc-a", "teldrive-a", rel, "13:1")
        # Simulate the primary split drive being unavailable: no split refs,
        # only the stable link and the catalog entry protect the file.

        (home / "accounts.json").write_text(json.dumps({"accounts": [
            {"id": "acc-a", "role": "split", "mount": "teldrive-a",
             "rclone_remote": "teldrive-a"}]}))
        mounts = base / "mounts"
        mounts.write_text(f"rclone {storage / 'teldrive-a'} fuse.rclone rw 0 0\n")

        calls = base / "rclone.calls"
        fake = base / "rclone"
        listing = [
            {"Path": rel, "Size": len(data), "ModTime": "2020-01-01T00:00:00Z", "ID": "1"},
            {"Path": "u/orphan.bin", "Size": 4, "ModTime": "2020-01-01T00:00:00Z", "ID": "2"},
        ]
        fake.write_text("#!/bin/sh\n"
                        "echo \"$@\" >> " + str(calls) + "\n"
                        "case \"$*\" in\n"
                        "*lsjson*) cat <<'JSON'\n" + json.dumps(listing) + "\nJSON\n"
                        " ;;\n"
                        "esac\n"
                        "exit 0\n")
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        env = dict(os.environ,
                   TD_HOME=str(home), TD_STATE=str(state), TD_STORAGE=str(storage),
                   TD_ACCOUNTS=str(home / "accounts.json"),
                   TD_RCLONE=str(fake), TD_RCONF=str(home / "rclone.conf"),
                   TD_PY=sys.executable,
                   TD_SWEEP_STAMP=str(home / "sweep.stamp"),
                   TD_SWEEP_MOUNTS_FILE=str(mounts),
                   TD_SWEEP_MAX_AGE="604800")
        script = MODULE / "immich-teldrive-orphan-sweep.sh"
        first = subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True,
                               timeout=30)
        self.assertEqual(first.returncode, 0, first.stderr)
        # First pass records candidates; second pass performs confirmed deletions.
        (home / "sweep.stamp").unlink()
        second = subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True,
                                timeout=30)
        self.assertEqual(second.returncode, 0, second.stderr)
        deletions = [line for line in calls.read_text().splitlines() if "deletefile" in line]
        self.assertEqual(len(deletions), 1, calls.read_text())
        self.assertIn("u/orphan.bin", deletions[0])
        self.assertNotIn(rel, deletions[0])


if __name__ == "__main__":
    unittest.main()
