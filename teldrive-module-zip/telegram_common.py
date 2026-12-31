#!/usr/bin/env python3
"""Shared Telegram helpers: credentials, send, poll, rate limit, fallback."""
import os, json, re, time, ssl, subprocess, urllib.request, urllib.parse, urllib.error
import tempfile

TD_HOME = os.environ.get("TD_HOME", "/data/adb/teldrive-immich")
TD_STATE = os.environ.get("TD_STATE", os.path.join(TD_HOME, ".state"))
TD_CONFIG = os.environ.get("TD_CONFIG", os.path.join(TD_HOME, ".teldrive", "config.toml"))
CONF = os.path.join(TD_STATE, "telegram.conf")
FALLBACK = os.path.join(TD_STATE, "telegram-fallback.log")
RATE_FILE = os.path.join(TD_STATE, "alert-rate.json")
API = "https://api.telegram.org/bot%s/%s"
RATE_LIMIT_SEC = 600  # 10 minutes per event type


def load_creds():
    try:
        d = {}
        for line in open(CONF):
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                d[k.strip()] = v.strip()
        return d.get("bot_token"), d.get("chat_id")
    except Exception:
        return None, None


def _ssl_context():
    # Use the bundled CA bundle so HTTPS works on the phone.
    candidates = [
        os.path.join(TD_HOME, "usr", "etc", "ssl", "cacert.pem"),
        os.path.join(TD_HOME, "etc", "ssl", "cacert.pem"),
        "/etc/ssl/certs/ca-certificates.crt",
    ]
    for c in candidates:
        if os.path.isfile(c):
            try:
                return ssl.create_default_context(cafile=c)
            except Exception:
                pass
    return ssl.create_default_context()


def _request(method, token, params=None, timeout=15):
    url = API % (token, method)
    data = urllib.parse.urlencode(params or {}).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context()) as r:
        return json.loads(r.read().decode())


def send_message(text, reply_markup=None, parse_mode=None, return_message_id=False):
    token, chat_id = load_creds()
    if not token or not chat_id:
        _fallback(text)
        return False
    params = {"chat_id": chat_id, "text": text[:4096]}
    if reply_markup is not None:
        params["reply_markup"] = json.dumps(reply_markup)
    if parse_mode:
        params["parse_mode"] = parse_mode
    try:
        r = _request("sendMessage", token, params)
        if return_message_id:
            return (r.get("result") or {}).get("message_id") if r.get("ok") else None
        return bool(r.get("ok"))
    except Exception:
        _fallback(text)
        return False


def edit_message(message_id, text, reply_markup=None):
    token, chat_id = load_creds()
    if not token or not chat_id:
        return False
    params = {"chat_id": chat_id, "message_id": message_id, "text": text[:4096]}
    if reply_markup is not None:
        params["reply_markup"] = json.dumps(reply_markup)
    try:
        r = _request("editMessageText", token, params)
        return bool(r.get("ok"))
    except urllib.error.HTTPError as error:
        try:
            description = json.load(error).get("description", "").lower()
            return "message is not modified" in description
        except (OSError, ValueError, AttributeError):
            return False
    except Exception:
        return False


def menu_message(text, reply_markup=None, message_id=None, *, fresh=False):
    """Keep interactive results in the current bot message, or open a fresh menu."""
    _, chat_id = load_creds()
    if not chat_id:
        return None
    path = os.path.join(TD_STATE, "telegram-menu.json")
    current = None if fresh else message_id
    if current is None and not fresh:
        try:
            with open(path, encoding="utf-8") as handle:
                cached = json.load(handle)
            if cached.get("chat_id") == chat_id and type(cached.get("message_id")) is int:
                current = cached["message_id"]
        except (OSError, ValueError, AttributeError):
            pass
    keyboard = main_menu() if reply_markup is None else reply_markup
    if current and edit_message(current, text, reply_markup=keyboard):
        pass
    elif message_id is not None and not fresh:
        return None
    else:
        current = send_message(text, reply_markup=keyboard, return_message_id=True)
    if not current:
        return None
    try:
        fd, staging = tempfile.mkstemp(dir=TD_STATE)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump({"chat_id": chat_id, "message_id": current}, handle)
            os.replace(staging, path)
        finally:
            if os.path.exists(staging):
                os.unlink(staging)
    except OSError:
        pass
    return current


