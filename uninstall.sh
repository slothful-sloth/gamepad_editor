#!/usr/bin/env bash
# Remove what install.sh installed: the systemd user service and the desktop
# launcher.  Saved curve profiles are kept unless --purge is given.
# The project directory itself is never touched.
set -euo pipefail

purge=false
case "${1:-}" in
    "") ;;
    --purge) purge=true ;;
    -h|--help)
        echo "Usage: $0 [--purge]"
        echo "  --purge  also delete saved curve profiles (~/.config/gamepad-editor)"
        exit 0
        ;;
    *)
        echo "Unknown option: $1 (try --help)" >&2
        exit 2
        ;;
esac

unit_name="gamepad-curve.service"
unit_file="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/$unit_name"
desktop_file="${XDG_DATA_HOME:-$HOME/.local/share}/applications/gamepad-curves.desktop"
config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/gamepad-editor"

# Stopping the daemon releases the controller and removes the virtual pad.
if systemctl --user is-active --quiet "$unit_name" 2>/dev/null; then
    systemctl --user stop "$unit_name"
    echo "Stopped $unit_name"
fi
if systemctl --user is-enabled --quiet "$unit_name" 2>/dev/null; then
    systemctl --user disable "$unit_name"
    echo "Disabled $unit_name"
fi

for f in "$unit_file" "$desktop_file"; do
    if [[ -e "$f" ]]; then
        rm -f -- "$f"
        echo "Removed $f"
    fi
done

systemctl --user daemon-reload
systemctl --user reset-failed "$unit_name" 2>/dev/null || true

if $purge; then
    if [[ -d "$config_dir" ]]; then
        rm -rf -- "$config_dir"
        echo "Removed $config_dir"
    fi
elif [[ -d "$config_dir" ]]; then
    echo "Kept saved profiles in $config_dir (use --purge to delete them)"
fi

if pgrep -u "$(id -u)" -f "python3 -m gamepad_editor daemon" >/dev/null; then
    echo
    echo "Note: a daemon started by hand is still running; stop it with Ctrl+C or:"
    echo "  pkill -f 'python3 -m gamepad_editor daemon'"
fi

echo
echo "Uninstalled. Re-enable Steam Input for Xbox controllers if you turned it off."
