#!/system/bin/sh
# Wrapper: run the Python mover with the bundled Python.
TD_HOME="${TD_HOME:-/data/adb/teldrive-immich}"
TD_MODDIR="${TD_MODDIR:-/data/adb/modules/teldrive-immich}"
if [ -f /data/adb/modules/teldrive-immich/env.sh ]; then
  . /data/adb/modules/teldrive-immich/env.sh
fi
PY="${TD_PY:-$TD_HOME/usr/bin/python3}"
exec "$PY" "$TD_MODDIR/immich-teldrive-mover.py" "$@"
