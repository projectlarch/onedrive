"""Backend for the OneDrive GUI.

Talks to the native abraunegg/onedrive client:
  * the `onedrive` binary (auth, logout, quota)
  * its config dir (refresh_token, monitor-status.json, config)
  * the systemd unit that runs `onedrive --monitor` (start/stop/restart)
  * the journal (or the client's log file) for recent file activity

Nothing in here touches GTK, so it is safe to call from worker threads.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

APP_DIR_NAME = "onedrive-gui"
CONFIG_HOME = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
SETTINGS_PATH = CONFIG_HOME / APP_DIR_NAME / "settings.json"
CACHE_DIR = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / APP_DIR_NAME

# Running from the OneDrive AppImage (see appimage/AppRun): the client is bundled next to
# the GUI, and the AppImage itself is what the systemd unit runs (`<AppImage> --monitor`).
APPIMAGE = os.environ.get("APPIMAGE", "")
APPDIR = os.environ.get("APPDIR", "")
IN_APPIMAGE = bool(APPIMAGE and APPDIR)

# Where files are synced unless the client's config says otherwise.
DEFAULT_SYNC_DIR = "~/Onedrive"

DEFAULT_SETTINGS = {
    # Command used to invoke the client. A list, or a shell-style string.
    "onedrive_command": [f"{APPDIR}/usr/bin/onedrive"] if IN_APPIMAGE else ["onedrive"],
    # The client's --confdir.
    "confdir": "~/.config/onedrive",
    # systemd unit running `onedrive --monitor`, and whether it is a --user unit.
    "service": "onedrive.service",
    "service_user_scope": True,
    # How long a cached --display-quota result is considered fresh.
    "quota_max_age_minutes": 360,
    # Number of recent files shown.
    "recent_files": 5,
}


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------
def load_settings() -> dict:
    settings = dict(DEFAULT_SETTINGS)
    try:
        settings.update(json.loads(SETTINGS_PATH.read_text()))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        print(f"onedrive-gui: ignoring unreadable {SETTINGS_PATH}: {exc}")
    return settings


def _run(cmd: list[str], timeout: float = 30, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, **kw)


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    value = value.strip().replace("Z", "+00:00")
    # The client emits 7 fractional digits; Python accepts at most 6.
    value = re.sub(r"(\.\d{6})\d+", r"\1", value)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


# --------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------
@dataclass
class FileEvent:
    path: str              # path relative to the sync dir
    direction: str         # "up" | "down" | "deleted" | "moved"
    when: datetime | None
    old_path: str = ""     # for "moved": where the item used to be


@dataclass
class Quota:
    used: int
    total: int
    remaining: int
    drive_id: str = ""
    fetched_at: float = 0.0


@dataclass
class Snapshot:
    client_found: bool = False
    signed_in: bool = False
    sync_dir: Path = Path.home() / "OneDrive"
    service_loaded: bool = False
    service_active: str = "unknown"      # systemd ActiveState
    service_enabled: bool = False
    monitor: dict | None = None          # parsed monitor-status.json
    running: bool = False
    phase: str = "stopped"               # syncing | idle | warning | offline | stopped
    last_sync: datetime | None = None
    failures: int = 0
    recent: list[FileEvent] = field(default_factory=list)
    quota: Quota | None = None


# --------------------------------------------------------------------------
# Client wrapper
# --------------------------------------------------------------------------
class OneDriveClient:
    def __init__(self, settings: dict | None = None):
        self.settings = settings or load_settings()
        self._activity_cache: tuple[str, list[FileEvent]] | None = None
        self._last_activity_read = 0.0

    # ---- paths -----------------------------------------------------------
    @property
    def confdir(self) -> Path:
        return Path(os.path.expanduser(self.settings["confdir"]))

    @property
    def command(self) -> list[str]:
        cmd = self.settings["onedrive_command"]
        return shlex.split(cmd) if isinstance(cmd, str) else list(cmd)

    @property
    def refresh_token_path(self) -> Path:
        return self.confdir / "refresh_token"

    def client_found(self) -> bool:
        exe = self.command[0] if self.command else ""
        return bool(exe) and (shutil.which(exe) is not None or os.access(exe, os.X_OK))

    def base_args(self) -> list[str]:
        return [*self.command, "--confdir", str(self.confdir)]

    def read_config(self) -> dict[str, str]:
        """Parse the client's `key = "value"` config file."""
        values: dict[str, str] = {}
        try:
            text = (self.confdir / "config").read_text()
        except OSError:
            return values
        for line in text.splitlines():
            m = re.match(r'^\s*([A-Za-z0-9_]+)\s*=\s*"(.*)"\s*$', line)
            if m:
                values[m.group(1)] = m.group(2)
        return values

    def sync_dir(self, config: dict[str, str] | None = None) -> Path:
        config = config if config is not None else self.read_config()
        return Path(os.path.expanduser(config.get("sync_dir", "~/OneDrive")))   # the client's default

    def ensure_config(self) -> None:
        """Before the first sign-in, make the client sync to DEFAULT_SYNC_DIR.

        Only adds `sync_dir` when the config has none and there is no saved sign-in:
        changing it once the client has synced would force a full --resync.
        """
        if self.refresh_token_path.exists() or "sync_dir" in self.read_config():
            return
        self.confdir.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.confdir / "config"
        try:
            text = path.read_text()
        except FileNotFoundError:
            text = ""
        if text and not text.endswith("\n"):
            text += "\n"
        path.write_text(f'{text}sync_dir = "{DEFAULT_SYNC_DIR}"\n')
        path.chmod(0o600)

    # ---- systemd -----------------------------------------------------------
    def _systemctl(self, *args: str, timeout: float = 60) -> subprocess.CompletedProcess:
        scope = ["--user"] if self.settings["service_user_scope"] else []
        return _run(["systemctl", *scope, *args], timeout=timeout)

    def service_state(self) -> tuple[bool, str, bool]:
        try:
            out = self._systemctl("show", "-p", "LoadState,ActiveState,UnitFileState",
                                  self.settings["service"], timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            return False, "unknown", False
        props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
        loaded = props.get("LoadState") == "loaded"
        return loaded, props.get("ActiveState", "unknown"), props.get("UnitFileState") == "enabled"

    def service_action(self, action: str, *flags: str) -> tuple[bool, str]:
        """action: start | stop | restart | enable | disable; flags e.g. --now"""
        args = [action, *flags, self.settings["service"]]
        try:
            res = self._systemctl(*args)
        except (OSError, subprocess.SubprocessError) as exc:
            return False, str(exc)
        return res.returncode == 0, (res.stderr or res.stdout).strip()

    # ---- the AppImage's own systemd unit -----------------------------------
    _UNIT_MARKER = "# Written by OneDrive GUI"

    def _manages_unit(self) -> bool:
        return (IN_APPIMAGE and self.settings["service_user_scope"]
                and self.settings["service"] == "onedrive.service")

    @property
    def unit_path(self) -> Path:
        return CONFIG_HOME / "systemd" / "user" / self.settings["service"]

    @staticmethod
    def _unit_quote(arg: str) -> str:
        # systemd unit syntax: double quotes, backslash escapes, %% for %, $$ for $
        arg = arg.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
        return f'"{arg}"'

    def _unit_text(self) -> str:
        return f"""{self._UNIT_MARKER}; it keeps ExecStart pointing at the AppImage.
[Unit]
Description=OneDrive sync (OneDrive AppImage)
Documentation=https://github.com/projectlarch/onedrive
After=network-online.target
Wants=network-online.target

[Service]
ExecStart={self._unit_quote(APPIMAGE)} --monitor
Restart=on-failure
RestartSec=3
RestartPreventExitStatus=126
TimeoutStopSec=90

[Install]
WantedBy=default.target
"""

    def _active_since(self) -> float | None:
        """When the service last became active (epoch seconds), or None."""
        try:
            out = self._systemctl("show", "--timestamp=unix", "-p", "ActiveEnterTimestamp",
                                  self.settings["service"], timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        m = re.search(r"=@(\d+)", out)
        return float(m.group(1)) if m else None

    def ensure_service_unit(self) -> None:
        """Keep the user unit that runs `<this AppImage> --monitor` current.

        Writes it if missing, or rewrites it when the AppImage has moved. A unit at that
        path that we didn't write is left alone. If the AppImage file is newer than the
        running service (Sawmill replaced it with an update), restarts the service so the
        new client is used. Does nothing outside the AppImage.
        """
        if not self._manages_unit():
            return
        wanted = self._unit_text()
        try:
            current = self.unit_path.read_text()
        except FileNotFoundError:
            current = None
        except OSError:
            return
        if current is not None and not current.startswith(self._UNIT_MARKER):
            return
        _, active, _ = self.service_state()
        running = active in ("active", "activating", "reloading")
        if current != wanted:
            try:
                self.unit_path.parent.mkdir(parents=True, exist_ok=True)
                self.unit_path.write_text(wanted)
                self._systemctl("daemon-reload")
            except (OSError, subprocess.SubprocessError) as exc:
                print(f"onedrive-gui: couldn't update {self.unit_path}: {exc}")
                return
            if running:
                self.service_action("restart")
            return
        if running:
            since = self._active_since()
            try:
                updated = os.stat(APPIMAGE).st_mtime
            except OSError:
                return
            if since is not None and updated > since:
                self.service_action("restart")

    def enable_sync(self) -> tuple[bool, str]:
        """After signing in: run the sync service now and at every login."""
        if self._manages_unit():
            self.ensure_service_unit()
            return self.service_action("enable", "--now")
        loaded, _, _ = self.service_state()
        if loaded:
            return self.service_action("start")
        return False, f"{self.settings['service']} isn't installed"

    # ---- status ------------------------------------------------------------
    def read_monitor_status(self) -> dict | None:
        try:
            return json.loads((self.confdir / "monitor-status.json").read_text())
        except (OSError, ValueError):
            return None

    def snapshot(self) -> Snapshot:
        snap = Snapshot()
        config = self.read_config()
        snap.client_found = self.client_found()
        snap.signed_in = self.refresh_token_path.exists()
        snap.sync_dir = self.sync_dir(config)
        snap.service_loaded, snap.service_active, snap.service_enabled = self.service_state()
        snap.monitor = self.read_monitor_status()

        mon = snap.monitor or {}
        process = mon.get("process", {})
        sync = mon.get("sync", {})
        last_cycle = sync.get("last_cycle", {})
        mode = mon.get("mode", {})

        # Running: systemd says so, or the status file is being kept fresh by a
        # monitor we don't manage (started by hand, another unit, etc).
        updated = _parse_iso(mon.get("updated_at"))
        interval = int(mode.get("monitor_interval_seconds") or 300)
        fresh = updated is not None and (datetime.now(timezone.utc) - updated).total_seconds() < 2 * interval + 60
        snap.running = snap.service_active in ("active", "activating", "reloading") or (
            not snap.service_loaded and fresh)

        snap.last_sync = _parse_iso(sync.get("last_successful_sync_at"))
        snap.failures = sum(int(last_cycle.get(k) or 0) for k in
                            ("download_failures", "upload_failures", "recycle_bin_failures"))

        state = (process.get("state") or "").lower()
        reachable = mon.get("conditions", {}).get("onedrive_reachability", "reachable") == "reachable"
        if not snap.running:
            snap.phase = "stopped"
        elif snap.service_active == "activating" or (state and state != "idle") or process.get("current_cycle_started_at"):
            snap.phase = "syncing"
        elif not reachable:
            snap.phase = "offline"
        elif snap.failures or (last_cycle.get("result") not in (None, "", "success")):
            snap.phase = "warning"
        elif mon:
            snap.phase = "idle"
        else:
            snap.phase = "syncing"   # running but no status written yet

        snap.recent = self.recent_activity(key=mon.get("updated_at", ""))
        snap.quota = self.cached_quota()
        return snap

    # ---- recent activity -------------------------------------------------
    _PATTERNS = [
        (re.compile(r"^Downloading file:?\s+(?P<p>.+?)\s+\.\.\.\s*done"), "down"),
        (re.compile(r"^Uploading (?:new |modified |changed )?file:?\s+(?P<p>.+?)\s+\.\.\.\s*done"), "up"),
        # deleted locally, removed online
        (re.compile(r"^Deleting item from Microsoft OneDrive:\s+(?P<p>.+?)\s*$"), "deleted"),
        # deleted online, removed here
        (re.compile(r"^Deleting local (?:file|directory|folder|item):\s+(?P<p>.+?)\s*$"), "deleted"),
        # moved/renamed (online or locally)
        (re.compile(r"^Moving (?P<old>.+?) to (?P<p>.+?)\s*$"), "moved"),
    ]

    @staticmethod
    def _clean(path: str) -> str:
        # New local files are logged as "./name"; strip that so the path
        # is relative to the sync dir like every other entry.
        while path.startswith("./"):
            path = path[2:]
        return path
    _LOGFILE_TS = re.compile(r"^\[(?P<ts>[^\]]+)\]\s*(?P<msg>.*)$")

    def _parse_line(self, msg: str, when: datetime | None) -> FileEvent | None:
        msg = msg.strip()
        for pattern, direction in self._PATTERNS:
            m = pattern.match(msg)
            if m:
                old = self._clean(m.group("old")) if "old" in pattern.groupindex else ""
                return FileEvent(self._clean(m.group("p")), direction, when, old)
        return None

    def _events_from_journal(self) -> list[FileEvent]:
        scope = ["--user"] if self.settings["service_user_scope"] else []
        try:
            res = _run(["journalctl", *scope, "-u", self.settings["service"], "-o", "json",
                        "-n", "4000", "--no-pager"], timeout=20)
        except (OSError, subprocess.SubprocessError):
            return []
        events = []
        for line in res.stdout.splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            msg = entry.get("MESSAGE")
            if not isinstance(msg, str):
                continue
            ts = entry.get("__REALTIME_TIMESTAMP")
            when = datetime.fromtimestamp(int(ts) / 1e6, timezone.utc) if ts else None
            ev = self._parse_line(msg, when)
            if ev:
                events.append(ev)
        return events

    def _events_from_logfile(self) -> list[FileEvent]:
        config = self.read_config()
        if config.get("enable_logging", "false").lower() != "true":
            return []
        log_dir = Path(os.path.expanduser(config.get("log_dir", "/var/log/onedrive")))
        log_file = log_dir / f"{os.environ.get('USER', '')}.onedrive.log"
        try:
            with open(log_file, "rb") as fh:
                fh.seek(0, os.SEEK_END)
                fh.seek(max(0, fh.tell() - 512 * 1024))
                lines = fh.read().decode(errors="replace").splitlines()
        except OSError:
            return []
        events = []
        for line in lines:
            m = self._LOGFILE_TS.match(line)
            when, msg = (None, line)
            if m:
                msg = m.group("msg")
                try:
                    when = datetime.fromisoformat(m.group("ts").replace(" ", "T")).astimezone()
                except ValueError:
                    when = None
            ev = self._parse_line(msg, when)
            if ev:
                events.append(ev)
        return events

    def recent_activity(self, key: str = "") -> list[FileEvent]:
        # Re-read only when the monitor wrote a new status, or every 15 s.
        now = time.monotonic()
        if self._activity_cache and self._activity_cache[0] == key and now - self._last_activity_read < 15:
            return self._activity_cache[1]
        events = self._events_from_journal() or self._events_from_logfile()
        newest: dict[str, FileEvent] = {}
        for ev in events:              # chronological: later entries win
            if ev.old_path:            # the old location no longer exists
                newest.pop(ev.old_path, None)
            newest.pop(ev.path, None)
            newest[ev.path] = ev
        recent = list(reversed(newest.values()))[: int(self.settings["recent_files"])]
        self._activity_cache = (key, recent)
        self._last_activity_read = now
        return recent

    # ---- quota -------------------------------------------------------------
    @property
    def _quota_cache_path(self) -> Path:
        return CACHE_DIR / "quota.json"

    def cached_quota(self) -> Quota | None:
        try:
            data = json.loads(self._quota_cache_path.read_text())
            return Quota(**data)
        except (OSError, ValueError, TypeError):
            return None

    def quota_is_stale(self) -> bool:
        q = self.cached_quota()
        return q is None or time.time() - q.fetched_at > 60 * float(self.settings["quota_max_age_minutes"])

    @staticmethod
    def parse_quota(output: str) -> Quota | None:
        values = {}
        for key in ("Used", "Total", "Remaining"):
            m = re.search(rf"^{key}:\s+.*?\((\d+) bytes\)", output, re.M)
            if m:
                values[key.lower()] = int(m.group(1))
        if "total" not in values:
            return None
        drive = re.search(r"Drive ID:\s*(\S+)", output)
        return Quota(used=values.get("used", 0), total=values["total"],
                     remaining=values.get("remaining", 0),
                     drive_id=drive.group(1) if drive else "", fetched_at=time.time())

    def store_quota(self, quota: Quota) -> None:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        self._quota_cache_path.write_text(json.dumps(quota.__dict__))

    def fetch_quota(self) -> Quota | None:
        try:
            res = _run([*self.base_args(), "--display-quota"], timeout=120)
        except (OSError, subprocess.SubprocessError):
            return None
        quota = self.parse_quota(res.stdout + res.stderr)
        if quota:
            self.store_quota(quota)
        return quota

    # ---- sign out ----------------------------------------------------------
    def sign_out(self) -> tuple[bool, str]:
        loaded, _, _ = self.service_state()
        if loaded and self._manages_unit():
            # Signing in enabled the AppImage's unit; signed out it would only fail at
            # every login, so turn it off as well as stopping it.
            self.service_action("disable", "--now")
        elif loaded:
            self.service_action("stop")
        try:
            res = _run([*self.base_args(), "--logout"], timeout=60)
            output = (res.stdout + res.stderr).strip()
        except (OSError, subprocess.SubprocessError) as exc:
            output = str(exc)
        try:
            self._quota_cache_path.unlink()
        except OSError:
            pass
        if self.refresh_token_path.exists():
            return False, output or "The client did not remove its refresh token."
        return True, output


# --------------------------------------------------------------------------
# Browser sign-in (the client's own loopback flow, paste as fallback)
# --------------------------------------------------------------------------
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_LOOPBACK_WAIT = re.compile(r"Waiting for the Microsoft authorisation response on (http://127\.0\.0\.1:\d+/)")
_PASTE_PROMPT = "Paste redirect URI here"
_AUTH_URL = re.compile(r"(https://\S+/oauth2/v2\.0/authorize\?\S+)")


class AuthSession:
    """Signs in by running `onedrive --display-quota` interactively.

    Since v2.5.12 the client handles browser sign-in itself when it sees a
    desktop session: it listens on http://127.0.0.1:531xx/, opens the
    Microsoft sign-in page with xdg-open (or $BROWSER), catches the redirect
    and redeems the code. We only watch its console output:

      * "Waiting for the Microsoft authorisation response on …"  -> on_browser()
      * "Paste redirect URI here:" (loopback failed/unavailable)  -> on_paste(url)
      * process exit with a refresh_token on disk                 -> on_done(True, …)

    It runs on a pseudo-terminal so output is not block-buffered and a pasted
    address can be written to its stdin. `--display-quota` makes it exit right
    after authenticating, and gives us the quota for free.
    """

    def __init__(self, client: OneDriveClient, on_browser, on_paste, on_done):
        self.client = client
        self.on_browser = on_browser    # on_browser(callback_url: str)
        self.on_paste = on_paste        # on_paste(auth_url: str)
        self.on_done = on_done          # on_done(ok: bool, message: str, quota: Quota | None)
        self.proc: subprocess.Popen | None = None
        self._master: int | None = None
        self.cancelled = False
        self.output: list[str] = []
        self._auth_url = ""
        self._paste_requested = False

    def start(self) -> None:
        import pty
        import tty

        self.client.ensure_config()
        # A monitor process without a token just fails/restarts; stop it while we authenticate.
        loaded, active, _ = self.client.service_state()
        if loaded and active != "inactive":
            self.client.service_action("stop")
        master, slave = pty.openpty()
        tty.setraw(slave)   # no echo, no line-length limit, no \r\n translation
        try:
            self.proc = subprocess.Popen(
                [*self.client.base_args(), "--display-quota"],
                stdin=slave, stdout=slave, stderr=slave,
                start_new_session=True, close_fds=True)
        finally:
            os.close(slave)
        self._master = master
        threading.Thread(target=self._read_output, daemon=True).start()

    def _read_output(self) -> None:
        buffer = ""
        while True:
            try:
                chunk = os.read(self._master, 4096)
            except OSError:          # EIO once the child has exited
                break
            if not chunk:
                break
            buffer += _ANSI.sub("", chunk.decode(errors="replace")).replace("\r", "")
            *lines, buffer = buffer.split("\n")
            for line in lines:
                self._handle_line(line)
            # The paste prompt has no trailing newline.
            # End the line there so later output doesn't get glued onto it.
            if _PASTE_PROMPT in buffer and not self._paste_requested:
                self._paste_requested = True
                self._handle_line(buffer)
                buffer = ""
                self.on_paste(self._auth_url)
        if buffer:
            self._handle_line(buffer)
        code = self.proc.wait() if self.proc else -1
        try:
            os.close(self._master)
        except OSError:
            pass
        self._finish(code)

    def _handle_line(self, line: str) -> None:
        line = line.rstrip()
        self.output.append(line)
        if m := _LOOPBACK_WAIT.search(line):
            self.on_browser(m.group(1))
        elif m := _AUTH_URL.search(line):
            self._auth_url = m.group(1)

    def submit(self, response_url: str) -> None:
        """Answer the paste prompt (fallback flow only)."""
        if self._master is None:
            raise OSError("sign-in is not running")
        os.write(self._master, (response_url.strip() + "\n").encode())

    def cancel(self) -> None:
        self.cancelled = True
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except OSError:
                pass

    def _finish(self, code: int) -> None:
        if self.cancelled:
            return
        ok = code == 0 and self.client.refresh_token_path.exists()
        output = "\n".join(self.output)
        quota = OneDriveClient.parse_quota(output) if ok else None
        if quota:
            self.client.store_quota(quota)
        if ok:
            self.client.enable_sync()
        message = "" if ok else (next((l for l in reversed(self.output) if l.strip()), "")
                                 or f"onedrive exited with code {code}")
        self.on_done(ok, message, quota)


def looks_like_response_url(text: str) -> bool:
    text = text.strip()
    return text.startswith("https://") and ("code=" in text or "error=" in text) and " " not in text
