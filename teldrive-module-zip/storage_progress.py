"""Cached drive coverage and local upload queue for the wizard and bot."""

import configparser
import hashlib
import json
import os
import runpy
import threading
import time

_ENGINES = {}
_REFRESHING = set()
_REFRESH_LOCK = threading.Lock()


def _engine(path):
    if path not in _ENGINES:
        _ENGINES[path] = runpy.run_path(path)
    return _ENGINES[path]


def _query(engine, cfg_text, state_dir, sql, timeout=30):
    db = engine["parse_db_url"](cfg_text) or {}
    if db.get("host") not in {"127.0.0.1", "localhost"}:
        raise RuntimeError("Storage progress needs the local Teldrive database.")
    psql = engine["_pg_tool"]("psql")
    if not psql:
        raise RuntimeError("Local PostgreSQL tools are unavailable.")
    password = db.get("password") or ""
    if not password:
        pass_file = os.path.join(state_dir, "pg_pass.txt")
        password = engine["_read_id"](pass_file if os.path.isfile(pass_file)
                                      else engine["STATE_PG_PASS"])
    rc, output, _ = engine["_psql"](psql, db["db"], db["user"], password,
                                    sql=sql, timeout=timeout)
    if rc:
        raise RuntimeError("Could not read the Teldrive file index.")
    return output


def _account_files(engine, cfg_text, state_dir, config, schema, remote):
    key = config.get(remote, "api_key", fallback="")
    if not key:
        return None
    digest = hashlib.sha256(key.encode()).hexdigest()
    rows = _query(engine, cfg_text, state_dir, f"""
        SELECT json_build_array(u.user_id, c.channel_id)
        FROM {schema}.api_keys k JOIN {schema}.users u USING(user_id)
        JOIN {schema}.channels c USING(user_id)
        WHERE k.secret_hash = decode('{digest}', 'hex') AND k.revoked_at IS NULL
          AND (k.expires_at IS NULL OR k.expires_at > now())
          AND u.disabled_at IS NULL AND c.selected;
    """).strip().splitlines()
    if not rows:
        return None
    try:
        user_id = int(json.loads(rows[0])[0])
    except (ValueError, TypeError, IndexError):
        return None
    output = _query(engine, cfg_text, state_dir, f"""
        WITH RECURSIVE tree AS (
            SELECT f.id, f.name::text AS path, f.kind, f.size
            FROM {schema}.files f
            WHERE f.user_id = {user_id} AND f.parent_id IS NULL AND f.name = 'immich'
              AND f.kind = 'folder' AND f.status = 'active' AND f.deleted_at IS NULL
            UNION ALL
            SELECT f.id, t.path || '/' || f.name, f.kind, f.size
            FROM {schema}.files f JOIN tree t ON t.id = f.parent_id
            WHERE f.user_id = {user_id} AND f.status = 'active' AND f.deleted_at IS NULL
              AND (t.path <> 'immich' OR f.name = 'upload')
        )
        SELECT path || '|' || COALESCE(size, 0) FROM tree
        WHERE kind = 'file' AND path LIKE 'immich/upload/%'
          AND path <> 'immich/upload/.immich';
    """)
    files = {}
    for line in output.splitlines():
        if "|" not in line:
            continue
        path, size = line.rsplit("|", 1)
        try:
            files[path] = int(size)
        except ValueError:
            continue
    return files


def local_upload_queue(storage_dir):
    upload = os.path.join(storage_dir, "upload")
    if not os.path.isdir(upload):
        return None
    count = 0
    total = 0
    stack = [upload]
    while stack:
        root = stack.pop()
        try:
            entries = list(os.scandir(root))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    if entry.name == ".immich" and root == upload:
                        continue
                    info = entry.stat(follow_symlinks=False)
                    count += 1
                    total += info.st_size
            except OSError:
                continue
    return {"files": count, "bytes": total}


