#!/usr/bin/env python3
"""Teldrive setup wizard helper (localhost only).

Run as root on the phone. Serves wizard.html and small JSON APIs that talk
to the local Teldrive server and to rclone. It never prints secrets.
"""
import base64
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOST = os.environ.get("TD_WIZARD_HOST", "127.0.0.1")
PORT = 8091
TELDRIVE = "http://127.0.0.1:8090"
TD_HOME = os.environ.get("TD_HOME", "/data/data/com.termux/files/home")
CONFIG_FILE = TD_HOME + "/.teldrive/config.toml"
HERE = os.path.dirname(os.path.abspath(__file__))
ACCOUNTS_FILE = os.path.join(HERE, "accounts.json")
STATE_DIR = os.path.join(HERE, ".state")
TMP_CONF = os.path.join(STATE_DIR, "test-rclone.conf")
_termux_rconf = "/data/data/com.termux/files/home/.config/rclone/rclone.conf"
_mod_rconf = TD_HOME + "/.config/rclone/rclone.conf"
RCLONE_CONF = os.environ.get("TD_RCLONE_CONF") or (os.path.isfile(_mod_rconf) and _mod_rconf) or (os.path.isfile(_termux_rconf) and _termux_rconf) or _mod_rconf

RCLONE_CANDIDATES = [
    os.path.join(TD_HOME, ".local/bin/rclone"),
    "/data/data/com.termux/files/usr/bin/rclone",
    "/usr/bin/rclone",
    "rclone",
]

# Setup layouts. Each account has a role:
#   split  - files are spread over these accounts; Immich reads from them
#   backup - every file gets a full copy in each backup account
LAYOUTS = {
    "single": {"label": "Single account", "roles": ["split"]},
    "split2": {"label": "Split over 2 accounts", "roles": ["split", "split"]},
    "backup2": {"label": "Two full copies (primary + backup)", "roles": ["split", "backup"]},
    "split-backup3": {"label": "Split over 2 accounts + full backup", "roles": ["split", "split", "backup"]},
    "custom": {"label": "Custom", "roles": None},
}
MAX_ACCOUNTS = 10
USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{2,32}$")
ALLOWED_RE = re.compile(r"^(\s*)allowed-users\s*=\s*\[(.*?)\]\s*(#.*)?$")

# In-memory state for the current wizard run. Secrets stay here, not on disk.
STATE = {
    "access_token": None,
    "flow": None,        # {flowId, passwordRequired, phone, accountId, step}
    "user": None,        # /v1/me result + accountId
    "pendingAccountId": None,
    "test_key": None,    # {id, name}
    "test_remote": None, # {remote, accountId, ok, lines}
}


def rclone_bin():
    for c in RCLONE_CANDIDATES:
        if c == "rclone" or os.path.isfile(c):
            return c
    return "rclone"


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


def load_accounts():
    try:
        with open(ACCOUNTS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"accounts": [], "backup": {"enabled": False}}


