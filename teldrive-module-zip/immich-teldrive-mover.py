#!/usr/bin/env python3
"""Multi-account mover for Immich + Teldrive.

Every new file in Immich upload/ goes to the split account with the fewest
bytes and is copied to every backup account. Uses only the Python standard
library and the rclone binary, so no bash is needed.
"""
import fcntl
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import time

TD_HOME = os.environ.get("TD_HOME", "/data/adb/teldrive-immich")
def _read_state_media_root():
    td_home = os.environ.get("TD_HOME", "/data/adb/teldrive-immich")
    td_state = os.environ.get("TD_STATE", os.path.join(td_home, ".state"))
    try:
        with open(os.path.join(td_state, "media_root"), "r", encoding="utf-8") as f:
            v = f.read().strip()
            if v:
                return v
    except Exception:
        pass
    return None

STORAGE = os.environ.get("TD_STORAGE") or os.environ.get("IMMICH_STORAGE") or _read_state_media_root() or "/data/user/0/dev.homedroid/files/appdata/immich/storage"
UPLOAD = os.path.join(STORAGE, "upload")
ACCOUNTS = os.environ.get("TD_ACCOUNTS", os.path.join(TD_HOME, "accounts.json"))
RCLONE = os.environ.get("TD_RCLONE") or os.path.join(TD_HOME, "bin/rclone")
if not os.path.isfile(RCLONE):
    for _c in ("/usr/bin/rclone",):
        if os.path.isfile(_c):
            RCLONE = _c
            break
RCONF = os.environ.get("TD_RCONF") or os.path.join(TD_HOME, "etc/rclone.conf")
LOG = os.path.join(TD_HOME, "immich-teldrive-mover.log")
LOCK = os.path.join(TD_HOME, ".immich-teldrive-mover.lockfile")
BKLOCK = os.path.join(TD_HOME, ".immich-teldrive-backup.lockfile")
OLD_LOCK_DIR = os.path.join(TD_HOME, ".immich-teldrive-mover.lock")
OLD_BKLOCK_DIR = os.path.join(TD_HOME, ".immich-teldrive-backup.lock")
BKSTAMP = os.path.join(TD_HOME, ".immich-teldrive-backup.stamp")
BACKUP_LOG = os.path.join(TD_HOME, "immich-teldrive-backup.log")
TD_STATE = os.environ.get("TD_STATE", os.path.join(TD_HOME, ".state"))
BACKUP_SIZES_FILE = os.path.join(TD_STATE, "mover-backup-sizes.json")
BACKUP_EVERY = int(os.environ.get("TD_BACKUP_SECONDS", "300"))
OWNER = 10276
SIZE_CACHE_FILE = os.path.join(TD_STATE, "mover-sizes.json")
SIZE_CACHE_TTL = 300
FILE_TIMEOUT = 45


class _FuseTimeout(Exception):
    pass


def _alarm_handler(signum, frame):
    raise _FuseTimeout("rclone mount operation timed out")


class _timeout:
    def __init__(self, secs):
        self.secs = secs

    def __enter__(self):
        signal.setitimer(signal.ITIMER_REAL, self.secs)

    def __exit__(self, *a):
        signal.setitimer(signal.ITIMER_REAL, 0)
        return False


