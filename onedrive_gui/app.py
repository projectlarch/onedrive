"""GTK4 / libadwaita front-end for the abraunegg/onedrive client."""

from __future__ import annotations

import sys
import threading
from datetime import datetime, timezone

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk  # noqa: E402

from .backend import AuthSession, OneDriveClient, Snapshot, looks_like_response_url  # noqa: E402
from .tray import TrayIcon  # noqa: E402

APP_ID = "org.larchos.OneDrive"
POLL_SECONDS = 3
WEB_URL = "https://onedrive.live.com/"

CSS = """
.status-badge { border-radius: 999px; min-width: 32px; min-height: 32px; }
.status-ok      { background: alpha(@success_color, 0.15); color: @success_color; }
.status-busy    { background: alpha(@accent_bg_color, 0.15); color: @accent_color; }
.status-warn    { background: alpha(@warning_color, 0.18); color: @warning_color; }
.status-off     { background: alpha(@window_fg_color, 0.08); color: alpha(@window_fg_color, 0.6); }
.file-badge     { border-radius: 8px; min-width: 32px; min-height: 32px;
                  background: alpha(@accent_bg_color, 0.12); color: @accent_color; }
.dir-up   { color: @accent_color; font-weight: 600; }
.dir-down { color: @success_color; font-weight: 600; }
.dir-del  { color: @error_color; font-weight: 600; }
.storage-bar trough { min-height: 4px; }
.storage-bar block.filled { min-height: 4px; }
.bottom-bar { padding: 8px 12px; }
"""


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def relative_time(when: datetime | None) -> str:
    if when is None:
        return "unknown"
    seconds = (datetime.now(timezone.utc) - when).total_seconds()
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    if seconds < 2 * 86400:
        return "yesterday"
    return when.astimezone().strftime("%b %-d")


def badge(icon_name: str, css: str) -> Gtk.Image:
    """A symbolic icon centred on a tinted, rounded background."""
    return Gtk.Image(icon_name=icon_name, valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER,
                     css_classes=[css])


