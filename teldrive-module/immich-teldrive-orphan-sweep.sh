#!/system/bin/sh
# Multi-account orphan sweep for Immich + Teldrive.
# A file is an orphan when no Immich symlink in upload/ points to it on that
# account. Orphans older than 7 days are deleted from split and backup accounts.
TD_HOME="${TD_HOME:-/data/adb/teldrive-immich}"
if [ -f /data/adb/modules/teldrive-immich/env.sh ]; then
  . /data/adb/modules/teldrive-immich/env.sh
fi
STORAGE="${TD_STORAGE:-${IMMICH_STORAGE:-/data/user/0/dev.homedroid/files/appdata/immich/storage}}"
ACCOUNTS="${TD_ACCOUNTS:-/data/adb/modules/teldrive-immich/accounts.json}"
STAMP="${TD_SWEEP_STAMP:-$TD_HOME/.immich-orphan-sweep.stamp}"
PY="${TD_PY:-$TD_HOME/usr/bin/python3}"
[ -x "$PY" ] || PY="/data/data/com.termux/files/usr/bin/python3"
RCLONE="${TD_RCLONE:-$TD_HOME/bin/rclone}"
[ -x "$RCLONE" ] || RCLONE="/data/data/com.termux/files/usr/bin/rclone"
RCONF="${TD_RCONF:-$TD_HOME/etc/rclone.conf}"
[ -f "$RCONF" ] || RCONF="/data/data/com.termux/files/home/.config/rclone/rclone.conf"
LOG="$TD_HOME/immich-teldrive-mover.log"
MAX_AGE="${TD_SWEEP_MAX_AGE:-604800}"

if [ -f "$STAMP" ]; then
  AGE=$(( $(date +%s) - $(stat -c %Y "$STAMP" 2>/dev/null || echo 0) ))
  [ "$AGE" -lt 86400 ] && exit 0
fi

if [ ! -f "$ACCOUNTS" ]; then exit 0; fi

# Need at least one active split mount before sweeping.
ACTIVE=$("$PY" - "$ACCOUNTS" "$STORAGE" <<'PY'
import json, sys
try:
    d = json.load(open(sys.argv[1]))
except Exception:
    sys.exit(0)
storage = sys.argv[2].rstrip("/")
mounts = open("/proc/mounts").read()
for a in d.get("accounts", []):
    if a.get("role") == "split" and a.get("mount"):
        mp = storage + "/" + a["mount"]
        if (" " + mp + " fuse.rclone ") in mounts:
            print("1"); break
PY
)
[ "$ACTIVE" = "1" ] || exit 0
touch "$STAMP"

export SW_STORAGE="$STORAGE" SW_ACCOUNTS="$ACCOUNTS" SW_RCLONE="$RCLONE" SW_CONF="$RCONF" SW_LOG="$LOG" SW_MAX_AGE="$MAX_AGE"
"$PY" - <<'PY'
import calendar, json, os, subprocess, time
UPLOAD = os.environ["SW_STORAGE"] + "/upload"
LOG = os.environ["SW_LOG"]
RCLONE = os.environ["SW_RCLONE"]
CONF = os.environ["SW_CONF"]
MAX_AGE = int(os.environ["SW_MAX_AGE"])

try:
    data = json.load(open(os.environ["SW_ACCOUNTS"]))
except Exception as e:
    print("sweep: cannot read accounts:", e); raise SystemExit(0)

splits = []   # (id, mount, remote)
backups = []  # (id, remote)
for a in data.get("accounts", []):
    rem = a.get("rclone_remote")
    if not rem:
        continue
    if a.get("role") == "split" and a.get("mount"):
        splits.append((a.get("id", ""), a["mount"], rem))
    elif a.get("role") == "backup":
        backups.append((a.get("id", ""), rem))
if not splits:
    raise SystemExit(0)

ref = {}  # account id -> set of relative paths under immich/upload
mount_to_id = {}
for acc_id, mount, _ in splits:
    ref[acc_id] = set()
    mount_to_id[mount] = acc_id

for root, dirs, files in os.walk(UPLOAD):
    for f in files:
        p = os.path.join(root, f)
        if not os.path.islink(p):
            continue
        tgt = os.readlink(p)
        if not os.path.isabs(tgt):
            tgt = os.path.normpath(os.path.join(root, tgt))
        for mount, acc_id in mount_to_id.items():
            marker = "/" + mount + "/immich/upload/"
            if marker in tgt:
                ref[acc_id].add(tgt.split(marker, 1)[1])
                break

all_ref = set()
for s in ref.values():
    all_ref |= s

deleted = 0

def sweep_remote(remote, keep):
    global deleted
    try:
        out = subprocess.check_output(
            [RCLONE, "--config", CONF, "lsjson", "-R", "--files-only", remote + ":immich/upload"],
            stderr=subprocess.DEVNULL, timeout=300)
        items = json.loads(out)
    except Exception as e:
        print("sweep: listing failed for", remote, e); return
    now = time.time()
    for it in items:
        path = it.get("Path", "")
        if not path or path in keep:
            continue
        try:
            ts = calendar.timegm(time.strptime(it.get("ModTime", "")[:19], "%Y-%m-%dT%H:%M:%S"))
        except Exception:
            ts = now - MAX_AGE - 1
        if now - ts < MAX_AGE:
            continue
        subprocess.run([RCLONE, "--config", CONF, "deletefile", remote + ":immich/upload/" + path],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=300)
        with open(LOG, "a") as lf:
            lf.write(time.strftime("%a %b %d %H:%M:%S %Y") + " orphan-deleted " + remote + " " + path + "\n")
        deleted += 1

for acc_id, mount, remote in splits:
    sweep_remote(remote, ref.get(acc_id, set()))
for acc_id, remote in backups:
    sweep_remote(remote, all_ref)

print("sweep complete, deleted", deleted)
PY
