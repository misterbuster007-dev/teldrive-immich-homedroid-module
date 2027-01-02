#!/usr/bin/env python3
"""Telegram bot daemon for the module.

Long-polls Telegram for commands and inline button taps, replies with
status, logs, mounts, accounts, and triggers repair/restart with
confirmation. Shares helpers with the watcher via telegram-common.py.
"""
import os, sys, time, json, subprocess, base64, hashlib, hmac
import re
import runpy
import tempfile
import urllib.request
from concurrent.futures import ThreadPoolExecutor

TD_HOME = os.environ.get("TD_HOME", "/data/adb/teldrive-immich")
TD_STATE = os.environ.get("TD_STATE", os.path.join(TD_HOME, ".state"))
TD_CONFIG = os.environ.get("TD_CONFIG", os.path.join(TD_HOME, ".teldrive", "config.toml"))

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import telegram_common as tg
import storage_progress

LOG = os.path.join(TD_HOME, "telegram-bot.log")
LOCK = os.path.join(TD_STATE, "telegram-bot.pid")
SUP_LOG = "/data/adb/modules/teldrive-immich/supervisor.log"
WATCH_LOG = os.path.join(TD_HOME, "media-watch.log")
MOVER_LOG = os.path.join(TD_HOME, "immich-teldrive-mover.log")
MOVER_SIZES_FILE = os.path.join(TD_STATE, "mover-sizes.json")
BACKUP_SIZES_FILE = os.path.join(TD_STATE, "mover-backup-sizes.json")
BACKUP_STAMP_FILE = os.path.join(TD_HOME, ".immich-teldrive-backup.stamp")
CONFIRM_FILE = os.path.join(TD_STATE, "pending-confirm.json")

RESTART_TIMES_FILE = os.path.join(TD_STATE, "restart-times.json")
DIGEST_LAST_FILE = os.path.join(TD_STATE, "digest-last.txt")
DIGEST_HOUR = 8
UPD_PENDING_FILE = os.path.join(TD_STATE, "pending-update.json")
REPO_API = "https://api.github.com/repos/misterbuster007-dev/teldrive-immich-homedroid-module/releases/latest"
UPDATE_ZIP = "/data/local/tmp/td-update.zip"
HOMEDROID_PACKAGE = "dev.homedroid"
HOMEDROID_RELEASE_API = "https://api.github.com/repos/sudiptacmd/homedroid/releases/latest"
HOMEDROID_RELEASE_DOWNLOAD = "https://github.com/sudiptacmd/homedroid/releases/download"
HOMEDROID_PENDING_UPDATE = None
UNLOCK_KEY_FILE = os.path.join(TD_STATE, "unlock.key")
UNLOCK_USED_FILE = os.path.join(TD_STATE, "unlock-used.txt")
UNLOCK_MAX_AGE = 300


def log(msg):
    line = "%s %s\n" % (time.strftime("%a %b %d %H:%M:%S"), msg)
    for path in (LOG, SUP_LOG):
        try:
            with open(path, "a") as f:
                f.write(line)
        except Exception:
            pass


def read_tail(path, n=20):
    try:
        lines = open(path).read().splitlines()
        return "\n".join(lines[-n:]) if lines else "(empty)"
    except Exception:
        return "(no log)"


def is_allowed(chat_id):
    _, allowed = tg.load_creds()
    return str(chat_id) == str(allowed)


def load_confirm():
    try:
        d = json.load(open(CONFIRM_FILE))
        if time.time() - d.get("ts", 0) < 60:
            return d
    except Exception:
        pass
    return None


def set_confirm(action):
    try:
        os.makedirs(TD_STATE, exist_ok=True)
        with open(CONFIRM_FILE, "w") as f:
            json.dump({"action": action, "ts": time.time()}, f)
    except Exception:
        pass


def clear_confirm():
    try:
        os.remove(CONFIRM_FILE)
    except Exception:
        pass


def _immich_running():
    try:
        import subprocess as _sp
        procs = _sp.run(["pgrep", "-f", "^immich$"], capture_output=True, text=True)
        pids = procs.stdout.split()
        return "yes (pid %s)" % pids[0] if pids else "no"
    except Exception:
        return "unknown"


def _stray_files():
    try:
        b = "/data/user/0/dev.homedroid/files/images/immich-server/usr/src/app/upload"
        c = 0
        if os.path.isdir(b):
            for root, dirs, files in os.walk(b):
                for fn in files:
                    if fn == ".immich":
                        continue
                    p = os.path.join(root, fn)
                    if os.path.islink(p):
                        continue
                    if os.path.isfile(p):
                        c += 1
        return c
    except Exception:
        return "?"


def status_text():
    # Live state now. Config file checks are in validate_text().
    parts = []
    try:
        flag = open(os.path.join(TD_STATE, "repair-in-progress")).read().strip()
    except Exception:
        flag = "0"
    parts.append("repair-in-progress: %s" % flag)
    try:
        last = open(os.path.join(TD_STATE, "media-watch.pid")).read().strip()
    except Exception:
        last = "?"
    parts.append("watcher pid: %s" % last)
    try:
        mroot = open(os.path.join(TD_STATE, "media_root")).read().strip()
    except Exception:
        mroot = ""
    if mroot:
        parts.append("media root: %s" % mroot)
    parts.append("Immich running: %s" % _immich_running())
    parts.append("stray files in image folder: %s" % _stray_files())
    return "\n".join(parts)


def validate_text():
    # Config file checks only. Live state is in status_text().
    lines = ["Config validation:"]
    try:
        d = {}
        for line in open(os.path.join(TD_STATE, "telegram.conf")):
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                d[k.strip()] = v.strip()
        for key in ("bot_token", "chat_id"):
            lines.append("%s: %s" % (key, "OK" if d.get(key) else "MISSING"))
        if d.get("digest_hour"):
            try:
                int(d["digest_hour"])
                lines.append("digest_hour: OK")
            except Exception:
                lines.append("digest_hour: INVALID")
    except Exception as e:
        lines.append("telegram.conf: %s" % e)
    try:
        p = os.path.join(TD_HOME, "accounts.json")
        if not os.path.isfile(p):
            p = "/data/adb/modules/teldrive-immich/accounts.json"
        dd = json.load(open(p))
        lines.append("accounts.json: OK (%d accounts)" % len(dd.get("accounts", [])))
    except Exception as e:
        lines.append("accounts.json: %s" % e)
    try:
        content = open("/data/user/0/dev.homedroid/files/images/immich-server/usr/src/app/server/bin/start.sh").read()
        lines.append("start.sh line: %s" % ("OK" if "export IMMICH_MEDIA_LOCATION=/data" in content else "MISSING"))
    except Exception as e:
        lines.append("start.sh: %s" % e)
    return "\n".join(lines)


