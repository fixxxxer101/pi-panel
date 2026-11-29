#!/usr/bin/env python3
"""Pi Panel - a touch dashboard for the MHS-3.5" TFT on Raspberry Pi.

Shows CPU load, SoC temperature, GPU (best source the Pi offers) and RAM,
with big touch buttons for reboot and shutdown (via a confirm screen).
Designed for the 480x320 landscape panel (output SPI-1): it finds the
panel's live position with wlr-randr and pins itself there, follows the
panel if the layout changes (hotplug), and is started from the labwc
autostart by install.sh. Runs under XWayland so it can place its own
window in the global layout coordinates. Pi Panel Config's Panel
screen selection decides where it lives: the touchscreen, the HDMI
screen (a centred window of the panel's proportions), or both —
touchscreen when the compositor lists it, HDMI when it doesn't.
A selection, not a detection: a removed SPI panel still reports
itself connected everywhere, so only the user can overrule the
ghost. The tray icon carries the same selection, plus Quit.

Stat sources (all standard Raspberry Pi OS, no extra packages):
  CPU load   /proc/stat deltas
  CPU clock  /sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq
  SoC temp   /sys/class/thermal/thermal_zone0/temp (fallback: vcgencmd)
  RAM        /proc/meminfo (MemTotal / MemAvailable)
  GPU        first available of:
               1. /sys/class/devfreq/*v3d*/load   (real load %)
               2. vcgencmd measure_clock v3d      (clock, bar vs session max)
             The tile label says which one it is - never a made-up %.

Power actions use `systemctl reboot` / `systemctl poweroff` (logind
allows the active local session). Failures are shown on the confirm
screen and logged to ~/.local/state/pi-panel.log.

Usage: pi-panel.py [--selftest]
"""

import glob
import os
import re
import shutil
import subprocess
import sys
import time

STATE_DIR = os.path.expanduser("~/.local/state")
LOG_FILE = os.path.join(STATE_DIR, "pi-panel.log")
LOCK_FILE = os.path.join(STATE_DIR, "pi-panel.lock")

# Dashboard preferences (temp unit, clock format, refresh interval)
# live in the config file Pi Panel Config edits. The import is
# optional: a panel installed without the common module simply runs
# on the built-in defaults below.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import pipanel_common as _pc
except ImportError:
    _pc = None


def load_prefs():
    prefs = {"temp_unit": "C", "clock_24h": False, "refresh_seconds": 1,
             "widgets": ["cpu_load", "chip_temp", "gpu", "ram"],
             "grid_columns": 0, "fan_mode": "auto",
             "fallback_hdmi": True, "screen": "both",
             "movable": False, "always_on_top": False}
    if _pc is not None:
        try:
            prefs.update(_pc.load_config().get("panel", {}))
        except Exception:
            pass
    return prefs

PANEL_W, PANEL_H = 480, 320
REFRESH_MS = 1000          # stats refresh
REPOS_MS = 5000            # panel-position re-check
CONFIRM_TIMEOUT_MS = 15000

# ---------------------------------------------------------------- probes

def read_cpu_times():
    with open("/proc/stat") as f:
        parts = f.readline().split()
    vals = [int(x) for x in parts[1:]]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return sum(vals), idle


def cpu_percent(prev):
    total, idle = read_cpu_times()
    if prev is None:
        return None, (total, idle)
    dt = total - prev[0]
    di = idle - prev[1]
    if dt <= 0:
        return None, (total, idle)
    return 100.0 * (1.0 - di / dt), (total, idle)


def read_temp_c():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return int(f.read().strip()) / 1000.0
    except (OSError, ValueError):
        pass
    if shutil.which("vcgencmd"):
        try:
            out = subprocess.run(["vcgencmd", "measure_temp"],
                                 capture_output=True, text=True, timeout=2)
            m = re.search(r"temp=([\d.]+)", out.stdout)
            if m:
                return float(m.group(1))
        except (OSError, subprocess.SubprocessError):
            pass
    return None


def read_ram():
    total = avail = None
    with open("/proc/meminfo") as f:
        for line in f:
            if line.startswith("MemTotal:"):
                total = int(line.split()[1])
            elif line.startswith("MemAvailable:"):
                avail = int(line.split()[1])
            if total and avail:
                break
    if not total or avail is None:
        return None
    used = total - avail
    return used / total * 100.0, used / 1048576.0, total / 1048576.0


def read_cpu_clock_ghz():
    try:
        with open("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq") as f:
            return int(f.read().strip()) / 1e6
    except (OSError, ValueError):
        return None


