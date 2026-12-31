import json
import io
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "teldrive-module-zip"))

import telegram_replication as replication


class TelegramReplicationTest(unittest.TestCase):
    source = -10012345
    destination = -10067890

    def test_retry_after_applies_across_destinations_without_replaying(self):
        def limited(method, token, params, timeout):
            if method == "forwardMessages":
                body = io.BytesIO(b'{"parameters":{"retry_after":37}}')
                raise urllib.error.HTTPError("https://example.invalid", 429, "", {}, body)
            return self.request(method, token, params, timeout)

        with tempfile.TemporaryDirectory() as work:
            journal = str(Path(work) / "receipts.sqlite")
            with patch.object(replication.time, "time", return_value=1000):
                with self.assertRaisesRegex(replication.ForwardCooldown, "retry_after: wait 37"):
                    replication.forward_with_receipt(journal, self.source, self.destination,
                                                     [10, 12], request=limited)
            with patch.object(replication.time, "time", return_value=1010):
                with self.assertRaisesRegex(replication.ForwardCooldown, "cooldown: wait"):
                    replication.forward_with_receipt(journal, self.source, -10067891, [10, 12],
                                                     request=lambda *a, **k: self.fail("sent during cooldown"))
            with patch.object(replication.time, "time", return_value=1037):
                self.assertEqual(replication.forward_with_receipt(
                    journal, self.source, self.destination, [10, 12], request=self.request),
                    {10: 121, 12: 123})

    def setUp(self):
        self.calls = []
        self.destination_rights = {"can_post_messages": True}
        self.result = [{"message_id": 121}, {"message_id": 123}]
        creds = patch.object(replication.telegram_common, "load_creds", return_value=("test", "unused"))
        creds.start()
        self.addCleanup(creds.stop)

    def request(self, method, _token, params, timeout):
        self.calls.append((method, params))
        if method == "getMe":
            result = {"id": 123, "is_bot": True}
        elif method == "getChatMember":
            result = {"status": "administrator", "can_manage_chat": True}
            if params["chat_id"] == self.destination:
                result.update(self.destination_rights)
        else:
            result = self.result
        return {"ok": True, "result": result}

    def test_forwards_only_ids_and_maps_results_in_order(self):
        mapping = replication.forward_parts(self.source, self.destination, [14, 15], request=self.request)
        self.assertEqual(mapping, {14: 121, 15: 123})
        method, params = self.calls[-1]
        self.assertEqual(method, "forwardMessages")
        self.assertEqual(json.loads(params["message_ids"]), [14, 15])
        self.assertEqual(params["from_chat_id"], self.source)
        self.assertEqual(params["chat_id"], self.destination)

    def test_excess_permissions_stop_before_forward(self):
        self.destination_rights["can_delete_messages"] = True
        with self.assertRaisesRegex(replication.ReplicationError, "destination"):
            replication.forward_parts(self.source, self.destination, [14, 15], request=self.request)
        self.assertNotIn("forwardMessages", [method for method, _ in self.calls])

    def test_partial_forward_does_not_publish_a_mapping(self):
        self.result.pop()
        with self.assertRaises(replication.ForwardOutcomeUnknown):
            replication.forward_parts(self.source, self.destination, [14, 15], request=self.request)

    def test_duplicate_ids_stop_before_contacting_telegram(self):
        with self.assertRaises(replication.ReplicationError):
            replication.forward_parts(self.source, self.destination, [14, 14], request=self.request)
        self.assertEqual(self.calls, [])


    def test_receipt_reuses_confirmed_destination_ids(self):
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "receipts.sqlite"
            for _ in range(2):
                result = replication.forward_with_receipt(
                    path, self.source, self.destination, [14, 15], request=self.request,
                )
                self.assertEqual(result, {14: 121, 15: 123})
        self.assertEqual([method for method, _ in self.calls].count("forwardMessages"), 1)

    def test_ambiguous_batch_is_not_replayed(self):
        self.result.pop()
        with tempfile.TemporaryDirectory() as work:
            path = Path(work) / "receipts.sqlite"
            for _ in range(2):
                with self.assertRaises(replication.ForwardOutcomeUnknown):
                    replication.forward_with_receipt(
                        path, self.source, self.destination, [14, 15], request=self.request,
                    )
        self.assertEqual([method for method, _ in self.calls].count("forwardMessages"), 1)


if __name__ == "__main__":
    unittest.main()