def save_accounts(data):
    tmp = ACCOUNTS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
    try:
        os.chmod(tmp, 0o600)
        os.replace(tmp, ACCOUNTS_FILE)
    except Exception:
        with open(ACCOUNTS_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        try:
            os.remove(tmp)
        except Exception:
            pass


def derive_layout(accounts):
    roles = [a.get("role") for a in accounts]
    if roles == ["split"]:
        return "single"
    if roles == ["split", "split"]:
        return "split2"
    if roles == ["split", "backup"]:
        return "backup2"
    if roles == ["split", "split", "backup"]:
        return "split-backup3"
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


def find_account(acc_id):
    for a in load_accounts().get("accounts", []):
        if a.get("id") == acc_id:
            return a
    return None


APPLY_JOB = {"proc": None, "log": None, "plan": False}


def teldrive_pids():
    pids = []
    try:
        names = os.listdir("/proc")
    except Exception:
        return pids
    for d in names:
        if not d.isdigit():
            continue
        try:
            with open("/proc/%s/cmdline" % d, "rb") as f:
                cmd = f.read().replace(b"\x00", b" ").decode("utf-8", "replace")
        except Exception:
            continue
        if "teldrive" in cmd and " run" in cmd and "wizard" not in cmd:
            pids.append(int(d))
    return pids


def start_teldrive():
    """Start Teldrive directly (proot + resolv.conf), not relying on the supervisor."""
    if teldrive_pids():
        return True
    tb = teldrive_bin()
    if not tb:
        return False
    proot_bin = None
    proot_candidates = [
        os.path.join(os.path.dirname(tb), "proot"),
        "/data/data/com.termux/files/usr/bin/proot",
        "/data/user/0/dev.homedroid/files/bin/proot",
        "/usr/bin/proot",
        "/system/bin/proot",
    ]
    for c in proot_candidates:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            proot_bin = c
            break
    if proot_bin is None:
        try:
            out = subprocess.check_output(["which", "proot"], stderr=subprocess.DEVNULL, text=True).strip()
            if out and os.path.isfile(out):
                proot_bin = out
        except Exception:
            pass
    resolv = "/data/data/com.termux/files/usr/etc/resolv.conf"
    try:
        os.makedirs(os.path.dirname(resolv), exist_ok=True)
        if not os.path.isfile(resolv) or os.path.getsize(resolv) == 0:
            with open(resolv, "w", encoding="utf-8") as f:
                f.write("nameserver 8.8.8.8\n")
    except Exception:
        pass
    try:
        logf = open(os.path.join(TD_HOME, "teldrive.log"), "a")
        if os.path.isfile("/etc/resolv.conf") and os.path.getsize("/etc/resolv.conf") > 0:
            cmd = [tb, "run", "--config", CONFIG_FILE]
        elif proot_bin and os.path.isfile(resolv):
            cmd = [proot_bin, "-b", resolv + ":/etc/resolv.conf", tb, "run", "--config", CONFIG_FILE]
        else:
            cmd = [tb, "run", "--config", CONFIG_FILE]
        subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    except Exception:
        return False
    for _ in range(30):
        time.sleep(1)
        if teldrive_up():
            return True
    return teldrive_up()


def restart_teldrive():
    """Stop Teldrive and start it again directly (do not wait for the supervisor)."""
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
    if not start_teldrive():
        return False, "Teldrive did not come back. Check the service log."
    for _ in range(90):
        time.sleep(2)
        if teldrive_up():
            return True, None
    return False, "Teldrive did not come back in 180 seconds. Check the service log."


def update_allowed_users(names):
    """Add usernames to security.allowed-users. Returns (added, error, restarted)."""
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


def handle_save_layout(body):
    # One layout only: the account list. Kept as "custom" for older files.
    layout = "custom"
    raw = body.get("accounts")
    if not isinstance(raw, list) or not raw:
        return 400, {"ok": False, "error": "The account list is empty."}
    if len(raw) > MAX_ACCOUNTS:
        return 400, {"ok": False, "error": "Too many accounts (max %d)." % MAX_ACCOUNTS}
    old = load_accounts()
    old_accs = old.get("accounts", [])
    old_by_id = {a.get("id"): a for a in old_accs}
    used_ids = set(item.get("id") for item in raw if isinstance(item, dict) and item.get("id"))
    accounts = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            return 400, {"ok": False, "error": "Bad account entry."}
        role = item.get("role")
        if role not in ("split", "backup"):
            return 400, {"ok": False, "error": "Each account must be split or backup."}
        username = (item.get("telegram_username") or "").strip().lstrip("@")
        if username and not USERNAME_RE.match(username):
            return 400, {"ok": False, "error": "Bad Telegram username: " + username}
        acc_id = item.get("id")
        if not acc_id or acc_id in [a["id"] for a in accounts]:
            acc_id = chr(97 + i) if i < 26 else "acc%d" % (i + 1)
            while acc_id in used_ids:
                acc_id = acc_id + "x"
            used_ids.add(acc_id)
        if not username and acc_id in old_by_id:
            username = old_by_id[acc_id].get("telegram_username", "")
        accounts.append({
            "id": acc_id,
            "label": "Account " + letter(i),
            "role": role,
            "mount": "",
            "telegram_username": username,
            "rclone_remote": "teldrive-" + acc_id,
        })
    if not any(a["role"] == "split" for a in accounts):
        return 400, {"ok": False, "error": "At least one account must have the split role."}
    # Keep the mount name of an existing split account so its symlinks stay valid.
    used_mounts = set()
    for a in accounts:
        prev = old_by_id.get(a["id"])
        if a["role"] == "split" and prev and prev.get("role") == "split" and prev.get("mount"):
            a["mount"] = prev["mount"]
            used_mounts.add(a["mount"])
    for a in accounts:
        if a["role"] == "split" and not a["mount"]:
            a["mount"] = "teldrive" if "teldrive" not in used_mounts else ".teldrive-" + a["id"]
            used_mounts.add(a["mount"])

    # Describe what storage must change (the layout-apply script does the work).
    def sig(accs):
        return [(a.get("id"), a.get("role"), a.get("mount"), a.get("rclone_remote")) for a in accs]

    new_splits = {a["id"]: a for a in accounts if a["role"] == "split"}
    old_splits = {a.get("id"): a for a in old_accs if a.get("role") == "split"}
    retired = []
    for acc_id, a in old_splits.items():
        if acc_id not in new_splits or new_splits[acc_id].get("mount") != a.get("mount"):
            now = "backup" if acc_id in [x["id"] for x in accounts if x["role"] == "backup"] else "removed"
            retired.append({"id": acc_id, "mount": a.get("mount", ""),
                            "remote": a.get("rclone_remote", ""), "now": now})
    new_backups = [a["id"] for a in accounts
                   if a["role"] == "backup" and not (old_by_id.get(a["id"], {}).get("role") == "backup")]
    new_splits_added = [a["id"] for a in accounts
                        if a["role"] == "split" and old_by_id.get(a["id"], {}).get("role") != "split"]

    data = {
        "layout": layout,
        "accounts": accounts,
        "backup": old.get("backup", {"enabled": False, "target_remote": "", "target_path": "", "schedule": "weekly"}),
    }
    # Keep the old layout as a snapshot for the layout-apply script.
    if sig(old_accs) != sig(accounts):
        prev_file = ACCOUNTS_FILE.replace("accounts.json", "accounts.prev.json")
        try:
            with open(prev_file + ".tmp", "w", encoding="utf-8") as f:
                json.dump(old, f, indent=2)
                f.write("\n")
            os.chmod(prev_file + ".tmp", 0o600)
            os.replace(prev_file + ".tmp", prev_file)
        except Exception:
            pass
    save_accounts(data)
    names = [a["telegram_username"] for a in accounts if a["telegram_username"]]
    added, err, restarted = update_allowed_users(names)
    return 200, {
        "ok": True,
        "layout": layout,
        "layoutLabel": LAYOUTS[layout]["label"],
        "accounts": accounts,
        "added": added,
        "restarted": restarted,
        "warning": err,
        "changes": {
            "retired": retired,
            "newBackups": new_backups,
            "newSplits": new_splits_added,
        },
    }


def handle_status():
    accts = load_accounts()
    lay = current_layout(accts)
    return {
        "teldriveUp": teldrive_up(),
        "api": TELDRIVE,
        "firstRun": not config_exists(),
        "teldriveBin": teldrive_bin(),
        "layout": lay,
        "layoutLabel": LAYOUTS.get(lay, {}).get("label", "Custom"),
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
    }


def handle_login_start(body):
    phone = (body.get("phoneNumber") or "").strip().replace(" ", "")
    if not phone.startswith("+") or not phone[1:].isdigit():
        return 400, {"ok": False, "error": "Phone number must start with + and country code."}
    acc = find_account(body.get("accountId") or "")
    if not acc:
        return 400, {"ok": False, "error": "Unknown account."}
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
    return refresh_me(auto_create=True)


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
    return refresh_me(auto_create=True)


def refresh_me(auto_create=False):
    status, payload = http_json("GET", "/v1/me", token=STATE.get("access_token"))
    if status != 200:
        if status == 401:
            STATE["access_token"] = None
        return 400, {"ok": False, "error": "Could not read the logged in user: " + err_message(payload, status)}
    STATE["user"] = {
        "userId": payload.get("userId"),
        "username": payload.get("username"),
        "displayName": payload.get("displayName"),
        "role": payload.get("role"),
        "accountId": STATE.get("pendingAccountId"),
    }
    username = payload.get("username")
    if STATE.get("pendingAccountId") and username:
        save_username(STATE["pendingAccountId"], username)
    if auto_create and STATE.get("pendingAccountId"):
        acc = find_account(STATE["pendingAccountId"])
        if acc:
            code, payload = handle_create_remote({"accountId": acc["id"]})
            if code == 200 and payload.get("ok"):
                STATE["_auto_remote"] = payload.get("remote")
            else:
                STATE["_auto_remote"] = None
                STATE["_auto_remote_error"] = payload.get("error")
    return 200, {"ok": True, "user": STATE["user"],
                 "autoRemote": STATE.get("_auto_remote"),
                 "autoRemoteError": STATE.get("_auto_remote_error")}


def save_username(acc_id, username):
    data = load_accounts()
    changed = False
    for a in data.get("accounts", []):
        if a.get("id") == acc_id and a.get("telegram_username") != username:
            a["telegram_username"] = username
            changed = True
    if changed:
        save_accounts(data)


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
    """Create a test API key, write a temp rclone remote, run rclone lsd."""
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
            [rclone_bin(), "--config", TMP_CONF, "lsd", remote + ":"],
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
    """Remove the test API key and temp rclone config, if present."""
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


LAYOUT_APPLY_CANDIDATES = [
    os.path.join(HERE, "layout-apply.py"),
    "/data/adb/modules/teldrive-immich/layout-apply.py",
]


def handle_start_apply(body):
    """Start layout-apply.py in the background. Returns at once."""
    global APPLY_JOB
    proc = APPLY_JOB.get("proc")
    if proc is not None and proc.poll() is None:
        return 200, {"ok": True, "running": True, "message": "A storage change is already running."}
    script = None
    for c in LAYOUT_APPLY_CANDIDATES:
        if os.path.isfile(c):
            script = c
            break
    if not script:
        return 400, {"ok": False, "error": "layout-apply.py is not installed."}
    plan = bool(body.get("plan"))
    env = dict(os.environ)
    env["TD_HOME"] = TD_HOME
    env["TD_ACCOUNTS"] = ACCOUNTS_FILE
    env["TD_PREV"] = os.path.join(HERE, "accounts.prev.json")
    env["TD_LAYOUT_LOG"] = os.path.join(HERE, "layout-apply.log")
    env["TD_RCLONE"] = rclone_bin()
    env["TD_RCONF"] = RCLONE_CONF
    env["IMMICH_STORAGE"] = "/data/user/0/dev.homedroid/files/appdata/immich/storage"
    log_path = os.path.join(HERE, "apply-output.log")
    try:
        logf = open(log_path, "w", encoding="utf-8")
    except Exception as e:
        return 400, {"ok": False, "error": "Cannot open log: %s" % e}
    cmd = [sys.executable, script] + (["--plan"] if plan else [])
    try:
        p = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT, env=env)
    except Exception as e:
        try:
            logf.close()
        except Exception:
            pass
        return 400, {"ok": False, "error": "layout-apply did not start: %s" % e}
    logf.close()
    APPLY_JOB = {"proc": p, "log": log_path, "plan": plan}
    return 200, {"ok": True, "started": True, "plan": plan}


