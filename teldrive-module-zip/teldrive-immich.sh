#!/system/bin/sh
# Multi-account supervisor for Teldrive + Immich (root).
# It starts one Teldrive process, mounts each primary account with rclone, and
# runs the mover/sweep. It always uses module paths from env.sh.

TD_HOME=${TD_HOME:-/data/adb/teldrive-immich}
TD_MODDIR=${TD_MODDIR:-/data/adb/modules/teldrive-immich}
TD_STATE=${TD_STATE:-$TD_HOME/.state}
TD_CONFIG=${TD_CONFIG:-$TD_HOME/.teldrive/config.toml}
TD_RCONF=${TD_RCONF:-$TD_HOME/etc/rclone.conf}
TD_RESOLV=${TD_RESOLV:-$TD_HOME/etc/resolv.conf}
STORAGE=${TD_STORAGE:-/data/user/0/dev.homedroid/files/appdata/immich/storage}
ACCOUNTS=${TD_ACCOUNTS:-$TD_HOME/accounts.json}
LOG=${TD_LOG:-/data/local/tmp/teldrive-immich.log}
TELDRIVE=${TD_TELDRIVE:-$TD_HOME/bin/teldrive}
RCLONE=${TD_RCLONE:-$TD_HOME/bin/rclone}
FUSERMOUNT=${TD_FUSERMOUNT:-$TD_HOME/bin/fusermount3}
PY=${TD_PY:-$TD_HOME/usr/bin/python3}
PROOT=${TD_PROOT:-$TD_HOME/bin/proot}
[ -x "$PROOT" ] || PROOT=/data/user/0/dev.homedroid/files/bin/proot
export HOME="$TD_HOME"
export PATH="$TD_HOME/bin:$TD_HOME/usr/bin:$PATH"
export XDG_CACHE_HOME="$HOME/.cache"
export TMPDIR="$HOME/.tmp"
export PROOT_TMP_DIR="$HOME/.tmp"
export TD_HOME TD_STATE TD_CONFIG TD_RCONF TD_RESOLV TD_STORAGE TD_ACCOUNTS TD_LOG TD_TELDRIVE TD_RCLONE TD_PY TD_MODDIR

mkdir -p "$TD_STATE" "$HOME/.teldrive" "$HOME/etc" "$HOME/.tmp" 2>/dev/null

# --- Single-supervisor lock -------------------------------------------------
LOCK="$TD_STATE/supervisor.pid"
if [ -f "$LOCK" ]; then
  OLDPID="$(cat "$LOCK" 2>/dev/null)"
  if [ -n "$OLDPID" ] && [ "$OLDPID" != "$$" ] && kill -0 "$OLDPID" 2>/dev/null; then
    echo "$(date) supervisor already running (PID $OLDPID); exiting" >> "$LOG"
    exit 0
  fi
fi
echo $$ > "$LOCK"
echo "$(date) supervisor starting pid=$$" >> "$LOG"

_teldrive_pids() {
  for p in /proc/[0-9]*; do
    [ -r "$p/cmdline" ] || continue
    pid=$(basename "$p")
    [ "$pid" = "$$" ] && continue
    exe=$(readlink "$p/exe" 2>/dev/null)
    [ "$exe" = "$TELDRIVE" ] && echo "$pid"
  done
}

teldrive_running() {
  if [ -s "$TD_STATE/teldrive.pid" ]; then
    P="$(cat "$TD_STATE/teldrive.pid" 2>/dev/null)"
    if [ -n "$P" ]; then
      exe=$(readlink "/proc/$P/exe" 2>/dev/null)
      if [ "$exe" = "$TELDRIVE" ]; then return 0; fi
    fi
    rm -f "$TD_STATE/teldrive.pid"
  fi
  for pid in $(_teldrive_pids); do
    echo "$pid" > "$TD_STATE/teldrive.pid"
    return 0
  done
  return 1
}

rotate() {
  F="$1"; MAX="$2"
  [ -f "$F" ] || return 0
  SZ=$(wc -c < "$F" 2>/dev/null || echo 0)
  [ "$SZ" -gt "$MAX" ] && mv -f "$F" "$F.old" 2>/dev/null
  return 0
}

ensure_resolv() {
  if [ ! -s "$TD_RESOLV" ]; then
    mkdir -p "$(dirname "$TD_RESOLV")" 2>/dev/null
    printf 'nameserver 8.8.8.8\nnameserver 1.1.1.1\n' > "$TD_RESOLV" 2>/dev/null
  fi
  # Try to bind-mount our resolv.conf when /etc/resolv.conf exists but is empty.
  if [ -s "$TD_RESOLV" ] && [ -f /etc/resolv.conf ] && ! grep -qs '^nameserver' /etc/resolv.conf; then
    mount --bind "$TD_RESOLV" /etc/resolv.conf 2>/dev/null
  fi
}

