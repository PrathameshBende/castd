"""castd player window: receives the Miracast stream and shows it.

Run by the daemon as a separate process (so a GPU/GStreamer crash can't take
the daemon down):  python3 -m castd.player_app --title "Phone name"

Keys: F11 / double-click toggle fullscreen, Esc leaves fullscreen, Ctrl+Q or
closing the window ends the session. Exit code 0 = closed by the user,
2 = playback error.
"""
import argparse
import sys

import gi

gi.require_version("Gst", "1.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gst, Gtk  # noqa: E402

from . import wfd  # noqa: E402

VIDEO_DECODERS = ("nvh264dec", "vah264dec", "avdec_h264", "openh264dec")
AUDIO_DECODERS = ("fdkaacdec", "avdec_aac", "faad")

CSS = b"""
window.castd-player { background: black; }
.castd-hint { color: #bbbbbb; font-size: 15px; }
"""


def first_available(names):
    for name in names:
        if Gst.ElementFactory.find(name):
            return name
    return None


def build_pipeline(port, latency_ms, video_sink, gl=True):
    """Return (pipeline, sink). The video branch goes to our GTK sink element."""
    vdec = first_available(VIDEO_DECODERS)
    if not vdec:
        raise RuntimeError("no H.264 decoder found (install gstreamer1-plugins-bad-free)")
    adec = first_available(AUDIO_DECODERS)
    convert = "glupload ! glcolorconvert" if gl else "videoconvert"
    desc = (
        f"udpsrc port={port} buffer-size=4194304 "
        "caps=\"application/x-rtp,media=video,clock-rate=90000,encoding-name=MP2T\" "
        f"! rtpjitterbuffer latency={latency_ms} drop-on-latency=true "
        "! rtpmp2tdepay ! tsdemux name=demux "
        f"demux. ! queue max-size-buffers=0 max-size-time=0 ! h264parse ! {vdec} "
        f"! {convert} name=vtail "
    )
    if adec:
        desc += (f"demux. ! queue ! aacparse ! {adec} ! audioconvert ! audioresample "
                 "! autoaudiosink sync=false ")
    pipeline = Gst.parse_launch(desc)
    # The sink is created by the caller (its paintable goes into the GTK window).
    pipeline.add(video_sink)
    if not pipeline.get_by_name("vtail").link(video_sink):
        raise RuntimeError("could not link the video branch to the window")
    return pipeline, vdec


class PlayerApp(Gtk.Application):
    def __init__(self, args):
        super().__init__(application_id="local.castd.Player",
                         flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.args = args
        self.exit_code = 0
        self.pipeline = None
        self.window = None

    def do_activate(self):
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        sink = Gst.ElementFactory.make("gtk4paintablesink", "videosink")
        if sink is None:
            print("castd-player: gtk4paintablesink missing (install gstreamer1-plugin-gtk4)",
                  file=sys.stderr)
            self.exit_code = 2
            self.quit()
            return
        sink.set_property("sync", False)

        win = Gtk.ApplicationWindow(application=self, title=self.args.title)
        win.add_css_class("castd-player")
        win.set_default_size(960, 540)
        overlay = Gtk.Overlay()
        picture = Gtk.Picture(paintable=sink.get_property("paintable"))
        picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        overlay.set_child(picture)
        self.hint = Gtk.Label(label=f"Waiting for video from {self.args.title}…")
        self.hint.add_css_class("castd-hint")
        overlay.add_overlay(self.hint)
        win.set_child(overlay)
        self.window = win

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self.on_key)
        win.add_controller(keys)
        clicks = Gtk.GestureClick()
        clicks.connect("pressed", lambda g, n, x, y: n == 2 and self.toggle_fullscreen())
        win.add_controller(clicks)
        win.connect("close-request", self.on_close)

        try:
            self.pipeline, vdec = build_pipeline(self.args.port, self.args.latency, sink,
                                                 gl=not self.args.no_gl)
        except (GLib.Error, RuntimeError) as e:
            print(f"castd-player: {e}", file=sys.stderr)
            self.exit_code = 2
            self.quit()
            return
        print(f"castd-player: decoding with {vdec}", flush=True)
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self.on_message)
        sink.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, self.on_first_frame)
        self.pipeline.set_state(Gst.State.PLAYING)
        if self.args.fullscreen:
            win.fullscreen()
        win.present()

    def on_first_frame(self, _pad, _info):
        print("castd-player: first frame shown", flush=True)
        GLib.idle_add(self.hint.set_visible, False)
        return Gst.PadProbeReturn.REMOVE

    def toggle_fullscreen(self):
        if self.window.is_fullscreen():
            self.window.unfullscreen()
        else:
            self.window.fullscreen()

    def on_key(self, _ctl, keyval, _code, state):
        if keyval in (Gdk.KEY_F11, Gdk.KEY_f):
            self.toggle_fullscreen()
        elif keyval == Gdk.KEY_Escape and self.window.is_fullscreen():
            self.window.unfullscreen()
        elif keyval == Gdk.KEY_q and state & Gdk.ModifierType.CONTROL_MASK:
            self.on_close()
        else:
            return False
        return True

    def on_message(self, _bus, msg):
        if msg.type == Gst.MessageType.ERROR:
            err, debug = msg.parse_error()
            print(f"castd-player: playback error: {err.message} ({debug})", file=sys.stderr)
            self.exit_code = 2
            self.on_close()
        elif msg.type == Gst.MessageType.EOS:
            self.on_close()

    def on_close(self, *_):
        if self.pipeline:
            self.pipeline.set_state(Gst.State.NULL)
            self.pipeline = None
        self.quit()
        return False


def main():
    ap = argparse.ArgumentParser(prog="castd-player")
    ap.add_argument("--title", default="Phone")
    ap.add_argument("--port", type=int, default=wfd.RTP_PORT)
    ap.add_argument("--latency", type=int, default=80, help="jitter buffer in ms")
    ap.add_argument("--fullscreen", action="store_true")
    ap.add_argument("--no-gl", action="store_true", help="convert video on the CPU")
    args = ap.parse_args()
    Gst.init(None)
    app = PlayerApp(args)
    app.run([sys.argv[0]])
    sys.exit(app.exit_code)


if __name__ == "__main__":
    main()
