"""castd player window: receives the Miracast stream and shows it.

Run by the daemon as a separate process (so a GPU/GStreamer crash can't take
the daemon down):  python3 -m castd.player_app --title "Phone name"

Keys: F11 / double-click toggle fullscreen, Esc leaves fullscreen, Ctrl+S saves a
screenshot, Ctrl+R starts/stops recording, Ctrl+Q or closing the window ends the
session. Exit code 0 = closed by the user,
2 = playback error.

Phone control (castd/control.py): over Miracast input with --uibc IP:PORT (or
"uibc IP:PORT" / "uibc off" lines on stdin from the daemon) and, with
--control, over USB debugging (adb), the fallback when Miracast input isn't
there. Clicks and drags become taps and swipes, right-click is Back,
middle-click Home, the wheel scrolls, a touchpad pinch or rotate (or Ctrl +
wheel) becomes two fingers (Miracast input only), typing goes to the phone. Then only F11 (fullscreen) and Ctrl+Q stay local.
"""
import argparse
import math
import os
import signal
import sys
import time

import gi

gi.require_version("Gst", "1.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Graphene", "1.0")
from gi.repository import Gdk, Gio, GLib, Graphene, Gst, Gtk  # noqa: E402

from . import capture, control, frame_box, wfd  # noqa: E402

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
# Show each frame as soon as it is decoded: by default NVDEC holds a few frames back
# for smoother pipelining.
DECODER_OPTIONS = {"nvh264dec": "max-display-delay=0"}
BOX_W, BOX_H = 384, 216  # grey copy for finding the phone's screen in the frame
FOCUS_CLICK_S = 0.3      # a click this soon after the window came to the front only focuses it
LOW_DELAY_SLACK_MS = 40  # see PlayerApp.update_low_delay
AUDIO_DECODERS = ("fdkaacdec", "avdec_aac", "faad")
# tsdemux names Wi-Fi Display LPCM (stream type 0x83) audio/x-private2-lpcm
LPCM_CAPS = ("audio/x-private2-lpcm", "audio/x-private-ts-lpcm", "audio/x-private1-lpcm",
             "audio/x-lpcm")

CSS = b"""
window.castd-player { background: black; }
.castd-hint { color: #bbbbbb; font-size: 15px; }
.castd-status { color: white; background: rgba(0,0,0,0.7); border-radius: 8px;
                padding: 6px 12px; margin: 16px; font-size: 13px; }
"""


def first_available(names):
    for name in names:
        if Gst.ElementFactory.find(name):
            return name
    return None


