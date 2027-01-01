#!/usr/bin/env python3
"""Teldrive setup wizard helper (phone, LAN, and Tailscale).

Run as root on the phone. Serves wizard.html and small JSON APIs that talk
to the local Teldrive server and to rclone. It never prints secrets.
A wizard login protects the page and APIs.
"""
import base64
import configparser
import hashlib
import hmac
import ipaddress
import json
import os
import re
import runpy
import secrets
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from telegram_common import last_media_copy
from storage_retirement import cleanup_retired_accounts, retirement_records
import storage_progress
import storage_switch_job
from telegram_recovery import RecoveryError, TelegramRecovery

# Bind all interfaces by default so Tailscale and the local network can reach it.
# The wizard login protects every API route.
HOST = os.environ.get("TD_WIZARD_HOST", "0.0.0.0")
PORT = int(os.environ.get("TD_WIZARD_PORT", "8091"))
TELDRIVE = "http://127.0.0.1:8090"

TD_HOME = os.environ.get("TD_HOME", "/data/adb/teldrive-immich")
TD_MODDIR = os.environ.get("TD_MODDIR", "/data/adb/modules/teldrive-immich")
TD_STATE = os.environ.get("TD_STATE", TD_HOME + "/.state")
CONFIG_FILE = os.environ.get("TD_CONFIG", TD_HOME + "/.teldrive/config.toml")
TD_CONFIG = os.environ.get("TD_CONFIG", TD_HOME + "/.teldrive/config.toml")
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import telegram_common as tg
ACCOUNTS_FILE = os.environ.get("TD_ACCOUNTS", os.path.join(HERE, "accounts.json"))
STATE_DIR = TD_STATE
TMP_CONF = os.path.join(STATE_DIR, "test-rclone.conf")
RCLONE_CONF = os.environ.get("TD_RCONF") or (TD_HOME + "/etc/rclone.conf")
def _read_state_media_root():
    try:
        with open(os.path.join(TD_STATE, "media_root"), "r", encoding="utf-8") as f:
            v = f.read().strip()
            if v:
                return v
    except Exception:
        pass
    return None

IMMICH_STORAGE = os.environ.get("TD_STORAGE") or os.environ.get("IMMICH_STORAGE") or _read_state_media_root() or "/data/user/0/dev.homedroid/files/appdata/immich/storage"
TD_RESOLV = os.environ.get("TD_RESOLV", TD_HOME + "/etc/resolv.conf")
TD_LOG = os.environ.get("TD_LOG", TD_HOME + "/supervisor.log")

RCLONE_CANDIDATES = [
    os.path.join(TD_HOME, "bin", "rclone"),
    "/usr/bin/rclone",
    "rclone",
]

TELDRIVE_CANDIDATES = [
    os.path.join(TD_HOME, "bin", "teldrive"),
    "teldrive",
]

PROOT_CANDIDATES = [
    os.path.join(TD_HOME, "bin", "proot"),
    "/data/user/0/dev.homedroid/files/bin/proot",
    "/usr/bin/proot",
    "/system/bin/proot",
]

LAYOUT_APPLY_CANDIDATES = [
    os.path.join(HERE, "layout-apply.py"),
    os.path.join(TD_MODDIR, "layout-apply.py"),
    "/data/adb/modules/teldrive-immich/layout-apply.py",
]

# Setup layouts. Each account has a role:
#   primary - Immich reads from this account
#   backup - every file gets a full copy in each backup account
LAYOUTS = {
    "single": {"label": "Single account", "roles": ["primary"]},
    "backup2": {"label": "Two full copies (primary + backup)", "roles": ["primary", "backup"]},
    "custom": {"label": "Custom", "roles": None},
}
MAX_ACCOUNTS = 10
USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{2,32}$")
ALLOWED_RE = re.compile(r"^(\s*)allowed-users\s*=\s*\[(.*?)\]\s*(#.*)?$")

# In-memory state for the current wizard run. Secrets stay here, not on disk.
STATE = {
    "access_token": None,
    "flow": None,
    "user": None,
    "pendingAccountId": None,
    "test_key": None,
    "test_remote": None,
}

APPLY_JOB = {"proc": None, "log": None, "plan": False}
LAYOUT_REQUEST_LOCK = threading.Lock()
RESTART_FLAG = os.path.join(TD_STATE, "wizard-restart-in-progress")
TELDRIVE_PID_FILE = os.path.join(TD_STATE, "teldrive.pid")

# Wizard login. Only a salted password hash is stored on disk.
AUTH_FILE = os.path.join(TD_STATE, "wizard-auth.json")
WINDOW_FILE = os.path.join(TD_STATE, "wizard-open-until")
ACCESS_FILE = os.path.join(TD_STATE, "wizard-access.json")
TAILSCALE_RANGE = ipaddress.ip_network("100.64.0.0/10")
AUTH_ITERATIONS = 200000
SESSION_TTL = 7 * 24 * 3600
SESSIONS = {}  # token -> {"username": str, "expires": float}
SETUP_LOCK = threading.Lock()
TELEGRAM_RECOVERY_LOCK = threading.Lock()


def access_status():
    local_until = bot_until = 0
    networks = []
    try:
        with open(ACCESS_FILE, encoding="utf-8") as handle:
            saved = json.load(handle)
        local_until = float(saved.get("until", 0))
        networks = [name for name in saved.get("networks", []) if name in ("tailscale", "wifi")]
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    try:
        with open(WINDOW_FILE, encoding="utf-8") as handle:
            bot_until = float(handle.read().strip())
    except (OSError, ValueError):
        pass
    now = time.time()
    return {"ok": True, "until": local_until if local_until > now else 0,
            "networks": networks, "botUntil": bot_until if bot_until > now else 0}


def save_wizard_access(body):
    if body.get("close") is True:
        for path in (ACCESS_FILE, WINDOW_FILE):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass
        return 200, access_status()
    minutes = body.get("minutes")
    networks = body.get("networks")
    if (type(minutes) is not int or minutes < 1 or minutes > 525600 or not isinstance(networks, list)
            or not networks or any(name not in ("tailscale", "wifi") for name in networks)):
        return 400, {"ok": False, "error": "Choose a network and enter a positive number of minutes."}
    os.makedirs(TD_STATE, mode=0o700, exist_ok=True)
    fd, path = tempfile.mkstemp(prefix="wizard-access-", dir=TD_STATE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"until": int(time.time()) + minutes * 60, "networks": list(dict.fromkeys(networks))}, handle)
        os.replace(path, ACCESS_FILE)
    finally:
        if os.path.exists(path):
            os.unlink(path)
    return 200, access_status()


def wizard_open(local=False, network=None):
    if local:
        return True
    if not network:
        return False
    state = access_status()
    return bool((state["until"] and network in state["networks"]) or state["botUntil"])


def remote_network(peer, destination):
    try:
        source_ip = ipaddress.IPv4Address(peer)
        local_ip = ipaddress.IPv4Address(destination)
    except ValueError:
        return None
    if source_ip in TAILSCALE_RANGE and local_ip in TAILSCALE_RANGE:
        return "tailscale"
    ip = shutil.which("ip")
    if not ip or source_ip.is_loopback:
        return None
    try:
        result = subprocess.run([ip, "-o", "-4", "addr", "show", "up"],
                                capture_output=True, text=True, timeout=2, check=True)
        for line in result.stdout.splitlines():
            fields = line.split()
            if len(fields) >= 4 and fields[1].startswith("wlan") and fields[2] == "inet":
                interface = ipaddress.IPv4Interface(fields[3])
                if interface.ip == local_ip and source_ip in interface.network:
                    return "wifi"
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def android_loopback_transport(peer, destination):
    """Classify a loopback TCP connection by the process owning its client socket."""
    homedroid_uid = None
    try:
        homedroid_uid = os.stat("/data/user/0/dev.homedroid").st_uid
    except OSError:
        pass

    def endpoint(field):
        address, port = field.split(":")
        packed = b"".join(struct.pack("=I", int(address[i:i + 8], 16))
                          for i in range(0, len(address), 8))
        ip = ipaddress.ip_address(packed)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        return str(ip), int(port, 16)

    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(table, encoding="utf-8") as handle:
                entries = handle.readlines()[1:]
        except OSError:
            continue
        for line in entries:
            fields = line.split()
            if len(fields) > 9 and fields[3] == "01" and endpoint(fields[1]) == peer and endpoint(fields[2]) == destination:
                uid, inode = int(fields[7]), fields[9]
                break
        else:
            continue
        break
    else:
        return None

    socket_link = "socket:[%s]" % inode
    for pid in os.listdir("/proc"):
        if not pid.isdecimal():
            continue
        directory = "/proc/" + pid
        try:
            if os.stat(directory).st_uid != uid:
                continue
            for descriptor in os.listdir(directory + "/fd"):
                try:
                    if os.readlink(directory + "/fd/" + descriptor) != socket_link:
                        continue
                    executable = os.path.basename(os.readlink(directory + "/exe"))
                    if executable in ("libtailscaled.so", "tailscaled"):
                        return "tailscale" if homedroid_uid is not None and uid == homedroid_uid else None
                    if uid == homedroid_uid or executable in ("sshd", "sshd-session", "libsshd.so"):
                        return None
                    return "local"
                except OSError:
                    continue
        except OSError:
            continue
    return None


UNLOCK_KEY_FILE = os.path.join(TD_STATE, "unlock.key")
UNLOCK_HTML_FILE = os.path.join(HERE, "td-unlock.html")


def ensure_unlock_key():
    """Make the unlock key once (random hex) and return it. Never log it."""
    try:
        os.makedirs(TD_STATE, mode=0o700, exist_ok=True)
    except Exception:
        pass
    try:
        fd = os.open(UNLOCK_KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32) + "\n")
        try:
            os.chmod(UNLOCK_KEY_FILE, 0o600)
        except Exception:
            pass
    except FileExistsError:
        pass
    except Exception:
        pass
    try:
        with open(UNLOCK_KEY_FILE, "r", encoding="utf-8") as f:
            return f.read().strip() or None
    except Exception:
        return None


def rotate_log(path, max_bytes=2097152):
    try:
        if os.path.isfile(path) and os.path.getsize(path) > max_bytes:
            old = path + ".old"
            try:
                os.remove(old)
            except Exception:
                pass
            os.replace(path, old)
    except Exception:
        pass


def is_alive(pid):
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def rclone_bin():
    for c in RCLONE_CANDIDATES:
        if c == "rclone" or os.path.isfile(c):
            return c
    return "rclone"


def teldrive_bin():
    for c in TELDRIVE_CANDIDATES:
        if c == "teldrive" or (os.path.isfile(c) and os.access(c, os.X_OK)):
            return c
    try:
        out = subprocess.check_output(["which", "teldrive"], stderr=subprocess.DEVNULL, text=True).strip()
        if out and os.path.isfile(out):
            return out
    except Exception:
        pass
    return None


def proot_bin():
    for c in PROOT_CANDIDATES:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    try:
        out = subprocess.check_output(["which", "proot"], stderr=subprocess.DEVNULL, text=True).strip()
        if out and os.path.isfile(out):
            return out
    except Exception:
        pass
    return None


def read_teldrive_pid():
    try:
        with open(TELDRIVE_PID_FILE, "r", encoding="utf-8") as f:
            return int(f.read().strip())
    except Exception:
        return None


def teldrive_pids():
    pids = set()
    pid = read_teldrive_pid()
    if pid and is_alive(pid):
        pids.add(pid)
    try:
        names = os.listdir("/proc")
    except Exception:
        names = []
    for d in names:
        if not d.isdigit():
            continue
        try:
            with open("/proc/%s/cmdline" % d, "rb") as f:
                cmd = f.read().replace(b"\x00", b" ").decode("utf-8", "replace")
        except Exception:
            continue
        if "teldrive" in cmd and " run" in cmd and "wizard" not in cmd:
            pids.add(int(d))
    return sorted(pids)


def http_json(method, path, body=None, token=None, headers=None, timeout=30):
    url = TELDRIVE + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("Accept", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return r.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except ValueError:
            payload = {"message": raw[:300]}
        return e.code, payload


def err_message(payload, status):
    if isinstance(payload, dict):
        for k in ("message", "error", "detail"):
            if payload.get(k):
                return str(payload[k])
        if isinstance(payload.get("error"), dict):
            return str(payload["error"].get("message", "")) or "error %s" % status
    return "error %s" % status


def load_accounts(path=None):
    try:
        with open(path or ACCOUNTS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"accounts": [], "backup": {"enabled": False}}


def save_accounts(data, path=None):
    path = path or ACCOUNTS_FILE
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    try:
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        try:
            os.remove(tmp)
        except Exception:
            pass


def derive_layout(accounts):
    roles = [a.get("role") for a in accounts]
    if roles == ["primary"]:
        return "single"
    if roles == ["primary", "backup"]:
        return "backup2"
    return "custom"


def current_layout(data):
    lay = data.get("layout")
    if lay in LAYOUTS and LAYOUTS[lay]["roles"] is not None:
        return lay
    derived = derive_layout(data.get("accounts", []))
    if lay == "custom" or derived == "custom":
        return "custom"
    return derived


def letter(i):
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def teldrive_up():
    try:
        status, _ = http_json("GET", "/v1/health", timeout=3)
        if status == 200:
            return True
    except Exception:
        pass
    try:
        status, _ = http_json("GET", "/v1/me", timeout=3)
        return status in (200, 401)
    except Exception:
        return False


def config_exists():
    return os.path.isfile(CONFIG_FILE)


def find_account(acc_id):
    connecting = STATE.get("connectingAccount")
    if connecting and connecting["id"] == acc_id:
        return connecting
    pending = load_accounts(layout_proposal()).get("accounts", [])
    for a in pending + load_accounts().get("accounts", []):
        if a.get("id") == acc_id:
            return a
    return None


def ensure_resolv():
    try:
        os.makedirs(os.path.dirname(TD_RESOLV), exist_ok=True)
        if not os.path.isfile(TD_RESOLV) or os.path.getsize(TD_RESOLV) == 0:
            with open(TD_RESOLV, "w", encoding="utf-8") as f:
                f.write("nameserver 8.8.8.8\nnameserver 1.1.1.1\n")
    except Exception:
        pass


def start_teldrive():
    """Start Teldrive directly (proot + resolv.conf), not relying on the supervisor."""
    if teldrive_pids():
        return True
    tb = teldrive_bin()
    if not tb:
        return False
    pb = proot_bin()
    ensure_resolv()
    try:
        os.makedirs(os.path.dirname(os.path.join(TD_HOME, "teldrive.log")), exist_ok=True)
        logf = open(os.path.join(TD_HOME, "teldrive.log"), "a")
        os.makedirs(os.path.join(TD_HOME, ".tmp"), exist_ok=True)
        env = dict(os.environ)
        env["TMPDIR"] = os.path.join(TD_HOME, ".tmp")
        env["PROOT_TMP_DIR"] = os.path.join(TD_HOME, ".tmp")
        if os.path.isfile("/etc/resolv.conf") and os.path.getsize("/etc/resolv.conf") > 0:
            cmd = [tb, "run", "--config", CONFIG_FILE]
        elif pb and os.path.isfile(TD_RESOLV):
            cmd = [pb, "-b", TD_RESOLV + ":/etc/resolv.conf", tb, "run", "--config", CONFIG_FILE]
        else:
            cmd = [tb, "run", "--config", CONFIG_FILE]
        p = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=env)
        try:
            os.makedirs(TD_STATE, exist_ok=True)
            with open(TELDRIVE_PID_FILE, "w", encoding="utf-8") as f:
                f.write(str(p.pid))
        except Exception:
            pass
        sys.stderr.write("wizard: spawned teldrive pid=%d\n" % p.pid)
    except Exception as e:
        sys.stderr.write("wizard: start teldrive failed: %s\n" % e)
        return False
    for _ in range(20):
        time.sleep(1)
        if teldrive_up():
            return True
    return teldrive_up()


