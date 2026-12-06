"""castd daemon: ties Wi-Fi Direct, the RTSP session and the player together and
exposes state on the session bus for the GNOME extension.

D-Bus: name local.castd, object /local/castd, interface local.castd.Daemon.

States: starting, error, disabled, idle (discoverable), request (waiting for the
user to accept), connecting, negotiating, mirroring.
"""
import signal
import sys
import threading
import time

from gi.repository import Gio, GLib

from . import __version__, wfd
from .config import Config
from .devp2p import DevP2P
from .p2p import P2PController, P2PError
from .player import Player
from .rtsp import WfdSession

BUS_NAME = "local.castd"
OBJECT_PATH = "/local/castd"
INTERFACE = "local.castd.Daemon"
REQUEST_TIMEOUT = 30   # seconds to wait for the user to accept a phone
RETRY_SECONDS = 5      # retry interval when Wi-Fi Direct isn't available

INTROSPECTION_TEMPLATE = f"""
<node>
  <interface name="{INTERFACE}">
    <property name="State" type="s" access="read"/>
    <property name="Error" type="s" access="read"/>
    <property name="DeviceName" type="s" access="read"/>
    <property name="PeerName" type="s" access="read"/>
    <property name="Resolution" type="s" access="read"/>
    <property name="Enabled" type="b" access="read"/>
    <property name="Version" type="s" access="read"/>
    <method name="SetEnabled"><arg type="b" direction="in"/></method>
    <method name="Accept"/>
    <method name="Reject"/>
    <method name="Disconnect"/>
    <method name="RegisterPrompter"/>
    <method name="UnregisterPrompter"/>
    <signal name="ConnectionRequest"><arg type="s" name="peer_name"/></signal>
    {{dev}}
  </interface>
</node>
"""

# Only in --dev mode: how a dummy phone asks to connect (tools/dummy_phone.py).
DEV_METHODS = """<method name="DevRequest">
      <arg type="s" name="name" direction="in"/><arg type="s" name="host" direction="in"/>
      <arg type="q" name="port" direction="in"/><arg type="b" direction="out"/>
    </method>
    <method name="DevRadio"><arg type="b" name="on" direction="in"/></method>
    <method name="DevCancel">
      <arg type="s" name="name" direction="in"/><arg type="b" direction="out"/>
    </method>"""
INTROSPECTION = INTROSPECTION_TEMPLATE.replace("{dev}", "")


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def on_main(fn):
    """Wrap a callback so it runs on the GLib main loop (for the RTSP thread)."""
    def wrapper(*args):
        GLib.idle_add(lambda: fn(*args) and False)
    return wrapper