storage_ok() {
  [ -d "$STORAGE" ] || return 1
  [ "$(stat -c '%u' "$STORAGE" 2>/dev/null)" = "10276" ] || return 1
  for d in upload thumbs backups library profile encoded-video; do
    [ -d "$STORAGE/$d" ] || return 1
    [ -e "$STORAGE/$d/.immich" ] || return 1
  done
  return 0
}

unmount_storage_mounts() {
  # Unmount any rclone FUSE mount at or under Immich storage.
  [ -r /proc/mounts ] || return 0
  awk -v base="$STORAGE" '$3 == "fuse.rclone" { p=$2; if (p == base || index(p, base "/") == 1) print p }' /proc/mounts | sort -r | while read -r mp; do
    [ -n "$mp" ] || continue
    echo "$(date) unmounting rclone mount $mp" >> "$LOG"
    if [ -x "$FUSERMOUNT" ]; then
      "$FUSERMOUNT" -u "$mp" >/dev/null 2>&1
    fi
    if grep -qs " $mp fuse.rclone " /proc/mounts; then
      umount "$mp" >/dev/null 2>&1
    fi
    if grep -qs " $mp fuse.rclone " /proc/mounts; then
      umount -l "$mp" >/dev/null 2>&1
    fi
  done
  return 0
}

detect_storage() {
  if [ -x "$PY" ] && [ -f "$TD_MODDIR/immich-media-detect.py" ]; then
    ROOT="$($PY "$TD_MODDIR/immich-media-detect.py" 2>/dev/null | tail -n1)"
    if [ -n "$ROOT" ] && [ -d "$ROOT" ]; then
      STORAGE="$ROOT"
      TD_STORAGE="$ROOT"
      export TD_STORAGE STORAGE
      echo "$(date) detected immich media root: $ROOT" >> "$LOG"
    fi
  fi
}

start_teldrive() {
  for pid in $(_teldrive_pids); do
    echo "$pid" > "$TD_STATE/teldrive.pid"
    echo "$(date) adopted existing teldrive pid=$pid" >> "$LOG"
    return 0
  done
  ensure_resolv
  if [ ! -x "$TELDRIVE" ]; then
    echo "$(date) ERROR teldrive binary missing: $TELDRIVE" >> "$LOG"
    return 1
  fi
  if [ ! -s "$TD_STATE/forward-provision-secret" ]; then
    (umask 077; set -C; od -An -N32 -tx1 /dev/urandom | tr -d ' \n' > "$TD_STATE/forward-provision-secret") 2>/dev/null
  fi
  TD_FORWARD_PROVISION_SECRET=$(cat "$TD_STATE/forward-provision-secret" 2>/dev/null)
  export TD_FORWARD_PROVISION_SECRET
  if [ -s /etc/resolv.conf ]; then
    "$TELDRIVE" run --config "$TD_CONFIG" < /dev/null >> "$HOME/teldrive.log" 2>&1 &
  elif [ -x "$PROOT" ] && [ -s "$TD_RESOLV" ]; then
    "$PROOT" -b "$TD_RESOLV:/etc/resolv.conf" "$TELDRIVE" run --config "$TD_CONFIG" \
      < /dev/null >> "$HOME/teldrive.log" 2>&1 &
  else
    "$TELDRIVE" run --config "$TD_CONFIG" < /dev/null >> "$HOME/teldrive.log" 2>&1 &
  fi
  TPID=$!
  echo "$TPID" > "$TD_STATE/teldrive.pid"
  echo "$(date) spawned teldrive pid=$TPID" >> "$LOG"
  return 0
}

until [ "$(getprop sys.boot_completed)" = "1" ]; do sleep 2; done

detect_storage

i=0
while [ $i -lt 720 ]; do
  if [ -s "$TD_CONFIG" ] && storage_ok; then
    break
  fi
  sleep 5; i=$((i+1))
done
if storage_ok; then
  echo "$(date) storage ready" >> "$LOG"
  STORAGE_WARNED=0
else
  echo "$(date) WARNING Immich storage missing or not owned by 10276; waiting in main loop" >> "$LOG"
  STORAGE_WARNED=1
fi

SLEEP=60
LAST_HEALTH=0

