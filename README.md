# Pi Panel

A touch dashboard for the MHS-3.5" TFT (480x320) on the Raspberry Pi 5
running Wayland/labwc with the panel as its own DRM output (SPI-1) —
for example with the MHS35 DRM setup from
[fixxxxer101/LCD-show](https://github.com/fixxxxer101/LCD-show)
(upstream PR: [goodtft/LCD-show#434](https://github.com/goodtft/LCD-show/pull/434)).

## What it shows

You pick the widgets. Up to **10 tiles in a grid no bigger than
5 across x 2 down**, between the header and the REBOOT / SHUTDOWN
buttons (which always stay). Pick and order them in Pi Panel
Config's Widgets tab; the grid rebuilds itself within seconds.
Out of the box it shows the original four: CPU Load, Chip Temp,
GPU, RAM Used.

The full catalog — every tile reports honestly when its source
doesn't exist on the machine (labelled `n/a`, never a made-up
number):

- **CPU Load** — % busy from `/proc/stat`, with the current clock
- **Chip Temp** — SoC temperature (`/sys/class/thermal`, fallback `vcgencmd`)
- **GPU** — a real load % from the v3d devfreq node if the kernel
  exposes one, otherwise the V3D clock from `vcgencmd`; the tile
  label says which one it is
- **RAM Used** — % and GB from `/proc/meminfo`
- **Power / Throttling** — `vcgencmd get_throttled` decoded live:
  UNDERVOLT / THROTTLED right now in red, OK NOW with what happened
  earlier in amber, clean since boot in green
- **Supply Voltage** — the 5V rail from the Pi 5 PMIC
  (`EXT5V_V`), red below the 4.63V undervoltage threshold; falls
  back to core voltage on older boards, labelled as such
- **Fan Speed** — RPM from the hwmon tach, where one exists.
  The tile is also the fan controller: **tap it to cycle
  AUTO → LOW → STEP 2 → STEP 3 → MAX**. A manual step is a
  floor, never a lock — if the chip gets hotter than the step
  covers, the automatic step for the temperature engages on
  its own and the tile shows it (e.g. `LOW→4`); the Pi's own
  thermal throttling is firmware-side and untouched. Writes
  go through a tiny root-owned helper
  (`/usr/local/bin/pi-panel-fan-set`) that install.sh sets up
  with a sudoers rule naming exactly that path; without it
  the tile stays read-only.
- **Disk Used** — root filesystem % and GB free
- **Swap Used** — % and MB
- **Network** — download/upload rates and the primary IP address
- **WiFi Signal** — link quality % where WiFi exists
- **Uptime** — time since boot, with 1/5/15-minute load averages

The header carries the title "Pi 5 Panel By: Trinity Nexus", the date
and time (US format, 12-hour clock), and the ✕ in the corner closes
the app (reopen it from the desktop's Pi Panel shortcut, or it returns
at the next boot).

**Which screen?** The Panel tab in Pi Panel Config chooses
where the dashboard lives: **Touchscreen**, **HDMI** (a centred
window of the panel's proportions at 2× size), or **Both**
(touchscreen when the system lists it, HDMI when it doesn't).
It has to be a selection: a physically removed SPI panel still
reports itself connected everywhere, so no software check can
spot its absence — when the panel is off the Pi, pick HDMI and
the ghost is never consulted. The dashboard follows changes
within seconds.

A **tray icon** rides along on the desktop's panel bar: its
menu carries the same screen selection, the window toggles
below, **Open Pi Panel Config**, **Restart Pi Panel** and
**Quit Pi Panel** — the handle for rescuing or closing the
dashboard when its window is sitting on a screen nobody can
see.

**Window behaviour** (Panel tab, or the tray menu): the window
is borderless and pinned in place by default — right for the
touchscreen. On a desktop screen, **Movable** gives it back
its titlebar so it can be dragged like a normal window (the
panel places it once, then leaves it where you put it), and
**Always on top** keeps it above other windows.

## Pi Panel Config

The dashboard's CONFIG button — or the **Pi Panel Config** desktop
shortcut / menu entry — opens the settings GUI. It discovers every
screen the compositor reports, live; nothing is hardcoded to one
machine, so every user sets their own screens their own way.

- **Displays** — per screen: rotation 0°/90°/180°/270°, mirror
  (flip), scale, on/off, plus one-tap **Upside down** and
  **Portrait** presets. Changes apply live and are saved to
  `~/.config/pi-panel/config.json`, so they survive reboots. Every
  apply asks you to keep it within 15 seconds and reverts itself if
  you don't — rotate the wrong way on a touch-only panel and you
  can't lock yourself out. On installs that also run the mhs35
  layout script (the LCD-show setup), that script reads the same
  config file and plans around your choices instead of reverting
  them; on other installs a login hook re-applies them.
- **Panel** — dashboard preferences: temperature °C/°F, 12/24-hour
  clock, stats refresh interval, start-on-boot. The dashboard picks
  changes up within seconds.
- **Widgets** — which monitoring tiles the dashboard shows (up to
  10, 5x2 at most), in your order, with an optional fixed column
  count instead of the automatic fit.
- **System** — live SoC temperature and the Pi's power/thermal
  history since boot (`vcgencmd get_throttled`) decoded into plain
  words: the "was that heat, or was that the power supply?" check.
- **Update** — one button updates Pi Panel. It runs a small
  permanent stub whose only job is to fetch the *current* release
  from GitHub and run *its* installer, so the updater is never one
  update behind. When it finishes, one more tap restarts the
  dashboard on the new version. No terminal needed.

## Buttons

**REBOOT** and **SHUTDOWN** are two-step: tapping one opens a full
confirm screen with big YES / CANCEL buttons, and the confirm screen
cancels itself after 15 seconds. The actions run `systemctl reboot` /
`systemctl poweroff`; a failure is shown on screen and written to
`~/.local/state/pi-panel.log`.

## Placement

The app asks `wlr-randr` where the SPI panel is and pins itself there
(under XWayland it can position its own window in layout coordinates).
Nothing is hardcoded: panel-only boot puts it at 0,0, desk setup puts it
beside the HDMI screen, and it re-checks every 5 seconds and follows
the panel if the layout changes mid-session. It never opens on the
HDMI screen.

## Install

On the Pi:

```
git clone https://github.com/fixxxxer101/pi-panel.git
cd pi-panel && bash install.sh
```

That installs the apps to `~/.local/bin`, puts **Pi Panel and
Pi Panel Config shortcuts on the desktop** (double-click Pi Panel
any time to launch the dashboard or bring it back after closing
it), adds the labwc autostart lines (dashboard on boot, plus
re-applying your saved screen orientations), and starts the
dashboard immediately.

Updates: use the **Update** tab in Pi Panel Config — no terminal
needed. The old way still works too:

```
cd ~/pi-panel && git pull && bash install.sh
```

Re-running the installer is safe.

## Uninstall

```
rm ~/.local/bin/pi-panel.py ~/.local/bin/pi-panel-config.py ~/.local/bin/pipanel_common.py ~/.local/bin/pi-panel-update ~/.local/bin/pi-panel-display-apply.sh
rm ~/.local/share/applications/pi-panel.desktop ~/Desktop/pi-panel.desktop ~/.local/share/applications/pi-panel-config.desktop ~/Desktop/pi-panel-config.desktop
sed -i '/pi-panel\.py/d; /pi-panel-display-apply/d' ~/.config/labwc/autostart
```

## Notes

- Pure Python 3 + Tkinter — both ship with Raspberry Pi OS; no pip
  installs, no extra services.
- Single instance: a second launch exits quietly (flock on
  `~/.local/state/pi-panel.lock`).
- Sensor or layout errors are logged, never fatal — the dashboard
  stays up.
- Also included in the LCD-show fork under `pi-panel/` — same app,
  two homes.
