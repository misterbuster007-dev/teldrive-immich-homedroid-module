#!/usr/bin/env python3
"""Loopback HTTP range server that serves verified locations for the stable mount.

rclone mounts this server as a read-only FUSE filesystem. Each request picks the
first readable verified location at the requested byte offset. The server never
writes, never promotes a backup, and never serves an unverified file.
"""
import argparse
import html
import http.server
import json
import os
import signal
import sys
import threading
import time
import urllib.parse

from media_read_catalog import MediaCatalog, MediaReadService, ReadError

CHUNK = 1024 * 1024


class MediaRangeHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    @property
    def service(self):
        return self.server.service

    @property
    def catalog(self):
        return self.server.catalog

    def _report(self, message):
        report = self.server.report
        if report:
            try:
                report(message)
            except OSError:
                pass

    def _send_bytes(self, code, body, content_type="text/plain; charset=utf-8", headers=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _relative(self):
        raw = urllib.parse.urlsplit(self.path).path
        decoded = urllib.parse.unquote(raw)
        return decoded.lstrip("/")

    def _listing(self, rel):
        prefix = rel.rstrip("/") + "/" if rel else ""
        entries = {}
        for path in self.catalog.list_paths():
            if not path.startswith(prefix):
                continue
            rest = path[len(prefix):]
            if "/" in rest:
                name = rest.split("/", 1)[0]
                entries[name + "/"] = True
            else:
                entries[rest] = False
        parts = ['<!doctype html><html><head><meta charset="utf-8"></head><body><ul>']
        for name in sorted(entries):
            label = html.escape(name)
            href = html.escape(urllib.parse.quote(name), quote=True)
            parts.append(f'<li><a href="{href}">{label}</a></li>')
        parts.append("</ul></body></html>")
        return "".join(parts).encode("utf-8")

    def do_HEAD(self):
        self._handle(send_body=False)

    def do_GET(self):
        self._handle(send_body=True)

    def _handle(self, send_body):
        rel = self._relative()
        if rel == "" or rel.endswith("/"):
            body = self._listing(rel.rstrip("/"))
            self._send_bytes(200, body, "text/html; charset=utf-8")
            return
        entry = self.catalog.get_file(rel)
        if not entry:
            self._send_bytes(404, b"File not found\n")
            return
        size = entry["size"]
        range_header = self.headers.get("Range")
        start, end = 0, size - 1
        partial = False
        if range_header:
            try:
                start, end = _parse_range(range_header, size)
                partial = True
            except ValueError:
                self._send_bytes(416, b"Invalid range\n",
                                 headers={"Content-Range": f"bytes */{size}"})
                return
        length = max(0, end - start + 1) if size else 0
        headers = {
            "Accept-Ranges": "bytes",
            "Last-Modified": self.date_time_string(int(entry.get("created") or time.time())),
        }
        if partial:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(length))
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        if not send_body or length == 0:
            return
        try:
            # Read the first chunk before the headers are committed to the stream.
            offset = start
            remaining = length
            first = self.service.read_range(rel, offset, min(CHUNK, remaining))
        except ReadError as error:
            self._report(f"read failed path={rel} offset={start}: {error}")
            # The 200/206 headers are already queued; close without a full body.
            self.close_connection = True
            return
        try:
            self.wfile.write(first)
            offset += len(first)
            remaining -= len(first)
            while remaining > 0:
                chunk = self.service.read_range(rel, offset, min(CHUNK, remaining))
                self.wfile.write(chunk)
                offset += len(chunk)
                remaining -= len(chunk)
        except (ReadError, BrokenPipeError, ConnectionResetError) as error:
            self._report(f"stream stopped path={rel} offset={offset}: {error}")
            self.close_connection = True


def _parse_range(header, size):
    if not header.startswith("bytes="):
        raise ValueError("unsupported unit")
    spec = header[6:].split(",", 1)[0].strip()
    if "-" not in spec:
        raise ValueError("bad range")
    left, right = spec.split("-", 1)
    if left == "":
        if right == "":
            raise ValueError("bad range")
        suffix = int(right)
        if suffix <= 0 or size == 0:
            raise ValueError("bad suffix")
        start = max(0, size - suffix)
        end = size - 1
    else:
        start = int(left)
        end = int(right) if right else size - 1
        if start < 0 or start >= size:
            raise ValueError("range starts after file")
        end = min(end, size - 1)
    if start > end:
        raise ValueError("empty range")
    return start, end


class MediaServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(catalog_path, roots, log_path=None, timeout=15.0):
    catalog = MediaCatalog(catalog_path)
    service = MediaReadService(catalog, roots, timeout=timeout)
    lock = threading.Lock()

    def report(message):
        if not log_path:
            return
        line = time.strftime("%Y-%m-%d %H:%M:%S ") + message + "\n"
        with lock:
            try:
                with open(log_path, "a", encoding="utf-8") as handle:
                    handle.write(line)
            except OSError:
                pass

    server = MediaServer(("127.0.0.1", 0), MediaRangeHandler)
    server.catalog = catalog
    server.service = service
    server.report = report
    return server


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--catalog", required=True)
    parser.add_argument("--roots", required=True)
    parser.add_argument("--port-file", required=True)
    parser.add_argument("--log", default=None)
    args = parser.parse_args()
    with open(args.roots, encoding="utf-8") as handle:
        roots = json.load(handle)
    if not isinstance(roots, dict):
        raise SystemExit("Invalid roots file")
    server = make_server(args.catalog, roots, args.log)
    port = server.server_address[1]
    temp = args.port_file + ".tmp"
    with open(temp, "w", encoding="utf-8") as handle:
        handle.write(str(port))
    os.replace(temp, args.port_file)

    def stop(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