class Daemon:
    def __init__(self, accept_override=None, dev=False, rtp_port=wfd.RTP_PORT):
        self.dev, self.rtp_port = dev, rtp_port
        self.loop = GLib.MainLoop()
        self.config = Config(on_changed=self.on_setting_changed)
        self.accept_override = accept_override
        self.state = "starting"
        self.error = ""
        self.peer_name = ""
        self.resolution = ""
        self.p2p = None
        self.session = None
        self.player = None
        self.request = None          # (peer_path, timeout_id)
        self.prompters = {}          # unique bus name -> watch id
        self.conn = None
        self.reg_id = None

    # ---- state / D-Bus ----------------------------------------------------------------
    def set_state(self, state, error=""):
        if state == self.state and error == self.error:
            return
        self.state, self.error = state, error
        log(f"state: {state}" + (f" ({error})" if error else ""))
        self.emit_props(["State", "Error", "PeerName", "Resolution"])

    def props(self):
        return {
            "State": GLib.Variant("s", self.state),
            "Error": GLib.Variant("s", self.error),
            "DeviceName": GLib.Variant("s", self.config.get("device-name")),
            "PeerName": GLib.Variant("s", self.peer_name),
            "Resolution": GLib.Variant("s", self.resolution),
            "Enabled": GLib.Variant("b", bool(self.config.get("enabled"))),
            "Version": GLib.Variant("s", __version__),
        }

    def emit_props(self, names):
        if not self.conn:
            return
        p = self.props()
        changed = {n: p[n] for n in names}
        self.conn.emit_signal(None, OBJECT_PATH, "org.freedesktop.DBus.Properties",
                              "PropertiesChanged",
                              GLib.Variant("(sa{sv}as)", (INTERFACE, changed, [])))

    def on_bus_acquired(self, conn, _name):
        self.conn = conn
        xml = INTROSPECTION_TEMPLATE.replace("{dev}", DEV_METHODS if self.dev else "")
        node = Gio.DBusNodeInfo.new_for_xml(xml)
        self.reg_id = conn.register_object(OBJECT_PATH, node.interfaces[0],
                                           self.on_method, self.on_get_property, None)

    def on_get_property(self, _conn, _sender, _path, _iface, name):
        return self.props()[name]

    def on_method(self, conn, sender, _path, _iface, method, params, invocation):
        if method == "SetEnabled":
            self.config.set("enabled", params.unpack()[0])
            self.apply_enabled()
        elif method == "Accept":
            self.accept_request()
        elif method == "Reject":
            self.reject_request()
        elif method == "Disconnect":
            self.end_session("disconnected from this PC")
        elif method == "RegisterPrompter":
            if sender not in self.prompters:
                self.prompters[sender] = Gio.bus_watch_name_on_connection(
                    conn, sender, Gio.BusNameWatcherFlags.NONE, None, self.on_prompter_gone)
                log(f"prompter registered ({sender})")
        elif method == "UnregisterPrompter":
            self.on_prompter_gone(conn, sender)
        elif method == "DevRequest" and self.dev and self.p2p:
            ok = self.state == "idle" and self.p2p.request(*params.unpack())
            invocation.return_value(GLib.Variant("(b)", (bool(ok),)))
            return
        elif method == "DevRadio" and self.dev:
            on = params.unpack()[0]
            if self.p2p:
                self.p2p.set_radio(on)
            else:
                DevP2P.radio_on = on
        elif method == "DevCancel" and self.dev and self.p2p:
            ok = self.p2p.cancel(params.unpack()[0])
            invocation.return_value(GLib.Variant("(b)", (bool(ok),)))
            return
        invocation.return_value(None)

    def on_prompter_gone(self, _conn, name):
        watch = self.prompters.pop(name, None)
        if watch:
            Gio.bus_unwatch_name(watch)
            log(f"prompter gone ({name})")
        if not self.prompters and self.request:
            self.reject_request()  # nobody left to answer the prompt

    # ---- settings -------------------------------------------------------------------------
    def on_setting_changed(self, key):
        if key == "device-name" and self.p2p:
            self.p2p.set_device_name(self.config.get("device-name"))
            self.emit_props(["DeviceName"])
        elif key == "enabled":
            self.apply_enabled()

    def apply_enabled(self):
        enabled = bool(self.config.get("enabled"))
        self.emit_props(["Enabled"])
        if not self.p2p:
            return
        if enabled:
            self.p2p.set_discoverable(True)
            if self.state == "disabled":
                self.set_state("idle")
        else:
            self.end_session("castd was turned off")
            self.p2p.set_discoverable(False)
            self.set_state("disabled")

    # ---- Wi-Fi Direct ------------------------------------------------------------------
    def start_p2p(self):
        cls = DevP2P if self.dev else P2PController
        self.p2p = cls(self.config.get("device-name"), self.on_request,
                       self.on_connected, self.on_disconnected,
                       log=lambda m: log(m), on_request_cancelled=self.on_request_cancelled,
                       on_lost=self.on_p2p_lost)
        try:
            self.p2p.start()
        except (P2PError, GLib.Error) as e:
            msg = str(e) if isinstance(e, P2PError) else e.message
            self.p2p.stop()
            self.p2p = None
            self.set_state("error", msg)
            GLib.timeout_add_seconds(RETRY_SECONDS, self.start_p2p)
            return False
        self.set_state("idle")
        self.apply_enabled()
        return False

    def on_p2p_lost(self, reason):
        """Wi-Fi went away (radio off, suspend): drop everything and retry."""
        if self.request:
            _, tid = self.request
            if tid:
                GLib.source_remove(tid)
            self.request = None
        if self.session:
            self.session.stop(teardown=False)
            self.session = None
        self.stop_player()
        self.p2p = None
        self.peer_name = self.resolution = ""
        self.set_state("error", f"{reason}; castd will resume when Wi-Fi is back")
        GLib.timeout_add_seconds(RETRY_SECONDS, self.start_p2p)

    # ---- suspend ----------------------------------------------------------------------
    def watch_sleep(self):
        """End a cast cleanly before the PC sleeps (the link dies anyway)."""
        try:
            system = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        except GLib.Error:
            return
        system.signal_subscribe("org.freedesktop.login1", "org.freedesktop.login1.Manager",
                                "PrepareForSleep", "/org/freedesktop/login1", None,
                                Gio.DBusSignalFlags.NONE, self.on_prepare_for_sleep)

    def on_prepare_for_sleep(self, _conn, _sender, _path, _iface, _signal, params):
        going = params.unpack()[0]
        if going:
            log("the PC is going to sleep")
            self.end_session("the PC is going to sleep")
        else:
            log("the PC woke up")
            if self.p2p and self.config.get("enabled"):
                self.p2p.set_discoverable(True)

    def accept_mode(self):
        return self.accept_override or self.config.get("accept-mode")

    def on_request(self, peer_path, name):
        if self.state != "idle":
            return
        self.peer_name = name
        if self.accept_mode() == "always" or not self.prompters:
            if not self.prompters and self.accept_mode() == "ask":
                log("no GNOME extension to ask; accepting automatically")
            self.request = (peer_path, None)
            self.accept_request()
            return
        tid = GLib.timeout_add_seconds(REQUEST_TIMEOUT, self.on_request_timeout)
        self.request = (peer_path, tid)
        self.set_state("request")
        self.conn.emit_signal(None, OBJECT_PATH, INTERFACE, "ConnectionRequest",
                              GLib.Variant("(s)", (name,)))

    def on_request_cancelled(self, peer):
        """The phone gave up while we were asking: close the prompt."""
        if not self.request or self.request[0] != peer:
            return
        _, tid = self.request
        if tid:
            GLib.source_remove(tid)
        self.request = None
        log(f"{self.peer_name or 'the phone'} withdrew its request")
        self.peer_name = ""
        self.set_state("idle")

    def on_request_timeout(self):
        log("connection request timed out")
        self.request = (self.request[0], None) if self.request else None
        self.reject_request()
        return False

    def accept_request(self):
        if not self.request:
            return
        peer, tid = self.request
        if tid:
            GLib.source_remove(tid)
        self.request = None
        self.set_state("connecting")
        self.p2p.accept(peer)

    def reject_request(self):
        if not self.request:
            return
        peer, tid = self.request
        if tid:
            GLib.source_remove(tid)
        self.request = None
        self.p2p.reject(peer)
        self.peer_name = ""
        self.set_state("idle")

    def on_connected(self, ifname, source_ip, name, port=wfd.RTSP_PORT):
        self.peer_name = name
        self.set_state("negotiating")
        self.session = WfdSession(source_ip, self.on_session_ready, on_main(self.on_playing),
                                  on_main(self.on_session_ended), port=port,
                                  rtp_port=self.rtp_port,
                                  uibc=bool(self.config.get("phone-control")),
                                  on_uibc=on_main(self.on_uibc), log=lambda m: log(m))
        self.session.start()

    def on_disconnected(self, reason):
        if self.session:
            self.session.stop(teardown=False)
            self.session = None
        self.stop_player()
        self.peer_name = ""
        self.resolution = ""
        if self.state not in ("disabled", "error"):
            self.set_state("idle")
        log(f"session over: {reason}")

    # ---- RTSP session / player ------------------------------------------------------------
    def on_session_ready(self, info):
        """Called from the RTSP thread right before SETUP; start the player on the
        main loop and give it a moment to bind its port."""
        started = threading.Event()

        def start():
            self.resolution = info.get("resolution", "")
            self.player = Player(self.peer_name or "Phone", self.on_player_exit,
                                 fullscreen=bool(self.config.get("start-fullscreen")),
                                 latency_ms=int(self.config.get("latency-ms")),
                                 port=self.rtp_port, uibc=info.get("uibc"),
                                 control=bool(self.config.get("phone-control")),
                                 phone_ip=self.session.source_ip if self.session else None,
                                 on_keyframe=lambda: self.session and self.session.request_idr(),
                                 audio=wfd.audio_kind(info.get("audio")),
                                 log=lambda m: log(m))
            self.player.start()
            started.set()
            return False
        GLib.idle_add(start)
        started.wait(3)

    def on_uibc(self, target):
        """The phone turned control on/off mid-session (wfd_uibc_setting)."""
        if self.player:
            self.player.set_uibc(target)

    def on_playing(self):
        self.set_state("mirroring")
        # Ask for a keyframe once the player is surely listening.
        for delay in (1500, 4000):
            GLib.timeout_add(delay, lambda: self.session and self.session.request_idr() and False)

    def on_session_ended(self, reason):
        log(f"rtsp: session ended: {reason}")
        self.session = None
        self.stop_player()
        if self.p2p:
            self.p2p.disconnect()

    def on_player_exit(self, code):
        self.player = None
        if code < 0:
            return  # we stopped it
        log("player window closed" if code == 0 else f"player failed (exit {code})")
        self.end_session("player window closed")

    def stop_player(self):
        if self.player:
            self.player.stop()
            self.player = None

    def end_session(self, reason):
        if self.request:
            self.reject_request()
        if self.session:
            self.session.stop(teardown=True)
            self.session = None
        self.stop_player()
        if self.p2p and (self.p2p.group or self.p2p.connecting):
            log(f"ending session: {reason}")
            self.p2p.disconnect()

    # ---- run ----------------------------------------------------------------------------
    def quit(self):
        log("shutting down")
        self.end_session("castd stopped")
        if self.p2p:
            self.p2p.stop()
        self.loop.quit()
        return False

    def run(self):
        log(f"castd {__version__} starting")
        owner = Gio.bus_own_name(Gio.BusType.SESSION, BUS_NAME, Gio.BusNameOwnerFlags.NONE,
                                 self.on_bus_acquired, None,
                                 lambda *_: (log("another castd is running"), self.loop.quit()))
        for sig in (signal.SIGINT, signal.SIGTERM):
            GLib.unix_signal_add(GLib.PRIORITY_HIGH, sig, self.quit)
        GLib.idle_add(self.start_p2p)
        if not self.dev:
            self.watch_sleep()
        self.loop.run()
        Gio.bus_unown_name(owner)


def main():
    import argparse
    ap = argparse.ArgumentParser(prog="castd-daemon", description="Miracast receiver daemon")
    ap.add_argument("--accept", choices=["ask", "always"],
                    help="override the accept-mode setting for this run")
    ap.add_argument("--dev", action="store_true",
                    help="no Wi-Fi Direct: wait for tools/dummy_phone.py (for testing)")
    ap.add_argument("--rtp-port", type=int, default=wfd.RTP_PORT,
                    help=f"UDP port for the video stream (default {wfd.RTP_PORT})")
    args = ap.parse_args()
    Daemon(accept_override=args.accept, dev=args.dev, rtp_port=args.rtp_port).run()


if __name__ == "__main__":
    sys.exit(main())
