"""Discover and index encrypted Immich replicas through the Homedroid bot."""

import configparser
import hashlib
import itertools
import json
import os
import subprocess
import urllib.parse
from collections import Counter

from media_read_catalog import safe_relative
from replica_batch import existing_single_receipts, forward_files
from replica_index import publish_replica, publish_replicas
from telegram_replication import ReplicationError, forward_with_receipt, provision_bot_channel


_TREE = """
WITH RECURSIVE tree AS (
    SELECT f.id, f.name AS path, f.kind, f.encryption
    FROM teldrive.files f
    WHERE f.user_id = {uid} AND f.parent_id IS NULL AND f.name = 'immich'
      AND f.kind = 'folder' AND f.status = 'active' AND f.deleted_at IS NULL
    UNION ALL
    SELECT f.id, t.path || '/' || f.name, f.kind, f.encryption
    FROM teldrive.files f JOIN tree t ON t.id = f.parent_id
    WHERE f.user_id = {uid} AND f.status = 'active' AND f.deleted_at IS NULL
      AND (t.path <> 'immich' OR f.name = 'upload')
)
"""


def _channel_id(channel):
    return -(10**12 + channel)


def _account(query, config, remote, api_host):
    if config.get(remote, "type", fallback="") != "teldrive":
        raise ReplicationError("Replication requires a Teldrive remote.")
    if config.get(remote, "api_host", fallback="").rstrip("/") != api_host:
        raise ReplicationError("Replication requires a remote on the local Teldrive instance.")
    key = config.get(remote, "api_key", fallback="")
    if not key:
        raise ReplicationError("The storage remote has no API key.")
    digest = hashlib.sha256(key.encode()).hexdigest()
    result = query(f"""
SELECT json_build_array(u.user_id, c.channel_id)
FROM teldrive.api_keys k JOIN teldrive.users u USING(user_id)
JOIN teldrive.channels c USING(user_id)
WHERE k.secret_hash = decode('{digest}', 'hex') AND k.revoked_at IS NULL
  AND (k.expires_at IS NULL OR k.expires_at > now())
  AND u.disabled_at IS NULL AND c.selected;
""")
    try:
        return tuple(json.loads(result))
    except (ValueError, TypeError):
        raise ReplicationError("A storage account has no unique active channel.") from None


