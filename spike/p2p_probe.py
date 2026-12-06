#!/usr/bin/env python3
"""castd feasibility spike: advertise this PC as a Miracast (Wi-Fi Display) sink.

Talks to wpa_supplicant over the system D-Bus (needs root):
  1. sets the Wi-Fi Display information elements (WFD IEs) so we look like a display,
  2. sets the Wi-Fi Direct device name and type,
  3. stays discoverable (P2P Find) and logs every event,
  4. with --accept, answers a phone's connection request (push-button) and
     reports whether a Wi-Fi Direct group forms.

  5. with --mirror, also gets an IP on the group link (DHCP), does the Miracast
     RTSP handshake and plays the phone's screen with GStreamer.

Run:  sudo python3 spike/p2p_probe.py [--accept | --mirror] [--name NAME]
Stop with Ctrl+C; settings are restored on exit.
"""
import argparse
import signal
import socket
import struct
import os
import subprocess
import sys
import threading
import time

from gi.repository import Gio, GLib

BUS_NAME = "fi.w1.wpa_supplicant1"
ROOT_PATH = "/fi/w1/wpa_supplicant1"
IFACE = "fi.w1.wpa_supplicant1.Interface"
P2P = "fi.w1.wpa_supplicant1.Interface.P2PDevice"
PEER = "fi.w1.wpa_supplicant1.Peer"
WPS = "fi.w1.wpa_supplicant1.Interface.WPS"
PROPS = "org.freedesktop.DBus.Properties"

RTSP_PORT = 7236  # Miracast session-management (RTSP) port

# NetworkManager removes any Wi-Fi Direct group it didn't start itself (it calls
# wpa_supplicant RemoveInterface ~1 ms after GroupStarted, even for "unmanaged"
# devices). So we let NM make the connection: an in-memory (never saved to disk)
# wifi-p2p connection we point at the phone when it asks to connect.
NM_CON = "castd-p2p"
NM_CONF = "/run/NetworkManager/conf.d/90-castd-p2p.conf"  # from an earlier spike; removed


def wfd_device_info_subelement(port=RTSP_PORT, throughput_mbps=50):
    """WFD subelement 0 (Device Information): id(1) len(2) info(2) port(2) tput(2)."""
    info = 0x0001       # bits 1:0 = 01 -> primary sink
    info |= 0x0010      # bits 5:4 = 01 -> available for a WFD session
    return struct.pack(">BHHHH", 0x00, 6, info, port, throughput_mbps)


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


