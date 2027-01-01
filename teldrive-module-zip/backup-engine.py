#!/usr/bin/env python3
"""Backup and restore engine for the Teldrive + Immich module (phone, root).

Usage:
  backup-engine.py run [--date YYYYMMDD] [--dest DEST ...]
  backup-engine.py restore --from BOOTSTRAP.json [--with-immich]
  backup-engine.py list
  backup-engine.py status

A run builds one dated bundle:
  teldrive.sql.gz.enc   gzip pg_dump of the local teldrive DB (encrypted)
  immich.sql.gz.enc     gzip pg_dump of the local immich DB (encrypted)
  configs.tar.gz.enc    config.toml, accounts.json, rclone.conf, symlinks.json, info.json

Destinations (chosen by the user in wizard/bot):
  bot        send the encrypted files to the Telegram bot chat (parts <= 15 MiB).
             The small bootstrap file records the file ids and the decryption key.
  <remote>   rclone copy of the encrypted bundle to <remote>:backups/<date>/

The bootstrap file (backups/bootstrap/teldrive-bootstrap-<date>.json) is the
only file that must be kept outside the phone. It holds the Teldrive config
keys, the backup key, and the location of the Telegram parts. Without it the
Telegram copy cannot be read again.
"""
import argparse
import base64
import configparser
import contextlib
import fcntl
import glob
import gzip
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request

MODULE_DIR = os.path.dirname(os.path.abspath(__file__))
if MODULE_DIR not in sys.path:
    sys.path.insert(0, MODULE_DIR)

TD_HOME = os.environ.get("TD_HOME", "/data/adb/teldrive-immich")
TD_MODDIR = os.environ.get("TD_MODDIR", "/data/adb/modules/teldrive-immich")
TD_STATE = os.environ.get("TD_STATE", TD_HOME + "/.state")
TD_CONFIG = os.environ.get("TD_CONFIG", TD_HOME + "/.teldrive/config.toml")
TD_ACCOUNTS = os.environ.get("TD_ACCOUNTS", TD_HOME + "/accounts.json")
TD_RCONF = os.environ.get("TD_RCONF", TD_HOME + "/etc/rclone.conf")
TD_RCLONE = os.environ.get("TD_RCLONE") or os.path.join(TD_HOME, "bin", "rclone")

BACKUP_ROOT = os.path.join(TD_HOME, "backups")
BUNDLE_ROOT = os.path.join(BACKUP_ROOT, "bundles")
BOOTSTRAP_ROOT = os.path.join(BACKUP_ROOT, "bootstrap")
CONF_FILE = os.path.join(TD_STATE, "backup-config.json")
KEY_FILE = os.path.join(TD_STATE, "backup-bootstrap-key")
STATUS_FILE = os.path.join(TD_STATE, "backup-status.json")
LOG_FILE = os.path.join(TD_HOME, "backup.log")
WORK_ROOT = os.path.join(TD_HOME, ".tmp", "backup-work")
LOCK_FILE = os.path.join(TD_STATE, "backup-engine.lock")
IMMICH_PASS_FILE = os.path.join(TD_STATE, "immich_db_pass.txt")
STATE_PG_PASS = os.path.join(TD_STATE, "pg_pass.txt")
HOMEDROID_PG_IMAGE = "/data/user/0/dev.homedroid/files/images/immich-postgres"
PG_PORT = "5432"
BOT_PART_MAX = 15 * 1024 * 1024
OWNER_UID = 10276
MAGIC = b"TDB1"
FORMAT = "teldrive-backup-bootstrap/1"
BACKUP_ID_PATTERN = r"[0-9]{8}(?:-[0-9]{6}(?:-[1-9][0-9]*)?)?"
DRIVE_INDEX_VERSION = 1
DRIVE_INDEX_TABLES = ("users", "sessions", "api_keys", "bots", "channels", "files", "file_parts")
BACKUP_PREFERENCES = ("nightly", "hour", "keep", "destinations", "recovery_destinations", "immich", "online_db_url", "copy_generated")
ORIGINAL_FOLDERS = {"upload", "library", "profile"}
GENERATED_FOLDERS = {"thumbs", "encoded-video"}
DEFAULT_MEDIA_ROOT = "/data/user/0/dev.homedroid/files/appdata/immich/storage"


# ---------- small helpers ----------

def log(msg):
    line = "%s %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        if os.path.getsize(LOG_FILE) > 2097152:
            os.replace(LOG_FILE, LOG_FILE + ".old")
    except Exception:
        pass


def _read_id(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            v = f.read().strip()
            return v or None
    except Exception:
        return None


def _immich_password():
    pw = _read_id(IMMICH_PASS_FILE)
    if pw:
        return pw
    # Fall back to the saved proot command line on a fresh device.
    try:
        args = json.load(open(os.path.join(TD_STATE, "immich-proot-cmd.json")))
        for a in args or []:
            if isinstance(a, str) and a.startswith("DB_PASSWORD="):
                pw = a.split("=", 1)[1].strip()
                if pw:
                    try:
                        os.makedirs(TD_STATE, exist_ok=True)
                        with open(IMMICH_PASS_FILE, "w", encoding="utf-8") as f:
                            f.write(pw)
                        os.chmod(IMMICH_PASS_FILE, 0o600)
                    except Exception:
                        pass
                    return pw
    except Exception:
        pass
    return None


def _save_private_state(path, data):
    fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _running_immich_passwords():
    for pid in os.listdir("/proc"):
        if not pid.isdecimal():
            continue
        try:
            with open("/proc/%s/comm" % pid, "rb") as handle:
                process_name = handle.read().strip()
            with open("/proc/%s/cmdline" % pid, "rb") as handle:
                legacy_server = b"immich-server" in handle.read()
                if not legacy_server and process_name not in {b"immich", b"immich-api"}:
                    continue
            with open("/proc/%s/environ" % pid, "rb") as handle:
                entries = handle.read().split(b"\0")
            if not legacy_server and b"DB_DATABASE_NAME=immich" not in entries:
                continue
            candidate = next((entry.removeprefix(b"DB_PASSWORD=").decode()
                              for entry in entries if entry.startswith(b"DB_PASSWORD=")), "")
        except (OSError, UnicodeError):
            continue
        if candidate:
            yield candidate


def _restore_pg_password(psql):
    cached = _read_id(IMMICH_PASS_FILE)
    if cached and _psql(psql, "postgres", "postgres", cached,
                        sql="SELECT 1", timeout=10)[0] == 0:
        return cached
    checked = {cached}
    for candidate in _running_immich_passwords():
        if candidate in checked:
            continue
        checked.add(candidate)
        if _psql(psql, "postgres", "postgres", candidate, sql="SELECT 1", timeout=10)[0] == 0:
            os.makedirs(TD_STATE, mode=0o700, exist_ok=True)
            _save_private_state(IMMICH_PASS_FILE, candidate + "\n")
            return candidate
    raise RuntimeError("Could not authenticate to Homedroid PostgreSQL. Start Immich and retry the restore.")


def _media_root():
    v = os.environ.get("TD_STORAGE") or os.environ.get("IMMICH_STORAGE")
    if v:
        return v
    try:
        with open(os.path.join(TD_STATE, "media_root"), "r", encoding="utf-8") as f:
            v = f.read().strip()
            if v:
                return v
    except Exception:
        pass
    return DEFAULT_MEDIA_ROOT


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------- config and status ----------

def default_cfg():
    return {"nightly": False, "hour": 3, "keep": 0, "destinations": ["bot"], "immich": True}


def load_cfg():
    cfg = default_cfg()
    try:
        with open(CONF_FILE, "r", encoding="utf-8") as f:
            d = json.load(f) or {}
        cfg.update(d)
    except Exception:
        pass
    if not isinstance(cfg.get("destinations"), list):
        cfg["destinations"] = ["bot"]
    try:
        cfg["keep"] = min(60, max(0, int(cfg["keep"])))
        cfg["hour"] = min(23, max(0, int(cfg["hour"])))
    except Exception:
        cfg["keep"] = 0
        cfg["hour"] = 3
    return cfg


def save_cfg(cfg):
    os.makedirs(TD_STATE, exist_ok=True)
    tmp = CONF_FILE + ".tmp"
    fd = os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, CONF_FILE)


def load_status():
    st = {"running": False, "ok": None, "message": "", "last_run": 0,
          "last_date": "", "bootstrap": "", "bot_messages": {}}
    try:
        with open(STATUS_FILE, "r", encoding="utf-8") as f:
            st.update(json.load(f) or {})
    except Exception:
        pass
    return st


def save_status(**kw):
    st = load_status()
    st.update(kw)
    os.makedirs(TD_STATE, exist_ok=True)
    tmp = STATUS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=2)
    os.replace(tmp, STATUS_FILE)


# ---------- encryption (stdlib only) ----------

def _xor_stream(data, key, nonce):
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


CHUNK = 4 * 1024 * 1024


def _xor_chunk(chunk, key, nonce, off):
    n = len(chunk)
    ks = bytearray()
    ctr = off // 32
    while len(ks) < n:
        ks += hashlib.sha256(key + nonce + ctr.to_bytes(8, "big")).digest()
        ctr += 1
    ks = bytes(ks[:n])
    x = int.from_bytes(chunk, "big") ^ int.from_bytes(ks, "big")
    return x.to_bytes(n, "big")


def encrypt_file(src, dst, key):
    nonce = os.urandom(16)
    tmp = dst + ".cipher.tmp"
    h = hmac.new(key, MAGIC + nonce, hashlib.sha256)
    try:
        with open(src, "rb") as f, open(tmp, "wb") as out:
            off = 0
            while True:
                chunk = f.read(CHUNK)
                if not chunk:
                    break
                c = _xor_chunk(chunk, key, nonce, off)
                out.write(c)
                h.update(c)
                off += len(chunk)
        tag = h.digest()
        with open(dst, "wb") as f:
            f.write(MAGIC)
            f.write(nonce)
            f.write(tag)
            with open(tmp, "rb") as c:
                shutil.copyfileobj(c, f, CHUNK)
    finally:
        try:
            os.remove(tmp)
        except Exception:
            pass


def decrypt_file(src, dst, key):
    with open(src, "rb") as f:
        magic = f.read(4)
        if magic != MAGIC:
            raise ValueError("not an encrypted backup file")
        nonce = f.read(16)
        tag = f.read(32)
        if len(nonce) != 16 or len(tag) != 32:
            raise ValueError("not an encrypted backup file")
        tmp = dst + ".plain.tmp"
        h = hmac.new(key, MAGIC + nonce, hashlib.sha256)
        try:
            with open(tmp, "wb") as out:
                off = 0
                while True:
                    chunk = f.read(CHUNK)
                    if not chunk:
                        break
                    h.update(chunk)
                    plain = _xor_chunk(chunk, key, nonce, off)
                    out.write(plain)
                    off += len(chunk)
            if not hmac.compare_digest(tag, h.digest()):
                raise ValueError("wrong key or corrupt backup file")
            os.replace(tmp, dst)
        finally:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass


def get_key():
    try:
        with open(KEY_FILE, "r", encoding="utf-8") as f:
            k = f.read().strip()
            if k:
                raw = base64.b64decode(k)
                if len(raw) == 32:
                    return raw
    except Exception:
        pass
    os.makedirs(TD_STATE, exist_ok=True)
    raw = os.urandom(32)
    fd = os.open(KEY_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(base64.b64encode(raw).decode("ascii"))
    return raw


# ---------- Telegram bot API (bootstrap channel) ----------

def _ssl_ctx():
    for c in (os.path.join(TD_HOME, "usr", "etc", "ssl", "cacert.pem"),
              os.path.join(TD_MODDIR, "cacert.pem"),
              "/etc/ssl/certs/ca-certificates.crt"):
        if os.path.isfile(c):
            try:
                return ssl.create_default_context(cafile=c)
            except Exception:
                pass
    return ssl.create_default_context()


def load_bot_settings():
    d = {}
    try:
        with open(os.path.join(TD_STATE, "telegram.conf"), "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    d[k.strip()] = v.strip()
    except Exception:
        pass
    return d


def load_bot_creds():
    settings = load_bot_settings()
    return settings.get("bot_token"), settings.get("chat_id")


def _bot_call(token, method, params=None, timeout=30):
    data = urllib.parse.urlencode(params or {}).encode("utf-8")
    req = urllib.request.Request("https://api.telegram.org/bot%s/%s" % (token, method),
                                 data=data, method="POST")
    with urllib.request.urlopen(req, timeout=timeout, context=_ssl_ctx()) as r:
        res = json.loads(r.read().decode("utf-8"))
    if not res.get("ok"):
        raise RuntimeError("Telegram %s failed: %s" % (method, res.get("description")))
    return res


def bot_send_document(token, chat_id, path, caption):
    boundary = "----tdbkp%d" % int(time.time() * 1000)
    parts = []
    parts.append(("--%s\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n%s\r\n"
                  % (boundary, chat_id)).encode("utf-8"))
    if caption:
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n%s\r\n"
                      % (boundary, caption[:1024])).encode("utf-8"))
    fname = os.path.basename(path)
    parts.append(("--%s\r\nContent-Disposition: form-data; name=\"document\"; filename=\"%s\"\r\n"
                  "Content-Type: application/octet-stream\r\n\r\n" % (boundary, fname)).encode("utf-8"))
    with open(path, "rb") as f:
        parts.append(f.read())
    parts.append(("\r\n--%s--\r\n" % boundary).encode("utf-8"))
    body = b"".join(parts)
    req = urllib.request.Request("https://api.telegram.org/bot%s/sendDocument" % token,
                                 data=body, method="POST")
    req.add_header("Content-Type", "multipart/form-data; boundary=" + boundary)
    with urllib.request.urlopen(req, timeout=180, context=_ssl_ctx()) as r:
        res = json.loads(r.read().decode("utf-8"))
    if not res.get("ok"):
        raise RuntimeError("sendDocument failed: %s" % res.get("description"))
    result = res.get("result") or {}
    doc = result.get("document") or {}
    return {"message_id": result.get("message_id"), "file_id": doc.get("file_id"),
            "size": doc.get("file_size")}


