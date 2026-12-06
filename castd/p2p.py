"""Wi-Fi Direct side of castd: advertise as a Miracast sink and accept phones.

Two system services are involved, and both are needed:

* wpa_supplicant (system D-Bus, fi.w1.wpa_supplicant1) for what NetworkManager
  can't do: advertising the Wi-Fi Display IEs, the device name and type,
  push-button pairing, staying discoverable, and the pairing events.
* NetworkManager for owning the connection. NM calls wpa_supplicant
  RemoveInterface on any Wi-Fi Direct group it didn't start (~1 ms after it
  forms, even for "unmanaged" devices). So when a phone asks to connect we
  point an in-memory wifi-p2p connection at it and let NM bring it up. NM
  then keeps the group alive and configures the IP address.

Everything runs on the GLib main loop; callbacks fire on that loop.
"""
import socket

from gi.repository import Gio, GLib

from . import netutil, wfd

WPA = "fi.w1.wpa_supplicant1"
WPA_PATH = "/fi/w1/wpa_supplicant1"
IFACE = "fi.w1.wpa_supplicant1.Interface"
P2P = "fi.w1.wpa_supplicant1.Interface.P2PDevice"
WPS = "fi.w1.wpa_supplicant1.Interface.WPS"
PEER = "fi.w1.wpa_supplicant1.Peer"
PROPS = "org.freedesktop.DBus.Properties"

NM_CONNECTION = "castd-p2p"
PBC = 4  # WPS device password id for push-button


class P2PError(Exception):
    pass


