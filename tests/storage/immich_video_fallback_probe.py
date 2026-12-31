"""Run against the explicitly authorized disposable Immich account only."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import runpy
import shutil
import subprocess
import tempfile
import threading
import time
import sys

sys.path.insert(0, os.environ["PROBE_MODULE"])
from media_read_catalog import MediaCatalog, version_for_stat
from media_read_server import make_server


CONTROL = Path("/data/user/0/dev.homedroid/cache/immich-fallback-O6SDaX")
SOURCE = CONTROL / "stable-fallback-probe.mp4"
EMAIL = os.environ["PROBE_EMAIL"]
STORAGE = Path("/data/user/0/dev.homedroid/files/appdata/immich/storage")
MOUNT_NAME = ".immich-fallback-O6SDaX"


def report(message):
    print(message, flush=True)


def find_test_file(engine):
    sql = f"""
        SELECT json_build_object('id', a.id, 'path', a."originalPath", 'owner', u.id)
        FROM public.asset a JOIN public."user" u ON u.id=a."ownerId"
        WHERE u.email={engine["_sql_lit"](EMAIL)} AND a."originalFileName"={engine["_sql_lit"](SOURCE.name)}
          AND a."deletedAt" IS NULL AND u."deletedAt" IS NULL
    """
    rc, output, _ = engine["_psql"](engine["_pg_tool"]("psql"), "immich", "postgres",
                                    engine["_immich_password"](), sql=sql, timeout=8)
    if rc:
        raise RuntimeError("Could not verify the test asset owner")
    rows = output.splitlines()
    if not rows:
        return None
    if len(rows) != 1:
        raise RuntimeError("Test asset query did not identify exactly one asset")
    entry = json.loads(rows[0])
    raw = PurePosixPath(entry["path"])
    relative = raw.relative_to("/data") if raw.is_absolute() else raw
    path = STORAGE.joinpath(*relative.parts)
    if (relative.parts[0] not in {"upload", "library"} or entry["owner"] not in relative.parts
            or not path.resolve().is_relative_to(STORAGE.resolve()) or path.is_symlink()):
        raise RuntimeError("Test original is outside the expected disposable user storage")
    return entry["id"], path


def main():
    api_pid = os.environ["PROBE_IMMICH_PID"]
    if os.readlink("/proc/self/ns/mnt") != os.readlink(f"/proc/{api_pid}/ns/mnt"):
        raise RuntimeError("Run in the Immich API mount namespace")
    data = SOURCE.read_bytes()
    expected = hashlib.sha256(data).digest()
    context = subprocess.check_output(["ls", "-Zd", str(STORAGE)], text=True).split()[0]
    if not context.startswith("u:object_r:app_data_file:"):
        raise RuntimeError("Could not establish the Homedroid storage label")
    mount = STORAGE / MOUNT_NAME
    mount.mkdir(mode=0o755)
    process = None
    original = None
    stash = CONTROL / "original-preserved.mp4"
    worker = None
    server = None
    counts = {"primary": 0, "backup": 0}
    try:
        subprocess.run(["chown", "10276:10276", str(mount)], check=True)
        subprocess.run(["chcon", context, str(mount)], check=True)
        roots = {name: CONTROL / name for name in counts}
        catalog_path = CONTROL / "fixture-catalog.sqlite"
        catalog = MediaCatalog(catalog_path)
        for name, root in roots.items():
            root.mkdir(exist_ok=True)
            source = root / "probe.mp4"
            shutil.copyfile(SOURCE, source)
            checksum = hashlib.sha256(source.read_bytes()).hexdigest()
            register = catalog.put_primary if name == "primary" else catalog.put_replica
            register("probe.mp4", checksum, len(data), name, "fixture-" + name,
                     "probe.mp4", version_for_stat(source.stat()))
        server = make_server(catalog_path, roots)
        original_read = server.service._read_location

        def trace_read(path, location, offset, length):
            name = location["account"]
            if name == "primary" and (CONTROL / "primary-offline").exists():
                raise OSError("Disposable primary unavailable")
            value = original_read(path, location, offset, length)
            counts[name] += 1
            report(f"Verified read from {name}: {offset}-{offset + len(value) - 1}")
            return value

        server.service._read_location = trace_read
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        with (CONTROL / "mount.log").open("wb") as log:
            process = subprocess.Popen(
                [os.environ["TD_RCLONE"], "--config", "/dev/null", "mount", ":http:", str(mount),
                 "--http-url", f"http://127.0.0.1:{server.server_port}/", "--read-only", "--allow-other",
                 "--uid", "10276", "--gid", "10276", "--vfs-cache-mode", "off", "--buffer-size", "0",
                 "--vfs-read-chunk-size", "128k", "--vfs-read-chunk-size-limit", "128k"],
                env=dict(os.environ, XDG_CACHE_HOME=str(CONTROL / "cache")), stdout=log, stderr=log,
            )
            for _ in range(50):
                if os.path.ismount(mount):
                    break
                if process.poll() is not None:
                    raise RuntimeError("The temporary mount exited")
                time.sleep(0.1)
            if not os.path.ismount(mount):
                raise RuntimeError("The temporary mount did not start")
            engine = runpy.run_path(os.environ["TD_MODDIR"] + "/backup-engine.py")
            report("READY: upload the dummy video under the test account")
            deadline = time.monotonic() + 900
            while time.monotonic() < deadline:
                match = find_test_file(engine)
                if match:
                    asset, path = match
                    if path.is_file() and hashlib.sha256(path.read_bytes()).digest() == expected:
                        os.link(path, stash)
                        owner = path.stat()
                        label = subprocess.check_output(["ls", "-Zd", str(path.parent)], text=True).split()[0]
                        with tempfile.TemporaryDirectory(prefix=".fallback-link-", dir=path.parent) as temp:
                            link = Path(temp) / "link"
                            link.symlink_to(os.path.relpath(mount / "probe.mp4", path.parent))
                            os.lchown(link, owner.st_uid, owner.st_gid)
                            subprocess.run(["chcon", "-h", label, str(link)], check=True)
                            os.replace(link, path)
                        original = path
                        report("LINKED: disposable asset " + asset)
                        break
                time.sleep(1)
            else:
                raise RuntimeError("The authorized asset did not appear before the upload cutoff")
            deadline = time.monotonic() + 900
            while not (CONTROL / "finish").exists() and time.monotonic() < deadline:
                time.sleep(1)
            report("Totals: " + json.dumps(counts))
    finally:
        if original and original.is_symlink() and stash.is_file():
            if os.readlink(original) == os.path.relpath(mount / "probe.mp4", original.parent):
                os.replace(stash, original)
                report("Restored the original dummy upload before cleanup")
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        if server:
            server.shutdown()
            server.server_close()
            server.service.close()
        for attempt in range(10):
            if os.path.ismount(mount):
                subprocess.run(["umount", "-l", str(mount)])
                time.sleep(0.3)
        for attempt in range(10):
            try:
                mount.rmdir()
                report("Removed the disposable mount")
                break
            except OSError:
                if attempt == 9:
                    report("Disposable directory needs a final removal after the mount namespace exits")
                time.sleep(0.2)


if __name__ == "__main__":
    main()
