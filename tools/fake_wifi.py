#!/usr/bin/env python3
"""Dummy Wi-Fi stack for testing castd's real Wi-Fi Direct code without radios.

Run on a private bus that castd uses as its *system* bus
(DBUS_SYSTEM_BUS_ADDRESS). It plays:

* wpa_supplicant (fi.w1.wpa_supplicant1): the global WFDIEs property, one Wi-Fi
  interface with P2P (Ifname, Capabilities, P2PDeviceConfig, WPS ConfigMethods,
  Find/StopFind/RejectPeer/RemoveAllPersistentGroups), a phone as a Peer, and
  the signals castd listens to;
* logind (org.freedesktop.login1): PrepareForSleep;
* a control API (local.castd.FakeWifi) for the test to make things happen:
  PhoneRequest, PhoneWithdraw, PhoneHangup, RadioOff, RadioOn, RestartWpa,
  Sleep, plus NmUp/NmDown used by tools/fake_nmcli (NetworkManager stand-in),
  and Calls (log of everything castd did) / Get (state as JSON).
"""
import json
import sys

from gi.repository import Gio, GLib

WPA, WPA_PATH = "fi.w1.wpa_supplicant1", "/fi/w1/wpa_supplicant1"
IFACE = "fi.w1.wpa_supplicant1.Interface"
P2P = IFACE + ".P2PDevice"
WPS = IFACE + ".WPS"
PEER = "fi.w1.wpa_supplicant1.Peer"
PHONE_MAC = bytes.fromhex("1a37e12e93cd")

XML_ROOT = f"""<node><interface name="{WPA}">
  <property name="Interfaces" type="ao" access="read"/>
  <property name="WFDIEs" type="ay" access="readwrite"/>
  <signal name="InterfaceAdded"><arg type="o"/><arg type="a{{sv}}"/></signal>
  <signal name="InterfaceRemoved"><arg type="o"/></signal>
</interface></node>"""
XML_IFACE = f"""<node>
<interface name="{IFACE}">
  <property name="Ifname" type="s" access="read"/>
  <property name="Capabilities" type="a{{sv}}" access="read"/>
</interface>
<interface name="{P2P}">
  <property name="P2PDeviceConfig" type="a{{sv}}" access="readwrite"/>
  <method name="Find"><arg type="a{{sv}}" direction="in"/></method>
  <method name="StopFind"/>
  <method name="RejectPeer"><arg type="o" direction="in"/></method>
  <method name="RemoveAllPersistentGroups"/>
  <signal name="ProvisionDiscoveryPBCRequest"><arg type="o"/></signal>
  <signal name="GONegotiationRequest"><arg type="o"/><arg type="q"/><arg type="y"/></signal>
  <signal name="GroupStarted"><arg type="a{{sv}}"/></signal>
  <signal name="GroupFinished"><arg type="a{{sv}}"/></signal>
  <signal name="DeviceLost"><arg type="o"/></signal>
  <signal name="FindStopped"/>
</interface>
<interface name="{WPS}">
  <property name="ConfigMethods" type="s" access="readwrite"/>
</interface></node>"""
XML_PEER = f"""<node><interface name="{PEER}">
  <property name="DeviceName" type="s" access="read"/>
  <property name="DeviceAddress" type="ay" access="read"/>
</interface></node>"""
XML_LOGIN = """<node><interface name="org.freedesktop.login1.Manager">
  <signal name="PrepareForSleep"><arg type="b"/></signal>
</interface></node>"""
XML_CTL = """<node><interface name="local.castd.FakeWifi">
  <method name="PhoneRequest"><arg type="s" name="name" direction="in"/></method>
  <method name="PhoneWithdraw"/>
  <method name="PhoneHangup"/>
  <method name="RadioOff"/>
  <method name="RadioOn"/>
  <method name="RestartWpa"/>
  <method name="Sleep"><arg type="b" direction="in"/></method>
  <method name="NmUp"><arg type="b" direction="out"/></method>
  <method name="NmDown"/>
  <method name="Calls"><arg type="as" direction="out"/></method>
  <method name="Get"><arg type="s" direction="out"/></method>
</interface></node>"""


