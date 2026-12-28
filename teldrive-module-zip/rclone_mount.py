"""Verify files through an rclone mount after uploading outside its VFS."""

import os
import signal
import subprocess
import sys
import time


def verify_mounted_file(rclone, mount, path, expected_size=None):
    if expected_size is None:
        command = ["stat", path]
    else:
        command = [sys.executable, "-c",
                   "import os, sys; sys.exit(os.stat(sys.argv[1]).st_size != int(sys.argv[2]))",
                   path, str(expected_size)]
    options = dict(stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    if subprocess.run(command, **options).returncode == 0:
        return

    # rclone documents SIGHUP as a directory-cache invalidation signal.
    # Select the actual mount process so other drives keep their caches.
    program = os.fsencode(os.path.basename(rclone))
    for pid in os.listdir("/proc"):
        if not pid.isdecimal():
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as handle:
                args = handle.read().split(b"\0")
            if os.path.basename(args[0]) != program or b"mount" not in args:
                continue
            index = args.index(b"mount")
            if args[index + 2:index + 3] == [os.fsencode(mount)]:
                os.kill(int(pid), signal.SIGHUP)
                break
        except (OSError, ValueError):
            continue
    else:
        raise OSError("The destination mount did not expose the copied file.")

    for _ in range(10):
        time.sleep(0.2)
        if subprocess.run(command, **options).returncode == 0:
            return
    raise OSError("The destination mount still cannot see the copied file.")
