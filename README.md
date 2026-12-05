# OneDrive GUI

A small GTK4 / libadwaita front-end for the
[abraunegg/onedrive](https://github.com/abraunegg/onedrive) Linux client.
It does not sync anything itself. It drives the real client, which keeps
running as `onedrive --monitor` under systemd.

* **Sign in with Browser**: runs `onedrive --display-quota` interactively and
  lets the client (v2.5.12+) do its own loopback sign-in. It opens your
  default browser (`$BROWSER` or `xdg-open`), listens on
  `http://127.0.0.1:53100-53149/` for Microsoft's redirect, and saves the
  token. The GUI only watches its output. If the loopback flow can't be used,
  the client falls back to asking for the redirect address, and the GUI shows
  a paste box for it (filled in automatically if the address is already on
  the clipboard).
* **Status**: read from `monitor-status.json`, which the client (v2.5.12+)
  writes to its config dir. Shows up to date, syncing, failures, offline, or paused.
* **Recently Synced**: the last 5 uploads, downloads, or deletions, parsed
  from the service's journal (or from the client's log file if `enable_logging`
  is on). Click a row to show it in Files.
* **Storage**: from `onedrive --display-quota`, cached for 6 hours.
* **Sync Now** restarts the monitor service, which makes it run a full sync
  cycle immediately. The menu also has Pause/Resume, *Start Syncing at Login*
  (`systemctl --user enable onedrive`), Sign Out (`onedrive --logout`), and more.
* **Tray icon** via StatusNotifierItem. On GNOME this needs the
  *AppIndicator and KStatusNotifierItem Support* extension. Without a tray,
  closing the window quits the app.

## Requirements

* `onedrive` (abraunegg) on `PATH`, with its `onedrive.service` user unit
* Python 3 with PyGObject, GTK 4, libadwaita ≥ 1.6

## Install

```sh
./install.sh               # app grid entry + ~/.local/bin/onedrive-gui
./install.sh --autostart   # also start hidden in the tray at login
./install.sh --uninstall
```

Or run it straight from the checkout: `python3 -m onedrive_gui`.

## Settings

Optional: `~/.config/onedrive-gui/settings.json`. Defaults:

```json
{
  "onedrive_command": ["onedrive"],
  "confdir": "~/.config/onedrive",
  "service": "onedrive.service",
  "service_user_scope": true,
  "quota_max_age_minutes": 360,
  "recent_files": 5
}
```

For the system-wide `onedrive@USER.service` unit, set `"service":
"onedrive@USER.service"` and `"service_user_scope": false`. Starting and
stopping that unit then goes through polkit.
