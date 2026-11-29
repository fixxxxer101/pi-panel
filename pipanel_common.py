#!/usr/bin/env python3
"""Shared logic for Pi Panel and Pi Panel Config.

One home for everything both apps need to agree on:

  * the per-user config file (~/.config/pi-panel/config.json) —
    saved display orientation per output name, plus dashboard
    preferences. Nothing is hardcoded to one person's screens:
    outputs are discovered live from wlr-randr and settings are
    keyed by whatever names the compositor reports.
  * wlr-randr parsing (outputs, modes, position, transform, scale)
  * the rotation/mirror <-> wlroots transform mapping. wlroots has
    exactly 8 transforms (the dihedral group): normal, 90, 180,
    270 and each of those flipped. Rotation (0/90/180/270) plus a
    mirror toggle covers all 8 with no gaps.
  * applying orientation live and re-applying the saved choices
  * decoding `vcgencmd get_throttled` into plain words (power and
    thermal history — the bits survive until reboot)

Pure stdlib. Imported by pi-panel.py and pi-panel-config.py, both
of which live beside it in ~/.local/bin after install.
"""

import glob
import json
import os
import re
import shutil
import subprocess

VERSION = "1.6.0"

# The widget catalog: every tile the dashboard knows how to draw.
# The config GUI offers exactly these; the dashboard implements a
# probe for exactly these ids (a test keeps the two in sync).
# Order here is the catalog order in the picker, not the grid order
# (the user's chosen order lives in panel.widgets).
WIDGET_CATALOG = [
    ("cpu_load", "CPU Load", "Busy % and current clock"),
    ("chip_temp", "Chip Temp", "SoC temperature"),
    ("gpu", "GPU", "Real load % if the kernel offers it, else V3D clock"),
    ("ram", "RAM Used", "Memory in use, GB of total"),
    ("power", "Power / Throttling",
     "Undervoltage and throttling, now and since boot"),
    ("voltage", "Supply Voltage", "5V rail from the PMIC (Pi 5)"),
    ("fan", "Fan Speed",
     "Cooling fan RPM — tap the tile to cycle AUTO / LOW / 2 / 3 / MAX"),
    ("disk", "Disk Used", "Root filesystem, % and GB free"),
    ("swap", "Swap Used", "Swap in use, MB of total"),
    ("network", "Network", "Download/upload rates and IP address"),
    ("wifi", "WiFi Signal", "Link quality % where WiFi exists"),
    ("uptime", "Uptime", "Time since boot, with load averages"),
]
WIDGET_IDS = [w[0] for w in WIDGET_CATALOG]
MAX_WIDGETS = 10          # a 5x2 grid at most
DEFAULT_WIDGETS = ["cpu_load", "chip_temp", "gpu", "ram"]

CONFIG_DIR = os.path.expanduser("~/.config/pi-panel")
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")
STATE_DIR = os.path.expanduser("~/.local/state")
LOG_FILE = os.path.join(STATE_DIR, "pi-panel.log")

ROTATIONS = (0, 90, 180, 270)
SCALES = (1.0, 1.25, 1.5, 2.0)

# rotation -> transform name, unmirrored and mirrored (flip = mirror
# across the vertical axis, i.e. left-right flip, applied first)
_PLAIN = {0: "normal", 90: "90", 180: "180", 270: "270"}
_MIRRORED = {0: "flipped", 90: "flipped-90",
             180: "flipped-180", 270: "flipped-270"}
_SWAPPING = {"90", "270", "flipped-90", "flipped-270"}


def transform_for(rotation, mirror=False):
    """wlroots transform name for a rotation + optional mirror."""
    rotation = int(rotation) % 360
    if rotation not in ROTATIONS:
        raise ValueError("rotation must be one of %r" % (ROTATIONS,))
    return (_MIRRORED if mirror else _PLAIN)[rotation]


def parse_transform(name):
    """Inverse of transform_for: transform name -> (rotation, mirror)."""
    if not name or name == "normal":
        return 0, False
    mirror = name.startswith("flipped")
    tail = name[len("flipped-"):] if name.startswith("flipped-") \
        else name[len("flipped"):] if mirror else name
    if tail == "":
        return 0, mirror
    return int(tail), mirror


def swaps_axes(transform):
    """True when the transform exchanges width and height."""
    return transform in _SWAPPING


