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

## AppImage (Larch OS)

Releases ship `OneDrive-<version>-<arch>.AppImage`, which contains the GUI and the
client built from source. It runs on Larch OS's own Python, PyGObject, GTK 4 and
libadwaita; only libraries Larch lacks (the D runtime) are bundled.

```sh
./OneDrive-2.5.12-x86_64.AppImage              # no arguments: the GUI
./OneDrive-2.5.12-x86_64.AppImage --monitor    # any arguments: the onedrive client
```

A link named `onedrive` pointing at the AppImage always runs the client.

Signing in from the GUI sets up background sync. It writes
`~/.config/systemd/user/onedrive.service` with
`ExecStart="<path to the AppImage>" --monitor` and runs `systemctl --user enable --now`.
Each time the GUI starts, it rewrites the unit if the AppImage has moved. It also
restarts the sync if the AppImage was replaced by an update. Signing out disables the
unit. A unit at that path that the GUI didn't write is left alone.

The config is `~/.config/onedrive`. Before the first sign-in, the GUI sets
`sync_dir = "~/Onedrive"` if the config doesn't already have a `sync_dir`.

### Builds and versions

`.github/workflows/build.yml` builds x86_64 and aarch64 in a `fedora:45` container (Larch
OS's Fedora release):

* **Nightly:** when abraunegg/onedrive has a new release, it publishes the same tag
  (`v2.5.12`).
* **Run by hand:** for GUI or packaging changes, it publishes the next sub-version,
  `v2.5.12.1`, `v2.5.12.2`, … Tags like `v2.5.12-a` are not used, because Sawmill only
  recognises versions matching `^[A-Za-z_-]*\d+(\.\d+)+[a-z]?$`.

To build locally:

```sh
podman run --rm -v "$PWD:/src:Z" -w /src registry.fedoraproject.org/fedora:45 sh -c '
  dnf -y install --setopt=install_weak_deps=False git make gcc findutils binutils file \
    patchelf librsvg2-tools ldc libcurl-devel sqlite-devel dbus-devel libnotify-devel &&
  sh appimage/build.sh'
```

`appimage/larch-libs.txt` lists the libraries Larch provides. Regenerate it with
`appimage/update-larch-libs.sh` on a current Larch system.

## Development

The app is installed only as the AppImage, through Sawmill. Sawmill also creates the
app-grid entry and icon. To work on the GUI, run it from the checkout:

```sh
python3 -m onedrive_gui
```

It needs Python 3 with PyGObject, GTK 4 and libadwaita ≥ 1.6, which Larch OS ships. Run
this way, the GUI looks for `onedrive` on `PATH` and its `onedrive.service` user unit.
Point it at a client binary with `"onedrive_command"` in the settings below.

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
