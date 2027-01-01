#!/usr/bin/env python3
"""Adjust storage after a layout change in accounts.json.

Run after the wizard saves a new layout, or after you remove a lost account.
It is safe to run again: a run that has nothing to do makes no changes.

Rules:
- A symlink in upload/ that points to a current "primary" mount is left alone.
- A symlink that points to a mount of an account that is no longer a primary
  is re-pointed to a current primary account selected consistently for the file.
  Its file is copied to that account first:
    * old account is now a backup -> copy (it keeps the file as a backup)
    * old account is gone and reachable -> copy, keeping the source
    * old account is gone and not reachable -> copy from a backup account
- Every current backup account gets a full copy of every primary account.

Usage:
  layout-apply.py --plan   show what would happen (no changes)
  layout-apply.py          do the work
Env overrides:
  TD_ACCOUNTS  path to accounts.json
  TD_PREV      path to the previous accounts.json snapshot (default:
               accounts.prev.json next to TD_ACCOUNTS)
  IMMICH_STORAGE, TD_HOME, TD_RCLONE, TD_RCONF
"""
import fcntl
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import hashlib
import json
import os
import re
import runpy
import signal
import subprocess
import sys
import time

from rclone_mount import verify_mounted_file
from storage_retirement import cleanup_retired_accounts, retirement_records
from media_read_catalog import CatalogError, MediaCatalog, version_for_stat
from media_read_mount import STABLE_NAME
import storage_switch_job

TD_HOME = os.environ.get("TD_HOME", "/data/adb/teldrive-immich")


def refresh_stable_directory_cache(path):
    target = os.fsencode(path)
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as handle:
                args = handle.read().rstrip(b"\0").split(b"\0")
            if (os.path.basename(args[0]) == b"rclone" and b"mount" in args
                    and b":http:" in args and target in args):
                os.kill(int(pid), signal.SIGHUP)
                time.sleep(2)
                return
        except OSError:
            continue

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
COMMIT = os.environ.get("TD_LAYOUT_COMMIT")
STATE_DIR = os.environ.get("TD_STATE", os.path.join(TD_HOME, ".state"))
RETIREMENTS = os.path.join(STATE_DIR, "storage-retirement.json")
MISSING_ORIGINALS = os.path.join(STATE_DIR, "retired-missing-originals.json")
SWITCH_PAUSE = os.path.join(STATE_DIR, "layout-switch-pause")
JOB_LOCKS = (os.path.join(TD_HOME, ".immich-teldrive-mover.lockfile"),
             os.path.join(TD_HOME, ".immich-teldrive-backup.lockfile"),
             os.path.join(STATE_DIR, "backup-engine.lock"))
SWITCH_SECONDS_PER_FILE = 1.0
SWITCH_FINAL_GAP = 100
SWITCH_FINAL_BYTES = 256 * 1024 * 1024
SWITCH_CHECKPOINT = None
_reachable = {}


def log(msg):
    line = "%s %s" % (time.strftime("%a %b %d %H:%M:%S %Y"), msg)
    print(("[plan] " if PLAN else "") + line, flush=True)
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


def unmount_retired_primary(mount):
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", mount):
        raise OSError("Invalid retired mount name")
    path = os.path.join(STORAGE, mount)
    if os.path.ismount(path):
        with open("/proc/mounts", encoding="utf-8") as handle:
            expected = any(row[1].replace("\\040", " ") == path and row[2] == "fuse.rclone"
                           for row in map(str.split, handle) if len(row) >= 3)
        if not expected:
            raise OSError("Retired path is not a Teldrive mount")
        result = subprocess.run(["umount", path], capture_output=True, timeout=8)
        if result.returncode or os.path.ismount(path):
            raise OSError("Retired mount is busy")
    try:
        os.rmdir(path)
    except OSError:
        # A nonempty directory may hold files that are outside our scope.
        pass


def finish_retirements(active, engine):
    queued = load(RETIREMENTS).get("accounts", [])
    if not queued:
        return
    try:
        pending = cleanup_retired_accounts(queued, active, RCONF, unmount_retired_primary,
                                           engine["revoke_retired_storage_key"])
        retired_remotes = {a["rclone_remote"] for a in queued} - {a.get("rclone_remote") for a in active}
        journal_path = os.path.join(STATE_DIR, "pending-moves.json")
        journal = load(journal_path)
        remaining = {rel: target for rel, target in journal.items()
                     if not isinstance(target, list) or len(target) != 2 or target[1] not in retired_remotes}
        if remaining != journal:
            engine["_save_private_state"](journal_path, json.dumps(remaining))
        preferences = engine["load_cfg"]()
        changed = False
        for field in ("destinations", "recovery_destinations"):
            choices = preferences.get(field)
            if isinstance(choices, list):
                kept = [remote for remote in choices if remote not in retired_remotes]
                if choices != kept:
                    preferences[field] = kept
                    changed = True
        if changed:
            engine["save_cfg"](preferences)
        engine["_save_private_state"](RETIREMENTS, json.dumps({"accounts": pending}))
        if pending:
            log("Storage changed. Retirement cleanup pending for: " + ", ".join(a["id"] for a in pending))
        else:
            log("Retired account mounts and managed connections removed")
    except (OSError, ValueError, subprocess.SubprocessError):
        log("Storage changed. Retirement cleanup is queued for retry.")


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


