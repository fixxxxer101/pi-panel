#!/bin/sh
# pi-panel-update - the PERMANENT generic updater for Pi Panel.
#
# This stub is installed once (by install.sh) and never needs to
# change: it contains no update logic of its own. Every run fetches
# the CURRENT Pi Panel release from GitHub into a temp dir and runs
# THAT copy's installer, so the logic that executes is always the
# latest - the updater can never be one update behind, and a fix to
# the installer reaches machines that installed before the fix
# existed. (Clint's Current Update Logic, applied to Pi Panel.)
#
# Used by the Update button in Pi Panel Config and runnable by hand:
#   sh ~/.local/bin/pi-panel-update
set -e
REPO="https://github.com/fixxxxer101/pi-panel.git"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT INT TERM
echo "fetching the current Pi Panel from GitHub..."
git clone --depth 1 "$REPO" "$TMP/pi-panel"
echo "running the current installer..."
cd "$TMP/pi-panel" && bash install.sh
echo "update complete."