def bot_get_file(token, file_id):
    res = _bot_call(token, "getFile", {"file_id": file_id}, timeout=60)
    fp = (res.get("result") or {}).get("file_path")
    if not fp:
        raise RuntimeError("getFile returned no path")
    req = urllib.request.Request("https://api.telegram.org/file/bot%s/%s" % (token, fp))
    with urllib.request.urlopen(req, timeout=300, context=_ssl_ctx()) as r:
        return r.read()


def _bot_bootstrap_reference(token, chat_id):
    bot_id = token.split(":", 1)[0]
    return os.path.join(TD_STATE, "bot-bootstrap-%s-%s.json" % (int(bot_id), int(chat_id)))


def pinned_bootstrap(token, chat_id):
    try:
        with open(_bot_bootstrap_reference(token, chat_id), encoding="utf-8") as handle:
            saved = json.load(handle)
        if isinstance(saved, dict) and saved.get("file_id"):
            blob = bot_get_file(token, saved["file_id"])
            if blob.startswith(MAGIC):
                return blob
    except (OSError, RuntimeError, TypeError, ValueError):
        pass
    chat = _bot_call(token, "getChat", {"chat_id": chat_id}).get("result") or {}
    pinned = chat.get("pinned_message") or {}
    document = pinned.get("document") or {}
    name = document.get("file_name") or ""
    if not name.startswith("teldrive-bootstrap-") or not name.endswith(".enc") or not document.get("file_id"):
        raise RuntimeError("The bot chat has no pinned encrypted Teldrive bootstrap.")
    blob = bot_get_file(token, document["file_id"])
    if not blob.startswith(MAGIC):
        raise RuntimeError("The pinned file is not an encrypted Teldrive bootstrap.")
    return blob


# ---------- Postgres helpers ----------

def _pg_tool(name):
    chroot = shutil.which("chroot")
    if chroot:
        tools = glob.glob(os.path.join(HOMEDROID_PG_IMAGE, "usr/lib/postgresql/[0-9]*/bin", name))
        if tools:
            tool = max(tools, key=lambda path: int(os.path.basename(os.path.dirname(os.path.dirname(path)))))
            return [chroot, HOMEDROID_PG_IMAGE, "/" + os.path.relpath(tool, HOMEDROID_PG_IMAGE)]
    cands = [os.path.join(TD_HOME, "usr", "bin", name),
             "/usr/bin/" + name, "/system/bin/" + name]
    for c in cands:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return [c]
    tool = shutil.which(name)
    if tool and not tool.startswith("/data/data/com.termux/"):
        return [tool]
    return None


def _pg_env(pw):
    env = dict(os.environ)
    env["PGPASSWORD"] = pw or ""
    return env


def parse_db_url(cfg_text):
    m = re.search(r'^\s*url\s*=\s*"([^"]+)"', cfg_text or "", re.M)
    if not m:
        return None
    u = urllib.parse.urlparse(m.group(1))
    return {
        "user": u.username or "",
        "password": urllib.parse.unquote(u.password or ""),
        "host": u.hostname or "",
        "port": u.port or 0,
        "db": (u.path or "/").lstrip("/"),
    }


def dump_db(dbname, user, pw, out_path):
    pg = _pg_tool("pg_dump")
    if not pg:
        raise RuntimeError("pg_dump not found")
    cmd = pg + ["-h", "127.0.0.1", "-p", PG_PORT, "-U", user, "-d", dbname,
           "--clean", "--if-exists"]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         env=_pg_env(pw))
    try:
        with gzip.open(out_path, "wb") as gz:
            shutil.copyfileobj(p.stdout, gz, 1024 * 1024)
    finally:
        try:
            p.stdout.close()
        except Exception:
            pass
    err = p.stderr.read().decode("utf-8", "replace")
    rc = p.wait()
    if rc != 0:
        raise RuntimeError("pg_dump %s failed: %s" % (dbname, err.strip()[-300:]))


def _psql(psql, dbname, user, pw, sql=None, stdin_data=None, timeout=3600):
    cmd = psql + ["-X", "-w", "-h", "127.0.0.1", "-p", PG_PORT, "-U", user, "-d", dbname,
           "-v", "ON_ERROR_STOP=1"]
    if sql is not None:
        cmd += ["-Atc", sql]
    else:
        cmd += ["--single-transaction"]
    if stdin_data is None and sql is not None:
        try:
            result = subprocess.run(cmd, capture_output=True, timeout=timeout, env=_pg_env(pw),
                                    encoding="utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            return 1, "", "PostgreSQL command timed out."
        return result.returncode, result.stdout, result.stderr
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE if stdin_data is not None else None,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_pg_env(pw))
    if stdin_data is not None:
        try:
            shutil.copyfileobj(stdin_data, p.stdin, 1024 * 1024)
        except (BrokenPipeError, ConnectionResetError):
            # psql stopped early (SQL error). Keep its stderr as the real cause.
            pass
        finally:
            try:
                p.stdin.close()
            except Exception:
                pass
    out = p.stdout.read()
    err = p.stderr.read()
    rc = p.wait()
    return rc, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def _wait_pg(attempts=30):
    pg = _pg_tool("pg_isready")
    if not pg:
        return True
    for _ in range(attempts):
        try:
            p = subprocess.run(pg + ["-h", "127.0.0.1", "-p", PG_PORT],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
            if p.returncode == 0:
                return True
        except Exception:
            pass
        time.sleep(2)
    return False


def _homedroid_pg_paths(image=None):
    image = image or HOMEDROID_PG_IMAGE
    data = os.path.join(os.path.dirname(os.path.dirname(image)), "appdata", "immich", "postgres")
    unix_socket = os.path.join(image, "run", "postgresql", ".s.PGSQL." + PG_PORT)
    return image, data, unix_socket


def _homedroid_pg_listener_error(unix_socket):
    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(1)
        try:
            probe.connect(unix_socket)
        except (FileNotFoundError, ConnectionRefusedError):
            pass
        except OSError:
            return "Could not check Homedroid's PostgreSQL socket. Check the Immich startup log before moving any lock files."
        else:
            return "Homedroid's PostgreSQL socket responds. Leave its locks in place and check the Immich startup log."

    try:
        with socket.create_connection(("127.0.0.1", int(PG_PORT)), timeout=1):
            return (f"TCP port {PG_PORT} accepts connections but Homedroid PostgreSQL is not ready. "
                    "Check which service owns the port before moving any PostgreSQL lock files.")
    except ConnectionRefusedError:
        pass
    except OSError:
        return (f"Could not determine whether TCP port {PG_PORT} is occupied. "
                "Check the Immich startup log before moving any PostgreSQL lock files.")


def homedroid_pg_startup_error(image=None):
    image, data, unix_socket = _homedroid_pg_paths(image)
    if not os.path.isdir(image) or not os.path.isdir(data):
        return "Install and start Immich in Homedroid. Its PostgreSQL image or data directory is unavailable."
    listener = _homedroid_pg_listener_error(unix_socket)
    if listener:
        return listener
    stale = []
    for path in (os.path.join(data, "postmaster.pid"), unix_socket + ".lock"):
        try:
            with open(path, encoding="utf-8") as handle:
                pid = abs(int(handle.readline(64).strip()))
            if not pid:
                continue
        except (OSError, ValueError):
            continue
        try:
            with open("/proc/%d/comm" % pid, encoding="utf-8") as handle:
                name = handle.read().strip()
        except FileNotFoundError:
            name = ""
        except OSError:
            continue
        if name in ("postgres", "postmaster"):
            return "A PostgreSQL process still owns a startup lock. Wait for Homedroid or check the Immich startup log."
        stale.append(os.path.basename(path))
    if stale:
        return ("Homedroid PostgreSQL is not ready. Possible stale startup files: "
                + ", ".join(stale) + ". Stop Immich and force-stop Homedroid before running "
                "the offline PostgreSQL lock repair.")
    return "Start Immich in Homedroid and wait for PostgreSQL, then try again."


def _homedroid_force_stopped():
    result = subprocess.run(["dumpsys", "package", "dev.homedroid"], capture_output=True,
                            text=True, timeout=10)
    return result.returncode == 0 and bool(re.search(
        r"(?m)^\s*User 0:.*\binstalled=true\b.*\bstopped=true\b", result.stdout))


def _postgres_process_present():
    for pid in os.listdir("/proc"):
        if not pid.isdecimal():
            continue
        try:
            with open(f"/proc/{pid}/comm", "rb") as handle:
                if handle.read().strip() in {b"postgres", b"postmaster"}:
                    return True
        except FileNotFoundError:
            continue
    return False


def repair_homedroid_pg_locks(image=None):
    """Preserve startup locks only with Homedroid stopped and PostgreSQL offline."""
    image, data, unix_socket = _homedroid_pg_paths(image)
    if not os.path.isfile(os.path.join(data, "PG_VERSION")) or not os.path.isdir(image):
        raise RuntimeError("The Homedroid PostgreSQL cluster could not be identified.")

    def require_offline():
        if not _homedroid_force_stopped():
            raise RuntimeError("Force-stop Homedroid in Android Settings before offline lock repair.")
        listener = _homedroid_pg_listener_error(unix_socket)
        if listener:
            raise RuntimeError(listener)
        if _postgres_process_present():
            raise RuntimeError("A PostgreSQL process is still running. All startup locks were left in place.")

    require_offline()
    candidates = []
    for path in (os.path.join(data, "postmaster.pid"), unix_socket + ".lock"):
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError("A PostgreSQL startup lock is not a regular file. Check it manually.")
        with open(path, encoding="utf-8") as handle:
            claimed_pid = handle.readline(64).strip()
            claimed_data = handle.readline(4096).strip()
        # Homedroid records the bound data directory as seen inside its PostgreSQL image.
        if (not re.fullmatch(r"-?[1-9][0-9]*", claimed_pid)
                or not claimed_data or (claimed_data != "/var/lib/postgresql/data"
                                        and os.path.realpath(claimed_data) != os.path.realpath(data))):
            raise RuntimeError("A startup lock could not be matched to the Homedroid PostgreSQL cluster.")
        candidates.append((path, info))

    preserved = []
    for path, info in candidates:
        require_offline()
        current = os.lstat(path)
        if (current.st_dev, current.st_ino, current.st_mtime_ns, current.st_size) != (
                info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size):
            raise RuntimeError("A startup lock changed during inspection. Keep Homedroid stopped and inspect it again.")
        backup = tempfile.mkdtemp(prefix=".teldrive-preserved-pg-lock-", dir=os.path.dirname(path))
        target = os.path.join(backup, os.path.basename(path))
        os.rename(path, target)
        preserved.append(target)
        print("Preserved PostgreSQL startup lock at " + target, flush=True)
    return preserved

def _ident(name, what):
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name or ""):
        raise RuntimeError("bad %s name in config: %r" % (what, name))
    return name


def _sql_lit(s):
    return "'" + (s or "").replace("'", "''") + "'"


# ---------- build bundle ----------

def build_symlink_manifest():
    root = os.path.join(_media_root(), "upload")
    items = []
    if os.path.isdir(root):
        for dirpath, dirnames, filenames in os.walk(root):
            for name in filenames + dirnames:
                p = os.path.join(dirpath, name)
                if os.path.islink(p):
                    try:
                        items.append({"rel": os.path.relpath(p, root), "target": os.readlink(p)})
                    except Exception:
                        pass
    return items