def remote_path_exists(remote, path):
    """True if `remote:path` exists (file or directory)."""
    result = rclone(["lsjson", "--stat", remote + ":" + path], timeout=30)
    if result.returncode:
        return False
    try:
        return isinstance(json.loads(result.stdout), dict)
    except ValueError:
        return False


def _remote_inventory(remote):
    output = rclone(["lsjson", "-R", "--files-only", "--hash", "--hash-type", "teldrive",
                     remote + ":" + REMOTE_PATH], timeout=180)
    if output.returncode:
        raise ValueError(f"Could not list media on {remote}.")
    entries = json.loads(output.stdout)
    return {entry["Path"]: (entry["Size"], (entry.get("Hashes") or {}).get("teldrive"))
            for entry in entries if entry["Path"] != ".immich"}


def primary_coverage_gap(old_primaries, target, inventories=None):
    destination = _remote_inventory(target["rclone_remote"])
    if inventories is not None:
        inventories[target["rclone_remote"]] = destination
    checked = 0
    missing = []
    for account in old_primaries:
        remote = account["rclone_remote"]
        original = _remote_inventory(remote)
        if inventories is not None:
            inventories[remote] = original
        for path, identity in original.items():
            checked += 1
            if not identity[1] or destination.get(path) != identity:
                missing.append({"path": path, "size": int(identity[0] or 0),
                                "remote": remote, "account": account.get("id", "")})
    return missing, checked


def verify_primary_coverage(old_primaries, target, inventories=None):
    """Require matching sizes and stored hashes before consolidating primaries."""
    try:
        missing, checked = primary_coverage_gap(old_primaries, target, inventories)
    except (ValueError, KeyError, TypeError) as error:
        log(f"BLOCKED: could not verify primary coverage: {error}")
        return False
    if missing:
        log(f"BLOCKED: {len(missing)} of {checked} existing primary files lack a matching copy on the proposed primary.")
        return False
    log(f"Primary coverage verified by stored hash and size for {checked} existing primary files.")
    return True


def estimate_switch_seconds(missing):
    return max(15, int(len(missing) * SWITCH_SECONDS_PER_FILE) + 15)


def exceeds_final_gap(missing):
    return len(missing) > SWITCH_FINAL_GAP or sum(item["size"] for item in missing) > SWITCH_FINAL_BYTES