class Probe:
    def __init__(self, name, accept, mirror=False, debug=False):
        self.debug = debug
        self.monitors = []
        self.saved_debug = None
        self.name = name
        self.accept = accept or mirror
        self.mirror = mirror
        self.group_path = None
        self.sink = None
        self.bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        self.iface_path = None
        self.saved_cfg = None
        self.saved_methods = None
        self.pins = {}  # peer path -> PIN wpa_supplicant generated for us to "display"
        self.connecting = False
        self.loop = GLib.MainLoop()

    # ---- D-Bus helpers -------------------------------------------------
    def call(self, path, iface, method, args=None, reply=None):
        return self.bus.call_sync(
            BUS_NAME, path, iface, method, args,
            GLib.VariantType(reply) if reply else None,
            Gio.DBusCallFlags.NONE, 10000, None)

    def get(self, path, iface, prop):
        return self.call(path, PROPS, "Get", GLib.Variant("(ss)", (iface, prop)),
                         "(v)").unpack()[0]

    def set(self, path, iface, prop, variant):
        self.call(path, PROPS, "Set", GLib.Variant("(ssv)", (iface, prop, variant)))

    def peer_desc(self, path):
        try:
            name = self.get(path, PEER, "DeviceName")
            addr = ":".join(f"{b:02x}" for b in self.get(path, PEER, "DeviceAddress"))
            return f"'{name}' ({addr})"
        except GLib.Error:
            return path

    # ---- setup -----------------------------------------------------------
    def pick_interface(self):
        paths = self.get(ROOT_PATH, BUS_NAME, "Interfaces")
        names = {p: self.get(p, IFACE, "Ifname") for p in paths}
        log(f"wpa_supplicant interfaces: {', '.join(names.values()) or 'none'}")
        if not names:
            sys.exit("No Wi-Fi interface in wpa_supplicant. Is Wi-Fi on?  nmcli radio wifi on")
        # NetworkManager uses the dedicated P2P device (p2p-dev-<if>); prefer it.
        for p, n in names.items():
            if n.startswith("p2p-dev-"):
                return p, n
        return next(iter(names.items()))

    def setup(self):
        if self.debug:
            self.start_debug()
        if self.mirror:  # warm root's GStreamer plugin registry now, not mid-handshake
            import wfd_sink
            log(f"video decoder: {wfd_sink.player_cmd()[wfd_sink.player_cmd().index('h264parse') + 2]}")
        self.iface_path, ifname = self.pick_interface()
        log(f"using {ifname} for Wi-Fi Direct")
        self.nm_prepare(ifname)

        ies = wfd_device_info_subelement()
        self.set(ROOT_PATH, BUS_NAME, "WFDIEs", GLib.Variant("ay", ies))
        log(f"WFD IEs set: {ies.hex()}  (primary sink, available, RTSP port {RTSP_PORT})")

        # Drop stale groups from earlier runs so phones negotiate from scratch.
        for p in self.get(ROOT_PATH, BUS_NAME, "Interfaces"):
            try:
                if self.get(p, IFACE, "Ifname").startswith("p2p-") and p != self.iface_path:
                    self.call(p, P2P, "Disconnect")
                    log("removed a leftover Wi-Fi Direct group")
            except GLib.Error:
                pass
        for n in os.listdir("/sys/class/net"):  # kernel leftovers from crashed runs
            if n.startswith("p2p-") and not n.startswith("p2p-dev-"):
                with open(f"/sys/class/net/{n}/operstate") as f:
                    if f.read().strip() == "down":
                        subprocess.run(["iw", "dev", n, "del"], check=False)
                        log(f"deleted stale interface {n}")
        try:
            self.call(self.iface_path, P2P, "RemoveAllPersistentGroups")
        except GLib.Error:
            pass

        self.saved_cfg = self.get(self.iface_path, P2P, "P2PDeviceConfig")
        cfg = {
            "DeviceName": GLib.Variant("s", self.name),
            # category 7 (Displays), WFA OUI 0050F204, subcategory 1 (Television)
            "PrimaryDeviceType": GLib.Variant("ay", bytes.fromhex("00070050f2040001")),
        }
        self.set(self.iface_path, P2P, "P2PDeviceConfig", GLib.Variant("a{sv}", cfg))
        log(f"Wi-Fi Direct name: '{self.name}'")

        # Ask phones for push-button pairing (no PIN typing), like a TV does.
        try:
            self.saved_methods = self.get(self.iface_path, WPS, "ConfigMethods")
            self.set(self.iface_path, WPS, "ConfigMethods",
                     GLib.Variant("s", "virtual_push_button physical_push_button"))
            log(f"pairing methods: push-button (was '{self.saved_methods}')")
        except GLib.Error as e:
            log(f"could not set pairing methods: {e.message}")

        self.bus.signal_subscribe(BUS_NAME, P2P, None, self.iface_path, None,
                                  Gio.DBusSignalFlags.NONE, self.on_signal)
        self.start_find()

    def start_debug(self):
        """Verbose wpa_supplicant logging (to the journal) + record who calls it over D-Bus."""
        logdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
        os.makedirs(logdir, exist_ok=True)
        self.saved_debug = self.get(ROOT_PATH, BUS_NAME, "DebugLevel")
        self.set(ROOT_PATH, BUS_NAME, "DebugLevel", GLib.Variant("s", "debug"))
        for name, cmd in (("dbus.log", ["busctl", "monitor", "--system", BUS_NAME]),
                          ("link.log", ["ip", "-ts", "monitor", "link", "address"])):
            f = open(os.path.join(logdir, name), "w")
            self.monitors.append((subprocess.Popen(cmd, stdout=f, stderr=subprocess.STDOUT), f))
        log(f"debug: wpa_supplicant log level 'debug' (was '{self.saved_debug}'), logs in {logdir}")

    def stop_debug(self):
        for proc, f in self.monitors:
            proc.terminate()
            f.close()
        if self.saved_debug:
            try:
                self.set(ROOT_PATH, BUS_NAME, "DebugLevel", GLib.Variant("s", self.saved_debug))
            except Exception:
                pass
        uid = os.environ.get("SUDO_UID")
        if uid and self.monitors:  # let the desktop user read the logs
            logdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logs")
            subprocess.run(["chown", "-R", f"{uid}:{os.environ.get('SUDO_GID', uid)}", logdir])

    def nm_prepare(self, ifname):
        if os.path.exists(NM_CONF):  # undo the earlier "unmanaged" experiment
            os.remove(NM_CONF)
            subprocess.run(["nmcli", "general", "reload", "conf"], check=False)
        subprocess.run(["nmcli", "connection", "delete", NM_CON], capture_output=True)
        dev = ifname if ifname.startswith("p2p-dev-") else f"p2p-dev-{ifname}"
        r = subprocess.run(
            ["nmcli", "connection", "add", "save", "no", "type", "wifi-p2p",
             "con-name", NM_CON, "ifname", dev,
             "wifi-p2p.peer", "00:00:00:00:00:00",
             "wifi-p2p.wfd-ies", wfd_device_info_subelement().hex(),
             "wifi-p2p.wps-method", "pbc",
             "connection.autoconnect", "no",
             "ipv4.method", "auto", "ipv6.method", "disabled"],
            capture_output=True, text=True)
        if r.returncode:
            sys.exit(f"could not create the NetworkManager connection: {r.stderr.strip()}")
        state = subprocess.run(["nmcli", "-g", "GENERAL.STATE", "device", "show", dev],
                               capture_output=True, text=True).stdout.strip()
        if "unavailable" in state:
            subprocess.run(["nmcli", "connection", "delete", NM_CON], capture_output=True)
            sys.exit(f"NetworkManager reports {dev} as '{state}'. Reset Wi-Fi and retry:\n"
                     "  nmcli radio wifi off && sleep 2 && nmcli radio wifi on")
        log(f"NetworkManager connection '{NM_CON}' ready on {dev} (in memory only)")

    def nm_connect(self, peer):
        mac = ":".join(f"{b:02x}" for b in self.get(peer, PEER, "DeviceAddress"))
        subprocess.run(["nmcli", "connection", "modify", NM_CON, "wifi-p2p.peer", mac], check=False)
        proc = subprocess.Popen(["nmcli", "--wait", "40", "connection", "up", NM_CON],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

        def report():
            out = proc.communicate()[0].strip()
            log(f"nmcli up: {out or 'done'} (exit {proc.returncode})")
            if proc.returncode:
                self.connecting = False
        threading.Thread(target=report, daemon=True).start()
        log(f"asked NetworkManager to connect to {self.peer_desc(peer)}")

    def nm_restore(self):
        subprocess.run(["nmcli", "connection", "down", NM_CON], capture_output=True)
        subprocess.run(["nmcli", "connection", "delete", NM_CON], capture_output=True)
        log("NetworkManager connection removed")

    def start_find(self):
        try:
            self.call(self.iface_path, P2P, "Find", GLib.Variant("(a{sv})", ({},)))
            log("discoverable (P2P find running) — open Cast on the phone now")
        except GLib.Error as e:
            log(f"Find failed: {e.message}")

    def restore(self):
        if self.sink:
            self.sink.close()
        if self.group_path:
            try:
                self.call(self.group_path, P2P, "Disconnect")
                log("left the Wi-Fi Direct group")
            except GLib.Error:
                pass
        try:
            self.call(self.iface_path, P2P, "StopFind")
        except Exception:
            pass
        try:
            self.set(ROOT_PATH, BUS_NAME, "WFDIEs", GLib.Variant("ay", b""))
        except Exception:
            pass
        if self.saved_methods is not None:
            try:
                self.set(self.iface_path, WPS, "ConfigMethods", GLib.Variant("s", self.saved_methods))
            except Exception:
                pass
        if self.saved_cfg is not None:
            try:
                keep = {k: v for k, v in self.saved_cfg.items() if k == "DeviceName"}
                cfg = {"DeviceName": GLib.Variant("s", keep.get("DeviceName", ""))}
                self.set(self.iface_path, P2P, "P2PDeviceConfig", GLib.Variant("a{sv}", cfg))
            except Exception:
                pass
        log("restored wpa_supplicant settings")
        self.nm_restore()
        self.stop_debug()

    # ---- events ------------------------------------------------------------
    def connect_peer(self, peer, password_id=4):
        """password_id from the GO negotiation request: 4 = push-button,
        1 = PIN the phone's user types (we "display" it), 0/5 = PIN we enter."""
        if not self.accept or self.connecting:
            return
        self.connecting = True
        if password_id == 4 or not self.pins.get(peer):
            return self.nm_connect(peer)  # NetworkManager must own the group (see NM_CON)
        args = {
            "peer": GLib.Variant("o", peer),
            "go_intent": GLib.Variant("i", 0),  # prefer the phone as group owner
            "persistent": GLib.Variant("b", False),
        }
        pin = self.pins.get(peer)
        if password_id == 4 or not pin:
            args["wps_method"] = GLib.Variant("s", "pbc")
        else:
            args["wps_method"] = GLib.Variant("s", "display")
            args["pin"] = GLib.Variant("s", pin)
            log(f"*** if the phone asks for a PIN, enter: {pin} ***")
        try:
            self.call(self.iface_path, P2P, "Connect", GLib.Variant("(a{sv})", (args,)), "(s)")
            log(f"accepting connection from {self.peer_desc(peer)} via {args['wps_method'].unpack()}")
        except GLib.Error as e:
            log(f"Connect failed: {e.message}")
            self.connecting = False

    def on_signal(self, _conn, _sender, _path, _iface, member, params):
        p = params.unpack() if params is not None else ()
        if member == "DeviceFound":
            log(f"peer seen: {self.peer_desc(p[0])}")
        elif member == "DeviceLost":
            log(f"peer gone: {p[0]}")
        elif member == "FindStopped":
            if not self.connecting:
                GLib.timeout_add_seconds(1, lambda: self.start_find() and False)
        elif member == "ProvisionDiscoveryPBCRequest":
            log(f"*** {self.peer_desc(p[0])} wants to connect (push-button) ***")
            self.connect_peer(p[0])
        elif member == "ProvisionDiscoveryRequestDisplayPin":
            self.pins[p[0]] = p[1]
            log(f"*** {self.peer_desc(p[0])} wants to connect with a PIN; ours is {p[1]} ***")
        elif member == "GONegotiationRequest":
            log(f"*** group-owner negotiation request from {self.peer_desc(p[0])}, "
                f"password id {p[1]}, their GO intent {p[2]} ***")
            self.connect_peer(p[0], p[1])
        elif member == "InvitationReceived":
            log(f"*** invitation (persistent group) {p[0]} ***")
        elif member == "GroupStarted":
            role = p[0].get("role")
            self.group_path = p[0].get("interface_object")
            log(f"=== GROUP STARTED: we are {role} — Wi-Fi Direct works! ===")
            ip = {k: socket.inet_ntoa(bytes(p[0][k])) for k in ("IpAddr", "IpAddrMask", "IpAddrGo")
                  if len(p[0].get(k, b"")) == 4}
            if ip:
                log(f"address from pairing: {ip.get('IpAddr')} (phone {ip.get('IpAddrGo')})")
            if self.mirror:
                threading.Thread(target=self.mirror_session, args=(role, ip), daemon=True).start()
        elif member in ("GONegotiationFailure", "GroupFormationFailure", "WpsFailed"):
            log(f"!!! {member}: {p}")
            self.connecting = False
        elif member == "GroupFinished":
            log("group finished")
            self.group_path = None
            # NM clears the WFD IEs when its connection ends; put ours back.
            self.set(ROOT_PATH, BUS_NAME, "WFDIEs", GLib.Variant("ay", wfd_device_info_subelement()))
            self.connecting = False
            self.start_find()
        elif member not in ("DeviceFoundProperties", "PropertiesChanged"):
            log(f"{member}: {p}")

    # ---- mirroring (runs in a worker thread) --------------------------------------
    def group_ifname(self):
        """Newest p2p-<if>-N interface (highest ifindex); D-Bus lookup is too slow here."""
        for _ in range(20):
            cands = []
            for n in os.listdir("/sys/class/net"):
                if n.startswith("p2p-") and not n.startswith("p2p-dev-"):
                    with open(f"/sys/class/net/{n}/ifindex") as f:
                        cands.append((int(f.read()), n))
            if cands:
                return max(cands)[1]
            time.sleep(0.25)
        raise RuntimeError("cannot find the group network interface")

    def mirror_session(self, role, ip):
        import dhcp
        import wfd_sink
        try:
            if role != "client":
                log("we became group owner; castd would need a DHCP server here (not in spike)")
                return
            ifname = self.group_ifname()
            subprocess.run(["ip", "link", "set", "dev", ifname, "up"], check=False)
            log(f"group interface: {ifname} (brought up)")
            have = dhcp.iface_ipv4(ifname)
            source_ip = None
            if not have:  # NetworkManager configures the address; give it a moment
                for _ in range(40):
                    have = dhcp.iface_ipv4(ifname)
                    if have:
                        log(f"{ifname}: NetworkManager set {have}")
                        break
                    time.sleep(0.25)
            if have:
                source_ip = ip.get("IpAddrGo")
            elif "IpAddr" in ip:  # wpa_supplicant got it during WPS (EAPOL IP allocation)
                prefix = bin(struct.unpack(">I", socket.inet_aton(ip.get("IpAddrMask", "255.255.255.0")))[0]).count("1")
                subprocess.run(["ip", "addr", "add", f"{ip['IpAddr']}/{prefix}", "dev", ifname], check=False)
                source_ip = ip.get("IpAddrGo")
                log(f"{ifname}: {ip['IpAddr']}/{prefix}")
            else:
                info = dhcp.lease(ifname, log=log)
                log(f"dhcp: got {info['ip']}/{info['prefix']} from {info['server']}")
                source_ip = info["server"]
            source_ip = source_ip or "192.168.49.1"  # Android's group-owner address
            self.sink = wfd_sink.WfdSink(source_ip, log=log)
            self.sink.run()
        except Exception as e:
            log(f"!!! mirroring stopped: {e}")

    def run(self):
        self.setup()
        try:
            from gi.repository import GLibUnix
            add_signal = GLibUnix.signal_add
        except ImportError:
            add_signal = GLib.unix_signal_add
        for s in (signal.SIGINT, signal.SIGTERM):
            add_signal(GLib.PRIORITY_DEFAULT, s, self.loop.quit)
        try:
            self.loop.run()
        finally:
            self.restore()


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--accept", action="store_true",
                    help="accept a phone's connection request and try to form a group")
    ap.add_argument("--mirror", action="store_true",
                    help="accept and try full mirroring (DHCP + RTSP + GStreamer window)")
    ap.add_argument("--debug", action="store_true",
                    help="verbose wpa_supplicant logging + D-Bus/link monitors (spike/logs/)")
    ap.add_argument("--name", default=f"castd-{socket.gethostname().split('.')[0]}",
                    help="name shown in the phone's Cast list")
    args = ap.parse_args()
    try:
        Probe(args.name, args.accept, args.mirror, args.debug).run()
    except GLib.Error as e:
        if "AccessDenied" in e.message or "not allowed" in e.message.lower():
            sys.exit("Access denied by wpa_supplicant: run with sudo.")
        raise


if __name__ == "__main__":
    main()