def delete_message(message_id):
    token, chat_id = load_creds()
    if not token or not chat_id:
        return False
    try:
        r = _request("deleteMessage", token, {"chat_id": chat_id, "message_id": message_id})
        return bool(r.get("ok"))
    except Exception:
        return False


def answer_callback(callback_query_id, text=None):
    token, _ = load_creds()
    if not token:
        return
    params = {"callback_query_id": callback_query_id}
    if text:
        params["text"] = text
    try:
        _request("answerCallbackQuery", token, params)
    except Exception:
        pass


def send_document(file_path, caption=None):
    token, chat_id = load_creds()
    if not token or not chat_id:
        return False
    if not os.path.isfile(file_path):
        return False
    boundary = "----tdboundary%d" % int(time.time() * 1000)
    parts = []
    # chat_id field
    parts.append(("--" + boundary + "\r\n"
                 "Content-Disposition: form-data; name=\"chat_id\"\r\n\r\n"
                 + str(chat_id) + "\r\n").encode())
    if caption:
        parts.append(("--" + boundary + "\r\n"
                     "Content-Disposition: form-data; name=\"caption\"\r\n\r\n"
                     + caption[:1024] + "\r\n").encode())
    # file field
    fname = os.path.basename(file_path)
    header = ("--" + boundary + "\r\n"
              "Content-Disposition: form-data; name=\"document\"; filename=\"%s\"\r\n"
              "Content-Type: application/octet-stream\r\n\r\n") % fname
    parts.append(header.encode())
    with open(file_path, "rb") as f:
        filedata = f.read()
    parts.append(filedata)
    parts.append(("\r\n--" + boundary + "--\r\n").encode())
    body = b"".join(parts)
    url = API % (token, "sendDocument")
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "multipart/form-data; boundary=" + boundary)
    try:
        with urllib.request.urlopen(req, timeout=60, context=_ssl_context()) as r:
            res = json.loads(r.read().decode())
            return bool(res.get("ok"))
    except Exception:
        return False


def get_updates(token, offset=None, timeout=25):
    params = {"timeout": timeout}
    if offset is not None:
        params["offset"] = offset
    try:
        r = _request("getUpdates", token, params, timeout=timeout + 5)
        return r.get("result", [])
    except Exception:
        return []


def _fallback(text):
    try:
        os.makedirs(TD_STATE, exist_ok=True)
        with open(FALLBACK, "a") as f:
            f.write("%s %s\n" % (time.strftime("%a %b %d %H:%M:%S"), text))
    except Exception:
        pass


def rate_ok(event_type):
    """Return True if this event type may be sent now (rate limit)."""
    try:
        d = json.load(open(RATE_FILE))
    except Exception:
        d = {}
    last = d.get(event_type, 0)
    if time.time() - last < RATE_LIMIT_SEC:
        return False
    d[event_type] = time.time()
    try:
        os.makedirs(TD_STATE, exist_ok=True)
        with open(RATE_FILE, "w") as f:
            json.dump(d, f)
    except Exception:
        pass
    return True


def is_silent_hours():
    h = time.localtime().tm_hour
    return h >= 23 or h < 7


def last_media_copy(state):
    try:
        with open(os.path.join(state, "immich-media-last-copy"), encoding="utf-8") as handle:
            return int(handle.read())
    except (OSError, ValueError):
        return None


def mover_sign_in_drives(state_dir):
    try:
        with open(os.path.join(state_dir, "mover-sign-in.json"), encoding="utf-8") as handle:
            status = json.load(handle)
        if time.time() - status["checked"] < 600:
            return [drive for drive in status["drives"] if isinstance(drive, str)]
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return []


