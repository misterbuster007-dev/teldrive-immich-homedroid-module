import argparse
import os
from pathlib import Path
import stat
import tempfile
import zipfile

PROJECT = Path(__file__).resolve().parent
SRC = PROJECT / "teldrive-module-zip"
parser = argparse.ArgumentParser(description="Build the Homedroid module ZIP.")
parser.add_argument("--output", type=Path, default=PROJECT / "teldrive-immich-homedroid-module.zip")
args = parser.parse_args()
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
                    "fusermount3", "cpython-arm64.tar.xz", "META-INF/com/google/android/update-binary"}
        missing = required - set(archive.namelist())
        if missing:
            raise ValueError(f"The ZIP is missing required files: {', '.join(sorted(missing))}")
    temporary_zip.replace(args.output)
finally:
    temporary_zip.unlink(missing_ok=True)
print(args.output)
