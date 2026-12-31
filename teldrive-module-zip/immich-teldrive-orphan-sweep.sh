#!/system/bin/sh
# Multi-account orphan sweep for Immich + Teldrive.
# A file is an orphan when no Immich symlink in upload/ points to it on that
# account. Orphans older than 7 days are deleted from primary and backup accounts.
TD_HOME="${TD_HOME:-/data/adb/teldrive-immich}"
if [ -f /data/adb/modules/teldrive-immich/env.sh ]; then
  . /data/adb/modules/teldrive-immich/env.sh
fi
STORAGE="${TD_STORAGE:-${IMMICH_STORAGE:-/data/user/0/dev.homedroid/files/appdata/immich/storage}}"
ACCOUNTS="${TD_ACCOUNTS:-$TD_HOME/accounts.json}"
STAMP="${TD_SWEEP_STAMP:-$TD_HOME/.immich-orphan-sweep.stamp}"
PY="${TD_PY:-$TD_HOME/usr/bin/python3}"
RCLONE="${TD_RCLONE:-$TD_HOME/bin/rclone}"
RCONF="${TD_RCONF:-$TD_HOME/etc/rclone.conf}"
LOG="$TD_HOME/immich-teldrive-mover.log"
MAX_AGE="${TD_SWEEP_MAX_AGE:-604800}"

if [ -f "$STAMP" ]; then
  AGE=$(( $(date +%s) - $(stat -c %Y "$STAMP" 2>/dev/null || echo 0) ))
  [ "$AGE" -lt 86400 ] && exit 0
fi

if [ ! -f "$ACCOUNTS" ]; then exit 0; fi

export SW_HOME="$TD_HOME" SW_STATE="${TD_STATE:-$TD_HOME/.state}" SW_STAMP="$STAMP"
export SW_STORAGE="$STORAGE" SW_ACCOUNTS="$ACCOUNTS" SW_RCLONE="$RCLONE" SW_CONF="$RCONF" SW_LOG="$LOG" SW_MAX_AGE="$MAX_AGE"
export SW_MOUNTS="${TD_SWEEP_MOUNTS_FILE:-/proc/mounts}"
"$PY" - <<'PY'
import contextlib
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path, PurePosixPath
import sqlite3
import subprocess
import time

home = Path(os.environ["SW_HOME"])
state = Path(os.environ["SW_STATE"])
storage = Path(os.environ["SW_STORAGE"])
upload = storage / "upload"
accounts = Path(os.environ["SW_ACCOUNTS"])
log = Path(os.environ["SW_LOG"])
candidate_file = state / "orphan-candidates.json"
layout = json.loads(accounts.read_text()).get("accounts") or []
primaries = {row["rclone_remote"]: row["mount"] for row in layout
          if row.get("role") == "primary" and row.get("mount") and row.get("rclone_remote")}
backups = {row["rclone_remote"] for row in layout if row.get("role") == "backup" and row.get("rclone_remote")}
snapshot = {"primaries": primaries, "backups": sorted(backups), "storage": str(storage)}
mounts = {row[1] for line in Path(os.environ.get("SW_MOUNTS", "/proc/mounts")).read_text().splitlines()
          if len(row := line.split()) > 2 and row[2] == "fuse.rclone"}
mounts = {mount.replace("\\040", " ") for mount in mounts}

if not primaries or any(str(storage / mount) not in mounts for mount in primaries.values()):
    print("sweep: waiting for every primary mount")
    raise SystemExit(0)

def paused():
    return any((state / flag).exists() for flag in (
        "repair-in-progress", "wizard-restart-in-progress", "layout-pending.json", "layout-pending.json.applying"
    ))