while true; do
  rotate "$HOME/teldrive.log" 5242880
  rotate "$LOG" 2097152
  rotate "$HOME/immich-teldrive-backup.log" 2097152
  for f in "$HOME"/rclone-mount*.log; do rotate "$f" 5242880; done
  OK=1

  # Wizard restart handshake: do not respawn or remount during a wizard restart.
  if [ -f "$TD_STATE/wizard-restart-in-progress" ]; then
    sleep 3
    continue
  fi

  # Media-root repair in progress: pause mover and sweep.
  if [ -f "$TD_STATE/repair-in-progress" ]; then
    sleep 5
    continue
  fi

  # Homedroid owns local PostgreSQL. Retry Teldrive while it starts.
  if ! teldrive_running; then
    echo "$(date) starting teldrive" >> "$LOG"
    start_teldrive || OK=0
    sleep 10
    teldrive_running || OK=0
  fi

  STORAGE_READY=0
  if storage_ok; then
    STORAGE_READY=1
    if [ "$STORAGE_WARNED" = "1" ]; then
      echo "$(date) Immich storage ready; resuming mounts, mover, and sweeper" >> "$LOG"
      STORAGE_WARNED=0
    fi
  else
    detect_storage
    if [ "$STORAGE_WARNED" != "1" ]; then
      echo "$(date) WARNING Immich storage missing or not owned by 10276; pausing mounts, mover, and sweeper" >> "$LOG"
      STORAGE_WARNED=1
    fi
    if [ -x "$PY" ] && [ -f "$TD_MODDIR/media_read_mount.py" ]; then
      "$PY" "$TD_MODDIR/media_read_mount.py" --stop >> "$LOG" 2>&1
    fi
    unmount_storage_mounts
  fi

  NM=0
  if [ "$STORAGE_READY" = "1" ]; then
    PRIMARIES=$("$PY" - "$ACCOUNTS" "$TD_STATE/layout-pending.json.applying" <<'PY'
import json, sys
mounts = {}
for path in sys.argv[1:]:
    try:
        with open(path) as file:
            data = json.load(file)
    except (OSError, ValueError):
        continue
    for account in data.get("accounts", []):
        if account.get("role") == "primary" and account.get("mount") and account.get("rclone_remote"):
            mounts.setdefault(account["mount"], (account.get("id", ""), account["mount"], account["rclone_remote"]))
for mount in mounts.values():
    print(*mount)
PY
)

    printf '%s\n' "$PRIMARIES" | while read -r id mount remote; do
      [ -n "$remote" ] || continue
      MP="$STORAGE/$mount"
      [ -d "$STORAGE" ] || break
      [ -d "$MP" ] || mkdir "$MP" 2>/dev/null
      [ -d "$MP" ] && chown 10276:10276 "$MP" 2>/dev/null
      REFRESH="$TD_STATE/refresh-mount-$mount"
      if [ -f "$REFRESH" ]; then
        "$PY" - "$REFRESH" "$MP" <<'PY'
import fcntl, os, subprocess, sys
from contextlib import ExitStack
from pathlib import Path

marker, mount = sys.argv[1:]
home, state = map(Path, (os.environ["TD_HOME"], os.environ["TD_STATE"]))
locks = (home / ".immich-teldrive-mover.lockfile", home / ".immich-teldrive-backup.lockfile",
         state / "backup-engine.lock", state / "storage-layout.lock")
try:
    with ExitStack() as stack:
        for path in locks:
            handle = stack.enter_context(path.open("a"))
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if os.path.ismount(mount):
            entries = Path("/proc/mounts").read_text().splitlines()
            if not any(len(fields := line.split()) > 2 and fields[1] == mount and fields[2] == "fuse.rclone"
                       for line in entries):
                raise SystemExit(0)
            subprocess.run(["umount", mount], check=True, capture_output=True, timeout=8)
        Path(marker).unlink(missing_ok=True)
except (OSError, subprocess.SubprocessError):
    pass
