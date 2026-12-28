"""Verify real Telegram sign-in through an SSH loopback tunnel and disposable index."""

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import tempfile
import threading


PAGE = """<!doctype html>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Drive C recovery test</title>
<style>
body { max-width:32rem; margin:3rem auto; padding:0 1rem; font:1rem/1.5 system-ui }
input,button { padding:.45rem; margin:.4rem }
</style>
<h1>Drive C recovery test</h1>
<p>Sign in to the Telegram account that owns Drive C. This uses a temporary
database and keeps the existing rclone key.</p>
<form hidden><label><span id="label"></span> <input id="value" required></label>
<button>Continue</button></form>
<p id="status" role="status"></p><p id="message" role="status"></p>
<script>
const form = document.querySelector("form"), input = document.querySelector("#value");
const status = document.querySelector("#status"), message = document.querySelector("#message");
let step = null;
async function poll() {
  try {
    const r = await (await fetch("/status")).json();
    status.textContent = r.message;
    form.hidden = !r.step;
    if (r.step !== step) {
      step = r.step;
      input.value = "";
      input.type = step === "password" ? "password" : "text";
      input.autocomplete = step === "code" ? "one-time-code" : "off";
      document.querySelector("#label").textContent =
        ({phone:"Telegram phone number with country code", code:"Telegram code", password:"Telegram two-step password"})[step] || "";
    }
    if (!r.done) setTimeout(poll, 1200);
  } catch { status.textContent = "The recovery test connection closed."; }
}
form.onsubmit = async event => {
  event.preventDefault();
  const button = form.querySelector("button");
  button.disabled = true;
  try {
    const r = await (await fetch("/login", {method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({action:step === "phone" ? "start" : step, value:input.value})})).json();
    message.textContent = r.error || (r.step === "complete" ? "Signed in. Downloading the backup…" : "");
  } finally { input.value = ""; button.disabled = false; }
};
poll();
</script>"""


def verify(engine, bootstrap, password, drive="teldrive-c", port=18871):
    boot = json.loads(engine["_decrypt_bytes"](Path(bootstrap).read_bytes(), password))
    index = boot["drive_indexes"][drive]
    index["rows"]["sessions"] = []
    index["rows"]["bots"] = []
    before_key = index["api_key"]
    result = {"message": "Preparing the temporary drive recovery index.", "done": False}
    with tempfile.TemporaryDirectory(prefix="drive-signin-test-", dir="/data/local/tmp") as directory:
        work = Path(directory)
        endpoint = str(work / "login.sock")
        live_status = engine["STATUS_FILE"]
        engine["STATUS_FILE"] = str(work / "status.json")
        os.environ["TD_RESTORE_LOGIN_SOCKET"] = endpoint

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def send(self, value, content_type="application/json", code=200):
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(value)

            def do_GET(self):
                if self.headers.get("Host") != f"127.0.0.1:{port}":
                    return self.send(b"Forbidden", "text/plain", 403)
                if self.path == "/":
                    return self.send(PAGE.encode(), "text/html; charset=utf-8")
                if self.path == "/status":
                    stage = engine["load_status"]().get("reauth") or {}
                    body = dict(result, step=stage.get("step"))
                    if body["step"]:
                        body["message"] = "The temporary index needs a Telegram login."
                    return self.send(json.dumps(body).encode())
                self.send(b"Not found", "text/plain", 404)

            def do_POST(self):
                expected_origin = f"http://127.0.0.1:{port}"
                if (self.path != "/login" or self.headers.get("Host") != f"127.0.0.1:{port}"
                        or self.headers.get("Origin") != expected_origin
                        or self.headers.get_content_type() != "application/json"):
                    return self.send(b'{"error":"Forbidden"}', code=403)
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if not 0 < size < 8192:
                        raise ValueError
                    body = self.rfile.read(size)
                    with socket.socket(socket.AF_UNIX) as connection:
                        connection.settimeout(35)
                        connection.connect(endpoint)
                        connection.sendall(body + b"\n")
                        with connection.makefile("rb") as stream:
                            reply = stream.readline(8192)
                    return self.send(reply)
                except (OSError, ValueError):
                    return self.send(b'{"error":"Waiting for the recovery login."}', code=409)

        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            print(f"Drive C recovery test ready at http://127.0.0.1:{port}/", flush=True)
            session = engine["fetch_drive_bundle"](boot, drive, boot["date"], str(work), boot["files"])
            if not session or str(session["user_id"]) != str(index["rows"]["users"][0]["user_id"]):
                raise RuntimeError("The test did not obtain a new session for the selected drive.")
            if before_key != index["api_key"]:
                raise RuntimeError("The existing API key changed.")
            key = base64.b64decode(boot["key"])
            for name in boot["files"]:
                engine["decrypt_file"](str(work / name), str(work / name[:-4]), key)
            result.update(message="Sign-in passed. The existing key fetched and verified every bundle file.", done=True)
            print(result["message"], flush=True)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
            engine["STATUS_FILE"] = live_status
            os.environ.pop("TD_RESTORE_LOGIN_SOCKET", None)