def build_pipeline(port, latency_ms, video_sink, gl=True, sync=True, audio="aac", rtp_fd=None):
    """Return (pipeline, decoder name). The video branch goes to the caller's sink.

    A/V sync: both sinks play by timestamp against the pipeline clock, so audio
    and video stay aligned (with sync off, video showed instantly while audio sat
    behind ~1 s of buffers). Total delay = jitter buffer + demuxer + sink buffers,
    so those are kept small: tsdemux defaults to 700 ms, the audio sink to 200 ms.
    """
    vdec = first_available(VIDEO_DECODERS)
    if not vdec:
        raise RuntimeError("no H.264 decoder found (install gstreamer1-plugins-bad-free)")
    if audio == "lpcm":
        adec = "dvdlpcmdec" if Gst.ElementFactory.find("dvdlpcmdec") else None
        parse = ""
    elif audio == "aac":
        adec = first_available(AUDIO_DECODERS)
        parse = "aacparse ! "
    else:
        adec = None
    convert = "glupload ! glcolorconvert" if gl else "videoconvert"
    s = "true" if sync else "false"
    desc = (
        f"udpsrc name=rtpsrc port={port} buffer-size=4194304 "
        "caps=\"application/x-rtp,media=video,clock-rate=90000,encoding-name=MP2T\" "
        f"! rtpjitterbuffer name=jbuf latency={latency_ms} drop-on-latency=true "
        # rec_tee: the raw stream for recordings (castd/capture.py)
        "! rtpmp2tdepay ! tee name=rec_tee ! queue max-size-buffers=0 max-size-time=0 "
        "max-size-bytes=0 ! tsdemux name=demux latency=40 "
        # Branches are linked to the demuxer by caps in on_demux_pad (below), not
        # with "demux. !": the demuxer creates its pads in stream order, so a
        # plain "demux." sometimes wired the audio pad into the video branch.
        f"queue name=vqueue max-size-buffers=0 max-size-time=0 ! h264parse ! {vdec} {DECODER_OPTIONS.get(vdec, '')} "
        f"! {convert} ! tee name=vtail "
        # A small grey copy, 4 times a second, for finding the phone's screen inside
        # the frame (castd/frame_box.py). Leaky and unsynced: it never holds up video.
        "vtail. ! queue leaky=downstream max-size-buffers=1 "
        "! videorate drop-only=true max-rate=4 "
        + ("! gldownload " if gl else "")
        + f"! videoscale ! videoconvert ! video/x-raw,format=GRAY8,width={BOX_W},height={BOX_H} "
        "! appsink name=boxsink sync=false async=false max-buffers=1 drop=true "
        "emit-signals=true "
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
                 f"! {parse}{adec} ! audioconvert ! audioresample ! {asink} name=asink ")
    pipeline = Gst.parse_launch(desc)
    if rtp_fd is not None:  # the daemon opened the port before PLAY (castd/player.py)
        pipeline.get_by_name("rtpsrc").set_property("socket", Gio.Socket.new_from_fd(rtp_fd))
    asink_el = pipeline.get_by_name("asink")
    if asink_el and asink_el.find_property("stream-properties"):
        # Our own name in the sound settings. As plain "python3" the system's
        # remembered volume/mute was shared with every Python program, so the tests'
        # mute (below) silenced real casts too (2026-12-07).
        test = bool(os.environ.get("CASTD_MUTE"))
        name = "castd tests" if test else "castd"
        asink_el.set_property("stream-properties", Gst.Structure.new_from_string(
            f'props, application.name="{name}", application.id="{name}", '
            'application.icon-name="video-display"'))
    if os.environ.get("CASTD_MUTE") and asink_el:
        asink_el.set_property("mute", True)  # tests: silent, same timing
    aq = pipeline.get_by_name("aqueue")
    branches = {"video/x-h264": pipeline.get_by_name("vqueue")}
    for kind in (LPCM_CAPS if audio == "lpcm" else ("audio/mpeg",)):
        branches[kind] = aq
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


def parse_target(text):
    """'192.168.49.1:7239' -> ('192.168.49.1', 7239); 'off' or '' -> None."""
    host, _, port = (text or "").strip().rpartition(":")
    return (host, int(port)) if host and port.isdigit() else None


def plog(msg):
    print(f"castd-player: {msg}", flush=True)


class CastView(Gtk.Widget):
    """Shows the phone's screen: the video cropped to where the phone put its
    screen (crop, as fractions of the frame), scaled to fit and centred."""

    def __init__(self, paintable):
        super().__init__()
        self.paintable = paintable
        self.crop = None  # (x, y, w, h) fractions of the frame; None = whole frame
        paintable.connect("invalidate-contents", lambda *_: self.queue_draw())
        paintable.connect("invalidate-size", lambda *_: self.queue_draw())

    def get_paintable(self):
        return self.paintable

    def do_measure(self, _orientation, _for_size):
        return 1, 1, -1, -1  # any size: the window may shrink to the phone's shape

    def crop_px(self):
        """The shown part of the frame in frame pixels (x, y, w, h), or None."""
        vw, vh = self.paintable.get_intrinsic_width(), self.paintable.get_intrinsic_height()
        if vw <= 0 or vh <= 0:
            return None
        fx, fy, fw, fh = self.crop or (0, 0, 1, 1)
        return fx * vw, fy * vh, fw * vw, fh * vh

    def placement(self):
        """(crop rect in frame pixels, scale, x offset, y offset) in the widget."""
        c = self.crop_px()
        w, h = self.get_width(), self.get_height()
        if not c or w <= 0 or h <= 0:
            return None
        s = min(w / c[2], h / c[3])
        return c, s, (w - c[2] * s) / 2, (h - c[3] * s) / 2

    def do_snapshot(self, snap):
        p = self.placement()
        if not p:
            return
        (cx, cy, cw, ch), s, ox, oy = p
        vw, vh = self.paintable.get_intrinsic_width(), self.paintable.get_intrinsic_height()
        snap.push_clip(Graphene.Rect().init(ox, oy, cw * s, ch * s))
        snap.save()
        snap.translate(Graphene.Point().init(ox - cx * s, oy - cy * s))
        self.paintable.snapshot(snap, vw * s, vh * s)
        snap.restore()
        snap.pop()


