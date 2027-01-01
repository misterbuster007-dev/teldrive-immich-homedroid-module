"""Batch single-chunk media and keep the exact batch recoverable after a crash."""

from contextlib import closing
import json
import sqlite3

from telegram_replication import ReplicationError, forward_with_receipt


def forward_files(database, source, destination, candidates, publish, *, request=None, limit=20,
                  publish_batch=None, provision=None, source_is_backup=False, skip_if=None):
    """Forward up to 100 files, then publish each index entry independently.

    Each candidate is [file_id, path, part_number, telegram_message_id].
    The caller returns True from publish only after confirming the path is indexed.
    """
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Choose a batch limit from 1 to 100 Telegram messages.")
    with closing(sqlite3.connect(database, timeout=10)) as conn, conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS file_batches (
                source INTEGER, destination INTEGER, candidates TEXT NOT NULL,
                PRIMARY KEY (source, destination)
            )
        """)
        planned = conn.execute(
            "SELECT candidates FROM file_batches WHERE source=? AND destination=?",
            (source, destination),
        ).fetchone()
        if planned:
            batch = json.loads(planned[0])
        elif candidates:
            batch = []
            seen = set()
            for candidate in candidates:
                if skip_if is not None and skip_if(candidate[1]):
                    continue
                message = candidate[3]
                if message in seen:
                    continue
                batch.append(candidate)
                seen.add(message)
                if len(batch) == limit:
                    break
            if not batch:
                return 0
            conn.execute("INSERT INTO file_batches VALUES (?, ?, ?)",
                         (source, destination, json.dumps(batch)))
        else:
            return 0
    ids = sorted(candidate[3] for candidate in batch)
    receipts = forward_with_receipt(database, source, destination, ids, request=request,
                                    provision=provision, source_is_backup=source_is_backup)
    if publish_batch is None:
        published = all(publish(candidate, receipts[candidate[3]]) for candidate in batch)
    else:
        published = publish_batch(batch, receipts)
    if not published:
        raise ReplicationError("The forwarded batch is saved, but an index entry could not be verified.")
    with closing(sqlite3.connect(database, timeout=10)) as conn, conn:
        conn.execute("DELETE FROM file_batches WHERE source=? AND destination=?",
                     (source, destination))
    return len(batch)


def existing_single_receipts(database, source, destination):
    """Keep earlier single-file receipts on their original retry path."""
    with closing(sqlite3.connect(database, timeout=10)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='forwards'").fetchone():
            return set()
        return {parts[0] for src, dst, parts in
                (json.loads(row[0]) for row in conn.execute("SELECT batch FROM forwards"))
                if src == source and dst == destination and len(parts) == 1}
