#!/usr/bin/env python3
"""Watch Immich media root and repair the "switched media root" glitch.

Checks every 15 seconds:
  * immich-server process (proot) presence and restarts
  * IMMICH_MEDIA_LOCATION in the running process env
  * export line in the image start.sh
  * real files left in the image upload folder (candidate B)

On a problem: re-pin start.sh, kill immich-server so Homedroid restarts it
with /data, then move leftover files back to app data. Logs to media-watch.log
and supervisor.log. Sets repair-in-progress flag so the mover/sweep pause.
"""
import os
import sys
import time
import signal
import shutil
import json
import subprocess
try:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import telegram_common as tg
except Exception:
    tg = None

TD_HOME = os.environ.get("TD_HOME", "/data/adb/teldrive-immich")
TD_STATE = os.environ.get("TD_STATE", os.path.join(TD_HOME, ".state"))

def _read_state_media_root():
    try:
        with open(os.path.join(TD_STATE, "media_root"), "r", encoding="utf-8") as f:
            v = f.read().strip()
            if v:
                return v
    except Exception:
        pass
    return None

CANDIDATE_A = os.environ.get("TD_CANDIDATE_A") or os.environ.get("IMMICH_STORAGE") or _read_state_media_root() or "/data/user/0/dev.homedroid/files/appdata/immich/storage"
CANDIDATE_B = os.environ.get("TD_CANDIDATE_B") or "/data/user/0/dev.homedroid/files/images/immich-server/usr/src/app/upload"
START_SH = "/data/user/0/dev.homedroid/files/images/immich-server/usr/src/app/server/bin/start.sh"
FLAG = os.path.join(TD_STATE, "repair-in-progress")
LAST_PID_FILE = os.path.join(TD_STATE, "immich-watch.pid")
COOLDOWN_FILE = os.path.join(TD_STATE, "repair-cooldown")
RESTART_TIMES_FILE = os.path.join(TD_STATE, "restart-times.json")
AUTO_PAUSE_FILE = os.path.join(TD_STATE, "auto-pause")
REPAIR_TIMES_FILE = os.path.join(TD_STATE, "repair-times.json")
PAUSE_SECONDS = 3600
LOG = os.path.join(TD_HOME, "media-watch.log")
SUP_LOG = "/data/adb/modules/teldrive-immich/supervisor.log"


def log(msg):
    line = "%s %s\n" % (time.strftime("%a %b %d %H:%M:%S"), msg)
    for path in (LOG, SUP_LOG):
        try:
            with open(path, "a") as f:
                f.write(line)
        except Exception:
            pass


def alert(event_type, text, critical=False):
    """Send a Telegram alert if allowed (rate limit, silent hours)."""
    if tg is None:
        return
    try:
        if tg.is_silent_hours() and not critical:
            return
        if not tg.rate_ok(event_type):
            return
        tg.send_message(text)
    except Exception:
        pass


def read_environ(pid):
    out = {}
    try:
        with open("/proc/%d/environ" % pid, "rb") as f:
            for part in f.read().split(b"\x00"):
                if b"=" in part:
                    k, v = part.split(b"=", 1)
                    out[k.decode("utf-8", "replace")] = v.decode("utf-8", "replace")
    except Exception:
        pass
    return out


def cmdline(pid):
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            return f.read()
    except Exception:
        return b""


def find_proot_pid():
    # The proot process whose cmdline points at the immich-server image.
    fallback = None
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        c = cmdline(pid)
        if b"images/immich-server" in c:
            if b"proot" in c or b"libproot" in c:
                return pid
            if fallback is None:
                fallback = pid
    return fallback


def find_immich_main():
    # The main immich server process (cmd "immich"). Prefer a direct child of
    # the proot process so transient child processes are not mistaken for it.
    proot = find_proot_pid()
    if proot is not None:
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            pid = int(name)
            try:
                ppid = int(open("/proc/%d/stat" % pid).read().split()[3])
            except Exception:
                continue
            if ppid != proot:
                continue
            try:
                c = cmdline(pid).strip()
            except Exception:
                continue
            if c == b"immich":
                return pid
    # Fallback when proot is gone: process with cmdline exactly "immich".
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            c = cmdline(pid).strip()
        except Exception:
            continue
        if c == b"immich":
            env = read_environ(pid)
            if "IMMICH_MEDIA_LOCATION" in env or "UPLOAD_LOCATION" in env:
                return pid
    return None


