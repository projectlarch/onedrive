#!/usr/bin/env bash
# Installs OneDrive GUI for the current user.
#   ./install.sh              install
#   ./install.sh --autostart  install and start hidden in the tray at login
#   ./install.sh --uninstall  remove
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
share="${XDG_DATA_HOME:-$HOME/.local/share}"
lib="$share/onedrive-gui"
bin="$HOME/.local/bin/onedrive-gui"
desktop="$share/applications/org.larchos.OneDrive.desktop"
autostart="${XDG_CONFIG_HOME:-$HOME/.config}/autostart/org.larchos.OneDrive.desktop"

if [[ "${1:-}" == "--uninstall" ]]; then
    rm -rf "$lib" "$bin" "$desktop" "$autostart"
    echo "Removed OneDrive GUI."
    exit 0
fi

python3 - <<'PY'
import gi
gi.require_version("Gtk", "4.0"); gi.require_version("Adw", "1")
from gi.repository import Adw
assert (Adw.get_major_version(), Adw.get_minor_version()) >= (1, 6), "libadwaita >= 1.6 required"
PY

mkdir -p "$lib" "$(dirname "$bin")" "$(dirname "$desktop")"
rm -rf "$lib/onedrive_gui"
cp -r "$here/onedrive_gui" "$lib/"
find "$lib" -name __pycache__ -prune -exec rm -rf {} +
cat > "$bin" <<SH
#!/bin/sh
exec python3 -I -c 'import sys; sys.path.insert(0, "$lib"); from onedrive_gui.app import main; sys.exit(main())' "\$@"
SH
chmod +x "$bin"
install -m 644 "$here/data/org.larchos.OneDrive.desktop" "$desktop"

if [[ "${1:-}" == "--autostart" ]]; then
    mkdir -p "$(dirname "$autostart")"
    sed 's|^Exec=.*|Exec=onedrive-gui --hidden|' "$here/data/org.larchos.OneDrive.desktop" > "$autostart"
fi
update-desktop-database "$share/applications" 2>/dev/null || true
echo "Installed. Launch \"OneDrive\" from the app grid, or run: onedrive-gui"
