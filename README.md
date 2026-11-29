# Pi Panel

A touch dashboard for the MHS-3.5" TFT (480x320) on the Raspberry Pi 5
running Wayland/labwc with the panel as its own DRM output (SPI-1) —
for example with the MHS35 DRM setup from
[fixxxxer101/LCD-show](https://github.com/fixxxxer101/LCD-show)
(upstream PR: [goodtft/LCD-show#434](https://github.com/goodtft/LCD-show/pull/434)).

## What it shows

Four tiles, refreshed every second:

- **CPU LOAD** — % busy from `/proc/stat`, with the current CPU clock
- **CHIP TEMP** — SoC temperature (`/sys/class/thermal`, fallback `vcgencmd`)
- **GPU** — the best figure the Pi actually offers, detected at startup:
  a real load % from the v3d devfreq node if the kernel exposes one,
  otherwise the V3D clock from `vcgencmd` (bar = share of the fastest
  clock seen this session). The tile label says which one it is.
- **RAM USED** — % and GB from `/proc/meminfo`

The header carries the title "Pi 5 Panel By: Trinity Nexus", the date
and time (US format, 12-hour clock), and the ✕ in the corner closes
the app (reopen it from the desktop's Pi Panel shortcut, or it returns
at the next boot).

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