PROOT_CMD_FILE = os.path.join(TD_STATE, "immich-proot-cmd.json")


def save_proot_cmd():
    """Save the proot command line while a managed proot process exists."""
    p = find_proot_pid()
    if p is None:
        return
    try:
        raw = open("/proc/%d/cmdline" % p, "rb").read()
    except Exception:
        return
    args = [a.decode("utf-8", "replace") for a in raw.split(b"\x00") if a]
    if not args:
        return
    try:
        with open(PROOT_CMD_FILE, "w") as f:
            json.dump(args, f)
    except Exception:
        pass


def load_proot_cmd():
    try:
        args = json.load(open(PROOT_CMD_FILE))
        if isinstance(args, list) and args:
            return args
    except Exception:
        pass
    return None


def start_immich_manually():
    # shortcut: manual proot start is best-effort; needs a saved cmd from a prior managed run; untested on this phone.
    """Start Immich via a saved proot command (orphaned case fallback)."""
    args = load_proot_cmd()
    if not args:
        log("repair: no saved proot command; cannot start manually")
        return False
    log_path = os.path.join(TD_HOME, "immich-manual.log")
    try:
        with open(log_path, "ab") as lf:
            proc = subprocess.Popen(
                args, stdout=lf, stderr=lf, stdin=subprocess.DEVNULL,
                start_new_session=True, close_fds=True)
        log("repair: started immich manually via saved proot cmd (pid=%d)" % proc.pid)
        return True
    except Exception as e:
        log("repair: manual start failed: %s" % e)
        return False


def immich_pgrp():
    # Process group id for the running immich server (for killpg).
    p = find_proot_pid()
    if p is None:
        p = find_immich_main()
    if p is None:
        return None
    try:
        return int(open("/proc/%d/stat" % p).read().split()[4])
    except Exception:
        return p


def find_media_loc():
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        pid = int(name)
        env = read_environ(pid)
        if "IMMICH_MEDIA_LOCATION" in env or "UPLOAD_LOCATION" in env:
            return env.get("IMMICH_MEDIA_LOCATION") or env.get("UPLOAD_LOCATION"), pid
    return None, None


def b_real_file_count():
    if not os.path.isdir(CANDIDATE_B):
        return 0
    count = 0
    for root, dirs, files in os.walk(CANDIDATE_B):
        for fn in files:
            if fn == ".immich":
                continue
            p = os.path.join(root, fn)
            if os.path.islink(p):
                continue
            try:
                st = os.lstat(p)
            except Exception:
                continue
            if os.path.isfile(p) and st.st_size > 0:
                count += 1
    return count


def startsh_has_line():
    try:
        with open(START_SH) as f:
            return "export IMMICH_MEDIA_LOCATION=/data" in f.read()
    except Exception:
        return False


def add_line_to_startsh():
    try:
        with open(START_SH) as f:
            content = f.read()
    except Exception:
        return False
    if "export IMMICH_MEDIA_LOCATION=/data" in content:
        return True
    try:
        shutil.copy2(START_SH, START_SH + ".bak")
    except Exception:
        pass
    marker = 'if [ -f "${SERVER_HOME}/dist/main.js" ]; then'
    line = "export IMMICH_MEDIA_LOCATION=/data\n"
    if marker in content:
        content = content.replace(marker, line + marker, 1)
    else:
        content = content.replace("exec node", line + "exec node", 1)
    try:
        with open(START_SH, "w") as f:
            f.write(content)
        return True
    except Exception:
        return False


