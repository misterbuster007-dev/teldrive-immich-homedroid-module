"""Disposable Android mount probe. Invoke as root in a new mount namespace."""
import ctypes
import hashlib
import http.server
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time


def main():
    if os.readlink("/proc/self/ns/mnt") == os.readlink("/proc/1/ns/mnt"):
        raise RuntimeError("Run the probe in a private mount namespace")
    if ctypes.CDLL(None, use_errno=True).mount(None, b"/", None, 0x44000, None):
        raise OSError(ctypes.get_errno(), "Cannot make the probe mount namespace private")

    data = hashlib.shake_256(b"dummy fixture").digest(512 * 1024)
    expected = hashlib.sha256(data).digest()
    sources = {"primary": data, "backup": data, "wrong": b"x" * len(data)}
    verified = [name for name, value in sources.items() if hashlib.sha256(value).digest() == expected]
    disabled = set()
    reads = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_HEAD(self):
            self.respond(False)

        def do_GET(self):
            self.respond(True)

        def respond(self, send_body):
            if self.path == "/":
                listing = b'<a href="dummy.bin">dummy.bin</a>'
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", str(len(listing)))
                self.end_headers()
                if send_body:
                    self.wfile.write(listing)
                return
            name = next((name for name in verified if name not in disabled), None)
            if self.path != "/dummy.bin" or name is None:
                self.send_error(404)
                return
            match = re.fullmatch(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
            start = int(match[1]) if match else 0
            end = min(int(match[2]), len(data) - 1) if match and match[2] else len(data) - 1
            if start > end:
                self.send_error(416)
                return
            self.send_response(206 if match else 200)
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Last-Modified", "Tue, 29 Dec 2026 10:00:00 GMT")
            if match:
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            self.end_headers()
            if send_body:
                reads.append((name, start, end))
                try:
                    self.wfile.write(sources[name][start:end + 1])
                except (BrokenPipeError, ConnectionResetError):
                    pass

    with tempfile.TemporaryDirectory(prefix="td-fallback-probe-", dir="/data/local/tmp") as tmp:
        work = Path(tmp)
        work.chmod(0o755)
        mount = work / "stable"
        mount.mkdir()
        with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                probe_mount(work, mount, server.server_port, data, disabled, reads)
            finally:
                server.shutdown()


def probe_mount(work, mount, port, data, disabled, reads):
    log_path = work / "mount.log"
    with log_path.open("wb") as log:
        process = subprocess.Popen(
            [os.environ["TD_RCLONE"], "--config", "/dev/null", "mount", ":http:", str(mount),
             "--http-url", f"http://127.0.0.1:{port}/", "--read-only", "--allow-other",
             "--uid", "10276", "--gid", "10276", "--vfs-cache-mode", "off", "--buffer-size", "0",
             "--vfs-read-chunk-size", "32k", "--vfs-read-chunk-size-limit", "32k",
             "--timeout", "3s", "--low-level-retries", "1", "--retries", "1"],
            env=dict(os.environ, XDG_CACHE_HOME=str(work / "cache")), stdout=log, stderr=log,
        )
        try:
            for _ in range(50):
                if os.path.ismount(mount):
                    break
                if process.poll() is not None:
                    raise RuntimeError(log_path.read_text()[-700:])
                time.sleep(0.1)
            if not os.path.ismount(mount):
                raise RuntimeError("Scratch mount did not start")
            path = mount / "dummy.bin"
            command = "cat " + str(path)
            result = subprocess.run(["su", "10276", "-c", command], capture_output=True, timeout=10)
            assert result.returncode == 0 and result.stdout == data, result.stderr[-250:]
            print("Full mount read passed as Immich UID")
            context = "u:r:untrusted_app:s0:c20,c257,c512,c768"
            exact = subprocess.run(["su", "-Z", context, "10276", "-c", command],
                                   capture_output=True, timeout=8)
            print("Full mount read with Immich SELinux context:", exact.returncode == 0 and exact.stdout == data)
            if exact.returncode:
                print(exact.stderr.decode(errors="replace").strip()[-250:])
            fd = os.open(path, os.O_RDONLY)
            try:
                assert os.pread(fd, 1024, 0) == data[:1024]
                disabled.add("primary")
                before = len(reads)
                assert os.pread(fd, 4096, 250000) == data[250000:254096]
                assert any(name == "backup" and start <= 250000 <= end for name, start, end in reads[before:])
                print("Verified backup served an uncached read at offset 250000 on the same open file")
                disabled.add("backup")
                try:
                    os.pread(fd, 1024, 450000)
                except OSError:
                    print("Both verified sources unavailable: read failed, incorrect same-size copy was excluded")
                else:
                    raise AssertionError("Expected read failure after all verified sources were disabled")
            finally:
                os.close(fd)
        finally:
            process.terminate()
            try:
                process.wait(timeout=8)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            if os.path.ismount(mount):
                subprocess.run(["umount", "-l", str(mount)], check=True)


if __name__ == "__main__":
    main()