def handle_apply_status():
    job = APPLY_JOB
    proc = job.get("proc")
    if proc is None:
        return 200, {"running": False, "output": "", "ok": None}
    rc = proc.poll()
    running = rc is None
    out = ""
    try:
        with open(job["log"], "r", encoding="utf-8", errors="replace") as f:
            out = f.read()
    except Exception:
        out = ""
    if len(out) > 12000:
        out = out[:12000] + "\n..."
    ok = None if running else (rc == 0)
    return 200, {"running": running, "output": out, "ok": ok, "returncode": rc}


def _write_rclone_remote(remote, secret):
    """Create or replace a remote block in the live rclone.conf. Returns error or None."""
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
    # Remove any existing section for this remote.
    pattern = re.compile(r"(?ms)^\[%s\]\n.*?(?=^\[|\Z)" % re.escape(remote))
    text = pattern.sub("", text).rstrip() + "\n"
    block = (
        "[%s]\n"
        "type = teldrive\n"
        "api_host = %s\n"
        "api_key = %s\n"
    ) % (remote, TELDRIVE, secret)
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


def handle_create_remote(body):
    """Create a permanent API key and add a real rclone remote for one account."""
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
    err = _write_rclone_remote(remote, payload["secret"])
    if err:
        return 400, {"ok": False, "error": err}
    # Verify with rclone.
    try:
        p = subprocess.run(
            [rclone_bin(), "--config", RCLONE_CONF, "lsd", remote + ":"],
            capture_output=True, text=True, timeout=90,
        )
    except Exception as e:
        return 200, {"ok": True, "remote": remote, "verified": False,
                     "error": "rclone did not run: " + str(e)}
    out = (p.stdout or "").strip()
    errtxt = (p.stderr or "").strip()
    listing = [ln for ln in out.splitlines() if ln.strip()][:20]
    if p.returncode != 0:
        return 200, {"ok": False, "remote": remote, "verified": False,
                     "error": "rclone test failed: " + (errtxt[-300:] or "exit %d" % p.returncode)}
    return 200, {"ok": True, "remote": remote, "verified": True, "lines": listing,
                 "keyId": key_id}


