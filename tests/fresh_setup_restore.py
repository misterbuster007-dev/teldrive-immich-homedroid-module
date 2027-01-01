"""Integration smoke test for an empty, disposable local PostgreSQL cluster."""

import argparse
import base64
import gzip
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tomllib
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch


MODULE = Path(__file__).resolve().parents[1] / "teldrive-module-zip"
sys.path.insert(0, str(MODULE))
import telegram_recovery


def recover_from_unpinned_telegram_chat(request, encrypted):
    """Run the actual wizard recovery flow with a disposable Telegram transport."""
    events = []
    decoy = SimpleNamespace(name="unrelated.enc", size=len(encrypted))
    recovery = SimpleNamespace(name="teldrive-bootstrap-20261227.enc", size=len(encrypted))
    stamp = datetime(2026, 12, 27, tzinfo=timezone.utc)

    class RpcError(Exception):
        pass

    class PasswordRequired(RpcError):
        pass

    class Client:
        def __init__(self, session, app_id, app_hash, **kwargs):
            assert app_id == 12345 and kwargs["receive_updates"] is False

        async def connect(self):
            pass

        async def disconnect(self):
            pass

        async def send_code_request(self, phone):
            assert phone == "+12345678901"
            events.append("code")
            return SimpleNamespace(phone_code_hash="fixture-code-reference")

        async def sign_in(self, **kwargs):
            if "code" in kwargs:
                assert kwargs["phone_code_hash"] == "fixture-code-reference"
                raise PasswordRequired()
            assert kwargs["password"] == "fixture-two-step"
            events.append("authorized")

        async def get_input_entity(self, chat):
            assert chat == "@fixture_backup_bot"
            return "fixture-chat"

        async def iter_messages(self, chat, *, filter, limit):
            assert chat == "fixture-chat" and limit == 120
            yield SimpleNamespace(id=1, file=decoy, date=stamp)
            yield SimpleNamespace(id=2, file=recovery, date=stamp, media="fixture-document")

        async def iter_download(self, document, *, file_size):
            assert document == "fixture-document" and file_size == len(encrypted)
            yield encrypted

        async def log_out(self):
            events.append("logout")

    errors = SimpleNamespace(RPCError=RpcError, SessionPasswordNeededError=PasswordRequired,
                             FloodWaitError=type("FloodWait", (RpcError,), {}),
                             PhoneCodeExpiredError=type("ExpiredCode", (RpcError,), {}),
                             PhoneCodeInvalidError=type("InvalidCode", (RpcError,), {}),
                             PasswordHashInvalidError=type("InvalidPassword", (RpcError,), {}))
    types = SimpleNamespace(InputMessagesFilterDocument=object)
    with patch.object(telegram_recovery, "_client_library", return_value=(Client, object, errors, types)):
        def call(action, value="", **fields):
            status, response, _ = request("/api/backup/telegram", {"action": action, "value": value, **fields})
            return status, response

        assert call("select", "2")[0] == 400
        assert call("start", "+12345678901", appId="12345", appHash="a" * 32)[1]["step"] == "code"
        assert call("code", "12345")[1]["step"] == "password"
        assert call("password", "fixture-two-step")[1]["step"] == "chat"
        assert [item["id"] for item in call("list", "@fixture_backup_bot")[1]["files"]] == ["2"]
        assert call("select", "1")[0] == 400
        answer = call("select", "2")[1]
        assert answer["step"] == "complete"
        assert base64.b64decode(answer["bootstrapEnc"]) == encrypted
        assert events == ["code", "authorized", "logout"]
        assert call("select", "2")[0] == 400
        return answer["bootstrapEnc"]


