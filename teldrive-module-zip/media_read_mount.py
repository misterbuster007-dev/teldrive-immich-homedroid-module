#!/usr/bin/env python3
"""Start and check the read-only stable Immich mount.

The stable mount is an rclone HTTP mount backed by media_read_server.py. It is
placed at $STORAGE/.teldrive-stable with the Immich owner and label. Startup
fails if the path is an ordinary directory instead of an rclone mount.
"""
import argparse
import fcntl
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time

STABLE_NAME = ".teldrive-stable"
IMMICH_UID = 10276
CHUNK = "128k"


def stable_dir(storage):
    return os.path.join(storage, STABLE_NAME)


def stable_file_path(storage, relative):
    return os.path.join(stable_dir(storage), *relative.split("/"))


def device_roots(home):
    return os.path.join(home, ".stable-backups")


def build_roots(accounts, storage, home):
    """Map every account id to the folder that holds its immich/upload tree."""
    roots = {}
    for account in accounts.get("accounts", []) or []:
        acc_id = account.get("id")
        if not acc_id or not account.get("rclone_remote"):
            continue
        if account.get("role") == "primary" and account.get("mount"):
            roots[acc_id] = os.path.join(storage, account["mount"], "immich", "upload")
        elif account.get("role") == "backup":
            roots[acc_id] = os.path.join(device_roots(home), acc_id, "immich", "upload")
    return roots


def _mount_table():
    mounted = {}
    try:
        with open("/proc/mounts", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                fields = line.split()
                if len(fields) >= 3:
                    mounted[fields[1].replace("\\040", " ")] = fields[2]
    except OSError:
        pass
    return mounted


def is_rclone_mount(path):
    return _mount_table().get(os.path.normpath(path)) == "fuse.rclone"


def _storage_label(storage):
    if not os.path.exists("/system/bin/getprop"):
        return None
    try:
        out = subprocess.check_output(["ls", "-dZ", storage], text=True, timeout=5)
        for token in out.split():
            if token.startswith("u:object_r:"):
                return token
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _find_su():
    for candidate in (shutil.which("su"), "/data/data/com.termux/files/usr/bin/su"):
        if candidate and os.path.exists(candidate):
            return candidate
    return None


def readable_as_immich(path, expected_size=None):
    """Check the file is readable now, and as the Immich user on Android."""
    try:
        st = os.stat(path)
        if expected_size is not None and st.st_size != expected_size:
            return False
        with open(path, "rb") as handle:
            handle.read(1)
    except OSError:
        return False
    if not os.path.exists("/system/bin/getprop"):
        return True
    su = _find_su()
    if not su:
        return False
    command = "head -c 1 " + shlex.quote(path) + " > /dev/null 2>&1"
    try:
        result = subprocess.run([su, str(IMMICH_UID), "-c", command],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                timeout=25)
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _read_pid(path):
    try:
        with open(path, encoding="utf-8") as handle:
            pid = int(handle.read().strip())
        if pid > 1:
            with open(f"/proc/{pid}/cmdline", "rb") as handle:
                args = handle.read().split(b"\0")
            if any(os.path.basename(arg) == b"media_read_server.py" for arg in args):
                return pid
    except (OSError, ValueError):
        return None


def _write_json(path, data):
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, sort_keys=True)
    os.replace(temp, path)


def _stop_mount(path, fusermount=None):
    if not is_rclone_mount(path):
        return
    fusermount = fusermount or shutil.which("fusermount3") or shutil.which("fusermount")
    if fusermount:
        subprocess.run([fusermount, "-u", path], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=10)
    if is_rclone_mount(path):
        subprocess.run(["umount", path], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=10)
    if is_rclone_mount(path):
        subprocess.run(["umount", "-l", path], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=10)


