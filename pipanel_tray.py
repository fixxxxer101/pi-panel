"""Pi Panel's system tray icon — a StatusNotifierItem on the
session D-Bus, the protocol the Pi desktop's panel bar speaks.

Why it exists (Clint, 2026-11-29): the dashboard window can be
parked on a screen that isn't visible — an SPI touchscreen
reports itself present even when physically removed, so the
window can sit on a ghost — and a tray icon is the handle that
is always on the visible desktop: its menu carries the same
Panel screen selection as Pi Panel Config (Touchscreen / HDMI /
Both), the Movable and Always on Top toggles, and Quit Pi
Panel, so the panel can be rescued or closed without ever
seeing its window.

Everything here is best-effort and isolated: it runs a GLib
main loop in a daemon thread inside the dashboard process, and
any failure — no python3-gi, no session bus, no tray host
watching — simply means no icon. The dashboard is never
affected. Actions go through callbacks supplied by the
dashboard (the selection is written to the shared config,
which the dashboard picks up within seconds; Quit sets a flag
the dashboard's own loop honours).
"""

import threading

# Menu item ids.
_ID_TOUCH, _ID_HDMI, _ID_BOTH = 1, 2, 3
_ID_SEP1, _ID_MOV, _ID_TOP, _ID_SEP2 = 4, 5, 6, 7
_ID_CONFIG, _ID_RESTART, _ID_QUIT = 8, 9, 10
_ID_TO_ACTION = {_ID_CONFIG: "config", _ID_RESTART: "restart",
                 _ID_QUIT: "quit"}
_ID_TO_SCREEN = {_ID_TOUCH: "touchscreen", _ID_HDMI: "hdmi",
                 _ID_BOTH: "both"}
_ID_TO_TOGGLE = {_ID_MOV: "movable", _ID_TOP: "always_on_top"}

_ITEM_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <method name="Activate"><arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/></method>
    <method name="SecondaryActivate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/></method>
    <method name="ContextMenu"><arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/></method>
    <method name="Scroll"><arg name="delta" type="i" direction="in"/>
      <arg name="orientation" type="s" direction="in"/></method>
    <signal name="NewIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus"><arg name="status" type="s"/></signal>
  </interface>
</node>
"""

_MENU_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg name="parentId" type="i" direction="in"/>
      <arg name="recursionDepth" type="i" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="revision" type="u" direction="out"/>
      <arg name="layout" type="(ia{sv}av)" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="properties" type="a(ia{sv})" direction="out"/>
    </method>
    <method name="Event">
      <arg name="id" type="i" direction="in"/>
      <arg name="eventId" type="s" direction="in"/>
      <arg name="data" type="v" direction="in"/>
      <arg name="timestamp" type="u" direction="in"/>
    </method>
    <method name="AboutToShow">
      <arg name="id" type="i" direction="in"/>
      <arg name="needUpdate" type="b" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated">
      <arg name="updatedProps" type="a(ia{sv})"/>
      <arg name="removedProps" type="a(i as)"/>
    </signal>
    <signal name="LayoutUpdated">
      <arg name="revision" type="u"/><arg name="parent" type="i"/>
    </signal>
  </interface>
</node>
"""


