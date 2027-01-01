#!/usr/bin/env python3
"""Multi-account mover for Immich + Teldrive.

Every new file in Immich upload/ goes to the primary account with the fewest
bytes and is copied to every backup account. Uses only the Python standard
library and the rclone binary, so no bash is needed.
"""
import fcntl
import hashlib
import json
import os
import re
import runpy
import selectors
import stat
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

from media_read_catalog import CatalogError, MediaCatalog, safe_relative, version_for_stat
from media_read_mount import STABLE_NAME, readable_as_immich, stable_file_path
from rclone_mount import verify_mounted_file
from replica_backfill import forward_library
from telegram_replication import ReplicationError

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
STORAGE_DRAIN = os.path.join(TD_STATE, "storage-drain")
SWITCH_PAUSE = os.path.join(TD_STATE, "layout-switch-pause")
BACKUP_SIZES_FILE = os.path.join(TD_STATE, "mover-backup-sizes.json")
MEDIA_COPY_FILE = os.path.join(TD_STATE, "immich-media-copies.json")
OWNER = 10276
SIZE_CACHE_FILE = os.path.join(TD_STATE, "mover-sizes.json")
SIZE_CACHE_TTL = 300
MOVE_JOURNAL = os.path.join(TD_STATE, "pending-moves.json")
CATALOG_FILE = os.path.join(TD_STATE, "media-catalog.sqlite")
BACKUP_READ_ROOT = os.path.join(TD_HOME, ".stable-backups")