with contextlib.ExitStack() as locks:
    try:
        for path in (home / ".immich-teldrive-mover.lockfile", home / ".immich-teldrive-backup.lockfile",
                     state / "backup-engine.lock", state / "storage-layout.lock"):
            handle = locks.enter_context(path.open("a"))
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("sweep: another storage job is active")
        raise SystemExit(0)
    if paused():
        raise SystemExit(0)

    refs = {remote: set() for remote in primaries}
    pending = set()
    stable_prefix = str(storage / ".teldrive-stable") + "/"
    prefixes = {remote: str(storage / mount / "immich" / "upload") + "/"
                for remote, mount in primaries.items()}
    # Stable links and cataloged paths protect files on every account, even
    # when the primary account is unavailable.
    protected = set()
    todo = [upload]
    try:
        while todo:
            directory = todo.pop()
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.is_symlink():
                        target = os.path.normpath(os.path.join(directory, os.readlink(entry.path)))
                        if target.startswith(stable_prefix):
                            protected.add(target[len(stable_prefix):])
                            continue
                        for remote, prefix in prefixes.items():
                            if target.startswith(prefix):
                                refs[remote].add(target[len(prefix):])
                                break
                        else:
                            raise ValueError("unexpected file link target")
                    elif entry.is_dir(follow_symlinks=False):
                        todo.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        pending.add(str(Path(entry.path).relative_to(upload)))
    except (OSError, ValueError):
        print("sweep: file-link scan incomplete; no files deleted")
        raise SystemExit(0)

    catalog_path = state / "media-catalog.sqlite"
    if catalog_path.exists():
        try:
            connection = sqlite3.connect("file:%s?mode=ro" % catalog_path, uri=True, timeout=10)
            with connection:
                for (relpath,) in connection.execute("SELECT relpath FROM locations"):
                    rel = str(relpath)
                    if rel and not rel.startswith("/") and ".." not in PurePosixPath(rel).parts:
                        protected.add(rel)
            connection.close()
        except (OSError, sqlite3.Error):
            print("sweep: catalog unreadable; no files deleted")
            raise SystemExit(0)

    all_refs = set().union(*refs.values())
    if not all_refs and not protected:
        print("sweep: no verified file links; no files deleted")
        raise SystemExit(0)
    try:
        old = json.loads(candidate_file.read_text())
        previous = old["candidates"] if old["layout"] == snapshot else {}
    except (OSError, ValueError, KeyError, TypeError):
        previous = {}
    runner = [os.environ["SW_RCLONE"], "--config", os.environ["SW_CONF"]]
    state_candidates = {}
    cutoff = time.time() - int(os.environ["SW_MAX_AGE"])
    for remote in sorted(set(primaries) | backups):
        keep = (all_refs if remote in backups else refs[remote]) | pending | protected
        try:
            output = subprocess.check_output(runner + ["lsjson", "-R", "--files-only", remote + ":immich/upload"],
                                             stderr=subprocess.DEVNULL, timeout=300)
            items = json.loads(output)
        except (OSError, ValueError, subprocess.SubprocessError):
            print("sweep: a drive listing failed; no files deleted")
            raise SystemExit(0)
        candidates = {}
        for item in items:
            path = item.get("Path", "")
            timestamp = item.get("ModTime", "")
            if not path or path in keep or path.startswith("/") or ".." in PurePosixPath(path).parts:
                continue
            try:
                modified = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                if modified.tzinfo is None:
                    continue
            except (AttributeError, TypeError, ValueError):
                continue
            if modified.timestamp() < cutoff:
                candidates[path] = [timestamp, item.get("Size"), item.get("ID")]
        state_candidates[remote] = candidates
    if paused() or json.loads(accounts.read_text()).get("accounts") != layout:
        print("sweep: layout changed; no files deleted")
        raise SystemExit(0)
    deleted = 0
    with log.open("a") as report:
        for remote, candidates in state_candidates.items():
            for path, version in list(candidates.items()):
                if previous.get(remote, {}).get(path) != version:
                    continue
                try:
                    result = subprocess.run(runner + ["deletefile", remote + ":immich/upload/" + path],
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
                except subprocess.TimeoutExpired:
                    report.write(f"sweep delete timed out on {remote}\n")
                    continue
                if result.returncode:
                    report.write(f"sweep delete failed on {remote}\n")
                else:
                    candidates.pop(path)
                    deleted += 1
        report.write(f"sweep complete: {deleted} deleted; {sum(map(len, state_candidates.values()))} candidates\n")
    temporary = candidate_file.with_suffix(".tmp")
    temporary.write_text(json.dumps({"layout": snapshot, "candidates": state_candidates}))
    temporary.replace(candidate_file)
    Path(os.environ["SW_STAMP"]).touch()
PY
