import csv
import ctypes
import hid
import json
import logging
import os
import re
import sys
import threading
import time
from datetime import datetime
from logging.handlers import RotatingFileHandler
from PIL import Image, ImageDraw
import pystray
from winotify import Notification

# Acquire the single-instance mutex before opening any files. A second process
# must not hold debug.log open while the first instance is rotating it.
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CreateMutexW.argtypes = (ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p)
kernel32.CreateMutexW.restype = ctypes.c_void_p
instance_mutex = kernel32.CreateMutexW(None, False, "AstroA30BatteryTray")
mutex_error = ctypes.get_last_error()
if not instance_mutex:
    raise ctypes.WinError(mutex_error)
if mutex_error == 183:  # ERROR_ALREADY_EXISTS
    sys.exit(0)

APP_DIR = os.path.join(os.path.expanduser("~"), ".astro_a30")
os.makedirs(APP_DIR, exist_ok=True)
STATE_FILE = os.path.join(APP_DIR, "state.json")
STATE_TMP_FILE = os.path.join(APP_DIR, "state.json.tmp")
HEALTH_LOG = os.path.join(APP_DIR, "battery_health.csv")

# Folder for debug.log, e.g. r"E:\AstroLogs" (None = same folder as state.json)
LOG_DIR = None

VID, PID = 0x9886, 0x0050

# Size-based rotation: keep debug.log plus five numbered archives
# (debug.log.1 is the newest archive). The oldest archive is removed on rotation.
LOG_MAX_BYTES = 1 * 1024 * 1024  # 1 MiB per file
LOG_BACKUP_COUNT = 5

log = logging.getLogger("astro_a30")
log.setLevel(logging.INFO)
try:
    os.makedirs(LOG_DIR or APP_DIR, exist_ok=True)
    _handler = RotatingFileHandler(
        os.path.join(LOG_DIR or APP_DIR, "debug.log"),
        maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT, encoding="utf-8"
    )
except OSError:  # drive missing: fall back to the app folder
    _handler = RotatingFileHandler(
        os.path.join(APP_DIR, "debug.log"),
        maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT, encoding="utf-8"
    )
_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
log.addHandler(_handler)


def set_debug_logging(enabled):
    """Turn routine logging on/off; retain warnings and errors for troubleshooting."""
    log.setLevel(logging.INFO if enabled else logging.WARNING)

_last_logged = {}  # key -> (time, suppressed count)


def log_throttled(key, message, interval, level=logging.INFO):
    """Logs a repeating message at most once per interval, counting the skipped ones."""
    if not log.isEnabledFor(level):
        return
    now = time.time()
    last, skipped = _last_logged.get(key, (0.0, 0))
    if now - last < interval:
        _last_logged[key] = (last, skipped + 1)
        return
    if len(_last_logged) > 500:
        _last_logged.clear()
    _last_logged[key] = (now, 0)
    log.log(level, "%s%s", message, f" (+{skipped} repeats skipped)" if skipped else "")


def log_error(where):
    """Call from an except block. Same error is written at most every 10 min."""
    exc = sys.exc_info()[1]
    log_throttled(f"{where}:{exc!r}", f"{where}: {exc!r}", 600.0, logging.ERROR)


# Thread synchronization & clean shutdown
state_lock = threading.Lock()
stop_event = threading.Event()
save_lock = threading.Lock()

# Default state & persisted settings
state = {
    "pct": None,
    "raw": None,
    "charging": False,
    "connected": False,
    "last_ts": None,
    # Session tracking for battery health (discharge duration & % drop)
    "session_start_ts": None,
    "session_start_pct": None,
    "session_start_raw": None,
    "drain_secs": [],  # recent seconds per 1% of use
    "best_runtime_h": None,
    # User settings
    "full_alert": True,
    "show_health": False,
    "debug_log": True,
    "charge_alert_target": 85,  # 0 = Off, or 80 / 85 / 90
}

if os.path.exists(STATE_FILE):
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        for old in ("sec_per_pct", "charge_samples", "calib_version"):
            saved.pop(old, None)
        if saved.get("raw") is not None:  # v2 saved the 10% band as pct
            saved["pct"] = saved["raw"]
        state.update(saved)
    except Exception:
        log_error("load state")

# Apply the saved logging preference before starting the worker.
set_debug_logging(state["debug_log"])

# Live values from a previous run are stale: keep only the last reading and settings
state.update(connected=False, charging=False, last_ts=None, session_start_ts=None)