def move_b_to_a():
    if not os.path.isdir(CANDIDATE_B):
        return 0
    moved = 0
    for root, dirs, files in os.walk(CANDIDATE_B):
        for fn in files:
            if fn == ".immich":
                continue
            src = os.path.join(root, fn)
            if os.path.islink(src):
                continue
            try:
                st = os.lstat(src)
            except Exception:
                continue
            if not os.path.isfile(src):
                continue
            rel = os.path.relpath(src, CANDIDATE_B)
            dst = os.path.join(CANDIDATE_A, rel)
            if os.path.exists(dst):
                log("move_b_to_a: skipping %s (already exists in A)" % rel)
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            try:
                os.rename(src, dst)
                moved += 1
            except Exception:
                try:
                    shutil.copy2(src, dst)
                    os.remove(src)
                    moved += 1
                except Exception:
                    pass
    # remove now-empty dirs in B
    for root, dirs, files in os.walk(CANDIDATE_B, topdown=False):
        for d in dirs:
            p = os.path.join(root, d)
            try:
                if not os.listdir(p):
                    os.rmdir(p)
            except Exception:
                pass
    return moved


def set_flag():
    try:
        with open(FLAG, "w") as f:
            f.write("1\n")
    except Exception:
        pass


def clear_flag():
    try:
        os.remove(FLAG)
    except Exception:
        pass


def is_auto_paused():
    try:
        expiry = float(open(AUTO_PAUSE_FILE).read().strip())
        if time.time() < expiry:
            return True, expiry
        try:
            os.remove(AUTO_PAUSE_FILE)
        except Exception:
            pass
    except Exception:
        pass
    return False, None


def set_auto_pause():
    try:
        os.makedirs(TD_STATE, exist_ok=True)
        with open(AUTO_PAUSE_FILE, "w") as f:
            f.write(str(time.time() + PAUSE_SECONDS))
    except Exception:
        pass


def cooldown_active():
    try:
        t = float(open(COOLDOWN_FILE).read().strip())
        return (time.time() - t) < 120
    except Exception:
        return False


def set_cooldown():
    try:
        with open(COOLDOWN_FILE, "w") as f:
            f.write(str(time.time()))
    except Exception:
        pass


def repair(manual=False):
    restart_warning = ""
    def report(event_type, message, critical=False):
        if manual and tg is not None:
            tg.menu_message(message, reply_markup=tg.back_tools())
        else:
            alert(event_type, message, critical)
    # Track repair runs (not raw restarts). Pause only if repair itself ran too often.
    try:
        _rt = json.load(open(REPAIR_TIMES_FILE)) if os.path.exists(REPAIR_TIMES_FILE) else []
    except Exception:
        _rt = []
    _rt = [t for t in _rt if time.time() - t < 3600]
    if len(_rt) >= 3:
        report("repair_cap", "Immich repaired %d times in 1 hour. Auto-repair paused for %d s. Check Homedroid." % (len(_rt), PAUSE_SECONDS), critical=True)
        set_auto_pause()
        log("auto-repair paused for %d s (repair cap exceeded: %d repairs)" % (PAUSE_SECONDS, len(_rt)))
        return
    if cooldown_active():
        log("repair skipped: cooldown active")
        return
    set_flag()
    set_cooldown()
    # record this repair run
    _rt.append(time.time())
    try:
        os.makedirs(TD_STATE, exist_ok=True)
        with open(REPAIR_TIMES_FILE, "w") as f:
            json.dump(_rt, f)
    except Exception:
        pass
    try:
        log("repair started")
        # 1. re-pin start.sh
        if not startsh_has_line():
            if add_line_to_startsh():
                log("repair: added IMMICH_MEDIA_LOCATION line to start.sh")
            else:
                log("repair: FAILED to add line to start.sh")
        else:
            log("repair: start.sh already has the line")

        media_loc, _ = find_media_loc()
        bcount = b_real_file_count()
        need_restart = (media_loc not in (None, "/data")) or (bcount > 0)

        if need_restart:
            proot = find_proot_pid()
            mainp = find_immich_main()
            pg = immich_pgrp()
            old_pid = proot if proot is not None else mainp
            log("repair: killing immich-server (proot=%s main=%s pgrp=%s) (media_loc=%s bcount=%d)" % (proot, mainp, pg, media_loc, bcount))
            killed = False
            if pg is not None:
                try:
                    os.killpg(pg, signal.SIGTERM)
                    killed = True
                except Exception as e:
                    log("repair: killpg failed %s" % e)
            if not killed and mainp is not None:
                try:
                    os.kill(mainp, signal.SIGTERM)
                    killed = True
                except Exception as e:
                    log("repair: kill failed %s" % e)
            # wait for exit
            for _ in range(20):
                time.sleep(0.5)
                if mainp is not None and not os.path.exists("/proc/%d" % mainp):
                    break
                if mainp is None:
                    break
            if mainp is not None and os.path.exists("/proc/%d" % mainp):
                try:
                    os.kill(mainp, signal.SIGKILL)
                except Exception:
                    pass
                time.sleep(2)
            # wait for restart (new immich process with /data)
            new_main = None
            wait_iters = 60 if proot is not None else 5
            for _ in range(wait_iters):
                time.sleep(2)
                m = find_immich_main()
                if m is not None and m != old_pid:
                    new_main = m
                    break
                # also accept a new proot
                pp = find_proot_pid()
                if pp is not None and pp != (proot if proot is not None else -1):
                    new_main = pp
                    break
            if new_main is not None:
                log("repair: new immich-server pid=%d" % new_main)
            elif proot is None:
                # Orphaned case: Homedroid will not restart; try manual start.
                log("repair: no restart from Homedroid (orphaned); attempting manual start")
                if start_immich_manually():
                    # Wait briefly for the new process to appear.
                    for _ in range(15):
                        time.sleep(2)
                        m = find_immich_main()
                        if m is not None:
                            log("repair: manual start produced immich pid=%d" % m)
                            report("manual_start_ok", "Immich restarted manually (pid=%d)." % m)
                            break
                for _ in range(30):
                    ml, _ = find_media_loc()
                    if ml == "/data":
                        break
                    time.sleep(2)
                ml, _ = find_media_loc()
                log("repair: media_loc after restart = %s" % ml)
            else:
                log("repair: no restart detected within timeout")
                restart_warning = "Immich did not restart after repair. Please check Homedroid."
                if not manual:
                    report("repair_no_restart", restart_warning, critical=True)
        # 3. move leftover files B -> A
        moved = move_b_to_a()
        if moved:
            log("repair: moved %d files from image folder to app data" % moved)
        log("repair finished")
        result = "Immich media-root repair finished. Moved %d files." % moved
        if manual and restart_warning:
            result += "\n" + restart_warning
        report("repair_finished", result)
    finally:
        clear_flag()


