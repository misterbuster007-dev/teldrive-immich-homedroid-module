import hashlib
import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from types import SimpleNamespace

MODULE = Path(__file__).resolve().parents[2] / "teldrive-module-zip"
sys.path.insert(0, str(MODULE))
from media_read_catalog import MediaCatalog


class StableRetirementTest(unittest.TestCase):
    def test_retirement_verifies_the_replacement_and_keeps_the_stable_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = {"id": "old", "role": "split", "mount": "old", "rclone_remote": "teldrive-old"}
            target = {"id": "new", "role": "split", "mount": "new", "rclone_remote": "teldrive-new"}
            target_file = root / "new" / "immich" / "upload" / "video.mp4"
            target_file.parent.mkdir(parents=True)
            target_file.write_bytes(b"clip")
            catalog = MediaCatalog(root / "media-catalog.sqlite")
            digest = hashlib.sha256(b"clip").hexdigest()
            catalog.put_primary("video.mp4", digest, 4, "old", "teldrive-old", "video.mp4", "4:1")
            script = runpy.run_path(str(MODULE / "layout-apply.py"))
            reconcile = script["reconcile_stable_links"]
            calls = []

            def rclone(args):
                calls.append(args)
                return SimpleNamespace(returncode=0, stdout=digest if args[0] == "hashsum" else "")

            namespace = reconcile.__globals__
            namespace.update(PLAN=False, STORAGE=str(root), STATE_DIR=str(root), remote_ok=lambda _: True,
                             remote_path_exists=lambda *_: True, rclone=rclone, log=lambda _: None,
                             verify_mounted_file=lambda *args: calls.append(args))
            self.assertEqual(reconcile(["video.mp4"], [source], [target], [], {}, set()), (0, {}))
            self.assertEqual([x["account"] for x in catalog.locations("video.mp4")], ["new", "old"])
            self.assertEqual([call[0] for call in calls[:2]], ["copyto", "hashsum"])
            self.assertEqual(calls[-1][-2:], (str(target_file), 4))

    def test_preview_counts_a_stable_original_on_the_unavailable_retired_split(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "upload").mkdir()
            (root / "upload" / "video.mp4").symlink_to("../.teldrive-stable/video.mp4")
            catalog = MediaCatalog(root / "media-catalog.sqlite")
            catalog.put_primary("video.mp4", hashlib.sha256(b"clip").hexdigest(), 4,
                                "old", "teldrive-old", "video.mp4", "4:1")
            retired = {"id": "old", "role": "split", "mount": "old", "rclone_remote": "teldrive-old"}
            active = {"id": "new", "role": "split", "mount": "new", "rclone_remote": "teldrive-new"}
            previous, draft = root / "prev.json", root / "draft.json"
            previous.write_text(json.dumps({"accounts": [retired, active]}))
            draft.write_text(json.dumps({"accounts": [active]}))
            script = runpy.run_path(str(MODULE / "layout-apply.py"))
            output = []
            script["main"].__globals__.update(
                PLAN=True, COMMIT=None, STORAGE=str(root), UPLOAD=str(root / "upload"),
                PREV=str(previous), ACCOUNTS=str(draft), TD_HOME=str(root), STATE_DIR=str(root),
                MISSING_ORIGINALS=str(root / "missing.json"), remote_ok=lambda remote: remote == "teldrive-new",
                log=output.append,
            )
            self.assertEqual(script["main"](), 0)
            self.assertIn('RETIREMENT_MISSING "video.mp4"', output)
            self.assertEqual((root / "upload" / "video.mp4").readlink().as_posix(), "../.teldrive-stable/video.mp4")
