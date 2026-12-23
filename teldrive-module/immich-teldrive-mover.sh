#!/data/data/com.termux/files/usr/bin/bash
# Multi-account mover for Immich + Teldrive.
# Reads accounts.json. Every new file goes to one "split" account (the one
# with the fewest bytes) and is copied to every "backup" account.
PREFIX="/data/data/com.termux/files/usr"
STORAGE="${IMMICH_STORAGE:-/data/user/0/dev.homedroid/files/appdata/immich/storage}"
UPLOAD="$STORAGE/upload"
HOMEDIR="${TD_HOME:-/data/data/com.termux/files/home}"
ACCOUNTS="${TD_ACCOUNTS:-/data/adb/modules/teldrive-immich/accounts.json}"
RCLONE="$PREFIX/bin/rclone"
RCONF="$HOMEDIR/.config/rclone/rclone.conf"
PY="$PREFIX/bin/python3"
LOG="$HOMEDIR/immich-teldrive-mover.log"
LOCKDIR="$HOMEDIR/.immich-teldrive-mover.lock"
BKLOCK="$HOMEDIR/.immich-teldrive-backup.lock"
BKSTAMP="$HOMEDIR/.immich-teldrive-backup.stamp"
BACKUP_EVERY="${TD_BACKUP_SECONDS:-300}"
BACKUP_LOG="$HOMEDIR/immich-teldrive-backup.log"

if [ -f "$LOG" ]; then
  SZ=$(wc -c < "$LOG" 2>/dev/null || echo 0)
  if [ "$SZ" -gt 2097152 ]; then mv -f "$LOG" "$LOG.old"; fi
fi

if [ ! -f "$ACCOUNTS" ]; then
  echo "$(date) accounts file missing; skipping" >> "$LOG"
  exit 0
fi

mapfile -t ACC_LINES < <("$PY" - "$ACCOUNTS" <<'PY'
import json, sys
try:
    d = json.load(open(sys.argv[1]))
except Exception:
    sys.exit(0)
for a in d.get("accounts", []):
    rem = a.get("rclone_remote")
    if not rem:
        continue
    role = a.get("role")
    if role == "split" and a.get("mount"):
        print("%s|%s|%s" % (a.get("id", ""), a["mount"], rem))
    elif role == "backup":
        print("%s|backup|%s" % (a.get("id", ""), rem))
PY
)

SPLIT_ID=(); SPLIT_MOUNT=(); SPLIT_REMOTE=(); BACKUP_REMOTE=()
for line in "${ACC_LINES[@]}"; do
  [ -n "$line" ] || continue
  IFS='|' read -r id kind rest <<< "$line"
  if [ "$kind" = "backup" ]; then
    BACKUP_REMOTE+=("$rest")
  elif [ -n "$rest" ]; then
    SPLIT_ID+=("$id"); SPLIT_MOUNT+=("$kind"); SPLIT_REMOTE+=("$rest")
  fi
done
[ ${#SPLIT_MOUNT[@]} -gt 0 ] || exit 0

ACTIVE=()
for i in "${!SPLIT_MOUNT[@]}"; do
  MP="$STORAGE/${SPLIT_MOUNT[$i]}"
  grep -qs " $MP fuse.rclone " /proc/mounts && ACTIVE+=("$i")
done
if [ ${#ACTIVE[@]} -eq 0 ]; then
  echo "$(date) no split mount active; skipping" >> "$LOG"
  exit 0
fi

if ! mkdir "$LOCKDIR" 2>/dev/null; then exit 0; fi
trap 'rmdir "$LOCKDIR" 2>/dev/null' EXIT

mapfile -d '' -t PENDING < <(find "$UPLOAD" \( -name '.immich' -prune \) -o \( -type f -mmin +1 -print0 \))

declare -a BYTES
if [ ${#PENDING[@]} -gt 0 ]; then
  for i in "${ACTIVE[@]}"; do
    B=$("$RCLONE" --config "$RCONF" size --json "${SPLIT_REMOTE[$i]}:immich/upload" 2>/dev/null | "$PY" -c 'import json,sys
try: print(int(json.load(sys.stdin).get("bytes") or 0))
except Exception: print(0)')
    BYTES[$i]=${B:-0}
  done
fi

for SRC in "${PENDING[@]}"; do
  REL="${SRC#$UPLOAD/}"
  BEST="${ACTIVE[0]}"
  for i in "${ACTIVE[@]}"; do
    if [ "${BYTES[$i]:-0}" -lt "${BYTES[$BEST]:-0}" ]; then BEST=$i; fi
  done
  MOUNT="${SPLIT_MOUNT[$BEST]}"
  DST="$STORAGE/$MOUNT/immich/upload/$REL"
  mkdir -p "$(dirname "$DST")"

  DIRPART="$(dirname "$REL")"
  if [ "$DIRPART" = "." ]; then UPSTEPS=1; else
    SLASHES=$(awk -F/ '{print NF-1}' <<< "$DIRPART"); UPSTEPS=$((SLASHES + 2))
  fi
  LINKPREFIX=""; j=0
  while [ $j -lt $UPSTEPS ]; do LINKPREFIX="../$LINKPREFIX"; j=$((j+1)); done
  LINKTARGET="${LINKPREFIX}${MOUNT}/immich/upload/$REL"
  FSZ=$(stat -c %s "$SRC" 2>/dev/null || echo 0)

  OK=0; ATTEMPT=1
  while [ $ATTEMPT -le 3 ]; do
    if mv "$SRC" "$DST" 2>/dev/null; then
      if ln -s "$LINKTARGET" "$SRC" 2>/dev/null; then
        chown -h 10276:10276 "$SRC"
        echo "$(date) moved $REL to ${SPLIT_ID[$BEST]}" >> "$LOG"
        BYTES[$BEST]=$(( ${BYTES[$BEST]:-0} + FSZ ))
        OK=1; break
      else
        mv "$DST" "$SRC" 2>/dev/null
      fi
    fi
    sleep $((ATTEMPT * 10)); ATTEMPT=$((ATTEMPT + 1))
  done
  [ "$OK" = "0" ] && echo "$(date) FAILED $REL (will retry next pass)" >> "$LOG"
done

# Copy new files from each split account to each backup account.
if [ ${#BACKUP_REMOTE[@]} -gt 0 ]; then
  NOW=$(date +%s); LAST=0
  [ -f "$BKSTAMP" ] && LAST=$(cat "$BKSTAMP" 2>/dev/null || echo 0)
  if [ $((NOW - LAST)) -ge "$BACKUP_EVERY" ] && mkdir "$BKLOCK" 2>/dev/null; then
    echo "$NOW" > "$BKSTAMP"
    (
      trap 'rmdir "$BKLOCK" 2>/dev/null' EXIT
      if [ -f "$BACKUP_LOG" ]; then
        SZ=$(wc -c < "$BACKUP_LOG" 2>/dev/null || echo 0)
        [ "$SZ" -gt 2097152 ] && mv -f "$BACKUP_LOG" "$BACKUP_LOG.old"
      fi
      for B in "${BACKUP_REMOTE[@]}"; do
        for S in "${SPLIT_REMOTE[@]}"; do
          "$RCLONE" --config "$RCONF" copy "$S:immich/upload" "$B:immich/upload" --timeout 10m --contimeout 1m >> "$BACKUP_LOG" 2>&1
          echo "$(date) backup copy $S -> $B exit $?" >> "$BACKUP_LOG"
        done
      done
    ) >/dev/null 2>&1 &
  fi
fi
