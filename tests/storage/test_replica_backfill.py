import json
from pathlib import Path
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "teldrive-module-zip"))

import replica_backfill as backfill
import replica_batch
import telegram_replication


class ReplicaCatchupTest(unittest.TestCase):
    def test_bulk_retry_keeps_confirmed_posts_and_backups_independent(self):
        source, first, second = -1005972604865, -1005889391434, -1006011983226
        rows = [("one", "immich/upload/one", 1, 10), ("two", "immich/upload/two", 1, 12)]
        posts = []

        def forward(src, dst, ids, **kwargs):
            posts.append((src, dst, ids))
            return dict(zip(ids, (1, 2)))

        publish = mock.Mock(side_effect=[False, True, True])
        with tempfile.TemporaryDirectory() as work, \
                mock.patch.object(telegram_replication, "forward_parts", side_effect=forward):
            journal = str(Path(work) / "receipts.sqlite")
            with self.assertRaises(telegram_replication.ReplicationError):
                replica_batch.forward_files(journal, source, first, rows, None, publish_batch=publish)
            self.assertEqual(replica_batch.forward_files(
                journal, source, first, rows[1:], None, publish_batch=publish,
                skip_if=lambda path: path == rows[0][1]), 2)
            self.assertEqual(replica_batch.forward_files(
                journal, source, second, rows, None, publish_batch=publish), 2)
            self.assertEqual(replica_batch.forward_files(
                journal, source, first, [], None, publish_batch=publish), 0)
        self.assertEqual(posts, [(source, first, [10, 12]), (source, second, [10, 12])])
        self.assertEqual(publish.call_args_list[1].args[0], [list(row) for row in rows])

    def test_pause_resume_indexes_both_parts_and_skips_an_existing_replica(self):
        source = {
            "id": "11111111-1111-1111-1111-111111111111",
            "path": "immich/upload/video.mp4",
            "parts": [[1, 5972604865, 14], [2, 5972604865, 15]],
        }
        entries = [{"id": "parent", "path": "immich/upload", "kind": "folder"}]
        accounts = iter(())

        def query(_tool, _db, _user, _password, *, sql, timeout):
            if "json_build_array(u.user_id, c.channel_id)" in sql:
                data = next(accounts)
            elif "candidate;" in sql:
                data = [source]
            else:
                data = entries
            return 0, json.dumps(data), ""

        with tempfile.TemporaryDirectory() as work:
            config = Path(work) / "config.toml"
            config.write_text('[http]\naddress = "127.0.0.1:8090"\n', encoding="utf-8")
            rconf = Path(work) / "rclone.conf"
            rconf.write_text("".join(
                f"[{name}]\ntype = teldrive\napi_host = http://127.0.0.1:8090\napi_key = dummy-{name}\n"
                for name in ("source", "backup")
            ), encoding="utf-8")
            engine = {
                "TD_CONFIG": config, "tomllib": tomllib,
                "parse_db_url": lambda _: {"host": "127.0.0.1", "db": "test", "user": "test", "password": "test"},
                "_pg_tool": lambda _: "psql", "_psql": query,
            }
            args = (engine, "rclone", rconf, work, "source", "backup", mock.Mock())

            def reset_accounts():
                nonlocal accounts
                accounts = iter(([1, 5972604865], [2, 5889391434]))

            with mock.patch.object(backfill, "forward_with_receipt", return_value={14: 20, 15: 21}) as forward, \
                    mock.patch.object(backfill, "publish_replica", return_value="new-file") as publish:
                reset_accounts()
                self.assertEqual(backfill.forward_library(*args, paused=lambda: True), 0)
                forward.assert_not_called()
                publish.assert_not_called()
                reset_accounts()
                self.assertEqual(backfill.forward_library(*args, paused=lambda: False), 1)
                self.assertEqual(publish.call_args.args[-1], [
                    (1, 5972604865, 14, 20), (2, 5972604865, 15, 21),
                ])
                entries.append({"id": "new-file", "path": source["path"], "kind": "file"})
                reset_accounts()
                self.assertEqual(backfill.forward_library(*args), 0)
                self.assertEqual(forward.call_count, 1)
                self.assertEqual(publish.call_count, 1)