def icon_pixmaps(sizes=(22, 24, 32, 48)):
    """(size, size, ARGB bytes) tuples: a little accent-blue
    screen with a pale display and a stand, drawn per-pixel —
    no icon file or theme dependency."""
    out = []
    for s in sizes:
        px = bytearray()
        r_out = max(2, s // 6)
        for y in range(s):
            for x in range(s):
                # rounded-rect test for the screen body
                dx = max(r_out - x, 0, x - (s - 1 - r_out))
                dy = max(r_out - y, 0, y - (s - 1 - r_out))
                inside = dx * dx + dy * dy <= r_out * r_out
                a, r, g, b = 0, 0, 0, 0
                if inside:
                    a, r, g, b = 255, 0x4D, 0xA3, 0xFF
                    ix0, ix1 = s * 0.22, s * 0.78
                    iy0, iy1 = s * 0.22, s * 0.66
                    if ix0 <= x < ix1 and iy0 <= y < iy1:
                        a, r, g, b = 255, 0xD6, 0xE9, 0xFF
                    if s * 0.42 <= x < s * 0.58 \
                            and s * 0.72 <= y < s * 0.80:
                        a, r, g, b = 255, 0xD6, 0xE9, 0xFF
                px += bytes((a, r, g, b))
        out.append((s, s, bytes(px)))
    return out


def menu_entries(state):
    """The menu as data: (id, label, kind, toggle_state).
    kind is "screen", "toggle:<pref key>", "separator" or
    "action"; state carries the live prefs. Pure — testable
    without a bus."""
    def scr(item_id, label, value):
        return (item_id, label, "screen",
                1 if state.get("screen") == value else 0)

    def tog(item_id, label, key):
        return (item_id, label, "toggle:" + key,
                1 if state.get(key) else 0)
    return [
        scr(_ID_TOUCH, "Show on Touchscreen", "touchscreen"),
        scr(_ID_HDMI, "Show on HDMI", "hdmi"),
        scr(_ID_BOTH, "Both screens (auto)", "both"),
        (_ID_SEP1, "", "separator", 0),
        tog(_ID_MOV, "Movable", "movable"),
        tog(_ID_TOP, "Always on Top", "always_on_top"),
        (_ID_SEP2, "", "separator", 0),
        (_ID_CONFIG, "Open Pi Panel Config", "action", 0),
        (_ID_RESTART, "Restart Pi Panel", "action", 0),
        (_ID_QUIT, "Quit Pi Panel", "action", 0),
    ]


class _Tray:
    def __init__(self, Gio, GLib, on_pref, on_action, get_pref):
        self.Gio = Gio
        self.GLib = GLib
        self.on_pref = on_pref
        self.on_action = on_action
        self.get_pref = get_pref
        self.revision = 1

    def _state(self):
        return {"screen": self.get_pref("screen"),
                "movable": self.get_pref("movable"),
                "always_on_top": self.get_pref("always_on_top")}

    # -- dbusmenu ------------------------------------------------
    def _node(self, entry):
        GLib = self.GLib
        item_id, label, kind, state = entry
        props = {}
        if kind == "separator":
            props["type"] = GLib.Variant("s", "separator")
        else:
            props["label"] = GLib.Variant("s", label)
            props["enabled"] = GLib.Variant("b", True)
            props["visible"] = GLib.Variant("b", True)
            if kind == "screen":
                props["toggle-type"] = GLib.Variant("s", "radio")
                props["toggle-state"] = GLib.Variant("i", state)
            elif kind.startswith("toggle:"):
                props["toggle-type"] = GLib.Variant("s", "checkmark")
                props["toggle-state"] = GLib.Variant("i", state)
        return GLib.Variant("(ia{sv}av)", (item_id, props, []))

    def menu_method(self, conn, sender, path, iface, method,
                    params, invocation):
        GLib = self.GLib
        args = params.unpack()
        if method == "GetLayout":
            kids = [self._node(e)
                    for e in menu_entries(self._state())]
            root = GLib.Variant("(ia{sv}av)", (0, {}, kids))
            invocation.return_value(
                GLib.Variant("(u(ia{sv}av))", (self.revision, root)))
        elif method == "GetGroupProperties":
            props = []
            want = set(args[0])
            for e in menu_entries(self._state()):
                if e[0] in want:
                    node = self._node(e).unpack()
                    props.append((node[0], node[1]))
            invocation.return_value(
                GLib.Variant("(a(ia{sv}))", (props,)))
        elif method == "Event":
            item_id, event = args[0], args[1]
            if event == "clicked":
                changed = False
                if item_id in _ID_TO_SCREEN:
                    self.on_pref("screen", _ID_TO_SCREEN[item_id])
                    changed = True
                elif item_id in _ID_TO_TOGGLE:
                    key = _ID_TO_TOGGLE[item_id]
                    self.on_pref(key, not self.get_pref(key))
                    changed = True
                elif item_id in _ID_TO_ACTION:
                    self.on_action(_ID_TO_ACTION[item_id])
                if changed:
                    self.revision += 1
                    conn.emit_signal(
                        None, "/MenuBar", "com.canonical.dbusmenu",
                        "LayoutUpdated",
                        GLib.Variant("(ui)", (self.revision, 0)))
            invocation.return_value(None)
        elif method == "AboutToShow":
            invocation.return_value(GLib.Variant("(b)", (True,)))
        else:
            invocation.return_error_literal(
                self.Gio.dbus_error_quark(), 0, "unknown method")

    def menu_property(self, conn, sender, path, iface, prop):
        GLib = self.GLib
        return {"Version": GLib.Variant("u", 3),
                "TextDirection": GLib.Variant("s", "ltr"),
                "Status": GLib.Variant("s", "normal"),
                "IconThemePath": GLib.Variant("as", [])}[prop]

    # -- status notifier item -------------------------------------
    def item_method(self, conn, sender, path, iface, method,
                    params, invocation):
        invocation.return_value(None)   # Activate & friends: no-op

    def item_property(self, conn, sender, path, iface, prop):
        GLib = self.GLib
        vals = {
            "Category": GLib.Variant("s", "ApplicationStatus"),
            "Id": GLib.Variant("s", "pi-panel"),
            "Title": GLib.Variant("s", "Pi Panel"),
            "Status": GLib.Variant("s", "Active"),
            "WindowId": GLib.Variant("i", 0),
            "IconName": GLib.Variant("s", ""),
            "IconPixmap": GLib.Variant("a(iiay)", icon_pixmaps()),
            "ToolTip": GLib.Variant("(sa(iiay)ss)",
                                    ("", [], "Pi Panel",
                                     "Pi Panel dashboard")),
            "Menu": GLib.Variant("o", "/MenuBar"),
            "ItemIsMenu": GLib.Variant("b", True),
        }
        return vals[prop]

    # -- lifecycle --------------------------------------------------
    def run(self, log):
        Gio, GLib = self.Gio, self.GLib
        try:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except Exception as e:
            log("tray: no session bus (%r) — no tray icon" % e)
            return
        node = Gio.DBusNodeInfo.new_for_xml(_ITEM_XML)
        menu_node = Gio.DBusNodeInfo.new_for_xml(_MENU_XML)
        bus.register_object("/StatusNotifierItem",
                            node.interfaces[0],
                            self.item_method, self.item_property,
                            None)
        bus.register_object("/MenuBar", menu_node.interfaces[0],
                            self.menu_method, self.menu_property,
                            None)
        import os
        name = "org.kde.StatusNotifierItem-%d-1" % os.getpid()
        Gio.bus_own_name_on_connection(bus, name, 0, None, None)
        try:
            bus.call_sync(
                "org.kde.StatusNotifierWatcher",
                "/StatusNotifierWatcher",
                "org.kde.StatusNotifierWatcher",
                "RegisterStatusNotifierItem",
                GLib.Variant("(s)", (name,)),
                None, Gio.DBusCallFlags.NONE, 3000, None)
        except Exception as e:
            log("tray: no tray host watching (%r) — no tray icon"
                % e)
            return
        log("tray icon registered")
        GLib.MainLoop().run()


def start(on_pref, on_action, get_pref, log=lambda msg: None):
    """Start the tray in a daemon thread. Returns the thread, or
    None when python3-gi is unavailable. Never raises.
    on_pref(key, value) writes a panel pref; on_action(name)
    receives "config" / "restart" / "quit"; get_pref(key)
    reads a live pref for the menu's ticks."""
    try:
        from gi.repository import Gio, GLib
    except Exception as e:
        log("tray: python3-gi unavailable (%r) — no tray icon" % e)
        return None
    tray = _Tray(Gio, GLib, on_pref, on_action, get_pref)
    t = threading.Thread(target=tray.run, args=(log,),
                         name="pi-panel-tray", daemon=True)
    t.start()
    return t
