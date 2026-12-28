#!/usr/bin/env python3
"""Install and supervise the optional phone-local Immich ML service."""

import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request

VERSION = "3.2.4"
DIGEST = "sha256:b99cc09563934d0383861d33404a3364d76f61495cda5f9741b5cc68ded94dc8"
IMAGE = "immich-app/immich-machine-learning"
REGISTRY = "https://ghcr.io"
BASE = Path("/data/adb/immich-ml-v" + VERSION)
ROOT = BASE / "rootfs"
STATE = Path(os.environ.get("TD_STATE", "/data/adb/teldrive-immich/.state"))
ENABLED = STATE / "immich-ml.enabled"
URL = "http://127.0.0.2:3003"


def http_json(url):
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.load(response)


def server_version():
    try:
        value = http_json("http://127.0.0.1:2283/api/server/version")
        return ".".join(str(value[k]) for k in ("major", "minor", "patch"))
    except (OSError, ValueError, KeyError):
        return None


def healthy():
    try:
        with urllib.request.urlopen(URL + "/ping", timeout=2) as response:
            return response.read(16) == b"pong"
    except OSError:
        return False


def installed():
    try:
        return (BASE / "image-digest").read_text().strip() == DIGEST and (ROOT / "usr/src/immich_ml").is_dir()
    except OSError:
        return False


def status():
    return {"ok": True, "url": URL, "version": VERSION, "immichVersion": server_version(),
            "installed": installed(), "enabled": ENABLED.is_file(), "healthy": healthy()}


def registry(path):
    query = "service=ghcr.io&scope=repository:" + IMAGE + ":pull"
    with urllib.request.urlopen(REGISTRY + "/token?" + query, timeout=25) as response:
        token = json.load(response)["token"]
    request = urllib.request.Request(REGISTRY + "/v2/" + IMAGE + "/" + path, headers={
        "Authorization": "Bearer " + token, "Accept": "application/vnd.oci.image.manifest.v1+json",
    })
    return urllib.request.urlopen(request, timeout=35)


def install():
    if installed():
        return
    if BASE.exists():
        raise RuntimeError("The existing ML installation could not be verified.")
    if subprocess.check_output(["getprop", "ro.product.cpu.abi"], text=True).strip() != "arm64-v8a":
        raise RuntimeError("This ML image requires an ARM64 Android phone.")
    with registry("manifests/" + DIGEST) as response:
        raw = response.read()
    if "sha256:" + hashlib.sha256(raw).hexdigest() != DIGEST:
        raise RuntimeError("The ML image manifest failed verification.")
    layers = json.loads(raw)["layers"]
    magisk_busybox = Path("/data/adb/magisk/busybox")
    tar = [str(magisk_busybox), "tar"] if magisk_busybox.is_file() else ["tar"]
    with tempfile.TemporaryDirectory(prefix="immich-ml-staging-", dir=BASE.parent) as work:
        staged = Path(work) / "install"
        root = staged / "rootfs"
        root.mkdir(parents=True)
        for index, layer in enumerate(layers, 1):
            blob = Path(work) / "layer.tar.gz"
            sha = hashlib.sha256()
            with registry("blobs/" + layer["digest"]) as response, blob.open("wb") as output:
                while chunk := response.read(1024 * 1024):
                    sha.update(chunk)
                    output.write(chunk)
            if "sha256:" + sha.hexdigest() != layer["digest"]:
                raise RuntimeError("An ML image layer failed verification.")
            if layer["mediaType"] not in ("application/vnd.oci.image.layer.v1.tar+gzip",
                                          "application/vnd.docker.image.rootfs.diff.tar.gzip"):
                raise RuntimeError("Unsupported ML image layer format.")
            subprocess.run(tar + ["-xzf", str(blob), "-C", str(root)], check=True)
            blob.unlink()
            print(f"Verified image layer {index} of {len(layers)}.", flush=True)
        if not (root / "usr/src/immich_ml/__main__.py").is_file() or any(root.rglob(".wh.*")):
            raise RuntimeError("The ML image filesystem was incomplete.")
        (staged / "image-digest").write_text(DIGEST + "\n")
        staged.rename(BASE)


def run_image():
    for name in ("cache", "tmp"):
        path = ROOT / name
        path.mkdir(exist_ok=True)
        os.chown(path, 65534, 65534)
        path.chmod(0o700)
    dev = ROOT / "dev"
    dev.mkdir(exist_ok=True)
    for name, minor in (("null", 3), ("urandom", 9)):
        path = dev / name
        if not path.exists():
            os.mknod(path, stat.S_IFCHR | 0o666, os.makedev(1, minor))
            path.chmod(0o666)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.chroot(os.fsencode(ROOT)):
        raise OSError(ctypes.get_errno(), "Could not enter the ML filesystem")
    os.chdir("/usr/src")
    os.setgroups([3003])
    if libc.setgid(65534) or libc.setuid(65534):
        raise OSError(ctypes.get_errno(), "Could not drop ML process privileges")
    env = {"PATH": "/opt/venv/bin:/usr/local/bin:/usr/bin:/bin", "HOME": "/cache",
           "IMMICH_HOST": "127.0.0.2", "IMMICH_PORT": "3003", "MACHINE_LEARNING_WORKERS": "1",
           "MACHINE_LEARNING_CACHE_FOLDER": "/cache", "MACHINE_LEARNING_MODEL_ARENA": "false",
           "PYTHONDONTWRITEBYTECODE": "1"}
    python = "/opt/venv/bin/python"
    os.execve(python, [python, "-m", "immich_ml"], env)


def supervise():
    STATE.mkdir(parents=True, exist_ok=True)
    with (STATE / "immich-ml-service.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        while ENABLED.is_file() and installed():
            if healthy() or server_version() != VERSION:
                time.sleep(5)
                continue
            with (BASE / "service.log").open("ab") as log:
                child = subprocess.Popen([sys.executable, __file__, "run-image"], stdout=log,
                                         stderr=log, stdin=subprocess.DEVNULL, start_new_session=True)
            try:
                while ENABLED.is_file() and child.poll() is None:
                    time.sleep(2)
            finally:
                if child.poll() is None:
                    os.killpg(child.pid, signal.SIGTERM)
                    try:
                        child.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        os.killpg(child.pid, signal.SIGKILL)
                        child.wait()
            if ENABLED.is_file():
                time.sleep(5)


def enable():
    if server_version() != VERSION:
        raise RuntimeError("Start Immich 3.2.4 before enabling this matching ML image.")
    install()
    ENABLED.touch(mode=0o600)
    subprocess.Popen([sys.executable, __file__, "supervise"], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


if __name__ == "__main__":
    os.umask(0o077)
    {"enable": enable, "supervise": supervise, "run-image": run_image}[sys.argv[1]]()
