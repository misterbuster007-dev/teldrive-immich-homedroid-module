import argparse
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import zipfile

PROJECT = Path(__file__).resolve().parent
SRC = PROJECT / "teldrive-module-zip"
parser = argparse.ArgumentParser(description="Build the Homedroid module ZIP.")
parser.add_argument("--output", type=Path, default=PROJECT / "teldrive-immich-homedroid-module.zip")
args = parser.parse_args()

telegram_deps = SRC / "telegram-recovery-deps.zip"
if not telegram_deps.is_file():
    with tempfile.TemporaryDirectory(prefix="teldrive-telegram-deps-") as directory:
        target = Path(directory) / "packages"
        subprocess.run(
            [sys.executable, "-m", "pip", "install", "--require-hashes", "--no-compile",
             "--target", str(target), "-r", str(PROJECT / "requirements-telegram-recovery.txt")],
            check=True,
        )
        staging = Path(directory) / "telegram-recovery-deps.zip"
        with zipfile.ZipFile(staging, "w", zipfile.ZIP_DEFLATED) as dependencies:
            for package in sorted(target.iterdir()):
                if not package.is_dir() or package.name == "bin":
                    continue
                for path in sorted(package.rglob("*")):
                    if path.is_file() and path.suffix != ".pyc":
                        item = zipfile.ZipInfo(path.relative_to(target).as_posix(), (2026, 12, 25, 0, 0, 0))
                        item.compress_type = zipfile.ZIP_DEFLATED
                        dependencies.writestr(item, path.read_bytes())
        telegram_deps.write_bytes(staging.read_bytes())

with tempfile.NamedTemporaryFile(dir=args.output.parent, suffix=".zip", delete=False) as staging:
    temporary_zip = Path(staging.name)
try:
    with zipfile.ZipFile(temporary_zip, "w", zipfile.ZIP_DEFLATED) as archive:
        for root, dirs, files in os.walk(SRC):
            dirs[:] = sorted(d for d in dirs if d != "__pycache__")
            for name in sorted(files):
                if name.endswith(".pyc"):
                    continue
                source = Path(root) / name
                entry = zipfile.ZipInfo(source.relative_to(SRC).as_posix(), (2026, 12, 25, 0, 0, 0))
                entry.compress_type = zipfile.ZIP_DEFLATED
                entry.external_attr = (stat.S_IMODE(source.stat().st_mode) | stat.S_IFREG) << 16
                data = source.read_bytes()
                if source.suffix == ".sh" or name in {"update-binary", "updater-script"}:
                    if b"\r" in data:
                        raise ValueError(f"{entry.filename} must use Unix line endings")
                archive.writestr(entry, data)
        required = {"module.prop", "customize.sh", "env.sh", "rclone-arm64", "teldrive-arm64",
                    "fusermount3", "cpython-arm64.tar.xz", "telegram_recovery.py", "telegram-recovery-deps.zip",
                    "META-INF/com/google/android/update-binary"}
        missing = required - set(archive.namelist())
        if missing:
            raise ValueError(f"The ZIP is missing required files: {', '.join(sorted(missing))}")
    temporary_zip.replace(args.output)
finally:
    temporary_zip.unlink(missing_ok=True)
print(args.output)
