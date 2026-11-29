#!/bin/sh
# Pi Panel installer: puts the dashboard on the panel at every boot,
# plus the Pi Panel Config GUI for display orientation and settings.
#
#   - apps       -> ~/.local/bin/pi-panel.py (dashboard),
#                   ~/.local/bin/pi-panel-config.py (config GUI),
#                   ~/.local/bin/pipanel_common.py (shared logic),
#                   ~/.local/bin/pi-panel-update (permanent generic
#                   update stub: fetches the CURRENT installer from
#                   GitHub on every run, so it is never one update
#                   behind)
#   - shortcuts  -> Pi Panel and Pi Panel Config on the Desktop and
#                   in ~/.local/share/applications for the menu
#   - autostart  -> the dashboard line plus a display-apply line
#                   (re-applies the user's saved screen orientations
#                   after login) in ~/.config/labwc/autostart
#   - and starts the dashboard right away (no reboot needed)
#
# Safe to re-run: files are replaced, autostart lines are added once.
set -e
SRC=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
BIN="$HOME/.local/bin"
APP_DIR="$HOME/.local/share/applications"
DESKTOP_DIR="$HOME/Desktop"
AUTOSTART="$HOME/.config/labwc/autostart"

mkdir -p "$BIN" "$APP_DIR" "$DESKTOP_DIR" "$HOME/.config/labwc"

for f in pi-panel.py pi-panel-config.py pipanel_common.py pipanel_tray.py; do
  cp "$SRC/$f" "$BIN/$f"
  chmod +x "$BIN/$f"
  echo "installed $BIN/$f"
done
cp "$SRC/pi-panel-update.sh" "$BIN/pi-panel-update"
chmod +x "$BIN/pi-panel-update"
echo "installed $BIN/pi-panel-update"
cp "$SRC/pi-panel-display-apply.sh" "$BIN/pi-panel-display-apply.sh"
chmod +x "$BIN/pi-panel-display-apply.sh"
echo "installed $BIN/pi-panel-display-apply.sh"

# Fan control: the dashboard runs as the user, but the fan's
# sysfs knob is root-owned. Install the tiny setter root-owned
# and grant the installing user sudo for exactly that command
# and nothing else. The rule is validated before it is kept;
# without sudo the panel still runs, its fan tile read-only.
if command -v sudo >/dev/null 2>&1; then
  if sudo install -m 0755 -o root -g root "$SRC/pi-panel-fan-set" \
       /usr/local/bin/pi-panel-fan-set 2>/dev/null; then
    echo "$(id -un) ALL=(root) NOPASSWD: /usr/local/bin/pi-panel-fan-set" \
      | sudo tee /etc/sudoers.d/pi-panel-fan >/dev/null
    sudo chmod 0440 /etc/sudoers.d/pi-panel-fan
    if sudo visudo -cf /etc/sudoers.d/pi-panel-fan >/dev/null 2>&1; then
      echo "installed fan control (/usr/local/bin/pi-panel-fan-set + sudoers)"
    else
      sudo rm -f /etc/sudoers.d/pi-panel-fan
      echo "NOTE: fan sudoers rule failed validation - fan control not enabled"
    fi
  else
    echo "NOTE: could not install the fan helper - fan tile will be read-only"
  fi
else
  echo "NOTE: sudo not found - fan control helper not installed"
fi

cat > "$APP_DIR/pi-panel.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Pi Panel
Comment=Panel dashboard: CPU, temp, GPU, RAM, reboot/shutdown
Exec=python3 $BIN/pi-panel.py
Icon=utilities-system-monitor
Terminal=false
Categories=System;Monitor;
EOF
cp "$APP_DIR/pi-panel.desktop" "$DESKTOP_DIR/pi-panel.desktop"
chmod +x "$APP_DIR/pi-panel.desktop" "$DESKTOP_DIR/pi-panel.desktop"
echo "installed desktop shortcut $DESKTOP_DIR/pi-panel.desktop"

cat > "$APP_DIR/pi-panel-config.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Pi Panel Config
Comment=Display orientation (rotate/flip any screen), panel settings, system health, updates
Exec=python3 $BIN/pi-panel-config.py
Icon=preferences-desktop-display
Terminal=false
Categories=Settings;System;
EOF
cp "$APP_DIR/pi-panel-config.desktop" "$DESKTOP_DIR/pi-panel-config.desktop"
chmod +x "$APP_DIR/pi-panel-config.desktop" "$DESKTOP_DIR/pi-panel-config.desktop"
echo "installed desktop shortcut $DESKTOP_DIR/pi-panel-config.desktop"

touch "$AUTOSTART"
if grep -q 'pi-panel\.py' "$AUTOSTART"; then
  echo "dashboard autostart line already present"
else
  printf 'python3 %s/pi-panel.py >/dev/null 2>&1 &\n' "$BIN" >> "$AUTOSTART"
  echo "added Pi Panel to labwc autostart"
fi
if grep -q 'pi-panel-display-apply' "$AUTOSTART"; then
  echo "display-apply autostart line already present"
else
  printf 'sh %s/pi-panel-display-apply.sh >/dev/null 2>&1 &\n' "$BIN" >> "$AUTOSTART"
  echo "added saved-orientation re-apply to labwc autostart"
fi

if pgrep -f 'pi-panel\.py' >/dev/null 2>&1; then
  echo "Pi Panel is already running"
else
  nohup python3 "$BIN/pi-panel.py" >/dev/null 2>&1 &
  echo "Pi Panel started - look at the small screen"
fi
echo "done. It will come up by itself on every boot."
echo "Pi Panel Config is on the desktop - rotate or flip any screen there."
