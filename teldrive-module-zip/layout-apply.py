#!/usr/bin/env python3
"""Adjust storage after a layout change in accounts.json.

Run after the wizard saves a new layout, or after you remove a lost account.
It is safe to run again: a run that has nothing to do makes no changes.

Rules:
- A symlink in upload/ that points to a current "split" mount is left alone.
- A symlink that points to a mount of an account that is no longer a split
  is re-pointed to a current split account (the one with the fewest bytes).
  Its file is copied or moved to that account first:
    * old account is now a backup -> copy (it keeps the file as a backup)
    * old account is gone and reachable -> move (copy then delete)
    * old account is gone and not reachable -> copy from a backup account
- Every current backup account gets a full copy of every split account.

Usage:
  layout-apply.py --plan   show what would happen (no changes)
  layout-apply.py          do the work
Env overrides:
  TD_ACCOUNTS  path to accounts.json
  TD_PREV      path to the previous accounts.json snapshot (default:
               accounts.prev.json next to TD_ACCOUNTS)
  IMMICH_STORAGE, TD_HOME, TD_RCLONE, TD_RCONF
"""
import json
import os
import subprocess
import sys
import time

TD_HOME = os.environ.get("TD_HOME", "/data/adb/teldrive-immich")

def _read_state_media_root():
    td_state = os.environ.get("TD_STATE", os.path.join(TD_HOME, ".state"))
    try:
        with open(os.path.join(td_state, "media_root"), "r", encoding="utf-8") as f:
            v = f.read().strip()
            if v:
                return v
    except Exception:
        pass
    return None

STORAGE = os.environ.get("IMMICH_STORAGE") or os.environ.get("TD_STORAGE") or _read_state_media_root() or "/data/user/0/dev.homedroid/files/appdata/immich/storage"
HOMEDIR = TD_HOME
ACCOUNTS = os.environ.get("TD_ACCOUNTS", os.path.join(os.environ.get("TD_HOME", "/data/adb/teldrive-immich"), "accounts.json"))
PREV = os.environ.get("TD_PREV", ACCOUNTS.replace("accounts.json", "accounts.prev.json"))
RCLONE = os.environ.get("TD_RCLONE", None)
if not RCLONE:
    for _c in (os.path.join(TD_HOME, "bin/rclone"),):
        if os.path.isfile(_c):
            RCLONE = _c
            break
    if not RCLONE:
        RCLONE = "rclone"
RCONF = os.environ.get("TD_RCONF") or os.path.join(TD_HOME, "etc/rclone.conf")
LOG = os.environ.get("TD_LAYOUT_LOG", os.path.join(TD_HOME, "immich-teldrive-layout.log"))
UPLOAD = os.path.join(STORAGE, "upload")
REMOTE_PATH = "immich/upload"

PLAN = "--plan" in sys.argv[1:]
_reachable = {}


def log(msg):
    line = "%s %s" % (time.strftime("%a %b %d %H:%M:%S %Y"), msg)
    print(("[plan] " if PLAN else "") + line)
    if not PLAN:
        try:
            with open(LOG, "a") as f:
                f.write(line + "\n")
        except Exception:
            pass


def load(path):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def rclone(args, timeout=3600):
    try:
        return subprocess.run(
            [RCLONE, "--config", RCONF] + args,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout,
        )
    except Exception as e:
        class R:
            returncode = 1
            stdout = ""
            stderr = str(e)
        return R()


def remote_ok(remote):
    if remote not in _reachable:
        p = rclone(["lsd", remote + ":"], timeout=60)
        _reachable[remote] = (p.returncode == 0)
    return _reachable[remote]


def remote_bytes(remote):
    p = rclone(["size", "--json", remote + ":" + REMOTE_PATH], timeout=300)
    try:
        return int(json.loads(p.stdout).get("bytes") or 0)
    except Exception:
        return 0