def format_size(size):
    size = float(size or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return ("%d %s" % (size, unit)) if unit == "B" else ("%.1f %s" % (size, unit))
        size /= 1024


def format_duration(seconds):
    seconds = int(seconds or 0)
    if seconds < 60:
        return "%d sec" % seconds
    if seconds < 3600:
        return "%d min" % ((seconds + 59) // 60)
    return "%d h %d min" % (seconds // 3600, (seconds % 3600) // 60)


def pause_new_uploads():
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(os.path.join(STATE_DIR, "layout-switch-pause"), "w", encoding="utf-8") as handle:
        handle.write(str(int(time.time())))


def resume_new_uploads():
    try:
        os.unlink(os.path.join(STATE_DIR, "layout-switch-pause"))
    except FileNotFoundError:
        pass


def wait_for_job_locks(paths, timeout):
    deadline = time.time() + timeout
    while True:
        stack = ExitStack()
        try:
            for path in paths:
                handle = stack.enter_context(open(path, "a"))
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return stack
        except BlockingIOError:
            stack.close()
            if time.time() >= deadline:
                return None
            time.sleep(1)


def wait_for_storage_mounts(expected, attempts=90, sleep_seconds=2):
    """Wait until all expected fuse.rclone mounts are present."""
    expected = set(expected or ())
    for _ in range(attempts):
        try:
            with open("/proc/mounts", encoding="utf-8") as mounts:
                ready = {fields[1].replace("\040", " ") for fields in map(str.split, mounts)
                         if len(fields) >= 3 and fields[2] == "fuse.rclone"}
        except OSError:
            ready = set()
        if expected <= ready:
            return True
        time.sleep(sleep_seconds)
    return False


def forward_missing_primary(old_primaries, target, *, allow_background_copy=False):
    engine_path = os.path.join(os.path.dirname(__file__), "backup-engine.py")
    try:
        engine = runpy.run_path(engine_path)
        settings = engine["mover_settings"]()
    except Exception as error:
        log("Switch catch-up setup failed: %s" % error)
        return
    target_remote = target["rclone_remote"]
    if not settings.get("telegramReplication") and allow_background_copy:
        copy_remaining_primary(old_primaries, target)
        return 0
    if settings.get("telegramReplication"):
        try:
            from replica_backfill import forward_library
            from telegram_replication import ForwardCooldown, ForwardOutcomeUnknown
        except Exception as error:
            log("Telegram forwarding is unavailable: %s" % error)
            return
        for account in old_primaries:
            source = account["rclone_remote"]
            def progress(done, total):
                log("Switch catch-up %s -> %s: %d/%d forwarded" % (source, target_remote, done, total))
            try:
                count = forward_library(engine, RCLONE, RCONF, STATE_DIR, source, target_remote,
                                        log, progress=progress)
                log("Telegram forwarding %s -> %s indexed %d file(s)" % (source, target_remote, count))
            except ForwardCooldown as error:
                log(f"Switch forwarding is waiting: {error}")
                if SWITCH_CHECKPOINT is not None:
                    return storage_switch_job.CONTINUE
            except ForwardOutcomeUnknown as error:
                log(f"Switch forwarding needs receipt reconciliation: {error}")
                if SWITCH_CHECKPOINT is not None:
                    return 1
            except Exception as error:
                log("Telegram forwarding %s -> %s blocked: %s" % (source, target_remote, error))


def copy_remaining_primary(old_primaries, target):
    target_remote = target["rclone_remote"]
    for account in old_primaries:
        source = account["rclone_remote"]
        log("Copying remaining files %s -> %s with rclone" % (source, target_remote))
        result = rclone(["copy", source + ":" + REMOTE_PATH, target_remote + ":" + REMOTE_PATH,
                         "--immutable", "--checksum", "--timeout", "10m", "--contimeout", "1m"],
                        timeout=3600)
        if result.returncode:
            log("rclone catch-up %s -> %s exit %d: %s" %
                (source, target_remote, result.returncode, (result.stderr or "").strip()[-200:]))


def prepare_confirmed_switch(previous, proposed, checkpoint):
    """Verify copies before the final pause, without changing Immich's catalog."""
    old = [a for a in previous.get("accounts", []) if a.get("role") == "primary"]
    target, = [a for a in proposed.get("accounts", []) if a.get("role") == "primary"]
    remote = target["rclone_remote"]
    missing, _ = primary_coverage_gap(old, target)
    if missing:
        locks = wait_for_job_locks(JOB_LOCKS[1:2], 30)
        if locks is None:
            log("A backup is active. The switch will retry catch-up with the mover active.")
            return storage_switch_job.CONTINUE
        else:
            with locks:
                total_bytes = sum(item["size"] for item in missing)
                log(f"Background catch-up: {len(missing)} files ({format_size(total_bytes)}).")
                result = forward_missing_primary(old, target, allow_background_copy=True)
                if result:
                    return result
    inventory = _remote_inventory(remote)
    path = os.path.join(STATE_DIR, "media-catalog.sqlite")
    if not os.path.isfile(path):
        remaining, _ = primary_coverage_gap(old, target)
        if exceeds_final_gap(remaining):
            return storage_switch_job.CONTINUE if len(remaining) < len(missing) else 1
        return 0
    snapshot = MediaCatalog(path).export_data()
    files = {file["path"]: file for file in snapshot["files"]}
    verified = checkpoint.verified_identities()
    jobs = []
    seen = set()
    old_ids = {a["id"] for a in old}
    for location in snapshot["locations"]:
        relative = location["path"]
        if relative in seen or location["account"] not in old_ids or location["kind"] != "primary":
            continue
        seen.add(relative)
        expected = files.get(relative)
        size, digest = inventory.get(relative, (None, None))
        if expected and size == expected["size"] and digest:
            job = (relative, size, digest, expected["sha256"])
            if job not in verified:
                jobs.append(job)

    def verify(job):
        relative, _, _, expected = job
        result = rclone(["hashsum", "SHA-256", f"{remote}:{REMOTE_PATH}/{relative}", "--download"], timeout=120)
        values = result.stdout.split()
        return result.returncode == 0 and bool(values) and values[0].lower() == expected

    verify_bytes = sum(job[1] for job in jobs)
    log(f"Preparing {len(jobs)} remaining content checks ({format_size(verify_bytes)}) while the mover stays active.")
    failed = 0
    verified_bytes = 0
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=4) as executor:
        for count, (job, passed) in enumerate(zip(jobs, executor.map(verify, jobs)), 1):
            if passed:
                checkpoint.record(*job)
                verified_bytes += job[1]
            else:
                failed += 1
            if count % 100 == 0 or count == len(jobs):
                elapsed = time.monotonic() - started
                estimate = ""
                if verified_bytes and not failed and elapsed >= 5 and count < len(jobs):
                    remaining_seconds = elapsed * (verify_bytes - verified_bytes) / verified_bytes
                    estimate = f" About {format_duration(remaining_seconds)} left at the measured rate."
                log(f"Background content checks {count}/{len(jobs)} ({format_size(verified_bytes)} verified).{estimate}")
    remaining, _ = primary_coverage_gap(old, target)
    if exceeds_final_gap(remaining) or failed > SWITCH_FINAL_GAP:
        log(f"Leaving the mover active: {len(remaining)} missing copies, {failed} content checks need retry.")
        return storage_switch_job.CONTINUE if len(remaining) < len(missing) else 1
    return 0


def rejigger_links():
    """Yield (link_path, mount, rel) for each symlink in upload/."""
    if not os.path.isdir(UPLOAD):
        return
    storage = os.path.realpath(STORAGE)
    pending = [UPLOAD]
    while pending:
        root = pending.pop()
        try:
            with os.scandir(root) as iterator:
                entries = list(iterator)
        except OSError:
            continue
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                pending.append(entry.path)
                continue
            if not entry.is_symlink():
                continue
            p = entry.path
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
            if mount == STABLE_NAME:
                yield p, mount, parts[1]
                continue
            marker = "/" + mount + "/" + REMOTE_PATH + "/"
            if marker not in ("/" + rest):
                continue
            rel = rest.split("/" + REMOTE_PATH + "/", 1)[1]
            yield p, mount, rel


def reconcile_stable_links(paths, old_primaries, primaries, backups, known_missing, approved_missing,
                           inventories=None):
    remaining = {a["id"]: a for a in primaries + backups}
    retired = {a["id"] for a in old_primaries if a["id"] not in remaining or remaining[a["id"]]["role"] != "primary"}
    if not paths or not retired:
        return 0, {}
    catalog_path = os.path.join(STATE_DIR, "media-catalog.sqlite")
    if not os.path.isfile(catalog_path):
        log("BLOCKED: the stable media catalog is missing. Restore it before retiring a primary.")
        return 1, {}
    catalog = MediaCatalog(catalog_path)
    primary_by_id = {a["id"]: a for a in primaries}
    readable_remotes = {a["rclone_remote"] for a in old_primaries + primaries + backups}
    failed, missing = 0, {}
    verify_jobs = []
    checked_identities = SWITCH_CHECKPOINT.verified_identities() if SWITCH_CHECKPOINT is not None else set()

    def verify_original(job):
        rel, file, target, target_rel = job
        dst_path = f"{target['rclone_remote']}:{REMOTE_PATH}/{target_rel}"
        try:
            identity = (inventories or {}).get(target["rclone_remote"], {}).get(target_rel)
            if not (identity and identity[0] == file["size"]
                    and (target_rel, *identity, file["sha256"]) in checked_identities):
                result = rclone(["hashsum", "SHA-256", dst_path, "--download"], timeout=120)
                hashes = result.stdout.split()
                if result.returncode or not hashes or hashes[0].lower() != file["sha256"]:
                    raise OSError("destination content does not match")
                if SWITCH_CHECKPOINT is not None and identity and identity[0] == file["size"]:
                    SWITCH_CHECKPOINT.record(target_rel, file["size"], identity[1], file["sha256"])
            mount = os.path.join(STORAGE, target["mount"])
            path = os.path.join(mount, REMOTE_PATH, target_rel)
            verify_mounted_file(RCLONE, mount, path, file["size"])
            return version_for_stat(os.stat(path)), None
        except (OSError, CatalogError, subprocess.SubprocessError) as error:
            return None, error

    def record_verified(job, result):
        rel, file, target, target_rel = job
        version, error = result
        try:
            if error is not None:
                raise error
            catalog.put_primary(rel, file["sha256"], file["size"], target["id"],
                                target["rclone_remote"], target_rel, version)
        except (OSError, CatalogError, subprocess.SubprocessError) as error:
            log(f"BLOCKED: could not secure stable original {rel}: {error}")
            return 1
        return 0

    snapshot = catalog.export_data()
    files = {file["path"]: file for file in snapshot["files"]}
    locations_by_path = {}
    for location in snapshot["locations"]:
        locations_by_path.setdefault(location["path"], []).append(location)
    ordered = sorted(set(paths))
    total = len(ordered)
    checked = 0
    for rel in ordered:
        checked += 1
        if not PLAN and (checked % 100 == 0 or checked == total):
            log(f"Checking stable originals {checked}/{total}...")
        file = files.get(rel)
        locations = sorted(locations_by_path.get(rel, ()), key=lambda loc: loc["kind"] != "primary")
        if not file or not locations:
            if known_missing.get(rel) == STABLE_NAME:
                continue
            log("BLOCKED: stable original has no verified locations: " + rel)
            failed += 1
            continue
        if not any(loc["account"] in retired and loc["kind"] == "primary" for loc in locations):
            continue
        sources = [
            loc for loc in locations if loc["remote"] in readable_remotes and remote_ok(loc["remote"])
            and (loc["relpath"] in inventories[loc["remote"]]
                 if inventories is not None and loc["remote"] in inventories
                 else remote_path_exists(loc["remote"], REMOTE_PATH + "/" + loc["relpath"]))
        ]
        if not sources:
            if PLAN:
                log("RETIREMENT_MISSING " + json.dumps(rel))
            elif rel in approved_missing:
                missing[rel] = STABLE_NAME
                log("Retired without a readable copy: " + rel)
            else:
                log("BLOCKED: stable original has no readable copy: " + rel)
                failed += 1
            continue
        existing = next((loc for loc in sources if loc["account"] in primary_by_id
                         and loc["remote"] == primary_by_id[loc["account"]]["rclone_remote"]), None)
        targets = sorted(primaries, key=lambda a: a["id"])
        index = int.from_bytes(hashlib.sha256(os.fsencode(rel)).digest()[:8], "big")
        target = primary_by_id[existing["account"]] if existing else targets[index % len(targets)]
        target_rel = existing["relpath"] if existing else rel
        if PLAN:
            if checked % 100 == 0 or checked == total:
                log(f"Checking stable originals {checked}/{total}...")
            continue
        job = (rel, file, target, target_rel)
        target_inventory = inventories.get(target["rclone_remote"], {}) if inventories is not None else {}
        if inventories is not None and target_rel in target_inventory:
            verify_jobs.append(job)
            continue
        source = sources[0]
        src_path = f"{source['remote']}:{REMOTE_PATH}/{source['relpath']}"
        dst_path = f"{target['rclone_remote']}:{REMOTE_PATH}/{target_rel}"
        try:
            if not existing and rclone(["copyto", src_path, dst_path, "--immutable", "--checksum"]).returncode:
                raise OSError("copy failed")
        except (OSError, CatalogError, subprocess.SubprocessError) as error:
            log(f"BLOCKED: could not secure stable original {rel}: {error}")
            failed += 1
            continue
        failed += record_verified(job, verify_original(job))
    if verify_jobs:
        log(f"Checking {len(verify_jobs)} originals on the proposed primary.")
        with ThreadPoolExecutor(max_workers=8) as executor:
            for indexed, (job, result) in enumerate(zip(verify_jobs, executor.map(verify_original, verify_jobs)), 1):
                failed += record_verified(job, result)
                if indexed % 100 == 0 or indexed == len(verify_jobs):
                    log(f"Content checks {indexed}/{len(verify_jobs)} complete, {failed} failed.")
    return failed, missing


def set_link(link_path, target_abs):
    if PLAN:
        return True
    try:
        if COMMIT:
            mount = os.path.join(STORAGE, os.path.relpath(target_abs, STORAGE).split(os.sep, 1)[0])
            verify_mounted_file(RCLONE, mount, target_abs)
        rel = os.path.relpath(target_abs, os.path.dirname(link_path))
        tmp = link_path + ".teldrive-new-link"
        if os.path.lexists(tmp):
            os.remove(tmp)
        owner = os.lstat(link_path)
        os.symlink(rel, tmp)
        try:
            os.chown(tmp, owner.st_uid, owner.st_gid, follow_symlinks=False)
            if os.path.exists("/system/bin/getprop"):
                context = subprocess.check_output(["ls", "-dZ", UPLOAD], text=True, timeout=5)
                label = next(token for token in context.split() if token.startswith("u:object_r:"))
                subprocess.run(["chcon", "-h", label, tmp], check=True, timeout=5)
            os.replace(tmp, link_path)
        finally:
            if os.path.islink(tmp):
                os.unlink(tmp)
        return True
    except Exception as e:
        log("cannot update link %s: %s" % (link_path, e))
        return False


def main():
    if COMMIT:
        with open(ACCOUNTS, "rb") as proposal:
            if hashlib.sha256(proposal.read()).hexdigest() != os.environ["TD_LAYOUT_FINGERPRINT"]:
                log("The storage draft changed. Preview it again.")
                return 1
    data = load(ACCOUNTS)
    if not data.get("accounts"):
        log("accounts file missing or empty: %s" % ACCOUNTS)
        return 1
    prev = load(PREV) or data

    accounts = data.get("accounts", [])
    primaries = [a for a in accounts if a.get("role") == "primary" and a.get("mount") and a.get("rclone_remote")]
    backups = [a for a in accounts if a.get("role") == "backup" and a.get("rclone_remote")]
    primary_mounts = {a["mount"]: a for a in primaries}

    old_primaries = [a for a in prev.get("accounts", [])
                  if a.get("role") == "primary" and a.get("mount") and a.get("rclone_remote")]
    old_by_mount = {a["mount"]: a for a in old_primaries}

    if not primaries:
        log("no primary account; nothing to do")
        return 1
    unavailable = [a["id"] for a in primaries + backups if not remote_ok(a["rclone_remote"])]
    if unavailable:
        log("BLOCKED: sign in and check the connection for account(s) " + ", ".join(unavailable))
        return 1
    previous_roles = {a["id"]: a.get("role") for a in prev.get("accounts", [])}
    backup_ids = {a["id"] for a in backups}
    promoting_backup = (len(primaries) == 1
                        and previous_roles.get(primaries[0]["id"]) == "backup")
    consolidation = promoting_backup and all(a["id"] in backup_ids for a in old_primaries)
    inventories = {} if promoting_backup else None
    if promoting_backup:
        if PLAN:
            try:
                missing, checked = primary_coverage_gap(old_primaries, primaries[0], inventories)
            except (ValueError, KeyError, TypeError) as error:
                log(f"BLOCKED: could not verify primary coverage: {error}")
                return 1
            seconds = estimate_switch_seconds(missing)
            total_bytes = sum(item["size"] for item in missing)
            log("SWITCH_GAP " + json.dumps({"files": len(missing), "bytes": total_bytes,
                                             "seconds": seconds}))
            if missing:
                log(f"{len(missing)} of {checked} files ({format_size(total_bytes)}) need a copy to "
                    f"{primaries[0]['id']} before it can become primary. "
                    f"Estimated time: about {format_duration(seconds)}.")
            else:
                log(f"Primary coverage verified by stored hash and size for {checked} existing primary files.")
        else:
            try:
                missing, checked = primary_coverage_gap(old_primaries, primaries[0], inventories)
            except (ValueError, KeyError, TypeError) as error:
                log(f"BLOCKED: could not verify primary coverage: {error}")
                return 1
            if SWITCH_CHECKPOINT is not None and exceeds_final_gap(missing):
                log("The final gap grew while the mover was active. Returning to background preparation.")
                return storage_switch_job.CONTINUE
            if missing:
                total_bytes = sum(item["size"] for item in missing)
                seconds = estimate_switch_seconds(missing)
                log(f"New uploads are paused. Copying {len(missing)} files ({format_size(total_bytes)}) "
                    f"to {primaries[0]['id']}. Estimated time: about {format_duration(seconds)}.")
                result = forward_missing_primary(old_primaries, primaries[0])
                if result:
                    return result
                try:
                    missing, checked = primary_coverage_gap(old_primaries, primaries[0], inventories)
                except (ValueError, KeyError, TypeError) as error:
                    log(f"BLOCKED: could not verify primary coverage: {error}")
                    return 1
                if missing and SWITCH_CHECKPOINT is not None:
                    log("Remaining copies need a background catch-up pass. Releasing the mover pause.")
                    return storage_switch_job.CONTINUE
                if missing:
                    copy_remaining_primary(old_primaries, primaries[0])
                    try:
                        missing, checked = primary_coverage_gap(old_primaries, primaries[0], inventories)
                    except (ValueError, KeyError, TypeError) as error:
                        log(f"BLOCKED: could not verify primary coverage: {error}")
                        return 1
            if missing:
                log(f"BLOCKED: {len(missing)} of {checked} existing primary files lack a matching copy on the proposed primary.")
                if COMMIT and not PLAN:
                    try:
                        os.unlink(ACCOUNTS + ".applying")
                    except FileNotFoundError:
                        pass
                return 1
            log(f"Primary coverage verified by stored hash and size for {checked} existing primary files.")
    if COMMIT and not PLAN:
        expected = {os.path.join(STORAGE, a["mount"]) for a in primaries}
        if not wait_for_storage_mounts(expected, 90, 2):
            log("BLOCKED: the proposed storage mounts did not start.")
            return 1

    # Snapshot of symlinks before changes.
    links = list(rejigger_links())
    todo = [(p, m, rel) for (p, m, rel) in links if m not in primary_mounts and m != STABLE_NAME]
    log("links=%d, need re-point=%d, primaries=%s, backups=%s"
        % (len(links), len(todo), [a["id"] for a in primaries], [a["id"] for a in backups]))

    failed = 0
    moved = 0
    retired_ids = {a["id"] for a in old_primaries} - {a["id"] for a in accounts}
    known_missing = load(MISSING_ORIGINALS)
    approved_path = os.environ.get("TD_LAYOUT_CONFIRM_MISSING")
    approved_missing = set(load(approved_path).get("files", [])) if approved_path else set()
    stable_paths = [rel for _, mount, rel in links if mount == STABLE_NAME]
    failed, newly_missing = reconcile_stable_links(stable_paths, old_primaries, primaries, backups,
                                                   known_missing, approved_missing, inventories)
    for link_path, mount, rel in todo:
        old = old_by_mount.get(mount)
        if not old:
            if known_missing.get(rel) == mount:
                continue
            log("skip link to unknown mount %s: %s" % (mount, rel))
            failed += 1
            continue
        old_remote = old["rclone_remote"]
        # Handle mount rename: same account, new mount name.
        new_same = [a for a in primaries if a.get("id") == old.get("id")]
        if new_same and new_same[0].get("mount") != mount:
            new_acct = new_same[0]
            target_abs = os.path.join(STORAGE, new_acct["mount"], REMOTE_PATH, rel)
            if not remote_ok(new_acct["rclone_remote"]):
                log("BLOCKED renamed mount %s: destination is unavailable" % new_acct["mount"])
                failed += 1
            elif set_link(link_path, target_abs):
                moved += 1
                log("renamed mount %s -> %s for %s" % (mount, new_acct["mount"], rel))
            else:
                failed += 1
            continue
        candidates = sorted(primaries, key=lambda a: a["id"])
        targets = [a for a in candidates if a["rclone_remote"] != old_remote] or candidates
        # A file keeps the same destination across preview, apply and retries.
        index = int.from_bytes(hashlib.sha256(os.fsencode(rel)).digest()[:8], "big")
        target = targets[index % len(targets)]
        t_remote = target["rclone_remote"]

        # Preserve the source until the destination and new layout are verified.
        src = None
        if remote_ok(old_remote) and remote_path_exists(old_remote, REMOTE_PATH + "/" + rel):
            src = old_remote
        else:
            for b in backups:
                if remote_ok(b["rclone_remote"]) and remote_path_exists(
                        b["rclone_remote"], REMOTE_PATH + "/" + rel):
                    src = b["rclone_remote"]
                    break
        if not src and old["id"] in retired_ids:
            if PLAN:
                log("RETIREMENT_MISSING " + json.dumps(rel))
                continue
            if rel in approved_missing:
                newly_missing[rel] = mount
                log("Retired without a readable copy: " + rel)
                continue
        if not src or not remote_ok(t_remote):
            log("BLOCKED %s: no readable source or destination is unavailable" % rel)
            failed += 1
            continue

        src_path = "%s:%s/%s" % (src, REMOTE_PATH, rel)
        dst_path = "%s:%s/%s" % (t_remote, REMOTE_PATH, rel)

        if PLAN:
            log("%s -> %s (verify or copy from %s) via %s" % (rel, target["id"], src, mount))
            continue

        if src_path != dst_path:
            p = rclone(["copyto", src_path, dst_path, "--immutable", "--checksum"])
            if p.returncode:
                log("FAILED copy %s from %s to %s" % (rel, src, t_remote))
                failed += 1
                continue
        if not remote_path_exists(t_remote, REMOTE_PATH + "/" + rel):
            log("FAILED verifying destination for %s" % rel)
            failed += 1
            continue

        target_abs = os.path.join(STORAGE, target["mount"], REMOTE_PATH, rel)
        if not set_link(link_path, target_abs):
            failed += 1
            continue
        moved += 1
        log("moved %s from %s to %s" % (rel, mount, target["id"]))

    # Fill every backup account from every primary account.
    for b in ([] if consolidation else backups):
        b_remote = b["rclone_remote"]
        if not remote_ok(b_remote):
            log("backup %s not reachable; skipped" % b["id"])
            failed += 1
            continue
        for s in primaries:
            s_remote = s["rclone_remote"]
            if not remote_ok(s_remote):
                log("BLOCKED backup copy %s -> %s: source is unavailable" % (s["id"], b["id"]))
                failed += 1
                continue
            if not remote_path_exists(s_remote, REMOTE_PATH):
                log("backup copy %s -> %s: source empty, skipped" % (s["id"], b["id"]))
                continue
            if PLAN:
                log("backup copy %s -> %s" % (s["id"], b["id"]))
                continue
            p = rclone(["copy", s_remote + ":" + REMOTE_PATH, b_remote + ":" + REMOTE_PATH,
                        "--immutable", "--checksum", "--timeout", "10m", "--contimeout", "1m"])
            if p.returncode != 0:
                log("FAILED backup copy %s -> %s: %s" % (s["id"], b["id"], (p.stderr or "").strip()[-200:]))
                failed += 1
            else:
                log("backup copy %s -> %s done" % (s["id"], b["id"]))

    log("done: re-pointed=%d failed=%d" % (moved, failed))
    if COMMIT and not PLAN and not failed:
        engine = runpy.run_path(os.path.join(os.path.dirname(__file__), "backup-engine.py"))
        queued = {a["id"]: a for a in load(RETIREMENTS).get("accounts", [])}
        queued.update({a["id"]: a for a in retirement_records(prev.get("accounts", []), accounts, RCONF)})
        if queued:
            engine["_save_private_state"](RETIREMENTS, json.dumps({"accounts": list(queued.values())}))
        if newly_missing:
            known_missing.update(newly_missing)
            engine["_save_private_state"](MISSING_ORIGINALS, json.dumps(known_missing))
        os.replace(ACCOUNTS, COMMIT)
        os.unlink(ACCOUNTS + ".applying")
        finish_retirements(accounts, engine)
    return 1 if failed else 0


def commit_layout():
    """Run the commit-mode storage switch wrapper and return its exit code."""
    pause_switch = False
    try:
        proposed = load(ACCOUNTS).get("accounts", [])
        previous = load(PREV) or {"accounts": proposed}
        previous_roles = {a.get("id"): a.get("role") for a in previous.get("accounts", [])}
        new_primaries = [a for a in proposed if a.get("role") == "primary" and a.get("mount")
                         and a.get("rclone_remote")]
        pause_switch = (len(new_primaries) == 1
                        and previous_roles.get(new_primaries[0]["id"]) == "backup")
    except Exception:
        pause_switch = False
    if pause_switch:
        pause_new_uploads()
    rc = 1
    try:
        locks = wait_for_job_locks(JOB_LOCKS, 900)
        if locks is None:
            log("A mover, backup, or restore job is active. Retry after it completes.")
        else:
            with locks:
                rc = main()
    finally:
        if pause_switch:
            resume_new_uploads()
            if rc != 0:
                try:
                    os.unlink(ACCOUNTS + ".applying")
                except FileNotFoundError:
                    pass
    return rc


def resume_confirmed_switch():
    global ACCOUNTS, PREV, COMMIT, SWITCH_CHECKPOINT
    active = ACCOUNTS
    draft = os.path.join(STATE_DIR, "layout-pending.json")

    def apply(request):
        global SWITCH_CHECKPOINT
        SWITCH_CHECKPOINT = storage_switch_job.VerifiedCopies(
            os.path.join(STATE_DIR, "confirmed-switch-checkpoints.sqlite"), request["job"])
        # A previous worker may have died while holding the final pause.
        # The layout lock is ours now, so let uploads run during preparation.
        marker = draft + ".applying"
        if os.path.isfile(marker):
            os.unlink(marker)
        resume_new_uploads()
        try:
            prepared = prepare_confirmed_switch(load(active), load(draft), SWITCH_CHECKPOINT)
            if prepared:
                return prepared
        except (OSError, ValueError, CatalogError, subprocess.SubprocessError) as error:
            log(f"Background switch preparation could not run: {type(error).__name__}.")
            return 1
        if (storage_switch_job.fingerprint(active) != request["before"]
                or storage_switch_job.fingerprint(draft) != request["target"]):
            log("The active layout or confirmed draft changed during preparation.")
            return 1
        os.environ["TD_LAYOUT_FINGERPRINT"] = request["target"]
        confirmation = os.path.join(STATE_DIR, "layout-confirmed-missing.json")
        storage_switch_job.write_state(confirmation, {"files": request["approvedMissing"]})
        os.environ["TD_LAYOUT_CONFIRM_MISSING"] = confirmation
        storage_switch_job.write_state(draft + ".applying", load(draft))
        return commit_layout()

    ACCOUNTS, PREV, COMMIT = draft, active, active
    result = storage_switch_job.run_switch(STATE_DIR, active, draft, apply)
    marker = draft + ".applying"
    if not os.path.isfile(os.path.join(STATE_DIR, storage_switch_job.PENDING)):
        if os.path.isfile(marker):
            os.unlink(marker)
        resume_new_uploads()
    return result


if __name__ == "__main__":
    state = STATE_DIR
    os.makedirs(state, exist_ok=True)
    with open(os.path.join(state, "storage-layout.lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("A storage change or cleanup is already running.")
            sys.exit(1)
        if "--resume-confirmed" in sys.argv[1:]:
            sys.exit(resume_confirmed_switch())
        if "--finish-retirement" in sys.argv[1:]:
            if os.path.isfile(os.path.join(state, "layout-pending.json.applying")):
                sys.exit(1)
            with ExitStack() as locks:
                try:
                    for name in (os.path.join(TD_HOME, ".immich-teldrive-mover.lockfile"),
                                 os.path.join(TD_HOME, ".immich-teldrive-backup.lockfile"),
                                 os.path.join(state, "backup-engine.lock")):
                        handle = locks.enter_context(open(name, "a"))
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    sys.exit(1)
                active = load(ACCOUNTS).get("accounts", [])
                if not active:
                    sys.exit(1)
                engine = runpy.run_path(os.path.join(os.path.dirname(__file__), "backup-engine.py"))
                finish_retirements(active, engine)
            sys.exit(0)
        if "--migrate-stable" in sys.argv[1:] or "--rollback-stable" in sys.argv[1:]:
            jobs = (os.path.join(TD_HOME, ".immich-teldrive-mover.lockfile"),
                    os.path.join(TD_HOME, ".immich-teldrive-backup.lockfile"),
                    os.path.join(state, "backup-engine.lock"))
            with ExitStack() as locks:
                try:
                    for path in jobs:
                        handle = locks.enter_context(open(path, "a"))
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    log("A mover, backup, or restore job is active. Retry after it completes.")
                    sys.exit(1)
                from media_migration import LinkMigration
                from media_read_mount import is_rclone_mount, stable_dir
                accounts = load(ACCOUNTS)
                if not accounts.get("accounts"):
                    log("accounts file missing or empty: %s" % ACCOUNTS)
                    sys.exit(1)
                limit = None
                if "--limit" in sys.argv[1:]:
                    position = sys.argv.index("--limit")
                    try:
                        limit = int(sys.argv[position + 1])
                    except (IndexError, ValueError):
                        log("Choose a whole number limit.")
                        sys.exit(1)
                    if limit < 0:
                        log("Choose a whole number limit.")
                        sys.exit(1)
                migration = LinkMigration(
                    STORAGE, UPLOAD, STATE_DIR, os.path.join(STATE_DIR, "media-catalog.sqlite"),
                    accounts, check_mounted=lambda: is_rclone_mount(stable_dir(STORAGE)), log=log)
                owner = None
                if "--owner" in sys.argv[1:]:
                    position = sys.argv.index("--owner")
                    owner = sys.argv[position + 1] if position + 1 < len(sys.argv) else ""
                    if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", owner):
                        log("Choose a valid Immich owner ID.")
                        sys.exit(1)
                max_source_bytes = None
                if "--max-source-bytes" in sys.argv[1:]:
                    position = sys.argv.index("--max-source-bytes")
                    try:
                        max_source_bytes = int(sys.argv[position + 1])
                    except (IndexError, ValueError):
                        log("Choose a whole number size limit.")
                        sys.exit(1)
                    if max_source_bytes <= 0:
                        log("Choose a positive size limit.")
                        sys.exit(1)
                try:
                    if "--rollback-stable" in sys.argv[1:]:
                        summary = migration.rollback(plan=PLAN)
                    else:
                        summary = migration.migrate(limit=limit, plan=PLAN,
                                                    video_first="--video-first" in sys.argv[1:], owner=owner,
                                                    max_source_bytes=max_source_bytes,
                                                    refresh_stable=lambda: refresh_stable_directory_cache(stable_dir(STORAGE)))
                except Exception as error:
                    log("stable link migration failed: %s" % error)
                    sys.exit(1)
                log("stable link migration result: " + json.dumps(summary, sort_keys=True))
                sys.exit(0 if not summary.get("failed") else 1)
        if COMMIT and not PLAN:
            sys.exit(commit_layout())
        sys.exit(main())