def check_media_round_trip(engine, root):
    mover = runpy.run_path(str(MODULE / "immich-teldrive-mover.py"))
    source = root / "storage"
    restored = root / "restored-media"
    remote_root = root / "media-remote"
    folders = {"upload": "original.jpg", "profile": "avatar.jpg",
               "thumbs": "preview.webp", "encoded-video": "video.mp4"}
    for folder, filename in folders.items():
        (source / folder).mkdir(exist_ok=True)
        (restored / folder).mkdir(parents=True)
        (source / folder / filename).write_bytes(folder.encode())
        (source / folder / ".immich").touch()
    (source / "upload" / "already-on-drive.jpg").symlink_to("original.jpg")
    (restored / "profile" / "avatar.jpg").write_bytes(b"existing avatar")
    config = root / ".state" / "backup-config.json"
    manifest = root / ".state" / "immich-media-copies.json"

    def local_copy(argv, **kwargs):
        assert argv[3] == "copy"
        def path(value):
            return remote_root / value.split(":", 1)[1] if ":" in value else Path(value)

        src, dst = map(path, argv[4:6])
        for item in src.rglob("*"):
            if item.is_file() and not item.is_symlink() and item.name != ".immich":
                target = dst / item.relative_to(src)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(item, target)
        return subprocess.CompletedProcess(argv, 0)

    restore_media = engine["restore_immich_media"]
    with patch.object(subprocess, "run", side_effect=local_copy), \
            patch("urllib.request.urlopen", side_effect=lambda *args, **kwargs: io.BytesIO(b"ready")), \
            patch.dict(restore_media.__globals__, {"_media_root": lambda: str(restored)}):
        config.write_text(json.dumps({"copy_generated": True}))
        mover["copy_immich_media"]([("archive", "archive")], transfers=1)
        copies = json.loads(manifest.read_text())
        assert set(copies["archive"]) == folders.keys()
        restore_media(copies, "archive", False)
        assert (restored / "upload" / "original.jpg").read_bytes() == b"upload"
        assert (restored / "profile" / "avatar.jpg").read_bytes() == b"existing avatar"
        assert not list((restored / "thumbs").iterdir())
        assert not list((restored / "encoded-video").iterdir())
        assert not (restored / "upload" / "already-on-drive.jpg").exists()
        restore_media(copies, "archive", True)
        assert (restored / "thumbs" / "preview.webp").read_bytes() == b"thumbs"
        assert (restored / "encoded-video" / "video.mp4").read_bytes() == b"encoded-video"
        assert not (restored / "thumbs" / ".immich").exists()
    config.unlink()
    manifest.unlink()


