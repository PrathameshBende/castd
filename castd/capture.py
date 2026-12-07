"""Screenshots and recordings of the mirrored screen.

Screenshot: the picture currently shown, at the stream's resolution, as PNG in
Pictures/Screenshots (where GNOME puts its own).

Recording: the phone's MPEG-TS stream is written as it arrives (no re-encoding,
so it costs almost no CPU) from a tee in front of the demuxer; when it stops,
the file is remuxed to MP4 in Videos/Screencasts. If remuxing fails (or the
audio isn't AAC), the .ts file is kept: it plays in Videos, mpv and VLC.
"""
import os
import threading
import time

import gi

gi.require_version("Gst", "1.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Graphene", "1.0")
from gi.repository import GLib, Graphene, Gst, Gtk  # noqa: E402


def _user_dir(kind, fallback, sub):
    base = GLib.get_user_special_dir(kind) or os.path.join(GLib.get_home_dir(), fallback)
    path = os.path.join(base, sub)
    os.makedirs(path, exist_ok=True)
    return path


def _stamp(title):
    safe = "".join(c for c in title if c not in '/\\:*?"<>|').strip() or "Phone"
    return f"{safe} {time.strftime('%Y-%m-%d %H-%M-%S')}"


def screenshot_path(title):
    return os.path.join(_user_dir(GLib.UserDirectory.DIRECTORY_PICTURES, "Pictures",
                                  "Screenshots"), _stamp(title) + ".png")


def recording_path(title):
    return os.path.join(_user_dir(GLib.UserDirectory.DIRECTORY_VIDEOS, "Videos",
                                  "Screencasts"), _stamp(title) + ".ts")


def save_screenshot(paintable, renderer, path, crop=None):
    """Render the paintable's current frame at its own size into a PNG, only the
    part crop=(x, y, w, h) (the phone's screen without the black bars) if given.
    Returns (width, height) or None when there is no picture yet."""
    w, h = paintable.get_intrinsic_width(), paintable.get_intrinsic_height()
    if w <= 0 or h <= 0:
        return None
    snap = Gtk.Snapshot()
    paintable.snapshot(snap, w, h)
    node = snap.to_node()
    if node is None:
        return None
    x, y, cw, ch = [round(v) for v in crop] if crop else (0, 0, w, h)
    texture = renderer.render_texture(node, Graphene.Rect().init(x, y, cw, ch))
    if not texture.save_to_png(path):
        return None
    return cw, ch


class Recorder:
    """Branch off the stream's tee into a file while recording."""

    def __init__(self, pipeline, tee_name="rec_tee", log=print):
        self.pipeline, self.log = pipeline, log
        self.tee = pipeline.get_by_name(tee_name)
        self.branch = None   # (tee pad, queue, filesink)
        self.path = None
        self.started = None

    @property
    def recording(self):
        return self.branch is not None

    def start(self, path):
        if self.recording or not self.tee:
            return False
        queue = Gst.ElementFactory.make("queue")
        queue.set_property("max-size-time", 0)
        queue.set_property("max-size-buffers", 0)
        queue.set_property("max-size-bytes", 64 * 1024 * 1024)
        sink = Gst.ElementFactory.make("filesink")
        sink.set_property("location", path)
        sink.set_property("async", False)
        sink.set_property("sync", False)
        self.pipeline.add(queue)
        self.pipeline.add(sink)
        queue.link(sink)
        sink.sync_state_with_parent()
        queue.sync_state_with_parent()
        pad = self.tee.request_pad_simple("src_%u")
        pad.link(queue.get_static_pad("sink"))
        self.branch, self.path, self.started = (pad, queue, sink), path, time.monotonic()
        self.log(f"recording to {path}")
        return True

    def stop(self, on_done=None):
        """Detach the branch; then remux to MP4 in the background.
        on_done(final_path, seconds) is called from a worker thread."""
        if not self.recording:
            return
        pad, queue, sink = self.branch
        self.branch = None
        path, seconds = self.path, time.monotonic() - self.started

        def detach(tee_pad, _info):
            tee_pad.unlink(queue.get_static_pad("sink"))
            self.tee.release_request_pad(tee_pad)
            GLib.idle_add(finish)
            return Gst.PadProbeReturn.REMOVE

        def finish():
            for el in (queue, sink):
                el.set_state(Gst.State.NULL)
                self.pipeline.remove(el)
            threading.Thread(target=lambda: self._finalize(path, seconds, on_done),
                             daemon=True).start()
            return False

        if self.pipeline.get_state(0)[1] == Gst.State.PLAYING:
            pad.add_probe(Gst.PadProbeType.IDLE, detach)
        else:
            detach(pad, None)

    def _finalize(self, path, seconds, on_done):
        mp4 = os.path.splitext(path)[0] + ".mp4"
        final = path
        if remux_to_mp4(path, mp4):
            os.unlink(path)
            final = mp4
        self.log(f"recording saved: {final} ({seconds:.0f} s)")
        if on_done:
            on_done(final, seconds)