def set_restart_flag():
    try:
        os.makedirs(TD_STATE, exist_ok=True)
        with open(RESTART_FLAG, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass


def clear_restart_flag():
    try:
        os.remove(RESTART_FLAG)
    except Exception:
        pass


def restart_teldrive():
    """Stop Teldrive and start it again directly (do not wait for the supervisor)."""
    set_restart_flag()
    try:
        for p in teldrive_pids():
            try:
                os.kill(p, signal.SIGTERM)
            except Exception:
                pass
        for _ in range(10):
            time.sleep(1)
            if not teldrive_pids():
                break
        for p in teldrive_pids():
            try:
                os.kill(p, signal.SIGKILL)
            except Exception:
                pass
        try:
            os.remove(TELDRIVE_PID_FILE)
        except Exception:
            pass
        if not start_teldrive():
            return False, "Teldrive did not come back. Check the service log."
        for _ in range(90):
            time.sleep(2)
            if teldrive_up():
                return True, None
        return False, "Teldrive did not come back in 180 seconds. Check the service log."
    finally:
        clear_restart_flag()


def update_allowed_users(names):
    names = [n.strip().lstrip("@") for n in names if n and n.strip()]
    if not names:
        return [], None, False
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            lines = f.read().splitlines(True)
    except Exception as e:
        return [], "Cannot read Teldrive config: %s" % e, False
    idx = None
    existing = []
    for i, ln in enumerate(lines):
        m = ALLOWED_RE.match(ln.rstrip("\r\n"))
        if m:
            idx = i
            existing = [u.lstrip("@").strip() for u in re.findall(r'"([^"]*)"', m.group(2))]
            break
    if idx is None:
        return [], "No allowed-users line found in the Teldrive config.", False
    have = set(u.lower() for u in existing)
    added = []
    for n in names:
        if n.lower() not in have:
            existing.append(n)
            have.add(n.lower())
            added.append(n)
    if not added:
        return [], None, False
    m = ALLOWED_RE.match(lines[idx].rstrip("\r\n"))
    nl = "\n" if lines[idx].endswith("\n") else ""
    lines[idx] = m.group(1) + "allowed-users = [" + ", ".join('"%s"' % u for u in existing) + "]" + nl
    bak = CONFIG_FILE + ".bak-allowed"
    if not os.path.exists(bak):
        try:
            shutil.copy2(CONFIG_FILE, bak)
            os.chmod(bak, 0o600)
        except Exception:
            pass
    tmp = CONFIG_FILE + ".tmp-wizard"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("".join(lines))
        os.chmod(tmp, 0o600)
        os.replace(tmp, CONFIG_FILE)
    except Exception as e:
        try:
            os.remove(tmp)
        except Exception:
            pass
        return [], "Cannot write Teldrive config: %s" % e, False
    restarted, msg = restart_teldrive()
    return added, (None if restarted else msg), restarted


def layout_proposal():
    return os.path.join(TD_STATE, "layout-pending.json")


def confirmed_switch_pending():
    return os.path.isfile(os.path.join(TD_STATE, storage_switch_job.PENDING))


def begin_storage_connection(body):
    with LAYOUT_REQUEST_LOCK:
        if confirmed_switch_pending() or os.path.exists(layout_proposal() + ".applying"):
            return 409, {"ok": False, "error": "Finish the current storage change first."}
        username = (body.get("telegram_username") or "").strip().lstrip("@")
        role = body.get("role")
        if not USERNAME_RE.fullmatch(username) or role not in ("primary", "backup"):
            return 400, {"ok": False, "error": "Choose a Telegram username and storage role."}
        active = load_accounts().get("accounts", [])
        accounts = load_accounts(layout_proposal()).get("accounts", []) or active
        replace_id = body.get("replaceId")
        old = next((a for a in accounts if a["id"] == replace_id), None)
        if replace_id and not old:
            return 409, {"ok": False, "error": "Refresh the storage accounts and select the account to replace."}
        if old and role != old["role"]:
            return 400, {"ok": False, "error": "A replacement keeps the role of the account it replaces."}
        active_primaries = sum(a["role"] == "primary" for a in active)
        if (not old and role == "primary" and active_primaries <= 1
                and any(a["role"] == "primary" for a in accounts)):
            return 400, {"ok": False, "error": "Add the new account as a backup. Use Make primary to switch."}
        if len(accounts) >= MAX_ACCOUNTS and not old:
            return 409, {"ok": False, "error": "Replace or retire an account before connecting another."}
        if any((a.get("telegram_username") or "").casefold() == username.casefold()
               for a in accounts if a["id"] != replace_id):
            return 409, {"ok": False, "error": "This Telegram account is already in the storage layout."}
        if old and username.casefold() == (old.get("telegram_username") or "").casefold():
            return 409, {"ok": False, "error": "Use Reconnect Telegram for the same account."}
        if not any(a["role"] == "primary" for a in accounts if a["id"] != replace_id) and role != "primary":
            return 400, {"ok": False, "error": "Connect a primary account first."}
        account_id = "account-" + uuid.uuid4().hex
        account = {"id": account_id, "label": "Connect @" + username, "role": role,
                   "telegram_username": username, "rclone_remote": "teldrive-" + account_id,
                   "replaceId": replace_id}
        names = [a["telegram_username"] for a in active + accounts if a.get("telegram_username")]
        _, warning, _ = update_allowed_users(list(dict.fromkeys(names + [username])))
        if warning:
            return 409, {"ok": False, "error": warning}
        STATE["connectingAccount"] = account
        return 200, {"ok": True, "account": account}


def finish_storage_connection(account):
    with LAYOUT_REQUEST_LOCK:
        current = load_accounts(layout_proposal()).get("accounts", []) or load_accounts().get("accounts", [])
        replace_id = account.get("replaceId")
        if replace_id and not any(a["id"] == replace_id for a in current):
            return 409, {"ok": False, "error": "The account being replaced changed during sign-in."}
        rows = [account if a["id"] == replace_id else a for a in current]
        if not replace_id:
            rows.append(account)
        code, result = save_layout_draft({"accounts": rows})
        if code == 200:
            STATE.pop("connectingAccount", None)
        return code, result


def handle_save_layout(body):
    with LAYOUT_REQUEST_LOCK:
        return save_layout_draft(body)


def handle_discard_layout():
    with LAYOUT_REQUEST_LOCK:
        proposal = layout_proposal()
        proc = APPLY_JOB.get("proc")
        if confirmed_switch_pending() or os.path.exists(proposal + ".applying") or (proc is not None and proc.poll() is None):
            return 409, {"ok": False, "error": "A storage change is still running."}
        active = load_accounts().get("accounts", [])
        candidate = STATE.get("connectingAccount")
        draft = load_accounts(proposal).get("accounts", []) + ([candidate] if candidate else [])
        staged = [a for a in draft if re.fullmatch(r"account-[a-f0-9]{32}", a.get("id") or "")
                  and a.get("rclone_remote") == "teldrive-" + a["id"]]
        try:
            retired = retirement_records(staged, active, RCLONE_CONF)
            if retired:
                engine_path = backup_engine_path()
                if not engine_path:
                    return 409, {"ok": False, "error": "Could not clean up the unused connection. Try again."}
                revoke = runpy.run_path(engine_path)["revoke_retired_storage_key"]
                for account in retired:
                    if account.get("key_digest"):
                        revoke(account, account["key_digest"])
                cleanup_retired_accounts(retired, active, RCLONE_CONF, lambda _: None, lambda *_: None)
        except (OSError, ValueError, configparser.Error):
            return 409, {"ok": False, "error": "Could not clean up the unused connection. Try again."}
        try:
            os.unlink(proposal)
        except FileNotFoundError:
            pass
        if candidate:
            STATE.pop("connectingAccount", None)
            if (STATE.get("flow") or {}).get("accountId") == candidate["id"]:
                STATE["flow"] = None
        return 200, {"ok": True}


def save_layout_draft(body):
    if confirmed_switch_pending() or os.path.exists(layout_proposal() + ".applying"):
        return 409, {"ok": False, "error": "Retry the current storage change before editing it."}
    layout = "custom"
    raw = body.get("accounts")
    if not isinstance(raw, list) or not raw:
        return 400, {"ok": False, "error": "The account list is empty."}
    if len(raw) > MAX_ACCOUNTS:
        return 400, {"ok": False, "error": "Too many accounts (max %d)." % MAX_ACCOUNTS}
    old = load_accounts()
    old_accs = old.get("accounts", [])
    old_by_id = {a.get("id"): a for a in old_accs}
    staged = config_exists() and bool(old_accs)
    draft = load_accounts(layout_proposal()).get("accounts", []) if staged else []
    known_by_id = {a.get("id"): a for a in draft + old_accs}
    connecting = STATE.get("connectingAccount")
    if connecting:
        known_by_id[connecting["id"]] = connecting
    if any(not isinstance(item, dict) or
           (item.get("id") and (not isinstance(item["id"], str) or
                               not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", item["id"])))
           for item in raw):
        return 400, {"ok": False, "error": "Invalid account identifier."}
    requested_ids = [item["id"] for item in raw if item.get("id")]
    if len(set(requested_ids)) != len(requested_ids):
        return 400, {"ok": False, "error": "A storage account appears more than once."}
    if staged and any(acc_id not in known_by_id for acc_id in requested_ids):
        return 409, {"ok": False, "error": "Refresh the storage accounts and try again."}
    used_ids = set(requested_ids)
    accounts = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            return 400, {"ok": False, "error": "Bad account entry."}
        role = item.get("role")
        if role not in ("primary", "backup"):
            return 400, {"ok": False, "error": "Each account must be primary or backup."}
        username = (item.get("telegram_username") or "").strip().lstrip("@")
        if username and not USERNAME_RE.match(username):
            return 400, {"ok": False, "error": "Bad Telegram username: " + username}
        acc_id = item.get("id")
        if not acc_id:
            acc_id = "account-" + uuid.uuid4().hex if staged else chr(97 + i)
            while acc_id in used_ids:
                acc_id = acc_id + "x"
            used_ids.add(acc_id)
        previous = known_by_id.get(acc_id, {})
        previous_username = previous.get("telegram_username", "")
        if not username:
            username = previous_username
        if staged and previous_username and username.lower() != previous_username.lower():
            return 400, {"ok": False, "error": "Add the new Telegram account on a separate row to keep the current drive connected."}
        accounts.append({
            "id": acc_id,
            "label": "Account " + letter(i),
            "role": role,
            "mount": "",
            "telegram_username": username,
            "rclone_remote": previous.get("rclone_remote") or ("teldrive-" + acc_id),
        })
    primary_count = sum(a["role"] == "primary" for a in accounts)
    if not primary_count:
        return 400, {"ok": False, "error": "At least one primary account is required."}
    if primary_count > 1 and sum(a["role"] == "primary" for a in old_accs) <= 1:
        return 400, {"ok": False, "error": "Use one primary account. Set additional accounts as backups."}
    used_mounts = set()
    for a in accounts:
        prev = old_by_id.get(a["id"])
        if a["role"] == "primary" and prev and prev.get("role") == "primary" and prev.get("mount"):
            a["mount"] = prev["mount"]
            used_mounts.add(a["mount"])
    for a in accounts:
        if a["role"] == "primary" and not a["mount"]:
            a["mount"] = "teldrive-" + a["id"]
            used_mounts.add(a["mount"])

    new_primaries = {a["id"]: a for a in accounts if a["role"] == "primary"}
    old_primaries = {a.get("id"): a for a in old_accs if a.get("role") == "primary"}
    retired = []
    for acc_id, a in old_primaries.items():
        if acc_id not in new_primaries or new_primaries[acc_id].get("mount") != a.get("mount"):
            now = "backup" if acc_id in [x["id"] for x in accounts if x["role"] == "backup"] else "removed"
            retired.append({"id": acc_id, "mount": a.get("mount", ""),
                            "remote": a.get("rclone_remote", ""), "now": now})
    new_backups = [a["id"] for a in accounts
                   if a["role"] == "backup" and not (old_by_id.get(a["id"], {}).get("role") == "backup")]
    new_primaries_added = [a["id"] for a in accounts
                        if a["role"] == "primary" and old_by_id.get(a["id"], {}).get("role") != "primary"]

    data = {
        "layout": layout,
        "accounts": accounts,
        "backup": old.get("backup", {"enabled": False, "target_remote": "", "target_path": "", "schedule": "weekly"}),
    }
    if staged:
        os.makedirs(TD_STATE, exist_ok=True)
        save_accounts(data, layout_proposal())
    else:
        save_accounts(data)
    names = list(dict.fromkeys(a["telegram_username"] for a in old_accs + accounts if a.get("telegram_username")))
    added, err, restarted = update_allowed_users(names)
    return 200, {
        "ok": True,
        "layout": layout,
        "layoutLabel": LAYOUTS[layout]["label"],
        "accounts": accounts,
        "added": added,
        "restarted": restarted,
        "warning": err,
        "staged": staged,
        "changes": {
            "retired": retired,
            "newBackups": new_backups,
            "newPrimaries": new_primaries_added,
        },
    }


def handle_status():
    pending = load_accounts(layout_proposal())
    active = load_accounts()
    accts = pending if pending.get("accounts") else active
    lay = current_layout(accts)
    return {
        "teldriveUp": teldrive_up(),
        "api": TELDRIVE,
        "firstRun": not config_exists(),
        "teldriveBin": teldrive_bin(),
        "layout": lay,
        "layoutPending": bool(pending.get("accounts")),
        "layoutApplying": confirmed_switch_pending() or os.path.isfile(layout_proposal() + ".applying"),
        "activeAccounts": [
            {key: a.get(key) for key in ("id", "label", "role", "mount", "telegram_username", "rclone_remote")}
            for a in active.get("accounts", [])
        ],
        "connectingAccount": STATE.get("connectingAccount"),
        "layoutLabel": LAYOUTS.get(lay, {}).get("label", "Custom"),
        "moverSignInDrives": tg.mover_sign_in_drives(TD_STATE),
        "storageProgress": (storage_progress.load(
            active.get("accounts", []), CONFIG_FILE, RCLONE_CONF, TD_STATE,
            IMMICH_STORAGE, os.path.join(HERE, "backup-engine.py"))
            if config_exists() and active.get("accounts") else None),
        "accounts": [
            {
                "id": a.get("id"),
                "label": a.get("label"),
                "role": a.get("role"),
                "mount": a.get("mount", ""),
                "telegram_username": a.get("telegram_username", ""),
                "rclone_remote": a.get("rclone_remote"),
                "loggedIn": bool(STATE.get("user"))
                and STATE["user"].get("accountId") == a.get("id"),
            }
            for a in accts.get("accounts", [])
        ],
        "flow": {
            "active": bool(STATE.get("flow")),
            "step": STATE.get("flow", {}).get("step") if STATE.get("flow") else None,
        },
        "user": STATE.get("user"),
        "testKey": STATE.get("test_key"),
        "testRemote": STATE.get("test_remote"),
        "binaries": binary_status(),
        "teldrivePids": teldrive_pids(),
    }


def handle_login_start(body):
    phone = (body.get("phoneNumber") or "").strip().replace(" ", "")
    if not phone.startswith("+") or not phone[1:].isdigit():
        return 400, {"ok": False, "error": "Phone number must start with + and country code."}
    acc = find_account(body.get("accountId") or "")
    if not acc:
        return 400, {"ok": False, "error": "Unknown account."}
    if acc is STATE.get("connectingAccount") and body.get("sessionOnly") is True:
        return 400, {"ok": False, "error": "A new storage account needs its own rclone connection."}
    try:
        status, payload = http_json(
            "POST", "/v1/auth/telegram/start",
            body={"phoneNumber": phone},
            headers={"Idempotency-Key": str(uuid.uuid4())},
        )
    except Exception as e:
        return 400, {"ok": False, "error": "Teldrive did not answer: %s" % e}
    if status not in (200, 201):
        return 400, {"ok": False, "error": err_message(payload, status)}
    STATE["flow"] = {
        "flowId": payload.get("flowId"),
        "passwordRequired": bool(payload.get("passwordRequired")),
        "step": "password" if payload.get("passwordRequired") else "code",
        "phone": phone,
        "accountId": acc["id"],
        "sessionOnly": body.get("sessionOnly") is True,
    }
    return 200, {"ok": True, "flowId": STATE["flow"]["flowId"],
                 "passwordRequired": STATE["flow"]["passwordRequired"]}


def save_tokens(payload):
    token = payload.get("accessToken")
    if not token:
        return False
    STATE["access_token"] = token
    flow = STATE.get("flow") or {}
    STATE["pendingAccountId"] = flow.get("accountId")
    STATE["flow"] = None
    return True


def handle_login_code(body):
    flow = STATE.get("flow")
    if not flow:
        return 400, {"ok": False, "error": "No login in progress."}
    code = (body.get("code") or "").strip()
    if not code:
        return 400, {"ok": False, "error": "Code is empty."}
    status, payload = http_json(
        "POST", "/v1/auth/telegram/verify-code",
        body={"flowId": flow["flowId"], "code": code},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    if status == 202:
        flow["step"] = "password"
        return 200, {"ok": True, "needPassword": True}
    if status != 200:
        return 400, {"ok": False, "error": err_message(payload, status)}
    if not save_tokens(payload):
        return 400, {"ok": False, "error": "Teldrive did not return a login token."}
    return refresh_me(auto_create=True, session_only=flow.get("sessionOnly", False))


def handle_login_password(body):
    flow = STATE.get("flow")
    if not flow:
        return 400, {"ok": False, "error": "No login in progress."}
    pw = body.get("password") or ""
    if not pw:
        return 400, {"ok": False, "error": "Password is empty."}
    status, payload = http_json(
        "POST", "/v1/auth/telegram/verify-password",
        body={"flowId": flow["flowId"], "password": pw},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    if status != 200:
        return 400, {"ok": False, "error": err_message(payload, status)}
    if not save_tokens(payload):
        return 400, {"ok": False, "error": "Teldrive did not return a login token."}
    return refresh_me(auto_create=True, session_only=flow.get("sessionOnly", False))


def refresh_me(auto_create=False, session_only=False):
    status, payload = http_json("GET", "/v1/me", token=STATE.get("access_token"))
    if status != 200:
        if status == 401:
            STATE["access_token"] = None
        return 400, {"ok": False, "error": "Could not read the logged in user: " + err_message(payload, status)}
    account_id = STATE.get("pendingAccountId")
    acc = find_account(account_id) if account_id else None
    expected = (acc or {}).get("telegram_username") or ""
    if expected and expected.casefold() != (payload.get("username") or "").casefold():
        STATE["access_token"] = None
        STATE["user"] = None
        return 400, {"ok": False, "error": "The signed-in Telegram user does not match this storage account."}
    STATE["user"] = {
        "userId": payload.get("userId"),
        "username": payload.get("username"),
        "displayName": payload.get("displayName"),
        "role": payload.get("role"),
        "accountId": STATE.get("pendingAccountId"),
    }
    result = {"ok": True, "user": STATE["user"]}
    if not auto_create or not account_id:
        return 200, result
    if not acc:
        return 200, result
    if session_only:
        key_state, issue = storage_key_health(acc)
        if key_state == "ready":
            result["preservedRemote"] = acc.get("rclone_remote")
        elif key_state == "needs_key":
            _, repaired = handle_create_remote({"accountId": account_id})
            if repaired.get("verified"):
                result["autoRemote"] = repaired.get("remote")
            else:
                result["autoRemoteError"] = repaired.get("error")
        else:
            result["autoRemoteError"] = issue
        return 200, result
    remote = acc.get("rclone_remote") or ("teldrive-" + acc["id"])
    config = configparser.ConfigParser(interpolation=None)
    try:
        with open(RCLONE_CONF, encoding="utf-8") as handle:
            config.read_file(handle)
    except FileNotFoundError:
        pass
    except (OSError, configparser.Error, UnicodeError):
        result["autoRemoteError"] = "Could not read the rclone configuration."
        return 200, result
    if config.has_section(remote):
        issue = connection_identity_issue(acc)
        if issue:
            result["autoRemoteError"] = issue
        elif acc is STATE.get("connectingAccount"):
            finish_code, saved = finish_storage_connection(acc)
            if finish_code == 200:
                result["autoRemote"] = remote
                result["accountConnected"] = True
            else:
                result["autoRemoteError"] = saved.get("error")
        else:
            result["preservedRemote"] = remote
        return 200, result
    username = payload.get("username")
    if username:
        save_username(account_id, username)
    code, provisioned = handle_create_remote({"accountId": account_id})
    if code == 200 and provisioned.get("ok") and provisioned.get("verified"):
        if acc is STATE.get("connectingAccount"):
            finish_code, saved = finish_storage_connection(acc)
            if finish_code == 200:
                result["accountConnected"] = True
            else:
                result["autoRemoteError"] = saved.get("error")
                return 200, result
        result["autoRemote"] = provisioned.get("remote")
    else:
        result["autoRemoteError"] = provisioned.get("error") or "Could not verify the new rclone connection."
    return 200, result


def save_username(acc_id, username):
    with LAYOUT_REQUEST_LOCK:
        proposal = layout_proposal()
        if confirmed_switch_pending() or os.path.exists(proposal + ".applying"):
            return
        path = proposal if os.path.isfile(proposal) else ACCOUNTS_FILE
        data = load_accounts(path)
        for account in data.get("accounts", []):
            if account.get("id") == acc_id and account.get("telegram_username") != username:
                account["telegram_username"] = username
                save_accounts(data, path)
                break


def handle_me():
    if not STATE.get("access_token"):
        return 200, {"ok": False, "error": "Not logged in."}
    status, payload = http_json("GET", "/v1/me", token=STATE["access_token"])
    if status != 200:
        return 200, {"ok": False, "error": err_message(payload, status)}
    STATE["user"] = {
        "userId": payload.get("userId"),
        "username": payload.get("username"),
        "displayName": payload.get("displayName"),
        "role": payload.get("role"),
        "accountId": STATE.get("pendingAccountId"),
    }
    return 200, {"ok": True, "user": STATE["user"]}


def handle_test_remote(body):
    if not STATE.get("access_token") or not STATE.get("user"):
        return 400, {"ok": False, "error": "Log in first."}
    acc = find_account(body.get("accountId") or "")
    if not acc:
        return 400, {"ok": False, "error": "Unknown account."}
    logged_in_id = (STATE.get("user") or {}).get("accountId")
    if logged_in_id and logged_in_id != acc["id"]:
        return 400, {"ok": False, "error": "You are logged in as %s. Log in to account %s first." % (
            (STATE.get("user") or {}).get("username", logged_in_id), acc["id"])}
    if STATE.get("test_key"):
        clean_state_key()

    # Clean up any old test keys with the same name.
    _delete_keys_by_name("wizard-test-" + acc["id"])

    status, payload = http_json(
        "POST", "/v1/api-keys",
        body={"name": "wizard-test-" + acc["id"]},
        token=STATE["access_token"],
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    if status != 201 or not payload.get("secret"):
        return 400, {"ok": False, "error": "Could not make the test API key: " + err_message(payload, status)}
    STATE["test_key"] = {"id": payload.get("id"), "name": payload.get("name")}

    remote = (acc.get("rclone_remote") or ("teldrive-" + acc["id"])) + "-test"
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    conf = (
        "[%s]\n"
        "type = teldrive\n"
        "api_host = %s\n"
        "api_key = %s\n"
    ) % (remote, TELDRIVE, payload["secret"])
    fd = os.open(TMP_CONF, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(conf)

    try:
        p = subprocess.run(
            [rclone_bin(), "--config", TMP_CONF, "ls", remote + ":"],
            capture_output=True, text=True, timeout=90,
        )
    except Exception as e:
        return 400, {"ok": False, "error": "rclone did not run: " + str(e)}
    out = (p.stdout or "").strip()
    err = (p.stderr or "").strip()
    listing = [ln for ln in out.splitlines() if ln.strip()][:50]
    STATE["test_remote"] = {
        "remote": remote,
        "accountId": acc["id"],
        "ok": p.returncode == 0,
        "lines": listing,
    }
    if p.returncode != 0:
        return 200, {"ok": False, "error": "rclone test failed: " + (err[-400:] or "exit %d" % p.returncode),
                     "testRemote": STATE["test_remote"], "testKey": STATE["test_key"]}
    return 200, {"ok": True, "testRemote": STATE["test_remote"], "testKey": STATE["test_key"]}


def clean_state_key():
    notes = []
    key = STATE.get("test_key")
    if key and STATE.get("access_token"):
        try:
            status, payload = http_json(
                "DELETE", "/v1/api-keys/" + key["id"], token=STATE["access_token"]
            )
            notes.append("test key deleted" if status in (200, 204) else "key delete failed: " + err_message(payload, status))
        except Exception as e:
            notes.append("key delete error: " + str(e))
    STATE["test_key"] = None
    STATE["test_remote"] = None
    try:
        if os.path.exists(TMP_CONF):
            os.remove(TMP_CONF)
            notes.append("temp rclone config removed")
    except Exception as e:
        notes.append("temp config remove error: " + str(e))
    return notes


def handle_cleanup():
    notes = clean_state_key()
    return 200, {"ok": True, "notes": notes}


# Encryption helpers using stdlib only (PBKDF2 + XOR)
def _xor_bytes(data, key):
    out = bytearray()
    for i, b in enumerate(data):
        out.append(b ^ key[i % len(key)])
    return bytes(out)


def _encrypt_blob(plain, password):
    salt = os.urandom(16)
    key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100000, dklen=32)
    data = plain.encode("utf-8")
    cipher = _xor_bytes(data, key)
    return base64.b64encode(salt).decode("ascii"), base64.b64encode(cipher).decode("ascii")


def _decrypt_blob(salt_b64, cipher_b64, password):
    salt = base64.b64decode(salt_b64)
    cipher = base64.b64decode(cipher_b64)
    key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 100000, dklen=32)
    return _xor_bytes(cipher, key).decode("utf-8")


def _supabase_request(method, url, api_key, data=None):
    headers = {
        "apikey": api_key,
        "Content-Type": "application/json",
    }
    if api_key.count(".") == 2 and api_key.startswith("eyJ"):
        headers["Authorization"] = "Bearer " + api_key
    body = json.dumps(data).encode("utf-8") if data is not None else None
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            try:
                return resp.status, json.loads(raw) if raw else None
            except Exception:
                return resp.status, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw) if raw else None
        except Exception:
            return e.code, raw
    except Exception as e:
        return 0, {"error": str(e)}


def normalize_supabase_url(url):
    """Accept the project URL in the forms users paste. Turn the dashboard
    browser link into https://<ref>.supabase.co and drop /rest/v1."""
    url = (url or "").strip().rstrip("/")
    if not url:
        return ""
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    m = re.match(r"^https?://(?:www\.)?supabase\.com/dashboard/project/([a-z0-9]+)", url, re.I)
    if m:
        url = "https://%s.supabase.co" % m.group(1)
    m = re.match(r"^(https?://[^/]+)(?:/.*)?$", url, re.I)
    host = m.group(1) if m else url
    if re.match(r"^https?://[a-z0-9]+(\.[a-z0-9]+)+\.supabase\.co$", host, re.I):
        url = host
    return url


def handle_supabase_backup(body):
    url = normalize_supabase_url(body.get("supabaseUrl"))
    key = (body.get("supabaseKey") or "").strip()
    password = body.get("password") or ""
    if not url or not key or not password:
        return 400, {"ok": False, "error": "Supabase URL, API key, and password are required."}
    if not re.match(r"^https?://[a-z0-9.-]+\.supabase\.co$", url, re.I):
        return 400, {"ok": False, "error": "Use your Supabase project URL, like https://xxxx.supabase.co. Find it on the project page under Connect or Settings, API. Do not paste the browser dashboard link."}
    if len(password) < 6:
        return 400, {"ok": False, "error": "Password must be at least 6 characters."}
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            config_text = f.read()
    except Exception as e:
        return 400, {"ok": False, "error": "Cannot read Teldrive config: %s" % e}
    salt_b64, cipher_b64 = _encrypt_blob(config_text, password)
    endpoint = url + "/rest/v1/teldrive_keys"
    payload = {
        "encrypted_data": cipher_b64,
        "salt": salt_b64,
    }
    code, resp = _supabase_request("POST", endpoint, key, payload)
    if code in (200, 201):
        return 200, {"ok": True, "message": "Keys backed up to Supabase."}
    hint = ""
    if code in (404, 405):
        hint = " Check that you ran the SQL for the teldrive_keys table and that the URL is https://xxxx.supabase.co."
    return 400, {"ok": False, "error": "Supabase error %s: %s.%s" % (code, resp, hint)}


def handle_supabase_restore(body):
    url = normalize_supabase_url(body.get("supabaseUrl"))
    key = (body.get("supabaseKey") or "").strip()
    password = body.get("password") or ""
    if not url or not key or not password:
        return 400, {"ok": False, "error": "Supabase URL, API key, and password are required."}
    if not re.match(r"^https?://[a-z0-9.-]+\.supabase\.co$", url, re.I):
        return 400, {"ok": False, "error": "Use your Supabase project URL, like https://xxxx.supabase.co. Find it on the project page under Connect or Settings, API. Do not paste the browser dashboard link."}
    endpoint = url + "/rest/v1/teldrive_keys?select=encrypted_data,salt&order=created_at.desc&limit=1"
    code, resp = _supabase_request("GET", endpoint, key)
    if code != 200 or not isinstance(resp, list) or not resp:
        return 400, {"ok": False, "error": "Supabase error %s: %s" % (code, resp)}
    row = resp[0]
    try:
        plain = _decrypt_blob(row["salt"], row["encrypted_data"], password)
    except Exception as e:
        return 400, {"ok": False, "error": "Decryption failed (wrong password?): %s" % e}
    try:
        tmp = CONFIG_FILE + ".tmp-restore"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(plain)
        os.chmod(tmp, 0o600)
        os.replace(tmp, CONFIG_FILE)
    except Exception as e:
        try:
            os.remove(tmp)
        except Exception:
            pass
        return 400, {"ok": False, "error": "Cannot write config: %s" % e}
    return 200, {"ok": True, "message": "Keys restored. Restart Teldrive to apply."}


def normalize_db_url(db_url):
    """Fix a pasted Postgres URL: reject the password placeholder and
    percent-encode reserved characters in a raw password."""
    if "YOUR-DATABASE-PASSWORD" in db_url or "[YOUR-PASSWORD]" in db_url:
        raise ValueError("Replace the password placeholder in the connection string with your database password.")
    m = re.match(r"^([a-zA-Z][a-zA-Z0-9+.-]*://)(.*)$", db_url)
    if not m:
        return db_url
    scheme, rest = m.group(1), m.group(2)
    at = rest.rfind("@")
    if at == -1:
        return db_url
    userinfo, hostpart = rest[:at], rest[at + 1:]
    if ":" not in userinfo:
        return db_url
    user, pw = userinfo.split(":", 1)
    reserved = "@?#/& %\"'<>\\[]{}|^`"
    if any(c in pw for c in reserved):
        pw = urllib.parse.quote(pw, safe="%")
    return scheme + user + ":" + pw + "@" + hostpart


def handle_encryption_get():
    return 200, {"ok": True, "enabled": tg.read_upload_encryption(CONFIG_FILE),
                 "hasKey": tg.config_has_encryption_key(CONFIG_FILE)}


def handle_encryption_save(body):
    enabled = bool(body.get("enabled"))
    if enabled and not tg.config_has_encryption_key(CONFIG_FILE):
        return 400, {"ok": False, "error": "No encryption key in the Teldrive config. Restore your config keys first."}
    err = tg.set_upload_encryption(enabled, CONFIG_FILE)
    if err:
        return 400, {"ok": False, "error": err}
    restarted, msg = restart_teldrive()
    text = "Saved. New uploads will be %s." % ("encrypted" if enabled else "stored without encryption")
    if restarted:
        text += " Teldrive restarted."
    else:
        text += " Teldrive did not restart: %s" % (msg or "start it again to apply")
    return 200, {"ok": True, "enabled": enabled, "restarted": restarted, "message": text}


def handle_first_run_setup(body):
    app_id = body.get("appId")
    app_hash = (body.get("appHash") or "").strip()
    db_url = (body.get("dbUrl") or "").strip()
    db_mode = body.get("dbMode", "external")
    if db_mode not in ("local", "external"):
        return 400, {"ok": False, "error": "Choose a PostgreSQL database."}
    if not app_id or not app_hash or (db_mode == "external" and not db_url):
        return 400, {"ok": False, "error": "Enter the Telegram app ID and hash and the external database URL if selected."}
    try:
        db_url = normalize_db_url(db_url)
    except ValueError as e:
        return 400, {"ok": False, "error": str(e)}
    if db_mode == "external" and "default_query_exec_mode" not in db_url:
        sep = "&" if "?" in db_url else "?"
        db_url = db_url + sep + "sslmode=require&default_query_exec_mode=simple_protocol"
    try:
        app_id = int(app_id)
    except Exception:
        return 400, {"ok": False, "error": "App ID must be a number."}
    if os.path.exists(CONFIG_FILE):
        return 400, {"ok": False, "error": "Teldrive is already configured. Use Backups for recovery."}
    if db_mode == "local":
        engine = backup_engine_path()
        if not engine:
            return 400, {"ok": False, "error": "The local database setup helper is missing."}
        try:
            ready = subprocess.run(
                [sys.executable, engine, "prepare-local"], capture_output=True, text=True,
                timeout=120, env=dict(os.environ, TD_HOME=TD_HOME, TD_STATE=TD_STATE),
            )
            if ready.returncode:
                message = ready.stderr.strip().splitlines()
                return 400, {"ok": False, "error": message[-1] if message else "Local database setup failed."}
            with open(os.path.join(TD_STATE, "pg_pass.txt"), encoding="utf-8") as handle:
                password = urllib.parse.quote(handle.read().strip(), safe="")
        except (OSError, subprocess.SubprocessError):
            return 400, {"ok": False, "error": "Could not prepare local PostgreSQL. Check Homedroid and try again."}
        db_url = "postgresql://teldrive:%s@127.0.0.1:5432/teldrive?sslmode=disable&default_query_exec_mode=simple_protocol" % password
    os.makedirs(os.path.dirname(CONFIG_FILE), mode=0o700, exist_ok=True)
    signing_key = secrets.token_hex(32)
    data_key = base64.b64encode(os.urandom(32)).decode("ascii")
    enc_key = base64.b64encode(os.urandom(32)).decode("ascii")
    enc_req = body.get("encryptionRequired")
    if enc_req is None:
        enc_req = True
    enc_req = bool(enc_req)
    config_text = """[http]
address = "0.0.0.0:8090"

[database]
schema = "teldrive"
url = "%s"
auto-migrate-legacy = true
prepare-stmt = false

[telegram]
backend = "remote"
app-id = %d
app-hash = "%s"
upload-threads = 2
rate-limit = true

[security]
signing-key = "%s"
data-key = "%s"
issuer = "teldrive-v2"
allowed-users = []

[encryption]
active-key-version = 1
keys = { 1 = "%s" }

[uploads]
encryption-required = %s
""" % (db_url, app_id, app_hash, signing_key, data_key, enc_key,
       "true" if enc_req else "false")
    bot_token = (body.get("botToken") or "").strip()
    chat_id = (body.get("chatId") or "").strip()
    tmp = CONFIG_FILE + ".tmp-first"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(config_text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, CONFIG_FILE)
        if bot_token and chat_id:
            try:
                os.makedirs(TD_STATE, mode=0o700, exist_ok=True)
                conf = os.path.join(TD_STATE, "telegram.conf")
                with open(conf, "w", encoding="utf-8") as f:
                    f.write("bot_token=%s\nchat_id=%s\n" % (bot_token, chat_id))
                os.chmod(conf, 0o600)
            except Exception:
                pass
    except Exception as e:
        try:
            os.remove(tmp)
        except Exception:
            pass
        return 400, {"ok": False, "error": "Cannot write config: %s" % e}
    tb = teldrive_bin()
    if tb:
        started = start_teldrive()
        if not started:
            return 200, {"ok": True, "message": "Config created. Could not start Teldrive. Start it manually."}
        for _ in range(30):
            time.sleep(1)
            if teldrive_up():
                return 200, {"ok": True, "message": "Config created and Teldrive started."}
        return 200, {"ok": True, "message": "Config created. Teldrive is starting. Wait a moment, then refresh."}
    else:
        return 200, {"ok": True, "message": "Config created. Teldrive binary not found. Install Teldrive, then start it manually."}


def handle_logout():
    STATE["access_token"] = None
    STATE["user"] = None
    STATE["flow"] = None
    return 200, {"ok": True}


# ---------- Diagnostics / pre-apply / binaries ----------

def binary_status():
    def check(path):
        return {"path": path, "exists": os.path.isfile(path),
                "executable": os.path.isfile(path) and os.access(path, os.X_OK)}
    return {
        "rclone": check(os.path.join(TD_HOME, "bin", "rclone")),
        "teldrive": check(os.path.join(TD_HOME, "bin", "teldrive")),
        "proot": check(os.path.join(TD_HOME, "bin", "proot")),
        "fusermount3": check(os.path.join(TD_HOME, "bin", "fusermount3")),
        "python": check(os.path.join(TD_HOME, "usr", "bin", "python3")),
        "rcloneResolved": rclone_bin(),
        "teldriveResolved": teldrive_bin(),
    }


def handle_immich_media():
    """Re-detect the Immich media root and return it."""
    global IMMICH_STORAGE
    script = os.path.join(TD_MODDIR, "immich-media-detect.py")
    if os.path.isfile(script):
        try:
            subprocess.run([sys.executable, script], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=120)
        except Exception:
            pass
    root = _read_state_media_root() or IMMICH_STORAGE
    IMMICH_STORAGE = root
    valid = os.path.isdir(root) and os.path.isfile(os.path.join(root, "upload", ".immich"))
    return 200, {
        "mediaRoot": root,
        "valid": valid,
        "mountPoint": os.path.join(root, "teldrive-a") if root else None,
        "uploadDir": os.path.join(root, "upload") if root else None,
    }


def handle_telegram_get():
    """Return the saved Telegram bot config (token masked)."""
    conf = os.path.join(TD_STATE, "telegram.conf")
    token = None
    chat_id = None
    try:
        for line in open(conf, "r", encoding="utf-8"):
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                if k.strip() == "bot_token":
                    token = v.strip()
                elif k.strip() == "chat_id":
                    chat_id = v.strip()
    except Exception:
        pass
    masked = (token[:6] + "..." + token[-4:]) if token and len(token) > 10 else ("set" if token else None)
    return 200, {"ok": True, "botTokenSet": bool(token), "botTokenMasked": masked,
                 "chatId": chat_id}


def handle_telegram_save(body):
    """Save Telegram bot token and chat ID to telegram.conf."""
    token = (body.get("botToken") or "").strip()
    chat_id = (body.get("chatId") or "").strip()
    if not token or not chat_id:
        return 400, {"ok": False, "error": "Bot token and chat ID are required."}
    os.makedirs(TD_STATE, mode=0o700, exist_ok=True)
    conf = os.path.join(TD_STATE, "telegram.conf")
    try:
        with open(conf, "w", encoding="utf-8") as f:
            f.write("bot_token=%s\nchat_id=%s\n" % (token, chat_id))
        os.chmod(conf, 0o600)
    except Exception as e:
        return 400, {"ok": False, "error": "Cannot write config: %s" % e}
    return 200, {"ok": True, "message": "Telegram config saved. Restart the bot or reboot."}

# ---------- backups (backup-engine.py) ----------

BACKUP_ENGINE_CANDIDATES = [
    os.path.join(HERE, "backup-engine.py"),
    os.path.join(TD_MODDIR, "backup-engine.py"),
    "/data/adb/modules/teldrive-immich/backup-engine.py",
]
BACKUP_CONF = os.path.join(TD_STATE, "backup-config.json")
BACKUP_STATUS = os.path.join(TD_STATE, "backup-status.json")
BACKUP_BOOT_DIR = os.path.join(TD_HOME, "backups", "bootstrap")
BACKUP_LOG_OUT = os.path.join(TD_STATE, "backup-output.log")
BACKUP_JOB = {"proc": None, "kind": None}

ML_LOCK = threading.Lock()
ML_JOB = None


def handle_ml(body=None):
    global ML_JOB
    script = os.path.join(HERE, "immich-ml.py")
    if not os.path.isfile(script):
        return 503, {"ok": False, "error": "The optional machine-learning installer is missing."}
    with ML_LOCK:
        running = ML_JOB is not None and ML_JOB.poll() is None
        if body is not None:
            action = body.get("action")
            if running:
                return 409, {"ok": False, "error": "Machine learning setup is already running."}
            ml = runpy.run_path(script)
            if action == "enable":
                if ml["server_version"]() != ml["VERSION"]:
                    return 400, {"ok": False, "error": "Start Immich 3.2.4 to install its matching ML image."}
                os.makedirs(TD_STATE, mode=0o700, exist_ok=True)
                with open(os.path.join(TD_STATE, "immich-ml-install.log"), "wb") as log:
                    ML_JOB = subprocess.Popen([sys.executable, script, "enable"], stdout=log, stderr=log,
                                              stdin=subprocess.DEVNULL, start_new_session=True)
                return 202, {"ok": True, "installing": True}
            if action == "disable":
                ml["ENABLED"].unlink(missing_ok=True)
                ML_JOB = None
                return 200, {"ok": True}
            return 400, {"ok": False, "error": "Choose whether to enable or disable machine learning."}
        payload = runpy.run_path(script)["status"]()
        payload["installing"] = running
        if ML_JOB is not None and not running and ML_JOB.returncode:
            payload["setupError"] = "Setup failed. See immich-ml-install.log on the phone."
        return 200, payload


def backup_engine_path():
    for c in BACKUP_ENGINE_CANDIDATES:
        if os.path.isfile(c):
            return c
    return None


def backup_cfg():
    cfg = {"nightly": False, "hour": 3, "keep": 0, "destinations": ["bot"], "immich": True}
    try:
        with open(BACKUP_CONF, "r", encoding="utf-8") as f:
            cfg.update(json.load(f) or {})
    except Exception:
        pass
    if not isinstance(cfg.get("destinations"), list):
        cfg["destinations"] = ["bot"]
    return cfg


def backup_status():
    st = {"running": False, "ok": None, "message": "", "last_run": 0,
          "last_date": "", "bootstrap": ""}
    try:
        with open(BACKUP_STATUS, "r", encoding="utf-8") as f:
            st.update(json.load(f) or {})
    except Exception:
        pass
    return st


def backup_destinations():
    dests = [{"id": "bot", "label": "Telegram bot"}]
    try:
        for a in load_accounts().get("accounts", []):
            if a.get("rclone_remote"):
                dests.append({"id": a["rclone_remote"],
                              "role": a.get("role"),
                              "label": "%s (%s)" % (a.get("label") or a.get("id") or a["rclone_remote"],
                                                   a.get("role") or "account")})
    except Exception:
        pass
    return dests


def backup_bootstraps():
    try:
        return sorted([n for n in os.listdir(BACKUP_BOOT_DIR) if n.startswith("teldrive-bootstrap-")])
    except Exception:
        return []


def handle_drive_trash(body, action):
    remote = body.get("remote")
    configured = {d["id"] for d in backup_destinations()} - {"bot"}
    if not isinstance(remote, str) or remote not in configured:
        return 400, {"ok": False, "error": "Choose a configured drive."}
    if action == "status":
        ids = body.get("ids")
        if not isinstance(ids, list) or not 1 <= len(ids) <= 200 or any(
                not isinstance(item, str) or not tg.TRASH_ID.fullmatch(item) for item in ids):
            return 400, {"ok": False, "error": "Invalid cleanup record IDs."}
        engine_path = backup_engine_path()
        if not engine_path:
            return 503, {"ok": False, "error": "Cleanup status is unavailable."}
        engine = runpy.run_path(engine_path)
        states = engine["drive_trash_status"](remote, ids)
        if states is None:
            return 503, {"ok": False, "error": "Could not verify the indexed cleanup yet."}
        return 200, {"ok": True, "states": states}
    try:
        engine_path = backup_engine_path()
        entries = runpy.run_path(engine_path)["drive_trash_entries"](remote) if engine_path else None
        if entries is None:
            entries = tg.drive_trash(remote, rclone_bin(), RCLONE_CONF)
    except RuntimeError as exc:
        return 502, {"ok": False, "error": str(exc)}
    if action == "list":
        return 200, {"ok": True, "entries": entries}
    item = body.get("id")
    if body.get("confirmed") is not True:
        return 409, {"ok": False, "error": "Confirm permanent deletion first."}
    if not isinstance(item, str) or not tg.TRASH_ID.fullmatch(item):
        return 400, {"ok": False, "error": "Invalid Trash item."}
    if item not in {entry["id"] for entry in entries}:
        code, result = handle_drive_trash({"remote": remote, "ids": [item]}, "status")
        status = result.get("states", {}).get(item)
        if code == 200 and status in {"deletion_pending", "removed_from_index"}:
            return 200, {"ok": True, "queued": item}
        return 409, {"ok": False, "checkId": item, "error": "This item is no longer visible in Trash. Refresh to check its status."}
    try:
        subprocess.run(
            [rclone_bin(), "--config", RCLONE_CONF, "--retries", "1", "backend", "purge", remote + ":", item],
            capture_output=True, check=True, timeout=30,
        )
    except subprocess.TimeoutExpired:
        return 504, {"ok": False, "checkId": item, "error": "Deletion did not respond. Check its cleanup status before retrying."}
    except (OSError, subprocess.SubprocessError):
        return 502, {"ok": False, "error": "Teldrive could not queue this item for permanent deletion."}
    return 202, {"ok": True, "queued": item}


def handle_backup_get():
    cfg = backup_cfg()
    cfg.pop("bootstrap_password", None)
    return 200, {
        "ok": True,
        "config": cfg,
        "has_bootstrap_password": os.path.isfile(os.path.join(TD_STATE, "bootstrap-pass.txt")),
        "status": backup_status(),
        "lastMediaCopy": last_media_copy(TD_STATE),
        "destinations": backup_destinations(),
        "bootstraps": backup_bootstraps(),
        "botConfigured": os.path.isfile(os.path.join(TD_STATE, "telegram.conf")),
        "engine": bool(backup_engine_path()),
    }


def handle_bootstrap_source(body):
    source = body.get("source")
    if source not in ("saved", "bot", "online"):
        return 400, {"ok": False, "error": "Choose where to get the recovery file."}
    max_bytes = 5 * 1024 * 1024
    engine_path = backup_engine_path()
    if not engine_path:
        return 503, {"ok": False, "error": "The backup engine is missing."}
    try:
        engine = runpy.run_path(engine_path)
        if source == "saved":
            date = str(body.get("date") or "")
            if date and not re.fullmatch(r"[0-9]{8}(?:-[0-9]{6}(?:-[1-9][0-9]*)?)?", date):
                return 400, {"ok": False, "error": "Invalid backup date."}
            stem = "teldrive-bootstrap-" + date if date else "latest"
            candidates = [os.path.join(BACKUP_BOOT_DIR, stem + ext) for ext in (".enc", ".json")]
            path = max((path for path in candidates if os.path.isfile(path)), key=os.path.getmtime, default=None)
            if not path:
                return 404, {"ok": False, "error": "No recovery file is saved on the phone for that date."}
            with open(path, "rb") as handle:
                content = handle.read(max_bytes + 1)
            if len(content) > max_bytes:
                return 400, {"ok": False, "error": "The saved recovery file is too large."}
            if not content.startswith(BOOTSTRAP_MAGIC):
                password = engine["_bootstrap_password"]()
                if not password:
                    return 400, {"ok": False, "error": "This older file has no encryption password. Use the original file upload."}
                content = engine["_encrypt_bytes"](content, password)
        elif source == "bot":
            token, chat_id = engine["load_bot_creds"]()
            token = str(body.get("botToken") or token or "").strip()
            chat_id = str(body.get("chatId") or chat_id or "").strip()
            if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token) or not re.fullmatch(r"-?[0-9]+", chat_id):
                return 400, {"ok": False, "error": "Enter the bot token and backup chat ID."}
            content = engine["pinned_bootstrap"](token, chat_id)
        elif source == "online":
            url = normalize_db_url(str(body.get("onlineUrl") or backup_cfg().get("online_db_url") or "").strip())
            if urllib.parse.urlsplit(url).scheme not in {"postgres", "postgresql"}:
                return 400, {"ok": False, "error": "Enter the online PostgreSQL backup URL."}
            rc, encoded, _ = engine["_psql_url"](url, sql="SELECT payload FROM teldrive_bootstrap WHERE id='latest'")
            if rc or not encoded.strip():
                return 400, {"ok": False, "error": "No recovery file could be loaded from online PostgreSQL."}
            content = base64.b64decode(encoded.strip(), validate=True)
        if not content.startswith(BOOTSTRAP_MAGIC) or len(content) > max_bytes:
            return 400, {"ok": False, "error": "The source did not return a supported encrypted recovery file."}
        return 200, {"ok": True, "bootstrapEnc": base64.b64encode(content).decode("ascii")}
    except (OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError):
        labels = {"bot": "Could not load the saved or pinned recovery file. Choose Sign in to Telegram to search the backup chat.",
                  "online": "Could not reach the online PostgreSQL backup.",
                  "saved": "Could not read the recovery file saved on the phone."}
        return 400, {"ok": False, "error": labels.get(source, "Could not load a recovery file.")}


def handle_recovery_telegram(body, session):
    action, value = body.get("action"), body.get("value", "")
    if action not in ("start", "code", "password", "list", "select", "cancel") or not isinstance(value, str) or len(value) > 1024:
        return 400, {"ok": False, "error": "Invalid Telegram recovery request."}
    created = False
    try:
        with TELEGRAM_RECOVERY_LOCK:
            flow = session.get("telegram_recovery")
            if action == "start":
                if flow and flow.step != "closed":
                    raise RecoveryError("Cancel the current Telegram sign-in before starting again.")
                app_id, app_hash = str(body.get("appId") or "").strip(), str(body.get("appHash") or "").strip()
                if not app_id and not app_hash:
                    try:
                        with open(TD_CONFIG, "rb") as handle:
                            config = tomllib.load(handle).get("telegram") or {}
                        app_id, app_hash = str(config.get("app-id") or ""), str(config.get("app-hash") or "")
                    except (OSError, ValueError):
                        pass
                flow = TelegramRecovery(app_id, app_hash, value.strip())
                session["telegram_recovery"] = flow
                created = True
        if not flow:
            if action == "cancel":
                return 200, {"ok": True, "step": "closed"}
            raise RecoveryError("Start a Telegram sign-in first.")
        return 200, flow.handle(action, value if action == "password" else value.strip())
    except RecoveryError as error:
        if created and flow.step == "start":
            flow.close()
        return 400, {"ok": False, "error": str(error), "step": flow.step if flow else "closed"}
    except ImportError:
        return 503, {"ok": False, "error": "The Telegram recovery client is missing from this installation."}


def handle_backup_save(body):
    cfg = backup_cfg()
    if "destinations" in body or "recovery_destinations" in body:
        allowed = {d["id"] for d in backup_destinations()}
        previous_bundles = cfg["destinations"]
        for field, label, previous in (
            ("destinations", "backup bundle", previous_bundles),
            ("recovery_destinations", "recovery file", cfg.get("recovery_destinations", previous_bundles)),
        ):
            selected = body.get(field, previous)
            if not isinstance(selected, list) or not selected:
                return 400, {"ok": False, "error": f"Choose at least one {label} destination."}
            if any(not isinstance(value, str) or value not in allowed for value in selected):
                return 400, {"ok": False, "error": f"Choose a configured {label} destination."}
            cfg[field] = list(dict.fromkeys(selected))
        if not str(body.get("bootstrap_password") or "").strip() and not os.path.isfile(
                os.path.join(TD_STATE, "bootstrap-pass.txt")):
            return 400, {"ok": False, "error": "Set a recovery file password before saving destinations."}
    if "nightly" in body:
        cfg["nightly"] = bool(body.get("nightly"))
    if "immich" in body:
        cfg["immich"] = bool(body.get("immich"))
    if "copy_generated" in body:
        cfg["copy_generated"] = body.get("copy_generated") is True
    if "online_db_url" in body:
        cfg["online_db_url"] = str(body.get("online_db_url") or "").strip()
    if "bootstrap_password" in body:
        pw = str(body.get("bootstrap_password") or "").strip()
        if pw:
            try:
                os.makedirs(TD_STATE, mode=0o700, exist_ok=True)
                p = os.path.join(TD_STATE, "bootstrap-pass.txt")
                with open(p, "w", encoding="utf-8") as f:
                    f.write(pw)
                os.chmod(p, 0o600)
            except Exception as e:
                return 400, {"ok": False, "error": "Cannot save bootstrap password: %s" % e}
    if "hour" in body:
        try:
            h = int(body.get("hour"))
            if h < 0 or h > 23:
                raise ValueError
            cfg["hour"] = h
        except Exception:
            return 400, {"ok": False, "error": "Hour must be 0 to 23."}
    if "keep" in body:
        try:
            k = int(body.get("keep"))
            if k < 0 or k > 60:
                raise ValueError
            cfg["keep"] = k
        except Exception:
            return 400, {"ok": False, "error": "Keep local copies must be 0 to 60."}
    os.makedirs(TD_STATE, mode=0o700, exist_ok=True)
    tmp = BACKUP_CONF + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, BACKUP_CONF)
    return 200, {"ok": True, "config": cfg}


def _spawn_backup(args, kind, bootstrap_password=None):
    eng = backup_engine_path()
    if not eng:
        return 400, {"ok": False, "error": "backup-engine.py is not installed."}
    proc = BACKUP_JOB.get("proc")
    if proc is not None and proc.poll() is None:
        return 200, {"ok": True, "running": True, "message": "A backup job is already running."}
    env = dict(os.environ)
    env["TD_HOME"] = TD_HOME
    env["TD_STATE"] = TD_STATE
    env["TD_CONFIG"] = CONFIG_FILE
    env["TD_ACCOUNTS"] = ACCOUNTS_FILE
    env["TD_RCONF"] = RCLONE_CONF
    env["IMMICH_STORAGE"] = IMMICH_STORAGE
    if bootstrap_password:
        env["BOOTSTRAP_PASSWORD"] = bootstrap_password
    login_socket = os.path.join(TD_STATE, "restore-login-" + secrets.token_hex(8))
    if kind == "restore":
        env["TD_RESTORE_LOGIN_SOCKET"] = login_socket
    os.makedirs(TD_STATE, mode=0o700, exist_ok=True)
    try:
        logf = open(BACKUP_LOG_OUT, "w", encoding="utf-8")
    except Exception as e:
        return 400, {"ok": False, "error": "Cannot open log: %s" % e}
    try:
        p = subprocess.Popen([sys.executable, eng] + args, stdout=logf,
                             stderr=subprocess.STDOUT, env=env)
    except Exception as e:
        logf.close()
        return 400, {"ok": False, "error": "backup engine did not start: %s" % e}
    logf.close()
    BACKUP_JOB["proc"] = p
    BACKUP_JOB["kind"] = kind
    BACKUP_JOB["login_socket"] = login_socket if kind == "restore" else None
    return 200, {"ok": True, "started": True, "kind": kind}


def handle_backup_run():
    engine_path = backup_engine_path()
    if engine_path:
        engine = runpy.run_path(engine_path)
        cfg = engine["load_cfg"]()
        bundles = cfg["destinations"]
        missing = engine["drives_needing_sign_in"](bundles + (cfg.get("recovery_destinations") or []))
        if missing:
            return 409, {"ok": False, "error": "Telegram sign-in required for "
                         + ", ".join(missing) + ". Sign in without creating an rclone connection."}
    return _spawn_backup(["run"], "run")


def handle_mover_settings(body=None):
    engine_path = backup_engine_path()
    if not engine_path:
        return 503, {"ok": False, "error": "Mover settings are unavailable."}
    engine = runpy.run_path(engine_path)
    if body is None:
        return 200, {"ok": True, **engine["mover_settings"]()}
    try:
        return 200, {"ok": True, **engine["save_mover_settings"](body)}
    except ValueError as exc:
        return 400, {"ok": False, "error": str(exc)}
    except OSError:
        return 500, {"ok": False, "error": "Could not save mover and media copy settings."}


def handle_replication_bot_setup(repair=False):
    from telegram_replication import ReplicationError, provision_bot_channel, verify_bot_channel

    token, _ = tg.load_creds()
    if not token:
        return 409, {"ok": False, "error": "Configure the Homedroid bot first."}
    try:
        reply = tg._request("getMe", token, timeout=8)
        bot = reply.get("result") or {}
        username = bot.get("username") or ""
        if (not reply.get("ok") or bot.get("is_bot") is not True
                or type(bot.get("id")) is not int or not USERNAME_RE.fullmatch(username)):
            raise ValueError("Invalid bot identity")
    except (OSError, ValueError, AttributeError):
        return 503, {"ok": False, "error": "Could not verify the configured Homedroid bot."}
    link = "https://t.me/" + username + "?startchannel&admin="
    reports = []
    remotes = configparser.ConfigParser(interpolation=None)
    try:
        remotes.read(RCLONE_CONF, encoding="utf-8")
    except (OSError, configparser.Error):
        return 503, {"ok": False, "error": "Could not read the connected storage accounts."}
    for account in load_accounts().get("accounts", []):
        account_name = account.get("telegram_username") or account.get("label") or account["id"]
        report = {"account": account_name, "channels": []}
        reports.append(report)
        health, issue = storage_key_health(account)
        if health != "ready":
            report["error"] = issue
            continue
        key = remotes.get(account.get("rclone_remote", ""), "api_key", fallback="")
        cursor = ""
        seen_cursors = set()
        while cursor not in seen_cursors:
            seen_cursors.add(cursor)
            path = "/v1/channels?limit=100"
            if cursor:
                path += "&cursor=" + urllib.parse.quote(cursor, safe="")
            status, page = http_json("GET", path, headers={"X-API-Key": key}, timeout=8)
            if status != 200 or not isinstance(page, dict) or not isinstance(page.get("items"), list):
                report["error"] = "Could not list registered channels."
                break
            backup = account.get("role") == "backup"
            for channel in page["items"]:
                channel_report = {"name": channel.get("name") or str(channel.get("id")),
                                  "role": "Backup" if backup else "Upload", "ready": False}
                report["channels"].append(channel_report)
                try:
                    verify_bot_channel(token, bot["id"], channel.get("id"), backup=backup)
                    channel_report["ready"] = True
                except ReplicationError as error:
                    channel_report["error"] = str(error)
                    if repair and type(channel.get("id")) is int:
                        try:
                            provision_bot_channel(TD_STATE, TELDRIVE, key, channel["id"], bot, backup=backup)
                            verify_bot_channel(token, bot["id"], channel["id"], backup=backup)
                            channel_report.update(ready=True, error=None)
                        except ReplicationError as grant_error:
                            channel_report["error"] = str(grant_error)
            cursor = page.get("nextCursor")
            if not isinstance(cursor, str) or not cursor:
                break
    return 200, {"ok": True, "sourceLink": link + "manage_chat",
                 "replicaLink": link + "post_messages", "accounts": reports}


BOOTSTRAP_MAGIC = b"TDB1"

def _xor_stream_backup(data, key, nonce):
    out = bytearray()
    off = 0
    total = len(data)
    ch_size = 4 * 1024 * 1024
    while off < total:
        chunk = data[off:off + ch_size]
        n = len(chunk)
        ks = bytearray()
        ctr = off // 32
        while len(ks) < n:
            ks += hashlib.sha256(key + nonce + ctr.to_bytes(8, "big")).digest()
            ctr += 1
        ks = bytes(ks[:n])
        x = int.from_bytes(chunk, "big") ^ int.from_bytes(ks, "big")
        out += x.to_bytes(n, "big")
        off += n
    return bytes(out)

def _derive_bootstrap_key(password):
    return hashlib.sha256((password or "").encode("utf-8")).digest()

def decrypt_bootstrap_bytes(blob, password):
    if len(blob) < 52 or blob[:4] != BOOTSTRAP_MAGIC:
        raise ValueError("not an encrypted bootstrap")
    key = _derive_bootstrap_key(password)
    nonce = blob[4:20]
    tag = blob[20:52]
    cipher = blob[52:]
    want = hmac.new(key, BOOTSTRAP_MAGIC + nonce + cipher, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, want):
        raise ValueError("wrong password or corrupt bootstrap")
    return _xor_stream_backup(cipher, key, nonce)

def read_restore_bootstrap(body):
    unsupported = {"ok": False, "error": "Unsupported file. Choose an encrypted Teldrive recovery file (.enc)."}
    encoded = body.get("bootstrapEnc")
    if not isinstance(encoded, str):
        return 400, unsupported
    try:
        raw = base64.b64decode(encoded, validate=True)
    except ValueError:
        return 400, unsupported
    if len(raw) < 52 or not raw.startswith(BOOTSTRAP_MAGIC):
        return 400, unsupported
    password = str(body.get("password") or "").strip()
    if not password:
        return 400, {"ok": False, "error": "Enter the backup password."}
    try:
        boot = json.loads(decrypt_bootstrap_bytes(raw, password).decode("utf-8"))
    except json.JSONDecodeError:
        return 400, unsupported
    except ValueError:
        return 400, {"ok": False, "error": "Wrong backup password or damaged recovery file."}
    if not isinstance(boot, dict) or boot.get("format") != "teldrive-backup-bootstrap/1":
        return 400, unsupported
    return 200, boot


def handle_backup_inspect(body):
    status, boot = read_restore_bootstrap(body)
    if status != 200:
        return status, boot
    sources = []
    if boot.get("parts"):
        sources.append({"id": "bot", "label": "Telegram bot", "available": True})
    configured = {d["id"]: d["label"] for d in backup_destinations()}
    indexes = boot.get("drive_indexes") or {}
    for drive in boot.get("destinations") or []:
        if isinstance(drive, str) and drive != "bot":
            sources.append({"id": drive, "label": configured.get(drive, drive),
                            "available": drive in indexes or (drive in configured and config_exists())})
    copies = boot.get("media_copies")
    generated = isinstance(copies, dict) and any(
        isinstance(folders, dict) and (folders.keys() & {"thumbs", "encoded-video"}) for folders in copies.values()
    )
    return 200, {"ok": True, "backupId": boot.get("date"), "sources": sources, "hasGenerated": bool(generated),
                 "hasImmich": "immich.sql.gz.enc" in (boot.get("files") or {})}


def handle_backup_restore(body):
    options = ["--with-immich"] if body.get("withImmich") else []
    if body.get("withImmich") and body.get("withGenerated"):
        options.append("--with-generated")
    if body.get("fromDrive"):
        remote = str(body.get("fromDrive") or "").strip()
        if remote not in {d["id"] for d in backup_destinations()} or remote == "bot":
            return 400, {"ok": False, "error": "Unknown drive."}
        return _spawn_backup(["restore", "--from-drive", remote] + options, "restore")
    if body.get("fromOnline"):
        return _spawn_backup(["restore", "--from-online"] + options, "restore")
    status, boot = read_restore_bootstrap(body)
    if status != 200:
        return status, boot
    source = body.get("source", "bot")
    if source != "bot":
        allowed = {d["id"] for d in backup_destinations()}
        indexes = boot.get("drive_indexes") or {}
        if (not isinstance(source, str) or source not in (boot.get("destinations") or [])
                or (source not in indexes and (not config_exists() or source not in allowed))):
            return 400, {"ok": False, "error": "Connect the saved backup drive before restoring from it."}
        options += ["--bundle-drive", source]
    elif not boot.get("parts"):
        return 400, {"ok": False, "error": "This bootstrap file has no backup parts."}
    os.makedirs(TD_STATE, mode=0o700, exist_ok=True)
    encrypted = body.get("bootstrapEnc") if isinstance(body.get("bootstrapEnc"), str) else None
    fd, path = tempfile.mkstemp(prefix="uploaded-bootstrap-", suffix=".enc" if encrypted else ".json", dir=TD_STATE)
    with os.fdopen(fd, "wb") as f:
        f.write(base64.b64decode(encrypted) if encrypted else json.dumps(boot).encode("utf-8"))
    code, result = _spawn_backup(["restore", "--from", path, "--uploaded"] + options, "restore",
                                 bootstrap_password=str(body.get("password") or "").strip() if encrypted else None)
    if not result.get("started"):
        os.unlink(path)
    return code, result


def handle_backup_job_status():
    st = backup_status()
    proc = BACKUP_JOB.get("proc")
    running = proc is not None and proc.poll() is None
    if proc is None and st.get("running"):
        running = True
    out = ""
    try:
        with open(BACKUP_LOG_OUT, "r", encoding="utf-8", errors="replace") as f:
            out = f.read()
    except Exception:
        out = ""
    if len(out) > 8000:
        out = out[-8000:]
    return 200, {"running": running, "kind": BACKUP_JOB.get("kind"), "status": st, "output": out}


def handle_backup_reauth(body):
    endpoint = BACKUP_JOB.get("login_socket")
    process = BACKUP_JOB.get("proc")
    action = body.get("action")
    value = body.get("value", "")
    if action not in ("start", "code", "password", "cancel", "approve_restore", "cancel_restore") or not isinstance(value, str) or len(value) > 1024:
        return 400, {"ok": False, "error": "Invalid Telegram sign-in details."}
    review = action in ("approve_restore", "cancel_restore")
    if review and not backup_status().get("restore_preview"):
        return 409, {"ok": False, "error": "No restore review is pending."}
    if not endpoint or not process or process.poll() is not None:
        return 409, {"ok": False, "error": "No restore confirmation or drive sign-in is pending."}
    try:
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(35)
            connection.connect(endpoint)
            connection.sendall(json.dumps({"action": action, "value": value}).encode() + b"\n")
            with connection.makefile("rb") as stream:
                result = json.loads(stream.readline(8192))
    except (OSError, ValueError):
        return 409, {"ok": False, "error": "This restore step is no longer available."}
    return 200, result


def handle_unlock_cred_save(body):
    """Save unlock credential (pattern/pin/password) to TD_STATE for auto-unlock."""
    typ = (body.get("unlockType") or "").strip().lower()
    code = body.get("unlockCode")
    if typ not in ("pattern", "pin", "password"):
        return 400, {"ok": False, "error": "Lock type must be pattern, pin, or password."}
    if not isinstance(code, str) or not code.strip() or any(c in code for c in "\r\n\0"):
        return 400, {"ok": False, "error": "Credential is required."}
    if typ == "pattern" and (not re.fullmatch(r"[1-9]{4,9}", code) or len(set(code)) != len(code)):
        return 400, {"ok": False, "error": "Use 4 to 9 different pattern dots, numbered as shown."}
    if typ == "pin" and not re.fullmatch(r"[0-9]{4,}", code):
        return 400, {"ok": False, "error": "Enter a PIN with at least four digits."}
    os.makedirs(TD_STATE, mode=0o700, exist_ok=True)
    path = os.path.join(TD_STATE, "unlock_cred.txt")
    try:
        fd, staging = tempfile.mkstemp(prefix=".unlock-cred-", dir=TD_STATE)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("type:%s\ncode:%s\n" % (typ, code))
            os.replace(staging, path)
        finally:
            if os.path.exists(staging):
                os.unlink(staging)
    except OSError:
        return 500, {"ok": False, "error": "Could not save the unlock credential."}
    return 200, {"ok": True, "message": "Unlock credential saved. Send /unlock in Telegram to auto-unlock."}

def handle_unlock_cred_clear():
    """Remove stored unlock credential."""
    path = os.path.join(TD_STATE, "unlock_cred.txt")
    try:
        if os.path.isfile(path):
            os.remove(path)
    except Exception:
        pass
    return 200, {"ok": True, "message": "Unlock credential removed."}

def teldrive_read_failures(path):
    """Report recent Telegram part-read failures without changing the index."""
    report = {"confirmedMissingChunks": [], "missingChunkCandidates": [], "sessionFailures": 0, "timeouts": 0}
    try:
        with open(path, "rb") as handle:
            handle.seek(max(0, os.fstat(handle.fileno()).st_size - 256 * 1024))
            if handle.tell():
                handle.readline()
            lines = handle.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return report
    seen = set()
    confirmed = set()
    for line in reversed(lines):
        if "stream.parts_fetch_failed" not in line and "api.stream_unreadable" not in line:
            continue
        upper = line.upper()
        if any(reason in upper for reason in ("AUTH_KEY_UNREGISTERED", "SESSION_REVOKED",
                                               "SESSION_EXPIRED", "AUTH_KEY_INVALID", "UNAUTHORIZED",
                                               "LOAD ACTIVE TELEGRAM SESSION: NO ROWS")):
            report["sessionFailures"] += 1
            continue
        if "TIMEOUT" in upper or "DEADLINE EXCEEDED" in upper or "FLOOD_WAIT" in upper:
            report["timeouts"] += 1
            continue
        match = re.search(r'\bfile_id[=:]\s*"?([0-9a-fA-F-]{36})\b', line)
        missing = re.search(r"open Telegram part ([0-9]+) \(message ([0-9]+)\): Telegram message not found", line)
        if match and missing:
            identity = (match[1], missing[2])
            if identity not in confirmed and len(confirmed) < 50:
                confirmed.add(identity)
                report["confirmedMissingChunks"].append(
                    {"fileId": match[1], "part": int(missing[1]), "messageId": int(missing[2])}
                )
            continue
        reason = next((value for value in ("MESSAGE_IDS_EMPTY", "MESSAGE_ID_INVALID", "parts.mismatch")
                       if value in line), None)
        if reason and match and match[1] not in seen and len(seen) < 50:
            seen.add(match[1])
            report["missingChunkCandidates"].append({"fileId": match[1], "reason": reason})
    return report


def handle_diagnostics():
    mounts = []
    try:
        for line in open("/proc/mounts", "r", encoding="utf-8", errors="replace"):
            parts = line.split()
            if len(parts) >= 3 and IMMICH_STORAGE in parts[1]:
                mounts.append(parts[1])
    except Exception:
        pass
    pid_file = read_teldrive_pid()
    return 200, {
        "tdHome": TD_HOME,
        "stateDir": TD_STATE,
        "configFile": CONFIG_FILE,
        "configExists": config_exists(),
        "accountsFile": ACCOUNTS_FILE,
        "accountsExists": os.path.isfile(ACCOUNTS_FILE),
        "rcloneConf": RCLONE_CONF,
        "rcloneConfExists": os.path.isfile(RCLONE_CONF),
        "immichStorage": IMMICH_STORAGE,
        "immichStorageExists": os.path.isdir(IMMICH_STORAGE),
        "resolv": TD_RESOLV,
        "resolvExists": os.path.isfile(TD_RESOLV),
        "binaries": binary_status(),
        "teldrivePids": teldrive_pids(),
        "teldrivePidFile": pid_file,
        "teldrivePidAlive": is_alive(pid_file),
        "teldriveUp": teldrive_up(),
        "teldriveReadFailures": teldrive_read_failures(os.path.join(TD_HOME, "teldrive.log")),
        "restartFlag": os.path.isfile(RESTART_FLAG),
        "authConfigured": _read_auth() is not None,
        "mounts": mounts,
        "layoutApply": [c for c in LAYOUT_APPLY_CANDIDATES if os.path.isfile(c)],
    }


def handle_precheck():
    issues = []
    if not os.path.isfile(ACCOUNTS_FILE):
        issues.append("accounts.json is missing")
    data = load_accounts()
    accs = data.get("accounts", [])
    if not accs:
        issues.append("no accounts defined")
    if not any(a.get("role") == "primary" for a in accs):
        issues.append("at least one account must have the primary role")
    if not os.path.isfile(RCLONE_CONF):
        issues.append("rclone config is missing")
    rb = rclone_bin()
    if not os.path.isfile(rb) and rb != "rclone":
        issues.append("rclone binary is missing")
    if not os.path.isdir(IMMICH_STORAGE):
        issues.append("Immich storage directory is missing")
    script = None
    for c in LAYOUT_APPLY_CANDIDATES:
        if os.path.isfile(c):
            script = c
            break
    if not script:
        issues.append("layout-apply.py is not installed")
    tb = teldrive_bin()
    if not tb:
        issues.append("Teldrive binary is missing")
    return 200, {"ok": not issues, "issues": issues}


BUNDLED_BINARIES = {
    "rclone": ("rclone-arm64", os.path.join(TD_HOME, "bin", "rclone")),
    "teldrive": ("teldrive-arm64", os.path.join(TD_HOME, "bin", "teldrive")),
    "fusermount3": ("fusermount3", os.path.join(TD_HOME, "bin", "fusermount3")),
}


def handle_install_binary(body):
    name = (body.get("name") or "").strip().lower()
    url = (body.get("url") or "").strip()
    if name == "proot":
        dest = os.path.join(TD_HOME, "bin", "proot")
        src = "/data/user/0/dev.homedroid/files/bin/proot"
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        if url:
            try:
                _download(url, dest)
            except Exception as e:
                return 400, {"ok": False, "error": "download failed: %s" % e}
            os.chmod(dest, 0o755)
            return 200, {"ok": True, "name": name, "path": dest}
        if os.path.isfile(src):
            shutil.copy2(src, dest)
            os.chmod(dest, 0o755)
            return 200, {"ok": True, "name": name, "path": dest}
        return 400, {"ok": False, "error": "proot not found; provide a url"}
    if name not in BUNDLED_BINARIES:
        return 400, {"ok": False, "error": "unknown binary: " + name}
    bundled_name, dest = BUNDLED_BINARIES[name]
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if url:
        try:
            _download(url, dest)
        except Exception as e:
            return 400, {"ok": False, "error": "download failed: %s" % e}
    else:
        src = os.path.join(HERE, bundled_name)
        if not os.path.isfile(src):
            return 400, {"ok": False, "error": "bundled file not found: " + bundled_name + "; provide a url"}
        shutil.copy2(src, dest)
    try:
        os.chmod(dest, 0o755)
    except Exception:
        pass
    return 200, {"ok": True, "name": name, "path": dest, "exists": os.path.isfile(dest)}


def _download(url, dest):
    if not url.startswith("https://"):
        raise ValueError("only https urls are allowed")
    tmp = dest + ".tmp-download"
    try:
        with urllib.request.urlopen(url, timeout=300) as r:
            with open(tmp, "wb") as f:
                shutil.copyfileobj(r, f)
        os.replace(tmp, dest)
    except Exception:
        try:
            os.remove(tmp)
        except Exception:
            pass
        raise


# ---------- layout apply ----------

LAYOUT_APPLY_CANDIDATES = [
    os.path.join(HERE, "layout-apply.py"),
    os.path.join(TD_MODDIR, "layout-apply.py"),
    "/data/adb/modules/teldrive-immich/layout-apply.py",
]


def handle_start_apply(body):
    with LAYOUT_REQUEST_LOCK:
        return start_layout_job(body)


def start_layout_job(body):
    global APPLY_JOB
    if confirmed_switch_pending():
        return 200, {"ok": True, "running": True, "message": "A confirmed switch is already queued."}
    proc = APPLY_JOB.get("proc")
    if proc is not None and proc.poll() is None:
        return 200, {"ok": True, "running": True, "message": "A storage change is already running."}
    # Pre-apply sanity checks.
    code, pre = handle_precheck()
    if not pre.get("ok"):
        return 400, {"ok": False, "error": "Pre-apply checks failed: " + "; ".join(pre.get("issues", [])),
                     "issues": pre.get("issues", [])}
    script = None
    for c in LAYOUT_APPLY_CANDIDATES:
        if os.path.isfile(c):
            script = c
            break
    if not script:
        return 400, {"ok": False, "error": "layout-apply.py is not installed."}
    plan = bool(body.get("plan"))
    proposal = layout_proposal()
    try:
        with open(proposal, "rb") as f:
            fingerprint = hashlib.sha256(f.read()).hexdigest()
    except FileNotFoundError:
        return 400, {"ok": False, "error": "Save a storage draft first."}
    for account in load_accounts(proposal).get("accounts", []):
        issue = connection_identity_issue(account)
        if issue:
            return 409, {"ok": False, "error": (account.get("label") or account["id"]) + ": " + issue}
    if not plan and not (APPLY_JOB.get("plan") and APPLY_JOB.get("fingerprint") == fingerprint
                         and proc is not None and proc.poll() == 0):
        return 409, {"ok": False, "error": "Preview this storage draft successfully before applying it."}
    env = dict(os.environ)
    if not plan:
        try:
            with open(APPLY_JOB["log"], encoding="utf-8") as handle:
                missing = [json.loads(line.split(" RETIREMENT_MISSING ", 1)[1])
                           for line in handle if " RETIREMENT_MISSING " in line]
        except (OSError, ValueError):
            return 409, {"ok": False, "error": "Could not read the preview. Preview the change again."}
        if missing and body.get("confirmMissing") is not True:
            return 409, {"ok": False, "error": "Confirm the missing originals listed in the preview first."}
        active_roles = {a["id"]: a.get("role") for a in load_accounts().get("accounts", [])}
        primaries = [a for a in load_accounts(proposal).get("accounts", []) if a.get("role") == "primary"]
        if len(primaries) == 1 and active_roles.get(primaries[0]["id"]) == "backup":
            storage_switch_job.queue_switch(TD_STATE, ACCOUNTS_FILE, proposal, missing)
            APPLY_JOB = {}
            return 200, {"ok": True, "started": True, "plan": False}
        confirmation = os.path.join(TD_STATE, "layout-confirmed-missing.json")
        save_accounts({"files": missing}, confirmation)
        env["TD_LAYOUT_CONFIRM_MISSING"] = confirmation
    env["TD_HOME"] = TD_HOME
    env["TD_ACCOUNTS"] = proposal
    env["TD_PREV"] = ACCOUNTS_FILE
    env["TD_LAYOUT_COMMIT"] = ACCOUNTS_FILE
    env["TD_LAYOUT_FINGERPRINT"] = fingerprint
    env["TD_LAYOUT_LOG"] = os.path.join(TD_HOME, "immich-teldrive-layout.log")
    env["TD_RCLONE"] = rclone_bin()
    env["TD_RCONF"] = RCLONE_CONF
    env["IMMICH_STORAGE"] = IMMICH_STORAGE
    log_path = os.path.join(TD_STATE, "apply-output.log")
    os.makedirs(TD_STATE, exist_ok=True)
    try:
        logf = open(log_path, "w", encoding="utf-8")
    except Exception as e:
        return 400, {"ok": False, "error": "Cannot open log: %s" % e}
    cmd = [sys.executable, script] + (["--plan"] if plan else [])
    marker = proposal + ".applying"
    resume = os.path.isfile(marker)
    try:
        if not plan and not resume:
            save_accounts(load_accounts(proposal), marker)
        p = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT, env=env)
    except Exception as e:
        if not plan and not resume and os.path.isfile(marker):
            os.unlink(marker)
        try:
            logf.close()
        except Exception:
            pass
        return 400, {"ok": False, "error": "layout-apply did not start: %s" % e}
    logf.close()
    APPLY_JOB = {"proc": p, "log": log_path, "plan": plan, "fingerprint": fingerprint}
    return 200, {"ok": True, "started": True, "plan": plan}


def handle_apply_status():
    job = APPLY_JOB
    proc = job.get("proc")
    if proc is None:
        status = storage_switch_job.read_state(os.path.join(TD_STATE, storage_switch_job.STATUS))
        if status:
            path = os.path.join(TD_STATE, "confirmed-switch.log")
            try:
                with open(path, "rb") as handle:
                    handle.seek(max(0, os.fstat(handle.fileno()).st_size - 12000))
                    output = handle.read().decode("utf-8", errors="replace")
            except OSError:
                output = ""
            phase = status["phase"]
            detail = status.get("detail") or ("Waiting to retry the verified switch." if phase == "waiting" else "")
            return 200, {"running": confirmed_switch_pending(), "ok": phase == "done",
                         "output": output, "plan": False, "phase": phase,
                         "lastLine": detail or next(iter(reversed(output.splitlines())), "")}
        return 200, {"running": False, "output": "", "ok": None}
    rc = proc.poll()
    running = rc is None
    out = ""
    try:
        with open(job["log"], "r", encoding="utf-8", errors="replace") as f:
            out = f.read()
    except Exception:
        out = ""
    missing = []
    switch_gap = None
    if job.get("plan") and rc == 0:
        missing = [json.loads(line.split(" RETIREMENT_MISSING ", 1)[1])
                   for line in out.splitlines() if " RETIREMENT_MISSING " in line]
        for line in out.splitlines():
            if " SWITCH_GAP " in line:
                try:
                    switch_gap = json.loads(line.split(" SWITCH_GAP ", 1)[1])
                except ValueError:
                    pass
    last_line = next((line.strip() for line in reversed(out.splitlines()) if line.strip()), "")
    if len(out) > 12000:
        out = "...\n" + out[-12000:]
    ok = None if running else (rc == 0)
    return 200, {"running": running, "output": out, "ok": ok, "returncode": rc,
                 "plan": job.get("plan"), "missingOriginals": missing,
                 "switchGap": switch_gap, "lastLine": last_line}


def _write_rclone_remote(remote, secret):
    try:
        os.makedirs(os.path.dirname(RCLONE_CONF), mode=0o700, exist_ok=True)
    except Exception:
        pass
    text = ""
    try:
        with open(RCLONE_CONF, "r", encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        text = ""
    except Exception as e:
        return "Cannot read rclone config: %s" % e
    pattern = re.compile(r"(?ms)^\[%s\]\n.*?(?=^\[|\Z)" % re.escape(remote))
    existing = pattern.search(text)
    block = (
        "[%s]\n"
        "type = teldrive\n"
        "api_host = %s\n"
        "api_key = %s\n"
    ) % (remote, TELDRIVE, secret)
    if existing:
        previous = existing.group()
        replaced, count = re.subn(r"(?m)^[ \t]*api_key[ \t]*=.*$", lambda _: "api_key = " + secret, previous)
        if not count:
            replaced = previous.rstrip() + "\napi_key = " + secret + "\n\n"
        text = text[:existing.start()] + replaced + text[existing.end():]
    else:
        text = text.rstrip() + "\n\n" + block
    tmp = RCLONE_CONF + ".tmp-wizard"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, RCLONE_CONF)
        try:
            os.chmod(RCLONE_CONF, 0o600)
        except Exception:
            pass
    except Exception as e:
        try:
            os.remove(tmp)
        except Exception:
            pass
        return "Cannot write rclone config: %s" % e
    return None


def _migrate_rclone_remotes():
    """Rename legacy remote sections so they match accounts.json."""
    try:
        accounts = (load_accounts() or {}).get("accounts", [])
    except Exception:
        return
    try:
        with open(RCLONE_CONF, "r", encoding="utf-8") as f:
            text = f.read()
    except FileNotFoundError:
        return
    except Exception:
        return
    changed = False
    for acc in accounts:
        if not isinstance(acc, dict):
            continue
        desired = (acc.get("rclone_remote") or ("teldrive-" + str(acc.get("id", "")))).strip()
        if not desired:
            continue
        legacy = []
        if acc.get("id") == "a" and desired != "teldrive":
            legacy.append("teldrive")
        for old in legacy:
            if old == desired:
                continue
            if ("[%s]" % desired) in text:
                continue
            if ("[%s]" % old) not in text:
                continue
            text = text.replace("[%s]\n" % old, "[%s]\n" % desired, 1)
            changed = True
    if not changed:
        return
    tmp = RCLONE_CONF + ".tmp-migrate"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, RCLONE_CONF)
        try:
            os.chmod(RCLONE_CONF, 0o600)
        except Exception:
            pass
    except Exception:
        try:
            os.remove(tmp)
        except Exception:
            pass


