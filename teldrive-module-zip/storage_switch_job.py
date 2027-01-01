"""Persist an approved primary switch independently of the wizard session."""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time


PENDING = "confirmed-switch.json"
STATUS = "confirmed-switch-status.json"
CONTINUE = 75


class VerifiedCopies:
    """Remember a full read-back only for the exact target identity checked."""

    def __init__(self, path, job):
        self.path = path
        self.job = job
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS verified (
                    job TEXT, path TEXT, size INTEGER, remote_hash TEXT, expected_sha TEXT,
                    PRIMARY KEY (job, path)
                )
            """)

    def contains(self, path, size, remote_hash, expected_sha):
        if not remote_hash:
            return False
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                "SELECT 1 FROM verified WHERE job=? AND path=? AND size=? AND remote_hash=? AND expected_sha=?",
                (self.job, path, size, remote_hash, expected_sha),
            ).fetchone() is not None

    def record(self, path, size, remote_hash, expected_sha):
        if not remote_hash:
            return
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR REPLACE INTO verified VALUES (?, ?, ?, ?, ?)",
                       (self.job, path, size, remote_hash, expected_sha))

    def verified_identities(self):
        with closing(sqlite3.connect(self.path)) as db:
            return set(db.execute(
                "SELECT path, size, remote_hash, expected_sha FROM verified WHERE job=?",
                (self.job,),
            ))


def fingerprint(path):
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def sync_directory(path):
    directory = os.open(path, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def write_state(path, data):
    fd, temporary = tempfile.mkstemp(dir=Path(path).parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        sync_directory(Path(path).parent)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def read_state(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def queue_switch(state, active, draft, approved_missing):
    state = Path(state)
    request = {
        "job": os.urandom(16).hex(),
        "before": fingerprint(active),
        "target": fingerprint(draft),
        "approvedMissing": approved_missing,
    }
    write_state(state / STATUS, {"job": request["job"], "phase": "queued"})
    write_state(state / PENDING, request)
    return request


def run_switch(state, active, draft, apply):
    """Run under the storage layout lock. A new process can recover a killed run."""
    state = Path(state)
    request = read_state(state / PENDING)
    if request is None:
        return 0
    status_path = state / STATUS
    status = read_state(status_path) or {}
    if status.get("job") == request["job"] and status.get("retryAt", 0) > time.time():
        return 0

    def finish(phase, detail=""):
        if phase == "done":
            with open(active, "rb") as handle:
                os.fsync(handle.fileno())
            sync_directory(Path(active).parent)
        write_state(status_path, {"job": request["job"], "phase": phase, "detail": detail})
        (state / PENDING).unlink(missing_ok=True)
        sync_directory(state)

    active_hash = fingerprint(active)
    if active_hash == request["target"]:
        finish("done")
        return 0
    if active_hash != request["before"] or not Path(draft).exists() or fingerprint(draft) != request["target"]:
        finish("blocked", "The active layout or confirmed draft changed. Review it again.")
        return 1
    attempts = status.get("attempts", 0) if status.get("job") == request["job"] else 0
    write_state(status_path, {"job": request["job"], "phase": "running", "attempts": attempts})
    result = apply(request)
    if fingerprint(active) == request["target"]:
        finish("done")
        return 0
    if result != CONTINUE:
        attempts += 1
    if attempts >= 3:
        finish("blocked", "The switch did not pass verification. Review the job output before retrying.")
    else:
        write_state(status_path, {"job": request["job"], "phase": "waiting", "attempts": attempts,
                                  "retryAt": time.time() + (30 if result == CONTINUE else 300)})
    return result or 1
