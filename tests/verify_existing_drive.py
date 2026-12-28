"""Verify an existing drive backup with a disposable Teldrive index."""

import argparse
import base64
from pathlib import Path
import re
import runpy
import secrets
import subprocess
import tempfile


def verify(engine, drive, bootstrap, password=None, save=None):
    fetch = engine["fetch_drive_bundle"]
    environment = fetch.__globals__
    boot = engine["read_bootstrap_file"](bootstrap)
    bot_parts = boot.get("parts") or []
    bot_token = (boot.get("bot") or {}).get("token")
    date = boot["date"]
    if not re.fullmatch(r"[0-9]{8}", date):
        raise RuntimeError("The existing backup date is invalid.")
    rclone = environment["TD_RCLONE"]
    remote = f"{drive}:backups/{date}"
    listing = subprocess.run(
        [rclone, "--config", environment["TD_RCONF"], "lsjson", "--files-only", remote],
        capture_output=True, check=True, timeout=30,
    )
    names = {"configs.tar.gz.enc", "teldrive.sql.gz.enc", "immich.sql.gz.enc"}
    files = {item["Name"]: item["Size"] for item in engine["json"].loads(listing.stdout) if item["Name"] in names}
    if not {"configs.tar.gz.enc", "teldrive.sql.gz.enc"} <= files.keys():
        raise RuntimeError("The dated drive bundle is missing required files.")
    config = Path(environment["TD_CONFIG"]).read_text()
    index = engine["export_drive_index"](date, config, drive, files)
    if not index:
        raise RuntimeError("The configured drive is not a Teldrive remote.")
    print("Selected backup files and index records found.", flush=True)

    with tempfile.TemporaryDirectory(prefix="drive-verification-") as directory:
        work = Path(directory)
        reference = work / "reference"
        recovered = work / "recovered"
        reference.mkdir()
        recovered.mkdir()
        destinations = ["bot", drive] if bot_token and bot_parts else [drive]
        boot = dict(boot, teldrive_config_toml=config, files=files, destinations=destinations)
        fetch(boot, drive, date, str(reference), files)
        index["hashes"] = {name: engine["_sha256_file"](str(reference / name)) for name in files}
        boot["drive_indexes"] = {drive: index}
        password = password or secrets.token_urlsafe(24)
        sealed = engine["_encrypt_bytes"](engine["json"].dumps(boot).encode(), password)
        boot = engine["json"].loads(engine["_decrypt_bytes"](sealed, password))
        fetch(boot, drive, date, str(recovered), files)
        print("Downloaded and matched all files through the isolated index.", flush=True)
        key = base64.b64decode(boot["key"])
        for name in files:
            engine["decrypt_file"](str(recovered / name), str(recovered / name[:-4]), key)
        print("Decrypted every recovered file.", flush=True)
        verify_database(engine, recovered / "teldrive.sql.gz")
        if "immich.sql.gz.enc" in files:
            verify_database(engine, recovered / "immich.sql.gz", "immich")
        if bot_token and bot_parts:
            bot = work / "bot"
            bot.mkdir()
            grouped = {}
            for part in bot_parts:
                grouped.setdefault(part["name"], []).append(part)
            for name in grouped.keys() & names:
                records = grouped[name]
                records.sort(key=lambda part: int(re.search(r"\d+$", part["part"]).group()))
                encrypted = bot / name
                with encrypted.open("wb") as target:
                    for part in records:
                        target.write(engine["bot_get_file"](bot_token, part["file_id"]))
                expected = records[0].get("sha256")
                if expected and engine["_sha256_file"](str(encrypted)) != expected:
                    raise RuntimeError("The Telegram bot backup checksum did not match.")
                engine["decrypt_file"](str(encrypted), str(bot / name[:-4]), key)
            verify_database(engine, bot / "teldrive.sql.gz")
            print("Telegram bot files also downloaded, decrypted, and restored.", flush=True)
        if save:
            save(sealed)


def verify_database(engine, dump, database_type="teldrive"):
    psql = engine["_pg_tool"]("psql")
    admin = engine["_immich_password"]()
    scratch = "td_check_" + secrets.token_hex(8)
    execute = engine["_psql"]

    def sql(database, statement):
        rc, output, _ = execute(psql, database, "postgres", admin, sql=statement)
        if rc:
            raise RuntimeError("A database verification command failed.")
        return output.strip()

    with engine["gzip"].open(dump, "rb") as source:
        for line in source:
            words = line.upper().split(None, 2)
            slash = bytes((92,))
            if (words and words[0] in {slash + b"CONNECT", slash + b"C"}) or (
                len(words) >= 2 and words[0] in {b"CREATE", b"DROP", b"ALTER"} and words[1] == b"DATABASE"
            ):
                raise RuntimeError("The dump contains a command that can leave the disposable database.")
    sql("postgres", f"CREATE DATABASE {scratch}")
    try:
        with engine["gzip"].open(dump, "rb") as source:
            rc, _, _ = execute(psql, scratch, "postgres", admin, stdin_data=engine["_FilteredDump"](source))
        if rc:
            raise RuntimeError("The backup dump did not load into the disposable database.")
        if database_type == "immich":
            table = sql(scratch, "SELECT CASE WHEN to_regclass('public.asset') IS NOT NULL THEN 'asset' ELSE 'assets' END")
            assets = int(sql(scratch, "SELECT count(*) FROM public." + table))
            if not assets:
                raise RuntimeError("The restored Immich backup contains no assets.")
            print(f"Restored {assets:,} Immich asset records into the disposable database.", flush=True)
            return
        count = int(sql(scratch, "SELECT count(*) FROM information_schema.tables WHERE table_schema='teldrive'"))
        if not count:
            raise RuntimeError("The restored Teldrive schema has no tables.")
        indexed = int(sql(scratch, "SELECT count(*) FROM teldrive.files WHERE kind='file'"))
        active = int(sql(scratch, "SELECT count(*) FROM teldrive.files WHERE kind='file' AND status='active'"))
        if not indexed:
            raise RuntimeError("The restored Teldrive index contains no files.")
        print(f"Restored {count} tables and {indexed:,} file records ({active:,} active).", flush=True)
    finally:
        sql("postgres", f"DROP DATABASE {scratch} WITH (FORCE)")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", required=True, type=Path)
    parser.add_argument("--drive", required=True)
    parser.add_argument("--bootstrap", required=True, type=Path)
    args = parser.parse_args()
    verify(runpy.run_path(str(args.engine)), args.drive, args.bootstrap)


if __name__ == "__main__":
    main()