def build_bundle(date, cfg, logfn):
    work = os.path.join(WORK_ROOT, date)
    shutil.rmtree(work, ignore_errors=True)
    os.makedirs(work, exist_ok=True)
    key = get_key()
    info = {"date": date, "created": int(time.time())}
    try:
        with open(os.path.join(TD_STATE, "immich-media-copies.json"), encoding="utf-8") as handle:
            copies = json.load(handle)
        if isinstance(copies, dict):
            info["media_copies"] = copies
    except (OSError, ValueError):
        pass
    files = {}

    try:
        with open(TD_CONFIG, "r", encoding="utf-8") as f:
            cfg_text = f.read()
    except Exception as e:
        raise RuntimeError("cannot read Teldrive config: %s" % e)

    db = parse_db_url(cfg_text) or {}
    td_pass = db.get("password") or _read_id(STATE_PG_PASS)
    if td_pass:
        logfn("dumping teldrive database...")
        raw = os.path.join(work, "teldrive.sql.gz")
        dump_db("teldrive", "teldrive", td_pass, raw)
        enc = os.path.join(work, "teldrive.sql.gz.enc")
        encrypt_file(raw, enc, key)
        os.remove(raw)
        files["teldrive.sql.gz.enc"] = os.path.getsize(enc)
        info["teldrive"] = True
    else:
        logfn("WARN no teldrive database password; skipping teldrive dump")
        info["teldrive"] = False

    imm_pw = _immich_password()
    if imm_pw and cfg.get("immich", True):
        logfn("dumping immich database...")
        raw = os.path.join(work, "immich.sql.gz")
        dump_db("immich", "postgres", imm_pw, raw)
        enc = os.path.join(work, "immich.sql.gz.enc")
        encrypt_file(raw, enc, key)
        os.remove(raw)
        files["immich.sql.gz.enc"] = os.path.getsize(enc)
        info["immich"] = True
    else:
        logfn("immich database dump skipped (no password file or disabled)")
        info["immich"] = False

    cfg_items = {}
    for name, path in (("config.toml", TD_CONFIG), ("accounts.json", TD_ACCOUNTS),
                       ("rclone.conf", TD_RCONF)):
        try:
            with open(path, "rb") as f:
                cfg_items[name] = f.read()
        except Exception as e:
            logfn("WARN cannot read %s: %s" % (name, e))
    manifest = build_symlink_manifest()
    info["symlinks"] = len(manifest)
    cfg_items["symlinks.json"] = json.dumps(manifest).encode("utf-8")
    cfg_items["info.json"] = json.dumps(info).encode("utf-8")
    saved = load_cfg()
    cfg_items["backup-preferences.json"] = json.dumps(
        {name: saved[name] for name in BACKUP_PREFERENCES if name in saved}
    ).encode("utf-8")
    cfg_items["mover-settings.json"] = json.dumps(mover_settings()).encode("utf-8")
    catalog_data = export_catalog_data()
    if catalog_data is not None:
        cfg_items["media-catalog.json"] = json.dumps(catalog_data).encode("utf-8")
    elif os.path.isfile(os.path.join(TD_STATE, "media-catalog.sqlite")):
        logfn("WARN cannot export the media read catalog")

    raw = os.path.join(work, "configs.tar.gz")
    with tarfile.open(raw, "w:gz") as tf:
        for name, data in cfg_items.items():
            ti = tarfile.TarInfo(name=name)
            ti.size = len(data)
            ti.mtime = int(time.time())
            ti.mode = 0o600
            tf.addfile(ti, io.BytesIO(data))
    enc = os.path.join(work, "configs.tar.gz.enc")
    encrypt_file(raw, enc, key)
    os.remove(raw)
    files["configs.tar.gz.enc"] = os.path.getsize(enc)

    bdir = os.path.join(BUNDLE_ROOT, date)
    os.makedirs(bdir, exist_ok=True)
    for n in list(files):
        shutil.move(os.path.join(work, n), os.path.join(bdir, n))
    with open(os.path.join(bdir, "manifest.json"), "w", encoding="utf-8") as f:
        json.dump({"date": date, "files": files, "info": info}, f, indent=2)
    shutil.rmtree(work, ignore_errors=True)
    logfn("bundle built: %d file(s), %d symlink(s)" % (len(files), info["symlinks"]))
    return bdir, files, info


# ---------- upload destinations ----------

def split_file(src, prefix, size):
    parts = []
    with open(src, "rb") as f:
        i = 0
        while True:
            chunk = f.read(size)
            if not chunk:
                break
            p = "%s.part%02d" % (prefix, i)
            with open(p, "wb") as o:
                o.write(chunk)
            parts.append(p)
            i += 1
    return parts


def upload_bot(date, bdir, files, logfn):
    token, chat_id = load_bot_creds()
    if not token or not chat_id:
        logfn("WARN bot is not configured; cannot send the bundle to Telegram")
        return None
    part_root = os.path.join(WORK_ROOT, "parts-" + date)
    shutil.rmtree(part_root, ignore_errors=True)
    os.makedirs(part_root, exist_ok=True)
    meta = []
    msg_ids = []
    try:
        for name in sorted(files):
            src = os.path.join(bdir, name)
            sha = _sha256_file(src)
            parts = split_file(src, os.path.join(part_root, name), BOT_PART_MAX)
            logfn("uploading %s to Telegram (%d part(s))..." % (name, len(parts)))
            for idx, p in enumerate(parts):
                caption = "Teldrive backup %s: %s part %d/%d" % (date, name, idx + 1, len(parts))
                res = bot_send_document(token, chat_id, p, caption)
                if not res.get("file_id"):
                    raise RuntimeError("Telegram did not return a file id for %s" % name)
                meta.append({"name": name,
                             "part": "%s.part%02d" % (name, idx),
                             "file_id": res["file_id"],
                             "size": os.path.getsize(p),
                             "sha256": sha})
                if res.get("message_id"):
                    msg_ids.append(res["message_id"])
        return {"parts": meta, "message_ids": msg_ids}
    finally:
        shutil.rmtree(part_root, ignore_errors=True)


def upload_bootstrap_rclone(boot, remote, logfn):
    rclone = TD_RCLONE if os.path.isfile(TD_RCLONE) else (shutil.which("rclone") or "rclone")
    cmd = [rclone, "--config", TD_RCONF, "copyto", boot, "%s:backups/bootstrap.enc" % remote]
    logfn("uploading encrypted bootstrap to %s ..." % remote)
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=300)
    if p.returncode != 0:
        raise RuntimeError("rclone copyto bootstrap to %s failed: %s"
                           % (remote, (p.stderr or b"").decode("utf-8", "replace").strip()[-200:]))
    logfn("bootstrap uploaded to %s" % remote)

def upload_rclone(date, bdir, remote, files, logfn):
    rclone = TD_RCLONE if os.path.isfile(TD_RCLONE) else (shutil.which("rclone") or "rclone")
    cmd = [rclone, "--config", TD_RCONF, "copy", bdir, "%s:backups/%s/" % (remote, date)]
    for name in files:
        cmd.extend(("--include", "/" + name))
    logfn("uploading bundle to %s:backups/%s/ ..." % (remote, date))
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=3600)
    if p.returncode != 0:
        raise RuntimeError("rclone copy to %s failed: %s"
                           % (remote, (p.stderr or b"").decode("utf-8", "replace").strip()[-300:]))
    logfn("uploaded bundle to %s:backups/%s/" % (remote, date))


def export_drive_index(date, cfg_text, remote, files):
    """Export only the selected account's backup path and access records."""
    config = tomllib.loads(cfg_text)
    schema = _ident(config.get("database", {}).get("schema", "teldrive"), "schema")
    db = parse_db_url(cfg_text) or {}
    if db.get("host") not in {"127.0.0.1", "localhost"}:
        raise RuntimeError("The drive recovery index requires local Teldrive PostgreSQL.")
    rconf = configparser.ConfigParser(interpolation=None)
    rconf.read(TD_RCONF, encoding="utf-8")
    if remote not in rconf or rconf[remote].get("type") != "teldrive":
        return None
    api_key = rconf[remote].get("api_key", "")
    if not api_key:
        raise RuntimeError("The selected drive has no Teldrive API key.")
    # Match the rclone credential to its account without putting it into SQL.
    key_hash = hashlib.sha256(api_key.encode()).hexdigest()
    sql = f"""
    WITH selected_key AS (
        SELECT * FROM {schema}.api_keys
        WHERE secret_hash = decode('{key_hash}', 'hex') AND revoked_at IS NULL
          AND (expires_at IS NULL OR expires_at > now())
    ), folders AS (
        SELECT d.* FROM {schema}.files r
        JOIN selected_key k ON k.user_id = r.user_id
        JOIN {schema}.files d ON d.parent_id = r.id AND d.user_id = r.user_id
        WHERE r.parent_id IS NULL AND r.name = 'backups' AND d.name = {_sql_lit(date)}
          AND r.kind = 'folder' AND d.kind = 'folder'
          AND r.status = 'active' AND d.status = 'active'
    ), bundle AS (
        SELECT f.* FROM {schema}.files f JOIN folders d ON f.parent_id = d.id AND f.user_id = d.user_id
        WHERE f.kind = 'file' AND f.status = 'active'
          AND f.name IN ({", ".join(_sql_lit(name) for name in files)})
    ), index_files AS (
        SELECT r.* FROM {schema}.files r WHERE r.id IN (SELECT parent_id FROM folders)
        UNION ALL SELECT * FROM folders
        UNION ALL SELECT * FROM bundle
    ), parts AS (
        SELECT p.* FROM {schema}.file_parts p JOIN bundle f ON f.id = p.file_id
    ), latest_session AS (
        SELECT s.* FROM {schema}.sessions s JOIN selected_key k USING (user_id)
        WHERE s.revoked_at IS NULL ORDER BY s.created_at DESC LIMIT 1
    )
    SELECT json_build_object(
        'users', (SELECT json_agg(u) FROM {schema}.users u JOIN selected_key k USING (user_id)),
        'sessions', (SELECT json_agg(s) FROM latest_session s),
        'api_keys', (SELECT json_agg(k) FROM selected_key k),
        'bots', (SELECT json_agg(b) FROM {schema}.bots b JOIN selected_key k USING (user_id) WHERE b.enabled),
        'channels', (SELECT json_agg(c) FROM {schema}.channels c JOIN selected_key k USING (user_id)
                     WHERE c.channel_id IN (SELECT channel_id FROM parts)),
        'files', (SELECT json_agg(f) FROM index_files f),
        'file_parts', (SELECT json_agg(p) FROM parts p)
    );
    """
    psql = _pg_tool("psql")
    password = db.get("password") or _read_id(STATE_PG_PASS)
    if not psql or not password:
        raise RuntimeError("Teldrive PostgreSQL credentials are unavailable.")
    rc, output, _ = _psql(psql, db["db"], db["user"], password, sql=sql)
    if rc:
        raise RuntimeError("Could not read the Teldrive backup index.")
    rows = json.loads(output)
    found = {row["name"]: row for row in rows["files"] or [] if row["kind"] == "file"}
    part_ids = {row["file_id"] for row in rows["file_parts"] or []}
    if (set(found) != set(files) or not rows["api_keys"]
            or any(row["size"] != files[name] or row["id"] not in part_ids for name, row in found.items())):
        raise RuntimeError("The small drive index does not cover every backup file.")
    if not rows["sessions"] and not rows["bots"]:
        raise RuntimeError("The backup drive has no saved Telegram session or storage bot.")
    return {"version": DRIVE_INDEX_VERSION, "api_key": api_key,
            "rows": {table: rows.get(table) or [] for table in DRIVE_INDEX_TABLES}}