# ---------------------------------------------------------------- config

_DEFAULT_PANEL = {
    "temp_unit": "C",        # as the dashboard has always shown it;
                             # users can switch to F in the GUI
    "clock_24h": False,
    "refresh_seconds": 1,
    "widgets": list(DEFAULT_WIDGETS),
    "grid_columns": 0,       # 0 = auto (fits the widget count)
    "fan_mode": "auto",      # the fan tile's mode: auto | 1 | 2 | 3 | 4
    "fallback_hdmi": True,   # legacy (pre-1.5) form of the screen pick
    # Which screen the dashboard lives on: "touchscreen", "hdmi",
    # or "both" (touchscreen when listed, HDMI when it isn't).
    # A selection, not a detection: an SPI panel reports itself
    # connected even when physically removed (verified live
    # 2026-11-29 — DRM status and the touch device both still
    # claim present), so no software signal can spot its absence.
    "screen": "both",
    # Window behaviour on a desktop screen: movable hands the
    # window to the window manager (decorations, draggable) and
    # stops the position enforcement; always_on_top sets the
    # WM's above hint. Both default off — the touchscreen wants
    # the borderless pinned window it has always had.
    "movable": False,
    "always_on_top": False,
}

SCREEN_CHOICES = ("touchscreen", "hdmi", "both")


def default_config():
    return {"version": VERSION, "displays": {}, "panel": dict(_DEFAULT_PANEL)}


def load_config():
    cfg = default_config()
    try:
        with open(CONFIG_FILE) as f:
            saved = json.load(f)
        if isinstance(saved, dict):
            if isinstance(saved.get("displays"), dict):
                cfg["displays"] = saved["displays"]
            if isinstance(saved.get("panel"), dict):
                cfg["panel"].update(saved["panel"])
    except (OSError, ValueError):
        pass
    # sanitize the widget selection: known ids only, no duplicates,
    # never more than the 5x2 grid holds
    w = cfg["panel"].get("widgets")
    if isinstance(w, list):
        seen, clean = set(), []
        for wid in w:
            if wid in WIDGET_IDS and wid not in seen:
                seen.add(wid)
                clean.append(wid)
        cfg["panel"]["widgets"] = clean[:MAX_WIDGETS] or \
            list(DEFAULT_WIDGETS)
    return cfg


def save_config(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = CONFIG_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cfg, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, CONFIG_FILE)


def saved_display(cfg, name):
    """Saved settings dict for one output, or None."""
    d = cfg.get("displays", {}).get(name)
    return d if isinstance(d, dict) else None


# ---------------------------------------------------------------- wlr-randr