def main_menu():
    return {"inline_keyboard": [
        [{"text": "Status", "callback_data": "status"},
         {"text": "Backups", "callback_data": "backup"}],
        [{"text": "Wizard access", "callback_data": "wizard"},
         {"text": "Updates", "callback_data": "updates"}],
        [{"text": "Unlock phone", "callback_data": "unlock"},
         {"text": "Tools", "callback_data": "tools"}],
    ]}


def tools_menu():
    return {"inline_keyboard": [
        [{"text": "Logs", "callback_data": "logs"},
         {"text": "Drives", "callback_data": "mounts"},
         {"text": "Mover", "callback_data": "mover"}],
        [{"text": "Encryption", "callback_data": "enc"},
         {"text": "Digest", "callback_data": "digest"},
         {"text": "Validate", "callback_data": "validate"}],
        [{"text": "Repair Immich", "callback_data": "repair"},
         {"text": "Restart Immich", "callback_data": "restart"}],
        [{"text": "Back", "callback_data": "menu"}],
    ]}


def logs_menu():
    # Sub-menu shown after tapping Logs: send the full log files or go back.
    return {"inline_keyboard": [
        [{"text": "SendLog", "callback_data": "sendlog"}],
        [{"text": "Back", "callback_data": "tools"}],
    ]}


def drives_menu():
    # Sub-menu shown after tapping Drives: account list or go back.
    return {"inline_keyboard": [
        [{"text": "Accounts", "callback_data": "accounts"},
         {"text": "Trash", "callback_data": "drive_trash"}],
        [{"text": "Back", "callback_data": "tools"}],
    ]}


TRASH_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)


def drive_trash(remote, binary, config):
    """Return the trash entries exposed by the configured rclone remote."""
    try:
        result = subprocess.run(
            [binary, "--config", config, "--retries", "1", "backend", "trash-list", remote + ":"],
            capture_output=True, timeout=15, check=True,
        )
        entries = json.loads(result.stdout)
        if entries is None:
            return []
        if not isinstance(entries, list):
            raise ValueError("Unexpected trash response.")
        return list({
            row["id"]: {"id": row["id"], "name": str(row.get("name") or row["id"]),
             "kind": "folder" if row.get("kind") == "folder" else "file"}
            for row in entries if isinstance(row, dict) and isinstance(row.get("id"), str)
            and TRASH_ID.fullmatch(row["id"])
        }.values())
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Could not read Teldrive Trash for " + remote + ".") from exc


def accounts_menu():
    # Shown after tapping Accounts: only Back to Drives.
    return {"inline_keyboard": [
        [{"text": "Back", "callback_data": "mounts"}],
    ]}


def back_main():
    return {"inline_keyboard": [[{"text": "Back", "callback_data": "menu"}]]}


def back_tools():
    return {"inline_keyboard": [[{"text": "Back to Tools", "callback_data": "tools"}]]}


# Upload encryption setting in config.toml ([uploads] encryption-required).
def _config_section_lines(path, section):
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except Exception:
        return []
    out, inside = [], False
    for ln in lines:
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            inside = (s == "[" + section + "]")
            continue
        if inside:
            out.append(s)
    return out


def config_has_encryption_key(path=TD_CONFIG):
    return any(ln.startswith("keys") and "=" in ln
               for ln in _config_section_lines(path, "encryption"))


def read_upload_encryption(path=TD_CONFIG):
    for ln in _config_section_lines(path, "uploads"):
        if re.match(r"^encryption-required\s*=", ln):
            return ln.split("=", 1)[1].split("#", 1)[0].strip().lower() == "true"
    return False


def set_upload_encryption(enabled, path=TD_CONFIG):
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines(True)
    except Exception as e:
        return "Cannot read Teldrive config: %s" % e
    new_line = "encryption-required = %s\n" % ("true" if enabled else "false")
    sec_start, sec_end = None, len(lines)
    for i, ln in enumerate(lines):
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            if sec_start is not None:
                sec_end = i
                break
            if s == "[uploads]":
                sec_start = i
    if sec_start is None:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        if lines and lines[-1].strip() != "":
            lines.append("\n")
        lines.append("[uploads]\n")
        lines.append(new_line)
    else:
        for i in range(sec_start + 1, sec_end):
            if re.match(r"^\s*encryption-required\s*=", lines[i]):
                lines[i] = new_line
                break
        else:
            lines.insert(sec_start + 1, new_line)
    tmp = path + ".tmp-enc"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("".join(lines))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception as e:
        try:
            os.remove(tmp)
        except Exception:
            pass
        return "Cannot write Teldrive config: %s" % e
    return None