class GpuSource:
    """Detects the best GPU metric the machine offers, once."""

    def __init__(self):
        self.kind = None          # 'load' | 'clock' | None
        self.load_path = None
        self.session_max_hz = 0
        for d in sorted(glob.glob("/sys/class/devfreq/*")):
            if "v3d" not in os.path.basename(d).lower():
                continue
            p = os.path.join(d, "load")
            if os.path.exists(p):
                self.kind, self.load_path = "load", p
                break
        if self.kind is None and shutil.which("vcgencmd"):
            self.kind = "clock"

    @property
    def label(self):
        return {"load": "GPU LOAD", "clock": "GPU CLOCK"}.get(self.kind, "GPU")

    def read(self):
        """Return (value_text, fraction_or_None)."""
        if self.kind == "load":
            try:
                with open(self.load_path) as f:
                    m = re.match(r"\s*(\d+)", f.read())
                if m:
                    v = min(100, int(m.group(1)))
                    return "%d%%" % v, v / 100.0
            except OSError:
                pass
            return "--", None
        if self.kind == "clock":
            try:
                out = subprocess.run(["vcgencmd", "measure_clock", "v3d"],
                                     capture_output=True, text=True, timeout=2)
                m = re.search(r"=(\d+)", out.stdout)
                if m:
                    hz = int(m.group(1))
                    self.session_max_hz = max(self.session_max_hz, hz)
                    frac = hz / self.session_max_hz if self.session_max_hz else None
                    return "%d MHz" % round(hz / 1e6), frac
            except (OSError, subprocess.SubprocessError):
                pass
            return "--", None
        return "n/a", None


def read_swap():
    total = free = None
    with open("/proc/meminfo") as f:
        for line in f:
            if line.startswith("SwapTotal:"):
                total = int(line.split()[1])
            elif line.startswith("SwapFree:"):
                free = int(line.split()[1])
    if not total:
        return None
    used = total - (free or 0)
    return used / total, used / 1024.0, total / 1024.0   # frac, MB, MB


def read_net_totals():
    """(rx_bytes, tx_bytes) summed over non-loopback interfaces."""
    rx = tx = 0
    with open("/proc/net/dev") as f:
        for line in f:
            if ":" not in line:
                continue
            name, rest = line.split(":", 1)
            if name.strip() == "lo":
                continue
            fields = rest.split()
            rx += int(fields[0])
            tx += int(fields[8])
    return rx, tx


def primary_ip():
    import socket
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))          # no traffic is sent
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return ""


def human_rate(bps):
    for unit in ("B", "KB", "MB", "GB"):
        if bps < 1024 or unit == "GB":
            return "%.0f %s/s" % (bps, unit) if unit == "B" \
                else "%.1f %s/s" % (bps, unit)
        bps /= 1024.0
    return ""


def read_wifi():
    """(iface, quality_frac) from /proc/net/wireless, or None."""
    try:
        with open("/proc/net/wireless") as f:
            for line in f:
                if ":" not in line:
                    continue
                name, rest = line.split(":", 1)
                fields = rest.split()
                link = float(fields[2].rstrip("."))
                return name.strip(), min(1.0, link / 70.0)
    except (OSError, ValueError, IndexError):
        pass
    return None


def read_fan_rpm():
    for p in sorted(glob.glob("/sys/class/hwmon/*/fan1_input")):
        try:
            with open(p) as f:
                return int(f.read().strip())
        except (OSError, ValueError):
            continue
    return None


class SupplyVolts:
    """5V rail from the Pi 5 PMIC (EXT5V_V); falls back to the core
    voltage on older boards, labelled honestly either way."""

    def __init__(self):
        self.kind = None                    # 'supply' | 'core' | None
        if shutil.which("vcgencmd"):
            v = self._read()
            if v is not None:
                self.kind = v[0]

    def _read(self):
        try:
            out = subprocess.run(["vcgencmd", "pmic_read_adc"],
                                 capture_output=True, text=True,
                                 timeout=2)
            m = re.search(r"EXT5V_V[^\n]*volt=([\d.]+)V", out.stdout)
            if m:
                return "supply", float(m.group(1))
            out = subprocess.run(["vcgencmd", "measure_volts"],
                                 capture_output=True, text=True,
                                 timeout=2)
            m = re.search(r"volt=([\d.]+)V", out.stdout)
            if m:
                return "core", float(m.group(1))
        except (OSError, subprocess.SubprocessError):
            pass
        return None

    @property
    def label(self):
        return {"supply": "SUPPLY VOLTS", "core": "CORE VOLTS"}.get(
            self.kind, "VOLTAGE")

    def read(self):
        if self.kind is None:
            return None
        v = self._read()
        return v[1] if v else None


def uptime_text():
    try:
        with open("/proc/uptime") as f:
            secs = int(float(f.read().split()[0]))
    except (OSError, ValueError):
        return None
    d, rem = divmod(secs, 86400)
    h, m = divmod(rem, 3600)
    m //= 60
    if d:
        return "%dd %dh" % (d, h)
    if h:
        return "%dh %02dm" % (h, m)
    return "%dm" % m