def _fix_symlink_label(path, ref_dir):
    """Give a new symlink the same SELinux label as its parent directory.

    The mover runs as root. On Android a root-made symlink gets the wrong
    label (u:object_r:app_data_file:s0 without the app categories) and the
    Immich app cannot read it (EACCES). chcon -h copies the parent label.
    """
    try:
        out = subprocess.check_output(["ls", "-dZ", ref_dir], stderr=subprocess.DEVNULL)
        parts = out.decode("utf-8", "replace").split()
        ctx = None
        for p in parts:
            if p.startswith("u:object_r:"):
                ctx = p
                break
        if ctx:
            subprocess.check_call(["chcon", "-h", ctx, path],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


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


def scan_pending():
    """Find real files in UPLOAD without following symlinks.

    os.walk follows symlinks when checking is_dir(), which touches the
    rclone mount and can hang. Skip symlinks directly.
    """
    pending = []
    stack = [UPLOAD]
    while stack:
        d = stack.pop()
        try:
            it = os.scandir(d)
        except Exception:
            continue
        try:
            for e in it:
                try:
                    if e.is_symlink():
                        continue
                    if e.name == ".immich":
                        continue
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                        continue
                    st = e.stat(follow_symlinks=False)
                    if not stat.S_ISREG(st.st_mode):
                        continue
                    if time.time() - st.st_mtime < 60:
                        continue
                    pending.append((e.path, st.st_size))
                except Exception:
                    continue
        finally:
            try:
                it.close()
            except Exception:
                pass
    return pending


def main():
    rotate(LOG)
    try:
        signal.signal(signal.SIGALRM, _alarm_handler)
    except Exception:
        pass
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
    if not os.path.isdir(UPLOAD) or not os.path.isfile(os.path.join(UPLOAD, ".immich")):
        log("media root invalid or missing .immich marker: %s; skipping" % STORAGE)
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

    # Remove a stale lock directory left by an old version.
    try:
        if os.path.isdir(OLD_LOCK_DIR):
            os.rmdir(OLD_LOCK_DIR)
    except Exception:
        pass
    lock_fh = None
    try:
        lock_fh = open(LOCK, "w")
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        if lock_fh is not None:
            try:
                lock_fh.close()
            except Exception:
                pass
        log("another mover is running; skipping")
        return 0

    try:
        pending = scan_pending()

        bytes_by_mount = {}
        if pending:
            cached = None
            try:
                c = json.load(open(SIZE_CACHE_FILE))
                if time.time() - c.get("ts", 0) < SIZE_CACHE_TTL:
                    cached = c.get("bytes")
            except Exception:
                cached = None
            if isinstance(cached, dict) and all(s[1] in cached for s in active):
                bytes_by_mount = {s[1]: int(cached.get(s[1], 0)) for s in active}
            else:
                for acc_id, mount, remote in active:
                    try:
                        out = subprocess.check_output(
                            [RCLONE, "--config", RCONF, "size", "--json", remote + ":"],
                            stderr=subprocess.DEVNULL, timeout=90)
                        bytes_by_mount[mount] = int(json.loads(out).get("bytes") or 0)
                    except Exception:
                        bytes_by_mount[mount] = 0
                try:
                    os.makedirs(TD_STATE, exist_ok=True)
                    with open(SIZE_CACHE_FILE, "w") as _sf:
                        json.dump({"ts": time.time(), "bytes": bytes_by_mount}, _sf)
                except Exception:
                    pass

        consec_timeouts = 0
        for src, size in pending:
            # Size-stability check: skip files still being written.
            try:
                st2 = os.stat(src, follow_symlinks=False)
                if st2.st_size != size:
                    log("SKIP %s (size changed during scan)" % os.path.relpath(src, UPLOAD))
                    continue
            except Exception:
                continue
            rel = os.path.relpath(src, UPLOAD)
            best = min(active, key=lambda s: bytes_by_mount.get(s[1], 0))
            acc_id, mount, remote = best
            dst = os.path.join(STORAGE, mount, "immich", "upload", rel)
            dirpart = os.path.dirname(rel)
            up = 1 if dirpart in ("", ".") else dirpart.count("/") + 2
            link_target = ("../" * up) + mount + "/immich/upload/" + rel
            ok = False
            timed_out = False
            for attempt in (1, 2, 3):
                try:
                    with _timeout(FILE_TIMEOUT):
                        os.makedirs(os.path.dirname(dst), exist_ok=True)
                        shutil.move(src, dst)
                except _FuseTimeout:
                    timed_out = True
                    log("TIMEOUT %s (rclone mount not responding)" % rel)
                    break
                except Exception:
                    time.sleep(attempt * 10)
                    continue
                try:
                    os.symlink(link_target, src)
                    try:
                        os.chown(src, OWNER, OWNER, follow_symlinks=False)
                    except Exception:
                        pass
                    _fix_symlink_label(src, UPLOAD)
                    log("moved %s to %s" % (rel, remote))
                    bytes_by_mount[mount] = bytes_by_mount.get(mount, 0) + size
                    ok = True
                    break
                except Exception:
                    try:
                        with _timeout(FILE_TIMEOUT):
                            shutil.move(dst, src)
                    except Exception as _mb:
                        log("CRITICAL: file may be lost: %s (move-back failed: %s)" % (rel, _mb))
                    time.sleep(attempt * 10)

            if ok:
                consec_timeouts = 0
                try:
                    os.makedirs(TD_STATE, exist_ok=True)
                    with open(SIZE_CACHE_FILE, "w") as _sf:
                        json.dump({"ts": time.time(), "bytes": bytes_by_mount}, _sf)
                except Exception:
                    pass
            elif timed_out:
                consec_timeouts += 1
                if consec_timeouts >= 3:
                    log("mount unresponsive; aborting this pass")
                    break
            else:
                log("FAILED %s (will retry next pass)" % rel)
    finally:
        try:
            if lock_fh is not None:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
                lock_fh.close()
        except Exception:
            pass

    # Copy new files from each split to each backup account.
    if backups:
        # Cache backup account sizes independently of the copy loop so the bot
        # can show them even if no copy has run yet.
        try:
            _stale = True
            try:
                _c = json.load(open(BACKUP_SIZES_FILE))
                if time.time() - _c.get("ts", 0) < SIZE_CACHE_TTL:
                    _stale = False
            except Exception:
                _stale = True
            if _stale:
                _bs = {}
                for _bid, _bremote in backups:
                    try:
                        _out = subprocess.check_output(
                            [RCLONE, "--config", RCONF, "size", "--json", _bremote + ":"],
                            stderr=subprocess.DEVNULL, timeout=120)
                        _bs[_bremote] = int(json.loads(_out).get("bytes") or 0)
                    except Exception as _e:
                        _bs[_bremote] = 0
                        log("backup size measure failed for %s: %s" % (_bremote, _e))
                try:
                    os.makedirs(TD_STATE, exist_ok=True)
                    with open(BACKUP_SIZES_FILE, "w") as _bf:
                        json.dump({"ts": time.time(), "bytes": _bs}, _bf)
                    log("backup sizes cached: %s" % _bs)
                except Exception as _e:
                    log("backup size cache write failed: %s" % _e)
        except Exception as _e:
            log("backup size cache error: %s" % _e)

        now = int(time.time())
        last = 0
        try:
            with open(BKSTAMP, "r") as f:
                last = int((f.read() or "0").strip())
        except Exception:
            pass
        if now - last >= BACKUP_EVERY:
            try:
                if os.path.isdir(OLD_BKLOCK_DIR):
                    os.rmdir(OLD_BKLOCK_DIR)
            except Exception:
                pass
            bk_fh = None
            try:
                bk_fh = open(BKLOCK, "w")
                fcntl.flock(bk_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except Exception:
                if bk_fh is not None:
                    try:
                        bk_fh.close()
                    except Exception:
                        pass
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
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                            _err = ""
                            try:
                                _err = (p.stderr or b"").decode("utf-8", "replace").strip()
                            except Exception:
                                _err = ""
                            if len(_err) > 200:
                                _err = _err[-200:]
                            try:
                                with open(BACKUP_LOG, "a", encoding="utf-8") as lf:
                                    if _err:
                                        lf.write("%s backup copy %s -> %s exit %d: %s\n" % (
                                            time.strftime("%a %b %d %H:%M:%S %Y"), sremote, bremote, p.returncode, _err))
                                    else:
                                        lf.write("%s backup copy %s -> %s exit %d\n" % (
                                            time.strftime("%a %b %d %H:%M:%S %Y"), sremote, bremote, p.returncode))
                            except Exception:
                                pass
                    # Measure backup remote sizes for the bot display.
                    try:
                        bs = {}
                        for _bid, bremote in backups:
                            try:
                                out = subprocess.check_output(
                                    [RCLONE, "--config", RCONF, "size", "--json", bremote + ":"],
                                    stderr=subprocess.DEVNULL, timeout=120)
                                bs[bremote] = int(json.loads(out).get("bytes") or 0)
                            except Exception:
                                bs[bremote] = 0
                        os.makedirs(TD_STATE, exist_ok=True)
                        with open(BACKUP_SIZES_FILE, "w") as _bf:
                            json.dump({"ts": time.time(), "bytes": bs}, _bf)
                    except Exception:
                        pass
                finally:
                    try:
                        if bk_fh is not None:
                            fcntl.flock(bk_fh, fcntl.LOCK_UN)
                            bk_fh.close()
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