WINDOW_FILE = os.path.join(TD_STATE, "wizard-open-until")
WIZARD_WINDOW_SEC = 1800


def open_wizard_window():
    # The wizard checks this file on every request. No file means closed.
    until = time.time() + WIZARD_WINDOW_SEC
    os.makedirs(TD_STATE, exist_ok=True)
    with open(WINDOW_FILE, "w") as f:
        f.write(str(int(until)))
    return until


def close_wizard_window():
    try:
        os.unlink(WINDOW_FILE)
    except FileNotFoundError:
        pass


def _tailscale_ip():
    # Try to find this phone's Tailscale IPv4 address so the wizard link
    # works from another device on the tailnet. Fall back to localhost.
    import socket, json as _json
    # 0. Homedroid's tailscaled local API (userspace mode has no interface).
    sock_candidates = [
        "/data/user/0/dev.homedroid/files/tailscale/tailscaled.sock",
        "/data/data/dev.homedroid/files/tailscale/tailscaled.sock",
    ]
    for sp in sock_candidates:
        if not os.path.exists(sp):
            continue
        try:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(5)
            s.connect(sp)
            s.sendall(b"GET /localapi/v0/status?peers=false HTTP/1.0\r\nHost: local-tailscaled.sock\r\n\r\n")
            data = b""
            while True:
                chunk = s.recv(4096)
                if not chunk:
                    break
                data += chunk
            s.close()
            text = data.decode("utf-8", "replace")
            body = text.split("\r\n\r\n", 1)[-1]
            j = _json.loads(body)
            ips = j.get("TailscaleIPs") or []
            for ip in ips:
                if isinstance(ip, str) and ip.startswith("100."):
                    return ip
            self = j.get("Self") or {}
            for ip in (self.get("TailscaleIPs") or []):
                if isinstance(ip, str) and ip.startswith("100."):
                    return ip
        except Exception:
            try:
                s.close()
            except Exception:
                pass
    # 1. tailscale CLI (with explicit socket for Homedroid)
    cli_cmds = ["tailscale", "/data/adb/teldrive-immich/bin/tailscale",
                "/data/user/0/dev.homedroid/files/bin/tailscale",
                "/data/data/dev.homedroid/files/bin/tailscale"]
    sock_args = []
    for sp in sock_candidates:
        if os.path.exists(sp):
            sock_args.append("--socket=%s" % sp)
    for cmd in cli_cmds:
        for extra in ([], sock_args):
            try:
                out = subprocess.run([cmd, "ip", "-4"] + extra, capture_output=True, text=True, timeout=5)
                if out.returncode == 0:
                    for line in out.stdout.splitlines():
                        line = line.strip()
                        if line:
                            return line
            except Exception:
                pass
    # 2. parse `ip -4 addr` for a tailscale interface or 100.x address
    try:
        out = subprocess.run(["ip", "-4", "addr"], capture_output=True, text=True, timeout=5)
        for line in out.stdout.splitlines():
            line = line.strip()
            if "tailscale" in line.lower() or "100." in line:
                parts = line.split()
                for i, p in enumerate(parts):
                    if p == "inet" and i + 1 < len(parts):
                        addr = parts[i + 1].split("/")[0]
                        if addr.startswith("100."):
                            return addr
    except Exception:
        pass
    return None


def wizard_url():
    # Auto-detect the phone's Tailscale IP first so no manual config is needed.
    ip = _tailscale_ip()
    if ip:
        return "http://%s:8091/" % ip
    # Fall back to a user-configured public URL (e.g. hostname).
    try:
        d = {}
        for line in open(CONF):
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                d[k.strip()] = v.strip()
        if d.get("wizard_url"):
            return d["wizard_url"]
    except Exception:
        pass
    return "http://127.0.0.1:8091/"
