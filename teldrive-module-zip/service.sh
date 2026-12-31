#!/system/bin/sh
# Teldrive Immich multi-account supervisor

MODDIR="${0%/*}"

# Source env
. "${MODDIR}/env.sh"

# Wait for boot to complete
while [ "$(getprop sys.boot_completed)" != "1" ]; do
  sleep 5
done

mkdir -p "${TD_STATE}" 2>/dev/null

rotate_log() {
  F="$1"
  [ -f "$F" ] || return 0
  SZ=$(wc -c < "$F" 2>/dev/null || echo 0)
  [ "$SZ" -gt 2097152 ] && mv -f "$F" "$F.old" 2>/dev/null
  return 0
}
rotate_log "${MODDIR}/wizard.log"
rotate_log "${MODDIR}/supervisor.log"
rotate_log "${TD_HOME}/media-watch.log"
rotate_log "${TD_HOME}/telegram-bot.log"
rotate_log "${TD_HOME}/immich-teldrive-mover.log"

# Warn about any old teldrive/immich script in service.d (it would be a second supervisor).
for f in /data/adb/service.d/*; do
  [ -e "$f" ] || continue
  case "${f##*/}" in
    *teldrive*|*immich*|*Teldrive*|*Immich*)
      echo "$(date) WARNING: old script in service.d may start a second supervisor: $f" >> "${MODDIR}/supervisor.log"
      ;;
  esac
done

# Refuse to start if the supervisor lock points at a live process.
LOCK="${TD_STATE}/supervisor.pid"
if [ -f "$LOCK" ]; then
  OLD="$(cat "$LOCK" 2>/dev/null)"
  ALIVE=0
  if [ -n "$OLD" ] && kill -0 "$OLD" 2>/dev/null; then
    CMDLINE="$(tr '\0' ' ' < /proc/$OLD/cmdline 2>/dev/null)"
    case "$CMDLINE" in
      *teldrive-immich*) ALIVE=1 ;;
    esac
  fi
  if [ "$ALIVE" = "1" ]; then
    echo "$(date) supervisor already running (PID $OLD); not starting another" >> "${MODDIR}/supervisor.log"
    exit 0
  else
    rm -f "$LOCK"
  fi
fi

# An interrupted storage switch keeps the saved primary and resumes normal catch-up.
if [ -f "${TD_STATE}/layout-switch-pause" ]; then
  rm -f "${TD_STATE}/layout-switch-pause" "${TD_STATE}/layout-pending.json.applying"
fi

# Start wizard server in background
nohup "${MODDIR}/python3" "${MODDIR}/wizard-server.py" >> "${MODDIR}/wizard.log" 2>&1 &

# Start media-root watcher (repairs "switched media root" glitch) with crash recovery
(
  while true; do
    nohup "${MODDIR}/python3" "${MODDIR}/immich-media-watch.py" >> "${MODDIR}/media-watch.log" 2>&1
    echo "$(date) media-watch exited; restarting in 5s" >> "${MODDIR}/supervisor.log"
    sleep 5
  done
) &

# Start Telegram bot daemon (alerts + commands) with crash recovery
(
  while true; do
    nohup "${MODDIR}/python3" "${MODDIR}/telegram-bot.py" >> "${MODDIR}/telegram-bot.log" 2>&1
    echo "$(date) telegram-bot exited; restarting in 5s" >> "${MODDIR}/supervisor.log"
    sleep 5
  done
) &

# Start supervisor
nohup "${MODDIR}/teldrive-immich.sh" >> "${MODDIR}/supervisor.log" 2>&1 &

# Optional Immich machine learning uses its own local service and image.
if [ -f "${TD_STATE}/immich-ml.enabled" ]; then
  nohup "${MODDIR}/python3" "${MODDIR}/immich-ml.py" supervise >> "${TD_STATE}/immich-ml-supervisor.log" 2>&1 &
fi