# ---------- wizard login ----------

def _read_auth():
    try:
        with open(AUTH_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not data.get("username") or not data.get("hash") or not data.get("salt"):
            return None
        return data
    except Exception:
        return None


def _write_auth(username, password):
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, AUTH_ITERATIONS, dklen=32)
    data = {
        "username": username,
        "salt": base64.b64encode(salt).decode("ascii"),
        "hash": base64.b64encode(dk).decode("ascii"),
        "iterations": AUTH_ITERATIONS,
        "created_at": int(time.time()),
    }
    os.makedirs(TD_STATE, mode=0o700, exist_ok=True)
    tmp = AUTH_FILE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    os.replace(tmp, AUTH_FILE)
    try:
        os.chmod(AUTH_FILE, 0o600)
    except Exception:
        pass


def _check_password(info, password):
    try:
        salt = base64.b64decode(info.get("salt", ""))
        expected = base64.b64decode(info.get("hash", ""))
        iters = int(info.get("iterations") or AUTH_ITERATIONS)
        got = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters, dklen=32)
        return secrets.compare_digest(got, expected)
    except Exception:
        return False


def _new_session(username):
    token = secrets.token_urlsafe(32)
    SESSIONS[token] = {"username": username, "expires": time.time() + SESSION_TTL}
    return token