def remote_path_exists(remote, path):
    """True if `remote:path` exists (file or directory)."""
    parent = os.path.dirname(path.rstrip("/"))
    name = os.path.basename(path.rstrip("/"))
    if parent:
        p = rclone(["lsd", remote + ":" + parent], timeout=60)
        if p.returncode == 0:
            for line in p.stdout.splitlines():
                parts = line.split()
                if parts and parts[-1] == name:
                    return True
    p = rclone(["ls", remote + ":" + path], timeout=60)
    return p.returncode == 0


def rejigger_links():
    """Yield (link_path, mount, rel) for each symlink in upload/."""
    if not os.path.isdir(UPLOAD):
        return
    storage = os.path.realpath(STORAGE)
    for root, dirs, files in os.walk(UPLOAD):
        for name in files:
            p = os.path.join(root, name)
            if not os.path.islink(p):
                continue
            tgt = os.readlink(p)
            if not os.path.isabs(tgt):
                tgt = os.path.normpath(os.path.join(root, tgt))
            tgt = os.path.normpath(tgt)
            if not tgt.startswith(storage + os.sep):
                continue
            rest = tgt[len(storage) + 1:]
            parts = rest.split(os.sep, 1)
            if len(parts) != 2:
                continue
            mount = parts[0]
            marker = "/" + mount + "/" + REMOTE_PATH + "/"
            if marker not in ("/" + rest):
                continue
            rel = rest.split("/" + REMOTE_PATH + "/", 1)[1]
            yield p, mount, rel


def set_link(link_path, target_abs):
    if PLAN:
        return True
    try:
        rel = os.path.relpath(target_abs, os.path.dirname(link_path))
        tmp = link_path + ".teldrive-new-link"
        if os.path.lexists(tmp):
            os.remove(tmp)
        os.symlink(rel, tmp)
        os.replace(tmp, link_path)
        try:
            os.chown(link_path, 10276, 10276, follow_symlinks=False)
        except Exception:
            pass
        return True
    except Exception as e:
        log("cannot update link %s: %s" % (link_path, e))
        return False