class P2PController:
    """Advertise as a sink, report connection requests, hand over connected links.

    on_request(peer_path, peer_name)        a phone wants to connect; call
                                            accept() or reject()
    on_connected(ifname, source_ip, name)   group is up and has an address
    on_disconnected(reason)                 group went away
    on_request_cancelled(name)              the phone gave up before we answered
    on_lost(reason)                         Wi-Fi went away (radio off, sleep,
                                            wpa_supplicant restart); call start()
                                            again later
    """

    def __init__(self, device_name, on_request, on_connected, on_disconnected, log=print,
                 on_request_cancelled=None, on_lost=None):
        self.on_lost = on_lost or (lambda reason: None)
        self.wpa_subscription = None
        self.wpa_watch = None
        self.device_name = device_name
        self.on_request = on_request
        self.on_request_cancelled = on_request_cancelled or (lambda name: None)
        self.on_connected = on_connected
        self.on_disconnected = on_disconnected
        self.log = log

        self.bus = None
        self.iface_path = None
        self.ifname = None
        self.nm_device = None
        self.subscription = None
        self.discoverable = False
        self.pending_peer = None      # peer we're waiting on (request shown or connecting)
        self.connecting = False
        self.group = None             # dict: path, ifname, source_ip, name
        self.saved = {}

    # ---- D-Bus helpers ---------------------------------------------------------
    def _call(self, path, iface, method, args=None, reply=None, timeout=10000):
        return self.bus.call_sync(WPA, path, iface, method, args,
                                  GLib.VariantType(reply) if reply else None,
                                  Gio.DBusCallFlags.NONE, timeout, None)

    def _get(self, path, iface, prop):
        return self._call(path, PROPS, "Get", GLib.Variant("(ss)", (iface, prop)),
                          "(v)").unpack()[0]

    def _set(self, path, iface, prop, variant):
        self._call(path, PROPS, "Set", GLib.Variant("(ssv)", (iface, prop, variant)))

    def peer_name(self, peer_path):
        try:
            return self._get(peer_path, PEER, "DeviceName") or "Unknown device"
        except GLib.Error:
            return "Unknown device"

    def peer_mac(self, peer_path):
        return ":".join(f"{b:02x}" for b in self._get(peer_path, PEER, "DeviceAddress"))

    # ---- lifecycle ---------------------------------------------------------------
    def start(self):
        self.bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        try:
            paths = self._get(WPA_PATH, WPA, "Interfaces")
        except GLib.Error as e:
            if "AccessDenied" in e.message or "not allowed" in e.message.lower():
                raise P2PError(
                    "No permission to talk to wpa_supplicant. Run setup.sh (installs the "
                    "castd D-Bus policy for your user).")
            raise P2PError(f"wpa_supplicant not reachable: {e.message}")
        self.iface_path, self.ifname = self._pick_interface(paths)
        self.nm_device = f"p2p-dev-{self.ifname}"
        self._check_nm_device()
        self._create_nm_connection()
        self._configure_wpa()
        self.subscription = self.bus.signal_subscribe(
            WPA, P2P, None, self.iface_path, None, Gio.DBusSignalFlags.NONE, self._on_signal)
        # Wi-Fi off / suspend: NM has wpa_supplicant drop the interface.
        self.wpa_subscription = self.bus.signal_subscribe(
            WPA, WPA, "InterfaceRemoved", WPA_PATH, None, Gio.DBusSignalFlags.NONE,
            lambda *a: self._on_interface_removed(a[5].unpack()[0]))
        self.wpa_watch = Gio.bus_watch_name_on_connection(
            self.bus, WPA, Gio.BusNameWatcherFlags.NONE, None,
            lambda *_: self._lost("wpa_supplicant stopped"))
        self.watchdog = GLib.timeout_add_seconds(3, self._ensure_ies)
        self.log(f"p2p: ready on {self.ifname} as '{self.device_name}'")

    def _unsubscribe(self):
        if getattr(self, "watchdog", None):
            GLib.source_remove(self.watchdog)
            self.watchdog = None
        for attr in ("subscription", "wpa_subscription"):
            if getattr(self, attr) is not None:
                self.bus.signal_unsubscribe(getattr(self, attr))
                setattr(self, attr, None)
        if self.wpa_watch is not None:
            Gio.bus_unwatch_name(self.wpa_watch)
            self.wpa_watch = None

    def _on_interface_removed(self, path):
        if path == self.iface_path:
            self._lost("Wi-Fi was turned off")

    def _lost(self, reason):
        """Our wpa_supplicant interface is gone: nothing to restore, just report it."""
        if not self.iface_path:
            return
        self.log(f"p2p: lost Wi-Fi Direct: {reason}")
        self._unsubscribe()
        self.iface_path = None
        self.group, self.connecting, self.pending_peer = None, False, None
        self.on_lost(reason)

    def stop(self):
        self.discoverable = False
        self._unsubscribe()
        self._nmcli_sync("connection", "down", NM_CONNECTION)
        self._nmcli_sync("connection", "delete", NM_CONNECTION)
        if not self.iface_path:
            return
        for action in (
            lambda: self._call(self.iface_path, P2P, "StopFind"),
            lambda: self._set(WPA_PATH, WPA, "WFDIEs", GLib.Variant("ay", b"")),
            lambda: self._set(self.iface_path, WPS, "ConfigMethods",
                              GLib.Variant("s", self.saved.get("methods", ""))),
            lambda: self._set(self.iface_path, P2P, "P2PDeviceConfig", GLib.Variant(
                "a{sv}", {"DeviceName": GLib.Variant("s", self.saved.get("name", ""))})),
        ):
            try:
                action()
            except GLib.Error:
                pass
        self.log("p2p: stopped, wpa_supplicant settings restored")

    def _pick_interface(self, paths):
        candidates = []
        for p in paths:
            name = self._get(p, IFACE, "Ifname")
            if name.startswith("p2p-"):
                continue
            modes = self._get(p, IFACE, "Capabilities").get("Modes", [])
            candidates.append((("p2p" not in modes), p, name))
        if not candidates:
            raise P2PError("No Wi-Fi interface in wpa_supplicant. Is Wi-Fi on? "
                           "(nmcli radio wifi on)")
        candidates.sort()
        if candidates[0][0]:
            raise P2PError(f"{candidates[0][2]} doesn't support Wi-Fi Direct (P2P).")
        return candidates[0][1], candidates[0][2]

    def _check_nm_device(self):
        state = self._nmcli_sync("-g", "GENERAL.STATE", "device", "show", self.nm_device)
        if state is None:
            raise P2PError(f"NetworkManager has no {self.nm_device} device.")
        if "unavailable" in state:
            raise P2PError(f"NetworkManager reports {self.nm_device} as unavailable. "
                           "Reset Wi-Fi: nmcli radio wifi off && sleep 2 && nmcli radio wifi on")

    def _create_nm_connection(self):
        self._nmcli_sync("connection", "delete", NM_CONNECTION)
        out = self._nmcli_sync(
            "connection", "add", "save", "no", "type", "wifi-p2p",
            "con-name", NM_CONNECTION, "ifname", self.nm_device,
            "wifi-p2p.peer", "00:00:00:00:00:00",
            "wifi-p2p.wfd-ies", wfd.device_info_ie().hex(),
            "wifi-p2p.wps-method", "pbc",
            "connection.autoconnect", "no",
            "ipv4.method", "auto", "ipv6.method", "disabled")
        if out is None:
            raise P2PError("Could not create the NetworkManager wifi-p2p connection.")

    def _configure_wpa(self):
        self._apply_ies()
        cfg = self._get(self.iface_path, P2P, "P2PDeviceConfig")
        self.saved["name"] = cfg.get("DeviceName", "")
        self._set(self.iface_path, P2P, "P2PDeviceConfig", GLib.Variant("a{sv}", {
            "DeviceName": GLib.Variant("s", self.device_name),
            "PrimaryDeviceType": GLib.Variant("ay", wfd.PRIMARY_DEVICE_TYPE),
        }))
        # Push-button pairing, like a TV: phones then don't ask the user for a PIN.
        self.saved["methods"] = self._get(self.iface_path, WPS, "ConfigMethods")
        self._set(self.iface_path, WPS, "ConfigMethods",
                  GLib.Variant("s", "virtual_push_button physical_push_button"))
        try:  # stale persistent groups make phones send invitations we don't serve
            self._call(self.iface_path, P2P, "RemoveAllPersistentGroups")
        except GLib.Error:
            pass

    def _apply_ies(self):
        self._set(WPA_PATH, WPA, "WFDIEs", GLib.Variant("ay", wfd.device_info_ie()))

    def _ensure_ies(self):
        """Keep the Wi-Fi Display advertisement in place. NetworkManager clears it
        when it tears down its wifi-p2p connection, a moment after GroupFinished,
        and phones only list devices that advertise WFD. Runs every few seconds."""
        if self.discoverable and not self.group and not self.connecting:
            try:
                if bytes(self._get(WPA_PATH, WPA, "WFDIEs")) != wfd.device_info_ie():
                    self._apply_ies()
                    self.log("p2p: Wi-Fi Display advertisement was cleared; restored it")
                    self._find()
            except GLib.Error as e:
                self.log(f"p2p: could not check the advertisement: {e.message}")
        return True

    def set_device_name(self, name):
        self.device_name = name
        if self.iface_path:
            self._set(self.iface_path, P2P, "P2PDeviceConfig",
                      GLib.Variant("a{sv}", {"DeviceName": GLib.Variant("s", name)}))

    # ---- discoverability ---------------------------------------------------------
    def set_discoverable(self, on):
        self.discoverable = on
        if on:
            self._find()
        else:
            try:
                self._call(self.iface_path, P2P, "StopFind")
            except GLib.Error:
                pass

    def _find(self):
        if not self.discoverable or self.group or self.connecting:
            return False
        try:
            self._call(self.iface_path, P2P, "Find", GLib.Variant("(a{sv})", ({},)))
        except GLib.Error as e:
            self.log(f"p2p: find failed: {e.message}")
        return False

    # ---- connection control ------------------------------------------------------
    def accept(self, peer_path):
        if self.connecting or self.group:
            return
        self.connecting = True
        self.pending_peer = peer_path
        try:
            mac = self.peer_mac(peer_path)
        except GLib.Error:
            self._connect_failed("the phone went away")
            return
        self._nmcli_sync("connection", "modify", NM_CONNECTION, "wifi-p2p.peer", mac)
        self.log(f"p2p: connecting to {self.peer_name(peer_path)} ({mac})")
        self._nmcli_async(["--wait", "40", "connection", "up", NM_CONNECTION],
                          self._on_nm_up_done)

    def _on_nm_up_done(self, ok, output):
        if not ok and self.connecting and not self.group:
            self._connect_failed(output.strip().splitlines()[-1] if output.strip() else "failed")

    def _connect_failed(self, why):
        self.log(f"p2p: connection failed: {why}")
        self.connecting = False
        self.pending_peer = None
        self.on_disconnected(f"connection failed: {why}")
        GLib.timeout_add_seconds(1, self._find)

    def reject(self, peer_path):
        self.pending_peer = None
        try:
            self._call(self.iface_path, P2P, "RejectPeer", GLib.Variant("(o)", (peer_path,)))
        except GLib.Error:
            pass

    def disconnect(self):
        """End the current session (or connection attempt)."""
        self._nmcli_async(["connection", "down", NM_CONNECTION], lambda ok, out: None)

    # ---- wpa_supplicant events -----------------------------------------------------
    def _on_signal(self, _conn, _sender, _path, _iface, member, params):
        p = params.unpack() if params is not None else ()
        if member in ("ProvisionDiscoveryPBCRequest", "GONegotiationRequest"):
            peer = p[0]
            if member == "GONegotiationRequest" and p[1] != PBC:
                self.log(f"p2p: {self.peer_name(peer)} asked for PIN pairing (id {p[1]}); "
                         "only push-button is supported")
                return
            if self.group or self.connecting or self.pending_peer == peer:
                return  # phones resend requests while waiting; one prompt is enough
            self.pending_peer = peer
            self.on_request(peer, self.peer_name(peer))
        elif member == "GroupStarted":
            self._group_started(p[0])
        elif member == "GroupFinished":
            self._group_finished()
        elif member == "FindStopped":
            GLib.timeout_add_seconds(1, self._find)
        elif member in ("GONegotiationFailure", "GroupFormationFailure", "WpsFailed"):
            if self.connecting:
                self._connect_failed(member)
        elif member in ("DeviceLost", "ProvisionDiscoveryFailure"):
            # The phone stopped asking (user cancelled, or it gave up waiting)
            # while our prompt was still open.
            peer = p[0]
            if peer == self.pending_peer and not (self.connecting or self.group):
                self.pending_peer = None
                self.log(f"p2p: the phone withdrew its request ({member})")
                self.on_request_cancelled(peer)

    def _group_started(self, info):
        if info.get("role") != "client":
            self.log("p2p: the phone made us group owner; not supported yet, disconnecting")
            self.disconnect()
            return
        ips = {k: socket.inet_ntoa(bytes(info[k])) for k in ("IpAddr", "IpAddrGo")
               if len(info.get(k, b"")) == 4}
        name = self.peer_name(self.pending_peer) if self.pending_peer else "Phone"
        self.group = {"path": info.get("interface_object"), "name": name,
                      "source_ip": ips.get("IpAddrGo"), "ifname": None}
        self.log(f"p2p: group up with {name}"
                 + (f", our address {ips['IpAddr']}" if "IpAddr" in ips else ""))
        self._wait_for_address(0)

    def _wait_for_address(self, tries):
        """Poll (on the main loop) until NM has put an IPv4 address on the group link."""
        if not self.group:
            return False
        if not self.group["ifname"]:
            self.group["ifname"] = netutil.newest_p2p_interface(self.ifname)
        ifname = self.group["ifname"]
        addr = netutil.iface_ipv4(ifname) if ifname else None
        if addr:
            source = self.group["source_ip"] or netutil.gateway_of(ifname) or "192.168.49.1"
            self.group["source_ip"] = source
            self.connecting = False
            self.log(f"p2p: {ifname} has {addr}; source at {source}")
            self.on_connected(ifname, source, self.group["name"])
            return False
        if tries >= 40:  # 10 s
            self.log("p2p: no IP address on the group link; giving up")
            self.disconnect()
            return False
        GLib.timeout_add(250, self._wait_for_address, tries + 1)
        return False

    def _group_finished(self):
        had_group = self.group is not None
        self.group = None
        self.connecting = False
        self.pending_peer = None
        try:  # NM clears the WFD IEs when its connection ends; put ours back
            self._apply_ies()
        except GLib.Error:
            pass
        if had_group:
            self.on_disconnected("the phone disconnected")
        GLib.timeout_add_seconds(1, self._find)

    # ---- nmcli -----------------------------------------------------------------------
    def _nmcli_sync(self, *args):
        """Run nmcli and return stdout, or None on failure."""
        try:
            proc = Gio.Subprocess.new(["nmcli", *args],
                                      Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_MERGE)
            ok, out, _ = proc.communicate_utf8(None, None)
        except GLib.Error:
            return None
        return out if ok and proc.get_successful() else None

    def _nmcli_async(self, args, done):
        proc = Gio.Subprocess.new(["nmcli", *args],
                                  Gio.SubprocessFlags.STDOUT_PIPE | Gio.SubprocessFlags.STDERR_MERGE)

        def finish(p, res):
            try:
                _, out, _ = p.communicate_utf8_finish(res)
            except GLib.Error as e:
                out = e.message
            done(p.get_successful(), out or "")
        proc.communicate_utf8_async(None, None, finish)
