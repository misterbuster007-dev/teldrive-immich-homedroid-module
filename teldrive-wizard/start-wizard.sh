#!/system/bin/sh
# Start the Teldrive setup wizard helper on the phone.
# Usage (as root): sh start-wizard.sh
# The wizard listens on 127.0.0.1:8091 only. To open it from a PC, run on the PC:
#   adb forward tcp:8091 tcp:8091
# then open http://127.0.0.1:8091 in a browser.
WIZ_DIR="${WIZ_DIR:-/data/data/com.termux/files/home/teldrive-wizard}"
PY="/data/data/com.termux/files/usr/bin/python3"
LOG="$WIZ_DIR/wizard.log"

if [ ! -x "$PY" ]; then echo "python3 not found at $PY"; exit 1; fi
mkdir -p "$WIZ_DIR/.state"
# Stop an older helper, keep other things untouched.
pkill -f "wizard-server.py" 2>/dev/null
sleep 1
nohup "$PY" "$WIZ_DIR/wizard-server.py" >>"$LOG" 2>&1 &
sleep 1
if pgrep -f "wizard-server.py" >/dev/null 2>&1; then
  echo "wizard started on http://127.0.0.1:8091"
else
  echo "wizard did not start; check $LOG"
  tail -n 20 "$LOG"
  exit 1
fi
