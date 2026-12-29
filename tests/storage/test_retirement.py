import configparser
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "teldrive-module-zip"))


class RetirementTest(unittest.TestCase):
    def test_only_retired_mount_key_and_configuration_are_removed(self):
        from storage_retirement import cleanup_retired_accounts
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rclone.conf"
            path.write_text("[retired]\napi_key=old\n[active]\napi_key=keep\n[personal]\napi_key=keep-too\n")
            old = {"id": "a", "mount": "old-mount", "rclone_remote": "retired"}
            active = {"id": "b", "mount": "active-mount", "rclone_remote": "active"}
            calls = []
            def unmount(mount):
                calls.append(("unmount", mount))
            def revoke(account, key):
                calls.append(("revoke", account["id"], key))
            self.assertEqual(cleanup_retired_accounts([old, active], [active], path, unmount, revoke), [])
            self.assertEqual(calls, [("unmount", "old-mount"), ("revoke", "a", hashlib.sha256(b"old").hexdigest())])
            config = configparser.ConfigParser()
            config.read(path)
            self.assertEqual(set(config.sections()), {"active", "personal"})

    def test_failed_revocation_keeps_a_retry_record_without_the_key(self):
        from storage_retirement import cleanup_retired_accounts
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rclone.conf"
            path.write_text("[retired]\napi_key=old\n")
            old = {"id": "a", "rclone_remote": "retired"}
            def revoke(*args):
                raise OSError("Temporary server failure")
            pending = cleanup_retired_accounts([old], [], path, lambda _: None, revoke)
            self.assertEqual(pending[0]["id"], "a")
            self.assertIn("key_digest", pending[0])
            self.assertNotIn("api_key", pending[0])
            self.assertNotIn("api_key", path.read_text())
