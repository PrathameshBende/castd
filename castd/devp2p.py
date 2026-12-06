"""Stand-in for P2PController when testing without a phone (castd-daemon --dev).

Wi-Fi Direct pairing needs real radios, so dev mode skips it: a dummy phone
(tools/dummy_phone.py) runs its RTSP server locally and asks to connect by
calling the daemon's DevRequest(name, host, port) method. Everything after
pairing (prompt, RTSP negotiation, streaming, player, teardown) is the real
code path.
"""
from gi.repository import GLib


class DevP2P:
    def __init__(self, device_name, on_request, on_connected, on_disconnected, log=print):
        self.device_name = device_name
        self.on_request, self.on_connected = on_request, on_connected
        self.on_disconnected, self.log = on_disconnected, log
        self.discoverable = True
        self.group = None        # (host, port, name) while "connected"
        self.connecting = False

    def start(self):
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
        self.on_request((host, port, name), name)
        return True

    def accept(self, peer):
        host, port, name = peer
        self.connecting = True

        def connected():
            self.connecting = False
            self.group = peer
            self.log(f"dev: 'group up' with {name} at {host}:{port}")
            self.on_connected("lo", host, name, port)
            return False
        GLib.timeout_add(300, connected)

    def reject(self, peer):
        self.log(f"dev: rejected {peer[2]}")

    def disconnect(self):
        if self.group or self.connecting:
            self.group, self.connecting = None, False
            GLib.idle_add(lambda: self.on_disconnected("the phone disconnected") and False)