PY
      fi
      if [ -d "$MP" ] && ! grep -qs " $MP fuse.rclone " /proc/mounts; then
        echo "$(date) mounting rclone for $id ($remote)" >> "$LOG"
        "$RCLONE" --config "$TD_RCONF" mount "$remote:" "$MP" \
          --vfs-cache-mode full --vfs-cache-max-size ${TD_VFS_CACHE_SIZE:-2G} --vfs-cache-max-age ${TD_VFS_CACHE_AGE:-1h} \
          --allow-other --uid 10276 --gid 10276 --umask 000 \
          --daemon --log-file "$HOME/rclone-mount-$id.log"
        sleep 3
      fi
    done

    CHK="$TD_STATE/mounts.check"
    : > "$CHK"
    printf '%s\n' "$PRIMARIES" | while read -r id mount remote; do
      [ -n "$remote" ] || continue
      MP="$STORAGE/$mount"
      if grep -qs " $MP fuse.rclone " /proc/mounts; then echo ok >> "$CHK"; else echo bad >> "$CHK"; fi
    done
    NM=$(grep -c ok "$CHK" 2>/dev/null); [ -n "$NM" ] || NM=0
    if grep -q bad "$CHK" 2>/dev/null; then OK=0; fi
    rm -f "$CHK"

    if [ -x "$PY" ] && [ -f "$TD_MODDIR/media_read_mount.py" ]; then
      if ! "$PY" "$TD_MODDIR/media_read_mount.py" --ensure >> "$LOG" 2>&1; then
        echo "$(date) stable read mount did not start" >> "$LOG"
        OK=0
      fi
    fi
  fi

  if [ "$STORAGE_READY" = "1" ] && [ -f "$TD_STATE/confirmed-switch.json" ] && teldrive_running; then
    if [ -z "$SWITCH_PID" ] || ! kill -0 "$SWITCH_PID" 2>/dev/null; then
      PYTHONUNBUFFERED=1 "$PY" "$TD_MODDIR/layout-apply.py" --resume-confirmed >> "$TD_STATE/confirmed-switch.log" 2>&1 &
      SWITCH_PID=$!
    fi
  fi

  RETIRE_QUEUE="$TD_STATE/storage-retirement.json"
  RETIRE_STAMP="$TD_STATE/storage-retirement-retry.stamp"
  if [ -s "$RETIRE_QUEUE" ] && [ ! -f "$TD_STATE/layout-pending.json.applying" ] &&
      ! grep -Fxq '{"accounts": []}' "$RETIRE_QUEUE"; then
    RETIRE_LAST="$(cat "$RETIRE_STAMP" 2>/dev/null || echo 0)"
    RETIRE_NOW="$(date +%s)"
    if [ "$((RETIRE_NOW - RETIRE_LAST))" -ge 300 ]; then
      echo "$RETIRE_NOW" > "$RETIRE_STAMP"
      "$PY" "$TD_MODDIR/layout-apply.py" --finish-retirement >> "$LOG" 2>&1 &
    fi
  fi

  if [ "$NM" -gt 0 ] && [ ! -f "$TD_STATE/layout-pending.json.applying" ] &&
      [ ! -f "$TD_STATE/storage-drain" ]; then
    MOVER="$TD_MODDIR/immich-teldrive-mover.sh"
    SWEEP="$TD_MODDIR/immich-teldrive-orphan-sweep.sh"
    [ -f "$SWEEP" ] && sh "$SWEEP"
    if [ -f "$MOVER" ]; then
      if [ -z "$MEDIA_BACKUP_PID" ] || ! kill -0 "$MEDIA_BACKUP_PID" 2>/dev/null; then
        sh "$MOVER" --backup-only &
        MEDIA_BACKUP_PID=$!
      fi
      if [ -z "$MOVER_PID" ] || ! kill -0 "$MOVER_PID" 2>/dev/null; then
        sh "$MOVER" &
        MOVER_PID=$!
      fi
    fi
  fi

  # Run the local daily dump if its helper is installed. Retry on failure.
  TODAY=$(date +%Y%m%d)
  if [ -f "$TD_HOME/pg_backup.sh" ] &&
     [ "$(cat "$TD_STATE/pg_backup_last" 2>/dev/null)" != "$TODAY" ]; then
    if sh "$TD_HOME/pg_backup.sh"; then
      echo "$TODAY" > "$TD_STATE/pg_backup_last"
    else
      echo "$(date) local Postgres backup failed" >> "$LOG"
    fi
  fi

  NOW=$(date +%s)
  if [ $((NOW - LAST_HEALTH)) -ge 3600 ]; then
    T=0; teldrive_running && T=1
    echo "$(date) health teldrive=$T mounts=$NM" >> "$LOG"
    LAST_HEALTH=$NOW
  fi

  if [ "$OK" = "1" ]; then SLEEP=60; else
    SLEEP=$((SLEEP * 2)); [ "$SLEEP" -gt 120 ] && SLEEP=120
    echo "$(date) failure; backing off ${SLEEP}s" >> "$LOG"
  fi
  sleep "$SLEEP"
done
