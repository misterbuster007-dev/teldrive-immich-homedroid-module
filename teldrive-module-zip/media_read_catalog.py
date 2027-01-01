"""Durable catalog of verified Immich original locations and stable reads.

One logical file is one upload-relative path. It has one expected content
identity (SHA-256 and size) and a list of known locations: the primary first,
then verified replicas. A replica is accepted only when its content identity
matches the original. A location becomes stale when its file version changes.
"""
import os
import re
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as ReadTimeout
from contextlib import contextmanager

SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
ACCOUNT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
RELATION_KINDS = ("primary", "replica")


class CatalogError(ValueError):
    pass


class ReadError(RuntimeError):
    pass


def safe_relative(path):
    """Reject absolute paths, dot segments and empty names."""
    if not isinstance(path, str) or not path or path.startswith("/") or "\\" in path:
        raise CatalogError("Invalid relative path")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise CatalogError("Invalid relative path")
    return path


def version_for_stat(st):
    """Version identity from a file stat visible through the mount."""
    return f"{int(st.st_size)}:{int(st.st_mtime_ns)}"


class MediaCatalog:
    """Transactional SQLite catalog. Connections are short-lived for thread safety."""

    def __init__(self, path):
        self.path = os.fspath(path)
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        with self._connect() as conn:
            conn.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS files (
                    path TEXT PRIMARY KEY,
                    sha256 TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    created REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS locations (
                    path TEXT NOT NULL,
                    account TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    remote TEXT NOT NULL,
                    relpath TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    version TEXT NOT NULL,
                    verified_at REAL NOT NULL,
                    PRIMARY KEY (path, account)
                );
            """)

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _validate_identity(self, sha256, size):
        if not isinstance(sha256, str) or not SHA256_RE.fullmatch(sha256):
            raise CatalogError("Invalid content checksum")
        if type(size) is not int or size < 0:
            raise CatalogError("Invalid file size")

    def _validate_location(self, account, remote, relpath, version, size):
        if not isinstance(account, str) or not ACCOUNT_RE.fullmatch(account):
            raise CatalogError("Invalid account identifier")
        if not isinstance(remote, str) or not remote:
            raise CatalogError("Invalid remote")
        safe_relative(relpath)
        if not isinstance(version, str) or not version:
            raise CatalogError("Invalid file version")
        if type(size) is not int or size < 0:
            raise CatalogError("Invalid file size")

    def get_file(self, path):
        try:
            safe_relative(path)
        except CatalogError:
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT path, sha256, size, created FROM files WHERE path=?",
                               (path,)).fetchone()
        return dict(row) if row else None

    def put_primary(self, path, sha256, size, account, remote, relpath, version):
        """Publish the expected identity and its primary location atomically."""
        safe_relative(path)
        self._validate_identity(sha256, size)
        self._validate_location(account, remote, relpath, version, size)
        now = time.time()
        with self._connect() as conn:
            row = conn.execute("SELECT sha256, size FROM files WHERE path=?", (path,)).fetchone()
            if row and (row["sha256"] != sha256 or row["size"] != size):
                raise CatalogError("Content identity does not match the enrolled file")
            if not row:
                conn.execute("INSERT INTO files(path, sha256, size, created) VALUES (?,?,?,?)",
                             (path, sha256, size, now))
            conn.execute("""
                INSERT INTO locations(path, account, kind, remote, relpath, size, version, verified_at)
                VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(path, account) DO UPDATE SET
                    kind=excluded.kind, remote=excluded.remote, relpath=excluded.relpath,
                    size=excluded.size, version=excluded.version, verified_at=excluded.verified_at
            """, (path, account, "primary", remote, relpath, size, version, now))
            conn.execute("""
                UPDATE locations SET kind='replica'
                WHERE path=? AND account<>? AND kind='primary'
            """, (path, account))

    def put_replica(self, path, sha256, size, account, remote, relpath, version):
        """Accept a verified replica only when its identity matches the original."""
        safe_relative(path)
        self._validate_identity(sha256, size)
        self._validate_location(account, remote, relpath, version, size)
        now = time.time()
        with self._connect() as conn:
            row = conn.execute("SELECT sha256, size FROM files WHERE path=?", (path,)).fetchone()
            if not row:
                raise CatalogError("A replica needs an enrolled primary file")
            if row["sha256"] != sha256 or row["size"] != size:
                raise CatalogError("Replica content identity does not match the original")
            conn.execute("""
                INSERT INTO locations(path, account, kind, remote, relpath, size, version, verified_at)
                VALUES (?,?,?,?,?,?,?,?)
                ON CONFLICT(path, account) DO UPDATE SET
                    kind=excluded.kind, remote=excluded.remote, relpath=excluded.relpath,
                    size=excluded.size, version=excluded.version, verified_at=excluded.verified_at
            """, (path, account, "replica", remote, relpath, size, version, now))

    def locations(self, path):
        """Primary first, then replicas by account."""
        try:
            safe_relative(path)
        except CatalogError:
            return []
        with self._connect() as conn:
            rows = conn.execute("""
                SELECT path, account, kind, remote, relpath, size, version, verified_at
                FROM locations WHERE path=?
                ORDER BY CASE kind WHEN 'primary' THEN 0 ELSE 1 END, account
            """, (path,)).fetchall()
        return [dict(row) for row in rows]

    def get_location(self, path, account):
        try:
            safe_relative(path)
        except CatalogError:
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM locations WHERE path=? AND account=?",
                               (path, account)).fetchone()
        return dict(row) if row else None

    def remove_location(self, path, account):
        with self._connect() as conn:
            conn.execute("DELETE FROM locations WHERE path=? AND account=?", (path, account))

    def remove_account(self, account):
        with self._connect() as conn:
            conn.execute("DELETE FROM locations WHERE account=?", (account,))

    def list_paths(self):
        with self._connect() as conn:
            rows = conn.execute("SELECT path FROM files ORDER BY path").fetchall()
        return [row["path"] for row in rows]

    def all_locations(self):
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM locations ORDER BY path, account").fetchall()
        return [dict(row) for row in rows]

    def export_data(self):
        with self._connect() as conn:
            conn.execute("BEGIN")
            files = [dict(row) for row in conn.execute(
                "SELECT path, sha256, size, created FROM files ORDER BY path")]
            locations = [dict(row) for row in conn.execute(
                "SELECT path, account, kind, remote, relpath, size, version, verified_at "
                "FROM locations ORDER BY path, account")]
        return {"format": 1, "files": files, "locations": locations}

    def import_data(self, data):
        """Replace the catalog with one exported snapshot in a single transaction."""
        if not isinstance(data, dict) or data.get("format") != 1:
            raise CatalogError("Unsupported catalog snapshot")
        files = data.get("files")
        locations = data.get("locations")
        if not isinstance(files, list) or not isinstance(locations, list):
            raise CatalogError("Invalid catalog snapshot")
        parsed_files = {}
        for item in files:
            if not isinstance(item, dict):
                raise CatalogError("Invalid catalog file entry")
            path = safe_relative(item.get("path"))
            sha256 = item.get("sha256")
            size = item.get("size")
            self._validate_identity(sha256, size)
            created = item.get("created", time.time())
            parsed_files[path] = (path, sha256, size, created)
        parsed_locations = []
        for item in locations:
            if not isinstance(item, dict):
                raise CatalogError("Invalid catalog location entry")
            path = safe_relative(item.get("path"))
            if path not in parsed_files:
                raise CatalogError("Location without a file entry")
            account = item.get("account")
            remote = item.get("remote")
            relpath = safe_relative(item.get("relpath"))
            version = item.get("version")
            size = item.get("size")
            kind = item.get("kind")
            self._validate_location(account, remote, relpath, version, size)
            if kind not in RELATION_KINDS:
                raise CatalogError("Invalid location kind")
            if size != parsed_files[path][2]:
                raise CatalogError("Location size does not match its file")
            verified_at = item.get("verified_at", time.time())
            parsed_locations.append((path, account, kind, remote, relpath, size, version, verified_at))
        with self._connect() as conn:
            conn.execute("DELETE FROM locations")
            conn.execute("DELETE FROM files")
            conn.executemany("INSERT INTO files(path, sha256, size, created) VALUES (?,?,?,?)",
                             list(parsed_files.values()))
            conn.executemany("""
                INSERT INTO locations(path, account, kind, remote, relpath, size, version, verified_at)
                VALUES (?,?,?,?,?,?,?,?)
            """, parsed_locations)
        return {"files": len(parsed_files), "locations": len(parsed_locations)}


class MediaReadService:
    """Serve byte ranges from the first readable verified location."""

    def __init__(self, catalog, roots, timeout=15.0):
        self.catalog = catalog
        self.roots = dict(roots)
        self.timeout = timeout
        self._workers = {account: ThreadPoolExecutor(max_workers=4) for account in self.roots}
        self._slots = {account: threading.BoundedSemaphore(4) for account in self.roots}

    def close(self):
        for executor in self._workers.values():
            executor.shutdown(wait=False, cancel_futures=True)

    def _path_for(self, location):
        if location["account"] not in self.roots or not self.roots[location["account"]]:
            raise OSError("Location is not available on this device")
        root = self.roots[location["account"]]
        rel = safe_relative(location["relpath"])
        full = os.path.normpath(os.path.join(root, *rel.split("/")))
        base = os.path.realpath(root)
        if not os.path.realpath(full).startswith(base + os.sep) and os.path.realpath(full) != base:
            raise OSError("Location escapes its mount root")
        return full

    def _read_location(self, path, location, offset, length):
        full = self._path_for(location)
        before = os.stat(full)
        if before.st_size != location["size"]:
            raise OSError("stale: size changed")
        if version_for_stat(before) != location["version"]:
            raise OSError("stale: version changed")
        with open(full, "rb") as handle:
            after = os.fstat(handle.fileno())
            if version_for_stat(after) != location["version"] or after.st_size != location["size"]:
                raise OSError("stale: file changed while opening")
            data = os.pread(handle.fileno(), length, offset)
        if len(data) != length:
            raise OSError("short read")
        return data

    def read_range(self, path, offset, length):
        try:
            safe_relative(path)
        except CatalogError as error:
            raise ReadError(str(error)) from error
        if type(offset) is not int or type(length) is not int or offset < 0 or length < 0:
            raise ReadError("Invalid byte range")
        entry = self.catalog.get_file(path)
        if not entry:
            raise ReadError("Unknown file: " + path)
        if offset > entry["size"] or offset + length > entry["size"]:
            raise ReadError("Range outside the file: " + path)
        if length == 0:
            return b""
        locations = self.catalog.locations(path)
        if not locations:
            raise ReadError("No verified copy readable: " + path)
        reasons = []
        deadline = time.monotonic() + self.timeout
        for index, location in enumerate(locations):
            name = location["account"]
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                reasons.append(f"{name}: timeout")
                break
            slots = self._slots.get(name)
            if slots is None or not slots.acquire(blocking=False):
                reasons.append(f"{name}: unavailable or busy")
                continue
            # A hung FUSE request cannot consume the time or workers reserved for
            # a different account. Its slot is retained until the syscall exits.
            try:
                future = self._workers[name].submit(self._read_location, path, location, offset, length)
            except RuntimeError:
                slots.release()
                reasons.append(f"{name}: reader stopped")
                continue
            future.add_done_callback(lambda _, reservation=slots: reservation.release())
            try:
                return future.result(timeout=remaining / (len(locations) - index))
            except ReadTimeout:
                reasons.append(f"{name}: timeout")
            except (OSError, CatalogError, ValueError) as error:
                reasons.append(f"{name}: {error}")
        raise ReadError("No verified copy readable: " + path + " (" + "; ".join(reasons) + ")")

    def read_all(self, path):
        entry = self.catalog.get_file(path)
        if not entry:
            raise ReadError("Unknown file: " + path)
        return self.read_range(path, 0, entry["size"])