# Encryption helpers using stdlib only (PBKDF2 + XOR)
import base64
import hashlib
import json
import os
import urllib.request
import urllib.error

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
    # New Supabase keys (sb_publishable_ / sb_secret_) are not JWTs.
    # Send them on the apikey header only, not as a Bearer token.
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

def handle_supabase_backup(body):
    url = (body.get("supabaseUrl") or "").rstrip("/")
    key = body.get("supabaseKey") or ""
    password = body.get("password") or ""
    if not url or not key or not password:
        return 400, {"ok": False, "error": "Supabase URL, API key, and password are required."}
    if len(password) < 6:
        return 400, {"ok": False, "error": "Password must be at least 6 characters."}
    # Read config file
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            config_text = f.read()
    except Exception as e:
        return 400, {"ok": False, "error": "Cannot read Teldrive config: %s" % e}
    # Encrypt
    salt_b64, cipher_b64 = _encrypt_blob(config_text, password)
    # Store in Supabase
    endpoint = url + "/rest/v1/teldrive_keys"
    payload = {
        "encrypted_data": cipher_b64,
        "salt": salt_b64,
    }
    code, resp = _supabase_request("POST", endpoint, key, payload)
    if code in (200, 201):
        return 200, {"ok": True, "message": "Keys backed up to Supabase."}
    return 400, {"ok": False, "error": "Supabase error %s: %s" % (code, resp)}