LPCM_KINDS = ("audio/x-private2-lpcm", "audio/x-private-ts-lpcm", "audio/x-private1-lpcm",
              "audio/x-lpcm")


def remux_to_mp4(src, dst, timeout=600):
    """MPEG-TS (H.264 + AAC or LPCM) -> MP4; video is not re-encoded, LPCM audio
    becomes AAC. True on success."""
    pipe = Gst.Pipeline.new("remux")
    elements = {name: Gst.ElementFactory.make(factory, name) for name, factory in (
        ("src", "filesrc"), ("demux", "tsdemux"), ("mux", "mp4mux"), ("sink", "filesink"))}
    if not all(elements.values()):
        return False
    elements["src"].set_property("location", src)
    elements["sink"].set_property("location", dst)
    for el in elements.values():
        pipe.add(el)
    elements["src"].link(elements["demux"])
    elements["mux"].link(elements["sink"])
    linked = set()
    unsupported = []

    def on_pad(_demux, pad):
        caps = pad.get_current_caps() or pad.query_caps(None)
        kind = caps.get_structure(0).get_name() if caps and caps.get_size() else ""
        chain = {"video/x-h264": ["h264parse"], "audio/mpeg": ["aacparse"]}.get(kind)
        if kind in LPCM_KINDS:  # PCM can't go into MP4 as is here: encode it to AAC
            chain = ["dvdlpcmdec", "audioconvert", "audioresample", "fdkaacenc", "aacparse"]
        if not chain or not all(Gst.ElementFactory.find(f) for f in chain):
            unsupported.append(kind)
            return
        family = kind.split("/")[0]
        if family in linked:  # a newer program replaced the first one: keep the first
            return
        linked.add(family)
        els = [Gst.ElementFactory.make("queue")] + [Gst.ElementFactory.make(f) for f in chain]
        for el in els:
            pipe.add(el)
        for a, b in zip(els, els[1:]):
            a.link(b)
        mux_pad = elements["mux"].request_pad_simple("video_%u" if family == "video"
                                                     else "audio_%u")
        els[-1].get_static_pad("src").link(mux_pad)
        for el in els:
            el.sync_state_with_parent()
        pad.link(els[0].get_static_pad("sink"))

    elements["demux"].connect("pad-added", on_pad)
    pipe.set_state(Gst.State.PLAYING)
    msg = pipe.get_bus().timed_pop_filtered(timeout * Gst.SECOND,
                                            Gst.MessageType.EOS | Gst.MessageType.ERROR)
    ok = bool(msg and msg.type == Gst.MessageType.EOS and "video" in linked
              and not [k for k in unsupported if k.startswith("audio")])
    pipe.set_state(Gst.State.NULL)
    if not ok and os.path.exists(dst):
        os.unlink(dst)
    return ok