def _cookie_header(token, max_age=SESSION_TTL):
    return {"Set-Cookie": "td_wizard_session=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d" % (token, max_age)}


def handle_auth_status(session):
    info = _read_auth()
    return 200, {
        "ok": True,
        "setupRequired": info is None,
        "authenticated": session is not None,
        "username": session.get("username") if session else None,
    }


def handle_auth_setup(body, reset=False):
    if not reset and (os.path.isfile(AUTH_FILE) or _read_auth() is not None):
        return 400, {"ok": False, "error": "Wizard login already exists. Log in instead."}, {}
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    if not re.match(r"^[A-Za-z0-9_.-]{3,32}$", username):
        return 400, {"ok": False, "error": "Username must be 3 to 32 letters, numbers, dots, dashes or underscores."}, {}
    if len(password) < 8:
        return 400, {"ok": False, "error": "Password must be at least 8 characters."}, {}
    try:
        _write_auth(username, password)
    except Exception as e:
        return 400, {"ok": False, "error": "Cannot save wizard login: %s" % e}, {}
    if reset:
        SESSIONS.clear()
    token = _new_session(username)
    return 200, {"ok": True, "username": username}, _cookie_header(token)


def handle_auth_login(body):
    info = _read_auth()
    if info is None:
        return 400, {"ok": False, "error": "Wizard setup is not done yet.", "setupRequired": True}, {}
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    if username != info.get("username") or not _check_password(info, password):
        time.sleep(0.5)
        return 401, {"ok": False, "error": "Bad username or password."}, {}
    token = _new_session(username)
    return 200, {"ok": True, "username": username}, _cookie_header(token)


