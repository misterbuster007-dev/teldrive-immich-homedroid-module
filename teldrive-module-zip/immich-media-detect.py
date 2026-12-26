#!/usr/bin/env python3
"""Detect the real Immich media root on Homedroid.

Prints the detected root (or empty string) and writes it to
$TD_STATE/media_root. Also writes a small JSON summary to
$TD_STATE/media_detect.json.
"""
import json
import os
import sys

TD_HOME = os.environ.get("TD_HOME", "/data/adb/teldrive-immich")
TD_STATE = os.environ.get("TD_STATE", os.path.join(TD_HOME, ".state"))

CANDIDATE_A = "/data/user/0/dev.homedroid/files/appdata/immich/storage"
CANDIDATE_B = "/data/user/0/dev.homedroid/files/images/immich-server/usr/src/app/upload"

IMMICH_SUBDIRS = ["upload", "thumbs", "encoded-video", "library", "profile", "backups"]


def read_proc_environ(pid):
    out = {}
    try:
        with open("/proc/%d/environ" % pid, "rb") as f:
            for part in f.read().split(b"\x00"):
                if b"=" in part:
                    k, v = part.split(b"=", 1)
                    try:
                        out[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
                    except Exception:
                        pass
    except Exception:
        pass
    return out


def find_immich_pid():
    # Prefer a process whose environment carries the media location.
    candidates = []
    try:
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            pid = int(name)
            env = read_proc_environ(pid)
            if "IMMICH_MEDIA_LOCATION" in env or "UPLOAD_LOCATION" in env:
                return pid
            try:
                with open("/proc/%d/cmdline" % pid, "rb") as f:
                    cmd = f.read().replace(b"\x00", b" ").decode("utf-8", "replace")
            except Exception:
                continue
            if "immich" in cmd.lower():
                candidates.append(pid)
    except Exception:
        pass
    # Fall back to a process whose cmdline mentions immich.
    for pid in candidates:
        try:
            with open("/proc/%d/cmdline" % pid, "rb") as f:
                cmd = f.read().replace(b"\x00", b" ").decode("utf-8", "replace")
            if "start.sh" in cmd or "dist/main" in cmd or "main.js" in cmd:
                return pid
        except Exception:
            continue
    return candidates[0] if candidates else None


def valid_root(root):
    if not root or not os.path.isdir(root):
        return False
    for d in IMMICH_SUBDIRS:
        p = os.path.join(root, d)
        if not os.path.isdir(p):
            return False
        if not os.path.isfile(os.path.join(p, ".immich")):
            return False
    return True


def media_stats(root):
    upload = os.path.join(root, "upload")
    count = 0
    total_bytes = 0
    try:
        for r, dirs, files in os.walk(upload):
            for name in files:
                if name == ".immich":
                    continue
                p = os.path.join(r, name)
                try:
                    st = os.stat(p)
                except Exception:
                    continue
                if os.path.isfile(p) and not os.path.islink(p) and st.st_size > 20480:
                    count += 1
                    total_bytes += st.st_size
    except Exception:
        pass
    return count, total_bytes


def scan_storage_for_root():
    """Shallow scan of /storage/emulated/0 for an Immich media root."""
    found = []
    base = "/storage/emulated/0"
    if not os.path.isdir(base):
        return found
    # Walk with limited depth.
    for root, dirs, files in os.walk(base):
        depth = root[len(base):].count(os.sep)
        if depth > 5:
            dirs[:] = []
            continue
        # prune heavy dirs
        dirs[:] = [d for d in dirs if d not in (".thumbnails", "Android", "data") or depth < 2]
        if valid_root(root):
            found.append(root)
            dirs[:] = []  # don't descend into a valid root
    return found


def map_media_location(value):
    if not value:
        return None
    v = value.strip()
    if v == "/data":
        return CANDIDATE_A
    if v in ("/usr/src/app/upload", "/usr/src/app/upload/"):
        return CANDIDATE_B
    # If it points at an upload dir, take parent.
    if v.endswith("/upload"):
        v = v[:-len("/upload")]
    if os.path.isdir(v):
        return v
    return None


def main():
    os.makedirs(TD_STATE, exist_ok=True)
    # Build candidate list.
    candidates = {}
    candidates["appdata"] = CANDIDATE_A
    candidates["image"] = CANDIDATE_B

    pid = find_immich_pid()
    env = read_proc_environ(pid) if pid else {}
    media_loc = env.get("IMMICH_MEDIA_LOCATION") or env.get("UPLOAD_LOCATION")
    mapped = map_media_location(media_loc)
    if mapped:
        candidates["env"] = mapped

    # If env points into shared storage, or if A/B invalid, scan.
    need_scan = False
    if mapped and mapped.startswith("/storage"):
        need_scan = True
    if not valid_root(CANDIDATE_A) or not valid_root(CANDIDATE_B):
        need_scan = True
    if need_scan:
        for r in scan_storage_for_root():
            candidates["shared_%s" % len(candidates)] = r

    # Validate.
    valid = {name: root for name, root in candidates.items() if valid_root(root)}

    chosen = None
    reason = "none"
    if mapped and mapped in valid.values():
        # prefer env-mapped if valid
        for name, root in valid.items():
            if root == mapped:
                chosen = root
                reason = "env"
                break
    if chosen is None and valid:
        # Prefer candidate with most real media.
        best = None
        for name, root in valid.items():
            c, b = media_stats(root)
            key = (c, b)
            if best is None or key > best[0]:
                best = (key, root, name)
        if best:
            chosen = best[1]
            reason = "most_media:%s" % best[2]

    # Fallback: if no valid root but one candidate exists, use it.
    if chosen is None:
        for name in ("env", "appdata", "image"):
            r = candidates.get(name)
            if r and os.path.isdir(r):
                chosen = r
                reason = "fallback_dir"
                break

    # Write state.
    state_file = os.path.join(TD_STATE, "media_root")
    try:
        if chosen:
            with open(state_file, "w", encoding="utf-8") as f:
                f.write(chosen + "\n")
        else:
            # remove stale
            try:
                os.remove(state_file)
            except Exception:
                pass
    except Exception:
        pass

    summary = {
        "pid": pid,
        "media_location_env": media_loc,
        "candidates": candidates,
        "valid": valid,
        "chosen": chosen,
        "reason": reason,
        "stats": {r: media_stats(r) for r in valid.values()},
    }
    try:
        with open(os.path.join(TD_STATE, "media_detect.json"), "w", encoding="utf-8") as f:
            json.dump(summary, f, indent=2)
    except Exception:
        pass

    print(chosen or "")
    # Also print human summary to stderr for logs.
    sys.stderr.write("immich-media-detect: chosen=%s reason=%s valid=%s\n" % (
        chosen, reason, list(valid.keys())))
    return 0 if chosen else 1


if __name__ == "__main__":
    sys.exit(main())
PY