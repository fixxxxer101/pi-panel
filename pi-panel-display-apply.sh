#!/bin/sh
# pi-panel-display-apply.sh - re-apply the user's saved display
# orientations shortly after login.
#
# Installed to ~/.local/bin and run once from the labwc autostart by
# install.sh. The short delay lets the session's own layout tools
# settle first. Where the mhs35 layout script is installed it reads
# the same config file (~/.config/pi-panel/config.json) and plans
# the same transforms, so this and that script converge instead of
# fighting; where it is not installed, this script is what makes a
# GUI-chosen rotation survive a reboot.
sleep 4
python3 "$HOME/.local/bin/pi-panel-config.py" --apply-saved >/dev/null 2>&1