def check_recovery_login(engine, directory):
    endpoint = str(directory / "auth.sock")
    handler = engine["wait_for_drive_login"]
    namespace = handler.__globals__
    original = namespace["recovery_http"]
    responses = []
    calls = []

    def telegram(_url, path, body=None, token=None):
        calls.append(path)
        if path.endswith("/start"):
            return 201, {"flowId": "fixture-flow"}
        if path.endswith("/verify-code"):
            return 202, {}
        if path.endswith("/verify-password"):
            return 200, {"accessToken": body["password"]}
        return 200, {"userId": 42 if token == "right-account" else 99}

    def serve():
        try:
            handler(endpoint, "http://127.0.0.1:12345", 42, "archive")
            responses.append("ok")
        except Exception as error:
            responses.append(error)

    def send(action, value):
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(4)
            client.connect(endpoint)
            client.sendall(json.dumps({"action": action, "value": value}).encode() + b"\n")
            with client.makefile("rb") as stream:
                return json.loads(stream.readline())

    namespace["recovery_http"] = telegram
    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        for _ in range(50):
            if Path(endpoint).exists():
                break
            time.sleep(0.02)
        assert send("start", "+12345678901")["step"] == "code"
        assert send("code", "12345")["step"] == "password"
        wrong = send("password", "wrong-account")
        assert not wrong["ok"] and wrong["step"] == "phone"
        assert send("start", "+12345678901")["ok"]
        assert send("code", "12345")["ok"]
        assert send("password", "right-account")["step"] == "complete"
        thread.join(timeout=5)
        assert responses == ["ok"] and not Path(endpoint).exists()
        assert "/v1/api-keys" not in calls
    finally:
        if thread.is_alive() and Path(endpoint).exists():
            send("cancel", "")
            thread.join(timeout=5)
        namespace["recovery_http"] = original


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cluster", required=True, type=Path)
    args = parser.parse_args()
    if not (args.cluster / "PG_VERSION").is_file() or not (args.cluster / "postmaster.pid").is_file():
        parser.error("Pass the local disposable cluster directory.")

    def sql(database, statement):
        return subprocess.check_output(
            ["psql", "-XAtw", "-h", "127.0.0.1", "-U", "postgres", "-d", database,
             "-v", "ON_ERROR_STOP=1", "-c", statement], text=True,
        ).strip()

    actual = sql("postgres", "SHOW data_directory;")
    if Path(actual).resolve() != args.cluster.resolve():
        parser.error("The server on port 5432 is not the specified test cluster.")
    if sql("postgres", "SELECT 1 FROM pg_database WHERE datname IN ('teldrive','immich');"):
        parser.error("The specified cluster is not empty.")

    with tempfile.TemporaryDirectory(prefix="teldrive-fresh-") as directory:
        root = Path(directory)
        config = root / ".teldrive" / "config.toml"
        state = root / ".state"
        state.mkdir()
        (state / "immich_db_pass.txt").write_text("disposable")
        storage = root / "storage"
        (storage / "upload").mkdir(parents=True)
        os.environ.update(TD_HOME=str(root), TD_STATE=str(state), TD_CONFIG=str(config),
                          TD_ACCOUNTS=str(root / "accounts.json"), TD_STORAGE=str(storage))
        wizard = runpy.run_path(str(MODULE / "wizard-server.py"))
        wizard["handle_first_run_setup"].__globals__["teldrive_bin"] = lambda: None
        server = wizard["ThreadingHTTPServer"](("127.0.0.1", 0), wizard["Handler"])
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        cookie = None
        immich_process = None

        def request(path, body=None, host=None):
            connection = http.client.HTTPConnection(*server.server_address, timeout=30)
            headers = {"Content-Type": "application/json"}
            if host:
                headers["Host"] = host
            if cookie:
                headers["Cookie"] = cookie
            connection.request("POST" if body is not None else "GET", path,
                               None if body is None else json.dumps(body), headers)
            response = connection.getresponse()
            payload = response.read()
            result = json.loads(payload) if response.getheader("Content-Type", "").startswith("application/json") else {}
            header = response.getheader("Set-Cookie", "")
            connection.close()
            return response.status, result, header.split(";", 1)[0]

        try:
            assert request("/api/auth/status")[1]["setupRequired"]
            assert request("/api/status")[0] == 401
            code, _, cookie = request("/api/auth/setup", {"username": "tester", "password": "setup-password"})
            assert code == 200 and request("/api/status")[1]["firstRun"]
            code, result, _ = request("/api/first-run", {"appId": 123, "appHash": "fixture", "dbMode": "local"})
            assert code == 200, result
            assert "sslmode=disable" in config.read_text()
            assert "encryption-required = true" in config.read_text()
            assert not request("/api/status")[1]["firstRun"]
            assert request("/api/auth/reset", {"username": "tester", "password": "reset-password"},
                           host="other.example")[0] == 403
            code, _, reset_cookie = request("/api/auth/reset", {"username": "tester", "password": "reset-password"})
            assert code == 200 and request("/api/status")[0] == 401
            cookie = reset_cookie
            assert request("/api/status")[0] == 200
            assert request("/api/access", {"minutes": 45, "networks": ["wifi"]})[0] == 200
            assert wizard["wizard_open"](network="wifi") and not wizard["wizard_open"](network="tailscale")
            assert request("/api/access", {"minutes": 15, "networks": ["wifi", "tailscale"]})[0] == 200
            assert wizard["wizard_open"](network="wifi") and wizard["wizard_open"](network="tailscale")
            assert not wizard["wizard_open"]()
            assert wizard["remote_network"]("100.94.0.2", "100.94.0.3") == "tailscale"
            assert wizard["remote_network"]("8.8.8.8", "100.94.0.3") is None
            assert request("/api/access", {"close": True})[0] == 200
            assert not wizard["wizard_open"](network="wifi")
            print("Fresh wizard login, loopback reset, and local PostgreSQL setup passed.")

            settings = wizard["handle_first_run_setup"].__globals__
            initial = request("/api/layout", {"accounts": [{"id": "a", "role": "primary"}]})[1]
            assert initial["ok"] and not initial["staged"], initial
            active_layout = json.loads((root / "accounts.json").read_text())
            active_id = active_layout["accounts"][0]["id"]
            original_check = settings["handle_precheck"]
            original_rclone = settings["rclone_bin"]
            original_key_health = settings["storage_key_health"]
            fake_rclone = root / "rclone"
            fake_rclone.write_text("#!/bin/sh\nexit 0\n")
            fake_rclone.chmod(0o700)
            settings["handle_precheck"] = lambda: (200, {"ok": True})
            settings["rclone_bin"] = lambda: str(fake_rclone)
            settings["storage_key_health"] = lambda _: ("ready", None)
            draft = {"accounts": [{"id": active_id, "role": "primary"}, {"role": "backup"}]}
            code, staged, _ = request("/api/layout", draft)
            assert code == 200 and staged["staged"], staged
            assert json.loads((root / "accounts.json").read_text()) == active_layout
            assert request("/api/check-connection", {"accountId": staged["accounts"][1]["id"]})[1]["ok"]
            assert request("/api/apply-layout", {"plan": False})[0] == 409
            assert request("/api/apply-layout", {"plan": True})[1]["started"]
            for _ in range(100):
                result = request("/api/apply-status")[1]
                if not result["running"]:
                    break
                time.sleep(0.05)
            assert result["ok"], result
            assert json.loads((root / "accounts.json").read_text()) == active_layout
            draft["accounts"][1]["telegram_username"] = "another_fixture"
            assert request("/api/layout", draft)[1]["staged"]
            assert request("/api/apply-layout", {"plan": False})[0] == 409
            (state / "layout-pending.json").unlink()
            settings["handle_precheck"] = original_check
            settings["rclone_bin"] = original_rclone
            settings["storage_key_health"] = original_key_health
            print("Storage draft, account connection check, and stale preview rejection passed.")

            engine = runpy.run_path(str(MODULE / "backup-engine.py"))
            pg_image = root / "images" / "immich-postgres"
            pg_data = root / "appdata" / "immich" / "postgres"
            with socket.socket() as spare_port:
                spare_port.bind(("127.0.0.1", 0))
                diagnostic_port = str(spare_port.getsockname()[1])
            pg_socket = pg_image / "run" / "postgresql" / (".s.PGSQL." + diagnostic_port)
            postgres_error = engine["homedroid_pg_startup_error"]
            with patch.dict(postgres_error.__globals__, {"PG_PORT": diagnostic_port}):
                pg_data.mkdir(parents=True)
                pg_socket.parent.mkdir(parents=True)
                (pg_data / "postmaster.pid").write_text(str(os.getpid()))
                Path(str(pg_socket) + ".lock").write_text(str(os.getpid()))
                assert "postmaster.pid, " + pg_socket.name + ".lock" in postgres_error(str(pg_image))
                with socket.socket(socket.AF_UNIX) as fixture_socket:
                    fixture_socket.bind(str(pg_socket))
                    fixture_socket.listen(1)
                    assert "socket responds" in postgres_error(str(pg_image))
            print("PostgreSQL diagnosis distinguishes a reused PID from a listening socket.")
            check_media_round_trip(engine, root)
            assert request("/api/backup")[1]["lastMediaCopy"] > 0
            print("Local media backup and restore, with optional thumbnails and videos, passed with simulated rclone.")
            check_recovery_login(engine, root)
            print("Isolated Telegram sign-in rejected the wrong account and kept the existing API key.")
            restore = engine["cmd_restore"]
            restore_env = restore.__globals__
            restore_env["_kill_teldrive"] = lambda: None
            restore_env["_stop_immich"] = lambda log: None
            psql_call = restore_env["_psql"]

            def fixture_psql(*args, **kwargs):
                result = psql_call(*args, **kwargs)
                if result[0]:
                    print(result[2], flush=True)
                return result

            restore_env["_psql"] = fixture_psql
            key = b"fixture" * 4 + b"test"
            files = {}
            parts = []
            date = "20261227"
            drive_root = root / "drive-fixture"
            bundle = drive_root / "backups" / date
            bundle.mkdir(parents=True)

            def encrypt(name, data):
                source = root / "plain"
                source.write_bytes(data)
                encrypted = bundle / name
                engine["encrypt_file"](str(source), str(encrypted), key)
                files[name] = encrypted.stat().st_size
                parts.append({"name": name, "part": name + ".1", "file_id": name})

            config_contents = config.read_bytes()
            local = tomllib.loads(config_contents.decode())
            password = engine["parse_db_url"](config_contents.decode())["password"]
            storage_schema = """
            CREATE SCHEMA teldrive AUTHORIZATION teldrive;
            SET ROLE teldrive;
            CREATE TABLE teldrive.users (user_id bigint PRIMARY KEY, disabled_at timestamptz);
            CREATE TABLE teldrive.sessions (user_id bigint, revoked_at timestamptz, created_at timestamptz);
            CREATE TABLE teldrive.api_keys (user_id bigint, secret_hash bytea, revoked_at timestamptz, expires_at timestamptz);
            CREATE TABLE teldrive.bots (user_id bigint, enabled boolean);
            CREATE TABLE teldrive.channels (user_id bigint, channel_id bigint);
            CREATE TABLE teldrive.files (id integer PRIMARY KEY, user_id bigint, parent_id integer, name text, kind text, status text, size bigint, generation bigint DEFAULT 1);
            CREATE TABLE teldrive.file_parts (file_id integer, channel_id bigint, part_no integer, PRIMARY KEY (file_id, part_no));
            """
            sql("teldrive", storage_schema)
            archive = io.BytesIO()
            with tarfile.open(fileobj=archive, mode="w:gz") as tar:
                links = json.dumps([{"rel": "test.jpg", "target": "../teldrive-a/immich/upload/test.jpg"}])
                preferences = json.dumps({"nightly": True, "hour": 7, "keep": 0, "destinations": ["bot", "archive"]})
                for name, content in {"config.toml": config_contents, "symlinks.json": links.encode(),
                                      "backup-preferences.json": preferences.encode()}.items():
                    member = tarfile.TarInfo(name)
                    member.size = len(content)
                    tar.addfile(member, io.BytesIO(content))
            encrypt("configs.tar.gz.enc", archive.getvalue())
            for name in ("teldrive", "immich"):
                dump = b"SET transaction_timeout = 0;\nCREATE TABLE restored_fixture (id integer);\nINSERT INTO restored_fixture VALUES (42);\n"
                assert engine["_FilteredDump"](io.BytesIO(dump)).read() == dump.split(b"\n", 1)[1]
                if name == "teldrive":
                    dump += b"DROP SCHEMA IF EXISTS teldrive CASCADE;\n" + storage_schema.encode()
                encrypt(name + ".sql.gz.enc", gzip.compress(dump))
            api_key = "td_fixture_api_key"
            key_hash = hashlib.sha256(api_key.encode()).hexdigest()
            sql("teldrive", f"""
                INSERT INTO teldrive.users VALUES (1), (2);
                INSERT INTO teldrive.sessions VALUES (1, NULL, now()), (2, NULL, now());
                INSERT INTO teldrive.api_keys VALUES (1, decode('{key_hash}', 'hex'), NULL, NULL);
                INSERT INTO teldrive.channels VALUES (1, 21), (2, 22);
                INSERT INTO teldrive.files VALUES
                    (1, 1, NULL, 'backups', 'folder', 'active', NULL),
                    (2, 1, 1, '{date}', 'folder', 'active', NULL),
                    (3, 1, NULL, 'private.jpg', 'file', 'active', 50),
                    (4, 2, NULL, 'backups', 'folder', 'active', NULL),
                    (90, 1, NULL, 'own.jpg', 'file', 'trashed', 10),
                    (91, 2, NULL, 'someone-else.jpg', 'file', 'trashed', 10);
            """)
            for idx, (name, size) in enumerate(files.items(), 5):
                sql("teldrive", f"""
                    INSERT INTO teldrive.files VALUES ({idx}, 1, 2, '{name}', 'file', 'active', {size});
                    INSERT INTO teldrive.file_parts VALUES ({idx}, 21, 1);
                """)
            Path(engine["TD_RCONF"]).parent.mkdir(parents=True, exist_ok=True)
            Path(engine["TD_RCONF"]).write_text(f"[archive]\ntype = teldrive\napi_host = http://127.0.0.1:8090\napi_key = {api_key}\n")
            assert engine["drive_trash_entries"]("archive") == [{"id": 90, "name": "own.jpg", "kind": "file"}]
            mini = engine["export_drive_index"](date, config_contents.decode(), "archive", files)
            assert mini["rows"]["users"] == [{"user_id": 1, "disabled_at": None}]
            assert mini["rows"]["channels"] == [{"user_id": 1, "channel_id": 21}]
            assert {row["name"] for row in mini["rows"]["files"]} == {"backups", date, *files}
            config_example = engine["scratch_config"](
                config_contents.decode(), "postgresql://scratch@127.0.0.1/scratch", 34567, directory
            )
            config_example = tomllib.loads(Path(config_example).read_text())
            assert config_example["http"]["address"] == "127.0.0.1:34567"
            assert config_example["security"]["data-key"] == local["security"]["data-key"]
            assert password not in config_example["database"]["url"]
            assert not config_example["jobs"]["run-workers"]
            boot = {
                "format": engine["FORMAT"], "key": base64.b64encode(key).decode(),
                "date": date, "files": files, "destinations": ["bot", "archive"],
                "parts": parts, "bot": {"token": "123456:fixture_only", "chat_id": "987654321", "digest_hour": 6},
            }
            boot_file = bundle.parent / "bootstrap.json"
            boot_file.write_text(json.dumps(boot))
            online_url = "postgresql://postgres:disposable@127.0.0.1:5432/postgres"
            os.environ["BOOTSTRAP_PASSWORD"] = "test-bootstrap-password"
            os.environ["ONLINE_DB_URL"] = online_url
            assert engine["push_bootstrap_online"](date, str(boot_file), {}, print)
            retrieved = Path(engine["pull_bootstrap_online"](print))
            assert engine["read_bootstrap_file"](retrieved) == boot
            restore_env["bot_get_file"] = lambda token, name: (bundle / name).read_bytes()
            rclone = root / "rclone"
            rclone.write_text('#!/bin/sh\nwhile [ "$#" -gt 0 ] && [ "$1" != copyto ]; do shift; done\n'
                              '[ "$#" -eq 3 ] || exit 1\ncp -- "$TD_TEST_DRIVE/${2#*:}" "$3"\n')
            rclone.chmod(0o700)
            os.environ["TD_TEST_DRIVE"] = str(drive_root)
            restore_env["TD_RCLONE"] = str(rclone)
            config.unlink()
            encrypted = engine["_encrypt_bytes"](json.dumps(boot).encode(), "test-bootstrap-password")
            upload = {"bootstrapEnc": recover_from_unpinned_telegram_chat(request, encrypted)}
            assert request("/api/backup/inspect", {**upload, "password": "wrong"})[0] == 400
            code, inspected, _ = request("/api/backup/inspect", {**upload, "password": "test-bootstrap-password"})
            assert code == 200 and inspected["hasImmich"]
            assert [source["id"] for source in inspected["sources"]] == ["bot", "archive"]
            assert not inspected["sources"][1]["available"]
            boot_file = root / "selected-from-telegram.enc"
            boot_file.write_bytes(base64.b64decode(upload["bootstrapEnc"]))
            args = argparse.Namespace(src=str(boot_file), from_online=False,
                                      from_drive=None, bundle_drive=None, with_immich=True)
            assert restore(args) != 0 and not config.exists()
            assert not sql("teldrive", "SELECT to_regclass('restored_fixture');")
            sql("postgres", "DROP DATABASE teldrive;")
            sql("postgres", "DROP ROLE teldrive;")
            sql("postgres", "CREATE DATABASE immich;")
            # Recreate the database and rotate the role password as Immich Clear Data can do.
            # Keep the module's saved password stale until real authentication discovers the new one.
            sql("postgres", "ALTER ROLE postgres PASSWORD 'disposable-after-clear';")
            os.environ["PGPASSWORD"] = "disposable-after-clear"
            immich_process = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(180)", "immich-server"],
                env=dict(os.environ, DB_PASSWORD="disposable-after-clear"),
            )
            assert (state / "immich_db_pass.txt").read_text().strip() == "disposable"
            with patch.dict(restore_env, {"dump_db": Mock(side_effect=OSError("fixture disk full"))}):
                assert restore(args) != 0
            assert (state / "immich_db_pass.txt").read_text().strip() == "disposable-after-clear"
            assert (state / "immich_db_pass.txt").stat().st_mode & 0o777 == 0o600
            assert not sql("postgres", "SELECT 1 FROM pg_database WHERE datname='teldrive';")
            assert restore(args) == 0
            assert sql("teldrive", "SELECT id FROM restored_fixture;") == "42"
            assert sql("immich", "SELECT id FROM restored_fixture;") == "42"
            snapshots = list((root / "backups").glob("pre-restore-*/immich.sql.gz"))
            assert len(snapshots) == 1 and gzip.decompress(snapshots[0].read_bytes())
            assert config.read_bytes() == config_contents
            assert (storage / "upload" / "test.jpg").is_symlink()
            bot_settings = state / "telegram.conf"
            assert bot_settings.stat().st_mode & 0o777 == 0o600
            assert engine["load_bot_creds"]() == ("123456:fixture_only", "987654321")
            assert engine["load_bot_settings"]()["digest_hour"] == "6"
            assert engine["load_cfg"]()["hour"] == 7 and engine["load_cfg"]()["keep"] == 0
            assert engine["get_key"]() == key
            assert (state / "bootstrap-pass.txt").read_text() == "test-bootstrap-password"
            assert request("/api/status")[0] == 200
            sql("teldrive", "DROP TABLE restored_fixture;")
            args.src, args.from_drive, args.with_immich = None, "archive", False
            assert restore(args) == 0
            assert sql("teldrive", "SELECT id FROM restored_fixture;") == "42"
            sql("postgres", "DROP DATABASE teldrive;")
            sql("postgres", "DROP ROLE teldrive;")
            mini["hashes"] = {name: hashlib.sha256((bundle / name).read_bytes()).hexdigest() for name in files}
            saved = engine["write_bootstrap"](date, key, config_contents.decode(), None, files,
                                               {"destinations": ["archive"]}, {"archive": mini})
            saved_bytes = Path(saved).read_bytes()
            assert saved_bytes.startswith(engine["MAGIC"]) and api_key.encode() not in saved_bytes
            assert not (Path(saved).parent / "latest.json").exists()
            code, inspected, _ = request("/api/backup/inspect", {
                "bootstrapEnc": base64.b64encode(saved_bytes).decode(), "password": "test-bootstrap-password"
            })
            assert code == 200 and inspected["sources"][0]["available"]

            server_fixture = root / "teldrive-fixture"
            schema = storage_schema.replace(" AUTHORIZATION teldrive", "").replace("SET ROLE teldrive;", "")
            server_fixture.write_text(
                "#!" + sys.executable + "\n"
                "import sys, subprocess, tomllib\n"
                "from http.server import BaseHTTPRequestHandler, HTTPServer\n"
                "with open(sys.argv[-1], 'rb') as f: conf = tomllib.load(f)\n"
                f"subprocess.run(['psql', '-Xw', conf['database']['url'], '-v', 'ON_ERROR_STOP=1'], "
                f"input={schema!r}, text=True, check=True)\n"
                "class Handler(BaseHTTPRequestHandler):\n"
                "    def do_GET(self):\n"
                "        self.send_response(200 if self.path == '/health/ready' else 404)\n"
                "        self.end_headers()\n"
                "HTTPServer(('127.0.0.1', int(conf['http']['address'].split(':')[1])), Handler).serve_forever()\n"
            )
            server_fixture.chmod(0o700)
            os.environ["TD_TELDRIVE"] = str(server_fixture)
            bot_settings.unlink()
            args.src, args.from_drive, args.bundle_drive = saved, None, "archive"
            assert restore(args) == 0
            assert sql("teldrive", "SELECT id FROM restored_fixture;") == "42"
            assert engine["load_bot_creds"]() == ("123456:fixture_only", "987654321")
            assert sql("teldrive", "SELECT count(*) FROM teldrive.file_parts;") == str(len(files))
            assert not sql("postgres", "SELECT 1 FROM pg_database WHERE datname LIKE 'td_recover_%';")
            assert not sql("postgres", "SELECT 1 FROM pg_roles WHERE rolname LIKE 'td_recover_%';")
            print("Bot and indexed-drive fixtures restored with no existing Teldrive index.")
        finally:
            if immich_process is not None:
                immich_process.terminate()
                immich_process.wait(timeout=5)
            server.shutdown()
            server.server_close()
            worker.join()


if __name__ == "__main__":
    main()