def copy_immich_media(backups, transfers):
    """Keep local originals and optionally generated media on backup drives."""
    try:
        with open(os.path.join(TD_STATE, "backup-config.json"), encoding="utf-8") as handle:
            cfg = json.load(handle)
    except (OSError, ValueError):
        cfg = {}
    folders = ["upload", "library", "profile"]
    if cfg.get("copy_generated") is True:
        folders += ["thumbs", "encoded-video"]
    sources = {}
    for folder in folders:
        source = os.path.join(STORAGE, folder)
        if not os.path.isdir(source):
            continue
        pending = [source]
        while pending:
            path = pending.pop()
            with os.scandir(path) as entries:
                children = list(entries)
            if any(item.name != ".immich" and item.is_file(follow_symlinks=False) for item in children):
                sources[folder] = source
                break
            pending.extend(item.path for item in children if item.is_dir(follow_symlinks=False))
    results = {}
    for _, remote in backups:
        copied = {}
        for folder, source in sources.items():
            result = subprocess.run(
                [RCLONE, "--config", RCONF, "copy", source, f"{remote}:immich-local/{folder}",
                 "--exclude", ".immich", "--transfers", str(transfers), "--timeout", "10m", "--contimeout", "1m"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            if result.returncode == 0:
                copied[folder] = int(time.time())
            with open(BACKUP_LOG, "a", encoding="utf-8") as handle:
                handle.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} local media copy {folder} to {remote}: exit {result.returncode}\n")
        if copied:
            results[remote] = copied
    temp = MEDIA_COPY_FILE + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(results, handle)
    os.replace(temp, MEDIA_COPY_FILE)
    if results:
        stamp = os.path.join(TD_STATE, "immich-media-last-copy")
        with open(stamp + ".tmp", "w", encoding="utf-8") as handle:
            handle.write(str(max(ts for folders in results.values() for ts in folders.values())))
        os.replace(stamp + ".tmp", stamp)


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
            return True
    except Exception:
        pass
    return False


def _file_version(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


UPLOAD_IDLE_SECONDS = 600


def safe_transfer_error(message):
    message = re.sub(r"https?://[^\s]+", "[URL]", str(message))
    message = re.sub(r"\btdk_[A-Za-z0-9_-]+", "[key]", message)
    return " ".join(message.split())[:600]


def run_upload(command, idle_seconds=UPLOAD_IDLE_SECONDS):
    """Wait for an upload as long as rclone reports new bytes."""
    deadline = time.monotonic() + idle_seconds
    most_bytes = 0
    errors = deque(maxlen=3)
    buffer = b""

    def handle_line(raw):
        nonlocal deadline, most_bytes
        line = raw.decode("utf-8", "replace")
        try:
            event = json.loads(line)
        except ValueError:
            errors.append(safe_transfer_error(line))
            return
        if not isinstance(event, dict):
            return
        count = (event.get("stats") or {}).get("bytes")
        if isinstance(count, int) and count > most_bytes:
            most_bytes = count
            deadline = time.monotonic() + idle_seconds
        if event.get("level") in {"error", "critical", "fatal"}:
            errors.append(safe_transfer_error(event.get("msg", "")))

    with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as process:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stderr, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        detail = " | ".join(errors)
                        raise TimeoutError(f"No upload byte progress for {idle_seconds:g}s"
                                           + (f": {detail}" if detail else ""))
                    chunk = os.read(process.stderr.fileno(), 8192)
                    if not chunk:
                        if buffer:
                            handle_line(buffer)
                        break
                    *lines, buffer = (buffer + chunk).split(b"\n")
                    for line in lines:
                        handle_line(line)
            code = process.wait(timeout=max(0.01, deadline - time.monotonic()))
        except BaseException:
            process.kill()
            raise
    if code:
        detail = " | ".join(errors)
        raise OSError(f"rclone exit {code}" + (f": {detail}" if detail else ""))


def sha256_file(path, chunk=1024 * 1024):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def move_verified(src, relative, mount, remote, original, account_id=None, catalog=None):
    """Keep the original until the remote copy and the stable read path are verified."""
    remote_path = f"{remote}:immich/upload/{relative}"
    runner = [RCLONE, "--config", RCONF]
    run_upload(runner + ["copyto", "--immutable", "--checksum", "--use-json-log",
                         "--stats", "15s", "--stats-log-level", "NOTICE", "--timeout", "10m",
                         src, remote_path])
    output = subprocess.check_output(runner + ["lsjson", "--stat", remote_path],
                                     stderr=subprocess.DEVNULL, timeout=25)
    if json.loads(output).get("Size") != original.st_size:
        raise OSError("Remote file size did not match")
    destination = os.path.join(STORAGE, mount, "immich", "upload", relative)
    verify_mounted_file(RCLONE, os.path.join(STORAGE, mount), destination, original.st_size)
    if _file_version(os.stat(src, follow_symlinks=False)) != _file_version(original):
        raise OSError("Local original changed during upload")
    link_target = destination
    if catalog is not None and account_id:
        if os.stat(destination).st_size != original.st_size:
            raise OSError("Mounted destination size did not match")
        checksum = sha256_file(src)
        version = version_for_stat(os.stat(destination))
        catalog.put_primary(relative, checksum, original.st_size, account_id, remote,
                            relative, version)
        stable_path = stable_file_path(STORAGE, relative)
        for delay in (0, 0.25, 1):
            if delay:
                time.sleep(delay)
            if readable_as_immich(stable_path, original.st_size):
                break
        else:
            raise OSError("The stable read path is not readable yet")
        link_target = stable_path
    parent = os.path.dirname(src)
    with tempfile.TemporaryDirectory(prefix=".teldrive-link-", dir=parent) as temp:
        staged = os.path.join(temp, "link")
        os.symlink(os.path.relpath(link_target, parent), staged)
        os.chown(staged, OWNER, OWNER, follow_symlinks=False)
        if not _fix_symlink_label(staged, parent):
            raise OSError("Could not apply the Immich file link security label")
        if _file_version(os.stat(src, follow_symlinks=False)) != _file_version(original):
            raise OSError("Local original changed during upload")
        os.replace(staged, src)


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


def move_pending(pending, active, limit, per_drive, journal, bytes_by_mount, save_journal,
                 save_sizes, catalog=None, *, configured_primaries=None):
    """Keep assignment and journal writes on the scheduler thread."""
    unassigned = deque()
    retry = defaultdict(deque)
    configured_targets = (None if configured_primaries is None
                          else {account[1:] for account in configured_primaries})
    for order, (src, size) in enumerate(pending):
        rel = os.path.relpath(src, UPLOAD)
        item = (order, src, size, rel)
        recorded = journal.get(rel)
        if isinstance(recorded, list) and len(recorded) == 2:
            if configured_targets is not None and tuple(recorded) not in configured_targets:
                unassigned.append(item)
            else:
                retry[tuple(recorded)].append(item)
        elif not recorded:
            unassigned.append(item)

    stalled = set()
    running = {}
    with ThreadPoolExecutor(max_workers=min(limit, per_drive * len(active))) as workers:
        while True:
            busy = Counter(remote for _, _, remote, _, _ in running.values())
            reserved = Counter()
            for _, mount, _, size, _ in running.values():
                reserved[mount] += size
            for _ in range(limit - len(running)):
                while True:
                    if os.path.exists(STORAGE_DRAIN) or os.path.exists(SWITCH_PAUSE):
                        break
                    available = [account for account in active
                                 if busy[account[2]] < per_drive and account[2] not in stalled]
                    saved = [account for account in available if retry[account[1:]]]
                    first = min(saved, key=lambda a: retry[a[1:]][0][0], default=None)
                    if unassigned and (first is None or unassigned[0][0] < retry[first[1:]][0][0]) and available:
                        acc_id, mount, remote = min(available, key=lambda a: bytes_by_mount.get(a[1], 0) + reserved[a[1]])
                        _, src, size, rel = unassigned.popleft()
                    elif first:
                        acc_id, mount, remote = first
                        _, src, size, rel = retry[first[1:]].popleft()
                    else:
                        break
                    try:
                        original = os.stat(src, follow_symlinks=False)
                    except OSError:
                        continue
                    if not stat.S_ISREG(original.st_mode) or original.st_size != size:
                        continue
                    if journal.get(rel) != [mount, remote]:
                        journal[rel] = [mount, remote]
                        save_journal()
                    future = workers.submit(move_verified, src, rel, mount, remote, original,
                                            account_id=acc_id, catalog=catalog)
                    running[future] = (acc_id, mount, remote, size, rel)
                    busy[remote] += 1
                    reserved[mount] += size
                    break
            if not running:
                return
            completed, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in completed:
                acc_id, mount, remote, size, rel = running.pop(future)
                try:
                    future.result()
                except (OSError, ValueError, subprocess.SubprocessError) as error:
                    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
                        stalled.add(remote)
                    log("Local original kept; will retry %s: %s" % (rel, safe_transfer_error(error)))
                    continue
                journal.pop(rel, None)
                save_journal()
                log("moved %s to %s" % (rel, remote))
                bytes_by_mount[mount] = bytes_by_mount.get(mount, 0) + size
                save_sizes()


def eligible_primaries(active, backups, missing):
    """Drop drives without a Telegram session; healthy drives keep working."""
    if not missing:
        return list(active), list(backups)
    missing = set(missing)
    return ([account for account in active if account[2] not in missing],
            [account for account in backups if account[1] not in missing])


def reuse_local_backup(source, backup):
    """Promote matching early backups with a same-remote copy before bulk transfer."""
    runner = [RCLONE, "--config", RCONF, "--retries", "1",
              "--timeout", "10m", "--contimeout", "1m"]
    primary = source + ":immich/upload"
    early = backup + ":immich-local/upload"
    target = backup + ":immich/upload"

    def run(args, timeout):
        return subprocess.run(runner + args, capture_output=True, check=True, timeout=timeout).stdout

    def listing(root, *flags):
        return {item["Path"]: item for item in
                json.loads(run(["lsjson", "-R", "--files-only", *flags, root], 120))}

    try:
        early_files = listing(early, "--hash", "--hash-type", "teldrive")
        if not early_files:
            return 0
        primary_files = listing(primary, "--hash", "--hash-type", "teldrive")
        try:
            target_files = listing(target)
        except subprocess.CalledProcessError:
            target_files = {}
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0

    reused = 0
    for path, item in early_files.items():
        original = primary_files.get(path, {})
        size = item["Size"]
        digest = (item.get("Hashes") or {}).get("teldrive")
        if (size <= 1 or original.get("Size") != size or path in target_files
                or not digest or digest != (original.get("Hashes") or {}).get("teldrive")):
            continue
        try:
            safe_relative(path)
            # A same-backend copy can reuse the existing object. A streamed fallback
            # must fail here and leave the ordinary bulk copy to handle the file.
            run(["copyto", f"{early}/{path}", f"{target}/{path}", "--immutable",
                 "--max-transfer", "1B", "--cutoff-mode", "HARD", "--stats", "0"], 120)
        except (CatalogError, OSError, ValueError, subprocess.SubprocessError):
            continue
        reused += 1
    return reused


def verify_backup_replicas(backups, catalog, root_for=None):
    """Register a backup copy only after its full bytes match the enrolled checksum."""
    if root_for is None:
        root_for = lambda account_id: os.path.join(BACKUP_READ_ROOT, account_id)
    runner = [RCLONE, "--config", RCONF]
    verified = 0
    for account_id, remote in backups:
        try:
            output = subprocess.check_output(
                runner + ["lsjson", "-R", "--files-only", remote + ":immich/upload"],
                stderr=subprocess.DEVNULL, timeout=600)
            items = json.loads(output)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            log("backup verification listing failed for %s: %s" % (remote, error))
            continue
        if not isinstance(items, list):
            continue
        root = root_for(account_id)
        for item in items:
            if not isinstance(item, dict):
                continue
            path = item.get("Path", "")
            try:
                safe_relative(path)
            except CatalogError:
                continue
            entry = catalog.get_file(path)
            if not entry:
                continue
            listed_size = item.get("Size")
            if isinstance(listed_size, int) and listed_size != entry["size"]:
                catalog.remove_location(path, account_id)
                log("backup copy size mismatch for %s on %s; not used for reads" % (path, remote))
                continue
            full = os.path.join(root, *path.split("/"))
            try:
                info = os.stat(full)
            except OSError:
                continue
            if info.st_size != entry["size"]:
                catalog.remove_location(path, account_id)
                log("backup copy size mismatch for %s on %s; not used for reads" % (path, remote))
                continue
            version = version_for_stat(info)
            existing = catalog.get_location(path, account_id)
            if (existing and existing["version"] == version and existing["remote"] == remote
                    and existing["relpath"] == path):
                continue
            try:
                checksum = sha256_file(full)
            except OSError as error:
                log("backup verification read failed for %s on %s: %s" % (path, remote, error))
                continue
            if checksum != entry["sha256"]:
                catalog.remove_location(path, account_id)
                log("backup copy content mismatch for %s on %s; not used for reads" % (path, remote))
                continue
            try:
                catalog.put_replica(path, checksum, info.st_size, account_id, remote, path, version)
            except CatalogError as error:
                log("backup copy not registered for %s on %s: %s" % (path, remote, error))
                continue
            verified += 1
    if verified:
        log("verified %d backup replica(s)" % verified)
    return verified


def main(backup_only=False):
    if os.path.exists(STORAGE_DRAIN) or os.path.exists(SWITCH_PAUSE):
        return 0
    rotate(LOG)
    if not os.path.isfile(ACCOUNTS):
        log("accounts file missing; skipping")
        return 0
    try:
        with open(ACCOUNTS, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return 0

    primaries = []
    backups = []
    for a in data.get("accounts", []):
        rem = a.get("rclone_remote")
        if not rem:
            continue
        if a.get("role") == "primary" and a.get("mount"):
            primaries.append((a.get("id", ""), a["mount"], rem))
        elif a.get("role") == "backup":
            backups.append((a.get("id", ""), rem))
    if not primaries:
        return 0
    if not os.path.isdir(UPLOAD) or not os.path.isfile(os.path.join(UPLOAD, ".immich")):
        log("media root invalid or missing .immich marker: %s; skipping" % STORAGE)
        return 0

    engine = runpy.run_path(os.path.join(os.path.dirname(__file__), "backup-engine.py"))
    settings = engine["mover_settings"]()
    if backup_only and settings.get("telegramReplication"):
        missing = engine["drives_needing_sign_in"](
            [remote for _, _, remote in primaries] + [remote for _, remote in backups])
        sources, destinations = eligible_primaries(primaries, backups, missing)
        if destinations and (sources or len(destinations) > 1):
            return copy_backups(sources, destinations, settings)
        return 0

    try:
        with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as f:
            mounts = f.read()
    except Exception:
        mounts = ""
    active = [s for s in primaries if (" %s/%s fuse.rclone " % (STORAGE.rstrip("/"), s[1])) in mounts]
    if not active:
        log("no primary mount active; skipping")
        return 0

    if backup_only:
        if not backups:
            return 0
        missing = engine["drives_needing_sign_in"](
            [remote for _, _, remote in primaries] + [remote for _, remote in backups])
        sources, destinations = eligible_primaries(primaries, backups, missing)
        if sources and destinations:
            return copy_backups(sources, destinations, settings)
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
        missing = engine["drives_needing_sign_in"](
            [remote for _, _, remote in active] + [remote for _, remote in backups]
        )
        engine["_save_private_state"](os.path.join(TD_STATE, "mover-sign-in.json"),
                                      json.dumps({"checked": time.time(), "drives": missing}))
        if missing:
            log("Telegram sign-in required for " + ", ".join(missing) + "; skipping those drives")
            active, backups = eligible_primaries(active, backups, missing)
            if not active:
                log("No eligible primary drive; keeping local originals")
                return 0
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

        try:
            with open(MOVE_JOURNAL, encoding="utf-8") as handle:
                journal = json.load(handle)
        except (OSError, ValueError):
            journal = {}

        def save_journal():
            os.makedirs(TD_STATE, exist_ok=True)
            with open(MOVE_JOURNAL + ".tmp", "w", encoding="utf-8") as handle:
                json.dump(journal, handle)
            os.replace(MOVE_JOURNAL + ".tmp", MOVE_JOURNAL)

        def save_sizes():
            engine["_save_private_state"](SIZE_CACHE_FILE, json.dumps({"ts": time.time(), "bytes": bytes_by_mount}))

        if pending:
            catalog = MediaCatalog(CATALOG_FILE)
            move_pending(pending, active, settings["maxUploads"], settings["uploadsPerDrive"],
                         journal, bytes_by_mount, save_journal, save_sizes, catalog=catalog,
                         configured_primaries=primaries)
    finally:
        try:
            if lock_fh is not None:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)
                lock_fh.close()
        except Exception:
            pass
    return 0


def copy_backups(primaries, backups, settings):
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
        if now - last >= settings["copyIntervalSeconds"]:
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
            if os.path.exists(STORAGE_DRAIN):
                bk_fh.close()
                return 0
            try:
                with open(BKSTAMP, "w") as f:
                    f.write(str(now))
            except Exception:
                pass
            rotate(BACKUP_LOG)

            def copy_all():
                try:
                    engine = None
                    if settings.get("telegramReplication"):
                        engine = runpy.run_path(os.path.join(os.path.dirname(__file__), "backup-engine.py"))
                        catalog = MediaCatalog(CATALOG_FILE)
                    for _bid, bremote in backups:
                        sources = [(remote, None) for _, _, remote in primaries]
                        if engine is not None:
                            sources += [
                                (remote, account_id) for account_id, remote in backups if remote != bremote
                            ]
                        for sremote, source_backup_id in sources:
                            if settings.get("telegramReplication"):
                                def verified_source(relative):
                                    location = catalog.get_location(relative, source_backup_id)
                                    if (not location or location["kind"] != "replica"
                                            or location["remote"] != sremote or location["relpath"] != relative):
                                        return False
                                    try:
                                        info = os.stat(os.path.join(BACKUP_READ_ROOT, source_backup_id,
                                                                   "immich", "upload", relative))
                                    except OSError:
                                        return False
                                    return (info.st_size == location["size"]
                                            and version_for_stat(info) == location["version"])

                                try:
                                    count = forward_library(
                                        engine, RCLONE, RCONF, TD_STATE, sremote, bremote, log,
                                        verified_source=verified_source if source_backup_id is not None else None,
                                        paused=lambda: os.path.exists(STORAGE_DRAIN) or os.path.exists(SWITCH_PAUSE),
                                    )
                                    log("Telegram forwarding %s -> %s indexed %d file(s)" %
                                        (sremote, bremote, count))
                                except (ReplicationError, CatalogError, OSError, ValueError,
                                        subprocess.SubprocessError) as error:
                                    reason = str(error) if isinstance(error, ReplicationError) else type(error).__name__
                                    log("Telegram forwarding %s -> %s blocked: %s" %
                                        (sremote, bremote, reason))
                                continue
                            reused = reuse_local_backup(sremote, bremote)
                            if reused:
                                log("reused %d local backup file(s) on %s" % (reused, bremote))
                            p = subprocess.run(
                                [RCLONE, "--config", RCONF, "copy",
                                 sremote + ":immich/upload", bremote + ":immich/upload",
                                 "--transfers", str(settings["backupTransfers"]), "--timeout", "10m", "--contimeout", "1m"],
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
                    try:
                        verify_backup_replicas(backups, MediaCatalog(CATALOG_FILE))
                    except Exception as _ve:
                        log("backup replica verification error: %s" % _ve)
                    if settings.get("copyLocalMedia", 1):
                        copy_immich_media(backups, settings["backupTransfers"])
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

            copy_all()
    return 0


if __name__ == "__main__":
    sys.exit(main(backup_only="--backup-only" in sys.argv[1:]))
