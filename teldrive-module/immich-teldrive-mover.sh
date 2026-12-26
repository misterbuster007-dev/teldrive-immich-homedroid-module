#!/system/bin/sh
# Wrapper: run the Python mover with the bundled Python.
TD_HOME="${TD_HOME:-/data/adb/teldrive-immich}"
if [ -f /data/adb/modules/teldrive-immich/env.sh ]; then
  . /data/adb/modules/teldrive-immich/env.sh
fi
PY="${TD_PY:-$TD_HOME/usr/bin/python3}"
[ -x "$PY" ] || PY="/data/data/com.termux/files/usr/bin/python3"
exec "$PY" "$TD_HOME/immich-teldrive-mover.py"
