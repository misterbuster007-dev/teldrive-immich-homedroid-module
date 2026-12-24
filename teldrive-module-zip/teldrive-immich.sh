#!/system/bin/sh
# Multi-account supervisor for Teldrive + Immich (root, service.d).
# Reads accounts.json for split accounts and mounts each one with rclone.
LOG=${TD_LOG:-/data/local/tmp/teldrive-immich.log}
echo "$(date) supervisor starting" >> "$LOG"

TD_HOME=${TD_HOME:-/data/data/com.termux/files/home}
TD_PREFIX=${TD_PREFIX:-/data/data/com.termux/files/usr}
export HOME="$TD_HOME"
export PREFIX="$TD_PREFIX"
# Find proot (Termux may not ship it; Homedroid provides one)
PROOT=""
for c in "$TD_PREFIX/bin/proot" /data/user/0/dev.homedroid/files/bin/proot /usr/bin/proot /system/bin/proot; do
  if [ -x "$c" ]; then PROOT="$c"; break; fi
done
export XDG_CACHE_HOME=$HOME/.cache
export PATH=$PREFIX/bin:$HOME/.local/bin:$PATH
STORAGE=${TD_STORAGE:-/data/user/0/dev.homedroid/files/appdata/immich/storage}
ACCOUNTS=${TD_ACCOUNTS:-/data/adb/modules/teldrive-immich/accounts.json}
RCLONE="${RCLONE:-$PREFIX/bin/rclone}"
PY="${PY:-$PREFIX/bin/python3}"
RCONF="$HOME/.config/rclone/rclone.conf"

teldrive_running() {
  for p in /proc/[0-9]*; do
    [ -r "$p/cmdline" ] || continue
    tr '\0' ' ' < "$p/cmdline" 2>/dev/null | grep -q 'teldrive.*run' && return 0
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

until [ "$(getprop sys.boot_completed)" = "1" ]; do sleep 2; done

i=0
while [ $i -lt 720 ]; do
  if [ -s "$HOME/.teldrive/config.toml" ] && [ -d "$STORAGE" ]; then
    break
  fi
  sleep 5; i=$((i+1))
done
echo "$(date) storage available" >> "$LOG"

SLEEP=60
LAST_HEALTH=0

while true; do
  rotate "$HOME/teldrive.log" 5242880
  rotate "$LOG" 2097152
  rotate "$HOME/immich-teldrive-backup.log" 2097152
  for f in "$HOME"/rclone-mount*.log; do rotate "$f" 5242880; done
  OK=1

  if ! teldrive_running; then
    echo "$(date) starting teldrive" >> "$LOG"
    if [ -s /etc/resolv.conf ]; then
      # Magisk overlay provides /etc/resolv.conf: run Teldrive directly.
      $HOME/.local/bin/teldrive run --config $HOME/.teldrive/config.toml \
        < /dev/null >> $HOME/teldrive.log 2>&1 &
    elif [ -n "$PROOT" ]; then
      if [ ! -s "$PREFIX/etc/resolv.conf" ]; then
        mkdir -p "$PREFIX/etc" 2>/dev/null
        echo "nameserver 8.8.8.8" > "$PREFIX/etc/resolv.conf" 2>/dev/null
      fi
      if [ -s "$PREFIX/etc/resolv.conf" ]; then
        "$PROOT" -b "$PREFIX/etc/resolv.conf:/etc/resolv.conf" \
          $HOME/.local/bin/teldrive run --config $HOME/.teldrive/config.toml \
          < /dev/null >> $HOME/teldrive.log 2>&1 &
      else
        $HOME/.local/bin/teldrive run --config $HOME/.teldrive/config.toml \
          < /dev/null >> $HOME/teldrive.log 2>&1 &
      fi
    else
      $HOME/.local/bin/teldrive run --config $HOME/.teldrive/config.toml \
        < /dev/null >> $HOME/teldrive.log 2>&1 &
    fi
    sleep 10
    teldrive_running || OK=0
  fi

  mkdir -p "$STORAGE" 2>/dev/null

  SPLITS=$("$PY" - "$ACCOUNTS" <<'PY'
import json, sys
try:
    d = json.load(open(sys.argv[1]))
except Exception:
    sys.exit(0)
for a in d.get("accounts", []):
    if a.get("role") == "split" and a.get("mount") and a.get("rclone_remote"):
        print("%s %s %s" % (a.get("id", ""), a["mount"], a["rclone_remote"]))
PY
)

  printf '%s\n' "$SPLITS" | while read -r id mount remote; do
    [ -n "$remote" ] || continue
    MP="$STORAGE/$mount"
    mkdir -p "$MP" 2>/dev/null
    chown 10276:10276 "$MP" 2>/dev/null
    if ! grep -qs " $MP fuse.rclone " /proc/mounts; then
      echo "$(date) mounting rclone for $id ($remote)" >> "$LOG"
      "$RCLONE" --config "$RCONF" mount "$remote:" "$MP" \
        --vfs-cache-mode full --vfs-cache-max-size 5G --vfs-cache-max-age 24h \
        --allow-other --uid 10276 --gid 10276 --umask 000 \
        --daemon --log-file "$HOME/rclone-mount-$id.log"
      sleep 3
    fi
  done

  CHK=/data/local/tmp/teldrive-immich.mounts
  : > "$CHK"
  printf '%s\n' "$SPLITS" | while read -r id mount remote; do
    [ -n "$remote" ] || continue
    MP="$STORAGE/$mount"
    if grep -qs " $MP fuse.rclone " /proc/mounts; then echo ok >> "$CHK"; else echo bad >> "$CHK"; fi
  done
  NM=$(grep -c ok "$CHK" 2>/dev/null); [ -n "$NM" ] || NM=0
  if grep -q bad "$CHK" 2>/dev/null; then OK=0; fi
  rm -f "$CHK"

  if [ "$NM" -gt 0 ]; then
    "$PREFIX/bin/bash" "$HOME/immich-teldrive-mover.sh"
    "$PREFIX/bin/bash" "$HOME/immich-teldrive-orphan-sweep.sh"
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