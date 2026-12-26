#!/usr/bin/env python3
"""Multi-account mover for Immich + Teldrive.

Every new file in Immich upload/ goes to the split account with the fewest
bytes and is copied to every backup account. Uses only the Python standard
library and the rclone binary, so no bash is needed.
"""
import json
import os
import shutil
import subprocess
import sys
import time

TD_HOME = os.environ.get("TD_HOME", "/data/adb/teldrive-immich")
STORAGE = os.environ.get("TD_STORAGE", os.environ.get(
    "IMMICH_STORAGE", "/data/user/0/dev.homedroid/files/appdata/immich/storage"))
UPLOAD = os.path.join(STORAGE, "upload")
ACCOUNTS = os.environ.get("TD_ACCOUNTS", "/data/adb/modules/teldrive-immich/accounts.json")
RCLONE = os.environ.get("TD_RCLONE") or os.path.join(TD_HOME, "bin/rclone")
if not os.path.isfile(RCLONE):
    for _c in ("/data/data/com.termux/files/usr/bin/rclone", "/usr/bin/rclone"):
        if os.path.isfile(_c):
            RCLONE = _c
            break
RCONF = os.environ.get("TD_RCONF") or os.path.join(TD_HOME, "etc/rclone.conf")
if not os.path.isfile(RCONF):
    _alt = "/data/data/com.termux/files/home/.config/rclone/rclone.conf"
    if os.path.isfile(_alt):
        RCONF = _alt
LOG = os.path.join(TD_HOME, "immich-teldrive-mover.log")
LOCK = os.path.join(TD_HOME, ".immich-teldrive-mover.lock")
BKLOCK = os.path.join(TD_HOME, ".immich-teldrive-backup.lock")
BKSTAMP = os.path.join(TD_HOME, ".immich-teldrive-backup.stamp")
BACKUP_LOG = os.path.join(TD_HOME, "immich-teldrive-backup.log")
BACKUP_EVERY = int(os.environ.get("TD_BACKUP_SECONDS", "300"))
OWNER = 10276


def log(msg):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%a %b %d %H:%M:%S %Y"), msg))
    except Exception:
        pass


def rotate(path, limit=2097152):
    try:
        if os.path.isfile(path) and os.path.getsize(path) > limit:
            os.replace(path, path + ".old")
    except Exception:
        pass


def main():
    rotate(LOG)
    if not os.path.isfile(ACCOUNTS):
        log("accounts file missing; skipping")
        return 0
    try:
        with open(ACCOUNTS, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return 0

    splits = []
    backups = []
    for a in data.get("accounts", []):
        rem = a.get("rclone_remote")
        if not rem:
            continue
        if a.get("role") == "split" and a.get("mount"):
            splits.append((a.get("id", ""), a["mount"], rem))
        elif a.get("role") == "backup":
            backups.append((a.get("id", ""), rem))
    if not splits:
        return 0

    try:
        with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as f:
            mounts = f.read()
    except Exception:
        mounts = ""
    active = [s for s in splits if (" %s/%s fuse.rclone " % (STORAGE.rstrip("/"), s[1])) in mounts]
    if not active:
        log("no split mount active; skipping")
        return 0

    try:
        os.mkdir(LOCK)
    except FileExistsError:
        return 0
    except Exception:
        return 0

    try:
        pending = []
        for root, dirs, files in os.walk(UPLOAD):
            if ".immich" in dirs:
                dirs.remove(".immich")
            for name in files:
                p = os.path.join(root, name)
                try:
                    st = os.lstat(p)
                except Exception:
                    continue
                if not os.path.isfile(p) or os.path.islink(p):
                    continue
                if time.time() - st.st_mtime < 60:
                    continue
                pending.append((p, st.st_size))

        bytes_by_mount = {}
        if pending:
            for acc_id, mount, remote in active:
                try:
                    out = subprocess.check_output(
                        [RCLONE, "--config", RCONF, "size", "--json", remote + ":immich/upload"],
                        stderr=subprocess.DEVNULL, timeout=120)
                    bytes_by_mount[mount] = int(json.loads(out).get("bytes") or 0)
                except Exception:
                    bytes_by_mount[mount] = 0

        for src, size in pending:
            rel = os.path.relpath(src, UPLOAD)
            best = min(active, key=lambda s: bytes_by_mount.get(s[1], 0))
            acc_id, mount, remote = best
            dst = os.path.join(STORAGE, mount, "immich", "upload", rel)
            try:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
            except Exception:
                pass
            dirpart = os.path.dirname(rel)
            up = 1 if dirpart in ("", ".") else dirpart.count("/") + 2
            link_target = ("../" * up) + mount + "/immich/upload/" + rel
            ok = False
            for attempt in (1, 2, 3):
                try:
                    shutil.move(src, dst)
                except Exception:
                    time.sleep(attempt * 10)
                    continue
                try:
                    os.symlink(link_target, src)
                    try:
                        os.chown(src, OWNER, OWNER, follow_symlinks=False)
                    except Exception:
                        pass
                    log("moved %s to %s" % (rel, acc_id))
                    bytes_by_mount[mount] = bytes_by_mount.get(mount, 0) + size
                    ok = True
                    break
                except Exception:
                    try:
                        shutil.move(dst, src)
                    except Exception:
                        pass
                    time.sleep(attempt * 10)
            if not ok:
                log("FAILED %s (will retry next pass)" % rel)
    finally:
        try:
            os.rmdir(LOCK)
        except Exception:
            pass

    # Copy new files from each split to each backup account.
    if backups:
        now = int(time.time())
        last = 0
        try:
            with open(BKSTAMP, "r") as f:
                last = int((f.read() or "0").strip())
        except Exception:
            pass
        if now - last >= BACKUP_EVERY:
            try:
                os.mkdir(BKLOCK)
            except Exception:
                return 0
            try:
                with open(BKSTAMP, "w") as f:
                    f.write(str(now))
            except Exception:
                pass
            rotate(BACKUP_LOG)

            def copy_all():
                try:
                    for _bid, bremote in backups:
                        for _sid, _m, sremote in splits:
                            p = subprocess.run(
                                [RCLONE, "--config", RCONF, "copy",
                                 sremote + ":immich/upload", bremote + ":immich/upload",
                                 "--timeout", "10m", "--contimeout", "1m"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                            try:
                                with open(BACKUP_LOG, "a", encoding="utf-8") as lf:
                                    lf.write("%s backup copy %s -> %s exit %d\n" % (
                                        time.strftime("%a %b %d %H:%M:%S %Y"), sremote, bremote, p.returncode))
                            except Exception:
                                pass
                finally:
                    try:
                        os.rmdir(BKLOCK)
                    except Exception:
                        pass

            if hasattr(os, "fork"):
                pid = os.fork()
                if pid == 0:
                    try:
                        os.setsid()
                    except Exception:
                        pass
                    copy_all()
                    os._exit(0)
                else:
                    return 0
            else:
                copy_all()
    return 0


if __name__ == "__main__":
    sys.exit(main())