def write_bootstrap(date, key, cfg_text, bot_info, files, cfg, drive_indexes=None, media_copies=None):
    os.makedirs(BOOTSTRAP_ROOT, exist_ok=True)
    settings = load_bot_settings()
    parts = (bot_info or {}).get("parts", [])
    boot = {
        "format": FORMAT,
        "date": date,
        "created": int(time.time()),
        "key": base64.b64encode(key).decode("ascii"),
        "teldrive_config_toml": cfg_text,
        "bot": {"token": settings.get("bot_token", ""), "chat_id": settings.get("chat_id", "")},
        "parts": parts,
        "files": files,
        "destinations": cfg.get("destinations", []),
    }
    if drive_indexes:
        boot["drive_indexes"] = drive_indexes
    if media_copies:
        boot["media_copies"] = media_copies
    if settings.get("digest_hour", "").isdigit():
        boot["bot"]["digest_hour"] = int(settings["digest_hour"])
    password = _bootstrap_password()
    if (drive_indexes or cfg.get("destinations")) and not password:
        raise RuntimeError("Set a bootstrap password before writing an off-phone recovery file.")
    suffix = ".enc" if password else ".json"
    p = os.path.join(BOOTSTRAP_ROOT, "teldrive-bootstrap-%s%s" % (date, suffix))
    fd = os.open(p + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    raw = json.dumps(boot, separators=(",", ":")).encode("utf-8")
    with os.fdopen(fd, "wb") as f:
        f.write(_encrypt_bytes(raw, password) if password else raw)
    os.replace(p + ".tmp", p)
    return p


def publish_local_recovery_file(path):
    root = os.path.dirname(path)
    latest = os.path.join(root, "latest" + os.path.splitext(path)[1])
    fd, staging = tempfile.mkstemp(dir=root)
    try:
        with os.fdopen(fd, "wb") as target, open(path, "rb") as source:
            shutil.copyfileobj(source, target)
        os.replace(staging, latest)
    finally:
        if os.path.exists(staging):
            os.unlink(staging)
    saved = sorted((os.path.join(root, name) for name in os.listdir(root)
                    if name.startswith("teldrive-bootstrap-")), key=os.path.getmtime, reverse=True)
    for old in saved[5:]:
        if old != path:
            try:
                os.unlink(old)
            except OSError:
                pass


def allocate_backup_id(requested):
    def exists(value):
        return (os.path.lexists(os.path.join(BUNDLE_ROOT, value))
                or any(os.path.lexists(os.path.join(BOOTSTRAP_ROOT, "teldrive-bootstrap-" + value + ext))
                       for ext in (".enc", ".json")))

    if requested:
        if not re.fullmatch(BACKUP_ID_PATTERN, requested) or exists(requested):
            raise RuntimeError("The requested backup ID is invalid or already exists.")
        return requested
    stamp = time.strftime("%Y%m%d-%H%M%S")
    candidate = stamp
    number = 2
    while exists(candidate):
        candidate = f"{stamp}-{number}"
        number += 1
    return candidate


def _bootstrap_password():
    pw = os.environ.get("BOOTSTRAP_PASSWORD")
    if pw:
        return pw.strip() or None
    return _read_id(os.path.join(TD_STATE, "bootstrap-pass.txt"))


def _derive_key(password):
    return hashlib.sha256((password or "").encode("utf-8")).digest()


def _encrypt_bytes(data, password):
    key = _derive_key(password)
    nonce = os.urandom(16)
    cipher = _xor_stream(data, key, nonce)
    tag = hmac.new(key, MAGIC + nonce + cipher, hashlib.sha256).digest()
    return MAGIC + nonce + tag + cipher


def _decrypt_bytes(blob, password):
    if len(blob) < 52 or blob[:4] != MAGIC:
        raise ValueError("not an encrypted bootstrap")
    key = _derive_key(password)
    nonce = blob[4:20]
    tag = blob[20:52]
    cipher = blob[52:]
    want = hmac.new(key, MAGIC + nonce + cipher, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, want):
        raise ValueError("wrong password or corrupt online bootstrap")
    return _xor_stream(cipher, key, nonce)


def _psql_url(url, sql=None, stdin_data=None, timeout=120):
    psql = _pg_tool("psql")
    if not psql:
        raise RuntimeError("psql not found")
    cmd = psql + [url, "-v", "ON_ERROR_STOP=1"]
    if sql is not None:
        cmd += ["-Atc", sql]
    else:
        cmd += ["--single-transaction"]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE if stdin_data is not None else None,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if stdin_data is not None:
        try:
            if isinstance(stdin_data, (bytes, bytearray)):
                p.stdin.write(stdin_data)
            else:
                p.stdin.write(str(stdin_data).encode("utf-8"))
        except Exception:
            pass
        finally:
            try:
                p.stdin.close()
            except Exception:
                pass
    out = p.stdout.read()
    err = p.stderr.read()
    rc = p.wait(timeout=timeout)
    return rc, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def _online_table(url, logfn):
    rc, out, err = _psql_url(url, sql="CREATE TABLE IF NOT EXISTS teldrive_bootstrap (id TEXT PRIMARY KEY, date TEXT NOT NULL, created BIGINT NOT NULL, payload TEXT NOT NULL);")
    if rc != 0:
        raise RuntimeError("cannot create online bootstrap table: %s" % err.strip()[-200:])


def push_bootstrap_online(date, boot_path, cfg, logfn):
    url = (cfg or {}).get("online_db_url") or os.environ.get("ONLINE_DB_URL")
    if not url:
        return False
    pw = _bootstrap_password()
    if not pw:
        logfn("WARN online bootstrap skipped: no bootstrap password")
        return False
    try:
        _online_table(url, logfn)
    except Exception as e:
        logfn("WARN online bootstrap table failed: %s" % e)
        return False
    try:
        with open(boot_path, "rb") as f:
            raw = f.read()
        enc = raw if raw.startswith(MAGIC) else _encrypt_bytes(raw, pw)
        payload = base64.b64encode(enc).decode("ascii")
        created = int(time.time())
        sql = ("INSERT INTO teldrive_bootstrap (id, date, created, payload) VALUES "
               "('latest', %s, %d, %s) "
               "ON CONFLICT (id) DO UPDATE SET date=EXCLUDED.date, created=EXCLUDED.created, payload=EXCLUDED.payload;")
        rc, _, err = _psql_url(url, stdin_data=sql % (_sql_lit(date), created, _sql_lit(payload)))
        if rc:
            raise RuntimeError(err.strip()[-200:])
        logfn("online bootstrap pushed")
        return True
    except Exception as e:
        logfn("WARN online bootstrap push failed: %s" % e)
        return False


def pull_bootstrap_online(logfn):
    url = None
    try:
        cfg = load_cfg()
        url = cfg.get("online_db_url") or os.environ.get("ONLINE_DB_URL")
    except Exception:
        url = os.environ.get("ONLINE_DB_URL")
    if not url:
        raise RuntimeError("online_db_url is not configured")
    pw = _bootstrap_password()
    if not pw:
        raise RuntimeError("bootstrap password is missing")
    _online_table(url, logfn)
    rc, out, err = _psql_url(url, sql="SELECT payload FROM teldrive_bootstrap WHERE id='latest'")
    if rc != 0:
        raise RuntimeError("online bootstrap read failed: %s" % err.strip()[-200:])
    payload = out.strip()
    if not payload:
        raise RuntimeError("no online bootstrap row found")
    try:
        enc = base64.b64decode(payload)
        _decrypt_bytes(enc, pw)
    except Exception as e:
        raise RuntimeError("online bootstrap decrypt failed: %s" % e)
    p = os.path.join(TD_STATE, "online-bootstrap.enc")
    fd = os.open(p + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(enc)
    os.replace(p + ".tmp", p)
    logfn("online bootstrap downloaded")
    return p


def rotate_local(keep, logfn):
    try:
        bundles = sorted((entry for entry in os.scandir(BUNDLE_ROOT) if entry.is_dir(follow_symlinks=False)),
                         key=lambda entry: entry.stat().st_mtime, reverse=True)
    except Exception:
        return
    for entry in bundles[keep:]:
        shutil.rmtree(entry.path, ignore_errors=True)
        logfn("removed old local bundle %s" % entry.name)


# ---------- commands ----------

MOVER_SETTING_LIMITS = {
    "maxUploads": (1, 8, "Total primary uploads"),
    "uploadsPerDrive": (1, 2, "Uploads per primary drive"),
    "backupTransfers": (1, 8, "Backup drive transfers"),
    "copyIntervalSeconds": (1, 604800, "Media copy interval in seconds"),
    "telegramReplication": (0, 1, "Telegram forwarding"),
    "copyLocalMedia": (0, 1, "Local media copy"),
}


def mover_settings():
    try:
        interval = int(os.environ.get("TD_BACKUP_SECONDS", "300"))
    except ValueError:
        interval = 300
    settings = {"maxUploads": 1, "uploadsPerDrive": 2, "backupTransfers": 4,
                "copyIntervalSeconds": interval, "telegramReplication": 0, "copyLocalMedia": 1}
    try:
        with open(os.path.join(TD_STATE, "mover-settings.json"), encoding="utf-8") as handle:
            saved = json.load(handle)
    except (OSError, ValueError):
        return settings
    if isinstance(saved, dict):
        settings.update(valid_saved_mover_settings(saved))
    return settings


def valid_saved_mover_settings(saved):
    settings = {}
    for name, (minimum, maximum, _) in MOVER_SETTING_LIMITS.items():
        value = saved.get(name)
        if type(value) is int and minimum <= value <= maximum:
            settings[name] = value
        elif name == "maxUploads" and type(value) is int and value in (9, 10):
            settings[name] = maximum
    return settings


def save_mover_settings(changes):
    if not isinstance(changes, dict) or not changes or changes.keys() - MOVER_SETTING_LIMITS.keys():
        raise ValueError("Choose valid mover settings.")
    for name, value in changes.items():
        minimum, maximum, label = MOVER_SETTING_LIMITS[name]
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"{label} must be a whole number from {minimum} to {maximum}.")
    os.makedirs(TD_STATE, mode=0o700, exist_ok=True)
    path = os.path.join(TD_STATE, "mover-settings.json")
    with open(path + ".lock", "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        settings = mover_settings()
        settings.update(changes)
        _save_private_state(path, json.dumps(settings))
    return settings


def _read_local_trash_index(remote, select):
    try:
        with open(TD_CONFIG, encoding="utf-8") as handle:
            config = handle.read()
        db = parse_db_url(config) or {}
        settings = tomllib.loads(config)
        schema = _ident(settings.get("database", {}).get("schema", "teldrive"), "schema")
        rclone = configparser.ConfigParser(interpolation=None)
        rclone.read(TD_RCONF, encoding="utf-8")
        key = rclone.get(remote, "api_key", fallback="")
        psql = _pg_tool("psql")
        address = settings.get("http", {}).get("address", ":8090")
        port = urllib.parse.urlsplit("http://" + address).port or 8090
        host = rclone.get(remote, "api_host", fallback="").rstrip("/")
        if (not key or not psql or db.get("host") not in {"127.0.0.1", "localhost"}
                or db.get("port") not in {0, int(PG_PORT)}
                or host not in {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}
                or rclone.get(remote, "type", fallback="") != "teldrive"):
            return None
        digest = hashlib.sha256(key.encode()).hexdigest()
        sql = f"""
            WITH owner AS (
                SELECT k.user_id FROM {schema}.api_keys k JOIN {schema}.users u USING(user_id)
                WHERE k.secret_hash = decode('{digest}', 'hex') AND k.revoked_at IS NULL
                  AND (k.expires_at IS NULL OR k.expires_at > now()) AND u.disabled_at IS NULL
            )
        """ + select(schema)
        rc, output, _ = _psql(psql, db["db"], db["user"], db.get("password") or _read_id(STATE_PG_PASS),
                               sql=sql, timeout=8)
        return None if rc or not output.strip() else output.strip()
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError, configparser.Error):
        return None


def drive_trash_entries(remote):
    """List trashed rows for the connected owner without walking the folder tree."""
    output = _read_local_trash_index(remote, lambda schema: f"""
        SELECT COALESCE(json_agg(json_build_object('id', f.id, 'name', f.name, 'kind', f.kind)
                                 ORDER BY f.name, f.id) FILTER (WHERE f.id IS NOT NULL), '[]'::json)
        FROM owner o LEFT JOIN {schema}.files f ON f.user_id=o.user_id AND f.status='trashed'
        GROUP BY o.user_id
    """)
    return json.loads(output) if output is not None else None


def drive_trash_status(remote, ids):
    """Report what the local Teldrive index says about a queued deletion."""
    try:
        values = ", ".join(f"({_sql_lit(item)}::uuid)" for item in ids)
        output = _read_local_trash_index(remote, lambda schema: f"""
            SELECT d.id, COALESCE(f.status::text, 'removed_from_index')
            FROM (VALUES {values}) AS d(id)
            CROSS JOIN owner o
            LEFT JOIN {schema}.files f ON f.id = d.id AND f.user_id = o.user_id
        """)
        if output is None:
            return None
        states = dict(line.split("|", 1) for line in output.splitlines())
        return states if set(states) == set(ids) else None
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError, configparser.Error):
        return None


def revoke_retired_storage_key(account, digest):
    """Revoke one wizard connection key without using or exposing its secret."""
    username = account.get("telegram_username")
    if not username or not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise OSError("Could not verify the retired key owner")
    try:
        with open(TD_CONFIG, encoding="utf-8") as handle:
            config = handle.read()
        db = parse_db_url(config) or {}
        schema = _ident(tomllib.loads(config).get("database", {}).get("schema", "teldrive"), "schema")
        psql = _pg_tool("psql")
        if not psql or db.get("host") not in {"127.0.0.1", "localhost"} or db.get("port") not in {0, int(PG_PORT)}:
            raise OSError("Managed key revocation requires the local Teldrive database")
        sql = f"""
            UPDATE {schema}.api_keys k SET revoked_at=COALESCE(k.revoked_at, now())
            FROM {schema}.users u
            WHERE k.user_id=u.user_id AND lower(u.username)=lower({_sql_lit(username)})
              AND k.name={_sql_lit(account["rclone_remote"])}
              AND k.secret_hash=decode('{digest}', 'hex')
            RETURNING 1
        """
        result = subprocess.run(
            psql + ["-X", "-w", "-h", "127.0.0.1", "-p", PG_PORT, "-U", db["user"],
                    "-d", db["db"], "-v", "ON_ERROR_STOP=1", "-qAtc", sql],
            env=_pg_env(db.get("password") or _read_id(STATE_PG_PASS)),
            capture_output=True, text=True, timeout=8,
        )
        if result.returncode or result.stdout.strip() != "1":
            raise OSError("Could not confirm revocation of the managed key")
    except (ValueError, KeyError, subprocess.SubprocessError) as error:
        raise OSError("Managed key revocation did not complete") from error


def drives_needing_sign_in(remotes):
    """Return drives with a valid rclone key but no recorded Telegram client."""
    remotes = sorted(set(remotes) - {"bot"})
    if not remotes:
        return []
    try:
        with open(TD_CONFIG, encoding="utf-8") as handle:
            config = handle.read()
        db = parse_db_url(config) or {}
        schema = _ident(tomllib.loads(config).get("database", {}).get("schema", "teldrive"), "schema")
        rclone = configparser.ConfigParser(interpolation=None)
        rclone.read(TD_RCONF, encoding="utf-8")
        keys = {}
        for remote in remotes:
            key = rclone.get(remote, "api_key", fallback="")
            if key and rclone.get(remote, "type", fallback="") == "teldrive":
                keys[remote] = hashlib.sha256(key.encode()).hexdigest()
        if not keys or db.get("host") not in {"127.0.0.1", "localhost"}:
            return []
        psql = _pg_tool("psql")
        if not psql:
            return []
        values = ", ".join(f"({_sql_lit(remote)}, decode('{digest}', 'hex'))" for remote, digest in keys.items())
        sql = f"""
            SELECT d.remote FROM (VALUES {values}) AS d(remote, key_hash)
            JOIN {schema}.api_keys k ON k.secret_hash = d.key_hash
            WHERE k.revoked_at IS NULL AND (k.expires_at IS NULL OR k.expires_at > now())
              AND NOT EXISTS (SELECT 1 FROM {schema}.sessions s WHERE s.user_id = k.user_id
                              AND s.revoked_at IS NULL AND s.expires_at > now())
              AND NOT EXISTS (SELECT 1 FROM {schema}.bots b WHERE b.user_id = k.user_id AND b.enabled)
            ORDER BY d.remote
        """
        rc, output, _ = _psql(psql, db["db"], db["user"], db.get("password") or _read_id(STATE_PG_PASS),
                               sql=sql, timeout=8)
        return [name for name in output.splitlines() if name in keys] if rc == 0 else []
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError, configparser.Error):
        return []


