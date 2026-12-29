import json
from pathlib import Path
import runpy
import sys
import tempfile
import unittest


MODULE = Path(__file__).resolve().parents[2] / "teldrive-module-zip"
sys.path.insert(0, str(MODULE))


class AccountIdentityTest(unittest.TestCase):
    def setUp(self):
        state = self.enterContext(tempfile.TemporaryDirectory())
        self.active = Path(state) / "accounts.json"
        self.a = {"id": "a", "role": "split", "telegram_username": "first", "mount": "teldrive-a"}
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