def main():
    os.makedirs(TD_STATE, exist_ok=True)
    # Single-watcher lock.
    lock = os.path.join(TD_STATE, "media-watch.pid")
    try:
        old = int(open(lock).read().strip())
        alive = False
        if old != os.getpid() and os.path.exists("/proc/%d" % old):
            try:
                cmd = open("/proc/%d/cmdline" % old, "rb").read()
                if b"media-watch" in cmd or b"immich-media-watch" in cmd:
                    alive = True
            except Exception:
                pass
        if alive:
            log("media-watch already running (PID %d); exiting" % old)
            return
        else:
            try:
                os.remove(lock)
            except Exception:
                pass
    except Exception:
        pass
    try:
        with open(lock, "w") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass
    log("media-watch starting")
    # rotate own log
    try:
        import os as _os
        if _os.path.getsize(LOG) > 2097152:
            _os.replace(LOG, LOG + ".old")
    except Exception:
        pass
    save_proot_cmd()
    # On a new boot, old restart counts are stale.
    try:
        boot = open("/proc/sys/kernel/random/boot_id").read().strip()
        boot_file = os.path.join(TD_STATE, "boot-id")
        old_boot = ""
        try:
            old_boot = open(boot_file).read().strip()
        except Exception:
            pass
        if boot and boot != old_boot:
            with open(boot_file, "w") as f:
                f.write(boot)
            with open(RESTART_TIMES_FILE, "w") as f:
                json.dump([], f)
            try:
                os.remove(AUTO_PAUSE_FILE)
            except Exception:
                pass
    except Exception:
        pass
    # Record the current Immich pid without counting it as a restart.
    last_pid = None
    try:
        _m = find_immich_main()
        _p = find_proot_pid()
        last_pid = _m if _m is not None else _p
        if last_pid is not None:
            with open(LAST_PID_FILE, "w") as f:
                f.write(str(last_pid))
    except Exception:
        pass
    skip_next_change = False
    last_pause_log = 0.0
    while True:
        try:
            # handle triggers from telegram bot
            if os.path.exists(os.path.join(TD_STATE, "repair-trigger")):
                try:
                    os.remove(os.path.join(TD_STATE, "repair-trigger"))
                except Exception:
                    pass
                # Manual intervention: resume auto-repair.
                try:
                    os.remove(AUTO_PAUSE_FILE)
                except Exception:
                    pass
                log("repair triggered via telegram")
                repair(manual=True)
                continue
            if os.path.exists(os.path.join(TD_STATE, "restart-trigger")):
                try:
                    os.remove(os.path.join(TD_STATE, "restart-trigger"))
                except Exception:
                    pass
                log("restart triggered via telegram")
                # kill immich to let homedroid restart it
                pg = immich_pgrp()
                if pg is not None:
                    try:
                        os.killpg(pg, signal.SIGTERM)
                        skip_next_change = True
                    except Exception:
                        pass
                if not skip_next_change and tg is not None:
                    tg.menu_message("Could not request an Immich restart.", reply_markup=tg.back_tools())
                continue
            proot = find_proot_pid()
            mainp = find_immich_main()
            track = mainp if mainp is not None else proot
            media_loc, _ = find_media_loc()
            bcount = b_real_file_count()
            has_line = startsh_has_line()

            if track is not None and track != last_pid:
                log("immich-server process changed: pid %s -> %s" % (last_pid, track))
                if skip_next_change and tg is not None:
                    tg.menu_message("Immich restarted.", reply_markup=tg.back_tools())
                count_it = last_pid is not None and not skip_next_change
                skip_next_change = False
                last_pid = track
                try:
                    with open(LAST_PID_FILE, "w") as f:
                        f.write(str(track))
                except Exception:
                    pass
                if count_it:
                    # track restart times for status display only (not for auto-pause)
                    try:
                        times = json.load(open(RESTART_TIMES_FILE)) if os.path.exists(RESTART_TIMES_FILE) else []
                    except Exception:
                        times = []
                    times.append(time.time())
                    times = [t for t in times if time.time() - t < 3600]
                    try:
                        os.makedirs(TD_STATE, exist_ok=True)
                        with open(RESTART_TIMES_FILE, "w") as f:
                            json.dump(times, f)
                    except Exception:
                        pass

            # Network and thermal guards (rate-limited alerts).
            try:
                net_ok = True
                try:
                    s = __import__("socket").create_connection(("8.8.8.8", 53), timeout=5)
                    s.close()
                except Exception:
                    net_ok = False
                if not net_ok:
                    alert("network_down", "Network appears down on the phone.", critical=False)
            except Exception:
                pass
            try:
                c = None
                # Battery temp is tenths of a degree; thermal zones are millidegrees.
                for cand, div in (("/sys/class/power_supply/battery/temp", 10.0),
                                  ("/sys/class/thermal/thermal_zone0/temp", 1000.0)):
                    try:
                        c = int(open(cand).read().strip()) / div
                        break
                    except Exception:
                        pass
                if c is not None:
                    if c >= 45.0:
                        alert("thermal_high", "Battery temperature high: %.1f C" % c, critical=True)
            except Exception:
                pass

            paused, expiry = is_auto_paused()
            if paused:
                nowt = time.time()
                if nowt - last_pause_log >= 60:
                    log("auto-repair paused until %s; skipping repair this cycle" % time.strftime("%H:%M:%S", time.localtime(expiry)))
                    last_pause_log = nowt
                continue

            need = False
            reasons = []
            save_proot_cmd()
            if proot is not None or mainp is not None:
                if media_loc not in (None, "/data"):
                    need = True
                    reasons.append("media_loc=%s" % media_loc)
                if not has_line:
                    need = True
                    reasons.append("start.sh missing line")
                if bcount > 0:
                    need = True
                    reasons.append("b_has_files=%d" % bcount)
            if need:
                log("repair needed: " + ", ".join(reasons))
                alert("glitch_detected", "Immich glitch detected: " + ", ".join(reasons), critical=True)
                repair()
        except Exception as e:
            log("watch loop error: %s" % e)
        finally:
            time.sleep(15)


if __name__ == "__main__":
    main()