def cmd_run(args):
    cfg = load_cfg()
    if args.dest is not None:
        cfg["destinations"] = [d for d in args.dest if d]
        cfg["recovery_destinations"] = cfg["destinations"]
    bundle_destinations = cfg["destinations"]
    recovery_destinations = cfg.get("recovery_destinations", bundle_destinations)
    attempt_day = time.strftime("%Y%m%d")
    os.makedirs(TD_STATE, exist_ok=True)
    os.makedirs(BUNDLE_ROOT, exist_ok=True)
    lf = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        log("another backup or restore is running; skipping")
        lf.close()
        return 1
    save_status(running=True, ok=None, message="backup running", last_run=time.time())
    try:
        date = allocate_backup_id(args.date)
        log("backup started for %s (destinations: %s)" % (date, ", ".join(bundle_destinations) or "none"))
        if not bundle_destinations or not isinstance(recovery_destinations, list) or not recovery_destinations:
            raise RuntimeError("Choose at least one backup bundle destination and one recovery file destination.")
        missing_sessions = drives_needing_sign_in(bundle_destinations + recovery_destinations)
        if missing_sessions:
            raise RuntimeError("Telegram sign-in required for " + ", ".join(missing_sessions)
                               + ". In the wizard, sign in without creating an rclone connection.")
        with open(TD_CONFIG, "r", encoding="utf-8") as f:
            cfg_text = f.read()
        if (cfg["destinations"] or cfg.get("online_db_url")) and not _bootstrap_password():
            raise RuntimeError("Set a bootstrap password before backing up off the phone.")
        bdir, files, info = build_bundle(date, cfg, log)
        bot_info = None
        drive_indexes = {}
        dest_errors = []
        results = {}
        if "bot" in cfg["destinations"]:
            try:
                bot_info = upload_bot(date, bdir, files, log)
                if not bot_info or not bot_info.get("parts"):
                    raise RuntimeError("The Telegram bot did not save the backup parts.")
                results["bot"] = "bundle saved"
            except Exception as e:
                log("Telegram upload failed: %s" % e)
                dest_errors.append("bot")
                results["bot"] = "copy failed"
        for d in cfg["destinations"]:
            if d == "bot":
                continue
            try:
                upload_rclone(date, bdir, d, files, log)
                index = export_drive_index(date, cfg_text, d, files)
                if not index:
                    raise RuntimeError("The drive does not provide a recoverable backup index.")
                index["hashes"] = {name: _sha256_file(os.path.join(bdir, name)) for name in files}
                drive_indexes[d] = index
                results[d] = "bundle saved"
            except Exception as e:
                log("destination %s failed: %s" % (d, e))
                dest_errors.append(d)
                results[d] = "copy or recovery index failed"
        save_status(destination_results=results)
        successful = [d for d in cfg["destinations"] if d not in dest_errors]
        if dest_errors and not successful:
            raise RuntimeError("backup destination(s) failed: %s" % ", ".join(dest_errors))
        boot = write_bootstrap(date, key=get_key(), cfg_text=cfg_text,
                               bot_info=bot_info, files=files, cfg=dict(cfg, destinations=successful),
                               drive_indexes=drive_indexes, media_copies=info.get("media_copies"))
        off_phone_ready = False
        def recovery_result(destination, message):
            previous = results.get(destination)
            results[destination] = f"{previous}; {message}" if previous else message

        for d in recovery_destinations:
            if d == "bot":
                continue
            try:
                if boot.endswith(".enc"):
                    upload_bootstrap_rclone(boot, d, log)
                    recovery_result(d, "recovery file saved")
                    off_phone_ready = True
            except Exception as e:
                log("WARN bootstrap upload to %s failed: %s" % (d, e))
                recovery_result(d, "recovery file failed")
                dest_errors.append(d)
        if "bot" in recovery_destinations:
            try:
                token, chat_id = load_bot_creds()
                if token and chat_id:
                    res = bot_send_document(token, chat_id, boot,
                                            "Teldrive backup %s: encrypted bootstrap file" % date)
                    if res.get("file_id"):
                        try:
                            _save_private_state(_bot_bootstrap_reference(token, chat_id), json.dumps({
                                "file_id": res["file_id"], "file_name": os.path.basename(boot),
                            }))
                        except OSError:
                            log("WARN could not save Telegram recovery file reference")
                        log("bootstrap file sent to Telegram")
                        recovery_result("bot", "recovery file saved")
                        off_phone_ready = True
                        try:
                            _bot_call(token, "pinChatMessage", {"chat_id": chat_id,
                                      "message_id": res["message_id"], "disable_notification": "true"})
                        except (OSError, RuntimeError, KeyError):
                            recovery_result("bot", "pin unavailable")
                    else:
                        raise RuntimeError("Telegram did not return a recovery file ID.")
                else:
                    raise RuntimeError("Telegram backup chat is not configured.")
            except Exception as e:
                log("WARN bootstrap file send to Telegram failed: %s" % e)
                recovery_result("bot", "recovery file failed")
                dest_errors.append("bot")
        try:
            push_bootstrap_online(date, boot, cfg, log)
        except Exception as e:
            log("online bootstrap failed: %s" % e)
        if off_phone_ready:
            publish_local_recovery_file(boot)
        # Remote copies are managed separately. Retain at least one local bundle
        # unless a complete off-phone backup and its recovery file were saved.
        keep = cfg["keep"]
        rotate_local(keep if off_phone_ready and not dest_errors else max(1, keep), log)
        message = "Backup saved with destination errors." if dest_errors else "backup done"
        save_status(running=False, ok=not dest_errors, message=message, last_run=time.time(),
                    last_date=attempt_day, backup_id=date, bootstrap=boot, files=files, destination_results=results)
        log("%s Bootstrap file: %s" % (message, boot))
        return int(bool(dest_errors))
    except Exception as e:
        log("backup FAILED: %s" % e)
        save_status(running=False, ok=False, message="backup failed: %s" % e,
                    last_run=time.time(), last_date=attempt_day)
        return 2
    finally:
        try:
            fcntl.flock(lf, fcntl.LOCK_UN)
            lf.close()
        except Exception:
            pass


def _stop_immich(logfn):
    targets = set()
    try:
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                cmd = open("/proc/%s/cmdline" % pid, "rb").read()
            except Exception:
                continue
            if b"immich-server" not in cmd:
                continue
            try:
                targets.add(os.getpgid(int(pid)))
            except Exception:
                targets.add(int(pid))
    except Exception:
        pass
    for pgid in targets:
        try:
            os.killpg(pgid, 15)
            logfn("stopped Immich process group %d" % pgid)
        except Exception as e:
            logfn("WARN could not stop Immich group %d: %s" % (pgid, e))
    if targets:
        time.sleep(3)


def _kill_teldrive():
    pid_file = os.path.join(TD_STATE, "teldrive.pid")
    try:
        with open(pid_file, "r", encoding="utf-8") as f:
            pid = int(f.read().strip())
        try:
            cmd = open("/proc/%d/cmdline" % pid, "rb").read()
        except Exception:
            cmd = b""
        if b"teldrive" not in cmd:
            raise RuntimeError("pid file does not point at Teldrive")
        os.kill(pid, 15)
        time.sleep(2)
    except Exception:
        pass
    try:
        os.remove(pid_file)
    except Exception:
        pass


class _FilteredDump:
    """Stream a gzip SQL dump, dropping lines the server version cannot parse.

    pg_dump 17+ writes 'SET transaction_timeout = 0;' but servers before 17
    (for example 14) reject that parameter.
    """

    DROP_PREFIXES = (b"SET transaction_timeout = ",)

    def __init__(self, gz):
        self._f = gz

    def read(self, size=-1):
        out = bytearray()
        while size < 0 or len(out) < size:
            line = self._f.readline()
            if not line:
                break
            if line.startswith(self.DROP_PREFIXES):
                continue
            out += line
        return bytes(out)


def _restore_config(src, dst):
    tmp = dst + ".restore-tmp"
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copyfile(src, tmp)
    os.chmod(tmp, 0o600)
    os.replace(tmp, dst)


def _restored_accounts_json(src):
    with open(src, encoding="utf-8") as handle:
        layout = json.load(handle)
    if not isinstance(layout, dict) or not isinstance(layout.get("accounts"), list):
        raise ValueError("The backup has an invalid accounts layout.")
    for account in layout["accounts"]:
        if not isinstance(account, dict):
            raise ValueError("The backup has an invalid storage account.")
        if account.get("role") == "split":
            account["role"] = "primary"
    return json.dumps(layout, ensure_ascii=False)