def handle_supabase_restore(body):
    url = (body.get("supabaseUrl") or "").rstrip("/")
    key = body.get("supabaseKey") or ""
    password = body.get("password") or ""
    if not url or not key or not password:
        return 400, {"ok": False, "error": "Supabase URL, API key, and password are required."}
    endpoint = url + "/rest/v1/teldrive_keys?select=encrypted_data,salt&order=created_at.desc&limit=1"
    code, resp = _supabase_request("GET", endpoint, key)
    if code != 200 or not isinstance(resp, list) or not resp:
        return 400, {"ok": False, "error": "Supabase error %s: %s" % (code, resp)}
    row = resp[0]
    try:
        plain = _decrypt_blob(row["salt"], row["encrypted_data"], password)
    except Exception as e:
        return 400, {"ok": False, "error": "Decryption failed (wrong password?): %s" % e}
    # Write to config file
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

import base64
import os
import secrets
import subprocess
import time

def config_exists():
    return os.path.isfile(CONFIG_FILE)

def teldrive_bin():
    candidates = [
        os.path.join(TD_HOME, ".local", "bin", "teldrive"),
        "/data/data/com.termux/files/home/.local/bin/teldrive",
        "teldrive",
    ]
    for c in candidates:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    # try which
    try:
        out = subprocess.check_output(["which", "teldrive"], stderr=subprocess.DEVNULL, text=True).strip()
        if out and os.path.isfile(out):
            return out
    except Exception:
        pass
    return None