def handle_auth_logout(session, token):
    flow = session.get("telegram_recovery") if session else None
    if flow:
        flow.close()
    if token:
        SESSIONS.pop(token, None)
    # Clear global state so the user can log in again.
    STATE["access_token"] = None
    STATE["user"] = None
    STATE["flow"] = None
    STATE["pendingAccountId"] = None
    return 200, {"ok": True}, _cookie_header("", max_age=0)


def _delete_keys_by_name(name):
    """Delete all existing API keys whose name matches, to avoid accumulation."""
    try:
        status, payload = http_json(
            "GET", "/v1/api-keys", token=STATE["access_token"]
        )
        if status != 200 or not isinstance(payload, dict):
            return
        for item in payload.get("items", []) or []:
            if item.get("name") == name and item.get("id"):
                try:
                    http_json(
                        "DELETE", "/v1/api-keys/" + item["id"],
                        token=STATE["access_token"],
                    )
                except Exception:
                    pass
    except Exception:
        pass


def storage_key_health(account):
    remote = account.get("rclone_remote", "")
    expected = account.get("telegram_username") or ""
    if not expected:
        return "unavailable", "Choose the Telegram username and connect this storage account."
    config = configparser.ConfigParser(interpolation=None)
    try:
        config.read(RCLONE_CONF, encoding="utf-8")
        key = config.get(remote, "api_key", fallback="")
        if not key:
            return "needs_key", "The managed key is missing."
        status, user = http_json("GET", "/v1/me", headers={"X-API-Key": key}, timeout=8)
    except (OSError, ValueError, configparser.Error):
        return "unavailable", "Could not verify the storage account connection."
    if status == 401:
        return "needs_key", "The managed key was rejected."
    if status != 200 or not isinstance(user, dict):
        return "unavailable", "Could not verify the storage account connection."
    if (user.get("username") or "").casefold() != expected.casefold():
        return "needs_key", "The connection belongs to a different Telegram account."
    return "ready", None