def _run_wlr_randr(args=(), timeout=5):
    if not shutil.which("wlr-randr"):
        return None
    try:
        return subprocess.run(["wlr-randr"] + list(args),
                              capture_output=True, text=True,
                              timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None


def parse_wlr_randr(text):
    """Parse wlr-randr output into a list of output dicts.

    Each: name, description, enabled, modes [(w,h)], current_mode,
    position (x,y) or None, transform (str), scale (float).
    A disabled output lists no modes/position and parses with
    enabled=False — it is still returned, so the GUI can offer to
    turn it back on.
    """
    outputs = []
    for chunk in re.split(r"\n(?=\S)", text.strip()):
        if not chunk.strip():
            continue
        lines = chunk.splitlines()
        name = lines[0].split()[0]
        out = {"name": name, "description": lines[0][len(name):].strip(),
               "enabled": False, "modes": [], "current_mode": None,
               "position": None, "transform": "normal", "scale": 1.0}
        for line in lines[1:]:
            s = line.strip()
            if s.startswith("Enabled:"):
                out["enabled"] = s.split(":", 1)[1].strip() == "yes"
            elif s.startswith("Position:"):
                m = re.match(r"Position:\s*(\d+),(\d+)", s)
                if m:
                    out["position"] = (int(m.group(1)), int(m.group(2)))
            elif s.startswith("Transform:"):
                out["transform"] = s.split(":", 1)[1].strip()
            elif s.startswith("Scale:"):
                try:
                    out["scale"] = float(s.split(":", 1)[1].strip())
                except ValueError:
                    pass
            else:
                m = re.match(r"(\d+)x(\d+) px", s)
                if m:
                    mode = (int(m.group(1)), int(m.group(2)))
                    out["modes"].append(mode)
                    if "(current)" in s:
                        out["current_mode"] = mode
        if out["current_mode"] is None and out["modes"]:
            out["current_mode"] = out["modes"][0]
        outputs.append(out)
    return outputs


def list_outputs():
    r = _run_wlr_randr()
    if r is None or r.returncode != 0:
        return []
    return parse_wlr_randr(r.stdout)


def logical_size(out):
    """On-screen (w, h) of an output after its transform, or None."""
    if not out.get("current_mode"):
        return None
    w, h = out["current_mode"]
    if swaps_axes(out.get("transform", "normal")):
        w, h = h, w
    scale = out.get("scale") or 1.0
    return round(w / scale), round(h / scale)


def display_target(outputs=None, screen=None, fallback_hdmi=True):
    """Where the dashboard window belongs: (name, (x, y, w, h))
    or None.

    `screen` is the user's selection — "touchscreen", "hdmi" or
    "both" (the default). "both" means the touchscreen when the
    compositor lists it enabled, the HDMI screen when it
    doesn't. It is a selection because it has to be: an SPI
    panel that has been physically removed still reports
    itself connected and enabled everywhere (DRM connector
    status, the touch input device, wlr-randr), so when the
    panel is off the Pi the user picks HDMI and the ghost is
    simply never consulted. On the touchscreen the window
    fills it exactly; on HDMI it is a window of the panel's
    proportions at 2x (960x640, clamped), centred.
    """
    if screen is None:
        screen = "both" if fallback_hdmi else "touchscreen"
    if outputs is None:
        outputs = list_outputs()
    live = []
    for out in outputs:
        if not out.get("enabled") or out.get("position") is None:
            continue
        size = logical_size(out)
        if size is None:
            continue
        live.append((out["name"], out["position"], size))
    panel = None
    hdmi = None
    for name, pos, size in live:
        if panel is None and name.startswith("SPI-"):
            panel = (name, (pos[0], pos[1], size[0], size[1]))
        elif hdmi is None and name.startswith("HDMI-"):
            w = min(960, size[0])
            h = min(640, size[1])
            hdmi = (name, (pos[0] + (size[0] - w) // 2,
                           pos[1] + (size[1] - h) // 2, w, h))
    if screen == "touchscreen":
        return panel
    if screen == "hdmi":
        return hdmi
    return panel if panel is not None else hdmi


def apply_output(name, rotation=None, mirror=None, scale=None,
                 enabled=True, transform=None):
    """Apply orientation to one output, live. Returns (ok, message).

    Pass either an explicit wlroots `transform` or rotation/mirror.
    Position is deliberately untouched: repositioning other screens
    is the layout script's job (it reflows around the new logical
    size at the next run/login while honouring these transforms).
    """
    if transform is None:
        transform = transform_for(rotation or 0, bool(mirror))
    args = ["--output", name]
    if not enabled:
        args += ["--off"]
        r = _run_wlr_randr(args)
        ok = r is not None and r.returncode == 0
        return ok, "" if ok else "wlr-randr could not disable %s" % name
    args += ["--on", "--transform", transform]
    if scale:
        args += ["--scale", ("%g" % scale)]
    r = _run_wlr_randr(args)
    if r is None:
        return False, "wlr-randr not found"
    if r.returncode != 0:
        return False, (r.stderr or r.stdout).strip() or \
            "wlr-randr failed on %s" % name
    return True, ""


def apply_saved(cfg=None):
    """Re-apply every saved orientation to its (connected) output.

    Used at login by pi-panel-display-apply.sh for installs that do
    not run the mhs35 layout script; where that script IS installed
    it reads the same config file and converges to the same result,
    so the two never fight. Returns a list of log lines.
    """
    cfg = cfg if cfg is not None else load_config()
    lines = []
    live = {o["name"]: o for o in list_outputs()}
    for name, d in sorted(cfg.get("displays", {}).items()):
        if name not in live:
            lines.append("skip %s: not connected" % name)
            continue
        ok, msg = apply_output(
            name,
            enabled=d.get("enabled", True),
            transform=transform_for(d.get("rotation", 0),
                                    d.get("mirror", False)),
            scale=d.get("scale"))
        lines.append("applied %s: %s" % (name, "ok" if ok else msg))
    return lines


# ---------------------------------------------------------------- health

_THROTTLED_BITS = [
    (0x1, "Undervoltage RIGHT NOW"),
    (0x2, "CPU frequency capped right now"),
    (0x4, "CPU throttled right now"),
    (0x8, "Soft temperature limit active right now"),
    (0x10000, "Undervoltage has occurred since boot"),
    (0x20000, "Frequency capping has occurred since boot"),
    (0x40000, "Throttling has occurred since boot"),
    (0x80000, "Soft temperature limit has occurred since boot"),
]


def throttled_status():
    """(raw_value, [plain-word lines]) from vcgencmd, or (None, [])."""
    if not shutil.which("vcgencmd"):
        return None, []
    try:
        out = subprocess.run(["vcgencmd", "get_throttled"],
                             capture_output=True, text=True, timeout=3)
        m = re.search(r"throttled=0x([0-9a-fA-F]+)", out.stdout)
        if not m:
            return None, []
        val = int(m.group(1), 16)
    except (OSError, subprocess.SubprocessError):
        return None, []
    if val == 0:
        return 0, ["Clean: no undervoltage, no throttling, "
                   "no temperature limit since boot."]
    return val, [label for bit, label in _THROTTLED_BITS if val & bit]


# ---------------------------------------------------------------- fan

# The fan tile is also the fan controller: tapping it cycles these
# modes. A manual step is a FLOOR, never a lock (Clint, 2026-11-29):
# whenever the chip is hotter than the chosen step covers, the
# automatic step for the current temperature wins — the panel
# raises the fan itself and the tile shows the override. And the
# Pi's own safety features (thermal throttling, the soft temp
# limit) are firmware/kernel-side: nothing in this section can
# switch them off, and the fan logic never tries.
FAN_MODES = ["auto", "1", "2", "3", "4"]
FAN_MODE_LABELS = {"auto": "AUTO", "1": "LOW", "2": "STEP 2",
                   "3": "STEP 3", "4": "MAX"}
# The Pi 5 fan trip points from the device tree: the step
# automatic control runs at a given SoC temperature.
FAN_TRIPS_C = [(75.0, 4), (67.5, 3), (60.0, 2), (50.0, 1)]

# The one privileged helper, installed root-owned by install.sh;
# the sudoers rule it lays names exactly this path.
FAN_SET_HELPER = "/usr/local/bin/pi-panel-fan-set"


def fan_step_for_temp(temp_c):
    """The automatic fan step for a SoC temperature (0 below the
    first trip point)."""
    if temp_c is None:
        return 0
    for floor, step in FAN_TRIPS_C:
        if temp_c >= floor:
            return step
    return 0


def next_fan_mode(mode):
    """The next mode in the tap cycle; an unknown mode restarts
    the cycle at auto."""
    try:
        i = FAN_MODES.index(mode)
    except ValueError:
        i = -1
    return FAN_MODES[(i + 1) % len(FAN_MODES)]


def effective_fan_step(mode, temp_c):
    """The step the fan should actually run: the automatic step
    for the temperature, raised to the manual step when the user
    picked a higher one. A manual pick can add cooling, never
    take it away."""
    auto = fan_step_for_temp(temp_c)
    if mode == "auto":
        return auto
    try:
        manual = int(mode)
    except (TypeError, ValueError):
        return auto
    return max(manual, auto)


def fan_device(sysfs=None):
    """Path of the pwm-fan cooling device, or None. The sysfs
    root is overridable (PI_PANEL_FAN_SYSFS) for tests."""
    base = sysfs or os.environ.get("PI_PANEL_FAN_SYSFS") \
        or "/sys/class/thermal"
    for d in sorted(glob.glob(os.path.join(base, "cooling_device*"))):
        try:
            with open(os.path.join(d, "type")) as f:
                if f.read().strip() == "pwm-fan":
                    return d
        except OSError:
            continue
    return None


def read_fan_state(sysfs=None):
    """The fan's current kernel cooling state (0-4), or None."""
    dev = fan_device(sysfs)
    if dev is None:
        return None
    try:
        with open(os.path.join(dev, "cur_state")) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return None


def log(msg):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        import time
        with open(LOG_FILE, "a") as f:
            f.write("%s config: %s\n"
                    % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except OSError:
        pass