def forward_library(engine, rclone, config_path, state, source, destination, log,
                    *, verified_source=None, paused=lambda: False, progress=None):
    """Forward missing encrypted media; leave existing and unencrypted files alone."""
    with open(engine["TD_CONFIG"], encoding="utf-8") as handle:
        config_text = handle.read()
    database = engine["parse_db_url"](config_text) or {}
    settings = engine["tomllib"].loads(config_text)
    if (database.get("host") not in {"127.0.0.1", "localhost"}
            or settings.get("database", {}).get("schema", "teldrive") != "teldrive"):
        raise ReplicationError("Replication requires local Teldrive PostgreSQL.")
    psql = engine["_pg_tool"]("psql")
    if not psql:
        raise ReplicationError("Local PostgreSQL tools are unavailable.")

    def query(statement):
        rc, output, _ = engine["_psql"](
            psql, database["db"], database["user"],
            database.get("password") or engine["_read_id"](engine["STATE_PG_PASS"]),
            sql=statement, timeout=60,
        )
        if rc:
            raise ReplicationError("Teldrive could not read or update the replica index.")
        return output.strip()

    config = configparser.ConfigParser(interpolation=None)
    config.read(config_path, encoding="utf-8")
    address = settings.get("http", {}).get("address", ":8090")
    port = urllib.parse.urlsplit("http://" + address).port or 8090
    source_host = config.get(source, "api_host", fallback="").rstrip("/")
    if source_host not in {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}:
        raise ReplicationError("Replication requires loopback Teldrive remotes.")
    source_id, _ = _account(query, config, source, source_host)
    destination_id, channel = _account(query, config, destination, source_host)
    if source_id == destination_id:
        raise ReplicationError("Replication requires separate Telegram accounts.")
    sources = json.loads(query(_TREE.format(uid=int(source_id)) + """
SELECT coalesce(json_agg(row_to_json(candidate)), '[]') FROM (
    SELECT t.id, t.path, json_agg(json_build_array(p.part_no, p.channel_id, p.message_id)
                                 ORDER BY p.channel_id, p.message_id) AS parts
    FROM tree t JOIN teldrive.file_parts p ON p.file_id = t.id
    WHERE t.kind = 'file' AND t.encryption AND t.path LIKE 'immich/upload/%'
    GROUP BY t.id, t.path ORDER BY t.path
) candidate;
"""))

    def destination_entries():
        return {entry["path"]: entry for entry in json.loads(query(
            _TREE.format(uid=int(destination_id))
            + "SELECT coalesce(json_agg(row_to_json(tree)), '[]') FROM tree;"))}

    entries = destination_entries()
    receipts = os.path.join(state, "telegram-forward-receipts.sqlite")
    keys = {remote: config.get(remote, "api_key") for remote in (source, destination)}

    def parent_entry(parent):
        nonlocal entries
        if parent not in entries:
            subprocess.run(
                [rclone, "--config", config_path, "--retries", "1",
                 "mkdir", destination + ":" + parent],
                capture_output=True, check=True, timeout=60,
            )
            entries = destination_entries()
        if parent not in entries or entries[parent]["kind"] != "folder":
            raise ReplicationError("The replica folder is unavailable.")
        return entries[parent]["id"]

    def provision(source_channel, chat_id, bot, backup):
        remote = source if chat_id == _channel_id(source_channel) else destination
        provision_bot_channel(state, source_host, keys[remote],
                              -chat_id - 10**12, bot, backup=backup)

    def eligible(path):
        return path not in entries and (
            verified_source is None or verified_source(path.removeprefix("immich/upload/"))
        )

    def publish_batch(batch, forwarded):
        nonlocal entries
        replicas = []
        folders = set()
        for _, path, _, _ in batch:
            safe_relative(path)
            folders.add(path.rsplit("/", 1)[0])
        missing = folders - entries.keys()
        for folder in sorted(missing):
            subprocess.run(
                [rclone, "--config", config_path, "--retries", "1",
                 "mkdir", destination + ":" + folder],
                capture_output=True, check=True, timeout=60,
            )
        if missing:
            entries = destination_entries()
        for source_file, path, part_no, message in batch:
            parent, name = path.rsplit("/", 1)
            replicas.append((source_file, parent_entry(parent), name,
                             [(part_no, source_channel, message, forwarded[message])]))
        results = publish_replicas(query, destination_id, channel, replicas)
        if not all(results):
            for candidate, ok in zip(batch, results):
                if not ok:
                    log("Replica publish failed for %s" % candidate[1])
            return False
        for _, path, _, _ in batch:
            entries[path] = {"kind": "file"}
        return True

    count = 0
    by_channel = {}
    for candidate in sources:
        if len(candidate["parts"]) == 1:
            part_no, source_channel, message = candidate["parts"][0]
            row = (candidate["id"], candidate["path"], part_no, message)
            by_channel.setdefault(source_channel, []).append(row)
    for source_channel, candidates in by_channel.items():
        if paused():
            return count
        source_chat, destination_chat = _channel_id(source_channel), _channel_id(channel)
        earlier = existing_single_receipts(receipts, source_chat, destination_chat)
        frequency = Counter(row[3] for row in candidates)
        remaining = [row for row in candidates if frequency[row[3]] == 1
                     and row[3] not in earlier and eligible(row[1])]
        while not paused():
            copied = forward_files(
                receipts, source_chat, destination_chat, remaining, None, limit=100,
                publish_batch=publish_batch, source_is_backup=verified_source is not None,
                provision=lambda chat_id, bot, backup: provision(source_channel, chat_id, bot, backup),
                skip_if=lambda path: path in entries,
            )
            if not copied:
                break
            count += copied
            if progress is not None:
                progress(count, len(candidates))
            remaining = [row for row in remaining if row[1] not in entries]

    for candidate in sources:
        if paused():
            break
        path = candidate["path"]
        safe_relative(path)
        if not eligible(path):
            continue
        parent, name = path.rsplit("/", 1)
        parent_id = parent_entry(parent)
        mapped = []
        for source_channel, group in itertools.groupby(candidate["parts"], lambda part: part[1]):
            group = list(group)
            for start in range(0, len(group), 100):
                batch = group[start:start + 100]
                result = forward_with_receipt(
                    receipts, _channel_id(source_channel), _channel_id(channel),
                    [part[2] for part in batch],
                    source_is_backup=verified_source is not None,
                    provision=lambda chat_id, bot, backup: provision(source_channel, chat_id, bot, backup),
                )
                mapped.extend((*part, result[part[2]]) for part in batch)
        if publish_replica(query, candidate["id"], destination_id, channel,
                           parent_id, name, mapped):
            count += 1
        else:
            log("Replica index skipped a source that changed or a destination that already exists.")
    return count
