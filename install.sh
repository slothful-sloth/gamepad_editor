#!/usr/bin/env bash
# Install the systemd user service and the desktop launcher for this checkout.
# Nothing is copied into system directories; everything goes under $HOME.
set -euo pipefail

project_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
unit_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
app_dir="${XDG_DATA_HOME:-$HOME/.local/share}/applications"

mkdir -p "$unit_dir" "$app_dir"
sed "s|@PROJECT_DIR@|$project_dir|g" "$project_dir/contrib/gamepad-curve.service" > "$unit_dir/gamepad-curve.service"
sed "s|@PROJECT_DIR@|$project_dir|g" "$project_dir/contrib/gamepad-curves.desktop" > "$app_dir/gamepad-curves.desktop"
systemctl --user daemon-reload

echo "Installed:"
echo "  $unit_dir/gamepad-curve.service"
echo "  $app_dir/gamepad-curves.desktop"
echo
echo "Start the daemon now and at every login with:"
echo "  systemctl --user enable --now gamepad-curve"