warned_20 = False
warned_10 = False
warned_charge_target = False
last_view = None


def save_state():
    """Atomically writes state.json. save_lock stops two threads sharing the temp file."""
    with save_lock:
        with state_lock:
            snapshot = dict(state)
        try:
            with open(STATE_TMP_FILE, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, indent=2)
            os.replace(STATE_TMP_FILE, STATE_FILE)
        except Exception:
            log_error("save state")


def log_health_event(event_type, pct, raw, duration_min=0.0, pct_delta=0, note=""):
    file_exists = os.path.exists(HEALTH_LOG)
    try:
        with open(HEALTH_LOG, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            if not file_exists:
                writer.writerow([
                    "timestamp", "event", "pct", "raw_step",
                    "duration_min", "pct_delta", "min_per_pct", "sec_per_pct_cal", "note"
                ])
            min_per_pct = round(duration_min / abs(pct_delta), 2) if pct_delta != 0 and duration_min > 0 else ""
            writer.writerow([
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                event_type,
                pct,
                raw,
                round(duration_min, 1),
                pct_delta,
                min_per_pct,
                "",  # former calibration column, kept so old rows still line up
                note,
            ])
    except Exception:
        log_error("health log")
        log.warning("lost CSV row: %s pct=%s raw=%s min=%.1f delta=%s",
                    event_type, pct, raw, duration_min, pct_delta)


HISTORY = os.path.join(APP_DIR, "history.csv")
# Seconds to gain each 1% while charging, measured on 24 Dec. 98-100 are guesses.
SLOW = {87: 97, 88: 103, 89: 111, 90: 111, 91: 121, 92: 132, 93: 146, 94: 164,
        95: 186, 96: 215, 97: 215, 98: 240, 99: 240, 100: 240}
warned_full = False


def charge_secs(start, end):
    return sum(SLOW.get(level, 92) for level in range(start + 1, end + 1))


def drain_secs():
    with state_lock:
        d = sorted(state["drain_secs"])
    return d[len(d) // 2] if d else 1700.0


def fmt(secs):
    h, m = divmod(int(secs // 60), 60)
    return f"{h} h {m:02d} m" if h else f"{m} m"


def estimates():
    """Text lines for the tooltip and menu."""
    with state_lock:
        pct, charging, target = state["pct"], state["charging"], state["charge_alert_target"]
    if pct is None:
        return []
    if not charging:
        return [f"About {round(pct * drain_secs() / 3600)} h left"]
    lines = []
    if target and pct < target:
        lines.append(f"{target}% in {fmt(charge_secs(pct, target))}")
    if pct < 100:
        lines.append(f"Full in about {fmt(charge_secs(pct, 100))}")
    return lines


def health_text():
    with state_lock:
        n, best = len(state["drain_secs"]), state["best_runtime_h"]
    if n < 20 or not best:
        return f"Runtime trend: collecting ({n}/20)"
    now_h = drain_secs() / 36
    return f"Runtime: {now_h:.0f} h per charge ({now_h / best:.0%} of best)"


def learn_drain(secs_per_pct):
    if not 1200 <= secs_per_pct <= 2400:  # ignore gaps with the headset off or PC asleep
        return
    with state_lock:
        state["drain_secs"] = (state["drain_secs"] + [round(secs_per_pct)])[-40:]
        n = len(state["drain_secs"])
    if n >= 20:
        hours = drain_secs() / 36
        with state_lock:
            state["best_runtime_h"] = max(state["best_runtime_h"] or 0, hours)


def add_history(ts, pct, charging):
    try:
        with open(HISTORY, "a", encoding="utf-8") as f:
            f.write(f"{ts:.0f},{pct},{int(charging)}\n")
    except OSError:
        log_error("history")


def seed_history():
    """First run: rebuild history from retained logs, oldest archive first."""
    if os.path.exists(HISTORY):
        return
    base = _handler.baseFilename
    paths = [f"{base}.{i}" for i in range(LOG_BACKUP_COUNT, 0, -1)] + [base]
    for path in paths:
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    m = re.match(r"(.{19}).*state: pct=\d+ raw=(\d+) charging=(True|False)", line)
                    if m:
                        ts = datetime.fromisoformat(m[1]).timestamp()
                        add_history(ts, int(m[2]), m[3] == "True")
        except Exception:
            log_error("seed history")


def show_chart(icon, item):
    """Draws the last 7 days to a PNG and opens it."""
    try:
        start = time.time() - 7 * 86400
        with open(HISTORY, encoding="utf-8") as f:
            rows = [tuple(map(float, r)) for r in csv.reader(f) if len(r) == 3]
        img = Image.new("RGB", (1000, 360), "white")
        draw = ImageDraw.Draw(img)

        def xy(ts, pct):
            return 50 + (ts - start) / (7 * 86400) * 930, 320 - pct * 3

        for pct in range(0, 101, 20):
            y = xy(start, pct)[1]
            draw.line([50, y, 980, y], fill=(220, 220, 220))
            draw.text((15, y - 6), f"{pct}%", fill="black")
        for day in range(8):
            ts = start + day * 86400
            draw.text((xy(ts, 0)[0] - 15, 332), datetime.fromtimestamp(ts).strftime("%d.%m"), fill="black")
        prev = None
        for ts, pct, charging in rows:
            if ts < start:
                continue
            color = (22, 163, 74) if charging else (37, 99, 235)
            x, y = xy(ts, pct)
            if prev and ts - prev[0] < 2700:  # leave gaps where there is no data
                draw.line([xy(*prev), (x, y)], fill=color, width=2)
            draw.ellipse([x - 1, y - 1, x + 1, y + 1], fill=color)
            prev = (ts, pct)
        draw.text((50, 5), "Last 7 days. Green = charging, blue = in use", fill="black")
        path = os.path.join(APP_DIR, "history.png")
        img.save(path)
        os.startfile(path)
    except Exception:
        log_error("chart")


def check_full(charge_byte=None):
    """Full = 100%, charge byte 0x01, or no new step for 15 min at 97% or more."""
    global warned_full
    with state_lock:
        pct, charging, ts = state["pct"], state["charging"], state["last_ts"]
        enabled = state["full_alert"]
    if not charging:
        warned_full = False
    elif enabled and not warned_full and pct is not None and ts:
        if pct >= 100 or charge_byte == 0x01 or (pct >= 97 and time.time() - ts >= 900):
            notify("Astro A30 fully charged", f"Battery at {pct}%. You can unplug.")
            warned_full = True


def toggle(key):
    def _inner(icon, item):
        with state_lock:
            state[key] = not state[key]
            enabled = state[key]
        if key == "debug_log":
            if not enabled:
                log.info("debug logging disabled")
            set_debug_logging(enabled)
            if enabled:
                log.info("debug logging enabled")
        save_state()
        icon.update_menu()
    return _inner


def make_icon(pct, charging):
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    if charging:
        bg = (22, 163, 74)  # Green when charging
    elif pct is not None and pct <= 20:
        bg = (220, 38, 38)  # Red when low
    else:
        bg = (37, 99, 235)  # Blue normal
    draw.rounded_rectangle([2, 2, 62, 62], radius=14, fill=bg)
    label = f"{pct}" if pct is not None else "?"
    draw.text((32, 31), label, fill="white", anchor="mm", font_size=30)
    return img


def notify(title, msg):
    log.info("notify: %s | %s", title, msg)
    try:
        Notification(app_id="Astro A30 Battery", title=title, msg=msg).show()
    except Exception:
        log_error("notify")


def close_active_session(end_pct, end_raw, reason):
    """Logs completed charge or discharge segments to battery_health.csv."""
    with state_lock:
        start_ts = state["session_start_ts"]
        start_pct = state["session_start_pct"]
    if start_ts and start_pct is not None:
        dur_min = (time.time() - start_ts) / 60.0
        delta = end_pct - start_pct
        if dur_min >= 5.0 and delta != 0:
            log_health_event(reason, end_pct, end_raw, dur_min, delta)


def check_charge_target_alert():
    """Fires the configured charge target alert once per charge."""
    global warned_charge_target
    with state_lock:
        pct = state["pct"]
        charging = state["charging"]
        target = state["charge_alert_target"]

    if charging and target and pct is not None and pct >= target and not warned_charge_target:
        notify(
            f"Astro A30 at {pct}%",
            f"Unplug charger to preserve battery lifespan (target: {target}%)."
        )
        warned_charge_target = True


def update_tray(icon):
    global last_view
    with state_lock:
        pct = state["pct"]
        charging = state["charging"]
        connected = state["connected"]
        target = state["charge_alert_target"]
        fresh = state["last_ts"] is not None

    view = (pct, charging, connected, target, fresh)
    if view == last_view:
        return
    last_view = view

    icon.icon = make_icon(pct, charging)
    if pct is None:
        icon.title = "Astro A30: Waiting for packet..."
    elif not fresh:
        icon.title = f"Astro A30: No data yet (last {pct}%)"
    elif not connected:
        icon.title = f"Astro A30: Offline (last {pct}%)"
    else:
        mode = "Charging" if charging else "On Battery"
        target_str = f" | Alert @{target}%" if target else ""
        icon.title = "\n".join([f"Astro A30: {pct}% — {mode}{target_str}"] + estimates())[:127]
    icon.update_menu()


def set_charge_target(target_val):
    def _inner(icon, item):
        global warned_charge_target
        with state_lock:
            state["charge_alert_target"] = target_val
        warned_charge_target = False
        log.info("alert target set to %s", target_val)
        save_state()
        update_tray(icon)
    return _inner


def quit_app(icon, item):
    log.info("quit")
    stop_event.set()
    icon.stop()


def hid_worker(icon):
    global warned_20, warned_10, warned_charge_target
    last_disk_save = 0.0

    while not stop_event.is_set():
        try:
            devices = [
                d for d in hid.enumerate(VID, PID)
                if d["usage_page"] == 0xFF03 and d["usage"] == 0x0001
            ]
        except Exception:
            log_error("enumerate")
            stop_event.wait(10.0)
            continue
        if not devices:
            # Handle physical USB-A dongle unplug
            with state_lock:
                was_connected = state["connected"]
                last_pct = state["pct"]
                last_raw = state["raw"]
                was_charging = state["charging"]

            if was_connected:
                log.info("dongle removed")
                if last_pct is not None:
                    reason = "charge_session" if was_charging else "discharge_session"
                    close_active_session(last_pct, last_raw, reason)
                with state_lock:
                    state["connected"] = False
                    state["charging"] = False
                    state["session_start_ts"] = None
                save_state()
                update_tray(icon)

            stop_event.wait(2.0)
            continue

        dev = None
        try:
            dev = hid.device()
            dev.open_path(devices[0]["path"])
            log_throttled("open", "dongle opened", 600.0)

            while not stop_event.is_set():
                # Blocking read with 500ms timeout (cuts CPU wakeups ~10x vs 0.05s spin)
                data = dev.read(64, timeout_ms=500)
                now = time.time()

                # Raw reports, for working out what the dongle sends. Identical ones: once a minute.
                if data and log.isEnabledFor(logging.INFO):
                    frame = bytes(data).rstrip(b"\0").hex(" ")
                    log_throttled(f"frame:{frame}", f"frame {frame}", 60.0)

                # Passive-only frame validation: Usage Page 0xFF03, Usage 0x0001
                if data and len(data) >= 21 and data[0] == 0xF2 and data[9] == 0xF2:
                    cmd = data[16]

                    # Battery & charging update (cmd 0x02 0x00)
                    # data[18] = battery % in 1% steps, data[19] = the same rounded down to 10%, data[20] = charge state (0x02 charging, 0x00 discharging)
                    if cmd == 0x02 and data[17] == 0x00:
                        new_raw = data[18]
                        new_pct = min(100, new_raw)
                        charge_byte = data[20]

                        # Treat 0x02 (charging) and 0x01 (full/trickle) as charging; 0x00 as discharging
                        if charge_byte in (0x00, 0x01, 0x02):
                            new_charging = (charge_byte in (0x01, 0x02))
                        else:
                            with state_lock:
                                new_charging = state["charging"]

                        with state_lock:
                            prev_pct = state["pct"]
                            prev_raw = state["raw"]
                            prev_charging = state["charging"]
                            prev_connected = state["connected"]
                            prev_ts = state["last_ts"]

                            state_changed = (
                                new_pct != prev_pct
                                or new_raw != prev_raw
                                or new_charging != prev_charging
                                or not prev_connected
                            )

                            state_transition = (prev_pct is not None and new_charging != prev_charging)
                            session_uninitialized = (state["session_start_ts"] is None)

                        # Detect charging state transitions for battery health logging
                        if state_transition:
                            reason = "discharge_session" if new_charging else "charge_session"
                            close_active_session(new_pct, new_raw, reason)
                            with state_lock:
                                state["session_start_ts"] = now
                                state["session_start_pct"] = new_pct
                                state["session_start_raw"] = new_raw
                            warned_charge_target = False
                        elif session_uninitialized:
                            with state_lock:
                                state["session_start_ts"] = now
                                state["session_start_pct"] = new_pct
                                state["session_start_raw"] = new_raw

                        with state_lock:
                            state["raw"] = new_raw
                            state["pct"] = new_pct
                            state["charging"] = new_charging
                            state["connected"] = True
                            state["last_ts"] = now

                        # Throttle disk writes: save immediately on state change, or at most every 5 min on heartbeats
                        if state_changed:
                            log.info("state: pct=%s raw=%s charging=%s (was pct=%s charging=%s, "
                                     "%s since last packet)", new_pct, new_raw, new_charging,
                                     prev_pct, prev_charging,
                                     f"{(now - prev_ts) / 60:.1f} min" if prev_ts else "n/a")
                        if (not new_charging and not prev_charging and prev_ts and prev_pct is not None
                                and prev_pct - new_pct == 1):
                            learn_drain(now - prev_ts)
                        if state_changed:
                            add_history(now, new_pct, new_charging)
                        check_full(charge_byte)
                        if state_changed or (now - last_disk_save >= 300.0):
                            save_state()
                            last_disk_save = now

                        # Low battery alerts while discharging
                        if not new_charging:
                            if new_pct <= 10 and not warned_10:
                                notify("Astro A30 Critical Battery", f"Battery at {new_pct}% — plug in soon.")
                                warned_10 = warned_20 = True
                            elif new_pct <= 20 and not warned_20:
                                notify("Astro A30 Low Battery", f"Battery at {new_pct}%.")
                                warned_20 = True
                        else:
                            warned_20 = False
                            warned_10 = False

                        # Immediately check charge target alert on real hardware tick
                        check_charge_target_alert()

                        update_tray(icon)

                    # Headset power off / link lost (cmd 0x07 0x00 0x1f 0x01)
                    elif cmd == 0x07 and data[17] == 0x00 and data[18] == 0x1F:
                        with state_lock:
                            last_pct = state["pct"]
                            last_raw = state["raw"]
                            was_charging = state["charging"]
                        log_throttled("off", f"headset off/link lost (charging={was_charging})", 60.0)
                        if last_pct is not None:
                            reason = "charge_session" if was_charging else "discharge_session"
                            close_active_session(last_pct, last_raw, reason)
                        with state_lock:
                            state["session_start_ts"] = None
                            state["connected"] = False
                            state["charging"] = False
                        save_state()
                        last_disk_save = now
                        update_tray(icon)

                check_full()

        except Exception:
            log_error("hid worker")
            if not stop_event.is_set():
                stop_event.wait(2.0)
        finally:
            if dev is not None:
                try:
                    dev.close()
                except Exception:
                    pass


seed_history()


def info(index):
    def text(item):
        lines = estimates()
        return lines[index] if index < len(lines) else ""
    return pystray.MenuItem(text, None, enabled=False,
                            visible=lambda item: index < len(estimates()))


menu = pystray.Menu(
    info(0),
    info(1),
    pystray.MenuItem(lambda item: health_text(), None, enabled=False,
                     visible=lambda item: state["show_health"]),
    pystray.MenuItem("Battery History (7 days)", show_chart),
    pystray.MenuItem("Full Charge Alert", toggle("full_alert"), checked=lambda item: state["full_alert"]),
    pystray.MenuItem("Show Runtime Trend", toggle("show_health"), checked=lambda item: state["show_health"]),
    pystray.MenuItem("Debug Log", toggle("debug_log"), checked=lambda item: state["debug_log"]),
    pystray.MenuItem(
        "Charge Target Alert",
        pystray.Menu(
            pystray.MenuItem("Off", set_charge_target(0), checked=lambda item: state["charge_alert_target"] == 0, radio=True),
            pystray.MenuItem("80%", set_charge_target(80), checked=lambda item: state["charge_alert_target"] == 80, radio=True),
            pystray.MenuItem("85%", set_charge_target(85), checked=lambda item: state["charge_alert_target"] == 85, radio=True),
            pystray.MenuItem("90%", set_charge_target(90), checked=lambda item: state["charge_alert_target"] == 90, radio=True),
        ),
    ),
    pystray.MenuItem("Open Health Log Folder", lambda ic, item: os.startfile(APP_DIR)),
    pystray.MenuItem("Quit", quit_app),
)

icon = pystray.Icon("astro_a30", make_icon(state["pct"], state["charging"]), "Astro A30", menu=menu)
update_tray(icon)

log.info("start v4.1: last pct=%s", state["pct"])
worker = threading.Thread(target=hid_worker, args=(icon,), daemon=True)
worker.start()
icon.run()
stop_event.set()
worker.join(timeout=3.0)
save_state()