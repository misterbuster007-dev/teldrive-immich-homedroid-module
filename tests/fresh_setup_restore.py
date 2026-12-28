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
import subprocess
import sys
import tarfile
import tempfile
import threading
import tomllib


MODULE = Path(__file__).resolve().parents[1] / "teldrive-module-zip"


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
        os.environ.update(TD_HOME=str(root), TD_STATE=str(state), TD_CONFIG=str(config),
                          TD_ACCOUNTS=str(root / "accounts.json"), TD_STORAGE=str(storage))
        wizard = runpy.run_path(str(MODULE / "wizard-server.py"))
        wizard["handle_first_run_setup"].__globals__["teldrive_bin"] = lambda: None
        server = wizard["ThreadingHTTPServer"](("127.0.0.1", 0), wizard["Handler"])
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        cookie = None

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
            print("Fresh wizard login, loopback reset, and local PostgreSQL setup passed.")

            engine = runpy.run_path(str(MODULE / "backup-engine.py"))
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
            CREATE TABLE teldrive.users (user_id bigint PRIMARY KEY);
            CREATE TABLE teldrive.sessions (user_id bigint, revoked_at timestamptz, created_at timestamptz);
            CREATE TABLE teldrive.api_keys (user_id bigint, secret_hash bytea, revoked_at timestamptz, expires_at timestamptz);
            CREATE TABLE teldrive.bots (user_id bigint, enabled boolean);
            CREATE TABLE teldrive.channels (user_id bigint, channel_id bigint);
            CREATE TABLE teldrive.files (id integer, user_id bigint, parent_id integer, name text, kind text, status text, size bigint);
            CREATE TABLE teldrive.file_parts (file_id integer, channel_id bigint);
            """
            sql("teldrive", storage_schema)
            archive = io.BytesIO()
            with tarfile.open(fileobj=archive, mode="w:gz") as tar:
                links = json.dumps([{"rel": "test.jpg", "target": "../teldrive-a/immich/upload/test.jpg"}])
                for name, content in {"config.toml": config_contents, "symlinks.json": links.encode()}.items():
                    member = tarfile.TarInfo(name)
                    member.size = len(content)
                    tar.addfile(member, io.BytesIO(content))
            encrypt("configs.tar.gz.enc", archive.getvalue())
            for name in ("teldrive", "immich"):
                dump = b"SET transaction_timeout = 0;\nCREATE TABLE restored_fixture (id integer);\nINSERT INTO restored_fixture VALUES (42);\n"
                assert engine["_FilteredDump"](io.BytesIO(dump)).read() == dump.split(b"\n", 1)[1]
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
                    (4, 2, NULL, 'backups', 'folder', 'active', NULL);
            """)
            for idx, (name, size) in enumerate(files.items(), 5):
                sql("teldrive", f"""
                    INSERT INTO teldrive.files VALUES ({idx}, 1, 2, '{name}', 'file', 'active', {size});
                    INSERT INTO teldrive.file_parts VALUES ({idx}, 21);
                """)
            Path(engine["TD_RCONF"]).parent.mkdir(parents=True, exist_ok=True)
            Path(engine["TD_RCONF"]).write_text(f"[archive]\ntype = teldrive\napi_key = {api_key}\n")
            mini = engine["export_drive_index"](date, config_contents.decode(), "archive", files)
            assert mini["rows"]["users"] == [{"user_id": 1}]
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
                "parts": parts, "bot": {"token": "fixture"},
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
            rclone.write_text('#!/bin/sh\ncp -- "$TD_TEST_DRIVE/${4#*:}" "$5"\n')
            rclone.chmod(0o700)
            os.environ["TD_TEST_DRIVE"] = str(drive_root)
            restore_env["TD_RCLONE"] = str(rclone)
            config.unlink()
            encrypted = engine["_encrypt_bytes"](json.dumps(boot).encode(), "test-bootstrap-password")
            upload = {"bootstrapEnc": base64.b64encode(encrypted).decode()}
            assert request("/api/backup/inspect", {**upload, "password": "wrong"})[0] == 400
            code, inspected, _ = request("/api/backup/inspect", {**upload, "password": "test-bootstrap-password"})
            assert code == 200 and inspected["hasImmich"]
            assert [source["id"] for source in inspected["sources"]] == ["bot", "archive"]
            assert not inspected["sources"][1]["available"]
            args = argparse.Namespace(src=str(boot_file), from_online=False,
                                      from_drive=None, bundle_drive=None, with_immich=True)
            assert restore(args) != 0 and not config.exists()
            assert not sql("teldrive", "SELECT to_regclass('restored_fixture');")
            sql("postgres", "DROP DATABASE teldrive;")
            sql("postgres", "DROP ROLE teldrive;")
            sql("postgres", "CREATE DATABASE immich;")
            assert restore(args) == 0
            assert sql("teldrive", "SELECT id FROM restored_fixture;") == "42"
            assert sql("immich", "SELECT id FROM restored_fixture;") == "42"
            assert config.read_bytes() == config_contents
            assert (storage / "upload" / "test.jpg").is_symlink()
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
            args.src, args.from_drive, args.bundle_drive = saved, None, "archive"
            assert restore(args) == 0
            assert sql("teldrive", "SELECT id FROM restored_fixture;") == "42"
            assert not sql("postgres", "SELECT 1 FROM pg_database WHERE datname LIKE 'td_recover_%';")
            assert not sql("postgres", "SELECT 1 FROM pg_roles WHERE rolname LIKE 'td_recover_%';")
            print("Bot and indexed-drive fixtures restored with no existing Teldrive index.")
        finally:
            server.shutdown()
            server.server_close()
            worker.join()


if __name__ == "__main__":
    main()