def format_bytes(n: int) -> str:
    """Binary units with Microsoft-style labels (5368709120 -> "5 GB")."""
    for unit in ("bytes", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            break
        n /= 1024
    if unit == "bytes":
        return f"{int(n)} bytes"
    return f"{n:.1f}".rstrip("0").rstrip(".") + f" {unit}"


def run_async(func, callback=None):
    """Run func() in a thread, deliver the result to callback on the main loop."""
    def worker():
        result = func()
        if callback:
            GLib.idle_add(lambda: (callback(result), False)[1])
    threading.Thread(target=worker, daemon=True).start()


# --------------------------------------------------------------------------
# Main window
# --------------------------------------------------------------------------
class OneDriveWindow(Adw.ApplicationWindow):
    def __init__(self, app: "OneDriveApp"):
        super().__init__(application=app, title="OneDrive", default_width=380, default_height=560)
        self.app = app
        self.client = app.client
        self.auth: AuthSession | None = None
        self.auth_url = ""
        self.snapshot: Snapshot | None = None
        self.busy = False      # service start/restart in progress

        self.toasts = Adw.ToastOverlay()
        self.set_content(self.toasts)
        self.toolbar = Adw.ToolbarView()
        self.toasts.set_child(self.toolbar)

        self._build_header()
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.toolbar.set_content(self.stack)
        self.stack.add_named(self._build_loading(), "loading")
        self.stack.add_named(self._build_signed_out(), "signed-out")
        self.stack.add_named(self._build_signed_in(), "signed-in")
        self._build_bottom_bar()
        self._show_page("loading")

        self.connect("close-request", self._on_close_request)
        self.connect("notify::is-active", self._on_active_changed)

    # ---- construction ----------------------------------------------------
    def _build_header(self):
        self.header = Adw.HeaderBar()
        self.toolbar.add_top_bar(self.header)

        self.sync_stack = Gtk.Stack()
        sync_btn = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Sync Now")
        sync_btn.connect("clicked", lambda *_: self.sync_now())
        self.sync_stack.add_named(sync_btn, "button")
        self.sync_stack.add_named(Adw.Spinner(width_request=16, height_request=16, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER), "spinner")
        self.header.pack_start(self.sync_stack)

        self.menu_btn = Gtk.MenuButton(tooltip_text="Account & Options", css_classes=["circular", "flat"])
        self.menu_btn.set_child(Adw.Avatar(size=24, show_initials=False))
        self.header.pack_end(self.menu_btn)
        self.menu_model = Gio.Menu()
        self.menu_btn.set_menu_model(self.menu_model)

    def _rebuild_menu(self, snap: Snapshot):
        self.menu_model.remove_all()
        account = Gio.Menu()
        label = "Microsoft OneDrive"
        if snap.quota and snap.quota.drive_id:
            label = f"Drive {snap.quota.drive_id}"
        account.append(label, "win.noop")
        self.menu_model.append_section(None, account)

        places = Gio.Menu()
        places.append("Open OneDrive Folder", "win.open-folder")
        places.append("Open in Browser", "win.open-web")
        self.menu_model.append_section(None, places)

        service = Gio.Menu()
        if snap.service_loaded:
            if snap.running:
                service.append("Pause Syncing", "win.pause")
            else:
                service.append("Resume Syncing", "win.resume")
            service.append("Start Syncing at Login", "win.autostart")
        service.append("Refresh Storage Info", "win.refresh-quota")
        self.menu_model.append_section(None, service)

        end = Gio.Menu()
        end.append("Sign Out…", "win.sign-out")
        end.append("Quit", "app.quit")
        self.menu_model.append_section(None, end)

    def _build_loading(self):
        box = Gtk.Box(valign=Gtk.Align.CENTER, halign=Gtk.Align.CENTER)
        box.append(Adw.Spinner(width_request=32, height_request=32))
        return box

    def _build_signed_out(self):
        page = Adw.StatusPage(icon_name="weather-overcast-symbolic", title="Connect to OneDrive",
                              description="Sign in using your web browser to sync files with this computer.")
        page.add_css_class("compact")
        self.signin_stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE,
                                      vhomogeneous=False, interpolate_size=True)
        page.set_child(self.signin_stack)

        # prompt
        prompt = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, halign=Gtk.Align.CENTER)
        self.signin_btn = Gtk.Button(css_classes=["pill", "suggested-action"])
        content = Adw.ButtonContent(label="Sign in with Browser", icon_name="adw-external-link-symbolic")
        self.signin_btn.set_child(content)
        self.signin_btn.connect("clicked", lambda *_: self.start_sign_in())
        prompt.append(self.signin_btn)
        self.client_missing_label = Gtk.Label(
            wrap=True, justify=Gtk.Justification.CENTER, max_width_chars=34, visible=False,
            css_classes=["error", "caption"],
            label="The onedrive client was not found on PATH. Install abraunegg/onedrive, "
                  "or set \"onedrive_command\" in ~/.config/onedrive-gui/settings.json.")
        prompt.append(self.client_missing_label)
        self.signin_stack.add_named(prompt, "prompt")

        # starting (waiting for the client to emit the URL)
        starting = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, halign=Gtk.Align.CENTER)
        starting.append(Adw.Spinner(width_request=24, height_request=24))
        starting.append(Gtk.Label(label="Starting sign-in…", css_classes=["dim-label"]))
        self.signin_stack.add_named(starting, "starting")

        # browser: the client is listening on 127.0.0.1 for Microsoft's redirect
        browser = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, halign=Gtk.Align.CENTER)
        head = Gtk.Box(spacing=10, halign=Gtk.Align.CENTER)
        head.append(Adw.Spinner())
        head.append(Gtk.Label(label="Waiting for browser authentication…", css_classes=["heading"]))
        browser.append(head)
        browser.append(Gtk.Label(
            wrap=True, justify=Gtk.Justification.CENTER, max_width_chars=36, css_classes=["dim-label"],
            label="Complete sign-in in the browser tab that just opened."))
        cancel_browser = Gtk.Button(label="Cancel", css_classes=["pill"], halign=Gtk.Align.CENTER)
        cancel_browser.connect("clicked", lambda *_: self.cancel_sign_in())
        browser.append(cancel_browser)
        self.signin_stack.add_named(browser, "browser")

        # paste: fallback when the client could not use its local listener
        waiting = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        head = Gtk.Box(spacing=10, halign=Gtk.Align.CENTER)
        head.append(Adw.Spinner())
        head.append(Gtk.Label(label="Waiting for browser sign-in…", css_classes=["heading"]))
        waiting.append(head)
        waiting.append(Gtk.Label(
            wrap=True, justify=Gtk.Justification.CENTER, max_width_chars=36, css_classes=["dim-label"],
            label="After signing in, your browser shows a blank page. "
                  "Copy that page's address and paste it here."))
        self.response_entry = Gtk.Entry(placeholder_text="https://login.microsoftonline.com/…")
        self.response_entry.connect("activate", lambda *_: self.submit_response())
        self.response_entry.connect("changed", self._on_response_changed)
        waiting.append(self.response_entry)
        self.finish_btn = Gtk.Button(label="Finish Sign-in", sensitive=False,
                                     css_classes=["pill", "suggested-action"], halign=Gtk.Align.CENTER)
        self.finish_btn.connect("clicked", lambda *_: self.submit_response())
        waiting.append(self.finish_btn)
        actions = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER)
        reopen = Gtk.Button(label="Open Link Again", css_classes=["flat"])
        reopen.connect("clicked", lambda *_: self._launch_uri(self.auth_url))
        copy = Gtk.Button(label="Copy Link", css_classes=["flat"])
        copy.connect("clicked", lambda *_: (self.get_clipboard().set(self.auth_url),
                                            self.toast("Sign-in link copied")))
        cancel = Gtk.Button(label="Cancel", css_classes=["flat"])
        cancel.connect("clicked", lambda *_: self.cancel_sign_in())
        for b in (reopen, copy, cancel):
            actions.append(b)
        waiting.append(actions)
        self.signin_stack.add_named(waiting, "paste")

        # completing
        completing = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, halign=Gtk.Align.CENTER)
        completing.append(Adw.Spinner(width_request=24, height_request=24))
        completing.append(Gtk.Label(label="Finishing sign-in…", css_classes=["dim-label"]))
        self.signin_stack.add_named(completing, "completing")
        return page

    def _build_signed_in(self):
        scroller = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        clamp = Adw.Clamp(maximum_size=520, margin_top=12, margin_bottom=12, margin_start=12, margin_end=12)
        scroller.set_child(clamp)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        clamp.set_child(box)

        # status row
        status_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list"])
        self.status_row = Adw.ActionRow(title="Up to date", subtitle="")
        self.status_badge_stack = Gtk.Stack(valign=Gtk.Align.CENTER)
        self.status_badge = self.status_image = badge("object-select-symbolic", "status-badge")
        self.status_badge_stack.add_named(self.status_badge, "icon")
        spinner = Adw.Spinner(css_classes=["status-badge", "status-busy"])
        self.status_badge_stack.add_named(spinner, "spinner")
        self.status_row.add_prefix(self.status_badge_stack)
        self.status_action = Gtk.Button(valign=Gtk.Align.CENTER, css_classes=["pill", "suggested-action"],
                                        visible=False)
        self.status_action.connect("clicked", lambda *_: self.sync_now())
        self.status_row.add_suffix(self.status_action)
        status_list.append(self.status_row)
        box.append(status_list)

        # recent files
        self.recent_group = Adw.PreferencesGroup(title="Recently Synced")
        self.recent_list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list"])
        self.recent_list.set_placeholder(Adw.ActionRow(title="No recent file activity", sensitive=False))
        self.recent_group.add(self.recent_list)
        box.append(self.recent_group)
        self._recent_key = None
        return scroller

    def _build_bottom_bar(self):
        bar = Gtk.Box(spacing=12, css_classes=["bottom-bar"])
        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True, valign=Gtk.Align.CENTER)
        self.storage_label = Gtk.Label(label="Storage: checking…", xalign=0, css_classes=["caption", "dim-label"])
        self.storage_bar = Gtk.LevelBar(min_value=0, max_value=1, css_classes=["storage-bar"])
        self.storage_bar.remove_offset_value(Gtk.LEVEL_BAR_OFFSET_LOW)
        self.storage_bar.remove_offset_value(Gtk.LEVEL_BAR_OFFSET_HIGH)
        self.storage_bar.remove_offset_value(Gtk.LEVEL_BAR_OFFSET_FULL)
        col.append(self.storage_label)
        col.append(self.storage_bar)
        bar.append(col)
        folder = Gtk.Button(icon_name="folder-symbolic", tooltip_text="Open OneDrive Folder",
                            valign=Gtk.Align.CENTER)
        folder.connect("clicked", lambda *_: self.open_folder())
        bar.append(folder)
        self.bottom_bar = bar
        self.toolbar.add_bottom_bar(bar)
        self.toolbar.set_bottom_bar_style(Adw.ToolbarStyle.RAISED_BORDER)

    def install_actions(self):
        def add(name, cb):
            action = Gio.SimpleAction(name=name)
            action.connect("activate", lambda *_: cb())
            self.add_action(action)
        add("noop", lambda: None)
        add("open-folder", self.open_folder)
        add("open-web", lambda: self._launch_uri(WEB_URL))
        add("pause", lambda: self._service("stop", "Syncing paused"))
        add("resume", lambda: self._service("start", "Syncing resumed"))
        add("refresh-quota", self.refresh_quota)
        add("sign-out", self.confirm_sign_out)
        self.autostart_action = Gio.SimpleAction.new_stateful("autostart", None, GLib.Variant("b", False))
        self.autostart_action.connect("activate", self._toggle_autostart)
        self.add_action(self.autostart_action)

    # ---- page / state handling ------------------------------------------
    def _show_page(self, name: str):
        self.stack.set_visible_child_name(name)
        signed_in = name == "signed-in"
        self.toolbar.set_reveal_bottom_bars(signed_in)
        self.sync_stack.set_visible(signed_in)
        self.menu_btn.set_visible(signed_in)

    def apply_snapshot(self, snap: Snapshot):
        self.snapshot = snap
        if self.auth is not None:
            return   # don't disturb an in-progress sign-in
        if not snap.signed_in:
            self._show_page("signed-out")
            self.signin_stack.set_visible_child_name("prompt")
            self.signin_btn.set_sensitive(snap.client_found)
            self.client_missing_label.set_visible(not snap.client_found)
            return
        self._show_page("signed-in")
        self._rebuild_menu(snap)
        self.autostart_action.set_state(GLib.Variant("b", snap.service_enabled))
        self._update_status(snap)
        self._update_recent(snap)
        self._update_storage(snap)

    def _update_status(self, snap: Snapshot):
        last = f"Last synced {relative_time(snap.last_sync)}" if snap.last_sync else "Not synced yet"
        syncing = snap.phase == "syncing" or self.busy
        self.sync_stack.set_visible_child_name("spinner" if syncing else "button")
        self.status_badge_stack.set_visible_child_name("spinner" if syncing else "icon")
        for css in ("status-ok", "status-busy", "status-warn", "status-off"):
            self.status_badge.remove_css_class(css)
        self.status_action.set_visible(False)

        if syncing:
            title, subtitle = "Syncing…", last
        elif snap.phase == "stopped":
            title = "Syncing is paused" if snap.service_loaded else "Not running"
            subtitle = last if snap.service_loaded else f"No {self.client.settings['service']} found"
            self.status_image.set_from_icon_name("media-playback-pause-symbolic")
            self.status_badge.add_css_class("status-off")
            if snap.service_loaded:
                self.status_action.set_label("Resume")
                self.status_action.set_visible(True)
        elif snap.phase == "offline":
            title, subtitle = "Offline", f"OneDrive can't be reached · {last}"
            self.status_image.set_from_icon_name("network-offline-symbolic")
            self.status_badge.add_css_class("status-warn")
        elif snap.phase == "warning":
            n = snap.failures
            title = f"{n} item{'s' if n != 1 else ''} couldn't sync" if n else "Last sync had problems"
            subtitle = last
            self.status_image.set_from_icon_name("dialog-warning-symbolic")
            self.status_badge.add_css_class("status-warn")
        else:
            title, subtitle = "Up to date", last
            self.status_image.set_from_icon_name("object-select-symbolic")
            self.status_badge.add_css_class("status-ok")
        self.status_row.set_title(title)
        self.status_row.set_subtitle(subtitle)

        # tray
        icon = {"syncing": "emblem-synchronizing-symbolic", "warning": "dialog-warning-symbolic",
                "offline": "network-offline-symbolic", "stopped": "media-playback-pause-symbolic"
                }.get("syncing" if syncing else snap.phase, "weather-overcast-symbolic")
        self.app.tray.update(icon, f"{title} — {subtitle}", attention=snap.phase == "warning")

    def _update_recent(self, snap: Snapshot):
        # rows show relative times, so include the minute in the key
        key = ([(e.path, e.direction, e.when) for e in snap.recent], datetime.now().strftime("%H%M"))
        if key == self._recent_key:
            return
        self._recent_key = key
        self.recent_list.remove_all()
        labels = {"up": ("↑ Uploaded", "dir-up"), "down": ("↓ Downloaded", "dir-down"),
                  "deleted": ("✕ Deleted", "dir-del"), "moved": ("→ Moved", "dir-up")}
        for ev in snap.recent:
            name = ev.path.rsplit("/", 1)[-1]
            folder = ev.path.rsplit("/", 1)[0] if "/" in ev.path else ""
            row = Adw.ActionRow(title=GLib.markup_escape_text(name), activatable=ev.direction != "deleted",
                                title_lines=1, subtitle_lines=1)
            text, css = labels[ev.direction]
            where = f" · {GLib.markup_escape_text(folder)}" if folder else ""
            row.set_subtitle(f"{text} · {relative_time(ev.when)}{where}")
            content_type, _ = Gio.content_type_guess(name, None)
            file_badge = badge("", "file-badge")
            file_badge.set_from_gicon(Gio.content_type_get_symbolic_icon(content_type))
            row.add_prefix(file_badge)

            local = snap.sync_dir / ev.path
            if ev.direction != "deleted":
                try:
                    size = format_bytes(local.stat().st_size)
                except OSError:
                    size = ""
                if size:
                    row.add_suffix(Gtk.Label(label=size, css_classes=["caption", "dim-label", "numeric"]))
                row.add_suffix(Gtk.Image(icon_name="go-next-symbolic", css_classes=["dim-label"]))
                row.connect("activated", lambda _r, p=local: self.reveal(p))
            self.recent_list.append(row)

    def _update_storage(self, snap: Snapshot):
        q = snap.quota
        if q is None or not q.total:
            self.storage_label.set_label("Storage: unknown")
            self.storage_bar.set_value(0)
        else:
            self.storage_label.set_label(f"{format_bytes(q.used)} of {format_bytes(q.total)} used")
            self.storage_bar.set_value(min(1.0, q.used / q.total))
        if snap.signed_in and snap.client_found and self.client.quota_is_stale():
            self.refresh_quota(silent=True)

    # ---- actions ---------------------------------------------------------
    def toast(self, text: str):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=3))

    def _launch_uri(self, uri: str):
        if uri:
            Gtk.UriLauncher.new(uri).launch(self, None, None)

    def open_folder(self):
        path = self.snapshot.sync_dir if self.snapshot else self.client.sync_dir()
        Gtk.FileLauncher.new(Gio.File.new_for_path(str(path))).launch(self, None, None)

    def reveal(self, path):
        if not path.exists():
            self.toast("That file is no longer on this computer")
            return
        Gtk.FileLauncher.new(Gio.File.new_for_path(str(path))).open_containing_folder(self, None, None)

    def _service(self, action: str, done_message: str):
        self.busy = True
        if self.snapshot:
            self._update_status(self.snapshot)

        def finished(result):
            ok, message = result
            self.busy = False
            self.toast(done_message if ok else f"Couldn't {action} sync: {message}")
            self.app.refresh()
        run_async(lambda: self.client.service_action(action), finished)

    def sync_now(self):
        snap = self.snapshot
        if snap and not snap.service_loaded:
            self.toast(f"{self.client.settings['service']} isn't installed")
            return
        if snap and snap.running:
            # A restart makes the monitor run a full sync cycle immediately.
            self._service("restart", "Sync started")
        else:
            self._service("start", "Syncing resumed")

    def _toggle_autostart(self, action, _param):
        enable = not action.get_state().get_boolean()

        def finished(result):
            ok, message = result
            if ok:
                action.set_state(GLib.Variant("b", enable))
                self.toast("Sync will start at login" if enable else "Sync won't start at login")
            else:
                self.toast(message or "Couldn't change the login setting")
        run_async(lambda: self.client.service_action("enable" if enable else "disable"), finished)

    def refresh_quota(self, silent: bool = False):
        if getattr(self, "_quota_running", False):
            return
        self._quota_running = True

        def finished(quota):
            self._quota_running = False
            if quota is None:
                if not silent:
                    self.toast("Couldn't read storage info")
                # back off so a failing call isn't retried every poll
                self._quota_failed_at = GLib.get_monotonic_time()
                return
            if self.snapshot:
                self.snapshot.quota = quota
                self._update_storage(self.snapshot)
                self._rebuild_menu(self.snapshot)
        if silent and GLib.get_monotonic_time() - getattr(self, "_quota_failed_at", -10**12) < 600 * 10**6:
            self._quota_running = False
            return
        run_async(self.client.fetch_quota, finished)

    # ---- sign in / out ---------------------------------------------------
    def start_sign_in(self):
        self.response_entry.set_text("")
        self.signin_stack.set_visible_child_name("starting")
        self.auth = AuthSession(
            self.client,
            on_browser=lambda url: GLib.idle_add(self._on_auth_browser, url),
            on_paste=lambda url: GLib.idle_add(self._on_auth_paste, url),
            on_done=lambda ok, msg, q: GLib.idle_add(self._on_auth_done, ok, msg),
        )
        try:
            self.auth.start()
        except OSError as exc:
            self.auth = None
            self.signin_stack.set_visible_child_name("prompt")
            self.toast(f"Couldn't start onedrive: {exc}")

    def _on_auth_browser(self, _callback_url: str):
        # The client opened the browser itself and is waiting on its local listener.
        if self.auth:
            self.signin_stack.set_visible_child_name("browser")
            self.toast("Opened Microsoft sign-in in your browser")
        return False

    def _on_auth_paste(self, url: str):
        # Local listener unavailable or timed out: fall back to pasting the address.
        if not self.auth:
            return False
        self.auth_url = url
        self.signin_stack.set_visible_child_name("paste")
        if url:
            self._launch_uri(url)
        self.toast("Paste the address of the page you land on after signing in")
        return False

    def _on_response_changed(self, entry):
        self.finish_btn.set_sensitive(looks_like_response_url(entry.get_text()))

    def _on_active_changed(self, *_):
        # Coming back from the browser: pick the redirect URL off the clipboard.
        if not (self.is_active() and self.auth and self.signin_stack.get_visible_child_name() == "paste"):
            return
        if self.response_entry.get_text():
            return

        def got_text(clipboard, result):
            try:
                text = clipboard.read_text_finish(result) or ""
            except GLib.Error:
                return
            if looks_like_response_url(text) and "oauth2/nativeclient" in text:
                self.response_entry.set_text(text.strip())
                self.toast("Pasted sign-in address from clipboard")
        self.get_clipboard().read_text_async(None, got_text)

    def submit_response(self):
        text = self.response_entry.get_text().strip()
        if not (self.auth and looks_like_response_url(text)):
            return
        try:
            self.auth.submit(text)
        except OSError as exc:
            self.toast(f"Couldn't hand the address to onedrive: {exc}")
            return
        self.signin_stack.set_visible_child_name("completing")

    def cancel_sign_in(self):
        if self.auth:
            self.auth.cancel()
        self.auth = None
        self.signin_stack.set_visible_child_name("prompt")
        self.toast("Sign-in cancelled")

    def _on_auth_done(self, ok: bool, message: str):
        self.auth = None
        if ok:
            self.toast("Connected to OneDrive")
        else:
            self.signin_stack.set_visible_child_name("prompt")
            self.toast(f"Sign-in failed: {message}")
        self.app.refresh()
        return False

    def confirm_sign_out(self):
        dialog = Adw.AlertDialog(
            heading="Sign out of OneDrive?",
            body="Syncing stops and the saved sign-in is removed. Files already in your "
                 "OneDrive folder stay on this computer.")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("sign-out", "Sign Out")
        dialog.set_response_appearance("sign-out", Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response("cancel")

        def on_response(_d, response):
            if response != "sign-out":
                return

            def finished(result):
                ok, message = result
                self.toast("Signed out" if ok else f"Sign-out failed: {message}")
                self.app.refresh()
            run_async(self.client.sign_out, finished)
        dialog.connect("response", on_response)
        dialog.present(self)

    # ---- window behaviour -------------------------------------------------
    def _on_close_request(self, *_):
        if self.app.tray.registered:
            self.set_visible(False)       # keep running in the tray
            return True
        if self.auth:
            self.auth.cancel()
        self.app.quit()
        return False


# --------------------------------------------------------------------------
# Application
# --------------------------------------------------------------------------
class OneDriveApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.DEFAULT_FLAGS)
        self.client = OneDriveClient()
        self.window: OneDriveWindow | None = None
        self.start_hidden = False
        self._refreshing = False
        self.add_main_option("hidden", 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             "Start in the tray without showing the window", None)
        self.connect("handle-local-options", self._on_local_options)

    def _on_local_options(self, _app, options):
        self.start_hidden = options.contains("hidden")
        return -1

    def do_startup(self):
        Adw.Application.do_startup(self)
        provider = Gtk.CssProvider()
        provider.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), provider,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        quit_action = Gio.SimpleAction(name="quit")
        quit_action.connect("activate", lambda *_: self.quit())
        self.add_action(quit_action)
        self.set_accels_for_action("app.quit", ["<Control>q"])
        self.set_accels_for_action("window.close", ["<Control>w", "Escape"])

        self.tray = TrayIcon(APP_ID, self.toggle_window)
        self.window = OneDriveWindow(self)
        self.window.install_actions()
        self.hold()   # keep running while hidden in the tray; released on quit
        GLib.timeout_add_seconds(POLL_SECONDS, self._tick)
        self.refresh()
        # AppImage: keep the sync unit pointing at this AppImage, and restart the sync
        # if the AppImage was updated since it started. No-op otherwise.
        run_async(self.client.ensure_service_unit, lambda _result: self.refresh())

    def do_activate(self):
        if self.start_hidden:
            self.start_hidden = False
            # Only stay hidden if a tray icon is going to appear.
            GLib.timeout_add(1500, lambda: (None if self.tray.registered else self.window.present(), False)[1])
            return
        self.window.present()

    def toggle_window(self):
        if self.window.get_visible() and self.window.is_active():
            self.window.set_visible(False)
        else:
            self.window.present()
        return False

    def _tick(self):
        if self.window and (self.window.get_visible() or self.tray.registered):
            self.refresh()
        if self.window and not self.window.get_visible() and not self.tray.registered:
            self.quit()     # window closed and no tray to bring it back
            return False
        return True

    def refresh(self):
        if self._refreshing:
            return
        self._refreshing = True

        def done(snap):
            self._refreshing = False
            self.window.apply_snapshot(snap)
        run_async(self.client.snapshot, done)


def main(argv=None) -> int:
    app = OneDriveApp()
    return app.run(argv if argv is not None else sys.argv)
