"""Minimal StatusNotifierItem (system tray icon) using only Gio D-Bus.

Works with any StatusNotifierWatcher host: KDE, the GNOME "AppIndicator and
KStatusNotifierItem Support" extension, waybar, etc. A left click calls
`on_activate`. No context menu is exported; everything lives in the window.
"""

from __future__ import annotations

import os

from gi.repository import Gio, GLib

WATCHER_NAME = "org.kde.StatusNotifierWatcher"
WATCHER_PATH = "/StatusNotifierWatcher"
ITEM_PATH = "/StatusNotifierItem"

_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <method name="Activate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="SecondaryActivate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="ContextMenu"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="Scroll"><arg name="delta" type="i" direction="in"/><arg name="orientation" type="s" direction="in"/></method>
    <signal name="NewIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewTitle"/>
    <signal name="NewStatus"><arg name="status" type="s"/></signal>
  </interface>
</node>
"""


class TrayIcon:
    def __init__(self, app_id: str, on_activate):
        self.app_id = app_id
        self.on_activate = on_activate
        self.icon_name = "weather-overcast-symbolic"
        self.tooltip = "OneDrive"
        self.status = "Active"
        self.registered = False          # True while a tray host knows about us
        self._conn: Gio.DBusConnection | None = None
        self._bus_name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"
        self._node = Gio.DBusNodeInfo.new_for_xml(_XML)
        self.on_registered_changed = None

        Gio.bus_own_name(Gio.BusType.SESSION, self._bus_name, Gio.BusNameOwnerFlags.NONE,
                         self._on_bus_acquired, None, None)

    # ---- D-Bus plumbing ----------------------------------------------------
    def _on_bus_acquired(self, conn, _name):
        self._conn = conn
        conn.register_object(ITEM_PATH, self._node.interfaces[0],
                             self._on_method_call, self._on_get_property, None)
        Gio.bus_watch_name_on_connection(conn, WATCHER_NAME, Gio.BusNameWatcherFlags.NONE,
                                         self._on_watcher_appeared, self._on_watcher_vanished)

    def _on_watcher_appeared(self, conn, _name, _owner):
        conn.call(WATCHER_NAME, WATCHER_PATH, WATCHER_NAME, "RegisterStatusNotifierItem",
                  GLib.Variant("(s)", (self._bus_name,)), None, Gio.DBusCallFlags.NONE, -1,
                  None, self._on_register_done)

    def _on_register_done(self, conn, result):
        try:
            conn.call_finish(result)
            self._set_registered(True)
        except GLib.Error:
            self._set_registered(False)

    def _on_watcher_vanished(self, _conn, _name):
        self._set_registered(False)

    def _set_registered(self, value: bool):
        if self.registered != value:
            self.registered = value
            if self.on_registered_changed:
                self.on_registered_changed(value)

    def _on_method_call(self, _conn, _sender, _path, _iface, method, _params, invocation):
        if method in ("Activate", "SecondaryActivate", "ContextMenu"):
            GLib.idle_add(self.on_activate)
        invocation.return_value(None)

    def _on_get_property(self, _conn, _sender, _path, _iface, prop):
        values = {
            "Category": GLib.Variant("s", "ApplicationStatus"),
            "Id": GLib.Variant("s", self.app_id),
            "Title": GLib.Variant("s", "OneDrive"),
            "Status": GLib.Variant("s", self.status),
            "IconName": GLib.Variant("s", self.icon_name),
            "IconThemePath": GLib.Variant("s", ""),
            "ToolTip": GLib.Variant("(sa(iiay)ss)", (self.icon_name, [], "OneDrive", self.tooltip)),
            "ItemIsMenu": GLib.Variant("b", False),
            "Menu": GLib.Variant("o", "/NO_DBUSMENU"),
        }
        return values.get(prop)

    def _emit(self, signal: str, params=None):
        if self._conn:
            self._conn.emit_signal(None, ITEM_PATH, "org.kde.StatusNotifierItem", signal, params)

    # ---- public API ------------------------------------------------------
    def update(self, icon_name: str, tooltip: str, attention: bool = False):
        status = "NeedsAttention" if attention else "Active"
        if icon_name != self.icon_name:
            self.icon_name = icon_name
            self._emit("NewIcon")
        if tooltip != self.tooltip:
            self.tooltip = tooltip
            self._emit("NewToolTip")
        if status != self.status:
            self.status = status
            self._emit("NewStatus", GLib.Variant("(s)", (status,)))