class StableManager:
    def __init__(self, home, state, storage, accounts_file, rclone=None, rconf=None,
                 module_dir=None, python=None, log=None):
        self.home = home
        self.state = state
        self.storage = storage
        self.accounts_file = accounts_file
        self.module_dir = module_dir or os.path.dirname(os.path.abspath(__file__))
        self.python = python or sys.executable
        self.rclone = rclone or os.path.join(home, "bin", "rclone")
        self.rconf = rconf or os.path.join(home, "etc", "rclone.conf")
        self.log = log or os.path.join(home, "media-read.log")
        self.catalog = os.path.join(state, "media-catalog.sqlite")
        self.roots_file = os.path.join(state, "media-read-roots.json")
        self.port_file = os.path.join(state, "media-read-port")
        self.pid_file = os.path.join(state, "media-read-server.pid")
        self.lock_file = os.path.join(state, "media-read.lock")

    def _accounts(self):
        with open(self.accounts_file, encoding="utf-8") as handle:
            return json.load(handle)

    def _log(self, message):
        try:
            with open(self.log, "a", encoding="utf-8") as handle:
                handle.write(time.strftime("%Y-%m-%d %H:%M:%S ") + message + "\n")
        except OSError:
            pass

    def _ensure_backup_mounts(self, accounts):
        base = device_roots(self.home)
        os.makedirs(base, exist_ok=True)
        for account in accounts.get("accounts", []) or []:
            if account.get("role") != "backup" or not account.get("rclone_remote"):
                continue
            acc_id = account.get("id")
            if not acc_id or not self._safe_id(acc_id):
                continue
            path = os.path.join(base, acc_id)
            os.makedirs(path, exist_ok=True)
            if is_rclone_mount(path):
                continue
            # Older versions created these empty directories before mounting.
            # Remove only that exact empty scaffold. Preserve any local data.
            immich = os.path.join(path, "immich")
            upload = os.path.join(immich, "upload")
            if not any(os.path.islink(item) or os.path.ismount(item)
                       for item in (path, immich, upload)):
                for directory in (upload, immich):
                    try:
                        os.rmdir(directory)
                    except OSError:
                        pass
            log_file = os.path.join(self.home, "rclone-mount-backup-" + acc_id + ".log")
            result = subprocess.run(
                [self.rclone, "--config", self.rconf, "mount", account["rclone_remote"] + ":", path,
                 "--read-only", "--vfs-cache-mode", "off", "--buffer-size", "0",
                 "--vfs-read-chunk-size", CHUNK, "--vfs-read-chunk-size-limit", CHUNK,
                 "--timeout", "10s", "--contimeout", "5s", "--low-level-retries", "1",
                 "--retries", "1", "--daemon", "--log-file", log_file],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
            if result.returncode:
                self._log("backup read mount failed for " + acc_id)
            else:
                for _ in range(50):
                    if is_rclone_mount(path):
                        break
                    time.sleep(0.1)

    @staticmethod
    def _safe_id(value):
        return isinstance(value, str) and value and all(c.isalnum() or c in "._-" for c in value)

    def _ensure_server(self, roots):
        _write_json(self.roots_file, roots)
        pid = _read_pid(self.pid_file)
        digest = json.dumps(roots, sort_keys=True) + "|" + os.path.abspath(self.catalog)
        digest_file = os.path.join(self.state, "media-read-roots.digest")
        try:
            with open(digest_file, encoding="utf-8") as handle:
                old_digest = handle.read()
        except OSError:
            old_digest = None
        if pid and old_digest == digest:
            return
        if pid:
            self._kill_pid(pid)
        try:
            os.unlink(self.port_file)
        except OSError:
            pass
        with open(self.log, "ab") as log_handle:
            process = subprocess.Popen(
                [self.python, os.path.join(self.module_dir, "media_read_server.py"),
                 "--catalog", self.catalog, "--roots", self.roots_file,
                 "--port-file", self.port_file, "--log", self.log],
                stdin=subprocess.DEVNULL, stdout=log_handle, stderr=log_handle,
                start_new_session=True)
        with open(self.pid_file, "w", encoding="utf-8") as handle:
            handle.write(str(process.pid))
        for _ in range(100):
            if os.path.isfile(self.port_file):
                try:
                    port = int(open(self.port_file, encoding="utf-8").read().strip())
                    if port > 0:
                        with open(digest_file, "w", encoding="utf-8") as handle:
                            handle.write(digest)
                        return
                except (OSError, ValueError):
                    pass
            if process.poll() is not None:
                raise RuntimeError("The stable read server exited during startup")
            time.sleep(0.1)
        raise RuntimeError("The stable read server did not start")

    def _ensure_stable_mount(self, port):
        path = stable_dir(self.storage)
        port_marker = os.path.join(self.state, "media-read-mounted-port")
        if is_rclone_mount(path):
            try:
                with open(port_marker, encoding="utf-8") as handle:
                    old_port = handle.read().strip()
            except OSError:
                old_port = ""
            if old_port == str(port):
                return
            _stop_mount(path)
            if is_rclone_mount(path):
                raise RuntimeError("The stable mount still points to an old read server")
        if os.path.islink(path):
            raise RuntimeError("The stable path is a link, not a directory")
        os.makedirs(path, exist_ok=True)
        if os.listdir(path):
            raise RuntimeError("The stable path has files but is not an rclone mount")
        if os.geteuid() == 0 if hasattr(os, "geteuid") else False:
            try:
                os.chown(path, IMMICH_UID, IMMICH_UID)
            except OSError:
                pass
        try:
            os.chmod(path, 0o755)
        except OSError:
            pass
        label = _storage_label(self.storage)
        if label and os.path.exists("/system/bin/chcon"):
            subprocess.run(["chcon", label, path], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=10)
        log_file = os.path.join(self.home, "rclone-mount-stable.log")
        result = subprocess.run(
            [self.rclone, "--config", "/dev/null", "mount", ":http:", path,
             "--http-url", f"http://127.0.0.1:{port}/", "--read-only", "--allow-other",
             "--uid", str(IMMICH_UID), "--gid", str(IMMICH_UID),
             "--vfs-cache-mode", "off", "--buffer-size", "0",
             "--vfs-read-chunk-size", CHUNK, "--vfs-read-chunk-size-limit", CHUNK,
             "--dir-cache-time", "1s", "--timeout", "25s",
             "--low-level-retries", "1", "--retries", "1",
             "--daemon", "--log-file", log_file],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
        if result.returncode:
            raise RuntimeError("The stable rclone mount did not start")
        for _ in range(100):
            if is_rclone_mount(path):
                with open(port_marker, "w", encoding="utf-8") as handle:
                    handle.write(str(port))
                return
            time.sleep(0.1)
        raise RuntimeError("The stable path is not an rclone mount")

    def ensure(self):
        os.makedirs(self.state, mode=0o700, exist_ok=True)
        os.makedirs(self.home, exist_ok=True)
        with open(self.lock_file, "a", encoding="utf-8") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            accounts = self._accounts()
            roots = build_roots(accounts, self.storage, self.home)
            self._ensure_backup_mounts(accounts)
            self._ensure_server(roots)
            port = int(open(self.port_file, encoding="utf-8").read().strip())
            self._ensure_stable_mount(port)
        return True

    def _kill_pid(self, pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return
        for _ in range(30):
            try:
                os.kill(pid, 0)
            except OSError:
                return
            time.sleep(0.1)
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass

    def stop(self):
        _stop_mount(stable_dir(self.storage))
        pid = _read_pid(self.pid_file)
        if pid:
            self._kill_pid(pid)
        for name in ("media-read-server.pid", "media-read-port", "media-read-roots.digest", "media-read-mounted-port"):
            try:
                os.unlink(os.path.join(self.state, name))
            except OSError:
                pass
        base = device_roots(self.home)
        try:
            for name in os.listdir(base):
                path = os.path.join(base, name)
                if is_rclone_mount(path):
                    _stop_mount(path)
        except OSError:
            pass


def _from_env():
    home = os.environ.get("TD_HOME", "/data/adb/teldrive-immich")
    state = os.environ.get("TD_STATE", os.path.join(home, ".state"))
    storage = os.environ.get("TD_STORAGE") or os.environ.get("IMMICH_STORAGE") or \
        "/data/user/0/dev.homedroid/files/appdata/immich/storage"
    try:
        with open(os.path.join(state, "media_root"), encoding="utf-8") as handle:
            value = handle.read().strip()
        if value:
            storage = value
    except OSError:
        pass
    accounts = os.environ.get("TD_ACCOUNTS", os.path.join(home, "accounts.json"))
    return StableManager(
        home=home, state=state, storage=storage, accounts_file=accounts,
        rclone=os.environ.get("TD_RCLONE") or os.path.join(home, "bin", "rclone"),
        rconf=os.environ.get("TD_RCONF") or os.path.join(home, "etc", "rclone.conf"),
        module_dir=os.environ.get("TD_MODDIR") or os.path.dirname(os.path.abspath(__file__)),
        python=os.environ.get("TD_PY") or sys.executable,
        log=os.path.join(home, "media-read.log"),
    )


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--ensure", action="store_true")
    group.add_argument("--stop", action="store_true")
    args = parser.parse_args()
    manager = _from_env()
    try:
        if args.ensure:
            manager.ensure()
        else:
            manager.stop()
    except (OSError, ValueError, RuntimeError) as error:
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