def main():
    data = load(ACCOUNTS)
    if not data.get("accounts"):
        log("accounts file missing or empty: %s" % ACCOUNTS)
        return 1
    prev = load(PREV) or data

    accounts = data.get("accounts", [])
    splits = [a for a in accounts if a.get("role") == "split" and a.get("mount") and a.get("rclone_remote")]
    backups = [a for a in accounts if a.get("role") == "backup" and a.get("rclone_remote")]
    new_ids = {a.get("id") for a in accounts}
    split_mounts = {a["mount"]: a for a in splits}

    old_splits = [a for a in prev.get("accounts", [])
                  if a.get("role") == "split" and a.get("mount") and a.get("rclone_remote")]
    old_by_mount = {a["mount"]: a for a in old_splits}
    old_backup_ids = {a.get("id") for a in prev.get("accounts", []) if a.get("role") == "backup"}

    if not splits:
        log("no split accounts; nothing to do")
        return 1

    # Snapshot of symlinks before changes.
    links = list(rejigger_links())
    todo = [(p, m, rel) for (p, m, rel) in links if m not in split_mounts]
    log("links=%d, need re-point=%d, splits=%s, backups=%s"
        % (len(links), len(todo), [a["id"] for a in splits], [a["id"] for a in backups]))

    # Byte counts for balancing, loaded only if work is needed.
    bytes_by_id = {}

    def target_split(exclude_remote=None):
        if not bytes_by_id:
            for a in splits:
                if a["rclone_remote"] != exclude_remote:
                    bytes_by_id[a["id"]] = remote_bytes(a["rclone_remote"]) if remote_ok(a["rclone_remote"]) else 0
        cand = [a for a in splits if a["rclone_remote"] != exclude_remote] or splits
        return min(cand, key=lambda a: bytes_by_id.get(a["id"], 0))

    failed = 0
    moved = 0
    for link_path, mount, rel in todo:
        old = old_by_mount.get(mount)
        if not old:
            log("skip link to unknown mount %s: %s" % (mount, rel))
            failed += 1
            continue
        old_remote = old["rclone_remote"]
        # Handle mount rename: same account, new mount name.
        new_same = [a for a in splits if a.get("id") == old.get("id")]
        if new_same and new_same[0].get("mount") != mount:
            new_acct = new_same[0]
            target_abs = os.path.join(STORAGE, new_acct["mount"], REMOTE_PATH, rel)
            if set_link(link_path, target_abs):
                moved += 1
                log("renamed mount %s -> %s for %s" % (mount, new_acct["mount"], rel))
            else:
                failed += 1
            continue
        target = target_split(exclude_remote=old_remote)
        t_remote = target["rclone_remote"]

        # Where does the file come from, and do we delete it there?
        src = None
        delete_src = False
        already_on_target = False

        if old.get("id") in old_backup_ids and target.get("id") in old_backup_ids:
            # Target was a backup before, so it already has every file.
            src = None
            already_on_target = True
        elif old.get("id") in new_ids and old.get("role") == "split":
            # Account changed split -> backup: it keeps the file.
            src = old_remote
            already_on_target = (target.get("id") in old_backup_ids)
        elif remote_ok(old_remote):
            # Account is gone (removed) but still reachable: move the file.
            src = old_remote
            delete_src = True
            already_on_target = (target.get("id") in old_backup_ids)
        else:
            # Account is gone and not reachable: restore from a backup.
            for b in backups:
                if remote_ok(b["rclone_remote"]):
                    src = b["rclone_remote"]
                    break
            if not src:
                log("FAILED %s: source %s not reachable and no backup reachable" % (rel, old_remote))
                failed += 1
                continue
            already_on_target = (target.get("id") in old_backup_ids)

        src_path = "%s:%s/%s" % (src, REMOTE_PATH, rel) if src else None
        dst_path = "%s:%s/%s" % (t_remote, REMOTE_PATH, rel)

        if PLAN:
            how = "already there" if already_on_target else ("move from " + src if delete_src else "copy from " + src)
            log("%s -> %s (%s) via %s" % (rel, target["id"], how, mount))
            continue

        if not already_on_target and src:
            if not remote_path_exists(src, REMOTE_PATH + "/" + rel):
                log("nothing to copy for %s (source missing); re-pointing only" % rel)
                already_on_target = True
            else:
                if delete_src:
                    p = rclone(["moveto", src_path, dst_path])
                else:
                    p = rclone(["copyto", src_path, dst_path])
                if p.returncode != 0:
                    log("FAILED %s: %s -> %s (%s)" % (rel, src, t_remote, (p.stderr or "").strip()[-200:]))
                    failed += 1
                    continue

        try:
            size = os.path.getsize(link_path)
        except Exception:
            size = 0
        target_abs = os.path.join(STORAGE, target["mount"], REMOTE_PATH, rel)
        if not set_link(link_path, target_abs):
            failed += 1
            continue
        bytes_by_id[target["id"]] = bytes_by_id.get(target["id"], 0) + size
        moved += 1
        log("moved %s from %s to %s" % (rel, mount, target["id"]))

    # Fill every backup account from every split account.
    for b in backups:
        b_remote = b["rclone_remote"]
        if not remote_ok(b_remote):
            log("backup %s not reachable; skipped" % b["id"])
            failed += 1
            continue
        for s in splits:
            s_remote = s["rclone_remote"]
            if not remote_ok(s_remote):
                continue
            if not remote_path_exists(s_remote, REMOTE_PATH):
                log("backup copy %s -> %s: source empty, skipped" % (s["id"], b["id"]))
                continue
            if PLAN:
                log("backup copy %s -> %s" % (s["id"], b["id"]))
                continue
            p = rclone(["copy", s_remote + ":" + REMOTE_PATH, b_remote + ":" + REMOTE_PATH,
                        "--timeout", "10m", "--contimeout", "1m"])
            if p.returncode != 0:
                log("FAILED backup copy %s -> %s: %s" % (s["id"], b["id"], (p.stderr or "").strip()[-200:]))
                failed += 1
            else:
                log("backup copy %s -> %s done" % (s["id"], b["id"]))

    log("done: re-pointed=%d failed=%d" % (moved, failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