def connection_identity_issue(account):
    return storage_key_health(account)[1]


def handle_check_connection(body):
    account = find_account(body.get("accountId"))
    if not account or not account.get("rclone_remote"):
        return 400, {"ok": False, "error": "Save this storage account first."}
    key_state, issue = storage_key_health(account)
    if issue:
        return 200, {"ok": False, "reconnect": key_state == "needs_key", "error": issue}
    engine_path = backup_engine_path()
    if engine_path and runpy.run_path(engine_path)["drives_needing_sign_in"]([account["rclone_remote"]]):
        return 200, {"ok": False, "reconnect": True, "error": "Telegram sign-in required."}
    try:
        result = subprocess.run(
            [rclone_bin(), "--config", RCLONE_CONF, "lsd", account["rclone_remote"] + ":"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 200, {"ok": False, "error": "The connection test did not finish."}
    if result.returncode:
        return 200, {"ok": False, "error": "Drive is not reachable."}
    return 200, {"ok": True}


def handle_create_remote(body):
    if not STATE.get("access_token") or not STATE.get("user"):
        return 400, {"ok": False, "error": "Log in first."}
    acc = find_account(body.get("accountId") or "")
    if not acc:
        return 400, {"ok": False, "error": "Unknown account."}
    logged_in_id = (STATE.get("user") or {}).get("accountId")
    if logged_in_id and logged_in_id != acc["id"]:
        return 400, {"ok": False, "error": "You are logged in as %s. Log in to account %s first." % (
            (STATE.get("user") or {}).get("username", logged_in_id), acc["id"])}
    remote = acc.get("rclone_remote") or ("teldrive-" + acc["id"])
    status, payload = http_json(
        "POST", "/v1/api-keys",
        body={"name": remote},
        token=STATE["access_token"],
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    if status != 201 or not payload.get("secret"):
        return 400, {"ok": False, "error": "Could not make the API key: " + err_message(payload, status)}
    key_id = payload.get("id")
    error = None
    try:
        config = configparser.ConfigParser(interpolation=None)
        config.read(RCLONE_CONF, encoding="utf-8")
        if not config.has_section(remote):
            config[remote] = {"type": "teldrive", "api_host": TELDRIVE}
        config[remote]["api_key"] = payload["secret"]
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=STATE_DIR) as probe:
            config.write(probe)
            probe.flush()
            p = subprocess.run([rclone_bin(), "--config", probe.name, "--retries", "1", "lsd", remote + ":"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=25)
        if p.returncode:
            error = "The new key could not list the drive. The saved connection was kept."
        else:
            error = _write_rclone_remote(remote, payload["secret"])
    except (OSError, configparser.Error, subprocess.SubprocessError):
        error = "Could not verify the new key. The saved connection was kept."
    if error:
        if key_id:
            http_json("DELETE", "/v1/api-keys/" + key_id, token=STATE["access_token"])
        return 400, {"ok": False, "verified": False, "error": error}
    mount = acc.get("mount") or ""
    if acc.get("role") == "primary" and re.fullmatch(r"[a-z0-9][a-z0-9_-]*", mount):
        save_accounts({"mount": mount}, os.path.join(TD_STATE, "refresh-mount-" + mount))
    return 200, {"ok": True, "remote": remote, "verified": True, "lines": [],
                 "keyId": key_id}


class Handler(BaseHTTPRequestHandler):
    server_version = "teldrive-wizard/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def _send(self, code, data, ctype="application/json", headers=None):
        if isinstance(data, (dict, list)):
            data = json.dumps(data).encode("utf-8")
        elif isinstance(data, str):
            data = data.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _session_token(self):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "td_wizard_session":
                return v.strip()
        return None

    def _session(self):
        token = self._session_token()
        if not token:
            return None
        sess = SESSIONS.get(token)
        if not sess:
            return None
        if sess.get("expires", 0) < time.time():
            SESSIONS.pop(token, None)
            return None
        return sess

    def _auth_error(self):
        info = _read_auth()
        if info is None:
            return 401, {"ok": False, "error": "Wizard setup required.", "setupRequired": True}
        return 401, {"ok": False, "error": "Login required."}

    def _send_remote_access_closed(self, path):
        message = "Wizard remote access is closed. Open it on the phone or with a configured Telegram bot."
        if path.startswith("/api/"):
            return self._send(403, {"ok": False, "error": message, "code": "remote_access_closed"})
        return self._send(403, message, "text/plain; charset=utf-8")

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            path = self.path.split("?", 1)[0]
            limit = 8 * 1024 * 1024 if path in ("/api/backup/inspect", "/api/backup/restore") else 100000
            if n <= 0 or n > limit:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        path = self.path.split("?")[0]
        try:
            if not self._wizard_open():
                return self._send_remote_access_closed(path)
            if path in ("/", "/index.html", "/wizard.html"):
                with open(os.path.join(HERE, "wizard.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if path == "/api/auth/status":
                code, payload = handle_auth_status(self._session())
                payload["localReset"] = self._local_wizard()
                return self._send(code, payload)
            if path.startswith("/api/"):
                sess = self._session()
                if not sess:
                    code, payload = self._auth_error()
                    return self._send(code, payload)
            if path == "/api/status":
                return self._send(200, handle_status())
            if path == "/api/mover/settings":
                code, payload = handle_mover_settings()
                return self._send(code, payload)
            if path == "/api/immich-ml":
                code, payload = handle_ml()
                return self._send(code, payload)
            if path == "/api/access":
                if not self._local_wizard():
                    return self._send(403, {"ok": False, "error": "Manage remote access from the phone."})
                return self._send(200, access_status())
            if path == "/api/apply-status":
                code, payload = handle_apply_status()
                return self._send(code, payload)
            if path == "/api/me":
                code, payload = handle_me()
                return self._send(code, payload)
            if path == "/api/diagnostics":
                code, payload = handle_diagnostics()
                return self._send(code, payload)
            if path == "/api/backup/preview":
                preview = backup_status().get("restore_preview") or {}
                name = preview.get("snapshot") or ""
                if not re.fullmatch(r"pre-restore-[0-9-]+-[a-zA-Z0-9_]+", name):
                    return self._send(404, {"ok": False, "error": "No restore report is available."})
                try:
                    with open(os.path.join(os.path.dirname(BACKUP_BOOT_DIR), name, "restore-preview.json"), "rb") as handle:
                        return self._send(200, handle.read(), headers={"Content-Disposition": 'attachment; filename="restore-preview.json"'})
                except OSError:
                    return self._send(404, {"ok": False, "error": "Could not read the restore report."})
            if path == "/api/precheck":
                code, payload = handle_precheck()
                return self._send(code, payload)
            if path == "/api/immich-media":
                code, payload = handle_immich_media()
                return self._send(code, payload)
            if path == "/api/telegram":
                code, payload = handle_telegram_get()
                return self._send(code, payload)
            if path == "/api/backup":
                code, payload = handle_backup_get()
                return self._send(code, payload)
            if path == "/api/encryption":
                code, payload = handle_encryption_get()
                return self._send(code, payload)
            if path == "/api/backup/status":
                code, payload = handle_backup_job_status()
                return self._send(code, payload)
            if path == "/api/backup/bootstrap":
                qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
                date = (qs.get("date") or [""])[0]
                if date and not re.fullmatch(r"[0-9]{8}(?:-[0-9]{6}(?:-[1-9][0-9]*)?)?", date):
                    return self._send(400, {"ok": False, "error": "Invalid backup ID."})
                name = "teldrive-bootstrap-%s" % date if date else "latest"
                candidates = [os.path.join(BACKUP_BOOT_DIR, name + extension) for extension in (".json", ".enc")]
                src = max((candidate for candidate in candidates if os.path.isfile(candidate)),
                          key=os.path.getmtime, default=None)
                if not src:
                    return self._send(404, {"ok": False, "error": "No bootstrap file yet. Run a backup first."})
                with open(src, "rb") as f:
                    data = f.read()
                extension = os.path.splitext(src)[1]
                return self._send(200, data, "application/octet-stream", headers={
                    "Content-Disposition": 'attachment; filename="teldrive-bootstrap%s"' % extension})
            if path == "/api/binaries":
                return self._send(200, binary_status())
            if path == "/api/unlock-page":
                key = ensure_unlock_key()
                if not key:
                    return self._send(500, {"ok": False, "error": "Could not read unlock key."})
                try:
                    with open(UNLOCK_HTML_FILE, "r", encoding="utf-8") as f:
                        html = f.read()
                except Exception:
                    return self._send(500, {"ok": False, "error": "Unlock page template missing."})
                data = html.replace('data-key="__TD_KEY__"', 'data-key="%s"' % key).encode("utf-8")
                return self._send(200, data, "text/html; charset=utf-8", headers={
                    "Content-Disposition": 'attachment; filename="td-unlock.html"'})
            return self._send(404, {"ok": False, "error": "not found"})
        except Exception as e:
            return self._send(500, {"ok": False, "error": "server error: " + str(e)})

    def _transport(self):
        if not hasattr(self, "_wizard_transport"):
            peer = self.client_address[:2]
            destination = self.connection.getsockname()[:2]
            if peer[0] == destination[0] == "127.0.0.1":
                self._wizard_transport = (
                    android_loopback_transport(peer, destination)
                    if os.path.exists("/system/bin/getprop") else "local"
                )
            else:
                self._wizard_transport = remote_network(peer[0], destination[0])
        return self._wizard_transport

    def _local_wizard(self):
        host = self.headers.get("Host", "").partition(":")[0]
        return self._transport() == "local" and host == "127.0.0.1"

    def _wizard_open(self):
        if self._local_wizard():
            return True
        transport = self._transport()
        return wizard_open(network=transport if transport in ("wifi", "tailscale") else None)

    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            if not self._wizard_open():
                return self._send_remote_access_closed(path)
            body = self._body()
            if path == "/api/auth/setup":
                with SETUP_LOCK:
                    code, payload, hdrs = handle_auth_setup(body)
                return self._send(code, payload, headers=hdrs)
            if path == "/api/auth/reset":
                if not self._local_wizard() or self.headers.get_content_type() != "application/json":
                    return self._send(403, {"ok": False, "error": "Reset is available only at 127.0.0.1 on the phone."})
                with SETUP_LOCK:
                    code, payload, hdrs = handle_auth_setup(body, reset=True)
                return self._send(code, payload, headers=hdrs)
            if path == "/api/auth/login":
                code, payload, hdrs = handle_auth_login(body)
                return self._send(code, payload, headers=hdrs)
            if path == "/api/auth/logout":
                code, payload, hdrs = handle_auth_logout(self._session(), self._session_token())
                return self._send(code, payload, headers=hdrs)
            if path.startswith("/api/"):
                sess = self._session()
                if not sess:
                    code, payload = self._auth_error()
                    return self._send(code, payload)
            if path == "/api/access":
                if not self._local_wizard() or self.headers.get_content_type() != "application/json":
                    return self._send(403, {"ok": False, "error": "Manage remote access from the phone."})
                with SETUP_LOCK:
                    code, payload = save_wizard_access(body)
            elif path == "/api/connect-account":
                code, payload = begin_storage_connection(body)
            elif path == "/api/layout":
                code, payload = handle_save_layout(body)
            elif path == "/api/mover/settings":
                if self.headers.get_content_type() != "application/json":
                    return self._send(400, {"ok": False, "error": "JSON request required."})
                code, payload = handle_mover_settings(body)
            elif path == "/api/replication/bot-setup":
                code, payload = handle_replication_bot_setup(repair=body.get("repair") is True)
            elif path == "/api/login/start":
                code, payload = handle_login_start(body)
            elif path == "/api/login/code":
                code, payload = handle_login_code(body)
            elif path == "/api/login/password":
                code, payload = handle_login_password(body)
            elif path == "/api/test-remote":
                code, payload = handle_test_remote(body)
            elif path == "/api/create-remote":
                code, payload = handle_create_remote(body)
            elif path == "/api/discard-layout":
                code, payload = handle_discard_layout()
            elif path == "/api/check-connection":
                code, payload = handle_check_connection(body)
            elif path == "/api/cleanup":
                code, payload = handle_cleanup()
            elif path == "/api/apply-layout":
                code, payload = handle_start_apply(body)
            elif path == "/api/supabase/backup":
                code, payload = handle_supabase_backup(body)
            elif path == "/api/supabase/restore":
                code, payload = handle_supabase_restore(body)
            elif path == "/api/first-run":
                with SETUP_LOCK:
                    code, payload = handle_first_run_setup(body)
            elif path == "/api/logout":
                code, payload = handle_logout()
            elif path == "/api/install-binary":
                code, payload = handle_install_binary(body)
            elif path == "/api/telegram":
                code, payload = handle_telegram_save(body)
            elif path == "/api/encryption":
                code, payload = handle_encryption_save(body)
            elif path == "/api/backup/config":
                code, payload = handle_backup_save(body)
            elif path in ("/api/trash/list", "/api/trash/status", "/api/trash/purge"):
                if self.headers.get_content_type() != "application/json":
                    return self._send(400, {"ok": False, "error": "JSON request required."})
                code, payload = handle_drive_trash(body, path.rsplit("/", 1)[1])
            elif path == "/api/backup/run":
                code, payload = handle_backup_run()
            elif path == "/api/backup/restore":
                code, payload = handle_backup_restore(body)
            elif path == "/api/backup/inspect":
                code, payload = handle_backup_inspect(body)
            elif path == "/api/backup/reauth":
                code, payload = handle_backup_reauth(body)
            elif path == "/api/backup/source":
                code, payload = handle_bootstrap_source(body)
            elif path == "/api/backup/telegram":
                if (not self._local_wizard() and self._transport() != "tailscale"
                        or self.headers.get_content_type() != "application/json"):
                    return self._send(403, {"ok": False, "error": "Use the wizard on the phone or over Tailscale for Telegram sign-in."})
                code, payload = handle_recovery_telegram(body, sess)
            elif path == "/api/unlock-cred":
                code, payload = handle_unlock_cred_save(body)
            elif path == "/api/unlock-cred/clear":
                code, payload = handle_unlock_cred_clear()
            elif path == "/api/immich-ml":
                if self.headers.get_content_type() != "application/json":
                    return self._send(400, {"ok": False, "error": "JSON request required."})
                code, payload = handle_ml(body)
            else:
                code, payload = 404, {"ok": False, "error": "not found"}
            return self._send(code, payload)
        except Exception as e:
            return self._send(500, {"ok": False, "error": "server error: " + str(e)})


def main():
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    rotate_log(os.path.join(HERE, "wizard.log"))
    _migrate_rclone_remotes()
    ensure_unlock_key()
    if len(sys.argv) > 1 and sys.argv[1] == "--check":
        print("accounts:", json.dumps(load_accounts()))
        print("teldriveUp:", teldrive_up())
        print("rclone:", rclone_bin(), os.path.isfile(rclone_bin()) if rclone_bin() != "rclone" else "n/a")
        print("rcloneConf:", RCLONE_CONF, os.path.isfile(RCLONE_CONF))
        print("config:", CONFIG_FILE, os.path.isfile(CONFIG_FILE))
        print("binaries:", json.dumps(binary_status()))
        return 0
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    sys.stderr.write("wizard listening on http://%s:%d\n" % (HOST, PORT))
    srv.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