class FakeWifi:
    def __init__(self, conn):
        self.conn = conn
        self.calls = []
        self.wfd_ies = b""
        self.radio = True
        self.iface_n = 0
        self.iface_regs = []
        self.peer_reg = None
        self.peer_name = "Xiaomi 14 Civi"
        self.dev_config = {"DeviceName": GLib.Variant("s", "fedora-wpa")}
        self.config_methods = "display keypad"
        self.group = False
        self.wpa_owner = None
        self.root_reg = None

    # ---- object paths -------------------------------------------------------------
    @property
    def iface_path(self):
        return f"{WPA_PATH}/Interfaces/{self.iface_n}"

    @property
    def peer_path(self):
        return f"{self.iface_path}/Peers/{PHONE_MAC.hex()}"

    def log(self, what):
        self.calls.append(what)
        print("fake-wifi:", what, flush=True)

    # ---- registration -------------------------------------------------------------
    def register_wpa(self):
        self.root_reg = self.conn.register_object(
            WPA_PATH, Gio.DBusNodeInfo.new_for_xml(XML_ROOT).interfaces[0],
            self.on_method, self.get_prop, self.set_prop)
        if self.radio:
            self.add_iface()

    def unregister_wpa(self):
        self.remove_iface(signal=False)
        if self.root_reg:
            self.conn.unregister_object(self.root_reg)
            self.root_reg = None

    def add_iface(self):
        node = Gio.DBusNodeInfo.new_for_xml(XML_IFACE)
        self.iface_regs = [self.conn.register_object(self.iface_path, i, self.on_method,
                                                     self.get_prop, self.set_prop)
                           for i in node.interfaces]
        self.peer_reg = self.conn.register_object(
            self.peer_path, Gio.DBusNodeInfo.new_for_xml(XML_PEER).interfaces[0],
            None, self.get_prop, None)

    def remove_iface(self, signal=True):
        if not self.iface_regs:
            return
        old = self.iface_path
        for r in self.iface_regs + [self.peer_reg]:
            self.conn.unregister_object(r)
        self.iface_regs, self.peer_reg = [], None
        if signal:
            self.emit(WPA_PATH, WPA, "InterfaceRemoved", GLib.Variant("(o)", (old,)))

    def emit(self, path, iface, name, params=None):
        self.conn.emit_signal(None, path, iface, name, params)

    # ---- properties -----------------------------------------------------------------
    def get_prop(self, _c, _s, path, iface, name):
        if iface == WPA:
            if name == "Interfaces":
                return GLib.Variant("ao", [self.iface_path] if self.iface_regs else [])
            return GLib.Variant("ay", self.wfd_ies)
        if iface == IFACE:
            if name == "Ifname":
                return GLib.Variant("s", "wlp3s0")
            return GLib.Variant("a{sv}", {"Modes": GLib.Variant("as", ["infrastructure", "ap", "p2p"])})
        if iface == P2P:
            return GLib.Variant("a{sv}", self.dev_config)
        if iface == WPS:
            return GLib.Variant("s", self.config_methods)
        if iface == PEER:
            if name == "DeviceName":
                return GLib.Variant("s", self.peer_name)
            return GLib.Variant("ay", PHONE_MAC)
        return None

    def set_prop(self, _c, _s, path, iface, name, value):
        if iface == WPA and name == "WFDIEs":
            self.wfd_ies = bytes(value.unpack())
            self.log(f"set WFDIEs {self.wfd_ies.hex() or '(empty)'}")
        elif iface == P2P and name == "P2PDeviceConfig":
            for k in value.keys():
                self.dev_config[k] = value.lookup_value(k, None)
            self.log(f"set P2PDeviceConfig {sorted(value.keys())} "
                     f"name={self.dev_config['DeviceName'].unpack()}")
        elif iface == WPS and name == "ConfigMethods":
            self.config_methods = value.unpack()
            self.log(f"set ConfigMethods {self.config_methods}")
        return True

    # ---- methods (castd's calls, and the test's controls) ----------------------------
    def on_method(self, _c, _sender, path, iface, method, params, inv):
        result = None
        args = params.unpack() if params is not None else ()
        if iface in (P2P, WPA):
            self.log(f"{method}{'' if not args else ' ' + str(args)}")
        elif method == "PhoneRequest":
            self.peer_name = args[0]
            self.emit(self.iface_path, P2P, "ProvisionDiscoveryPBCRequest",
                      GLib.Variant("(o)", (self.peer_path,)))
            self.emit(self.iface_path, P2P, "GONegotiationRequest",
                      GLib.Variant("(oqy)", (self.peer_path, 4, 15)))
        elif method == "PhoneWithdraw":
            self.emit(self.iface_path, P2P, "DeviceLost", GLib.Variant("(o)", (self.peer_path,)))
        elif method == "PhoneHangup":
            self.group_finished()
        elif method == "RadioOff":
            self.radio = False
            self.group = False
            self.remove_iface()
            self.log("radio off")
        elif method == "RadioOn":
            self.radio = True
            self.iface_n += 1   # a new interface object, as after a real radio toggle
            self.add_iface()
            self.emit(WPA_PATH, WPA, "InterfaceAdded",
                      GLib.Variant("(oa{sv})", (self.iface_path, {})))
            self.log(f"radio on ({self.iface_path})")
        elif method == "RestartWpa":
            self.log("wpa_supplicant restarting")
            self.unregister_wpa()
            Gio.bus_unown_name(self.wpa_owner)
            GLib.timeout_add(1000, self.restart_wpa)
        elif method == "Sleep":
            self.emit("/org/freedesktop/login1", "org.freedesktop.login1.Manager",
                      "PrepareForSleep", GLib.Variant("(b)", (args[0],)))
            self.log(f"PrepareForSleep {args[0]}")
        elif method == "NmUp":
            ok = self.radio and bool(self.iface_regs)
            self.log("nmcli up" + ("" if ok else " (no radio)"))
            if ok:
                GLib.timeout_add(200, self.group_started)
            result = GLib.Variant("(b)", (ok,))
        elif method == "NmDown":
            self.log("nmcli down")
            if self.group:
                self.group_finished()
        elif method == "Calls":
            result = GLib.Variant("(as)", (self.calls,))
        elif method == "Get":
            result = GLib.Variant("(s)", (json.dumps({
                "wfd_ies": self.wfd_ies.hex(), "radio": self.radio, "group": self.group,
                "device_name": self.dev_config["DeviceName"].unpack(),
                "config_methods": self.config_methods, "iface": self.iface_path}),))
        inv.return_value(result)

    def group_started(self):
        ip = bytes([127, 0, 0, 1])
        self.group = True
        self.emit(self.iface_path, P2P, "GroupStarted", GLib.Variant("(a{sv})", ({
            "role": GLib.Variant("s", "client"),
            "interface_object": GLib.Variant("o", f"{WPA_PATH}/Interfaces/99"),
            "IpAddr": GLib.Variant("ay", bytes([127, 0, 0, 1])),
            "IpAddrMask": GLib.Variant("ay", bytes([255, 0, 0, 0])),
            "IpAddrGo": GLib.Variant("ay", ip)},)))
        self.log("GroupStarted")
        return False

    def group_finished(self):
        self.group = False
        self.emit(self.iface_path, P2P, "GroupFinished", GLib.Variant("(a{sv})", ({},)))
        self.log("GroupFinished")
        # NetworkManager clears the WFD IEs a moment after its connection ends
        GLib.timeout_add(300, self.nm_clears_ies)

    def nm_clears_ies(self):
        self.wfd_ies = b""
        self.log("NM cleared WFDIEs")
        return False

    def restart_wpa(self):
        self.wpa_owner = Gio.bus_own_name_on_connection(self.conn, WPA, 0, None, None)
        self.register_wpa()
        self.log("wpa_supplicant back")
        return False


def main():
    conn = Gio.bus_get_sync(Gio.BusType.SYSTEM)  # the private bus, via DBUS_SYSTEM_BUS_ADDRESS
    fw = FakeWifi(conn)
    fw.register_wpa()
    conn.register_object("/org/freedesktop/login1",
                         Gio.DBusNodeInfo.new_for_xml(XML_LOGIN).interfaces[0], None, None, None)
    conn.register_object("/local/castd/FakeWifi",
                         Gio.DBusNodeInfo.new_for_xml(XML_CTL).interfaces[0],
                         fw.on_method, None, None)
    fw.wpa_owner = Gio.bus_own_name_on_connection(conn, WPA, 0, None, None)
    Gio.bus_own_name_on_connection(conn, "org.freedesktop.login1", 0, None, None)
    Gio.bus_own_name_on_connection(conn, "local.castd.FakeWifi", 0, None, None)
    print("fake-wifi: ready", flush=True)
    GLib.MainLoop().run()


if __name__ == "__main__":
    sys.exit(main())