def panel_geometry():
    """Live (x, y, w, h) of the SPI panel from wlr-randr, or None.

    Logical size accounts for the compositor transform (the panel's only
    mode is 320x480 portrait; transform 90 makes it 480x320 logical).
    """
    if not shutil.which("wlr-randr"):
        return None
    try:
        out = subprocess.run(["wlr-randr"], capture_output=True,
                             text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    block = None
    for chunk in re.split(r"\n(?=\S)", out):
        if chunk.startswith("SPI-"):
            block = chunk
            break
    if block is None:
        return None
    # a disabled output lists no Position and no modes -> parse fails -> None
    pos = re.search(r"Position:\s*(\d+),(\d+)", block)
    mode = re.search(r"(\d+)x(\d+) px[^\n]*\(current\)", block)
    if not pos or not mode:
        # fall back to the first listed mode if none is flagged current
        mode = re.search(r"(\d+)x(\d+) px", block)
        if not pos or not mode:
            return None
    w, h = int(mode.group(1)), int(mode.group(2))
    tr = re.search(r"Transform:\s*(\d+)", block)
    if tr and int(tr.group(1)) in (90, 270):
        w, h = h, w
    return int(pos.group(1)), int(pos.group(2)), w, h


def log(msg):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(LOG_FILE, "a") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except OSError:
        pass

# ---------------------------------------------------------------- selftest

def selftest():
    prev = None
    pct, prev = cpu_percent(prev)
    time.sleep(0.3)
    pct, prev = cpu_percent(prev)
    print("cpu_percent:", None if pct is None else round(pct, 1))
    print("cpu_clock_ghz:", read_cpu_clock_ghz())
    print("temp_c:", read_temp_c())
    print("ram:", read_ram())
    gpu = GpuSource()
    print("gpu kind:", gpu.kind, "| label:", gpu.label, "| read:", gpu.read())
    print("panel_geometry:", panel_geometry())
    # every widget probe must run headless and return a 4-tuple
    probe_app = App.__new__(App)
    probe_app.cpu_prev = None
    probe_app.prefs = load_prefs()
    probe_app.gpu = gpu
    probe_app.supply = SupplyVolts()
    probe_app.net_prev = None
    for wid in sorted(WIDGET_PROBES):
        r = WIDGET_PROBES[wid](probe_app)
        assert isinstance(r, tuple) and len(r) == 4, (wid, r)
        print("probe %-10s -> %s | %s" % (wid, r[0], r[1]))
    if _pc is not None:
        missing = set(_pc.WIDGET_IDS) - set(WIDGET_PROBES)
        extra = set(WIDGET_PROBES) - set(_pc.WIDGET_IDS)
        assert not missing and not extra, (missing, extra)
        print("widget catalog in sync with pipanel_common")
    return 0

# ---------------------------------------------------------------- app

BG = "#101418"
TILE = "#1a2129"
TEXT = "#e8eef4"
MUTED = "#8fa3b5"
GREEN = "#57d977"
AMBER = "#f5b942"
RED = "#f0564a"
ACCENT = "#4da3ff"
FONT = "DejaVu Sans"


def bar_color(kind, frac):
    if frac is None:
        return ACCENT
    if kind == "temp":
        return GREEN if frac < 65 else (AMBER if frac < 80 else RED)
    return GREEN if frac < 0.70 else (AMBER if frac < 0.90 else RED)


class Tile:
    def __init__(self, parent, label, row, col, value_size=26,
                 label_size=10):
        import tkinter as tk
        self.frame = frame = tk.Frame(parent, bg=TILE, padx=8, pady=5)
        frame.grid(row=row, column=col, sticky="nsew", padx=3, pady=3)
        self.label = tk.Label(frame, text=label, bg=TILE, fg=MUTED,
                              font=(FONT, label_size, "bold"),
                              anchor="w")
        self.label.pack(fill="x")
        self.value = tk.Label(frame, text="--", bg=TILE, fg=TEXT,
                              font=(FONT, value_size, "bold"),
                              anchor="w")
        self.value.pack(fill="x")
        self.sub = tk.Label(frame, text="", bg=TILE, fg=MUTED,
                            font=(FONT, max(7, label_size - 1)),
                            anchor="w")
        self.sub.pack(fill="x")
        self.track = tk.Frame(frame, bg="#0b0e11", height=7)
        self.track.pack(fill="x", side="bottom", pady=(6, 0))
        self.track.pack_propagate(False)
        self.fill = tk.Frame(self.track, bg=ACCENT)
        self.fill.place(x=0, y=0, relwidth=0, relheight=1)

    def set(self, value_text, sub_text, frac, color):
        self.value.config(text=value_text)
        self.sub.config(text=sub_text)
        if frac is None:
            self.fill.place_configure(relwidth=0)
        else:
            self.fill.place_configure(relwidth=max(0.0, min(1.0, frac)))
            self.fill.config(bg=color)


def press_button(parent, command, **kw):
    """A button that fires on PRESS, not on release.

    This panel's resistive touch drifts during a press-and-hold, so a
    release can land off the button and a normal click reads as
    cancelled (verified live: mouse clicks worked, touch did nothing).
    Every Pi Panel button therefore triggers on ButtonPress-1 and has
    no release command at all - exactly one trigger path.
    """
    import tkinter as tk
    b = tk.Button(parent, **kw)
    b.bind("<ButtonPress-1>", lambda e: command())
    return b


class App:
    def __init__(self, root):
        import tkinter as tk
        self.tk = tk
        self.root = root
        self.cpu_prev = None
        self.prefs = load_prefs()
        self.gpu = GpuSource()
        self.supply = SupplyVolts()
        self.net_prev = None               # (rx, tx, monotonic)
        self.fan_mode = self.prefs.get("fan_mode", "auto")
        if _pc is not None and self.fan_mode not in _pc.FAN_MODES:
            self.fan_mode = "auto"
        self._fan_applied = None           # last step the helper set
        self._fan_eff = None               # effective step this tick
        self._fan_err_logged = False
        self._fan_no_helper = False
        self.tiles = {}                    # widget id -> Tile
        self._grid_sig = None
        self.geo = None
        self._win_applied = None           # (movable, topmost) live
        self.confirm_action = None
        self._confirm_after = None

        root.title("Pi Panel")
        root.configure(bg=BG)
        root.overrideredirect(True)
        # size BEFORE any widgets exist: Tk otherwise maps the window at
        # the content's natural size and the panel size never wins
        geo0 = panel_geometry() or (0, 0, PANEL_W, PANEL_H)
        self.geo = geo0
        root.geometry("%dx%d+%d+%d" % (geo0[2], geo0[3], geo0[0], geo0[1]))
        root.minsize(geo0[2], geo0[3])
        root.maxsize(geo0[2], geo0[3])

        main = tk.Frame(root, bg=BG)
        main.place(x=0, y=0, relwidth=1, relheight=1)
        self.main = main

        # header: title left, date/time + close right. The bar height is
        # locked at 32px (pack_propagate off): the bigger close glyph
        # fits inside it without growing the bar.
        header = tk.Frame(main, bg=BG, height=32)
        header.pack(fill="x", padx=10, pady=(6, 0))
        header.pack_propagate(False)
        tk.Label(header, text="Pi 5 Panel By: Trinity Nexus", bg=BG,
                 fg=MUTED, font=(FONT, 11, "bold")).pack(side="left")
        # the destroy is deferred 50ms so the press event finishes
        # dispatching before the window goes away
        press_button(header, lambda: root.after(50, root.destroy),
                     text="✕", bg=BG, fg=MUTED, activebackground=BG,
                     activeforeground=TEXT, bd=0, highlightthickness=0,
                     font=(FONT, 19, "bold"), padx=3, pady=0,
                     width=2).pack(side="right")
        self.clock = tk.Label(header, text="", bg=BG, fg=MUTED,
                              font=(FONT, 10, "bold"), anchor="e")
        self.clock.pack(side="right", padx=(0, 4))
        # CONFIG opens Pi Panel Config (display orientation, panel
        # prefs, system health, update) as a normal desktop window
        press_button(header, self.open_config,
                     text="CONFIG", bg=BG, fg=MUTED, activebackground=BG,
                     activeforeground=TEXT, bd=0, highlightthickness=0,
                     font=(FONT, 10, "bold"), padx=3, pady=0).pack(
                         side="right", padx=(0, 2))

        # power buttons FIRST (packed to the bottom): pack gives space in
        # call order, so the buttons can never be starved by the grid
        row = tk.Frame(main, bg=BG)
        row.pack(side="bottom", fill="x", padx=10, pady=(2, 10))
        press_button(row, lambda: self.ask("reboot"),
                     text="REBOOT", bg="#2a3542", fg=TEXT,
                     activebackground="#3a4a5c", activeforeground=TEXT,
                     bd=0, highlightthickness=0, font=(FONT, 15, "bold"),
                     height=1).pack(side="left", fill="x", expand=True,
                                    padx=(0, 5))
        press_button(row, lambda: self.ask("poweroff"),
                     text="SHUTDOWN", bg="#5a2622", fg=TEXT,
                     activebackground="#74322c", activeforeground=TEXT,
                     bd=0, highlightthickness=0, font=(FONT, 15, "bold"),
                     height=1).pack(side="left", fill="x", expand=True,
                                    padx=(5, 0))

        # widget grid fills whatever height is left between the
        # header and the power buttons (both always present). The
        # user picks the widgets and their order in Pi Panel Config:
        # up to 10, laid out at most 5 wide x 2 tall.
        self.grid_frame = tk.Frame(main, bg=BG)
        self.grid_frame.pack(fill="both", expand=True, padx=6, pady=4)
        self.build_grid()
        self._apply_fan(force=True)   # assert the saved fan mode
        self._tray_actions = None
        self._start_tray()
        self._apply_window_prefs()

        # confirm screen (covers everything)
        conf = tk.Frame(root, bg=BG)
        self.confirm = conf
        self.confirm_text = tk.Label(conf, text="", bg=BG, fg=TEXT,
                                     font=(FONT, 21, "bold"))
        self.confirm_text.pack(pady=(64, 8))
        self.confirm_msg = tk.Label(conf, text="", bg=BG, fg=AMBER,
                                    font=(FONT, 12))
        self.confirm_msg.pack(pady=(0, 14))
        btns = tk.Frame(conf, bg=BG)
        btns.pack()
        self.confirm_yes = press_button(btns, self.do_power,
                                        text="YES", bg=RED, fg="white",
                                        activebackground="#c23e35",
                                        activeforeground="white", bd=0,
                                        highlightthickness=0,
                                        font=(FONT, 18, "bold"), width=9,
                                        height=2)
        self.confirm_yes.pack(side="left", padx=8)
        press_button(btns, self.hide_confirm,
                     text="CANCEL", bg="#2a3542", fg=TEXT,
                     activebackground="#3a4a5c", activeforeground=TEXT,
                     bd=0, highlightthickness=0,
                     font=(FONT, 18, "bold"), width=9,
                     height=2).pack(side="left", padx=8)

        self.reposition(force=True)
        self.tick()
        self.root.after(REPOS_MS, self.reposition_loop)

    # placement ------------------------------------------------------
    def reposition(self, force=False):
        if self.prefs.get("movable") and not force:
            return    # a movable window is placed by its user
        geo = None
        if _pc is not None:
            # the user's screen selection decides: touchscreen,
            # HDMI, or both (touchscreen when listed, else HDMI)
            # — re-checked every few seconds against live prefs
            target = _pc.display_target(
                screen=self.prefs.get("screen"),
                fallback_hdmi=bool(self.prefs.get("fallback_hdmi",
                                                  True)))
            if target is not None:
                geo = target[1]
        else:
            geo = panel_geometry()
        if geo is None:
            return
        if force or geo != self.geo:
            self.root.geometry("%dx%d+%d+%d" % (geo[2], geo[3], geo[0], geo[1]))
            self.root.minsize(geo[2], geo[3])
            self.root.maxsize(geo[2], geo[3])
            self.geo = geo

    def reposition_loop(self):
        try:
            self.prefs = load_prefs()   # CONFIG edits land within 5 s
            self._apply_window_prefs()
            self.reposition()
            sig = (tuple(self.prefs.get("widgets", [])),
                   self.prefs.get("grid_columns", 0))
            if sig != self._grid_sig:
                self.build_grid()
        except Exception as e:                       # never die on layout
            log("reposition error: %r" % e)
        self.root.after(REPOS_MS, self.reposition_loop)

    def open_config(self):
        cfg = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "pi-panel-config.py")
        try:
            subprocess.Popen(["python3", cfg],
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL,
                             start_new_session=True)
        except OSError as e:
            log("open config failed: %r" % e)

    # stats ----------------------------------------------------------
    # tray -----------------------------------------------------------
    def _start_tray(self):
        """The tray icon: the always-visible handle for a window
        that may be parked on a screen nobody can see. Its menu
        carries the Panel screen selection and Quit. Best
        effort — no tray host or no python3-gi just means no
        icon; the dashboard runs the same either way."""
        if _pc is None:
            return
        try:
            import queue
            import pipanel_tray
            self._tray_actions = queue.Queue()

            def _set_pref(key, value):
                try:
                    cfg = _pc.load_config()
                    cfg["panel"][key] = value
                    if key == "screen":
                        cfg["panel"]["fallback_hdmi"] = \
                            value != "touchscreen"
                    _pc.save_config(cfg)
                except Exception as e:
                    log("tray pref error: %r" % e)

            def _get_pref(key):
                if key == "screen":
                    s = self.prefs.get("screen")
                    return s if s in _pc.SCREEN_CHOICES else "both"
                return bool(self.prefs.get(key, False))

            pipanel_tray.start(_set_pref, self._tray_actions.put,
                               _get_pref, log)
        except Exception as e:
            log("tray unavailable: %r" % e)

    def _restart_self(self):
        """Re-exec the panel in place (the tray's Restart). The
        single-instance lock fd is close-on-exec, so the new
        image re-acquires it cleanly; the tray re-registers
        under the same pid."""
        log("restarting (tray request)")
        try:
            os.execv(sys.executable,
                     [sys.executable, os.path.abspath(__file__)])
        except OSError as e:
            log("restart failed: %r" % e)

    def _apply_window_prefs(self):
        """Movable / always-on-top, from prefs, applied on change.

        The window is borderless and pinned by default — right
        on the touchscreen it fills. On a desktop screen both
        properties bite, so: Movable hands the window back to
        the window manager (it gets decorations and can be
        dragged; the position enforcement stops) and Always on
        top sets the manager's above hint. The 5 s prefs reload
        calls this, so Config GUI and tray edits land live."""
        mov = bool(self.prefs.get("movable", False))
        top = bool(self.prefs.get("always_on_top", False))
        if (mov, top) == self._win_applied:
            return
        self._win_applied = (mov, top)
        try:
            if bool(self.root.overrideredirect()) == mov:
                # overrideredirect is movable's inverse, and
                # changing it needs a withdraw/remap to take
                if self.root.winfo_ismapped():
                    self.root.withdraw()
                    self.root.overrideredirect(not mov)
                    self.root.deiconify()
                else:
                    self.root.overrideredirect(not mov)
            if mov:
                self.root.minsize(200, 150)
                self.root.maxsize(3840, 2160)
            else:
                self.geo = None   # next reposition re-pins fully
        except Exception as e:
            log("window prefs error: %r" % e)
        try:
            self.root.attributes("-topmost", top)
        except Exception as e:
            log("topmost error: %r" % e)

    def tick(self):
        q = getattr(self, "_tray_actions", None)
        if q is not None:
            while not q.empty():
                act = q.get()
                if act == "quit":
                    self.root.destroy()
                    return
                if act == "restart":
                    self._restart_self()
                    return
                if act == "config":
                    self.open_config()
        try:
            self.update_stats()
        except Exception as e:                       # never die on a sensor
            log("stats error: %r" % e)
        try:
            ms = max(1, int(self.prefs.get("refresh_seconds", 1))) * 1000
        except (TypeError, ValueError):
            ms = REFRESH_MS
        self.root.after(ms, self.tick)

    # widget grid ------------------------------------------------------
    def build_grid(self):
        """(Re)build the tile grid from the saved widget selection.

        At most 5 columns x 2 rows. Font sizes shrink as the grid
        widens so a full 5x2 still fits the 480x320 panel.
        """
        import math
        widgets = [w for w in self.prefs.get("widgets", [])
                   if w in WIDGET_PROBES]
        if not widgets:
            widgets = ["cpu_load", "chip_temp", "gpu", "ram"]
        n = len(widgets)
        want = self.prefs.get("grid_columns", 0) or 0
        if want:
            cols = min(int(want), n, 5)
        else:
            rows = 1 if n <= 3 else 2
            cols = math.ceil(n / rows)
        rows = math.ceil(n / cols)
        for child in self.grid_frame.winfo_children():
            child.destroy()
        for c in range(5):
            self.grid_frame.columnconfigure(c, weight=1 if c < cols
                                            else 0)
        for r in range(2):
            self.grid_frame.rowconfigure(r, weight=1 if r < rows
                                         else 0)
        vsize = {1: 30, 2: 26, 3: 20, 4: 16, 5: 13}[cols]
        lsize = {1: 11, 2: 10, 3: 9, 4: 8, 5: 8}[cols]
        self.tiles = {}
        for i, wid in enumerate(widgets):
            label = WIDGET_LABELS.get(wid, wid.upper())
            if wid == "gpu":
                label = self.gpu.label
            elif wid == "voltage":
                label = self.supply.label
            tile = Tile(self.grid_frame, label, i // cols, i % cols,
                        value_size=vsize, label_size=lsize)
            self.tiles[wid] = tile
            if wid == "fan":
                # the fan tile is the fan controller: a press
                # (press, not release — see press_button) cycles
                # AUTO -> LOW -> STEP 2 -> STEP 3 -> MAX
                for w in (tile.frame, tile.label, tile.value,
                          tile.sub, tile.track):
                    w.bind("<ButtonPress-1>",
                           lambda e: self.cycle_fan_mode())
        self._grid_sig = (tuple(self.prefs.get("widgets", [])),
                          self.prefs.get("grid_columns", 0))

    # widget probes: each returns (value, sub, frac, color) ----------
    def probe_cpu_load(self):
        pct, self.cpu_prev = cpu_percent(self.cpu_prev)
        if pct is None:
            return "--", "", None, ACCENT
        ghz = read_cpu_clock_ghz()
        return ("%d%%" % round(pct), "%.1f GHz" % ghz if ghz else "",
                pct / 100.0, bar_color("pct", pct / 100.0))

    def probe_chip_temp(self):
        temp = read_temp_c()
        if temp is None:
            return "--", "SoC", None, ACCENT
        if self.prefs.get("temp_unit") == "F":
            return ("%.0f°F" % (temp * 9 / 5 + 32), "SoC",
                    temp / 100.0, bar_color("temp", temp))
        return ("%.0f°C" % temp, "SoC", temp / 100.0,
                bar_color("temp", temp))

    def probe_gpu(self):
        text, frac = self.gpu.read()
        return text, "", frac, bar_color("pct", frac)

    def probe_ram(self):
        ram = read_ram()
        if ram is None:
            return "--", "", None, ACCENT
        pct_r, used_gb, total_gb = ram
        return ("%d%%" % round(pct_r),
                "%.1f / %.1f GB" % (used_gb, total_gb),
                pct_r / 100.0, bar_color("pct", pct_r / 100.0))

    def probe_power(self):
        if _pc is None:
            return "n/a", "no vcgencmd data", None, ACCENT
        val, _lines = _pc.throttled_status()
        if val is None:
            return "n/a", "", None, ACCENT
        if val & 0x1:
            return "UNDERVOLT", "happening right now", 1.0, RED
        if val & 0x4:
            return "THROTTLED", "happening right now", 1.0, RED
        if val & 0x8:
            return "TEMP LIMIT", "happening right now", 1.0, AMBER
        if val == 0:
            return "OK", "clean since boot", 0.0, GREEN
        seen = []
        if val & 0x10000:
            seen.append("undervolt")
        if val & 0x40000:
            seen.append("throttled")
        if val & 0x80000:
            seen.append("temp limit")
        if val & 0x20000 and not seen:
            seen.append("freq capped")
        return "OK NOW", "earlier: " + ", ".join(seen), 0.5, AMBER

    def probe_voltage(self):
        v = self.supply.read()
        if v is None:
            return "n/a", "", None, ACCENT
        if self.supply.kind == "supply":
            color = RED if v < 4.63 else (AMBER if v < 4.85 else GREEN)
            return "%.2f V" % v, "5V rail", min(1.0, v / 5.25), color
        return "%.2f V" % v, "core", None, ACCENT

    # fan control --------------------------------------------------
    def cycle_fan_mode(self):
        """One tap on the fan tile: advance the mode and apply
        it. If the helper refuses (not installed, no fan), the
        mode reverts — the tile never claims a mode that did
        not actually take."""
        if _pc is None:
            return
        prev = self.fan_mode
        self.fan_mode = _pc.next_fan_mode(self.fan_mode)
        if not self._apply_fan(force=True):
            self.fan_mode = prev
            return
        try:
            cfg = _pc.load_config()
            cfg["panel"]["fan_mode"] = self.fan_mode
            _pc.save_config(cfg)
            self.prefs["fan_mode"] = self.fan_mode
        except Exception as e:
            log("fan mode save error: %r" % e)

    def _apply_fan(self, force=False):
        """Write the effective fan step whenever it changes.

        Effective = the automatic step for the chip temperature,
        raised to the user's step when they picked a higher one.
        A manual pick is a floor, never a lock: when the chip
        out-heats the pick, the automatic step engages on its
        own (Clint, 2026-11-29), and the tile shows it.
        Returns True when the fan is at the effective step."""
        if _pc is None or self._fan_no_helper:
            return False
        if not os.path.exists(_pc.FAN_SET_HELPER):
            self._fan_no_helper = True
            log("fan helper not installed (%s) — fan tile is "
                "read-only" % _pc.FAN_SET_HELPER)
            return False
        eff = _pc.effective_fan_step(self.fan_mode, read_temp_c())
        self._fan_eff = eff
        if not force and eff == self._fan_applied:
            return True
        try:
            r = subprocess.run(
                ["sudo", "-n", _pc.FAN_SET_HELPER, str(eff)],
                capture_output=True, text=True, timeout=5)
            if r.returncode != 0:
                raise OSError(r.stderr.strip()
                              or "rc=%d" % r.returncode)
        except (OSError, subprocess.SubprocessError) as e:
            if not self._fan_err_logged:
                log("fan set error: %r" % e)
                self._fan_err_logged = True
            return False
        self._fan_applied = eff
        self._fan_err_logged = False
        return True

    def probe_fan(self):
        rpm = read_fan_rpm()
        mode = getattr(self, "fan_mode", None) \
            or self.prefs.get("fan_mode", "auto")
        if _pc is not None:
            label = _pc.FAN_MODE_LABELS.get(mode, "AUTO")
            eff = getattr(self, "_fan_eff", None)
            if mode == "auto":
                sub = "RPM · AUTO %d" % eff if eff \
                    else "RPM · AUTO"
            elif eff is not None and mode.isdigit() \
                    and eff > int(mode):
                sub = "RPM · %s→%d" % (label, eff)
            else:
                sub = "RPM · %s" % label
        else:
            sub = "RPM"
        if rpm is None:
            return "n/a", sub, None, ACCENT
        return "%d" % rpm, sub, min(1.0, rpm / 10000.0), ACCENT

    def probe_disk(self):
        try:
            u = shutil.disk_usage("/")
        except OSError:
            return "--", "", None, ACCENT
        pct = u.used / u.total * 100.0
        return ("%d%%" % round(pct),
                "%.0f GB free" % (u.free / 1e9),
                pct / 100.0, bar_color("pct", pct / 100.0))

    def probe_swap(self):
        sw = read_swap()
        if sw is None:
            return "OFF", "no swap", 0.0, MUTED
        frac, used_mb, total_mb = sw
        return ("%d%%" % round(frac * 100),
                "%.0f / %.0f MB" % (used_mb, total_mb),
                frac, bar_color("pct", frac))

    def probe_network(self):
        try:
            rx, tx = read_net_totals()
        except (OSError, ValueError, IndexError):
            return "--", "", None, ACCENT
        now = time.monotonic()
        if self.net_prev is None:
            self.net_prev = (rx, tx, now)
            return "…", primary_ip(), None, ACCENT
        prx, ptx, pnow = self.net_prev
        dt = max(0.1, now - pnow)
        self.net_prev = (rx, tx, now)
        return ("↓ " + human_rate((rx - prx) / dt),
                "↑ " + human_rate((tx - ptx) / dt) + "  " + primary_ip(),
                None, ACCENT)

    def probe_wifi(self):
        w = read_wifi()
        if w is None:
            return "n/a", "no wifi", None, ACCENT
        iface, frac = w
        return "%d%%" % round(frac * 100), iface, frac, \
            bar_color("pct", 1.0 - frac)

    def probe_uptime(self):
        up = uptime_text()
        if up is None:
            return "--", "", None, ACCENT
        try:
            l1, l5, l15 = os.getloadavg()
            sub = "load %.2f %.2f %.2f" % (l1, l5, l15)
        except OSError:
            sub = ""
        return up, sub, None, ACCENT

    def update_stats(self):
        self._apply_fan()
        if self.prefs.get("clock_24h"):
            fmt = "%m/%d/%Y  %H:%M"
        else:
            fmt = "%m/%d/%Y  %-I:%M %p"
        self.clock.config(text=time.strftime(fmt))
        for wid, tile in self.tiles.items():
            try:
                value, sub, frac, color = WIDGET_PROBES[wid](self)
            except Exception as e:               # one bad probe must
                log("probe %s error: %r" % (wid, e))   # not kill the
                value, sub, frac, color = "--", "", None, ACCENT  # rest
            tile.set(value, sub, frac, color)

    # power ----------------------------------------------------------
    def ask(self, action):
        self.confirm_action = action
        word = "Reboot" if action == "reboot" else "Shut down"
        self.confirm_text.config(text="%s the Pi?" % word)
        self.confirm_msg.config(text="")
        self.confirm.place(x=0, y=0, relwidth=1, relheight=1)
        self.confirm.tkraise()
        self._confirm_after = self.root.after(CONFIRM_TIMEOUT_MS,
                                              self.hide_confirm)

    def hide_confirm(self):
        if self._confirm_after is not None:
            self.root.after_cancel(self._confirm_after)
            self._confirm_after = None
        self.confirm.place_forget()
        self.confirm_action = None

    def do_power(self):
        action = self.confirm_action
        if self._confirm_after is not None:
            self.root.after_cancel(self._confirm_after)
            self._confirm_after = None
        try:
            r = subprocess.run(["systemctl", action],
                               capture_output=True, text=True, timeout=10)
            if r.returncode == 0:
                self.confirm_text.config(text="Going down…")
                self.confirm_msg.config(text="")
                return
            log("systemctl %s failed rc=%d: %s"
                % (action, r.returncode, r.stderr.strip()))
            self.confirm_msg.config(
                text="That didn't work — logged to pi-panel.log")
        except (OSError, subprocess.SubprocessError) as e:
            log("systemctl %s error: %r" % (action, e))
            self.confirm_msg.config(
                text="That didn't work — logged to pi-panel.log")
        self.root.after(3000, self.hide_confirm)


WIDGET_LABELS = {
    "cpu_load": "CPU LOAD", "chip_temp": "CHIP TEMP", "gpu": "GPU",
    "ram": "RAM USED", "power": "POWER / THROTTLE",
    "voltage": "SUPPLY VOLTS", "fan": "FAN SPEED",
    "disk": "DISK USED", "swap": "SWAP USED", "network": "NETWORK",
    "wifi": "WIFI SIGNAL", "uptime": "UPTIME",
}

WIDGET_PROBES = {
    "cpu_load": App.probe_cpu_load, "chip_temp": App.probe_chip_temp,
    "gpu": App.probe_gpu, "ram": App.probe_ram,
    "power": App.probe_power, "voltage": App.probe_voltage,
    "fan": App.probe_fan, "disk": App.probe_disk,
    "swap": App.probe_swap, "network": App.probe_network,
    "wifi": App.probe_wifi, "uptime": App.probe_uptime,
}


def main():
    if "--selftest" in sys.argv:
        return selftest()
    # single instance: hold an flock for the life of the process
    import fcntl
    os.makedirs(STATE_DIR, exist_ok=True)
    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return 0
    import tkinter as tk
    root = tk.Tk()
    App(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
