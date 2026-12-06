"""castd player window: receives the Miracast stream and shows it.

Run by the daemon as a separate process (so a GPU/GStreamer crash can't take
the daemon down):  python3 -m castd.player_app --title "Phone name"

Keys: F11 / double-click toggle fullscreen, Esc leaves fullscreen, Ctrl+Q or
closing the window ends the session. Exit code 0 = closed by the user,
2 = playback error.

Phone control (--uibc IP:PORT, or "uibc IP:PORT" / "uibc off" lines on stdin from
the daemon): clicks and drags become taps and swipes, the wheel scrolls, typing
goes to the phone. Then only F11 (fullscreen) and Ctrl+Q stay local.
"""
import argparse
import os
import signal
import socket
import sys
import threading

import gi

gi.require_version("Gst", "1.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
from gi.repository import Gdk, Gio, GLib, Gst, Gtk  # noqa: E402

from . import wfd  # noqa: E402

try:  # GLib >= 2.82 moved this; the old name still works but warns
    from gi.repository import GLibUnix  # noqa: E402
    unix_signal_add = GLibUnix.signal_add
except ImportError:
    unix_signal_add = GLib.unix_signal_add
try:  # likewise Gio.UnixInputStream -> GioUnix.InputStream (GLib >= 2.86)
    gi.require_version("GioUnix", "2.0")
    from gi.repository import GioUnix  # noqa: E402
    UnixInputStream = GioUnix.InputStream
except (ImportError, ValueError):
    UnixInputStream = Gio.UnixInputStream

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


def build_pipeline(port, latency_ms, video_sink, gl=True, sync=True):
    """Return (pipeline, decoder name). The video branch goes to the caller's sink.

    A/V sync: both sinks play by timestamp against the pipeline clock, so audio
    and video stay aligned (with sync off, video showed instantly while audio sat
    behind ~1 s of buffers). Total delay = jitter buffer + demuxer + sink buffers,
    so those are kept small: tsdemux defaults to 700 ms, the audio sink to 200 ms.
    """
    vdec = first_available(VIDEO_DECODERS)
    if not vdec:
        raise RuntimeError("no H.264 decoder found (install gstreamer1-plugins-bad-free)")
    adec = first_available(AUDIO_DECODERS)
    convert = "glupload ! glcolorconvert" if gl else "videoconvert"
    s = "true" if sync else "false"
    desc = (
        f"udpsrc port={port} buffer-size=4194304 "
        "caps=\"application/x-rtp,media=video,clock-rate=90000,encoding-name=MP2T\" "
        f"! rtpjitterbuffer name=jbuf latency={latency_ms} drop-on-latency=true "
        "! rtpmp2tdepay ! tsdemux name=demux latency=40 "
        # Branches are linked to the demuxer by caps in on_demux_pad (below), not
        # with "demux. !": the demuxer creates its pads in stream order, so a
        # plain "demux." sometimes wired the audio pad into the video branch.
        f"queue name=vqueue max-size-buffers=0 max-size-time=0 ! h264parse ! {vdec} "
        f"! {convert} name=vtail "
    )
    if adec:
        if Gst.ElementFactory.find("pulsesink"):
            # Phones timestamp audio unevenly. At the default 40 ms tolerances the
            # sink keeps "correcting" (skipping / inserting silence), which is
            # heard as stutter once sync is on. Tolerate 200 ms instead.
            # Keep the default clock slaving ("skew"): "resample" removed two small
            # (~100 ms) corrections at startup but, when audio arrives late at the
            # start, computes a wild rate and stalls for seconds (tested 2026-12-06).
            asink = (f"pulsesink buffer-time=100000 latency-time=10000 sync={s} "
                     "alignment-threshold=200000000 drift-tolerance=200000")
        else:
            asink = f"autoaudiosink sync={s}"  # (name= is appended below)
        # leaky: if audio ever backs up, drop the oldest instead of drifting behind
        desc += ("queue name=aqueue max-size-time=1000000000 max-size-buffers=0 "
                 "max-size-bytes=0 leaky=downstream "
                 f"! aacparse ! {adec} ! audioconvert ! audioresample ! {asink} name=asink ")
    pipeline = Gst.parse_launch(desc)
    if os.environ.get("CASTD_MUTE") and pipeline.get_by_name("asink"):
        pipeline.get_by_name("asink").set_property("mute", True)  # tests: silent, same timing
    branches = {"video/x-h264": pipeline.get_by_name("vqueue"),
                "audio/mpeg": pipeline.get_by_name("aqueue")}
    pipeline.get_by_name("demux").connect("pad-added", on_demux_pad, branches)
    # The sink is created by the caller (its paintable goes into the GTK window).
    pipeline.add(video_sink)
    if not pipeline.get_by_name("vtail").link(video_sink):
        raise RuntimeError("could not link the video branch to the window")
    return pipeline, vdec


def on_demux_pad(_demux, pad, branches):
    caps = pad.get_current_caps() or pad.query_caps(None)
    kind = caps.get_structure(0).get_name() if caps and caps.get_size() else ""
    print(f"castd-player: stream {pad.get_name()}: {caps.to_string() if caps else 'no caps'}",
          flush=True)
    queue = branches.get(kind)
    if queue is None:
        print(f"castd-player: ignoring stream {pad.get_name()} ({kind or 'unknown'})", flush=True)
        return
    sinkpad = queue.get_static_pad("sink")
    # A receiver that joins mid-stream often sees a partial program first (e.g.
    # audio only), then the full one: the demuxer adds the new pads before it
    # removes the old ones. Always move the branch to the newest pad, or the
    # real stream is left unlinked (heard as no audio, or a few blips).
    old = sinkpad.get_peer()
    if old is not None:
        old.unlink(sinkpad)
        print(f"castd-player: {kind} moved from {old.get_name()} to {pad.get_name()}", flush=True)
    result = pad.link(sinkpad)
    if result != Gst.PadLinkReturn.OK:
        print(f"castd-player: could not link {kind}: {result.value_nick}", flush=True)


# Keys without a character that UIBC carries as ASCII control codes
CONTROL_KEYS = {Gdk.KEY_BackSpace: 0x08, Gdk.KEY_Tab: 0x09, Gdk.KEY_Return: 0x0D,
                Gdk.KEY_KP_Enter: 0x0D, Gdk.KEY_Escape: 0x1B, Gdk.KEY_Delete: 0x7F}


class PhoneControl:
    """TCP connection to the phone's UIBC port; input packets go out on it."""

    def __init__(self):
        self.sock = None
        self.target = None
        self.sent = 0

    @property
    def active(self):
        return self.sock is not None

    def connect(self, target):
        self.close()
        self.target = target
        if target:
            threading.Thread(target=self._connect, args=(target,), daemon=True).start()

    def _connect(self, target):
        try:
            sock = socket.create_connection(target, timeout=5)
        except OSError as e:
            print(f"castd-player: phone control: could not connect to "
                  f"{target[0]}:{target[1]}: {e}", flush=True)
            return
        if self.target != target:  # switched off meanwhile
            sock.close()
            return
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(1)
        self.sock = sock
        print(f"castd-player: phone control: connected to {target[0]}:{target[1]}", flush=True)

    def send(self, packet):
        if not self.sock:
            return
        try:
            self.sock.sendall(packet)
            self.sent += 1
        except OSError as e:
            print(f"castd-player: phone control lost: {e}", flush=True)
            self.close()

    def close(self):
        self.target = None
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


def parse_target(text):
    """'192.168.49.1:7239' -> ('192.168.49.1', 7239); 'off' or '' -> None."""
    host, _, port = (text or "").strip().rpartition(":")
    return (host, int(port)) if host and port.isdigit() else None


class PlayerApp(Gtk.Application):
    def __init__(self, args):
        super().__init__(application_id="local.castd.Player",
                         flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.args = args
        self.exit_code = 0
        self.pipeline = None
        self.window = None
        self.video_sink = None
        self.control = PhoneControl()
        self.keys_down = {}  # keycode -> UIBC code sent on press, for the matching release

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
        sink.set_property("sync", not self.args.no_sync)
        sink.set_property("max-lateness", 40 * Gst.MSECOND)  # drop frames later than this
        self.video_sink = sink

        win = Gtk.ApplicationWindow(application=self, title=self.args.title)
        win.add_css_class("castd-player")
        win.set_default_size(960, 540)
        overlay = Gtk.Overlay()
        picture = Gtk.Picture(paintable=sink.get_property("paintable"))
        picture.set_content_fit(Gtk.ContentFit.CONTAIN)
        overlay.set_child(picture)
        self.picture = picture
        self.hint = Gtk.Label(label=f"Waiting for video from {self.args.title}…")
        self.hint.add_css_class("castd-hint")
        self.hint.set_can_target(False)  # clicks go through to the picture
        overlay.add_overlay(self.hint)
        win.set_child(overlay)
        self.window = win

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self.on_key)
        keys.connect("key-released", self.on_key_released)
        win.add_controller(keys)
        clicks = Gtk.GestureClick()
        clicks.connect("pressed", lambda g, n, x, y: n == 2 and not self.control.active
                       and self.toggle_fullscreen())
        win.add_controller(clicks)
        self._add_control_handlers(picture)
        self.control.connect(parse_target(self.args.uibc))
        self._watch_stdin()
        win.connect("close-request", self.on_close)

        try:
            self.pipeline, vdec = build_pipeline(self.args.port, self.args.latency, sink,
                                                 gl=not self.args.no_gl,
                                                 sync=not self.args.no_sync)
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
        self.audio = {"in": 0, "overruns": 0, "late": 0, "n": 0, "min": None, "max": None}
        aq = self.pipeline.get_by_name("aqueue")
        if aq:
            aq.connect("overrun", self.on_audio_overrun)
            aq.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, self.on_audio_in)
        asink = self.pipeline.get_by_name("asink")
        if asink:
            asink.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, self.on_audio_buffer)
        GLib.timeout_add_seconds(10, self.report_stats)
        for sig in (signal.SIGTERM, signal.SIGINT):  # the daemon stops us with SIGTERM
            unix_signal_add(GLib.PRIORITY_HIGH, sig, self.on_close)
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

    def on_key(self, _ctl, keyval, keycode, state):
        if self.control.active and keyval != Gdk.KEY_F11 and not (
                keyval == Gdk.KEY_q and state & Gdk.ModifierType.CONTROL_MASK):
            code = CONTROL_KEYS.get(keyval) or Gdk.keyval_to_unicode(keyval)
            if code:
                self.keys_down[keycode] = code
                self.control.send(wfd.uibc_key(wfd.UIBC_KEY_DOWN, code))
                return True
            return False
        if keyval in (Gdk.KEY_F11, Gdk.KEY_f):
            self.toggle_fullscreen()
        elif keyval == Gdk.KEY_Escape and self.window.is_fullscreen():
            self.window.unfullscreen()
        elif keyval == Gdk.KEY_q and state & Gdk.ModifierType.CONTROL_MASK:
            self.on_close()
        else:
            return False
        return True

    def on_key_released(self, _ctl, _keyval, keycode, _state):
        code = self.keys_down.pop(keycode, None)
        if code:
            self.control.send(wfd.uibc_key(wfd.UIBC_KEY_UP, code))

    # ---- phone control (UIBC) --------------------------------------------------------
    def _add_control_handlers(self, widget):
        drag = Gtk.GestureDrag(button=Gdk.BUTTON_PRIMARY)  # mouse and touchscreen
        drag.connect("drag-begin", self.on_drag_begin)
        drag.connect("drag-update", lambda g, dx, dy: self.on_drag(wfd.UIBC_MOVE, dx, dy))
        drag.connect("drag-end", lambda g, dx, dy: self.on_drag(wfd.UIBC_UP, dx, dy))
        widget.add_controller(drag)
        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.BOTH_AXES
                                           | Gtk.EventControllerScrollFlags.DISCRETE)
        scroll.connect("scroll", self.on_scroll)
        widget.add_controller(scroll)
        self._drag_start = None

    def to_video(self, x, y, clamp=False):
        """Window point -> pixel in the phone's video frame, or None outside it
        (the picture is letterboxed to keep the aspect ratio)."""
        paintable = self.picture.get_paintable()
        vw, vh = paintable.get_intrinsic_width(), paintable.get_intrinsic_height()
        w, h = self.picture.get_width(), self.picture.get_height()
        if vw <= 0 or vh <= 0 or w <= 0 or h <= 0:
            return None
        scale = min(w / vw, h / vh)
        vx = (x - (w - vw * scale) / 2) / scale
        vy = (y - (h - vh * scale) / 2) / scale
        if not clamp and not (0 <= vx < vw and 0 <= vy < vh):
            return None
        return (min(max(round(vx), 0), vw - 1), min(max(round(vy), 0), vh - 1))

    def on_drag_begin(self, _gesture, x, y):
        self._drag_start = None
        if not self.control.active:
            return
        point = self.to_video(x, y)
        if point:
            self._drag_start = (x, y)
            self.control.send(wfd.uibc_pointer(wfd.UIBC_DOWN, *point))

    def on_drag(self, kind, dx, dy):
        if not (self._drag_start and self.control.active):
            return
        point = self.to_video(self._drag_start[0] + dx, self._drag_start[1] + dy, clamp=True)
        if point:
            self.control.send(wfd.uibc_pointer(kind, *point))
        if kind == wfd.UIBC_UP:
            self._drag_start = None

    def on_scroll(self, _ctl, dx, dy):
        if not self.control.active:
            return False
        if dy:
            self.control.send(wfd.uibc_scroll(wfd.UIBC_VSCROLL, dy))
        if dx:
            self.control.send(wfd.uibc_scroll(wfd.UIBC_HSCROLL, dx))
        return True

    def _watch_stdin(self):
        """The daemon passes 'uibc IP:PORT' / 'uibc off' when the phone changes it."""
        try:
            stream = Gio.DataInputStream.new(UnixInputStream.new(0, False))
        except (TypeError, GLib.Error):
            return

        def got_line(s, res):
            try:
                line, _ = s.read_line_finish_utf8(res)
            except GLib.Error:
                return
            if line is None:
                return
            cmd, _, arg = line.strip().partition(" ")
            if cmd == "uibc":
                target = parse_target(arg)
                print(f"castd-player: phone control {'on' if target else 'off'}", flush=True)
                self.control.connect(target)
            s.read_line_async(GLib.PRIORITY_DEFAULT, None, got_line)
        stream.read_line_async(GLib.PRIORITY_DEFAULT, None, got_line)

    def on_audio_in(self, _pad, _info):
        self.audio["in"] += 1  # audio buffers out of the demuxer
        return Gst.PadProbeReturn.OK

    def on_audio_overrun(self, _queue):
        self.audio["overruns"] += 1  # queue full: oldest audio gets dropped (leaky)

    def on_audio_buffer(self, pad, info):
        """How early (+) or late (-) each audio buffer reaches the sink relative to
        when it must play (running time + pipeline latency)."""
        a = self.audio
        a["n"] += 1
        buf = info.get_buffer()
        seg_ev = pad.get_sticky_event(Gst.EventType.SEGMENT, 0)
        clock = self.pipeline.get_clock() if self.pipeline else None
        lat_ms = getattr(self, "_last_latency", None)
        if not (seg_ev and clock and lat_ms is not None and buf.pts != Gst.CLOCK_TIME_NONE):
            return Gst.PadProbeReturn.OK
        rt = seg_ev.parse_segment().to_running_time(Gst.Format.TIME, buf.pts)
        if rt == Gst.CLOCK_TIME_NONE or rt >= 2**63:  # NONE or negative
            return Gst.PadProbeReturn.OK
        now = clock.get_time() - self.pipeline.get_base_time()
        margin_ms = (rt - now) / Gst.MSECOND + lat_ms
        if margin_ms < 0:
            a["late"] += 1
        a["min"] = margin_ms if a["min"] is None else min(a["min"], margin_ms)
        a["max"] = margin_ms if a["max"] is None else max(a["max"], margin_ms)
        return Gst.PadProbeReturn.OK

    def report_stats(self):
        """Every 10 s: network loss/lateness and frame drops, for diagnosing stutter."""
        if not self.pipeline:
            return False
        parts = []
        jbuf = self.pipeline.get_by_name("jbuf")
        if jbuf:
            st = jbuf.get_property("stats")
            vals = {k: st.get_uint64(k)[1] for k in ("num-pushed", "num-lost", "num-late")}
            parts.append(f"packets {vals['num-pushed']} received, {vals['num-lost']} lost, "
                         f"{vals['num-late']} late")
        st = self.video_sink.get_property("stats")
        parts.append(f"frames {st.get_uint64('rendered')[1]} shown, "
                     f"{st.get_uint64('dropped')[1]} dropped")
        a = getattr(self, "audio", None)
        if a and not a["n"] and a["in"]:
            parts.append(f"audio: {a['in']} from demuxer, none played")
            a["in"] = 0
        if a and a["n"]:
            margin = (f"margin {a['min']:.0f}..{a['max']:.0f} ms" if a["min"] is not None
                      else "margin n/a")
            parts.append(f"audio {a['in']} in, {a['n']} played, {a['late']} late, "
                         f"{a['overruns']} queue overruns, {margin}")
            a.update(n=0, late=0, overruns=0, min=None, max=None, **{"in": 0})  # per 10 s window
        if self.control.target or self.control.sent:
            parts.append(f"phone control: {self.control.sent} input events sent")
        print("castd-player: stats: " + "; ".join(parts), flush=True)
        return True

    def report_latency(self):
        if not self.pipeline:
            return False
        q = Gst.Query.new_latency()
        if self.pipeline.query(q):
            ms = q.parse_latency()[1] // Gst.MSECOND
            if ms != getattr(self, "_last_latency", None):
                self._last_latency = ms
                print(f"castd-player: pipeline latency {ms} ms", flush=True)
        return False

    def on_message(self, _bus, msg):
        if msg.type == Gst.MessageType.LATENCY:
            self.pipeline.recalculate_latency()
            GLib.timeout_add(500, self.report_latency)
        elif msg.type == Gst.MessageType.ERROR:
            err, debug = msg.parse_error()
            print(f"castd-player: playback error: {err.message} ({debug})", file=sys.stderr)
            self.exit_code = 2
            self.on_close()
        elif msg.type == Gst.MessageType.WARNING:
            err, debug = msg.parse_warning()
            print(f"castd-player: warning from {msg.src.get_name()}: {err.message} ({debug})",
                  flush=True)
        elif msg.type == Gst.MessageType.EOS:
            self.on_close()

    def on_close(self, *_):
        if self.pipeline:
            self.report_stats()  # the last window, also for sessions shorter than 10 s
            self.pipeline.set_state(Gst.State.NULL)
            self.pipeline = None
        self.control.close()
        self.quit()
        return False


def main():
    ap = argparse.ArgumentParser(prog="castd-player")
    ap.add_argument("--title", default="Phone")
    ap.add_argument("--port", type=int, default=wfd.RTP_PORT)
    ap.add_argument("--latency", type=int, default=80, help="jitter buffer in ms")
    ap.add_argument("--fullscreen", action="store_true")
    ap.add_argument("--uibc", help="send input to the phone at IP:PORT (Miracast UIBC)")
    ap.add_argument("--no-gl", action="store_true", help="convert video on the CPU")
    ap.add_argument("--no-sync", action="store_true",
                    help="show frames as they arrive (lowest delay, audio not aligned)")
    args = ap.parse_args()
    Gst.init(None)
    app = PlayerApp(args)
    app.run([sys.argv[0]])
    sys.exit(app.exit_code)


if __name__ == "__main__":
    main()