def restore_bot_settings(boot, work):
    settings = boot.get("bot")
    if not isinstance(settings, dict):
        return False
    token = settings.get("token")
    chat_id = settings.get("chat_id")
    if not isinstance(token, str) or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        return False
    if not isinstance(chat_id, str) or not re.fullmatch(r"-?[0-9]+", chat_id):
        return False
    source = os.path.join(work, "telegram.conf")
    fd = os.open(source, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(f"bot_token={token}\nchat_id={chat_id}\n")
        digest_hour = settings.get("digest_hour")
        if type(digest_hour) is int and 0 <= digest_hour <= 23:
            handle.write(f"digest_hour={digest_hour}\n")
    _restore_config(source, os.path.join(TD_STATE, "telegram.conf"))
    return True


def export_catalog_data():
    """Return the catalog export for a recovery bundle, or None."""
    try:
        from media_read_catalog import MediaCatalog
        catalog_path = os.path.join(TD_STATE, "media-catalog.sqlite")
        if not os.path.isfile(catalog_path):
            return None
        data = MediaCatalog(catalog_path).export_data()
        return data if data.get("files") or data.get("locations") else None
    except Exception:
        return None


def restore_catalog_snapshot(cfg_files):
    """Import the media read catalog from a bundle. Old bundles have none."""
    path = cfg_files.get("media-catalog.json")
    if not path:
        return False
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    from media_read_catalog import MediaCatalog
    catalog = MediaCatalog(os.path.join(TD_STATE, "media-catalog.sqlite"))
    catalog.import_data(data)
    return True


def restore_backup_preferences(boot, key, cfg_files, work):
    preferences = cfg_files.get("backup-preferences.json")
    if preferences:
        with open(preferences, encoding="utf-8") as handle:
            saved = json.load(handle)
        if not isinstance(saved, dict):
            raise RuntimeError("The saved backup preferences are invalid.")
        save_cfg({name: saved[name] for name in BACKUP_PREFERENCES if name in saved})
    mover_settings = cfg_files.get("mover-settings.json")
    if mover_settings:
        with open(mover_settings, encoding="utf-8") as handle:
            mover_config = json.load(handle)
        if isinstance(mover_config, dict):
            settings = valid_saved_mover_settings(mover_config)
            if settings:
                save_mover_settings(settings)

    def install(name, data, target):
        source = os.path.join(work, name)
        fd = os.open(source, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        _restore_config(source, target)

    install("bundle-key-state", base64.b64encode(key), KEY_FILE)
    password = _bootstrap_password()
    if password:
        install("bootstrap-password-state", password.encode("utf-8"), os.path.join(TD_STATE, "bootstrap-pass.txt"))
        if not any(os.path.exists(os.path.join(BOOTSTRAP_ROOT, "latest" + ext)) for ext in (".enc", ".json")):
            raw = json.dumps(boot, separators=(",", ":")).encode("utf-8")
            install("recovered-bootstrap-state", _encrypt_bytes(raw, password), os.path.join(BOOTSTRAP_ROOT, "latest.enc"))


def immich_security_label(folder):
    if not os.path.exists("/system/bin/getprop"):
        return None
    result = subprocess.run(["ls", "-dZ", folder], capture_output=True, text=True, check=True)
    match = re.search(r"u:object_r:[^\s]+", result.stdout)
    if not match:
        raise RuntimeError("Could not read the Immich folder SELinux label.")
    return match.group()


def _restore_symlinks(items, logfn):
    root = os.path.join(_media_root(), "upload")
    if not os.path.isdir(root) or os.path.islink(root):
        raise RuntimeError("Immich must initialize its upload folder before restoring links.")
    owner = os.stat(root)
    label = immich_security_label(root)
    created = 0
    errors = 0
    paths = set()
    for it in items:
        rel = it.get("rel")
        target = it.get("target")
        if not rel or not target:
            continue
        p = os.path.normpath(os.path.join(root, rel))
        if not p.startswith(root + os.sep):
            continue
        try:
            parent = root
            for component in os.path.relpath(os.path.dirname(p), root).split(os.sep):
                if component == ".":
                    continue
                parent = os.path.join(parent, component)
                if parent in paths:
                    continue
                try:
                    os.mkdir(parent)
                except FileExistsError:
                    if os.path.islink(parent) or not os.path.isdir(parent):
                        raise RuntimeError("An upload parent is redirected or is not a directory.")
                paths.add(parent)
            if os.path.islink(p):
                if os.readlink(p) == target:
                    paths.add(p)
                    continue
                os.remove(p)
            elif os.path.exists(p):
                errors += 1
                logfn("Kept an existing local file instead of replacing it with a link.")
                continue
            os.symlink(target, p)
            created += 1
            paths.add(p)
        except Exception as e:
            errors += 1
            logfn("symlink error %s: %s" % (rel, e))
    for path in paths:
        current = os.lstat(path)
        if (current.st_uid, current.st_gid) != (owner.st_uid, owner.st_gid):
            os.chown(path, owner.st_uid, owner.st_gid, follow_symlinks=False)
    if label:
        ordered_paths = sorted(paths)
        for i in range(0, len(ordered_paths), 200):
            result = subprocess.run(["chcon", "-h", label, *ordered_paths[i:i + 200]],
                                    capture_output=True, timeout=60)
            if result.returncode:
                raise RuntimeError("Could not set SELinux labels on restored Immich upload entries.")
    return created, errors


def restore_immich_media(copies, preferred, with_generated):
    root = os.path.realpath(_media_root())
    allowed = ORIGINAL_FOLDERS | GENERATED_FOLDERS if with_generated else ORIGINAL_FOLDERS
    options = [
        (remote, set(folders) & allowed)
        for remote, folders in copies.items()
        if isinstance(remote, str) and re.fullmatch(r"[A-Za-z0-9._-]+", remote)
        and isinstance(folders, dict)
    ]
    options = [(remote, folders) for remote, folders in options if folders]
    if not options:
        return
    options.sort(key=lambda option: (len(option[1]), option[0] == preferred), reverse=True)
    folders = set().union(*(folders for _, folders in options))
    for _ in range(60):
        try:
            with urllib.request.urlopen("http://127.0.0.1:8090/health/ready", timeout=2):
                break
        except OSError:
            time.sleep(2)
    else:
        raise RuntimeError("The databases were restored, but Teldrive did not start in time to restore local media.")
    rclone = TD_RCLONE if os.path.isfile(TD_RCLONE) else shutil.which("rclone") or "rclone"
    with tempfile.TemporaryDirectory(prefix=".teldrive-media-restore-", dir=root) as staging:
        for folder in sorted(folders):
            local = os.path.join(root, folder)
            if os.path.realpath(local) != local or not os.path.isdir(local):
                raise RuntimeError("An Immich media folder is missing or redirected.")
            label = immich_security_label(local)
            owner = os.stat(local)
            source = os.path.join(staging, folder)
            for remote, available in options:
                if folder not in available:
                    continue
                shutil.rmtree(source, ignore_errors=True)
                result = subprocess.run([rclone, "--config", TD_RCONF, "copy", f"{remote}:immich-local/{folder}",
                                         source, "--exclude", ".immich", "--timeout", "10m"],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3600)
                if result.returncode == 0:
                    break
            else:
                raise RuntimeError("The databases were restored, but a local media folder could not be downloaded.")
            restored = 0
            for directory, _, files in os.walk(source):
                relative = os.path.relpath(directory, source)
                target_dir = os.path.normpath(os.path.join(local, relative))
                if os.path.realpath(target_dir) != target_dir:
                    raise RuntimeError("An Immich media subfolder is redirected.")
                if not os.path.isdir(target_dir):
                    os.mkdir(target_dir, 0o750)
                    os.chown(target_dir, owner.st_uid, owner.st_gid)
                    if label:
                        subprocess.run(["chcon", label, target_dir], check=True, stdout=subprocess.DEVNULL)
                for filename in files:
                    src = os.path.join(directory, filename)
                    dst = os.path.join(target_dir, filename)
                    if os.path.islink(src) or os.path.lexists(dst):
                        continue
                    os.chown(src, owner.st_uid, owner.st_gid)
                    if label:
                        subprocess.run(["chcon", label, src], check=True, stdout=subprocess.DEVNULL)
                    try:
                        os.link(src, dst)
                    except FileExistsError:
                        continue
                    restored += 1
            log(f"Restored {restored} local files to Immich {folder}.")


def read_bootstrap_file(path):
    with open(path, "rb") as f:
        raw = f.read()
    if raw.startswith(MAGIC):
        password = _bootstrap_password()
        if not password:
            raise RuntimeError("The bootstrap password is required.")
        raw = _decrypt_bytes(raw, password)
    return json.loads(raw)


def scratch_config(saved, db_url, port, work):
    """Keep only configuration required to read existing Telegram parts."""
    config = tomllib.loads(saved)
    telegram = config.get("telegram", {})
    security = config.get("security", {})
    encryption = config.get("encryption", {})
    lines = [
        "[http]", f'address = "127.0.0.1:{port}"',
        "[database]", f"url = {json.dumps(db_url)}", 'schema = "teldrive"',
        "auto-migrate-legacy = false",
        "[telegram]", 'backend = "remote"',
        "app-id = %d" % int(telegram["app-id"]),
        "app-hash = " + json.dumps(telegram["app-hash"]),
        "[security]",
        "signing-key = " + json.dumps(secrets.token_hex(32)),
        "data-key = " + json.dumps(security["data-key"]),
        "[jobs]", "run-workers = false",
        "[encryption]", "active-key-version = %d" % int(encryption.get("active-key-version", 0)),
        "[encryption.keys]",
    ]
    for version, key in encryption.get("keys", {}).items():
        lines.append("%d = %s" % (int(version), json.dumps(key)))
    path = os.path.join(work, "drive-recovery.toml")
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return path


@contextlib.contextmanager
def temporary_drive_remote(boot, index, work):
    """Run a loopback-only Teldrive against a disposable PostgreSQL database."""
    psql = _pg_tool("psql")
    binary = os.environ.get("TD_TELDRIVE") or os.path.join(TD_HOME, "bin", "teldrive")
    if not psql or not os.access(binary, os.X_OK):
        raise RuntimeError("Start Immich in Homedroid and install Teldrive before restoring from a drive.")
    admin = _restore_pg_password(psql)
    if index.get("version") != DRIVE_INDEX_VERSION:
        raise RuntimeError("Unsupported drive recovery index version.")
    name = "td_recover_" + secrets.token_hex(8)
    password = secrets.token_hex(32)
    process = None
    owns_role = False
    owns_db = False

    def sql(database, statement):
        rc, _, _ = _psql(psql, database, "postgres", admin, sql=statement)
        if rc:
            raise RuntimeError("Could not prepare the isolated drive recovery database.")

    try:
        sql("postgres", f"CREATE ROLE {name} LOGIN PASSWORD {_sql_lit(password)}")
        owns_role = True
        sql("postgres", f"CREATE DATABASE {name} OWNER {name}")
        owns_db = True
        sql(name, "CREATE EXTENSION IF NOT EXISTS pgcrypto; CREATE EXTENSION IF NOT EXISTS pg_trgm;")
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        url = f"postgresql://{name}:{password}@127.0.0.1:{PG_PORT}/{name}?sslmode=disable"
        conf = scratch_config(boot["teldrive_config_toml"], url, port, work)
        base_url = f"http://127.0.0.1:{port}"
        process = subprocess.Popen([binary, "run", "--config", conf], cwd=work,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(60):
            if process.poll() is not None:
                raise RuntimeError("The isolated Teldrive recovery server did not start.")
            try:
                with urllib.request.urlopen(base_url + "/health/ready", timeout=1) as response:
                    if response.status == 200:
                        break
            except OSError:
                time.sleep(1)
        else:
            raise RuntimeError("The isolated Teldrive recovery server did not become ready.")

        payload = index.get("rows") or {}
        statements = []
        for table in DRIVE_INDEX_TABLES:
            value = _sql_lit(json.dumps(payload.get(table, []), separators=(",", ":")))
            statements.append(f"INSERT INTO teldrive.{table} SELECT * FROM json_populate_recordset(NULL::teldrive.{table}, {value}::json);")
        rc, _, _ = _psql(psql, name, "postgres", admin, stdin_data=io.BytesIO("\n".join(statements).encode()))
        if rc:
            raise RuntimeError("The recovery index does not match this Teldrive version.")
        api_key = index.get("api_key") or ""
        if not re.fullmatch(r"[A-Za-z0-9._-]+", api_key):
            raise RuntimeError("The drive recovery API key is invalid.")
        rconf = os.path.join(work, "drive-recovery.conf")
        fd = os.open(rconf, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f"[recovery]\ntype = teldrive\napi_host = {base_url}\napi_key = {api_key}\n")
        def renewed_session(user_id):
            query = (
                "SELECT row_to_json(s) FROM teldrive.sessions s "
                f"WHERE user_id={int(user_id)} AND revoked_at IS NULL "
                "AND expires_at > now() ORDER BY created_at DESC LIMIT 1;"
            )
            rc, output, _ = _psql(psql, name, "postgres", admin, sql=query)
            if rc or not output.strip():
                raise RuntimeError("The renewed Telegram session could not be saved.")
            return json.loads(output)

        yield rconf, base_url, renewed_session
    finally:
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if owns_db:
            sql("postgres", f"DROP DATABASE {name} WITH (FORCE)")
        if owns_role:
            sql("postgres", f"DROP ROLE {name}")


def recovery_http(base_url, path, body=None, token=None):
    headers = {"Accept": "application/json", "Content-Type": "application/json",
               "Idempotency-Key": secrets.token_hex(16)}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(base_url + path, headers=headers,
                                     data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(request, timeout=30) as reply:
            return reply.status, json.load(reply)
    except urllib.error.HTTPError as error:
        return error.code, {}
    except (OSError, ValueError):
        return 503, {}


def wait_for_drive_login(endpoint, base_url, user_id, drive):
    """Keep the temporary Teldrive alive while its wizard user signs in."""
    deadline = time.monotonic() + 600
    flow_id = None
    step = "phone"
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(endpoint)
        os.chmod(endpoint, 0o600)
        server.listen(1)
        save_status(reauth={"drive": drive, "step": step})
        try:
            while time.monotonic() < deadline:
                server.settimeout(min(5, max(0.1, deadline - time.monotonic())))
                try:
                    connection, _ = server.accept()
                except TimeoutError:
                    continue
                with connection:
                    connection.settimeout(35)
                    result = {"ok": False, "error": "Invalid Telegram sign-in request."}
                    finished = False
                    cancelled = False
                    try:
                        with connection.makefile("rb") as stream:
                            request = json.loads(stream.readline(8192))
                        action = request.get("action")
                        value = request.get("value")
                        if action == "cancel":
                            result = {"ok": True}
                            cancelled = True
                        elif action == "start" and isinstance(value, str) and re.fullmatch(r"\+[0-9]{6,20}", value):
                            code, payload = recovery_http(base_url, "/v1/auth/telegram/start", {"phoneNumber": value})
                            if code in (200, 201) and payload.get("flowId"):
                                flow_id = payload["flowId"]
                                step = "password" if payload.get("passwordRequired") else "code"
                                result = {"ok": True, "step": step}
                            else:
                                result = {"ok": False, "error": "Telegram did not start sign-in. Check the phone number and try again."}
                        elif action == step and flow_id and isinstance(value, str) and 0 < len(value) <= 1024:
                            method = "verify-code" if step == "code" else "verify-password"
                            code, payload = recovery_http(base_url, "/v1/auth/telegram/" + method,
                                                          {"flowId": flow_id, step: value})
                            if code == 202 and step == "code":
                                step = "password"
                                result = {"ok": True, "step": step}
                            elif code == 200 and payload.get("accessToken"):
                                code, identity = recovery_http(base_url, "/v1/me", token=payload["accessToken"])
                                if code == 200 and str(identity.get("userId")) == str(user_id):
                                    finished = True
                                    result = {"ok": True, "step": "complete"}
                                else:
                                    flow_id = None
                                    step = "phone"
                                    result = {"ok": False, "step": step,
                                              "error": "Sign in with the Telegram account that owns this backup drive."}
                            else:
                                result = {"ok": False, "error": "Telegram did not accept the sign-in. Check it and try again."}
                    except (OSError, ValueError, AttributeError):
                        pass
                    save_status(reauth=None if finished or cancelled else {"drive": drive, "step": step})
                    try:
                        connection.sendall(json.dumps(result).encode() + b"\n")
                    except OSError:
                        pass
                    if finished:
                        return
                    if cancelled:
                        raise RuntimeError("Drive restore was cancelled.")
            raise RuntimeError("Telegram sign-in timed out. Start the restore again.")
        finally:
            os.unlink(endpoint)
            save_status(reauth=None)


class DriveReadError(RuntimeError):
    pass


def fetch_drive_bundle(boot, drive, date, work, names):
    def fetch(conf, remote):
        rclone = TD_RCLONE if os.path.isfile(TD_RCLONE) else shutil.which("rclone") or "rclone"
        for name in names:
            destination = os.path.join(work, name)
            log("Downloading %s from %s" % (name, drive))
            try:
                result = subprocess.run(
                    [rclone, "--config", conf, "--retries", "1", "--low-level-retries", "1",
                     "--timeout", "30s", "copyto", f"{remote}:backups/{date}/{name}", destination],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600,
                )
            except subprocess.TimeoutExpired as exc:
                raise DriveReadError("The backup drive download timed out.") from exc
            if result.returncode:
                raise DriveReadError("Could not read the backup bundle. Check the drive’s Telegram session or choose another source.")
            if index:
                expected = (index.get("hashes") or {}).get(name)
                if not expected or _sha256_file(destination) != expected:
                    raise RuntimeError("The downloaded drive backup does not match the bootstrap.")

    index = (boot.get("drive_indexes") or {}).get(drive)
    if index:
        with temporary_drive_remote(boot, index, work) as (rconf, base_url, renewed_session):
            endpoint = os.environ.get("TD_RESTORE_LOGIN_SOCKET")
            rows = index.get("rows") or {}
            users = rows.get("users") or []
            user_id = users[0].get("user_id") if len(users) == 1 else None
            can_sign_in = bool(endpoint and user_id)
            if can_sign_in and not (rows.get("sessions") or rows.get("bots")):
                wait_for_drive_login(endpoint, base_url, user_id, drive)
                fetch(rconf, "recovery")
                return renewed_session(user_id)
            try:
                fetch(rconf, "recovery")
            except DriveReadError:
                if not can_sign_in:
                    raise
                wait_for_drive_login(endpoint, base_url, user_id, drive)
                fetch(rconf, "recovery")
                return renewed_session(user_id)
    else:
        fetch(TD_RCONF, drive)


def restore_drive_backup_rows(psql, database, password, schema, boot, date):
    """Reattach bundle files uploaded after the database dump was made."""
    statements = ["CREATE TEMP TABLE restore_backup_index_check (matches boolean CHECK (matches));"]
    for index in (boot.get("drive_indexes") or {}).values():
        if index.get("version") != DRIVE_INDEX_VERSION:
            continue
        rows = index.get("rows") or {}
        files = rows.get("files") or []
        roots = [row for row in files if row.get("kind") == "folder"
                 and row.get("name") == "backups" and row.get("parent_id") is None
                 and row.get("status") == "active"]
        if len(roots) != 1:
            raise RuntimeError("The drive index has no unique backup folder.")
        root = roots[0]
        folders = [row for row in files if row.get("kind") == "folder" and row.get("name") == date
                   and row.get("parent_id") == root["id"] and row.get("user_id") == root["user_id"]
                   and row.get("status") == "active"]
        if len(folders) != 1:
            raise RuntimeError("The drive index has no unique dated backup folder.")
        folder = folders[0]
        bundle = [row for row in files if row.get("kind") == "file" and row.get("status") == "active"
                  and row.get("parent_id") == folder["id"] and row.get("user_id") == root["user_id"]
                  and row.get("name") in (boot.get("files") or {})]
        bundle_ids = {row["id"] for row in bundle}
        parts = [row for row in (rows.get("file_parts") or []) if row.get("file_id") in bundle_ids]
        if ({row["name"] for row in bundle} != set(boot.get("files") or {})
                or {row["file_id"] for row in parts} != bundle_ids):
            raise RuntimeError("The drive index does not contain every bundle file and its chunks.")

        for table, records, key, folders_only in (
            ("files", [root, folder], ("id",), True),
            ("files", bundle, ("id",), False),
            ("file_parts", parts, ("file_id", "part_no"), False),
        ):
            payload = _sql_lit(json.dumps(records, separators=(",", ":")))
            incoming = f"json_populate_recordset(NULL::{schema}.{table}, {payload}::json)"
            match = " AND ".join(f"saved.{column} = incoming.{column}" for column in key)
            compare = ("ROW(saved.user_id, saved.parent_id, saved.name, saved.kind, saved.status) "
                       "IS DISTINCT FROM "
                       "ROW(incoming.user_id, incoming.parent_id, incoming.name, incoming.kind, incoming.status)"
                       if folders_only else "saved IS DISTINCT FROM incoming")
            statements.append(f"""
                INSERT INTO {schema}.{table} SELECT * FROM {incoming}
                    ON CONFLICT ({", ".join(key)}) DO NOTHING;
                INSERT INTO restore_backup_index_check SELECT NOT EXISTS (
                    SELECT 1 FROM {incoming} AS incoming
                    JOIN {schema}.{table} AS saved ON {match} WHERE {compare}
                );
            """)
    if len(statements) == 1:
        return False
    rc, _, _ = _psql(psql, database, "postgres", password, timeout=30,
                      stdin_data=io.BytesIO("\n".join(statements).encode()))
    if rc:
        raise RuntimeError("Could not reattach the drive backup index. The existing file index was preserved.")
    return True


def restore_file_listing(psql, database, password, schema):
    rc, exists, _ = _psql(psql, database, "postgres", password,
                          sql=f"SELECT to_regclass('{schema}.files') IS NOT NULL", timeout=15)
    if rc:
        raise RuntimeError("Could not check the file index for restore preview.")
    if exists.strip() != "t":
        return []
    sql = f"""
        WITH RECURSIVE tree AS (
            SELECT id, user_id, name::text AS path, kind, generation FROM {schema}.files
            WHERE parent_id IS NULL AND status = 'active'
            UNION ALL
            SELECT f.id, f.user_id, tree.path || '/' || f.name, f.kind, f.generation
            FROM {schema}.files f JOIN tree ON f.parent_id = tree.id AND f.user_id = tree.user_id
            WHERE f.status = 'active'
        )
        SELECT COALESCE(json_agg(tree ORDER BY user_id, path, id), '[]'::json)
        FROM tree WHERE kind = 'file';
    """
    rc, output, _ = _psql(psql, database, "postgres", password, sql=sql, timeout=60)
    if rc:
        raise RuntimeError("Could not read the file index for restore preview.")
    return json.loads(output)


def preview_restore_index(psql, password, schema, dump, boot, date, current):
    name = "td_preview_" + secrets.token_hex(8)
    rc, _, _ = _psql(psql, "postgres", "postgres", password, sql=f"CREATE DATABASE {name}", timeout=15)
    if rc:
        raise RuntimeError("Could not create an isolated database for restore preview.")
    try:
        with gzip.open(dump, "rb") as source:
            rc, _, _ = _psql(psql, name, "postgres", password, stdin_data=_FilteredDump(source))
        if rc:
            raise RuntimeError("Could not load the backup into the isolated preview database.")
        restore_drive_backup_rows(psql, name, password, schema, boot, date)
        saved = {(row["user_id"], row["id"]) for row in restore_file_listing(psql, name, password, schema)}
        return [row for row in current if (row["user_id"], row["id"]) not in saved]
    finally:
        rc, _, _ = _psql(psql, "postgres", "postgres", password, sql=f"DROP DATABASE {name} WITH (FORCE)", timeout=20)
        if rc:
            raise RuntimeError("Could not remove the isolated restore preview database.")


def wait_for_restore_review(endpoint, preview):
    with socket.socket(socket.AF_UNIX) as server:
        server.bind(endpoint)
        try:
            os.chmod(endpoint, 0o600)
            server.listen(1)
            server.settimeout(600)
            save_status(restore_preview=preview)
            with server.accept()[0] as connection:
                connection.settimeout(10)
                try:
                    with connection.makefile("rb") as stream:
                        action = json.loads(stream.readline(8192)).get("action")
                except (OSError, ValueError, AttributeError):
                    action = None
                approved = action == "approve_restore"
                connection.sendall(json.dumps({"ok": True, "approved": approved}).encode() + b"\n")
                return approved
        except TimeoutError:
            return False
        finally:
            os.unlink(endpoint)
            save_status(restore_preview=None)


def cmd_restore(args):
    if getattr(args, "from_online", False):
        args.src = pull_bootstrap_online(log)
    if getattr(args, "from_drive", None):
        remote = args.from_drive
        tmp = os.path.join(TD_STATE, "drive-bootstrap.json")
        rclone = TD_RCLONE if os.path.isfile(TD_RCLONE) else (shutil.which("rclone") or "rclone")
        log("downloading bootstrap from %s ..." % remote)
        for suffix in (".enc", ".json"):
            cmd = [rclone, "--config", TD_RCONF, "copyto", "%s:backups/bootstrap%s" % (remote, suffix), tmp]
            p = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
            if p.returncode == 0:
                break
        else:
            raise RuntimeError("Could not download the bootstrap from the drive.")
        os.chmod(tmp, 0o600)
        args.src = tmp
        log("bootstrap downloaded from %s" % remote)
    if getattr(args, "uploaded", False):
        if (os.path.dirname(os.path.abspath(args.src)) != os.path.abspath(TD_STATE)
                or not re.fullmatch(r"uploaded-bootstrap-[A-Za-z0-9_]+\.(?:json|enc)", os.path.basename(args.src))):
            raise RuntimeError("The uploaded bootstrap path is invalid.")
        try:
            boot = read_bootstrap_file(args.src)
        finally:
            os.unlink(args.src)
    else:
        boot = read_bootstrap_file(args.src)
    if boot.get("format") != FORMAT:
        raise RuntimeError("this is not a Teldrive bootstrap file")
    key = base64.b64decode(boot.get("key") or "")
    if len(key) != 32:
        raise RuntimeError("bootstrap file has no valid key")
    date = boot.get("date") or time.strftime("%Y%m%d")
    if not isinstance(date, str) or not re.fullmatch(BACKUP_ID_PATTERN, date):
        raise RuntimeError("Backup date is invalid.")
    work = os.path.join(WORK_ROOT, "restore-" + date)
    os.makedirs(TD_STATE, exist_ok=True)
    lf = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        log("another backup or restore is running; cannot restore now")
        lf.close()
        return 1
    save_status(running=True, ok=None, message="restore running", restore_preview=None)
    log("restore started from %s (backup date %s)" % (os.path.basename(args.src), date))
    try:
        shutil.rmtree(work, ignore_errors=True)
        os.makedirs(work, exist_ok=True)
        parts = boot.get("parts") or []
        drive = args.bundle_drive or args.from_drive
        if not drive and not parts:
            drive = next(iter(boot.get("drive_indexes") or {}), None)
        if drive and drive not in (boot.get("destinations") or []):
            raise RuntimeError("This backup was not saved to the selected drive.")
        if not drive and not parts:
            raise RuntimeError("bootstrap file has no part list (backup was not sent to Telegram)")
        token = (boot.get("bot") or {}).get("token") or ""
        if not drive and not token:
            raise RuntimeError("bootstrap file has no bot token")
        grouped = {}
        if drive:
            grouped = {name: [] for name in (boot.get("files") or {})}
        else:
            for p in parts:
                grouped.setdefault(p.get("name"), []).append(p)
        expected = {"configs.tar.gz.enc", "teldrive.sql.gz.enc", "immich.sql.gz.enc"}
        if not {"configs.tar.gz.enc", "teldrive.sql.gz.enc"} <= grouped.keys() or set(grouped) - expected:
            raise RuntimeError("The bootstrap file has an invalid backup file list.")
        renewed = fetch_drive_bundle(boot, drive, date, work, grouped) if drive else None
        plain = {}
        for name, plist in grouped.items():
            def _part_number(p):
                s = p.get("part") or ""
                m = re.search(r"(\d+)\s*$", s)
                return int(m.group(1)) if m else 0
            plist.sort(key=_part_number)
            enc = os.path.join(work, name)
            if not drive:
                with open(enc, "wb") as f:
                    for p in plist:
                        log("downloading %s..." % (p.get("part") or name))
                        f.write(bot_get_file(token, p["file_id"]))
            want = plist[0].get("sha256") if plist else None
            if want and _sha256_file(enc) != want:
                raise RuntimeError("checksum mismatch for %s" % name)
            out = os.path.join(work, name[:-4] if name.endswith(".enc") else name + ".plain")
            decrypt_file(enc, out, key)
            os.remove(enc)
            plain[name] = out
            log("downloaded and decrypted %s" % name)

        cfg_files = {}
        for name, p in plain.items():
            if name.startswith("configs.tar.gz"):
                with tarfile.open(p, "r:gz") as tf:
                    for m in tf.getmembers():
                        if not m.isfile():
                            continue
                        nm = os.path.basename(m.name)
                        data = tf.extractfile(m).read()
                        fp = os.path.join(work, "cfg_" + nm)
                        with open(fp, "wb") as f:
                            f.write(data)
                        cfg_files[nm] = fp
        if "config.toml" not in cfg_files:
            raise RuntimeError("config.toml missing in backup")
        restored_accounts = (_restored_accounts_json(cfg_files["accounts.json"])
                             if "accounts.json" in cfg_files else None)
        with open(cfg_files["config.toml"], "r", encoding="utf-8") as f:
            cfg_text = f.read()
        db = parse_db_url(cfg_text) or {}
        if db.get("host") not in {"127.0.0.1", "localhost"} or db.get("port") not in {0, int(PG_PORT)}:
            raise RuntimeError("This restore requires a backup configured for local PostgreSQL.")
        if db.get("user") == "postgres" or db.get("db") in {"postgres", "immich", "template0", "template1"}:
            raise RuntimeError("The backup points to a reserved PostgreSQL database or role.")

        if not _wait_pg():
            raise RuntimeError(homedroid_pg_startup_error())
        psql = _pg_tool("psql")
        if not psql:
            raise RuntimeError("psql not found")
        super_pw = _restore_pg_password(psql)
        td_user = _ident(db.get("user") or "teldrive", "database user")
        td_pw = db.get("password") or _read_id(STATE_PG_PASS)
        if not td_pw:
            raise RuntimeError("no teldrive database password in config")
        td_db = _ident(db.get("db") or "teldrive", "database")
        restored_schema = _ident(tomllib.loads(cfg_text).get("database", {}).get("schema", "teldrive"), "schema")
        if args.with_immich:
            if "immich.sql.gz.enc" not in plain:
                raise RuntimeError("This backup does not contain an Immich database.")
            rc, _, _ = _psql(psql, "immich", "postgres", super_pw, sql="SELECT 1;")
            if rc:
                raise RuntimeError("Install and start Immich in Homedroid before restoring its database.")

        rc, existing, _ = _psql(psql, "postgres", "postgres", super_pw,
                                sql="SELECT 1 FROM pg_database WHERE datname=%s" % _sql_lit(td_db))
        if rc:
            raise RuntimeError("Could not check the existing Teldrive database before restore.")
        os.makedirs(BACKUP_ROOT, mode=0o700, exist_ok=True)
        snap = tempfile.mkdtemp(prefix="pre-restore-%s-" % date, dir=BACKUP_ROOT)
        try:
            for source in (TD_CONFIG, TD_ACCOUNTS, TD_RCONF):
                if os.path.isfile(source):
                    shutil.copy2(source, os.path.join(snap, os.path.basename(source)))
            if existing.strip() == "1":
                dump_db(td_db, "postgres", super_pw, os.path.join(snap, "teldrive.sql.gz"))
            if args.with_immich:
                dump_db("immich", "postgres", super_pw, os.path.join(snap, "immich.sql.gz"))
        except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
            shutil.rmtree(snap, ignore_errors=True)
            raise RuntimeError("Could not save the pre-restore snapshot. Restore stopped before changing either database.") from exc
        log("pre-restore safety snapshot saved: %s" % snap)

        if existing.strip() == "1":
            current_schema = restored_schema
            current_config = os.path.join(snap, "config.toml")
            if os.path.isfile(current_config):
                with open(current_config, "rb") as handle:
                    current_schema = _ident(tomllib.load(handle).get("database", {}).get("schema", "teldrive"), "schema")
            current = restore_file_listing(psql, td_db, super_pw, current_schema)
            if current:
                log("Comparing the saved backup with the live Teldrive index.")
                missing = preview_restore_index(psql, super_pw, restored_schema, plain["teldrive.sql.gz.enc"],
                                                boot, date, current)
                endpoint = os.environ.get("TD_RESTORE_LOGIN_SOCKET")
                if missing:
                    _save_private_state(os.path.join(snap, "restore-preview.json"), json.dumps(missing, ensure_ascii=False))
                    preview = {"backupId": date, "missingCount": len(missing), "snapshot": os.path.basename(snap),
                               "paths": [row["path"] for row in missing[:100]]}
                    if not endpoint:
                        raise RuntimeError("This backup would hide files from Teldrive. Use the wizard to review before restoring.")
                    if not wait_for_restore_review(endpoint, preview):
                        raise RuntimeError("Restore cancelled. The live index and Telegram files are unchanged.")
                    if restore_file_listing(psql, td_db, super_pw, current_schema) != current:
                        raise RuntimeError("The live file index changed during review. Start the restore again to refresh the preview.")
        _kill_teldrive()

        rc, out, err = _psql(psql, "postgres", "postgres", super_pw,
                             sql="SELECT 1 FROM pg_roles WHERE rolname=%s" % _sql_lit(td_user))
        if rc != 0:
            raise RuntimeError("cannot reach Postgres as superuser: %s" % err.strip()[-200:])
        if out.strip() != "1":
            rc, out, err = _psql(psql, "postgres", "postgres", super_pw,
                                 sql="CREATE ROLE %s LOGIN PASSWORD %s" % (td_user, _sql_lit(td_pw)))
        else:
            rc, out, err = _psql(psql, "postgres", "postgres", super_pw,
                                 sql="ALTER ROLE %s PASSWORD %s" % (td_user, _sql_lit(td_pw)))
        if rc != 0:
            raise RuntimeError("cannot set teldrive role: %s" % err.strip()[-200:])
        rc, out, err = _psql(psql, "postgres", "postgres", super_pw,
                             sql="SELECT 1 FROM pg_database WHERE datname=%s" % _sql_lit(td_db))
        if rc != 0:
            raise RuntimeError("cannot check teldrive database: %s" % err.strip()[-200:])
        if out.strip() != "1":
            rc, out, err = _psql(psql, "postgres", "postgres", super_pw,
                                 sql="CREATE DATABASE %s OWNER %s" % (td_db, td_user))
            if rc != 0:
                raise RuntimeError("cannot create teldrive database: %s" % err.strip()[-200:])
        rc, out, err = _psql(psql, td_db, "postgres", super_pw,
                             sql="CREATE EXTENSION IF NOT EXISTS pg_trgm; CREATE EXTENSION IF NOT EXISTS pgcrypto;")
        if rc != 0:
            log("WARN could not install extensions: %s" % err.strip()[-200:])

        td_dump = None
        for name, p in plain.items():
            if name.startswith("teldrive.sql.gz"):
                td_dump = p
        if not td_dump:
            raise RuntimeError("teldrive database dump missing in backup")
        # The dump can hold objects owned by postgres (extensions, comments,
        # owners). Only a superuser can recreate them, so restore as postgres.
        # The teldrive role and its password are set above for the app.
        log("restoring teldrive database %s..." % td_db)
        with gzip.open(td_dump, "rb") as gz:
            rc, out, err = _psql(psql, td_db, "postgres", super_pw, stdin_data=_FilteredDump(gz))
        if rc != 0:
            raise RuntimeError("teldrive restore failed: %s" % err.strip()[-400:])
        if renewed:
            schema = _ident(tomllib.loads(cfg_text).get("database", {}).get("schema", "teldrive"), "schema")
            value = _sql_lit(json.dumps(renewed, separators=(",", ":")))
            statement = (f"INSERT INTO {schema}.sessions SELECT * FROM "
                         f"json_populate_record(NULL::{schema}.sessions, {value}::json) ON CONFLICT DO NOTHING;")
            rc, _, _ = _psql(psql, td_db, "postgres", super_pw, stdin_data=io.BytesIO(statement.encode()))
            if rc:
                raise RuntimeError("The renewed Telegram session could not be imported into Teldrive.")
        log("teldrive database restored")
        try:
            schema = _ident(tomllib.loads(cfg_text).get("database", {}).get("schema", "teldrive"), "schema")
            if restore_drive_backup_rows(psql, td_db, super_pw, schema, boot, date):
                log("Drive backup files and chunks reattached to the restored index.")
        except (RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            log("WARN drive backup index was not reattached: %s" % exc)

        imm_dump = None
        for name, p in plain.items():
            if name.startswith("immich.sql.gz"):
                imm_dump = p
        if imm_dump and args.with_immich:
            _stop_immich(log)
            log("restoring immich database...")
            with gzip.open(imm_dump, "rb") as gz:
                rc, out, err = _psql(psql, "immich", "postgres", super_pw, stdin_data=_FilteredDump(gz))
            if rc != 0:
                raise RuntimeError("immich restore failed: %s" % err.strip()[-400:])
            log("immich database restored")
        elif imm_dump:
            log("immich dump found; skipped (pass --with-immich to restore it)")

        _restore_config(cfg_files["config.toml"], TD_CONFIG)
        if restored_accounts is not None:
            _save_private_state(TD_ACCOUNTS, restored_accounts)
        if "rclone.conf" in cfg_files:
            _restore_config(cfg_files["rclone.conf"], TD_RCONF)
        if restore_bot_settings(boot, work):
            log("Telegram bot settings restored")
        try:
            if restore_catalog_snapshot(cfg_files):
                log("media read catalog restored")
        except Exception as e:
            log("WARN media read catalog not restored: %s" % e)
        log("config files restored")

        symlinks = []
        if "symlinks.json" in cfg_files:
            try:
                with open(cfg_files["symlinks.json"], "r", encoding="utf-8") as f:
                    symlinks = json.load(f) or []
            except Exception as e:
                log("WARN cannot read symlink manifest: %s" % e)
        if symlinks:
            log("restoring %d symlink(s)..." % len(symlinks))
            created, errors = _restore_symlinks(symlinks, log)
            log("symlinks restored: %d created, %d error(s)" % (created, errors))
            if errors:
                raise RuntimeError("Some Immich upload links could not be restored. See the restore log.")

        restore_backup_preferences(boot, key, cfg_files, work)
        copies = boot.get("media_copies")
        if args.with_immich and isinstance(copies, dict):
            restore_immich_media(copies, drive, getattr(args, "with_generated", False))
        save_status(running=False, ok=True, message="restore done", last_run=time.time(),
                    backup_id=date)
        log("restore done. Teldrive will start again in about 1 minute.")
        return 0
    except Exception as e:
        log("restore FAILED: %s" % e)
        save_status(running=False, ok=False, message="restore failed: %s" % e,
                    last_run=time.time(), backup_id=date)
        return 2
    finally:
        shutil.rmtree(work, ignore_errors=True)
        try:
            fcntl.flock(lf, fcntl.LOCK_UN)
            lf.close()
        except Exception:
            pass


def cmd_list(args):
    dates = []
    try:
        dates = sorted([d for d in os.listdir(BUNDLE_ROOT)
                        if os.path.isdir(os.path.join(BUNDLE_ROOT, d))])
    except Exception:
        pass
    boots = []
    try:
        boots = sorted([n for n in os.listdir(BOOTSTRAP_ROOT)
                        if n.startswith("teldrive-bootstrap-")])
    except Exception:
        pass
    print(json.dumps({"bundles": dates, "bootstraps": boots}, indent=2))
    return 0


def cmd_status(args):
    print(json.dumps({"config": load_cfg(), "status": load_status()}, indent=2))
    return 0


def prepare_local_database():
    psql = _pg_tool("psql")
    if not psql:
        raise RuntimeError("The Homedroid PostgreSQL client is missing. Install and start Immich in Homedroid.")
    if not _wait_pg(attempts=3):
        raise RuntimeError(homedroid_pg_startup_error())
    super_pw = _restore_pg_password(psql)

    def query(database, sql, user="postgres", password=super_pw):
        result = subprocess.run(
            psql + ["-X", "-w", "-h", "127.0.0.1", "-p", PG_PORT, "-U", user,
             "-d", database, "-v", "ON_ERROR_STOP=1", "-At"],
            input=sql, text=True, capture_output=True, timeout=15, env=_pg_env(password),
        )
        if result.returncode:
            raise RuntimeError("Could not prepare local PostgreSQL. Check that Homedroid PostgreSQL is ready.")
        return result.stdout.strip()

    role = query("postgres", "SELECT 1 FROM pg_roles WHERE rolname='teldrive';")
    owner = query("postgres", "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname='teldrive';")
    password = _read_id(STATE_PG_PASS)
    if (role and not password) or (owner and owner != "teldrive"):
        raise RuntimeError("A Teldrive role or database already exists. Use Restore from backup.")
    if not password:
        password = secrets.token_hex(32)
        os.makedirs(TD_STATE, mode=0o700, exist_ok=True)
        fd = os.open(STATE_PG_PASS, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(password + "\n")
    if not role:
        query("postgres", "CREATE ROLE teldrive LOGIN PASSWORD " + _sql_lit(password) + ";")
    query("postgres", "SELECT 1;", user="teldrive", password=password)
    if not owner:
        query("postgres", "CREATE DATABASE teldrive OWNER teldrive;")
    if query("teldrive", "SELECT 1 FROM pg_namespace WHERE nspname='teldrive';"):
        raise RuntimeError("The local Teldrive database already has a Teldrive schema. Use Restore from backup.")
    query("teldrive", "CREATE EXTENSION IF NOT EXISTS pg_trgm; CREATE EXTENSION IF NOT EXISTS pgcrypto;")
    return 0


def main():
    ap = argparse.ArgumentParser(description="Teldrive backup and restore engine")
    sub = ap.add_subparsers(dest="cmd")
    p_run = sub.add_parser("run")
    p_run.add_argument("--date", default=None)
    p_run.add_argument("--dest", action="append", default=None)
    p_restore = sub.add_parser("restore")
    source = p_restore.add_mutually_exclusive_group(required=True)
    source.add_argument("--from", dest="src")
    source.add_argument("--from-online", action="store_true")
    source.add_argument("--from-drive", dest="from_drive")
    p_restore.add_argument("--bundle-drive")
    p_restore.add_argument("--uploaded", action="store_true", help=argparse.SUPPRESS)
    p_restore.add_argument("--with-immich", action="store_true")
    p_restore.add_argument("--with-generated", action="store_true")
    sub.add_parser("prepare-local")
    sub.add_parser("repair-local-postgres-locks", help="preserve stale startup locks after force-stopping Homedroid")
    sub.add_parser("list")
    sub.add_parser("status")
    args = ap.parse_args()
    if args.cmd == "run":
        return cmd_run(args)
    if args.cmd == "restore":
        return cmd_restore(args)
    if args.cmd == "prepare-local":
        try:
            return prepare_local_database()
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            print(str(error) if isinstance(error, RuntimeError) else "Local database setup could not finish.", file=sys.stderr)
            return 1
    if args.cmd == "repair-local-postgres-locks":
        try:
            if not repair_homedroid_pg_locks():
                print("No PostgreSQL startup locks need repair.")
            else:
                print("Start Homedroid again and wait for Immich and PostgreSQL.")
            return 0
        except (RuntimeError, OSError, subprocess.SubprocessError) as error:
            print(str(error) if isinstance(error, RuntimeError) else "Offline PostgreSQL lock repair could not finish.", file=sys.stderr)
            return 1
    if args.cmd == "list":
        return cmd_list(args)
    if args.cmd == "status":
        return cmd_status(args)
    ap.print_help()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as e:
        log("error: %s" % e)
        sys.exit(1)
