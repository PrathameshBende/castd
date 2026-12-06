"""Settings: GSettings (shared with the GNOME extension) when the schema is
installed, built-in defaults otherwise."""
import socket
import subprocess

from gi.repository import Gio, GLib

SCHEMA_ID = "org.gnome.shell.extensions.castd"


def default_device_name():
    """The PC's pretty hostname (what Settings > About shows), else the hostname."""
    try:
        pretty = subprocess.run(["hostnamectl", "--pretty"], capture_output=True,
                                text=True, timeout=2).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pretty = ""
    return pretty or socket.gethostname().split(".")[0]


DEFAULTS = {
    "enabled": True,          # discoverable as a display
    "device-name": "",        # empty = default_device_name()
    "accept-mode": "ask",     # "ask" (prompt via the extension) or "always"
    "start-fullscreen": False,
    "latency-ms": 80,         # jitter buffer: lower = less delay, more stutter on bad links
    "phone-control": False,   # offer to send mouse/keyboard back to the phone (UIBC)
}


class Config:
    def __init__(self, on_changed=None):
        self.settings = None
        source = Gio.SettingsSchemaSource.get_default()
        if source and source.lookup(SCHEMA_ID, True):
            self.settings = Gio.Settings.new(SCHEMA_ID)
            if on_changed:
                self.settings.connect("changed", lambda s, key: on_changed(key))

    def get(self, key):
        if self.settings:
            value = self.settings.get_value(key).unpack()
        else:
            value = DEFAULTS[key]
        if key == "device-name" and not value:
            return default_device_name()
        return value

    def set(self, key, value):
        if self.settings:
            vtype = self.settings.get_value(key).get_type_string()
            self.settings.set_value(key, GLib.Variant(vtype, value))
        else:
            DEFAULTS[key] = value