def handle_first_run_setup(body):
    app_id = body.get("appId")
    app_hash = (body.get("appHash") or "").strip()
    db_url = (body.get("dbUrl") or "").strip()
    if not app_id or not app_hash or not db_url:
        return 400, {"ok": False, "error": "Telegram app ID, app hash, and database URL are required."}
    # Ensure Supabase pooler query params are present
    if "default_query_exec_mode" not in db_url:
        sep = "&" if "?" in db_url else "?"
        db_url = db_url + sep + "sslmode=require&default_query_exec_mode=simple_protocol"
    try:
        app_id = int(app_id)
    except Exception:
        return 400, {"ok": False, "error": "App ID must be a number."}
    if os.path.exists(CONFIG_FILE):
        return 400, {"ok": False, "error": "Config already exists. Delete it first for a fresh start."}
    os.makedirs(os.path.dirname(CONFIG_FILE), mode=0o700, exist_ok=True)
    signing_key = secrets.token_hex(32)
    data_key = base64.b64encode(os.urandom(32)).decode("ascii")
    enc_key = base64.b64encode(os.urandom(32)).decode("ascii")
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
""" % (db_url, app_id, app_hash, signing_key, data_key, enc_key)
    tmp = CONFIG_FILE + ".tmp-first"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(config_text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, CONFIG_FILE)
    except Exception as e:
        try:
            os.remove(tmp)
        except Exception:
            pass
        return 400, {"ok": False, "error": "Cannot write config: %s" % e}
    # Try to start teldrive (use proot for DNS, like the supervisor does)
    tb = teldrive_bin()
    if tb:
        proot_bin = None
        proot_candidates = [
            os.path.join(os.path.dirname(tb), "proot"),
            "/data/data/com.termux/files/usr/bin/proot",
            "/data/user/0/dev.homedroid/files/bin/proot",
            "/usr/bin/proot",
            "/system/bin/proot",
        ]
        for c in proot_candidates:
            if os.path.isfile(c) and os.access(c, os.X_OK):
                proot_bin = c
                break
        if proot_bin is None:
            try:
                out = subprocess.check_output(["which", "proot"], stderr=subprocess.DEVNULL, text=True).strip()
                if out and os.path.isfile(out):
                    proot_bin = out
            except Exception:
                pass
        resolv = "/data/data/com.termux/files/usr/etc/resolv.conf"
        try:
            if proot_bin and os.path.isfile(resolv):
                cmd = [proot_bin, "-b", resolv + ":/etc/resolv.conf", tb, "run", "--config", CONFIG_FILE]
            else:
                cmd = [tb, "run", "--config", CONFIG_FILE]
            subprocess.Popen(
                cmd,
                stdout=open(os.path.join(TD_HOME, "teldrive.log"), "a"),
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
            )
        except Exception as e:
            return 200, {"ok": True, "message": "Config created. Could not start Teldrive: %s. Start it manually." % e}
    else:
        return 200, {"ok": True, "message": "Config created. Teldrive binary not found. Install Teldrive, then start it manually."}
    # Wait up to 30s for teldrive to come up
    for _ in range(30):
        time.sleep(1)
        if teldrive_up():
            return 200, {"ok": True, "message": "Config created and Teldrive started."}
    return 200, {"ok": True, "message": "Config created. Teldrive is starting. Wait a moment, then refresh."}


def handle_logout():
    STATE["access_token"] = None
    STATE["user"] = None
    STATE["flow"] = None
    return 200, {"ok": True}


class Handler(BaseHTTPRequestHandler):
    server_version = "teldrive-wizard/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def _send(self, code, data, ctype="application/json"):
        if isinstance(data, (dict, list)):
            data = json.dumps(data).encode("utf-8")
        elif isinstance(data, str):
            data = data.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > 100000:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        path = self.path.split("?")[0]
        try:
            if path in ("/", "/index.html", "/wizard.html"):
                with open(os.path.join(HERE, "wizard.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8")
            if path == "/api/status":
                return self._send(200, handle_status())
            if path == "/api/apply-status":
                code, payload = handle_apply_status()
                return self._send(code, payload)
            if path == "/api/me":
                code, payload = handle_me()
                return self._send(code, payload)
            return self._send(404, {"ok": False, "error": "not found"})
        except Exception as e:
            return self._send(500, {"ok": False, "error": "server error: " + str(e)})

    def do_POST(self):
        path = self.path.split("?")[0]
        try:
            body = self._body()
            if path == "/api/layout":
                code, payload = handle_save_layout(body)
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
            elif path == "/api/cleanup":
                code, payload = handle_cleanup()
            elif path == "/api/apply-layout":
                code, payload = handle_start_apply(body)
            elif path == "/api/supabase/backup":
                code, payload = handle_supabase_backup(body)
            elif path == "/api/supabase/restore":
                code, payload = handle_supabase_restore(body)
            elif path == "/api/first-run":
                code, payload = handle_first_run_setup(body)
            elif path == "/api/logout":
                code, payload = handle_logout()
            else:
                code, payload = 404, {"ok": False, "error": "not found"}
            return self._send(code, payload)
        except Exception as e:
            return self._send(500, {"ok": False, "error": "server error: " + str(e)})


def main():
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    if len(sys.argv) > 1 and sys.argv[1] == "--check":
        print("accounts:", json.dumps(load_accounts()))
        print("teldriveUp:", teldrive_up())
        print("rclone:", rclone_bin(), os.path.isfile(rclone_bin()))
        print("config:", CONFIG_FILE, os.path.isfile(CONFIG_FILE))
        return 0
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    sys.stderr.write("wizard listening on http://%s:%d\n" % (HOST, PORT))
    srv.serve_forever()


if __name__ == "__main__":
    sys.exit(main())
