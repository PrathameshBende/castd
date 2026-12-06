#!/usr/bin/env python3
"""Fake org.gnome.SessionManager for castd's e2e test: records Inhibit/Uninhibit
calls (what GNOME uses to keep the screen on and the PC awake) to stdout.
Only runs on the test's private session bus (refuses without CASTD_E2E=1)."""
import os
import sys

from gi.repository import Gio, GLib

if os.environ.get("CASTD_E2E") != "1":
    sys.exit("fake session manager: only for castd's e2e test")

XML = """<node><interface name="org.gnome.SessionManager">
  <method name="Inhibit"><arg type="s" direction="in"/><arg type="u" direction="in"/>
    <arg type="s" direction="in"/><arg type="u" direction="in"/><arg type="u" direction="out"/></method>
  <method name="Uninhibit"><arg type="u" direction="in"/></method>
  <method name="IsInhibited"><arg type="u" direction="in"/><arg type="b" direction="out"/></method>
  <property name="InhibitedActions" type="u" access="read"/>
</interface></node>"""
inhibitors = {}
next_cookie = [1]


def flags_now():
    f = 0
    for v in inhibitors.values():
        f |= v
    return f


def on_call(_conn, _sender, _path, _iface, method, params, inv):
    if method == "Inhibit":
        app, _xid, reason, flags = params.unpack()
        cookie = next_cookie[0]
        next_cookie[0] += 1
        inhibitors[cookie] = flags
        print(f"Inhibit app={app} flags={flags} reason={reason!r} cookie={cookie}", flush=True)
        inv.return_value(GLib.Variant("(u)", (cookie,)))
    elif method == "Uninhibit":
        cookie = params.unpack()[0]
        inhibitors.pop(cookie, None)
        print(f"Uninhibit cookie={cookie}", flush=True)
        inv.return_value(None)
    elif method == "IsInhibited":
        inv.return_value(GLib.Variant("(b)", (bool(flags_now() & params.unpack()[0]),)))


def on_get(*_a):
    return GLib.Variant("u", flags_now())


def on_bus(conn, _name):
    node = Gio.DBusNodeInfo.new_for_xml(XML)
    conn.register_object("/org/gnome/SessionManager", node.interfaces[0], on_call, on_get, None)


Gio.bus_own_name(Gio.BusType.SESSION, "org.gnome.SessionManager", Gio.BusNameOwnerFlags.NONE,
                 on_bus, lambda *a: print("ready", flush=True),
                 lambda *a: sys.exit("could not own org.gnome.SessionManager"))
GLib.MainLoop().run()
