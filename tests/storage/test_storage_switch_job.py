from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "teldrive-module-zip"))

import storage_switch_job as jobs
from media_read_catalog import MediaCatalog


class ConfirmedSwitchTest(unittest.TestCase):
    def test_worker_reuses_real_file_verification_after_process_exit(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            active, draft = root / "accounts.json", root / "layout-pending.json"
            source = {"id": "a", "role": "primary", "mount": "a", "rclone_remote": "a"}
            target = {"id": "b", "role": "backup", "mount": "b", "rclone_remote": "b"}
            active.write_text(json.dumps({"accounts": [source, target]}))
            draft.write_text(json.dumps({"accounts": [dict(source, role="backup"), dict(target, role="primary")]}))
            target_layout = draft.read_bytes()
            request = jobs.queue_switch(root, active, draft, [])
            payload = b"fixture video bytes"
            for mount in ("a", "b"):
                media = root / mount / "immich" / "upload" / "clip.mp4"
                media.parent.mkdir(parents=True)
                media.write_bytes(payload)
            stable = root / ".teldrive-stable"
            stable.mkdir(parents=True)
            upload = root / "upload"
            upload.mkdir()
            link = upload / "clip.mp4"
            link.symlink_to(stable / "clip.mp4")
            catalog = MediaCatalog(root / "media-catalog.sqlite")
            sha = hashlib.sha256(payload).hexdigest()
            catalog.put_primary("clip.mp4", sha, len(payload), "a", "a", "clip.mp4", f"{len(payload)}:1")
            child = """
import hashlib
import os
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace

module, root, phase = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
sys.path.insert(0, str(module))
resume = runpy.run_path(str(module / "layout-apply.py"))["resume_confirmed_switch"]
worker = resume.__globals__

def inventory(remote):
    data = (root / remote / "immich/upload/clip.mp4").read_bytes()
    return {"clip.mp4": (len(data), hashlib.blake2b(data).hexdigest())}

def rclone(args, **options):
    assert args[0] == "hashsum" and phase == "interrupt", args
    data = (root / "b/immich/upload/clip.mp4").read_bytes()
    return SimpleNamespace(returncode=0, stdout=hashlib.sha256(data).hexdigest())

worker.update(_remote_inventory=inventory, rclone=rclone, remote_ok=lambda _: True,
              wait_for_storage_mounts=lambda *_: True)
if phase == "interrupt":
    worker["main"] = lambda: os._exit(17)
raise SystemExit(resume())
"""
            command = [sys.executable, "-c", child, str(Path(jobs.__file__).parent), str(root)]
            env = dict(os.environ, TD_HOME=work, TD_STATE=work, TD_ACCOUNTS=str(active),
                       IMMICH_STORAGE=work)
            self.assertEqual(subprocess.run(command + ["interrupt"], env=env).returncode, 17)
            native = hashlib.blake2b(payload).hexdigest()
            saved = jobs.VerifiedCopies(root / "confirmed-switch-checkpoints.sqlite", request["job"])
            self.assertIn(("clip.mp4", len(payload), native, sha), saved.verified_identities())
            self.assertEqual(catalog.locations("clip.mp4")[0]["account"], "a")
            subprocess.run(command + ["resume"], env=env, check=True)
            self.assertEqual(active.read_bytes(), target_layout)
            self.assertEqual(catalog.locations("clip.mp4")[0]["account"], "b")
            self.assertEqual(link.readlink(), stable / "clip.mp4")
            self.assertFalse((root / "layout-switch-pause").exists())

    def test_abrupt_exit_is_recovered_by_a_new_process(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            active, draft = root / "accounts.json", root / "layout-pending.json"
            active.write_text("A")
            draft.write_text("B")
            jobs.queue_switch(root, active, draft, [])
            child = """
import os
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
import storage_switch_job as jobs
root = Path(sys.argv[2])
active, draft = root / "accounts.json", root / "layout-pending.json"
def apply(request):
    if sys.argv[3] == "interrupt":
        os._exit(17)
    os.replace(draft, active)
    return 0
raise SystemExit(jobs.run_switch(root, active, draft, apply))
"""
            command = [sys.executable, "-c", child, str(Path(jobs.__file__).parent), str(root)]
            self.assertEqual(subprocess.run(command + ["interrupt"]).returncode, 17)
            self.assertEqual(active.read_text(), "A")
            subprocess.run(command + ["resume"], check=True)
            self.assertEqual(active.read_text(), "B")
            self.assertEqual(jobs.read_state(root / jobs.STATUS)["phase"], "done")

    def test_large_checkpoint_reopens_and_rejects_changed_identity(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "checkpoints.sqlite"
            first = jobs.VerifiedCopies(path, "approved")
            first.record("sample.mp4", 17, "remote hash", "expected sha")
            with closing(sqlite3.connect(path)) as db, db:
                db.executemany("INSERT INTO verified VALUES (?, ?, ?, ?, ?)",
                               (("approved", f"{i}.jpg", 5, "old hash", "expected")
                                for i in range(50000)))
            after_reboot = jobs.VerifiedCopies(path, "approved")
            self.assertTrue(after_reboot.contains("sample.mp4", 17, "remote hash", "expected sha"))
            self.assertTrue(after_reboot.contains("49999.jpg", 5, "old hash", "expected"))
            self.assertFalse(after_reboot.contains("49999.jpg", 5, "changed hash", "expected"))
            self.assertFalse(after_reboot.contains("49999.jpg", 5, "old hash", "changed expectation"))
            self.assertFalse(jobs.VerifiedCopies(path, "another approval").contains(
                "49999.jpg", 5, "old hash", "expected"))
            verified = after_reboot.verified_identities()
            self.assertEqual(len(verified), 50001)
            self.assertIn(("49999.jpg", 5, "old hash", "expected"), verified)
            self.assertNotIn(("49999.jpg", 5, "changed hash", "expected"), verified)
            self.assertFalse(jobs.VerifiedCopies(path, "another approval").verified_identities())

    def test_restart_after_commit_does_not_apply_again(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            active, draft = root / "accounts.json", root / "layout-pending.json"
            active.write_text("A")
            draft.write_text("B")
            jobs.queue_switch(root, active, draft, [])

            def interrupted(request):
                os.replace(draft, active)
                raise InterruptedError()

            with self.assertRaises(InterruptedError):
                jobs.run_switch(root, active, draft, interrupted)
            self.assertEqual(jobs.run_switch(root, active, draft, lambda _: self.fail("applied twice")), 0)
            self.assertEqual(jobs.read_state(root / jobs.STATUS)["phase"], "done")

    def test_restart_before_commit_uses_same_approval(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            active, draft = root / "accounts.json", root / "layout-pending.json"
            active.write_text("A")
            draft.write_text("B")
            request = jobs.queue_switch(root, active, draft, ["approved.mp4"])

            def interrupted(_):
                raise InterruptedError()

            with self.assertRaises(InterruptedError):
                jobs.run_switch(root, active, draft, interrupted)
            self.assertEqual(active.read_text(), "A")

            def apply(approved):
                self.assertEqual(approved, request)
                os.replace(draft, active)
                return 0

            self.assertEqual(jobs.run_switch(root, active, draft, apply), 0)
            self.assertEqual(active.read_text(), "B")

    def test_editing_confirmed_draft_blocks_reboot_resume(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            active, draft = root / "accounts.json", root / "layout-pending.json"
            active.write_text("A")
            draft.write_text("B")
            jobs.queue_switch(root, active, draft, [])
            draft.write_text("C")
            self.assertEqual(jobs.run_switch(root, active, draft, lambda _: self.fail("unapproved draft ran")), 1)
            self.assertEqual(active.read_text(), "A")
