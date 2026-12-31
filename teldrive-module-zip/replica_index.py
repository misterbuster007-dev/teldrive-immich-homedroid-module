"""Publish a forwarded encrypted file in Teldrive's local PostgreSQL index."""

import json
import uuid


def _literal(value):
    return "'" + value.replace("'", "''") + "'"


def publish_replica(query, source_id, destination_user, destination_channel,
                    destination_parent, name, parts):
    """Insert a replica and its parts in one statement, without replacing files.

    Each part is (part number, source channel, source message, destination
    message). The caller must persist that mapping and verify the resulting
    read before exposing the replica through the stable media path.
    """
    source_id = str(uuid.UUID(source_id))
    parent = "NULL::uuid"
    if destination_parent is not None:
        parent = f"'{uuid.UUID(destination_parent)}'::uuid"
    if (type(destination_user) is not int or destination_user <= 0
            or type(destination_channel) is not int or destination_channel <= 0
            or not isinstance(name, str) or not name or "/" in name or "\\" in name
            or name in (".", "..") or any(ord(char) < 32 for char in name)):
        raise ValueError("Invalid replica destination.")
    if (not parts or any(len(part) != 4 or any(type(value) is not int or value <= 0
                                              for value in part) for part in parts)
            or len({part[0] for part in parts}) != len(parts)
            or len({part[3] for part in parts}) != len(parts)):
        raise ValueError("Invalid forwarded part mapping.")
    mapping = _literal(json.dumps([
        dict(zip(("part_no", "source_channel", "source_message", "new_message"), part))
        for part in parts
    ]))
    return query(f"""
WITH original AS MATERIALIZED (
    SELECT * FROM teldrive.files
    WHERE id = '{source_id}' AND kind = 'file' AND encryption
      AND status = 'active' AND deleted_at IS NULL
    FOR SHARE
), mapping AS (
    SELECT * FROM jsonb_to_recordset({mapping}::jsonb)
        AS m(part_no integer, source_channel bigint, source_message bigint, new_message bigint)
), original_parts AS MATERIALIZED (
    SELECT p.* FROM teldrive.file_parts p JOIN original f ON f.id = p.file_id
    FOR SHARE OF p
), matched AS (
    SELECT p.*, m.new_message FROM original_parts p JOIN mapping m
      ON (p.part_no, p.channel_id, p.message_id) =
         (m.part_no, m.source_channel, m.source_message)
), replica AS (
    INSERT INTO teldrive.files
      (user_id, parent_id, name, kind, mime_type, size, hash_algorithm,
       hash_value, encryption, encryption_key_version, mod_time)
    SELECT {destination_user}, {parent}, {_literal(name)}, f.kind, f.mime_type,
           f.size, f.hash_algorithm, f.hash_value, f.encryption,
           f.encryption_key_version, f.mod_time
    FROM original f
    WHERE f.user_id <> {destination_user}
      AND EXISTS (
          SELECT 1 FROM teldrive.channels
          WHERE channel_id = {destination_channel} AND user_id = {destination_user}
      )
      AND ({parent} IS NULL OR EXISTS (
          SELECT 1 FROM teldrive.files
          WHERE id = {parent} AND user_id = {destination_user} AND kind = 'folder'
            AND status = 'active' AND deleted_at IS NULL
      ))
      AND (SELECT count(*) FROM matched) = {len(parts)}
      AND (SELECT count(*) FROM original_parts) = {len(parts)}
    ON CONFLICT DO NOTHING
    RETURNING id
), inserted_parts AS (
    INSERT INTO teldrive.file_parts
      (file_id, part_no, channel_id, message_id, plain_size, stored_size,
       checksum, salt, block_hashes)
    SELECT r.id, p.part_no, {destination_channel}, p.new_message, p.plain_size,
           p.stored_size, p.checksum, p.salt, p.block_hashes
    FROM replica r CROSS JOIN matched p
    RETURNING file_id
)
SELECT file_id FROM inserted_parts GROUP BY file_id;
""")
