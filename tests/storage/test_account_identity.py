import hashlib
import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest import mock
from types import SimpleNamespace


MODULE = Path(__file__).resolve().parents[2] / "teldrive-module-zip"
sys.path.insert(0, str(MODULE))


class AccountIdentityTest(unittest.TestCase):
    def setUp(self):
        state = self.enterContext(tempfile.TemporaryDirectory())
        self.active = Path(state) / "accounts.json"
        self.a = {"id": "a", "role": "primary", "telegram_username": "first", "mount": "teldrive-a"}
        self.c = {"id": "c", "role": "backup", "telegram_username": "retired", "rclone_remote": "teldrive-c"}
        self.active.write_text(json.dumps({"accounts": [self.a, self.c]}))
        wizard = runpy.run_path(str(MODULE / "wizard-server.py"))
        self.save = wizard["save_layout_draft"]
        self.save.__globals__.update(ACCOUNTS_FILE=str(self.active), TD_STATE=state,
                                     config_exists=lambda: True, update_allowed_users=lambda _: ([], None, False))

    def test_new_row_does_not_inherit_removed_accounts_connection(self):
        code, result = self.save({"accounts": [self.a, {"role": "backup", "telegram_username": "second"},
                                               {"role": "backup", "telegram_username": "replacement"}]})
        self.assertEqual(code, 200, result)
        new = result["accounts"][2]
        self.assertNotEqual(new["rclone_remote"], "teldrive-c")
        self.assertEqual(json.loads(self.active.read_text())["accounts"], [self.a, self.c])
        code, saved = self.save({"accounts": result["accounts"]})
        self.assertEqual(code, 200, saved)
        self.assertEqual(saved["accounts"][2]["rclone_remote"], new["rclone_remote"])

    def test_connected_account_cannot_be_renamed_into_another_identity(self):
        code, _ = self.save({"accounts": [self.a, dict(self.c, telegram_username="replacement")]})
        self.assertEqual(code, 400)

    def test_new_and_single_primary_layouts_cannot_add_a_second_primary(self):
        wizard = self.save.__globals__
        wizard["STATE"] = {}
        second = {"role": "primary", "telegram_username": "second"}
        self.active.write_text(json.dumps({"accounts": []}))
        self.assertEqual(self.save({"accounts": [self.a, second]})[0], 400)
        self.active.write_text(json.dumps({"accounts": [self.a, self.c]}))
        self.assertEqual(wizard["begin_storage_connection"](second)[0], 400)
        self.assertEqual(self.save({"accounts": [self.a, self.c, second]})[0], 400)
        self.assertEqual(wizard["begin_storage_connection"](dict(second, replaceId="a"))[0], 200)

    def test_layout_can_review_a_switch_to_one_primary(self):
        second = {"id": "b", "role": "primary", "telegram_username": "second", "mount": "teldrive-b"}
        self.active.write_text(json.dumps({"accounts": [self.a, second, self.c]}))
        self.assertEqual(self.save({"accounts": [self.a, second, self.c]})[0], 200)
        code, result = self.save({"accounts": [dict(self.a, role="backup"), dict(second, role="backup"),
                                               dict(self.c, role="primary")]})
        self.assertEqual(code, 200, result)
        self.assertEqual([a["role"] for a in result["accounts"]], ["backup", "backup", "primary"])

    def test_confirmed_promotion_releases_interrupted_pause_and_resumes(self):
        wizard = self.save.__globals__
        state = self.active.parent
        code, result = self.save({"accounts": [dict(self.a, role="backup"), dict(self.c, role="primary")]})
        self.assertEqual(code, 200, result)
        draft = state / "layout-pending.json"
        original, target = self.active.read_bytes(), draft.read_bytes()
        preview = state / "preview.log"
        preview.write_text("")
        wizard.update(handle_precheck=lambda: (200, {"ok": True}),
                      connection_identity_issue=lambda _: None,
                      LAYOUT_APPLY_CANDIDATES=[str(MODULE / "layout-apply.py")],
                      APPLY_JOB={"proc": SimpleNamespace(poll=lambda: 0), "plan": True,
                                 "fingerprint": hashlib.sha256(target).hexdigest(), "log": str(preview)})
        code, result = wizard["start_layout_job"]({})
        self.assertEqual(code, 200, result)
        self.assertTrue(result["started"])
        self.assertEqual(self.active.read_bytes(), original)
        self.assertTrue(wizard["confirmed_switch_pending"]())

        marker, pause = state / "layout-pending.json.applying", state / "layout-switch-pause"
        marker.write_bytes(target)
        pause.touch()

        def verify_background(previous, proposed, checkpoint):
            self.assertFalse(marker.exists())
            self.assertFalse(pause.exists())
            self.assertEqual(self.active.read_bytes(), original)
            checkpoint.record("photo.jpg", 5, "native", "sha")
            return 0

        def commit():
            self.assertTrue(pause.exists())
            self.assertTrue(marker.exists())
            self.assertTrue(worker["SWITCH_CHECKPOINT"].contains("photo.jpg", 5, "native", "sha"))
            os.replace(draft, self.active)
            marker.unlink()
            return 0

        with mock.patch.dict(os.environ, {"TD_HOME": str(state), "TD_STATE": str(state),
                                         "TD_ACCOUNTS": str(self.active)}):
            resume = runpy.run_path(str(MODULE / "layout-apply.py"))["resume_confirmed_switch"]
            worker = resume.__globals__
            worker.update(prepare_confirmed_switch=verify_background, main=commit)
            self.assertEqual(resume(), 0)
        self.assertFalse(pause.exists())
        self.assertFalse(wizard["confirmed_switch_pending"]())
        self.assertEqual(self.active.read_bytes(), target)

    def test_connection_listing_cannot_hide_the_wrong_key_owner(self):
        wizard = self.save.__globals__
        config = self.active.with_name("rclone.conf")
        config.write_text("[teldrive-c]\napi_key = fixture-key\n")
        wizard.update(RCLONE_CONF=str(config), backup_engine_path=lambda: None,
                      http_json=lambda *args, **kwargs: (200, {"username": "different"}),
                      rclone_bin=lambda: sys.executable)
        code, result = wizard["handle_check_connection"]({"accountId": "c"})
        self.assertEqual(code, 200)
        self.assertFalse(result["ok"])
        self.assertIn("different Telegram account", result["error"])

    def test_preview_refuses_stale_key_before_starting_any_layout_job(self):
        wizard = self.save.__globals__
        code, result = self.save({"accounts": [self.a, self.c]})
        self.assertEqual(code, 200, result)
        config = self.active.with_name("rclone.conf")
        config.write_text("[teldrive-a]\napi_key = fixture-a\n[teldrive-c]\napi_key = fixture-c\n")
        wizard.update(RCLONE_CONF=str(config), APPLY_JOB={}, handle_precheck=lambda: (200, {"ok": True}),
                      LAYOUT_APPLY_CANDIDATES=[str(MODULE / "layout-apply.py")])
        def key_owner(method, path, *, headers, timeout):
            self.assertEqual((method, path), ("GET", "/v1/me"))
            return 200, {"username": "first" if headers["X-API-Key"] == "fixture-a" else "different"}
        wizard["http_json"] = key_owner
        code, result = wizard["start_layout_job"]({"plan": True})
        self.assertEqual(code, 409, result)
        self.assertIn("different Telegram account", result["error"])
        self.assertEqual(wizard["APPLY_JOB"], {})

    def test_account_connection_does_not_save_layout_until_key_is_ready(self):
        wizard = self.save.__globals__
        wizard["STATE"] = {}
        before = self.active.read_bytes()
        code, result = wizard["begin_storage_connection"](
            {"role": "backup", "telegram_username": "newbackup", "replaceId": "c"})
        self.assertEqual(code, 200, result)
        path = self.active.with_name("layout-pending.json")
        self.assertFalse(path.exists())
        self.assertEqual(self.active.read_bytes(), before)
        pending = result["account"]
        self.assertNotEqual(pending["rclone_remote"], "teldrive-c")
        self.assertEqual(wizard["find_account"](pending["id"]), pending)
        self.assertEqual(wizard["finish_storage_connection"](pending)[0], 200)
        self.assertEqual(self.active.read_bytes(), before)
        self.assertEqual(json.loads(path.read_text())["accounts"][1]["id"], pending["id"])
        self.assertNotIn("connectingAccount", wizard["STATE"])

    def test_cancel_review_leaves_active_account_in_place(self):
        wizard = self.save.__globals__
        wizard.update(STATE={}, APPLY_JOB={})
        before = self.active.read_bytes()
        self.assertEqual(self.save({"accounts": [self.a]})[0], 200)
        pending = self.active.with_name("layout-pending.json")
        self.assertTrue(pending.exists())
        self.assertEqual(wizard["handle_discard_layout"]()[0], 200)
        self.assertFalse(pending.exists())
        self.assertEqual(self.active.read_bytes(), before)

    def test_reconnect_only_rotates_a_rejected_or_missing_key(self):
        wizard = self.save.__globals__
        wizard.update(STATE={"access_token": "fixture", "pendingAccountId": "c"})
        repaired = []
        wizard["handle_create_remote"] = lambda body: (
            repaired.append(body["accountId"]) or (200, {"verified": True, "remote": "teldrive-c"}))
        wizard["http_json"] = lambda *a, **k: (200, {"userId": 10, "username": "retired"})
        for state in ("ready", "unavailable", "needs_key"):
            wizard["storage_key_health"] = lambda account: (state, "fixture error")
            code, result = wizard["refresh_me"](auto_create=True, session_only=True)
            self.assertEqual(code, 200)
            if state == "ready":
                self.assertEqual(result["preservedRemote"], "teldrive-c")
            elif state == "unavailable":
                self.assertIn("autoRemoteError", result)
            else:
                self.assertEqual(result["autoRemote"], "teldrive-c")
        self.assertEqual(repaired, ["c"])

    def test_failed_key_probe_keeps_saved_config_and_revokes_candidate(self):
        wizard = self.save.__globals__
        config = self.active.with_name("rclone.conf")
        original = "[teldrive-c]\ntype = teldrive\napi_key = fixture-old\nchunk_size = 512Mi\n"
        config.write_text(original)
        requests = []

        def request(method, path, **kwargs):
            requests.append((method, path))
            return (201, {"secret": "fixture-new", "id": "candidate"}) if method == "POST" else (204, {})

        wizard.update(RCLONE_CONF=str(config), STATE_DIR=str(config.parent), http_json=request,
                      STATE={"access_token": "fixture", "user": {"accountId": "c"}})
        with mock.patch.object(wizard["subprocess"], "run", return_value=mock.Mock(returncode=1)):
            code, result = wizard["handle_create_remote"]({"accountId": "c"})
        self.assertEqual(code, 400)
        self.assertFalse(result["verified"])
        self.assertEqual(config.read_text(), original)
        self.assertIn(("DELETE", "/v1/api-keys/candidate"), requests)

    def test_replacing_configured_key_keeps_other_remote_options(self):
        wizard = self.save.__globals__
        config = self.active.with_name("rclone.conf")
        config.write_text("[teldrive-c]\napi_key = fixture-old\nchunk_size = 512Mi\n\n"
                          "[teldrive-a]\napi_key = fixture-other\n")
        wizard["RCLONE_CONF"] = str(config)
        self.assertIsNone(wizard["_write_rclone_remote"]("teldrive-c", "fixture-new"))
        self.assertIn("api_key = fixture-new\nchunk_size = 512Mi", config.read_text())
        self.assertIn("[teldrive-a]\napi_key = fixture-other", config.read_text())