def _unlock_key():
    try:
        with open(UNLOCK_KEY_FILE) as f:
            k = f.read().strip()
        if k:
            return k.encode()
    except Exception:
        pass
    # First boot: make the shared key once (same file the wizard uses).
    try:
        import secrets
        os.makedirs(TD_STATE, exist_ok=True)
        try:
            fd = os.open(UNLOCK_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(secrets.token_hex(32) + "\n")
        except FileExistsError:
            pass
        with open(UNLOCK_KEY_FILE) as f:
            return f.read().strip().encode()
    except Exception:
        return b""


def _unlock_keystream(key, nonce, n):
    out = b""
    i = 0
    while len(out) < n:
        out += hashlib.sha256(key + b"|" + nonce + i.to_bytes(4, "big")).digest()
        i += 1
    return out[:n]


def _nonce_used(nonce_hex):
    try:
        with open(UNLOCK_USED_FILE) as f:
            return nonce_hex in f.read().split()
    except Exception:
        return False


def _mark_nonce_used(nonce_hex):
    try:
        os.makedirs(TD_STATE, exist_ok=True)
        with open(UNLOCK_USED_FILE, "a") as f:
            f.write(nonce_hex + "\n")
    except Exception:
        pass


def unlock_decrypt(token):
    # token: TDU1.<nonce_hex>.<ct_b64>.<tag_hex>
    try:
        parts = token.split(".")
        if len(parts) != 4 or parts[0] != "TDU1":
            return None, "bad format"
        nonce = bytes.fromhex(parts[1])
        ct = base64.b64decode(parts[2])
        key = _unlock_key()
        want = hmac.new(key, b"TDU1|" + parts[1].encode() + b"|" + parts[2].encode(), hashlib.sha256).hexdigest()[:32]
        if not hmac.compare_digest(want, parts[3].lower()):
            return None, "bad key or token"
        if _nonce_used(parts[1].lower()):
            return None, "token already used"
        pt = bytes(a ^ b for a, b in zip(ct, _unlock_keystream(key, nonce, len(ct)))).decode()
        typ, code, ts = pt.split(":", 2)
        if typ not in ("pattern", "pin", "pw"):
            return None, "bad type"
        if abs(time.time() - int(ts)) > UNLOCK_MAX_AGE:
            return None, "token expired"
        return (typ, code, parts[1].lower()), None
    except Exception:
        return None, "bad token"


def _lock_type():
    try:
        import sqlite3
        con = sqlite3.connect("file:/data/system_de/0/locksettings.db?mode=ro", uri=True)
        rows = dict(con.execute("select name, value from locksettings").fetchall())
        con.close()
        v = int(rows.get("lockscreen.password_type") or 0)
        if v == 65536:
            return "pattern"
        if v in (131072, 196608):
            return "pin"
        if v >= 262144:
            return "password"
    except Exception:
        pass
    return "unknown"


def _is_unlocked():
    try:
        out = subprocess.run(["getprop", "sys.user.0.ce_available"], capture_output=True, text=True, timeout=5).stdout.strip()
        if out == "true":
            return True
    except Exception:
        pass
    try:
        return os.path.isdir("/data/user/0/dev.homedroid/files")
    except Exception:
        return False


def _screen_size():
    w, h = 1080, 1920
    try:
        out = subprocess.run(["wm", "size"], capture_output=True, text=True, timeout=8).stdout
        line = [l for l in out.splitlines() if "x" in l][-1]
        w, h = [int(v) for v in line.split(":")[-1].strip().split("x")]
    except Exception:
        pass
    return w, h


def _wake_screen(notes):
    try:
        subprocess.run(["input", "keyevent", "224"], capture_output=True, text=True, timeout=10)
        time.sleep(0.8)
    except Exception as e:
        notes.append("wake %s" % type(e).__name__)


def _swipe_up(notes):
    w, h = _screen_size()
    try:
        subprocess.run(["input", "swipe", str(w // 2), str(int(h * 0.85)),
                        str(w // 2), str(int(h * 0.30)), "300"],
                       capture_output=True, text=True, timeout=15)
        time.sleep(1.2)
    except Exception as e:
        notes.append("swipe %s" % type(e).__name__)


def _pattern_points(notes):
    w, h = _screen_size()
    x1 = y1 = x2 = y2 = None
    ui = "/data/local/tmp/td-ui.xml"
    try:
        try:
            os.remove(ui)
        except Exception:
            pass
        r = subprocess.run(["uiautomator", "dump", ui], capture_output=True, text=True, timeout=25)
        if not os.path.isfile(ui):
            notes.append("dump none: %s" % ((r.stderr or r.stdout or "").strip().replace("\n", " ")[:60]))
        else:
            import xml.etree.ElementTree as ET
            root = ET.parse(ui).getroot()
            ids = []
            for node in root.iter():
                rid = node.get("resource-id", "")
                if rid:
                    ids.append(rid.split("/")[-1])
                if x1 is None and rid.endswith("lockPatternView"):
                    b = node.get("bounds", "")
                    a = b.replace("]", " ").replace("[", " ").replace(",", " ").split()
                    if len(a) == 4:
                        x1, y1, x2, y2 = [int(v) for v in a]
            key_ids = [i for i in sorted(set(ids)) if "keyguard" in i or "Pattern" in i or "pin" in i.lower() or "password" in i.lower()]
            notes.append("ids %s" % (",".join(key_ids[:8]) or ",".join(sorted(set(ids))[:6]) or "empty"))
            if any("keyguard_bouncer" in i for i in ids) and x1 is None:
                notes.append("PIN/pw screen shown, not pattern")
    except Exception as e:
        notes.append("dump %s" % type(e).__name__)
    if x1 is None:
        side = int(w * 0.72)
        x1 = (w - side) // 2
        y1 = int(h * 0.33)
        x2 = x1 + side
        y2 = y1 + side
        notes.append("grid fallback %dx%d" % (w, h))
    else:
        notes.append("grid view %d,%d-%d,%d" % (x1, y1, x2, y2))
    cw = (x2 - x1) / 3.0
    ch = (y2 - y1) / 3.0
    pts = {}
    for d in range(1, 10):
        # Numpad layout:
        #   7 8 9
        #   4 5 6
        #   1 2 3
        r = 2 - (d - 1) // 3
        c = (d - 1) % 3
        pts[d] = (int(x1 + (c + 0.5) * cw), int(y1 + (r + 0.5) * ch))
    return pts


def _unlock_pattern(code, pts, notes):
    digits = [int(c) for c in code if c.isdigit()]
    if len(digits) < 4:
        notes.append("bad pattern code")
        return False
    coords = [pts[d] for d in digits]
    x, y = coords[0]
    r = subprocess.run(["input", "motionevent", "DOWN", str(x), str(y)], capture_output=True, text=True, timeout=10)
    if r.returncode != 0 or "motionevent" in (r.stderr or ""):
        # Fallback: use swipe to draw the pattern.
        notes.append("motionevent not supported; trying swipe fallback")
        try:
            subprocess.run(["input", "swipe", str(coords[0][0]), str(coords[0][1]),
                           str(coords[-1][0]), str(coords[-1][1]), "300"],
                          capture_output=True, timeout=10)
            return True
        except Exception:
            notes.append("swipe fallback failed")
            return False
    for x, y in coords[1:]:
        time.sleep(0.08)
        subprocess.run(["input", "motionevent", "MOVE", str(x), str(y)], capture_output=True, timeout=10)
    time.sleep(0.08)
    x, y = coords[-1]
    subprocess.run(["input", "motionevent", "UP", str(x), str(y)], capture_output=True, timeout=10)
    return True


def _unlock_text(code, notes):
    subprocess.run(["input", "text", code.replace(" ", "%s")], capture_output=True, timeout=10)
    time.sleep(0.2)
    subprocess.run(["input", "keyevent", "66"], capture_output=True, timeout=10)
    return True


def _lock_screen(notes):
    time.sleep(1.0)
    try:
        subprocess.run(["input", "keyevent", "26"], capture_output=True, timeout=10)
    except Exception as e:
        notes.append("lock %s" % type(e).__name__)


def _read_stored_cred():
    """Read stored unlock credential from TD_STATE/unlock_cred.txt.
    Returns (type, code) or (None, None) if not found."""
    path = os.path.join(TD_STATE, "unlock_cred.txt")
    try:
        if not os.path.isfile(path):
            return None, None
        with open(path) as f:
            lines = f.read().splitlines()
        typ = None
        code = None
        for line in lines:
            if line.startswith("type:"):
                typ = line[5:].strip()
            elif line.startswith("code:"):
                code = line[5:]
        if typ and code:
            return typ, code
    except Exception:
        pass
    return None, None


def _auto_unlock():
    """Unlock using stored credential. Returns (ok, notes)."""
    if _is_unlocked():
        return True, ["already unlocked"]
    typ, code = _read_stored_cred()
    if not typ or not code:
        return False, ["no stored credential"]
    notes = []
    try:
        _wake_screen(notes)
        _swipe_up(notes)
        if typ == "pattern":
            pts = _pattern_points(notes)
            ok = _unlock_pattern(code, pts, notes)
        else:
            ok = _unlock_text(code, notes)
    except Exception as e:
        log("auto-unlock error: %s" % type(e).__name__)
        notes.append("error %s" % type(e).__name__)
        ok = False
    time.sleep(1.5)
    if _is_unlocked():
        _lock_screen(notes)
        return True, notes
    return False, notes


def handle_unlock_token(chat_id, text, message_id):
    try:
        tg.delete_message(message_id)
    except Exception:
        pass
    info, err = unlock_decrypt(text.split()[0])
    if err:
        tg.menu_message("Unlock failed: %s" % err)
        return
    typ, code, nonce_hex = info
    _mark_nonce_used(nonce_hex)
    if _is_unlocked():
        tg.menu_message("Already unlocked")
        return
    notes = []
    try:
        _wake_screen(notes)
        _swipe_up(notes)
        if typ == "pattern":
            pts = _pattern_points(notes)
            ok = _unlock_pattern(code, pts, notes)
        else:
            ok = _unlock_text(code, notes)
    except Exception as e:
        log("unlock error: %s" % type(e).__name__)
        notes.append("error %s" % type(e).__name__)
        ok = False
    time.sleep(1.5)
    log("unlock attempt %s: %s" % (typ, "; ".join(notes)))
    if _is_unlocked():
        _lock_screen(notes)
        tg.menu_message("Unlocked")
    else:
        tg.menu_message("Unlock failed: not unlocked\n" + "\n".join(notes[:4]))


def unlock_help_text():
    _typ, _code = _read_stored_cred()
    _auto = "Auto-unlock is set (%s). Send /unlock to use it.\n" % _typ if (_typ and _code) else ""
    return (_auto +
            "Lock type: %s\nDownload td-unlock.html from the wizard (Keys backup section). Open it in a browser, enter your pattern, and send the TDU1 token here.\nPattern digits are a numpad: 7 8 9 top, 4 5 6 middle, 1 2 3 bottom.\nYour message with the token is deleted at once." % _lock_type())


def help_text():
    return "\n".join([
        "Commands:",
        "/status - state now (Immich, watcher, stray files)",
        "/logs - watcher log, last 20 lines",
        "/mounts (or /drives) - rclone drives",
        "/accounts - account list",
        "/mover - mover stats",
        "/digest - send digest now",
        "/sendlog - send log files",
        "/wizard - open wizard link for 30 min",
        "/backup - backup status and controls",
        "/encryption - turn new upload encryption on/off",
        "/restart - restart Immich (confirm)",
        "/repair - run repair (confirm)",
        "/update - check latest version",
        "/updatenow - install latest and reboot (confirm)",
        "/settings - digest time, validate",
        "/validate - check config files",
        "/unlock - unlock the phone (auto if credential stored, else token)",
        "/help - this list",
    ])


def role_label(role):
    if role == "primary":
        return "Primary"
    if role == "backup":
        return "Backup"
    return str(role)


def accounts_text():
    try:
        import json as _j
        p = os.path.join(TD_HOME, "accounts.json")
        if not os.path.isfile(p):
            p = "/data/adb/modules/teldrive-immich/accounts.json"
        d = _j.load(open(p))
        accounts = d.get("accounts", [])
        lines = []
        for a in accounts:
            name = a.get("label") or a.get("id") or "?"
            lines.append("%s (%s)" % (name, role_label(a.get("role", "?"))))
        return "\n".join(lines) if lines else "(no accounts)"
    except Exception as e:
        return "accounts.json unreadable: %s" % e


def _mount_alive(mount_path, timeout=5):
    # A dead FUSE mount may still be in /proc/mounts. Check if the
    # rclone daemon process for this mount is still alive by scanning
    # /proc for a process whose cmdline contains the mount path.
    # Fall back to rclone remote check if /proc is not readable.
    try:
        import os as _os
        import signal as _sig
        # Try to scan /proc for rclone process.
        found_proc = False
        proc_readable = False
        try:
            for pid in _os.listdir("/proc"):
                if not pid.isdigit():
                    continue
                try:
                    with open("/proc/%s/cmdline" % pid, "rb") as f:
                        cmd = f.read().replace(b"\x00", b" ").decode("utf-8", "replace")
                    proc_readable = True
                    if "rclone" in cmd and mount_path in cmd:
                        found_proc = True
                        break
                except Exception:
                    continue
        except Exception:
            pass
        if proc_readable:
            if not found_proc:
                return False
            return True
        # /proc not readable: fall back to trying a real mount operation.
        def _handler(signum, frame):
            raise TimeoutError("mount not responding")
        old = _sig.signal(_sig.SIGALRM, _handler)
        _sig.alarm(timeout)
        try:
            _os.listdir(mount_path)
            _sig.alarm(0)
            _sig.signal(_sig.SIGALRM, old)
            return True
        except Exception:
            _sig.alarm(0)
            _sig.signal(_sig.SIGALRM, old)
            return False
    except Exception:
        return False


BACKUP_HEALTH_FILE = os.path.join(TD_STATE, "backup-health.json")


def _check_backup_remote(remote, rclone_bin, conf, retries=3, timeout=30):
    """Check if a backup (Teldrive) remote is alive.

    Uses rclone lsd (top-level dirs only) which is much lighter than
    rclone ls (recursive). Retries a few times. Detects network errors
    vs auth/account errors so we can tell the user the right thing.

    Returns (status, detail) where status is one of:
      OK         - remote responded
      NO_NETWORK - phone has no network / server unreachable
      BUSY       - check timed out (server busy with uploads)
      DEAD       - remote rejected auth or account signed out
    """
    last_err = ""
    for attempt in range(retries):
        try:
            rp = subprocess.run(
                [rclone_bin, "--config", conf, "lsd", remote + ":"],
                capture_output=True, timeout=timeout)
            err = (rp.stderr or b"").decode("utf-8", "replace")
            err_l = err.lower()
            # rclone lsd may not be supported by some backends; fall back to ls --max-depth 1.
            if rp.returncode != 0 and ("unknown command" in err_l or "not supported" in err_l or "flag provided but not defined" in err_l):
                rp = subprocess.run(
                    [rclone_bin, "--config", conf, "ls", remote + ":", "--max-depth", "1"],
                    capture_output=True, timeout=timeout)
                err = (rp.stderr or b"").decode("utf-8", "replace")
                err_l = err.lower()
            if rp.returncode == 0:
                return "OK", ""
            last_err = err.strip()
            # Detect network / connectivity errors.
            net_keywords = ("connection", "network", "timeout", "refused", "unreachable",
                            "no route", "dial tcp", "i/o timeout", "eof", "reset by peer",
                            "temporary failure", "name resolution", "dns")
            if any(k in err_l for k in net_keywords):
                if attempt < retries - 1:
                    time.sleep(5)
                    continue
                return "NO_NETWORK", last_err[:200]
            # Auth / account errors (401, invalid key, signed out).
            auth_keywords = ("401", "unauthorized", "invalid", "forbidden", "403",
                             "not found", "expired", "signed out")
            if any(k in err_l for k in auth_keywords):
                return "DEAD", last_err[:200]
            # Unknown error: retry.
            if attempt < retries - 1:
                time.sleep(5)
                continue
            return "DEAD", last_err[:200]
        except subprocess.TimeoutExpired:
            last_err = "timeout"
            if attempt < retries - 1:
                time.sleep(5)
                continue
            # Timeout under load: do NOT declare dead; treat as busy/unknown.
            return "BUSY", "rclone check timed out (server busy)"
        except Exception as e:
            last_err = str(e)
            if attempt < retries - 1:
                time.sleep(5)
                continue
            return "NO_NETWORK", last_err[:200]
    return "DEAD", last_err[:200]


def _save_backup_health(results):
    """Cache backup account health results for /mounts display."""
    try:
        os.makedirs(TD_STATE, exist_ok=True)
        with open(BACKUP_HEALTH_FILE, "w") as f:
            json.dump({"ts": time.time(), "results": results}, f)
    except Exception:
        pass


def _load_backup_health():
    try:
        d = json.load(open(BACKUP_HEALTH_FILE))
        if time.time() - d.get("ts", 0) < 600:
            return d.get("results") or {}
    except Exception:
        pass
    return {}


def mounts_text():
    # Show all accounts and their mount status.
    storage = "/data/user/0/dev.homedroid/files/appdata/immich/storage"
    # Read accounts.json to get labels.
    acct_labels = {}
    acct_roles = {}
    try:
        import json as _j
        p = os.path.join(TD_HOME, "accounts.json")
        if not os.path.isfile(p):
            p = "/data/adb/modules/teldrive-immich/accounts.json"
        d = _j.load(open(p))
        for a in d.get("accounts", []):
            aid = a.get("id", "?")
            acct_labels[aid] = a.get("label") or aid
            acct_roles[aid] = a.get("role", "?")
    except Exception:
        pass
    # Find mounted paths.
    mounted = {}
    try:
        for row in open("/proc/mounts"):
            parts = row.split()
            if len(parts) >= 3 and storage in parts[1]:
                mounted[parts[1]] = (parts[0], parts[2])
    except Exception:
        pass
    lines = []
    # Read mount names and rclone remotes from accounts.json.
    acct_mounts = {}
    acct_remotes = {}
    try:
        import json as _j
        p = os.path.join(TD_HOME, "accounts.json")
        if not os.path.isfile(p):
            p = "/data/adb/modules/teldrive-immich/accounts.json"
        d = _j.load(open(p))
        for a in d.get("accounts", []):
            acct_mounts[a.get("id", "?")] = a.get("mount", "")
            acct_remotes[a.get("id", "?")] = a.get("rclone_remote", "")
    except Exception:
        pass
    # Show each account and its mount status.
    for aid, label in acct_labels.items():
        role = acct_roles.get(aid, "?")
        if role == "backup":
            remote = acct_remotes.get(aid, "")
            if not remote:
                lines.append("%s: backup (no remote)" % label)
                continue
            # Backup accounts: show cached health status (health check
            # runs every 5 min and caches results). Do not run rclone here.
            try:
                conf = os.environ.get("TD_RCONF") or os.path.join(TD_HOME, "etc", "rclone.conf")
                with open(conf, "r", encoding="utf-8") as f:
                    cfg = f.read()
                if ("[%s]" % remote) not in cfg:
                    lines.append("%s: backup (no config)" % label)
                    continue
            except Exception:
                lines.append("%s: backup (no config)" % label)
                continue
            cached = _load_backup_health()
            st = (cached.get(remote) or {}).get("status", "unknown")
            if st == "OK":
                lines.append("%s: backup (OK)" % label)
            elif st == "NO_NETWORK":
                lines.append("%s: backup (no network)" % label)
            elif st == "BUSY":
                lines.append("%s: backup (busy)" % label)
            elif st == "DEAD":
                lines.append("%s: backup (DEAD)" % label)
            else:
                lines.append("%s: backup (not checked yet)" % label)
            continue
        mount_name = acct_mounts.get(aid, "")
        if not mount_name:
            lines.append("%s: no mount configured" % label)
            continue
        mount_path = os.path.join(storage, mount_name)
        # Check if mounted.
        is_mounted = mount_path in mounted
        if is_mounted:
            remote, fstype = mounted[mount_path]
            alive = _mount_alive(mount_path)
            status = "OK" if alive else "DEAD"
            lines.append("%s: %s (%s) %s" % (label, mount_path, fstype, status))
        else:
            lines.append("%s: not mounted" % label)
    if not lines:
        lines.append("(no accounts found)")
    return "\n".join(lines)


def digest_hour():
    try:
        d = {}
        for line in open(os.path.join(TD_STATE, "telegram.conf")):
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                d[k.strip()] = v.strip()
        if d.get("digest_hour"):
            return int(d["digest_hour"])
    except Exception:
        pass
    return DIGEST_HOUR


def set_digest_hour(h):
    p = os.path.join(TD_STATE, "telegram.conf")
    try:
        lines = open(p).read().splitlines()
    except Exception:
        lines = []
    out = []
    found = False
    for line in lines:
        if line.strip().startswith("digest_hour"):
            out.append("digest_hour=%d" % h)
            found = True
        else:
            out.append(line)
    if not found:
        out.append("digest_hour=%d" % h)
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(out) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)


def digest_menu():
    return {"inline_keyboard": [
        [{"text": "Digest time", "callback_data": "digesttime"}],
        [{"text": "Back to Tools", "callback_data": "tools"}],
    ]}


def digesttime_menu():
    cur = digest_hour()
    rows = []
    row = []
    for h in range(24):
        label = ("* %02d" % h) if h == cur else ("%02d" % h)
        row.append({"text": label, "callback_data": "dt_set_%d" % h})
        if len(row) == 6:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([{"text": "Back", "callback_data": "digest"}])
    return {"inline_keyboard": rows}


def _count_upload():
    # Real files still to move, and symlinks. Never follow links.
    storage = "/data/user/0/dev.homedroid/files/appdata/immich/storage"
    try:
        v = open(os.path.join(TD_STATE, "media_root")).read().strip()
        if v:
            storage = v
    except Exception:
        pass
    real = links = 0
    stack = [os.path.join(storage, "upload")]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for e in it:
                    if e.is_symlink():
                        links += 1
                    elif e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                    elif e.name != ".immich":
                        real += 1
        except Exception:
            pass
    return real, links


def _progress_bar(percent):
    filled = max(0, min(10, int(round(max(0.0, min(100.0, float(percent or 0))) / 10.0))))
    return "[" + "█" * filled + "░" * (10 - filled) + "]"


def _storage_progress(accounts):
    try:
        storage = os.environ.get("TD_STORAGE") or os.environ.get("IMMICH_STORAGE")
        if not storage:
            try:
                storage = open(os.path.join(TD_STATE, "media_root")).read().strip()
            except Exception:
                storage = "/data/user/0/dev.homedroid/files/appdata/immich/storage"
        conf = os.environ.get("TD_RCONF") or os.path.join(TD_HOME, "etc", "rclone.conf")
        return storage_progress.load(
            accounts, TD_CONFIG, conf, TD_STATE, storage,
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "backup-engine.py"))
    except Exception:
        return None


def mover_text():
    moved = failed = timeouts = 0
    last = ""
    for p in (MOVER_LOG + ".old", MOVER_LOG):
        try:
            for line in open(p, errors="replace"):
                if " moved " in line:
                    moved += 1
                    last = line.strip()
                elif "FAILED " in line:
                    failed += 1
                elif "TIMEOUT " in line:
                    timeouts += 1
        except Exception:
            pass
    real, links = _count_upload()
    lines = ["Mover:",
             "Moved: %d" % moved,
             "Left to move: %d" % real,
             "Symlinks in upload: %d" % links,
             "Failed: %d" % failed,
             "Timeouts: %d" % timeouts]
    missing = tg.mover_sign_in_drives(TD_STATE)
    if missing:
        lines.append("Telegram sign-in required for " + ", ".join(missing)
                     + ". In the wizard, sign in without creating an rclone connection.")
    if last:
        lines.append("Last move: %s" % last[:120])
    media_copy = tg.last_media_copy(TD_STATE)
    if media_copy:
        lines.append("Last local media copy: " + time.strftime("%Y-%m-%d %H:%M", time.localtime(media_copy)))
    # Map mount folder names to account names and remotes.
    names = {}
    accounts_list = []
    try:
        p = os.path.join(TD_HOME, "accounts.json")
        dacc = json.load(open(p))
        accounts_list = dacc.get("accounts", [])
        for a in accounts_list:
            if a.get("mount"):
                names[a["mount"]] = (a.get("label") or a.get("id") or "?", a.get("rclone_remote") or "?")
    except Exception:
        pass
    progress = _storage_progress(accounts_list)
    if progress and not progress.get("error"):
        primary = progress.get("primary") or {}
        lines.append("Primary total: %d files (%.1f GB)" %
                     (int(primary.get("files") or 0), float(primary.get("bytes") or 0) / 1073741824.0))
        local = progress.get("local")
        if local is not None:
            lines.append("Phone upload queue: %d files (%.1f MB)" %
                         (int(local.get("files") or 0), float(local.get("bytes") or 0) / 1048576.0))
    else:
        try:
            d = json.load(open(MOVER_SIZES_FILE))
            for k, v in sorted((d.get("bytes") or {}).items()):
                label, remote = names.get(k, (k, k))
                lines.append("%s (%s): %.1f GB" % (label, remote, float(v) / 1073741824.0))
            lines.append("Sizes cached %d min ago" % int((time.time() - d.get("ts", 0)) / 60))
        except Exception:
            pass
    # Backup accounts: show size and last copy result per primary.
    _backup_sizes = {}
    try:
        _bs = json.load(open(BACKUP_SIZES_FILE))
        if isinstance(_bs.get("bytes"), dict):
            _backup_sizes = _bs["bytes"]
    except Exception:
        pass
    try:
        if not accounts_list:
            p = os.path.join(TD_HOME, "accounts.json")
            dacc = json.load(open(p))
            accounts_list = dacc.get("accounts", [])
        primaries = [(a.get("rclone_remote") or "") for a in accounts_list if a.get("role") == "primary" and a.get("rclone_remote")]
        for a in accounts_list:
            if a.get("role") != "backup":
                continue
            label = a.get("label") or a.get("id") or "?"
            remote = a.get("rclone_remote") or "?"
            stat = (progress or {}).get("accounts", {}).get(a.get("id")) if progress else None
            primary_total = (progress or {}).get("primary", {}).get("files", 0) if progress else 0
            if stat and stat.get("available"):
                lines.append("%s (%s): %.1f GB · %d files" %
                             (label, remote, float(stat.get("bytes") or 0) / 1073741824.0,
                              int(stat.get("files") or 0)))
                if primary_total:
                    percent = float(stat.get("percent") or 0)
                    lines.append("  %s %.1f%% · missing %d files (%.1f GB)" %
                                 (_progress_bar(percent), percent,
                                  int(stat.get("missingFiles") or 0),
                                  float(stat.get("missingBytes") or 0) / 1073741824.0))
            else:
                _sz = _backup_sizes.get(remote)
                if isinstance(_sz, int):
                    lines.append("%s (%s): %.1f GB" % (label, remote, float(_sz) / 1073741824.0))
                else:
                    lines.append("%s (%s): size not cached yet" % (label, remote))
            # Last copy result per primary account.
            _log_path = os.path.join(TD_HOME, "immich-teldrive-backup.log")
            _results = {}
            try:
                for line in open(_log_path, errors="replace"):
                    for s in primaries:
                        if ("backup copy %s -> %s" % (s, remote)) in line:
                            _results[s] = line.strip()
            except Exception:
                pass
            if _results:
                for s in primaries:
                    if s in _results:
                        lines.append("  %s" % _results[s][:120])
            else:
                lines.append("Backup %s (%s): no copy logged yet" % (label, remote))
    except Exception:
        pass
    # Last backup run timestamp.
    try:
        stamp = float(open(BACKUP_STAMP_FILE).read().strip())
        lines.append("Last backup started: %s" % time.strftime("%Y-%m-%d %H:%M", time.localtime(stamp)))
    except Exception:
        pass
    return "\n".join(lines)



def mover_menu():
    return {"inline_keyboard": [
        [{"text": "Refresh sizes", "callback_data": "refresh_sizes"}],
        [{"text": "Back to Tools", "callback_data": "tools"}],
    ]}


def _refresh_sizes():
    try:
        p = os.path.join(TD_HOME, "accounts.json")
        if not os.path.isfile(p):
            p = "/data/adb/modules/teldrive-immich/accounts.json"
        dacc = json.load(open(p))
    except Exception:
        return "Could not read accounts.json"
    rclone_bin = os.environ.get("TD_RCLONE") or os.path.join(TD_HOME, "bin", "rclone")
    conf = os.environ.get("TD_RCONF") or os.path.join(TD_HOME, "etc", "rclone.conf")
    primary_bytes = {}
    primary_remotes = []
    backup_remotes = []
    for a in dacc.get("accounts", []):
        rem = a.get("rclone_remote")
        if not rem:
            continue
        if a.get("role") == "primary":
            mount = a.get("mount") or rem
            primary_remotes.append((mount, rem))
        elif a.get("role") == "backup":
            backup_remotes.append(rem)
    for mount, remote in primary_remotes:
        try:
            out = subprocess.check_output(
                [rclone_bin, "--config", conf, "size", "--json", remote + ":"],
                stderr=subprocess.DEVNULL, timeout=120)
            primary_bytes[mount] = int(json.loads(out).get("bytes") or 0)
        except Exception:
            primary_bytes[mount] = 0
    try:
        os.makedirs(TD_STATE, exist_ok=True)
        with open(MOVER_SIZES_FILE, "w") as f:
            json.dump({"ts": time.time(), "bytes": primary_bytes}, f)
    except Exception:
        pass
    backup_bytes = {}
    for remote in backup_remotes:
        try:
            out = subprocess.check_output(
                [rclone_bin, "--config", conf, "size", "--json", remote + ":"],
                stderr=subprocess.DEVNULL, timeout=120)
            backup_bytes[remote] = int(json.loads(out).get("bytes") or 0)
        except Exception:
            backup_bytes[remote] = 0
    try:
        os.makedirs(TD_STATE, exist_ok=True)
        with open(BACKUP_SIZES_FILE, "w") as f:
            json.dump({"ts": time.time(), "bytes": backup_bytes}, f)
    except Exception:
        pass
    try:
        os.remove(os.path.join(TD_STATE, "storage-progress.json"))
    except OSError:
        pass
    return "Sizes refreshed."


def _local_version():
    try:
        for line in open("/data/adb/modules/teldrive-immich/module.prop"):
            if line.startswith("version="):
                return line.strip().split("=", 1)[1]
    except Exception:
        pass
    return "?"


def main_menu_text():
    label = "Teldrive module " + _local_version()
    if not _is_unlocked():
        label += "\nUnlock the phone to finish startup."
    return label


def _update_check():
    import urllib.request as _u
    req = _u.Request(REPO_API, headers={"User-Agent": "teldrive-module"})
    with _u.urlopen(req, timeout=20, context=tg._ssl_context()) as r:
        data = json.loads(r.read().decode())
    tag = data.get("tag_name") or "?"
    local = _local_version()
    asset = None
    # The "latest" release response may have an empty assets array,
    # so always fetch assets from the dedicated endpoint.
    assets_url = data.get("assets_url") or ""
    assets = []
    if assets_url:
        try:
            areq = _u.Request(assets_url, headers={"User-Agent": "teldrive-module"})
            with _u.urlopen(areq, timeout=20, context=tg._ssl_context()) as ar:
                parsed = json.loads(ar.read().decode())
                if isinstance(parsed, list):
                    assets = parsed
        except Exception:
            assets = data.get("assets") or []
    if not assets:
        assets = data.get("assets") or []
    for a in assets:
        if a.get("name") == "teldrive-immich-homedroid-module.zip":
            asset = a
            break
    if not asset:
        return None, "Latest release has no module zip."
    digest = asset.get("digest") or ""
    if not digest.startswith("sha256:"):
        return None, "Latest release has no SHA256 digest."
    return {"tag": tag, "local": local,
            "url": asset.get("browser_download_url", ""),
            "sha": digest.split(":", 1)[1].lower(),
            "size": int(asset.get("size") or 0),
            "ts": time.time()}, None


def _load_pending_update():
    try:
        d = json.load(open(UPD_PENDING_FILE))
        if time.time() - d.get("ts", 0) < 600 and d.get("url") and d.get("sha") and d.get("tag"):
            return d
    except Exception:
        pass
    return None


def _clear_pending_update():
    try:
        os.remove(UPD_PENDING_FILE)
    except Exception:
        pass


def _installer_cmd(zip_path):
    import shutil
    magisk = shutil.which("magisk")
    if not magisk and os.path.exists("/debug_ramdisk/magisk"):
        magisk = "/debug_ramdisk/magisk"
    if magisk:
        return [magisk, "--install-module", zip_path], "magisk"
    ksud = shutil.which("ksud")
    if ksud:
        return [ksud, "module", "install", zip_path], "ksud"
    for apd in (shutil.which("apd"), "/data/adb/apd"):
        if apd and os.path.exists(apd):
            return [apd, "module", "install", zip_path], "apd"
    return None, None


def _download_update(url, dest, sha):
    import hashlib, urllib.request as _u
    h = hashlib.sha256()
    req = _u.Request(url, headers={"User-Agent": "teldrive-module"})
    try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with _u.urlopen(req, timeout=60, context=tg._ssl_context()) as r, open(dest, "wb") as f:
            while True:
                b = r.read(65536)
                if not b:
                    break
                f.write(b)
                h.update(b)
    except Exception as e:
        return "Download failed: %s" % e
    if h.hexdigest().lower() != sha.lower():
        return "SHA256 mismatch."
    return None


def show(mid, text, kb=None):
    return tg.menu_message(text, reply_markup=kb, message_id=mid)


def updates_menu():
    return {"inline_keyboard": [
        [{"text": "Update Teldrive module", "callback_data": "update"}],
        [{"text": "Update Homedroid app", "callback_data": "hd_update"}],
        [{"text": "Back", "callback_data": "menu"}],
    ]}


def _homedroid_version():
    result = subprocess.run(["dumpsys", "package", HOMEDROID_PACKAGE],
                            capture_output=True, text=True, timeout=15, check=True)
    match = re.search(r"^\s*versionName=(\d+\.\d+\.\d+)\s*$", result.stdout, re.MULTILINE)
    if not match:
        raise RuntimeError("Homedroid is missing or its installed version could not be verified.")
    return match[1]


def _homedroid_update_check():
    local = _homedroid_version()
    request = urllib.request.Request(HOMEDROID_RELEASE_API, headers={"User-Agent": "teldrive-module"})
    with urllib.request.urlopen(request, timeout=20, context=tg._ssl_context()) as response:
        release = json.load(response)
    tag = release.get("tag_name", "")
    if not re.fullmatch(r"v\d+\.\d+\.\d+", tag) or release.get("draft") or release.get("prerelease"):
        raise RuntimeError("The official release does not have a supported stable version.")
    version = tag[1:]
    if tuple(map(int, version.split("."))) <= tuple(map(int, local.split("."))):
        return local, None
    abi = subprocess.run(["getprop", "ro.product.cpu.abi"], capture_output=True,
                         text=True, timeout=5, check=True).stdout.strip()
    variants = [abi, "universal"] if abi in {"arm64-v8a", "armeabi-v7a", "x86_64", "x86"} else ["universal"]
    for variant in variants:
        filename = f"homedroid-{version}-{variant}.apk"
        url = f"{HOMEDROID_RELEASE_DOWNLOAD}/{tag}/{filename}"
        asset = next((item for item in release.get("assets", []) if item.get("name") == filename), None)
        if not asset:
            continue
        digest = re.fullmatch(r"sha256:([a-fA-F0-9]{64})", asset.get("digest") or "")
        size = asset.get("size")
        if asset.get("browser_download_url") != url or not digest or type(size) is not int or size <= 0:
            raise RuntimeError("The official Homedroid APK could not be verified.")
        return local, {"version": version, "url": url, "sha": digest[1], "size": size,
                       "installed": local, "expires": time.monotonic() + 600}
    raise RuntimeError("No compatible APK was found in the official Homedroid release.")


def homedroid_update_reply(mid):
    global HOMEDROID_PENDING_UPDATE
    HOMEDROID_PENDING_UPDATE = None
    try:
        installed, info = _homedroid_update_check()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        log("Homedroid update check failed: %s" % exc)
        return show(mid, "Could not check the official Homedroid update.", updates_menu())
    if not info:
        return show(mid, f"Homedroid {installed} is up to date.", updates_menu())
    HOMEDROID_PENDING_UPDATE = info
    keyboard = {"inline_keyboard": [[
        {"text": "Install Homedroid " + info["version"], "callback_data": "hd_install:" + info["version"]},
        {"text": "Cancel", "callback_data": "updates"},
    ]]}
    show(mid, f"Homedroid {installed} → {info['version']} ({info['size'] / 1048576:.1f} MB).\n"
         "Homedroid services may pause while Android replaces the app.", keyboard)


def run_homedroid_update(mid, version):
    global HOMEDROID_PENDING_UPDATE
    info = HOMEDROID_PENDING_UPDATE
    if not info or time.monotonic() >= info["expires"] or info["version"] != version:
        return show(mid, "This update request expired. Check for the update again.", updates_menu())
    HOMEDROID_PENDING_UPDATE = None
    if bk_status().get("running"):
        return show(mid, "Wait for the backup or restore to finish, then check for the update again.", updates_menu())
    show(mid, f"Downloading official Homedroid {version}…")
    try:
        if _homedroid_version() != info["installed"]:
            raise RuntimeError("The installed version changed. Check for the update again.")
        # A private directory prevents other processes from replacing the APK before installation.
        with tempfile.TemporaryDirectory(prefix="homedroid-update-", dir="/data/local/tmp") as work:
            apk = os.path.join(work, "homedroid.apk")
            error = _download_update(info["url"], apk, info["sha"])
            if error or os.path.getsize(apk) != info["size"]:
                raise RuntimeError(error or "The APK size does not match the official release.")
            if _homedroid_version() != info["installed"]:
                raise RuntimeError("The installed version changed while downloading. Check again.")
            show(mid, f"Installing Homedroid {version}…")
            # Stream through stdin so the installer does not need access to the private directory.
            with open(apk, "rb") as source:
                result = subprocess.run(
                    ["pm", "install", "-r", "--pkg", HOMEDROID_PACKAGE, "-S", str(info["size"]), "-"],
                    stdin=source, capture_output=True, text=True, timeout=180,
                )
            if result.returncode:
                raise RuntimeError((result.stdout + result.stderr).strip()[-250:] or "Android rejected the APK.")
        if _homedroid_version() != version:
            raise RuntimeError("Android did not report the expected installed version.")
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        log("Homedroid update failed: %s" % exc)
        return show(mid, f"Homedroid update could not be verified.\n{exc}", updates_menu())
    log("Homedroid update verified: %s" % version)
    show(mid, f"Homedroid {version} is installed.", updates_menu())


def update_reply(with_confirm):
    try:
        info, err = _update_check()
    except Exception as e:
        return "Update check failed: %s" % e, None
    if err:
        return err, None
    local, tag = info["local"], info["tag"]
    if tag == local or tag.lstrip("v") == local.lstrip("v"):
        return "Latest: %s\nInstalled: %s\nUp to date." % (tag, local), None
    mb = "%.1f" % (info["size"] / 1048576.0) if info.get("size") else "?"
    text = "Latest: %s\nInstalled: %s\nSize: %s MB\nUpdate available." % (tag, local, mb)
    if not with_confirm:
        return text, None
    try:
        os.makedirs(TD_STATE, exist_ok=True)
        with open(UPD_PENDING_FILE, "w") as f:
            json.dump(info, f)
    except Exception as e:
        return "Could not save update request: %s" % e, None
    kb = {"inline_keyboard": [[
        {"text": "Confirm update", "callback_data": "upd_yes"},
        {"text": "Cancel", "callback_data": "upd_no"}]]}
    return text + "\nInstall and reboot?", kb


def run_update(info, message_id=None):
    def say(t, keyboard=None):
        nonlocal message_id
        shown = show(message_id, t, keyboard if keyboard is not None else {"inline_keyboard": []})
        if shown:
            message_id = shown

    tag = info.get("tag", "?")
    dest = UPDATE_ZIP
    say("Updating to %s: downloading..." % tag)
    log("updatenow: downloading %s from %s" % (tag, info.get("url")))
    err = _download_update(info["url"], dest, info["sha"])
    if not err:
        cmd, mgr = _installer_cmd(dest)
        if not cmd:
            err = "No root manager found (magisk, ksud, apd)."
        else:
            say("Installing %s with %s..." % (tag, mgr))
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
                if r.returncode != 0:
                    tail = ((r.stdout or "") + "\n" + (r.stderr or "")).strip()[-400:]
                    err = "Install failed (exit %d):\n%s" % (r.returncode, tail or "(no output)")
            except Exception as e:
                err = "Install failed: %s" % e
    try:
        os.remove(dest)
    except Exception:
        pass
    if err:
        log("updatenow: %s" % err.replace("\n", " ")[:300])
        say("Update to %s failed.\n%s" % (tag, err), updates_menu())
        return
    log("updatenow: installed %s; rebooting" % tag)
    try:
        os.makedirs(TD_STATE, exist_ok=True)
        with open(os.path.join(TD_STATE, "just-updated.txt"), "w") as f:
            json.dump({"tag": tag, "message_id": message_id}, f)
    except Exception:
        pass
    say("Installed %s. Rebooting..." % tag)
    try:
        subprocess.Popen(["/system/bin/reboot"])
    except Exception:
        try:
            subprocess.Popen(["reboot"])
        except Exception as e:
            log("updatenow: reboot failed: %s" % e)


def digest_text():
    parts = ["Daily digest:"]
    # Immich process
    try:
        import subprocess as _sp
        procs = _sp.run(["pgrep", "-f", "^immich$"], capture_output=True, text=True)
        pids = procs.stdout.split()
        parts.append("Immich running: %s" % ("yes (pid %s)" % pids[0] if pids else "no"))
    except Exception:
        parts.append("Immich running: unknown")
    # stray files in image folder
    try:
        b = "/data/user/0/dev.homedroid/files/images/immich-server/usr/src/app/upload"
        c = 0
        if os.path.isdir(b):
            for root, dirs, files in os.walk(b):
                for fn in files:
                    if fn == ".immich":
                        continue
                    p = os.path.join(root, fn)
                    if os.path.islink(p):
                        continue
                    if os.path.isfile(p):
                        c += 1
        parts.append("Stray files in image folder: %d" % c)
    except Exception:
        parts.append("Stray files: ?")
    # restarts in last hour
    try:
        times = json.load(open(RESTART_TIMES_FILE)) if os.path.exists(RESTART_TIMES_FILE) else []
        recent = [t for t in times if time.time() - t < 3600]
        parts.append("Immich restarts (last 1h): %d" % len(recent))
    except Exception:
        parts.append("Immich restarts (last 1h): ?")
    # disk usage for /data
    try:
        import shutil as _sh
        du = _sh.disk_usage("/data")
        parts.append("Disk /data: %d%% used (%d MB free)" % (100 * (du.used // du.total), du.free // (1024 * 1024)))
    except Exception:
        pass
    # auto-pause status
    try:
        ap = open(os.path.join(TD_STATE, "auto-pause")).read().strip()
        expiry = float(ap)
        if time.time() < expiry:
            parts.append("Auto-repair: paused until %s" % time.strftime("%H:%M", time.localtime(expiry)))
        else:
            parts.append("Auto-repair: active")
    except Exception:
        parts.append("Auto-repair: active")
    # accounts count
    try:
        p = os.path.join(TD_HOME, "accounts.json")
        if not os.path.isfile(p):
            p = "/data/adb/modules/teldrive-immich/accounts.json"
        d = json.load(open(p))
        parts.append("Accounts: %d" % len(d.get("accounts", [])))
    except Exception:
        pass
    # mount health: all four phone mounts
    try:
        storage = "/data/user/0/dev.homedroid/files/appdata/immich/storage"
        mounted = {}
        try:
            for row in open("/proc/mounts"):
                fields = row.split()
                if len(fields) >= 3:
                    mounted[os.path.normpath(fields[1].replace("\\040", " "))] = fields[2]
        except Exception:
            mounted = {}
        checks = []
        try:
            p = os.path.join(TD_HOME, "accounts.json")
            if not os.path.isfile(p):
                p = "/data/adb/modules/teldrive-immich/accounts.json"
            d = json.load(open(p))
            for a in d.get("accounts", []):
                label = a.get("label") or a.get("id") or "?"
                role = a.get("role", "")
                if role == "primary" and a.get("mount"):
                    checks.append(("%s (primary)" % label,
                                   os.path.join(storage, a["mount"])))
                elif role == "backup" and a.get("id"):
                    checks.append(("%s (fallback)" % label,
                                   os.path.join(TD_HOME, ".stable-backups", a["id"])))
        except Exception:
            pass
        checks.append(("Stable read path", os.path.join(storage, ".teldrive-stable")))
        alive = 0
        details = []
        for name, path in checks:
            norm = os.path.normpath(path)
            is_mounted = norm in mounted
            ok = is_mounted and _mount_alive(norm, timeout=3)
            if ok:
                alive += 1
            state = "OK" if ok else ("not mounted" if not is_mounted else "not responding")
            details.append("- %s: %s" % (name, state))
        parts.append("Mounts: %d/%d alive" % (alive, len(checks)))
        parts.extend(details)
        if alive < len(checks):
            parts.append("WARNING: %d mount(s) not responding" % (len(checks) - alive))
    except Exception:
        pass
    return "\n".join(parts)


def maybe_send_digest():
    try:
        h = digest_hour()
        now = time.localtime()
        if now.tm_hour != h:
            return
        today = time.strftime("%Y-%m-%d", now)
        try:
            last = open(DIGEST_LAST_FILE).read().strip()
        except Exception:
            last = ""
        if last == today:
            return
        msg = digest_text()
        if tg.send_message(msg):
            try:
                os.makedirs(TD_STATE, exist_ok=True)
                with open(DIGEST_LAST_FILE, "w") as f:
                    f.write(today)
            except Exception:
                pass
    except Exception:
        pass


# ---------- backups ----------
BACKUP_CONF = os.path.join(TD_STATE, "backup-config.json")
BACKUP_STATUS = os.path.join(TD_STATE, "backup-status.json")
BACKUP_LATEST = os.path.join(TD_HOME, "backups", "bootstrap", "latest.json")


def bk_engine():
    for c in (os.path.join("/data/adb/modules/teldrive-immich", "backup-engine.py"),
              os.path.join(TD_HOME, "backup-engine.py")):
        if os.path.isfile(c):
            return c
    return None


def bk_load_cfg():
    cfg = {"nightly": False, "hour": 3, "keep": 0, "destinations": ["bot"], "immich": True}
    try:
        cfg.update(json.load(open(BACKUP_CONF)) or {})
    except Exception:
        pass
    if not isinstance(cfg.get("destinations"), list):
        cfg["destinations"] = ["bot"]
    return cfg


def bk_save_cfg(cfg):
    os.makedirs(TD_STATE, exist_ok=True)
    tmp = BACKUP_CONF + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, BACKUP_CONF)


def bk_status():
    st = {"running": False, "ok": None, "message": "", "last_run": 0,
          "last_date": "", "bootstrap": ""}
    try:
        st.update(json.load(open(BACKUP_STATUS)) or {})
    except Exception:
        pass
    return st


def bk_destinations(include_primary=False):
    dests = [("bot", "Telegram bot chat (bootstrap)")]
    try:
        d = json.load(open(os.path.join(TD_HOME, "accounts.json")))
        accounts = d.get("accounts", [])
        for a in accounts:
            role = a.get("role")
            if a.get("rclone_remote") and (role == "backup" or (include_primary and role == "primary")):
                label = role_label(role).lower() if role == "backup" else role_label(role)
                dests.append((a["rclone_remote"],
                              "%s (%s account)" % (a.get("label") or a.get("id") or a["rclone_remote"], label)))
    except Exception:
        pass
    return dests


def enc_enabled():
    return tg.read_upload_encryption(TD_CONFIG)


def enc_has_key():
    return tg.config_has_encryption_key(TD_CONFIG)


def enc_set(enabled):
    return tg.set_upload_encryption(enabled, TD_CONFIG)


def enc_restart_teldrive():
    # Stop Teldrive; the supervisor starts it again in about 1 minute.
    try:
        pid = int(open(os.path.join(TD_STATE, "teldrive.pid")).read().strip())
        cmd = open("/proc/%d/cmdline" % pid, "rb").read()
        if b"teldrive" not in cmd:
            return "Teldrive pid file is not Teldrive."
        os.kill(pid, 15)
        return None
    except Exception as e:
        return "Could not stop Teldrive: %s" % e


def enc_text():
    on = enc_enabled()
    return ("New upload encryption: %s\n"
            "When ON, new uploads are encrypted in Telegram. Old files are not changed.\n"
            "Changing this restarts Teldrive (about 1 minute)." % ("ON" if on else "OFF"))


def enc_menu():
    on = enc_enabled()
    return {"inline_keyboard": [
        [{"text": "Turn " + ("OFF" if on else "ON"), "callback_data": "enc_toggle"}],
        [{"text": "Back to Tools", "callback_data": "tools"}],
    ]}


def backup_text():
    cfg = bk_load_cfg()
    st = bk_status()
    lines = ["Backups: %s" % (("ON (nightly at %02d:00)" % int(cfg.get("hour", 3)))
                              if cfg.get("nightly") else "OFF")]
    lines.append("Backup bundle: " + (", ".join(cfg["destinations"]) or "none"))
    lines.append("Recovery file: " + (", ".join(cfg.get("recovery_destinations", cfg["destinations"])) or "none"))
    lines.append("Keep local copies: %d" % int(cfg.get("keep", 0)))
    lines.append("Immich database: " + ("yes" if cfg.get("immich", True) else "no"))
    if st.get("last_run"):
        lines.append("Last run: %s - %s" % (
            time.strftime("%Y-%m-%d %H:%M", time.localtime(st["last_run"])),
            st.get("message", "")))
    else:
        lines.append("No backup yet.")
    if st.get("running"):
        lines.append("A backup job is running now.")
    for destination, result in (st.get("destination_results") or {}).items():
        lines.append("%s: %s" % (destination, result))
    return "\n".join(lines)


def backup_menu():
    cfg = bk_load_cfg()
    rows = []
    rows.append([{"text": "Turn nightly " + ("OFF" if cfg.get("nightly") else "ON"),
                  "callback_data": "bkp_nightly"}])
    rows.append([{"text": "Back up now", "callback_data": "bkp_run"},
                 {"text": "Refresh", "callback_data": "backup"}])
    for did, label in bk_destinations():
        recovery = did in cfg.get("recovery_destinations", cfg["destinations"])
        bundle = did in cfg["destinations"]
        rows.append([
            {"text": "%s %s recovery" % ("[x]" if recovery else "[ ]", label),
             "callback_data": "bkp_recovery:" + did},
            {"text": "%s %s bundle" % ("[x]" if bundle else "[ ]", label),
             "callback_data": "bkp_dest:" + did},
        ])
    h = int(cfg.get("hour", 3))
    rows.append([{"text": "Hour -1", "callback_data": "bkp_hour:-1"},
                 {"text": "%02d:00" % h, "callback_data": "backup"},
                 {"text": "Hour +1", "callback_data": "bkp_hour:1"}])
    rows.append([{"text": "Restore latest", "callback_data": "bkp_restore"},
                 {"text": "Restore wizard", "callback_data": "bkp_wizard"}])
    rows.append([{"text": "Back", "callback_data": "menu"}])
    return {"inline_keyboard": rows}


def bk_start(kind="run", extra=None):
    eng = bk_engine()
    if not eng:
        return "backup-engine.py not installed."
    st = bk_status()
    if st.get("running"):
        return "A backup or restore is already running."
    try:
        if kind == "run":
            engine = runpy.run_path(eng)
            cfg = engine["load_cfg"]()
            missing = engine["drives_needing_sign_in"](
                cfg["destinations"] + (cfg.get("recovery_destinations") or [])
            )
            if missing:
                return ("Telegram sign-in required for " + ", ".join(missing)
                        + ". In the wizard, sign in without creating an rclone connection.")
        lf = open(os.path.join(TD_STATE, "backup-output.log"), "w")
        subprocess.Popen([sys.executable, eng, kind] + (extra or []),
                         stdout=lf, stderr=subprocess.STDOUT)
        lf.close()
        return None
    except Exception as e:
        return "Backup did not start: %s" % e


def bk_toggle_nightly():
    cfg = bk_load_cfg()
    cfg["nightly"] = not cfg.get("nightly")
    bk_save_cfg(cfg)


def bk_toggle_dest(did, field):
    cfg = bk_load_cfg()
    allowed = [d[0] for d in bk_destinations()]
    if did not in allowed:
        return
    cfg.setdefault("recovery_destinations", list(cfg["destinations"]))
    ds = cfg[field]
    if did in ds:
        if len(ds) == 1:
            return
        ds.remove(did)
    else:
        ds.append(did)
    bk_save_cfg(cfg)


def bk_adjust_hour(delta):
    cfg = bk_load_cfg()
    cfg["hour"] = (int(cfg.get("hour", 3)) + delta) % 24
    bk_save_cfg(cfg)


def bk_maybe_nightly():
    cfg = bk_load_cfg()
    if not cfg.get("nightly"):
        return
    now = time.localtime()
    if now.tm_hour != int(cfg.get("hour", 3)):
        return
    st = bk_status()
    today = time.strftime("%Y%m%d")
    if st.get("last_date") == today or st.get("running"):
        return
    err = bk_start("run")
    if err:
        log("nightly backup not started: %s" % err)
    else:
        log("nightly backup started")


def wizard_access_reply(restore=False, trash=False):
    back = {"text": "Back", "callback_data": "drive_trash" if trash else "backup" if restore else "menu"}
    try:
        until = tg.open_wizard_window()
    except OSError:
        return "Could not open wizard access.", {"inline_keyboard": [[back]]}
    url = tg.wizard_url() + ("#trashCard" if trash else "#bkpOpenRestore" if restore else "")
    keyboard = {"inline_keyboard": [
        [{"text": "Open wizard", "url": url}],
        [{"text": "Close wizard access opened by bot", "callback_data": "wizard_close"}, back],
    ]}
    return "Wizard access is open until %s. Sign in with your wizard login." % (
        time.strftime("%H:%M", time.localtime(until))), keyboard


def drive_trash_reply():
    binary = os.environ.get("TD_RCLONE") or os.path.join(TD_HOME, "bin", "rclone")
    config = os.environ.get("TD_RCONF") or os.path.join(TD_HOME, "etc", "rclone.conf")
    drives = [(remote, label) for remote, label in bk_destinations(include_primary=True) if remote != "bot"]
    engine_path = os.path.join(os.path.dirname(__file__), "backup-engine.py")
    local_entries = runpy.run_path(engine_path)["drive_trash_entries"] if os.path.isfile(engine_path) else None

    def summary(drive):
        remote, label = drive
        try:
            entries = local_entries(remote) if local_entries else None
            count = len(entries if entries is not None else tg.drive_trash(remote, binary, config))
            return f"{label}: {count} visible trash entries"
        except RuntimeError:
            return f"{label}: could not read Trash"

    with ThreadPoolExecutor(max_workers=3) as pool:
        lines = list(pool.map(summary, drives))
    keyboard = {"inline_keyboard": [
        [{"text": "Open Trash in wizard", "callback_data": "wizard_trash"}],
        [{"text": "Refresh", "callback_data": "drive_trash"}, {"text": "Back", "callback_data": "mounts"}],
    ]}
    return "\n".join(["Teldrive Trash", *(lines or ["No drives configured."])]), keyboard


def handle_command(chat_id, text, message_id):
    text = (text or "").strip()
    cmd = text.split()[0].lower() if text else ""
    # strip @botname
    if "@" in cmd:
        cmd = cmd.split("@")[0]

    if text.startswith("TDU1."):
        handle_unlock_token(chat_id, text, message_id)
        return

    if cmd == "/unlock":
        # Check for stored auto-unlock credential first.
        _typ, _code = _read_stored_cred()
        if _typ and _code:
            if _is_unlocked():
                tg.menu_message("Already unlocked", reply_markup=tg.back_main())
                return
            tg.menu_message("Auto-unlocking with stored credential...")
            ok, notes = _auto_unlock()
            if ok:
                tg.menu_message("Unlocked", reply_markup=tg.back_main())
            else:
                tg.menu_message("Auto-unlock failed: not unlocked\n" + "\n".join(notes[:4]) +
                                "\nStored credential may be wrong. Re-save or clear it in the wizard (Keys backup).\n" +
                                unlock_help_text(), reply_markup=tg.back_main())
        else:
            tg.menu_message(unlock_help_text(), reply_markup=tg.back_main())
        return

    if cmd == "/start" or cmd == "/help":
        tg.menu_message(main_menu_text() + "\n\n" + help_text(), reply_markup=tg.main_menu(),
                        fresh=cmd == "/start")
        return

    if cmd == "/updatenow":
        msg, kb = update_reply(True)
        tg.menu_message(msg, reply_markup=kb)
        return

    if cmd == "/mover":
        tg.menu_message(mover_text(), reply_markup=mover_menu())
        return

    if cmd == "/backup":
        tg.menu_message(backup_text(), reply_markup=backup_menu())
        return

    if cmd == "/backuprestore":
        c = load_confirm()
        if c and c.get("action") == "bkp_restore":
            clear_confirm()
            paths = [BACKUP_LATEST, os.path.splitext(BACKUP_LATEST)[0] + ".enc"]
            bootstrap = max((path for path in paths if os.path.isfile(path)),
                            key=os.path.getmtime, default=None)
            if not bootstrap:
                tg.menu_message("No bootstrap file on the phone.", reply_markup=tg.back_main())
                return
            err = bk_start("restore", ["--from", bootstrap])
            tg.menu_message(err or "Restore started. Teldrive restarts in about 1 minute.",
                            reply_markup=tg.back_main())
            return
        set_confirm("bkp_restore")
        tg.menu_message("Reply /backuprestore again within 60s to restore the latest backup. This overwrites the database.")
        return

    if cmd == "/digesttime":
        parts = text.split()
        if len(parts) < 2:
            tg.menu_message("Digest time now: %02d:00\nPick an hour:" % digest_hour(), reply_markup=digesttime_menu())
            return
        try:
            h = int(parts[1])
            if h < 0 or h > 23:
                raise ValueError
        except Exception:
            tg.menu_message("Use /digesttime 0 to 23")
            return
        try:
            set_digest_hour(h)
            tg.menu_message("Digest time set to %02d:00" % h, reply_markup=tg.main_menu())
        except Exception as e:
            tg.menu_message("Could not save digest time: %s" % e)
        return

    if cmd == "/digest":
        tg.menu_message(digest_text(), reply_markup=tg.back_main())
        return

    if cmd == "/status":
        tg.menu_message("Status:\n" + status_text(), reply_markup=tg.back_main())
        return

    if cmd == "/logs":
        tg.menu_message("Watcher log (last 20):\n" + read_tail(WATCH_LOG, 20), reply_markup=tg.logs_menu())
        return

    if cmd == "/mounts" or cmd == "/drives":
        tg.menu_message("Drives:\n" + mounts_text(), reply_markup=tg.drives_menu())
        return

    if cmd == "/accounts":
        tg.menu_message("Accounts:\n" + accounts_text(), reply_markup=tg.accounts_menu())
        return

    if cmd == "/wizard" or cmd == "/wizardlink":
        note, keyboard = wizard_access_reply()
        tg.menu_message(note, reply_markup=keyboard)
        return

    if cmd == "/sendlog" or cmd == "/crashlog":
        tg.menu_message("Sending logs…", reply_markup=tg.logs_menu())
        for p in (WATCH_LOG, LOG, os.path.join(TD_HOME, "immich-teldrive-mover.log")):
            for f in (p, p + ".old"):
                if os.path.isfile(f):
                    tg.send_document(f, caption=os.path.basename(f))
        tg.menu_message("Log export finished.", reply_markup=tg.logs_menu())
        return

    if cmd == "/encryption":
        tg.menu_message(enc_text(), reply_markup=enc_menu())
        return

    if cmd == "/validate":
        tg.menu_message(validate_text(), reply_markup=tg.back_main())
        return

    if cmd == "/update":
        msg, kb = update_reply(False)
        tg.menu_message(msg, reply_markup=tg.back_main())
        return

    if cmd == "/repair":
        # check confirmation
        c = load_confirm()
        if c and c.get("action") == "repair":
            clear_confirm()
            tg.menu_message("Running repair...")
            # signal the watcher to repair by writing a trigger file
            try:
                with open(os.path.join(TD_STATE, "repair-trigger"), "w") as f:
                    f.write("1\n")
            except Exception:
                pass
            return
        set_confirm("repair")
        tg.menu_message("Reply /repair again within 60s to confirm Immich repair.")
        return

    if cmd == "/restart":
        c = load_confirm()
        if c and c.get("action") == "restart":
            clear_confirm()
            tg.menu_message("Restarting Immich...")
            try:
                with open(os.path.join(TD_STATE, "restart-trigger"), "w") as f:
                    f.write("1\n")
            except Exception:
                pass
            return
        set_confirm("restart")
        tg.menu_message("Reply /restart again within 60s to confirm Immich image server reset.")
        return

    # handle yes/no confirmation text
    if text.lower() in ("yes", "y"):
        c = load_confirm()
        if c:
            clear_confirm()
            if c["action"] == "repair":
                tg.menu_message("Running repair...")
                try:
                    with open(os.path.join(TD_STATE, "repair-trigger"), "w") as f:
                        f.write("1\n")
                except Exception:
                    pass
                return
            if c["action"] == "restart":
                tg.menu_message("Restarting Immich...")
                try:
                    with open(os.path.join(TD_STATE, "restart-trigger"), "w") as f:
                        f.write("1\n")
                except Exception:
                    pass
                return
    tg.menu_message("Unknown command. Try /help", reply_markup=tg.main_menu())


def handle_callback(chat_id, cb):
    global HOMEDROID_PENDING_UPDATE
    data = cb.get("data", "")
    cqid = cb.get("id")
    msg = cb.get("message", {}) or {}
    mid = msg.get("message_id")
    tg.answer_callback(cqid, "OK")
    if data == "status":
        show(mid, "Status:\n" + status_text(), tg.back_main())
    elif data == "tools":
        show(mid, "Tools", tg.tools_menu())
    elif data == "logs":
        show(mid, "Watcher log (last 20):\n" + read_tail(WATCH_LOG, 20), tg.logs_menu())
    elif data == "mounts":
        show(mid, "Drives:\n" + mounts_text(), tg.drives_menu())
    elif data == "accounts":
        show(mid, "Accounts:\n" + accounts_text(), tg.accounts_menu())
    elif data == "drive_trash":
        show(mid, *drive_trash_reply())
    elif data == "validate":
        show(mid, validate_text(), tg.back_tools())
    elif data == "unlock":
        _typ, _code = _read_stored_cred()
        if _typ and _code:
            if _is_unlocked():
                show(mid, "Already unlocked", tg.back_main())
            else:
                show(mid, "Auto-unlocking with stored credential…", {"inline_keyboard": []})
                ok, notes = _auto_unlock()
                if ok:
                    show(mid, "Unlocked", tg.back_main())
                else:
                    show(mid, "Auto-unlock failed: not unlocked\n" + "\n".join(notes[:4]) +
                                "\nStored credential may be wrong. Re-save or clear it in the wizard (Keys backup).\n" +
                                unlock_help_text(), tg.back_main())
        else:
            show(mid, unlock_help_text(), tg.back_main())
    elif data == "restart":
        set_confirm("restart")
        show(mid, "Reply /restart within 60 seconds to confirm the Immich restart.", tg.back_tools())
    elif data == "repair":
        set_confirm("repair")
        show(mid, "Reply /repair within 60 seconds to confirm the Immich repair.", tg.back_tools())
    elif data in ("wizard", "bkp_wizard", "wizard_trash"):
        note, keyboard = wizard_access_reply(restore=data == "bkp_wizard", trash=data == "wizard_trash")
        show(mid, note, keyboard)
    elif data == "wizard_close":
        try:
            tg.close_wizard_window()
            note = "Bot-opened wizard access is closed."
        except OSError:
            note = "Could not close bot-opened wizard access."
        show(mid, note, tg.back_main())
    elif data == "mover":
        show(mid, mover_text(), mover_menu())
    elif data == "refresh_sizes":
        note = _refresh_sizes()
        show(mid, note + "\n\n" + mover_text(), mover_menu())
    elif data == "updates":
        HOMEDROID_PENDING_UPDATE = None
        show(mid, "Updates", updates_menu())
    elif data == "hd_update":
        homedroid_update_reply(mid)
    elif data.startswith("hd_install:"):
        run_homedroid_update(mid, data.split(":", 1)[1])
    elif data == "update":
        msg, kb = update_reply(True)
        show(mid, msg, kb or updates_menu())
    elif data == "upd_yes":
        info = _load_pending_update()
        _clear_pending_update()
        if not info:
            show(mid, "No pending update. Tap Update again.", tg.main_menu())
        else:
            run_update(info, mid)
    elif data == "upd_no":
        _clear_pending_update()
        show(mid, "Updates", updates_menu())
    elif data == "digesttime":
        show(mid, "Digest time now: %02d:00\nPick an hour:" % digest_hour(), digesttime_menu())
    elif data.startswith("dt_set_"):
        try:
            h = int(data.split("_")[-1])
            if h < 0 or h > 23:
                raise ValueError
            set_digest_hour(h)
            show(mid, "Digest time set to %02d:00\nPick an hour:" % h, digesttime_menu())
        except Exception as e:
            show(mid, "Could not save digest time: %s" % e, digesttime_menu())
    elif data == "enc":
        show(mid, enc_text(), enc_menu())
    elif data == "enc_toggle":
        want = not enc_enabled()
        if want and not enc_has_key():
            show(mid, "No encryption key in the Teldrive config. Restore your config keys first.\n\n" + enc_text(), enc_menu())
        else:
            err = enc_set(want)
            if err:
                show(mid, err + "\n\n" + enc_text(), enc_menu())
            else:
                rerr = enc_restart_teldrive()
                note = "Saved. New uploads will be %s." % ("encrypted" if want else "stored without encryption")
                note += " Teldrive is restarting (about 1 minute)." if not rerr else " " + rerr
                show(mid, note + "\n\n" + enc_text(), enc_menu())
    elif data == "backup":
        show(mid, backup_text(), backup_menu())
    elif data == "bkp_nightly":
        bk_toggle_nightly()
        show(mid, backup_text(), backup_menu())
    elif data == "bkp_run":
        err = bk_start("run")
        show(mid, (err or "Backup started.") + "\n\n" + backup_text(), backup_menu())
    elif data.startswith(("bkp_dest:", "bkp_recovery:")):
        action, destination = data.split(":", 1)
        field = "recovery_destinations" if action == "bkp_recovery" else "destinations"
        bk_toggle_dest(destination, field)
        show(mid, backup_text(), backup_menu())
    elif data.startswith("bkp_hour:"):
        try:
            bk_adjust_hour(int(data.split(":", 1)[1]))
        except Exception:
            pass
        show(mid, backup_text(), backup_menu())
    elif data == "bkp_restore":
        set_confirm("bkp_restore")
        show(mid, "Reply /backuprestore within 60 seconds to restore the latest backup. This overwrites the database.", backup_menu())
    elif data == "menu":
        show(mid, main_menu_text(), tg.main_menu())
    elif data == "digest":
        show(mid, digest_text(), digest_menu())
    elif data == "sendlog":
        show(mid, "Sending logs…", tg.logs_menu())
        for p in (WATCH_LOG, LOG, os.path.join(TD_HOME, "immich-teldrive-mover.log")):
            for f in (p, p + ".old"):
                if os.path.isfile(f):
                    tg.send_document(f, caption=os.path.basename(f))
        show(mid, "Log export finished.", tg.logs_menu())


def _wake_lock():
    # Keep the CPU awake so the bot sees Telegram messages in Doze.
    try:
        with open("/sys/power/wake_lock", "w") as f:
            f.write("teldrive-bot")
        log("wake lock set")
    except Exception as e:
        log("wake lock not set: %s" % type(e).__name__)


def main():
    os.makedirs(TD_STATE, exist_ok=True)
    # lock
    lock = LOCK
    try:
        old = int(open(lock).read().strip())
        alive = False
        if old != os.getpid() and os.path.exists("/proc/%d" % old):
            try:
                cmd = open("/proc/%d/cmdline" % old, "rb").read()
                if b"telegram-bot" in cmd:
                    alive = True
            except Exception:
                pass
        if alive:
            log("telegram-bot already running (PID %d); exiting" % old)
            return
        else:
            try:
                os.remove(lock)
            except Exception:
                pass
    except Exception:
        pass
    try:
        with open(lock, "w") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass
    log("telegram-bot starting")
    _wake_lock()
    token, chat_id = tg.load_creds()
    if not token or not chat_id:
        log("no credentials; bot idle (waiting for telegram.conf)")
    # Send main menu on startup if just updated.
    _startup_done = False
    _startup_sent = False
    _startup_msg = ""
    _startup_mid = None
    update_flag = os.path.join(TD_STATE, "just-updated.txt")
    _bot_start_time = time.time()
    offset = None
    # load last offset
    try:
        offset = int(open(os.path.join(TD_STATE, "tg-offset.txt")).read().strip())
    except Exception:
        offset = None
    last_mount_check = 0
    while True:
        try:
            if not token or not chat_id:
                token, chat_id = tg.load_creds()
                time.sleep(10)
                continue
            # Keep the install result on the same menu after reboot.
            if not _startup_done and token and chat_id:
                _startup_done = True
                _just_updated = os.path.isfile(update_flag)
                _tag = ""
                if _just_updated:
                    try:
                        with open(update_flag, encoding="utf-8") as handle:
                            raw = handle.read().strip()
                        try:
                            pending = json.loads(raw)
                        except ValueError:
                            pending = {"tag": raw}
                        _tag = pending.get("tag") or ""
                        _startup_mid = pending.get("message_id")
                    except Exception:
                        _tag = ""
                try:
                    _cred_file = os.path.join(TD_STATE, "unlock_cred.txt")
                    _has_cred = os.path.isfile(_cred_file)
                    if _just_updated and _tag and _local_version() != _tag:
                        _msg = "The phone rebooted, but the installed module is still %s." % _local_version()
                    elif _just_updated:
                        _msg = "Installed %s. Bot is back online." % (_tag or "update")
                    else:
                        _msg = "Bot is back online."
                    _msg += "\nPhone may need unlock: send /unlock"
                    if _has_cred:
                        _msg += " (auto-unlock available)"
                    _startup_msg = _msg
                except Exception:
                    _startup_msg = "Bot is back online.\nPhone may need unlock: send /unlock"
            # Retry sending the startup message until it succeeds (network may be down at boot).
            if _startup_done and not _startup_sent and _startup_msg and token and chat_id:
                try:
                    if (show(_startup_mid, _startup_msg, tg.main_menu())
                            or (_startup_mid is not None and show(None, _startup_msg, tg.main_menu()))):
                        _startup_sent = True
                        try:
                            os.unlink(update_flag)
                        except FileNotFoundError:
                            pass
                except Exception:
                    pass
            # While the startup message has not been sent yet, poll Telegram
            # with a shorter timeout so the retry loop runs faster at boot.
            _poll_to = 5 if (not _startup_sent) else 20
            updates = tg.get_updates(token, offset=offset, timeout=_poll_to)
            maybe_send_digest()
            bk_maybe_nightly()
            # Check mount health every 5 minutes.
            if time.time() - last_mount_check > 300:
                last_mount_check = time.time()
                dead = []
                storage = "/data/user/0/dev.homedroid/files/appdata/immich/storage"
                try:
                    mounted_paths = []
                    for row in open("/proc/mounts"):
                        parts = row.split()
                        if len(parts) >= 3 and storage in parts[1]:
                            mounted_paths.append(parts[1])
                    for mp in mounted_paths:
                        if not _mount_alive(mp):
                            dead.append(mp)
                            # Force unmount stale mount.
                            try:
                                fm = os.environ.get("TD_FUSERMOUNT") or os.path.join(TD_HOME, "bin", "fusermount3")
                                import subprocess as _sp2
                                _sp2.run([fm, "-u", mp], capture_output=True, timeout=5)
                            except Exception:
                                pass
                            try:
                                import subprocess as _sp2
                                _sp2.run(["umount", "-l", mp], capture_output=True, timeout=5)
                            except Exception:
                                pass
                except Exception:
                    pass
                # Check backup accounts too.
                try:
                    import json as _j
                    p = os.path.join(TD_HOME, "accounts.json")
                    if not os.path.isfile(p):
                        p = "/data/adb/modules/teldrive-immich/accounts.json"
                    d = _j.load(open(p))
                    rclone_bin = os.environ.get("TD_RCLONE") or os.path.join(TD_HOME, "bin", "rclone")
                    conf = os.environ.get("TD_RCONF") or os.path.join(TD_HOME, "etc", "rclone.conf")
                    health_results = _load_backup_health()
                    net_down = False
                    for a in d.get("accounts", []):
                        if a.get("role") != "backup":
                            continue
                        remote = a.get("rclone_remote", "")
                        if not remote:
                            continue
                        label = a.get("label") or a.get("id", "?")
                        status, detail = _check_backup_remote(remote, rclone_bin, conf)
                        health_results[remote] = {"status": status, "detail": detail, "ts": time.time()}
                        if status == "NO_NETWORK":
                            net_down = True
                        elif status in ("DEAD",):
                            dead.append("%s (backup)" % label)
                        # BUSY: do not alert, just cache.
                    _save_backup_health(health_results)
                    # Grace period: skip no-network alert for the first 10 min after boot.
                    # The phone may still be connecting to the network.
                    _boot_grace = (time.time() - _bot_start_time) < 600
                    if net_down and not _boot_grace and tg.rate_ok("no_network"):
                        tg.send_message("ALERT: no network. Phone cannot reach Teldrive server.\nCheck phone internet connection.")
                except Exception:
                    pass
                # Grace period: skip dead alerts for the first 10 min after boot.
                _boot_grace = (time.time() - _bot_start_time) < 600
                if dead and not _boot_grace and tg.rate_ok("mount_dead"):
                    tg.send_message("ALERT: mount not responding:\n" + "\n".join(dead) + "\nAccount may have been signed out. Re-login via wizard.")
            for u in updates:
                offset = u.get("update_id", 0) + 1
                try:
                    with open(os.path.join(TD_STATE, "tg-offset.txt"), "w") as f:
                        f.write(str(offset))
                except Exception:
                    pass
                msg = u.get("message")
                if msg:
                    cid = msg.get("chat", {}).get("id")
                    text = msg.get("text")
                    if (is_allowed(cid) and isinstance(text, str) and text.strip()
                            and not (msg.get("from") or {}).get("is_bot")):
                        handle_command(cid, text, msg.get("message_id"))
                cb = u.get("callback_query")
                if cb:
                    cid = cb.get("from", {}).get("id") or cb.get("message", {}).get("chat", {}).get("id")
                    if not is_allowed(cid):
                        continue
                    handle_callback(cid, cb)
        except Exception as e:
            log("bot loop error: %s" % e)
            time.sleep(5)
        time.sleep(1)


if __name__ == "__main__":
    main()
