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
    statement = _replica_statement(source_id, destination_user, destination_channel,
                                   destination_parent, name, parts)
    return query(statement + "SELECT file_id FROM inserted_parts GROUP BY file_id;")


def publish_replicas(query, destination_user, destination_channel, replicas):
    """Write a batch and recognize already indexed receipts on retry."""
    rows = []
    names = set()
    messages = set()
    for position, (source_id, parent, name, parts) in enumerate(replicas):
        source_id, parent = _validate_replica(source_id, destination_user, destination_channel,
                                             parent, name, parts)
        destination = (parent, name)
        if destination in names or messages.intersection(part[3] for part in parts):
            raise ValueError("A replica batch repeats a path or a destination message.")
        names.add(destination)
        messages.update(part[3] for part in parts)
        rows.append({"position": position, "source_id": source_id, "parent_id": parent,
                     "name": name, "parts": [_part_mapping(part) for part in parts]})
    if not rows:
        return []
    payload = _literal(json.dumps(rows, separators=(",", ":")))
    result = query(f"""
WITH requested AS MATERIALIZED (
    SELECT * FROM jsonb_to_recordset({payload}::jsonb)
        AS r(position integer, source_id uuid, parent_id uuid, name text, parts jsonb)
), originals AS MATERIALIZED (
    SELECT f.* FROM teldrive.files f
    WHERE f.id IN (SELECT source_id FROM requested) AND f.kind='file' AND f.encryption
      AND f.status='active' AND f.deleted_at IS NULL AND f.user_id <> {destination_user}
    FOR SHARE
), original_parts AS MATERIALIZED (
    SELECT p.* FROM teldrive.file_parts p JOIN originals f ON f.id=p.file_id
    FOR SHARE OF p
), matched AS MATERIALIZED (
    SELECT r.position, p.*, m.new_message
    FROM requested r
    CROSS JOIN LATERAL jsonb_to_recordset(r.parts)
      AS m(part_no integer, source_channel bigint, source_message bigint, new_message bigint)
    JOIN original_parts p ON p.file_id=r.source_id
      AND (p.part_no,p.channel_id,p.message_id)=(m.part_no,m.source_channel,m.source_message)
), complete AS MATERIALIZED (
    SELECT r.* FROM requested r JOIN originals f ON f.id=r.source_id
    WHERE EXISTS (SELECT 1 FROM teldrive.channels
                  WHERE channel_id={destination_channel} AND user_id={destination_user})
      AND (r.parent_id IS NULL OR EXISTS (
          SELECT 1 FROM teldrive.files parent
          WHERE parent.id=r.parent_id AND parent.user_id={destination_user}
            AND parent.kind='folder' AND parent.status='active' AND parent.deleted_at IS NULL
      ))
      AND jsonb_array_length(r.parts)=(SELECT count(*) FROM matched m WHERE m.position=r.position)
      AND jsonb_array_length(r.parts)=(SELECT count(*) FROM original_parts p WHERE p.file_id=r.source_id)
), inserted AS (
    INSERT INTO teldrive.files
      (user_id,parent_id,name,kind,mime_type,size,hash_algorithm,hash_value,encryption,
       encryption_key_version,mod_time)
    SELECT {destination_user},r.parent_id,r.name,f.kind,f.mime_type,f.size,f.hash_algorithm,
           f.hash_value,f.encryption,f.encryption_key_version,f.mod_time
    FROM complete r JOIN originals f ON f.id=r.source_id
    ON CONFLICT DO NOTHING
    RETURNING id,parent_id,name
), inserted_parts AS (
    INSERT INTO teldrive.file_parts
      (file_id,part_no,channel_id,message_id,plain_size,stored_size,checksum,salt,block_hashes)
    SELECT i.id,m.part_no,{destination_channel},m.new_message,m.plain_size,m.stored_size,
           m.checksum,m.salt,m.block_hashes
    FROM inserted i JOIN complete r ON r.parent_id IS NOT DISTINCT FROM i.parent_id AND r.name=i.name
    JOIN matched m ON m.position=r.position
    RETURNING file_id
), verified AS (
    SELECT r.position FROM complete r
    JOIN inserted i ON r.parent_id IS NOT DISTINCT FROM i.parent_id AND r.name=i.name
    JOIN inserted_parts p ON p.file_id=i.id
    UNION
    SELECT r.position FROM complete r JOIN originals original ON original.id=r.source_id
    JOIN teldrive.files f ON f.parent_id IS NOT DISTINCT FROM r.parent_id AND f.name=r.name
    WHERE f.user_id={destination_user} AND f.kind='file' AND f.status='active' AND f.deleted_at IS NULL
      AND f.size=original.size AND f.encryption=original.encryption
      AND f.encryption_key_version=original.encryption_key_version
      AND f.hash_value IS NOT DISTINCT FROM original.hash_value
      AND f.hash_algorithm IS NOT DISTINCT FROM original.hash_algorithm
      AND (
        (jsonb_array_length(r.parts)=(SELECT count(*) FROM teldrive.file_parts p WHERE p.file_id=f.id)
         AND NOT EXISTS (
          SELECT 1 FROM matched m WHERE m.position=r.position AND NOT EXISTS (
            SELECT 1 FROM teldrive.file_parts p WHERE p.file_id=f.id
              AND (p.part_no,p.channel_id,p.message_id)=(m.part_no,{destination_channel},m.new_message)
          )
        ))
        OR (original.hash_value IS NOT NULL AND original.hash_value <> '' AND EXISTS (
          SELECT 1 FROM teldrive.file_parts p WHERE p.file_id=f.id
          GROUP BY p.file_id HAVING sum(p.plain_size)=f.size
        ))
      )
)
SELECT CASE WHEN v.position IS NULL THEN 0 ELSE 1 END
FROM requested r LEFT JOIN verified v USING(position) ORDER BY r.position;
""")
    results = result.splitlines()
    if len(results) != len(rows) or any(row not in ("0", "1") for row in results):
        raise RuntimeError("Teldrive did not confirm the batch index results.")
    return [row == "1" for row in results]


def _validate_replica(source_id, destination_user, destination_channel, destination_parent, name, parts):
    source_id = str(uuid.UUID(source_id))
    parent = str(uuid.UUID(destination_parent)) if destination_parent is not None else None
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
    return source_id, parent


def _part_mapping(part):
    return dict(zip(("part_no", "source_channel", "source_message", "new_message"), part))


def _replica_statement(source_id, destination_user, destination_channel,
                       destination_parent, name, parts):
    source_id, parent_id = _validate_replica(source_id, destination_user, destination_channel,
                                            destination_parent, name, parts)
    parent = f"'{parent_id}'::uuid" if parent_id else "NULL::uuid"
    mapping = _literal(json.dumps([_part_mapping(part) for part in parts]))
    return f"""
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
"""