def summarize(accounts, files_by_id, local=None):
    primary = {}
    for account in accounts:
        if account.get("role") != "primary":
            continue
        files = files_by_id.get(account.get("id"))
        if files:
            for path, size in files.items():
                primary[path] = size
    primary_files = len(primary)
    primary_bytes = sum(primary.values())
    summaries = {}
    for account in accounts:
        account_id = account.get("id")
        files = files_by_id.get(account_id)
        if files is None:
            summaries[account_id] = {"available": False, "files": None, "bytes": None}
            continue
        entry = {"available": True, "files": len(files), "bytes": sum(files.values())}
        if account.get("role") == "backup":
            covered_files = 0
            covered_bytes = 0
            for path, size in primary.items():
                if files.get(path) == size:
                    covered_files += 1
                    covered_bytes += size
            entry.update({
                "coveredFiles": covered_files,
                "coveredBytes": covered_bytes,
                "missingFiles": primary_files - covered_files,
                "missingBytes": primary_bytes - covered_bytes,
                "percent": round(covered_files * 100.0 / primary_files, 1) if primary_files else 0.0,
            })
        summaries[account_id] = entry
    return {
        "primary": {"files": primary_files, "bytes": primary_bytes},
        "accounts": summaries,
        "local": local,
    }


def compute(accounts, config_file, rclone_conf, state_dir, storage_dir, engine_path):
    engine = _engine(engine_path)
    with open(config_file, encoding="utf-8") as handle:
        cfg_text = handle.read()
    settings = engine["tomllib"].loads(cfg_text)
    schema = engine["_ident"](settings.get("database", {}).get("schema", "teldrive"), "schema")
    config = configparser.ConfigParser(interpolation=None)
    config.read(rclone_conf, encoding="utf-8")
    files_by_id = {}
    for account in accounts:
        remote = account.get("rclone_remote")
        account_id = account.get("id")
        if not remote or not account_id:
            continue
        files_by_id[account_id] = _account_files(engine, cfg_text, state_dir, config, schema, remote)
    result = summarize(accounts, files_by_id, local_upload_queue(storage_dir))
    result["ts"] = time.time()
    return result


def _cache_path(state_dir):
    return os.path.join(state_dir, "storage-progress.json")


def _save(state_dir, result):
    cache_path = _cache_path(state_dir)
    try:
        os.makedirs(state_dir, exist_ok=True)
        tmp = cache_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(result, handle)
        os.chmod(tmp, 0o600)
        os.replace(tmp, cache_path)
    except OSError:
        pass


def _refresh_in_background(accounts, config_file, rclone_conf, state_dir, storage_dir, engine_path):
    key = os.path.abspath(_cache_path(state_dir))
    with _REFRESH_LOCK:
        if key in _REFRESHING:
            return False
        _REFRESHING.add(key)

    def worker():
        try:
            result = compute(accounts, config_file, rclone_conf, state_dir, storage_dir, engine_path)
            _save(state_dir, result)
        except Exception:
            pass
        finally:
            with _REFRESH_LOCK:
                _REFRESHING.discard(key)

    threading.Thread(target=worker, daemon=True, name="storage-progress").start()
    return True


def load(accounts, config_file, rclone_conf, state_dir, storage_dir, engine_path, max_age=30):
    cache_path = _cache_path(state_dir)
    cached = None
    try:
        with open(cache_path, encoding="utf-8") as handle:
            cached = json.load(handle)
    except (OSError, ValueError):
        cached = None
    if cached and time.time() - cached.get("ts", 0) < max_age:
        return cached
    if cached:
        # Return the old numbers at once and refresh in the background.
        _refresh_in_background(accounts, config_file, rclone_conf, state_dir,
                               storage_dir, engine_path)
        return cached
    try:
        result = compute(accounts, config_file, rclone_conf, state_dir, storage_dir, engine_path)
    except Exception:
        return {"ts": 0, "error": True, "primary": {"files": 0, "bytes": 0},
                "accounts": {}, "local": None}
    _save(state_dir, result)
    return result
