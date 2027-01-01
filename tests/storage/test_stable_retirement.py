import hashlib
import json
import os
from pathlib import Path
import runpy
import socket
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[2] / "teldrive-module-zip"
sys.path.insert(0, str(MODULE))
from media_read_catalog import MediaCatalog


class StableRetirementTest(unittest.TestCase):
    def test_restore_refreshes_stale_postgres_password_only_after_authentication(self):
        with tempfile.TemporaryDirectory() as work:
            cache = Path(work) / "immich_db_pass.txt"
            cache.write_text("stale\n")
            restore = runpy.run_path(str(MODULE / "backup-engine.py"))["_restore_pg_password"]
            env = restore.__globals__
            attempted = []

            def authenticate(client, database, user, password, **kwargs):
                self.assertEqual((database, user), ("postgres", "postgres"))
                attempted.append(password)
                return (0 if password == "current" else 2, "", "")

            with patch.dict(env, {"TD_STATE": work, "IMMICH_PASS_FILE": str(cache),
                                  "_psql": authenticate, "_running_immich_passwords": lambda: iter(["stale", "wrong"])}):
                with self.assertRaisesRegex(RuntimeError, "Could not authenticate"):
                    restore(["psql"])
                self.assertEqual(cache.read_text(), "stale\n")
                env["_running_immich_passwords"] = lambda: iter(["current"])
                self.assertEqual(restore(["psql"]), "current")
                self.assertEqual(cache.read_text(), "current\n")
                self.assertEqual(cache.stat().st_mode & 0o777, 0o600)
                self.assertEqual(restore(["psql"]), "current")
            self.assertEqual(attempted, ["stale", "wrong", "stale", "current", "current"])

    def test_offline_lock_repair_preserves_both_homedroid_startup_files(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            image = root / "images" / "immich-postgres"
            socket_dir = image / "run" / "postgresql"
            socket_dir.mkdir(parents=True)
            data = root / "appdata" / "immich" / "postgres"
            data.mkdir(parents=True)
            (data / "PG_VERSION").write_text("14\n")
            original = "2147483647\n/var/lib/postgresql/data\n"
            locks = [data / "postmaster.pid", socket_dir / ".s.PGSQL.5432.lock"]
            for path in locks:
                path.write_text(original)
            repair = runpy.run_path(str(MODULE / "backup-engine.py"))["repair_homedroid_pg_locks"]
            env = repair.__globals__
            with patch.dict(env, {"_homedroid_force_stopped": lambda: False,
                                  "_postgres_process_present": lambda: False,
                                  "_homedroid_pg_listener_error": lambda _: None}):
                with self.assertRaisesRegex(RuntimeError, "Force-stop Homedroid"):
                    repair(str(image))
                env["_homedroid_force_stopped"] = lambda: True
                env["_postgres_process_present"] = lambda: True
                with self.assertRaisesRegex(RuntimeError, "still running"):
                    repair(str(image))
                env["_postgres_process_present"] = lambda: False
                env["_homedroid_pg_listener_error"] = lambda _: "TCP port is occupied"
                with self.assertRaisesRegex(RuntimeError, "port is occupied"):
                    repair(str(image))
                env["_homedroid_pg_listener_error"] = lambda _: None
                self.assertEqual([p.read_text() for p in locks], [original, original])
                with patch("builtins.print"):
                    preserved = repair(str(image))
                self.assertEqual([Path(p).read_text() for p in preserved], [original, original])
                self.assertEqual([p.name for p in map(Path, preserved)], [p.name for p in locks])
                self.assertTrue(all(not p.exists() for p in locks))
                self.assertEqual(repair(str(image)), [])
                self.assertEqual((data / "PG_VERSION").read_text(), "14\n")

    def test_large_final_delta_stays_in_background_even_for_one_file(self):
        worker = runpy.run_path(str(MODULE / "layout-apply.py"))
        self.assertTrue(worker["exceeds_final_gap"]([{"size": 2 * 1024**3}]))
        self.assertTrue(worker["exceeds_final_gap"]([{"size": 1}] * 101))
        self.assertFalse(worker["exceeds_final_gap"]([{"size": 1024}]))

    def test_regular_copy_catches_up_in_background_when_forwarding_is_disabled(self):
        forward = runpy.run_path(str(MODULE / "layout-apply.py"))["forward_missing_primary"]
        copies = []
        forward.__globals__["copy_remaining_primary"] = lambda old, target: copies.append((old, target))
        old, target = [{"rclone_remote": "a"}], {"rclone_remote": "b"}
        with patch("runpy.run_path", return_value={"mover_settings": lambda: {"telegramReplication": False}}):
            forward(old, target)
            self.assertEqual(copies, [])
            forward(old, target, allow_background_copy=True)
        self.assertEqual(copies, [(old, target)])

    def test_postgres_diagnosis_leaves_locks_when_tcp_port_is_occupied(self):
        with tempfile.TemporaryDirectory() as work, socket.socket() as listener:
            root = Path(work)
            image = root / "images" / "immich"
            image.mkdir(parents=True)
            data = root / "appdata" / "immich" / "postgres"
            data.mkdir(parents=True)
            lock = data / "postmaster.pid"
            lock.write_text("2147483647\n")
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            check = runpy.run_path(str(MODULE / "backup-engine.py"))["homedroid_pg_startup_error"]
            check.__globals__["PG_PORT"] = str(listener.getsockname()[1])
            self.assertIn("Check which service owns the port", check(str(image)))
            listener.close()
            self.assertIn("Possible stale startup files", check(str(image)))
            with patch("socket.create_connection", side_effect=TimeoutError):
                self.assertIn("Could not determine whether TCP port", check(str(image)))
            self.assertEqual(lock.read_text(), "2147483647\n")

    def test_restore_normalizes_older_roles_without_changing_the_backup(self):
        source = {"layout": "custom", "accounts": [
            {"id": "a", "role": "split", "mount": "teldrive-a"},
            {"id": "b", "role": "backup"},
        ]}
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "accounts.json"
            original = json.dumps(source)
            path.write_text(original)
            engine = runpy.run_path(str(MODULE / "backup-engine.py"))
            restored = json.loads(engine["_restored_accounts_json"](path))
            source["accounts"][0]["role"] = "primary"
            self.assertEqual(restored, source)
            self.assertEqual(path.read_text(), original)

    def test_primary_coverage_rejects_missing_or_mismatched_split_files(self):
        script = runpy.run_path(str(MODULE / "layout-apply.py"))
        verify = script["verify_primary_coverage"]
        first = {"rclone_remote": "a"}
        second = {"rclone_remote": "b"}
        target = {"rclone_remote": "c"}

        def file(path, digest):
            return {"Path": path, "Size": 5, "Hashes": {"teldrive": digest}}

        inventories = {
            "a": [file("first.jpg", "first")],
            "b": [file("second.jpg", "second")],
            "c": [file("first.jpg", "first")],
        }

        def rclone(args, timeout):
            return SimpleNamespace(
                returncode=0, stdout=json.dumps(inventories[args[-1].split(":")[0]]),
            )

        verify.__globals__.update(rclone=rclone, log=lambda _: None)
        self.assertFalse(verify([first, second], target))
        inventories["c"].append(file("second.jpg", "same-size-different-file"))
        self.assertFalse(verify([first, second], target))
        inventories["c"][-1] = file("second.jpg", "second")
        self.assertTrue(verify([first, second], target))

    def test_preview_reports_promotion_gap_and_estimate_without_blocking(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = {"id": "c", "role": "primary", "mount": "teldrive-c", "rclone_remote": "teldrive-c"}
            new = {"id": "a", "role": "backup", "mount": "teldrive-a", "rclone_remote": "teldrive-a"}
            previous, draft = root / "prev.json", root / "draft.json"
            previous.write_text(json.dumps({"accounts": [old, new]}))
            draft.write_text(json.dumps({"accounts": [
                dict(old, role="backup"), dict(new, role="primary")]}))
            inventories = {
                "teldrive-c": [
                    {"Path": "first.jpg", "Size": 5, "Hashes": {"teldrive": "first"}},
                    {"Path": "second.jpg", "Size": 6, "Hashes": {"teldrive": "second"}},
                ],
                "teldrive-a": [
                    {"Path": "first.jpg", "Size": 5, "Hashes": {"teldrive": "first"}},
                ],
            }
            script = runpy.run_path(str(MODULE / "layout-apply.py"))
            output = []
            namespace = script["main"].__globals__
            namespace.update(
                PLAN=True, COMMIT=None, STORAGE=str(root), UPLOAD=str(root / "upload"),
                PREV=str(previous), ACCOUNTS=str(draft), TD_HOME=str(root), STATE_DIR=str(root),
                JOB_LOCKS=(str(root / "mover.lock"),), MISSING_ORIGINALS=str(root / "missing.json"),
                remote_ok=lambda _: True, log=output.append,
                rclone=lambda args, timeout=180: SimpleNamespace(
                    returncode=0, stdout=json.dumps(inventories[args[-1].split(":")[0]]), stderr=""),
            )
            self.assertEqual(script["main"](), 0)
            gap = next(json.loads(line.split("SWITCH_GAP ", 1)[1])
                       for line in output if "SWITCH_GAP " in line)
            self.assertEqual(gap, {"files": 1, "bytes": 6, "seconds": 16})
            self.assertFalse((root / "layout-switch-pause").exists())

            # The mover can add files after Preview. Apply must catch them up
            # under the pause before it changes the active account roles.
            inventories["teldrive-c"].append(
                {"Path": "arrived-after-preview.jpg", "Size": 7,
                 "Hashes": {"teldrive": "third"}})
            applying = Path(str(draft) + ".applying")
            applying.write_text(draft.read_text())
            copied = []

            def forward_missing(old_accounts, target):
                self.assertTrue((root / "layout-switch-pause").exists())
                self.assertEqual(json.loads(previous.read_text())["accounts"][0]["role"], "primary")
                source = inventories[old_accounts[0]["rclone_remote"]]
                destination = inventories[target["rclone_remote"]]
                copied.extend(row["Path"] for row in source if row not in destination)
                destination[:] = source

            namespace.update(PLAN=False, COMMIT=str(previous), RETIREMENTS=str(root / "retired.json"),
                             RCONF=str(root / "rclone.conf"), forward_missing_primary=forward_missing,
                             wait_for_storage_mounts=lambda *_: True)
            with patch.dict(os.environ, {"TD_LAYOUT_FINGERPRINT": hashlib.sha256(draft.read_bytes()).hexdigest()}):
                self.assertEqual(script["commit_layout"](), 0)
            self.assertEqual(copied, ["second.jpg", "arrived-after-preview.jpg"])
            self.assertEqual([a["role"] for a in json.loads(previous.read_text())["accounts"]],
                             ["backup", "primary"])
            self.assertFalse((root / "layout-switch-pause").exists())
            self.assertFalse(applying.exists())

    def test_retirement_verifies_the_replacement_and_keeps_the_stable_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = {"id": "old", "role": "primary", "mount": "old", "rclone_remote": "teldrive-old"}
            target = {"id": "new", "role": "primary", "mount": "new", "rclone_remote": "teldrive-new"}
            target_file = root / "new" / "immich" / "upload" / "video.mp4"
            target_file.parent.mkdir(parents=True)
            target_file.write_bytes(b"clip")
            catalog = MediaCatalog(root / "media-catalog.sqlite")
            digest = hashlib.sha256(b"clip").hexdigest()
            catalog.put_primary("video.mp4", digest, 4, "old", "teldrive-old", "video.mp4", "4:1")
            script = runpy.run_path(str(MODULE / "layout-apply.py"))
            reconcile = script["reconcile_stable_links"]
            calls = []

            def rclone(args, timeout=3600):
                calls.append(args)
                return SimpleNamespace(returncode=0, stdout=digest if args[0] == "hashsum" else "")

            namespace = reconcile.__globals__
            namespace.update(PLAN=False, STORAGE=str(root), STATE_DIR=str(root), remote_ok=lambda _: True,
                             remote_path_exists=lambda *_: True, rclone=rclone, log=lambda _: None,
                             verify_mounted_file=lambda *args: calls.append(args))
            self.assertEqual(reconcile(["video.mp4"], [source], [target], [], {}, set()), (0, {}))
            self.assertEqual([(x["account"], x["kind"]) for x in catalog.locations("video.mp4")],
                             [("new", "primary"), ("old", "replica")])
            self.assertEqual([call[0] for call in calls[:2]], ["copyto", "hashsum"])
            self.assertEqual(calls[-1][-2:], (str(target_file), 4))

            namespace.update(PLAN=True, remote_path_exists=lambda *_: self.fail("unexpected remote stat"))
            self.assertEqual(reconcile(["video.mp4"], [target], [source], [target], {}, set(),
                                       {"teldrive-new": {"video.mp4": (4, digest)}, "teldrive-old": {}}), (0, {}))

            catalog.put_primary("video.mp4", digest, 4, "old", "teldrive-old", "video.mp4", "4:1")
            calls.clear()
            namespace["PLAN"] = False
            inventory = {remote: {"video.mp4": (4, digest)} for remote in ("teldrive-old", "teldrive-new")}
            self.assertEqual(reconcile(["video.mp4"], [source], [target], [], {}, set(), inventory), (0, {}))
            self.assertEqual(calls[0], ["hashsum", "SHA-256", "teldrive-new:immich/upload/video.mp4", "--download"])
            self.assertEqual(len(calls), 2)
            catalog.put_primary("video.mp4", digest, 4, "old", "teldrive-old", "video.mp4", "4:1")
            namespace["rclone"] = lambda args, timeout=3600: SimpleNamespace(returncode=0, stdout="wrong-digest")
            self.assertEqual(reconcile(["video.mp4"], [source], [target], [], {}, set(), inventory), (1, {}))
            self.assertEqual(catalog.locations("video.mp4")[0]["account"], "old")

    def test_preview_counts_a_stable_original_on_the_unavailable_retired_primary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "upload").mkdir()
            (root / "upload" / "video.mp4").symlink_to("../.teldrive-stable/video.mp4")
            catalog = MediaCatalog(root / "media-catalog.sqlite")
            catalog.put_primary("video.mp4", hashlib.sha256(b"clip").hexdigest(), 4,
                                "old", "teldrive-old", "video.mp4", "4:1")
            retired = {"id": "old", "role": "primary", "mount": "old", "rclone_remote": "teldrive-old"}
            active = {"id": "new", "role": "primary", "mount": "new", "rclone_remote": "teldrive-new"}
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


class PausedPrimarySwitchTest(unittest.TestCase):
    def test_paused_catch_up_keeps_old_primary_when_interrupted(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            old = {"id": "c", "role": "primary", "mount": "teldrive-c",
                   "rclone_remote": "teldrive-c"}
            new = {"id": "a", "role": "backup", "mount": "teldrive-a",
                   "rclone_remote": "teldrive-a"}
            active = root / "accounts.json"
            proposal = root / "layout-pending.json"
            active.write_text(json.dumps({"accounts": [old, new]}))
            proposal.write_text(json.dumps({"accounts": [
                dict(old, role="backup"), dict(new, role="primary")]}))
            applying = root / "layout-pending.json.applying"
            applying.write_text("1")

            script = runpy.run_path(str(MODULE / "layout-apply.py"))
            commit = script["commit_layout"]

            class _Locks:
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            seen = {}

            def fake_main():
                seen["paused_during_run"] = (root / "layout-switch-pause").exists()
                return 1

            namespace = commit.__globals__
            namespace.update(
                ACCOUNTS=str(proposal),
                PREV=str(active),
                COMMIT=str(active),
                TD_HOME=str(root),
                STATE_DIR=str(root),
                JOB_LOCKS=(str(root / "mover.lock"),),
                remote_ok=lambda _: True,
                log=lambda _: None,
                wait_for_job_locks=lambda paths, timeout: _Locks(),
                main=fake_main,
            )

            rc = commit()

            self.assertEqual(rc, 1)
            self.assertTrue(seen["paused_during_run"])
            self.assertFalse((root / "layout-switch-pause").exists())
            self.assertFalse(applying.exists())
            self.assertEqual(json.loads(active.read_text())["accounts"][0]["id"], "c")
            self.assertEqual(json.loads(active.read_text())["accounts"][0]["role"], "primary")