class PlayerApp(Gtk.Application):
    def __init__(self, args):
        super().__init__(application_id="local.castd.Player",
                         flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.args = args
        self.exit_code = 0
        self.pipeline = None
        self.window = None
        self.video_sink = None
        self.control = None      # Miracast input (castd.control.Uibc), or None
        self.adb = None          # USB debugging (castd.control.Adb), with --control
        self.recorder = None
        self._pending_saves = 0
        self._closing = False
        self.control_shown = None
        self.keys_down = {}      # keycode -> (char, name) sent on press, for the release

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
        picture = CastView(sink.get_property("paintable"))
        picture.set_hexpand(True)
        picture.set_vexpand(True)
        overlay.set_child(picture)
        self.picture = picture
        self.hint = Gtk.Label(label=f"Waiting for video from {self.args.title}…")
        self.hint.add_css_class("castd-hint")
        self.hint.set_can_target(False)  # clicks go through to the picture
        self.status = Gtk.Label(halign=Gtk.Align.CENTER, valign=Gtk.Align.END, visible=False,
                                can_target=False)
        self.status.add_css_class("castd-status")
        overlay.add_overlay(self.hint)
        overlay.add_overlay(self.status)
        win.set_child(overlay)
        self.window = win

        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self.on_key)
        keys.connect("key-released", self.on_key_released)
        win.add_controller(keys)
        clicks = Gtk.GestureClick()
        clicks.connect("pressed", lambda g, n, x, y: n == 2 and not self.ctl()
                       and self.toggle_fullscreen())
        win.add_controller(clicks)
        self._add_control_handlers(picture)
        self.set_control(parse_target(self.args.uibc))
        GLib.timeout_add(500, self._watch_control)
        self._watch_stdin()
        win.connect("close-request", self.on_close)
        self._activated_at = 0.0
        win.connect("notify::is-active", lambda w, _p: w.is_active()
                    and setattr(self, "_activated_at", time.monotonic()))

        try:
            self.pipeline, vdec = build_pipeline(self.args.port, self.args.latency, sink,
                                                 gl=not self.args.no_gl,
                                                 sync=not self.args.no_sync,
                                                 audio=self.args.audio,
                                                 rtp_fd=self.args.rtp_fd)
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
        self.recorder = capture.Recorder(self.pipeline, log=plog)
        self._box_tracker = None  # made with the first frame (needs the stream's size)
        boxsink = self.pipeline.get_by_name("boxsink")
        if boxsink:
            boxsink.connect("new-sample", self.on_box_sample)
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
        # No screen blanking or automatic suspend while the phone is on screen
        self.inhibit_cookie = self.inhibit(
            win, Gtk.ApplicationInhibitFlags.IDLE | Gtk.ApplicationInhibitFlags.SUSPEND,
            f"Showing {self.args.title}'s screen")
        plog("keeping the screen on" if self.inhibit_cookie
             else "keeping the screen on (Wayland idle inhibit only)")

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
        ctrl = state & Gdk.ModifierType.CONTROL_MASK
        if ctrl and keyval in (Gdk.KEY_s, Gdk.KEY_S):
            self.take_screenshot()
            return True
        if ctrl and keyval in (Gdk.KEY_r, Gdk.KEY_R):
            self.toggle_recording()
            return True
        ctl = self.ctl()
        local = keyval == Gdk.KEY_F11 or (keyval == Gdk.KEY_q
                                          and state & Gdk.ModifierType.CONTROL_MASK)
        if ctl and not local:
            if state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.ALT_MASK
                        | Gdk.ModifierType.SUPER_MASK):
                return True  # no shortcuts on the phone side; don't type the letter
            name = Gdk.keyval_name(keyval)
            u = Gdk.keyval_to_unicode(keyval)
            char = chr(u) if u >= 0x20 and u != 0x7F else None
            if ctl.key(True, char=char, name=name):
                self.keys_down[keycode] = (char, name)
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
        sent = self.keys_down.pop(keycode, None)
        if sent and self.ctl():
            self.ctl().key(False, char=sent[0], name=sent[1])

    # ---- phone control -----------------------------------------------------------------
    def ctl(self):
        """The control backend ready to send input, else None. Miracast input wins:
        it is wireless and goes straight into the phone's input system (on a
        Xiaomi Pad 6 it works once "USB debugging (Security settings)" is on);
        USB debugging is the fallback for phones that don't offer it."""
        for backend in (self.control, self.adb):
            if backend and backend.active:
                return backend
        return None

    def set_control(self, uibc_target):
        """Miracast input if the phone offered it; with --control, USB debugging too."""
        if self.args.control and not self.adb:
            self.adb = control.Adb(title=self.args.title, phone_ip=self.args.phone_ip, log=plog)
        old = self.control
        if os.environ.get("CASTD_NO_UIBC"):  # debugging: leave Miracast input to a test tool
            uibc_target = None
        if uibc_target:
            if isinstance(old, control.Uibc) and old.target == uibc_target:
                return
            self.control = control.Uibc(uibc_target, log=plog)
        else:
            self.control = None
        if old:
            old.close()

    def _watch_control(self):
        """Show a short note in the window when control starts working."""
        if not self.pipeline:
            return False
        ctl = self.ctl()
        if ctl is not self.control_shown:
            self.control_shown = ctl
            self.update_low_delay()
            if ctl:
                extra = ", middle-click: Home" if self.home_backend() else ""
                plog(f"phone control active ({ctl.label})")
                self.show_status(f"Controlling the phone ({ctl.label}) · "
                                 f"right-click: Back{extra} · F11: fullscreen")
        return True

    # ---- the phone's shape -------------------------------------------------------------
    def on_box_sample(self, sink):
        """(streaming thread) Where is the phone's screen in this frame?"""
        sample = sink.emit("pull-sample")
        caps = self.pipeline.get_by_name("vtail").get_static_pad("sink").get_current_caps() \
            if self.pipeline else None
        if not sample or not caps:
            return Gst.FlowReturn.OK
        st = caps.get_structure(0)
        frame = (st.get_value("width"), st.get_value("height"))
        buf = sample.get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.FlowReturn.OK
        try:
            gray = bytes(info.data)
        finally:
            buf.unmap(info)
        if len(gray) < BOX_W * BOX_H:
            return Gst.FlowReturn.OK
        dump = os.environ.get("CASTD_BOX_DUMP")  # debugging: what the detector sees
        if dump:
            with open(dump, "wb") as f:
                f.write(b"P5 %d %d 255\n" % (BOX_W, BOX_H) + gray[:BOX_W * BOX_H])
        t = self._box_tracker
        if t is None or t.frame_size != frame:
            t = self._box_tracker = frame_box.BoxTracker((BOX_W, BOX_H), frame)
        new = t.feed(gray[:BOX_W * BOX_H])
        if new:
            GLib.idle_add(self.apply_box, new, frame)
        return Gst.FlowReturn.OK

    def apply_box(self, rect, frame):
        x, y, w, h = rect
        fw, fh = frame
        self.picture.crop = None if (w, h) == (fw, fh) else (x / fw, y / fh, w / fw, h / fh)
        self.picture.queue_draw()
        size = self.fit_window(w / h)
        plog(f"phone screen fills {w}x{h} of the {fw}x{fh} stream"
             + (f"; window now {size[0]}x{size[1]}" if size else ""))
        return False

    def fit_window(self, aspect):
        """Shape the window to the phone's screen, keeping its longer side (so a
        turn of the phone swaps width and height), within the monitor."""
        win = self.window
        if win.is_fullscreen() or win.is_maximized():
            return None
        vw, vh = self.picture.get_width(), self.picture.get_height()
        ww, wh = win.get_width(), win.get_height()
        if vw <= 0 or vh <= 0:
            return None
        extra_w, extra_h = ww - vw, wh - vh   # title bar and borders
        side = max(vw, vh)
        nw, nh = (side, side / aspect) if aspect >= 1 else (side * aspect, side)
        surface = win.get_surface()
        monitor = surface and Gdk.Display.get_default().get_monitor_at_surface(surface)
        if monitor:
            g = monitor.get_geometry()
            k = min(1.0, (g.width * 0.9 - extra_w) / nw, (g.height * 0.85 - extra_h) / nh)
            nw, nh = nw * k, nh * k
        size = (round(nw + extra_w), round(nh + extra_h))
        win.set_default_size(*size)
        return size

    # ---- screenshot / recording -------------------------------------------------------
    def take_screenshot(self):
        path = capture.screenshot_path(self.args.title)
        size = capture.save_screenshot(self.picture.get_paintable(),
                                       self.window.get_renderer(), path,
                                       crop=self.picture.crop_px())
        if size:
            plog(f"screenshot saved: {path} ({size[0]}x{size[1]})")
            self.show_status(f"Screenshot saved to {os.path.basename(os.path.dirname(path))}: "
                             f"{os.path.basename(path)}")
        else:
            plog("screenshot: no picture yet")

    def toggle_recording(self):
        rec = self.recorder
        if not rec:
            return
        if rec.recording:
            self._pending_saves += 1
            rec.stop(on_done=lambda path, secs: GLib.idle_add(self._recording_saved, path))
            self.window.set_title(self.args.title)
            self.show_status("Saving the recording…")
        elif rec.start(capture.recording_path(self.args.title)):
            plog("request keyframe")  # the daemon asks the phone for one: clean start
            self.window.set_title(f"● {self.args.title}")
            self.show_status("● Recording · Ctrl+R to stop", seconds=0)

    def _recording_saved(self, path):
        if self.window:
            self.show_status(f"Recording saved to {os.path.basename(os.path.dirname(path))}: "
                             f"{os.path.basename(path)}")
        self._pending_saves -= 1
        if self._closing and not self._pending_saves:
            self._close_pipeline()
        return False

    def show_status(self, text, seconds=5):
        self.status.set_label(text)
        self.status.set_visible(True)
        if getattr(self, "_status_timer", None):
            GLib.source_remove(self._status_timer)

        def hide():
            self._status_timer = None
            self.status.set_visible(False)
            return False
        self._status_timer = GLib.timeout_add_seconds(seconds, hide) if seconds else None

    def _add_control_handlers(self, widget):
        drag = Gtk.GestureDrag(button=Gdk.BUTTON_PRIMARY)  # mouse and touchscreen
        drag.connect("drag-begin", self.on_drag_begin)
        drag.connect("drag-update", lambda g, dx, dy: self.on_drag(False, dx, dy))
        drag.connect("drag-end", lambda g, dx, dy: self.on_drag(True, dx, dy))
        widget.add_controller(drag)
        buttons = Gtk.GestureClick(button=0)  # right: Back, middle: Home
        buttons.connect("pressed", self.on_button)
        widget.add_controller(buttons)
        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.BOTH_AXES
                                           | Gtk.EventControllerScrollFlags.DISCRETE)
        scroll.connect("scroll", self.on_scroll)
        widget.add_controller(scroll)
        # touchpad pinch and rotate -> two fingers on the phone (Miracast input only)
        zoom, rotate = Gtk.GestureZoom(), Gtk.GestureRotate()
        zoom.group(rotate)
        zoom.connect("begin", self.on_pinch_begin)
        rotate.connect("begin", self.on_pinch_begin)
        zoom.connect("scale-changed", lambda g, scale: self.on_pinch(scale=scale))
        rotate.connect("angle-changed", lambda g, angle, _d: self.on_pinch(angle=angle))
        zoom.connect("end", self.on_pinch_end)
        rotate.connect("end", self.on_pinch_end)
        zoom.connect("cancel", self.on_pinch_end)
        rotate.connect("cancel", self.on_pinch_end)
        widget.add_controller(zoom)
        widget.add_controller(rotate)
        self._pinch = self._wheel = None
        if os.environ.get("CASTD_INPUT_DEBUG"):  # testing: log pointer and touchpad gestures
            self._add_input_debug(widget)
        motion = Gtk.EventControllerMotion()  # where the wheel scrolls
        motion.connect("motion", lambda c, x, y: setattr(self, "_pointer", (x, y)))
        widget.add_controller(motion)
        self._drag_start = None

    def _add_input_debug(self, widget):
        last = [0.0]

        def motion(_c, x, y):
            if time.monotonic() - last[0] > 0.2:
                last[0] = time.monotonic()
                plog(f"debug: pointer at {x:.0f},{y:.0f} of "
                     f"{widget.get_width()}x{widget.get_height()}")
        m = Gtk.EventControllerMotion()
        m.connect("enter", lambda c, x, y: plog(f"debug: pointer entered at {x:.0f},{y:.0f}"))
        m.connect("motion", motion)
        widget.add_controller(m)
        legacy = Gtk.EventControllerLegacy()

        def event(_c, ev):
            t = ev.get_event_type()
            if t in (Gdk.EventType.TOUCHPAD_PINCH, Gdk.EventType.TOUCHPAD_SWIPE):
                plog(f"debug: {t.value_nick} {ev.get_gesture_phase().value_nick} "
                     f"fingers={ev.get_n_fingers()} scale={ev.get_pinch_scale():.2f}")
            return False
        legacy.connect("event", event)
        widget.add_controller(legacy)

    def video_size(self):
        paintable = self.picture.get_paintable()
        return paintable.get_intrinsic_width(), paintable.get_intrinsic_height()

    def to_video(self, x, y, clamp=False):
        """Window point -> pixel in the phone's video frame, or None outside it
        (the picture is letterboxed to keep the aspect ratio)."""
        vw, vh = self.video_size()
        p = self.picture.placement()
        if not p:
            return None
        (cx, cy, cw, ch), scale, ox, oy = p
        vx, vy = cx + (x - ox) / scale, cy + (y - oy) / scale
        if not clamp and not (cx <= vx < cx + cw and cy <= vy < cy + ch):
            return None
        vx, vy = min(max(vx, cx), cx + cw - 1), min(max(vy, cy), cy + ch - 1)
        return (min(max(round(vx), 0), vw - 1), min(max(round(vy), 0), vh - 1))

    def focus_click(self):
        """True for the click that brings the window to the front: it is meant for
        the PC, not a tap on the phone."""
        return (not self.window.is_active()
                or time.monotonic() - self._activated_at < FOCUS_CLICK_S)

    def on_drag_begin(self, _gesture, x, y):
        self._drag_start = None
        if self.focus_click():
            return
        ctl = self.ctl()
        point = self.to_video(x, y) if ctl else None
        if point:
            ctl.set_frame(*self.video_size())
            if ctl.press(*point) is not False:
                self._drag_start = (x, y)

    def on_drag(self, end, dx, dy):
        ctl = self.ctl()
        if not (self._drag_start and ctl):
            return
        point = self.to_video(self._drag_start[0] + dx, self._drag_start[1] + dy, clamp=True)
        if point:
            (ctl.release if end else ctl.move)(*point)
        if end:
            self._drag_start = None

    def on_button(self, gesture, _n, _x, _y):
        ctl = None if self.focus_click() else self.ctl()
        button = gesture.get_current_button()
        if ctl and button == Gdk.BUTTON_SECONDARY:
            ctl.back()
        elif ctl and button == Gdk.BUTTON_MIDDLE and self.home_backend():
            self.home_backend().home()

    def home_backend(self):
        """Miracast input has no Home key; USB debugging does, if it is set up too."""
        for backend in (self.ctl(), self.adb):
            if backend and backend.active and not isinstance(backend, control.Uibc):
                return backend
        return None

    def finger_backend(self):
        """The backend that can put several fingers down: Miracast input."""
        ctl = self.ctl()
        return ctl if ctl and hasattr(ctl, "fingers") else None

    def _two_fingers(self, x, y):
        box = self.picture.crop_px()
        point = self.to_video(x, y, clamp=True)
        return control.TwoFingers(point, box) if box and point else None

    def on_pinch_begin(self, gesture, _seq):
        if self._pinch:
            return
        ctl = self.finger_backend()
        kind = type(gesture).__name__
        if not ctl or self.focus_click():
            plog(f"pinch ({kind}) not sent: "
                 + ("no Miracast input" if not ctl else "window was not active yet"))
            return
        ok, x, y = gesture.get_bounding_box_center()
        if not ok:
            x, y = getattr(self, "_pointer", (0, 0))
        fingers = self._two_fingers(x, y)
        if not fingers:
            plog(f"pinch ({kind}) not sent: no picture yet")
            return
        self._pinch = {"ctl": ctl, "fingers": fingers, "scale": 1.0, "angle": 0.0, "moves": 0}
        plog(f"pinch ({kind}): two fingers down at {fingers.points()}")
        ctl.fingers("down", fingers.points())

    def on_pinch(self, scale=None, angle=None):
        p = self._pinch
        if not p:
            return
        if scale is not None:
            p["scale"] = scale
        if angle is not None:
            # GestureRotate's angle is absolute; count from where it began
            p.setdefault("angle0", angle)
            p["angle"] = angle - p["angle0"]
        p["moves"] += 1
        p["ctl"].fingers("move", p["fingers"].points(p["scale"], p["angle"]))

    def on_pinch_end(self, _gesture, _seq):
        p, self._pinch = self._pinch, None
        if p:
            p["ctl"].fingers("up", p["fingers"].points(p["scale"], p["angle"]))
            plog(f"pinch: lifted after {p['moves']} moves, scale {p['scale']:.2f}, "
                 f"turned {math.degrees(p['angle']):.0f} degrees")

    def wheel_pinch(self, dy):
        now = time.monotonic()
        if self._wheel and self._wheel.send.__self__ is not self.finger_backend():
            self._wheel = None  # control changed under it
        if not self._wheel:
            fingers = self._two_fingers(*getattr(self, "_pointer", (0, 0)))
            if not fingers or self._pinch:
                return
            self._wheel = control.WheelPinch(fingers, self.finger_backend().fingers, now)

            def tick():
                w = self._wheel
                if w and w.tick(time.monotonic()):
                    return True
                if w is self._wheel:
                    self._wheel = None
                return False
            GLib.timeout_add(round(control.WheelPinch.TICK * 1000), tick)
        self._wheel.notch(dy, now)

    def on_scroll(self, ctl_, dx, dy):
        ctl = self.ctl()
        if not ctl:
            return False
        state = ctl_.get_current_event_state()
        if state & Gdk.ModifierType.CONTROL_MASK and dy and self.finger_backend():
            # Ctrl + wheel: pinch zoom, for a mouse (up = zoom in)
            self.wheel_pinch(dy)
            return True
        x, y = getattr(self, "_pointer", (0, 0))
        point = self.to_video(x, y, clamp=True) or (0, 0)
        ctl.set_frame(*self.video_size())
        ctl.scroll(*point, dx, dy)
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
                plog(f"phone {'offers' if target else 'withdrew'} Miracast input")
                self.set_control(target)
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
        for backend in (self.adb, self.control):
            if backend and (backend.sent or backend is self.ctl()):
                parts.append(f"phone control ({backend.label}): "
                             f"{backend.sent} input events sent")
        print("castd-player: stats: " + "; ".join(parts), flush=True)
        return True

    def update_low_delay(self):
        """While the phone is being controlled, show the picture as soon as it can be
        shown instead of holding it back to match the sound.

        In sync, every frame waits for the whole pipeline latency, most of which is
        there for audio (the demuxer's allowance and the sound card's buffer): on a
        Xiaomi Pad 6 your tap showed on the tablet well before it showed here.
        Frames keep LOW_DELAY_SLACK_MS of it for decoding and Wi-Fi hiccups; the
        sound then trails the picture by the rest."""
        sink = getattr(self, "video_sink", None)
        latency = getattr(self, "_last_latency", None)
        if not sink or latency is None:
            return
        ahead = max(0, latency - LOW_DELAY_SLACK_MS) if self.ctl() else 0
        if ahead != getattr(self, "_video_ahead", 0):
            self._video_ahead = ahead
            sink.set_property("ts-offset", -ahead * Gst.MSECOND)
            state = f"on: picture shown {ahead} ms ahead of the sound" if ahead else "off"
            print(f"castd-player: low delay {state}", flush=True)

    def report_latency(self):
        if not self.pipeline:
            return False
        q = Gst.Query.new_latency()
        if self.pipeline.query(q):
            ms = q.parse_latency()[1] // Gst.MSECOND
            parts = []  # what each sink is fed with: the largest sets the pipeline's
            for name in ("videosink", "asink"):
                el = self.pipeline.get_by_name(name)
                peer = el.get_static_pad("sink").get_peer() if el else None
                bq = Gst.Query.new_latency()
                if peer and peer.query(bq):
                    parts.append(f"{'video' if name == 'videosink' else 'audio'} "
                                 f"{bq.parse_latency()[1] // Gst.MSECOND} ms upstream")
            if ms != getattr(self, "_last_latency", None):
                self._last_latency = ms
                extra = f" ({', '.join(parts)})" if parts else ""
                print(f"castd-player: pipeline latency {ms} ms{extra}", flush=True)
                self.update_low_delay()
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
        if self._closing:
            return False
        if self.recorder and self.recorder.recording:
            # finish the file first; quit once it is saved
            self._pending_saves += 1
            self.recorder.stop(on_done=lambda path, secs: GLib.idle_add(self._recording_saved,
                                                                        path))
            self._closing = True
            if self.window:
                self.window.set_visible(False)
            GLib.timeout_add_seconds(1, self._close_pipeline)
            return True
        return self._close_pipeline()

    def _close_pipeline(self):
        if getattr(self, "inhibit_cookie", 0):
            self.uninhibit(self.inhibit_cookie)
            self.inhibit_cookie = 0
        if self.pipeline:
            self.report_stats()  # the last window, also for sessions shorter than 10 s
            self.pipeline.set_state(Gst.State.NULL)
            self.pipeline = None
        for backend in (self.adb, self.control):
            if backend:
                backend.close()
        self.adb = self.control = None
        if not self._pending_saves:
            self.quit()
        return False


def main():
    ap = argparse.ArgumentParser(prog="castd-player")
    ap.add_argument("--title", default="Phone")
    ap.add_argument("--port", type=int, default=wfd.RTP_PORT)
    ap.add_argument("--rtp-fd", type=int, help="an already bound UDP socket to read from")
    ap.add_argument("--latency", type=int, default=80, help="jitter buffer in ms")
    ap.add_argument("--fullscreen", action="store_true")
    ap.add_argument("--audio", choices=["aac", "lpcm", "none"], default="aac",
                    help="audio codec the phone chose")
    ap.add_argument("--uibc", help="send input to the phone at IP:PORT (Miracast UIBC)")
    ap.add_argument("--control", action="store_true",
                    help="control the phone: Miracast input if offered, else USB debugging")
    ap.add_argument("--phone-ip", help="phone address, to try adb over Wi-Fi (port 5555)")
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
