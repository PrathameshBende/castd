"""Stand-in for P2PController when testing without a phone (castd-daemon --dev).

Wi-Fi Direct pairing needs real radios, so dev mode skips it: a dummy phone
(tools/dummy_phone.py) runs its RTSP server locally and asks to connect by
calling the daemon's DevRequest(name, host, port) method. Everything after
pairing (prompt, RTSP negotiation, streaming, player, teardown) is the real
code path.
"""
from gi.repository import GLib


class DevP2P:
    def __init__(self, device_name, on_request, on_connected, on_disconnected, log=print,
                 on_request_cancelled=None, on_lost=None):
        self.on_request_cancelled = on_request_cancelled or (lambda peer: None)
        self.on_lost = on_lost or (lambda reason: None)
        self.pending = None
        self.device_name = device_name
        self.on_request, self.on_connected = on_request, on_connected
        self.on_disconnected, self.log = on_disconnected, log
        self.discoverable = True
        self.group = None        # (host, port, name) while "connected"
        self.connecting = False

    radio_on = True  # class-wide: survives the daemon re-creating us after a loss

    def start(self):
        if not DevP2P.radio_on:
            from .p2p import P2PError
            raise P2PError("Wi-Fi is off (simulated)")
        self.log(f"dev: no Wi-Fi Direct; waiting for a dummy phone as '{self.device_name}'")

    def stop(self):
        self.group = None

    def set_discoverable(self, on):
        self.discoverable = on

    def set_device_name(self, name):
        self.device_name = name

    def request(self, name, host, port):
        """A dummy phone asks to connect (what a PBC/GO request is for a real one)."""
        if not self.discoverable:
            self.log(f"dev: ignoring {name}: not discoverable")
            return False
        self.pending = (host, port, name)
        self.on_request(self.pending, name)
        return True

    def cancel(self, name):
        """The dummy phone gives up before castd answered (DeviceLost for a real one)."""
        if self.pending and self.pending[2] == name and not (self.connecting or self.group):
            peer, self.pending = self.pending, None
            self.log(f"dev: {name} withdrew its request")
            self.on_request_cancelled(peer)
            return True
        return False

    def accept(self, peer):
        host, port, name = peer
        self.pending = None
        self.connecting = True

        def connected():
            self.connecting = False
            self.group = peer
            self.log(f"dev: 'group up' with {name} at {host}:{port}")
            self.on_connected("lo", host, name, port)
            return False
        GLib.timeout_add(300, connected)

    def reject(self, peer):
        self.pending = None
        self.log(f"dev: rejected {peer[2]}")

    def set_radio(self, on):
        """Simulate turning Wi-Fi off/on (DevRadio): off reports the loss like
        wpa_supplicant's InterfaceRemoved does for the real controller."""
        DevP2P.radio_on = on
        if not on:
            self.group = self.pending = None
            self.connecting = False
            self.log("dev: Wi-Fi off (simulated)")
            GLib.idle_add(lambda: self.on_lost("Wi-Fi was turned off") and False)

    def disconnect(self):
        if self.group or self.connecting:
            self.group, self.connecting = None, False
            GLib.idle_add(lambda: self.on_disconnected("the phone disconnected") and False)
