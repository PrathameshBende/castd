#!/usr/bin/env python3
"""Dummy phone: a software Miracast source for testing castd without a phone.

It plays the part of the Xiaomi 14 Civi after Wi-Fi Direct pairing: asks castd
to connect (castd-daemon --dev, DevRequest over D-Bus), runs the RTSP source
side in the same message order the real phone uses, then streams a test
pattern (moving ball + clock) with ticking audio as H.264/AAC in MPEG-TS/RTP.

  python3 tools/dummy_phone.py --duration 30
  python3 tools/dummy_phone.py --mode 720p30 --keepalive 5 --end hangup
  python3 tools/dummy_phone.py --uibc 7239     # accept input from castd, log it

Exit code 0 when the session ran and ended as asked, 1 otherwise.
"""
import argparse
import errno
import re
import select
import socket
import struct
import sys
import threading
import time

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import Gio, GLib, Gst, GstVideo  # noqa: E402

# Every progressive CEA mode castd advertises (castd/wfd.py; interlaced ones are
# skipped: phones don't send them). name -> (width, height, fps, wfd_video_formats)
CEA_INTERLACED = {2, 4, 9, 14}


SSRC = 0x0CA57D
PROBE_PACKETS = 5


def receiver_port_open(host, port, count=PROBE_PACKETS, gap=0.04):
    """Send the first packets the way Xiaomi phones do, from a connected UDP socket.
    If nothing has the receiver's port open yet, the receiver answers "port
    unreachable" and the socket reports ECONNREFUSED; those phones then end the
    cast on the spot. The packets carry MPEG-TS null packets, which the receiver
    discards."""
    null_ts = b"\x47\x1f\xff\x10" + b"\xff" * 184
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, port))
        for seq in range(count):
            s.send(struct.pack(">BBHII", 0x80, 33, seq, 90000, SSRC) + null_ts)
            time.sleep(gap)
        return s.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR) != errno.ECONNREFUSED
    except ConnectionRefusedError:
        return False
    finally:
        s.close()


def _modes():
    sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.dirname(
        __import__("os").path.abspath(__file__))))
    from castd.wfd import CEA_MODES
    modes = {}
    for bit, (w, h, fps) in enumerate(CEA_MODES):
        if bit not in CEA_INTERLACED:
            name = f"{h}p{fps}" if w in (1280, 1920) else f"{w}x{h}p{fps}"
            modes[name] = (w, h, fps, f"00 00 01 10 {1 << bit:08x} 00000000 "
                                              "00000000 00 0000 0000 00 none none")
    return modes


MODES = _modes()
URL = "rtsp://255.255.255.255/wfd1.0/streamid=0"
SESSION = "6B8B4567"


def log(msg):
    print(time.strftime("%H:%M:%S"), "phone:", msg, flush=True)


def first_element(names):
    return next((n for n in names if Gst.ElementFactory.find(n)), None)


CODE_BITS = 24


def draw_clock_code(_overlay, cr, _timestamp, _duration):
    """Draw the wall clock (ms, low 24 bits) as a row of squares along the bottom
    of the frame: white = 1, grey = 0. tools/measure_delay.py reads it back from
    screenshots of castd's window to get the true screen-to-screen delay."""
    ms = int(time.time() * 1000) & ((1 << CODE_BITS) - 1)
    target = cr.get_target()
    w, h = target.get_width(), target.get_height()
    size = w / CODE_BITS
    for i in range(CODE_BITS):
        bit = (ms >> (CODE_BITS - 1 - i)) & 1
        cr.set_source_rgb(*(1, 1, 1) if bit else (0.3, 0.3, 0.3))
        cr.rectangle(i * size, h - size, size, size)
        cr.fill()


class Sender:
    """GStreamer pipeline: test video + audio -> H.264/AAC -> MPEG-TS -> RTP/UDP."""

    def __init__(self, host, port, width, height, fps, clock_code=False, aspect=None):
        venc = first_element(["nvh264enc", "x264enc", "openh264enc"])
        aenc = first_element(["fdkaacenc", "avenc_aac", "voaacenc"])
        if not venc or not aenc:
            raise RuntimeError("need an H.264 and an AAC encoder (gstreamer1-plugins-bad-free)")
        venc_opts = {
            "nvh264enc": f"preset=low-latency-hq bframes=0 gop-size={fps}",
            "x264enc": f"tune=zerolatency speed-preset=ultrafast key-int-max={fps}",
            "openh264enc": "",
        }[venc]
        desc = (
            f"videotestsrc is-live=true pattern=ball {self._background(aspect)}"
            + self._picture(width, height, fps, aspect)
            + ("! videoconvert ! cairooverlay name=code " if clock_code else "")
            + f"! videoconvert ! {venc} name=venc {venc_opts} "
            "! video/x-h264,profile=constrained-baseline ! h264parse config-interval=-1 "
            "! queue ! mpegtsmux name=mux alignment=7 "
            f"! rtpmp2tpay ssrc={SSRC} seqnum-offset={PROBE_PACKETS} "
            f"! udpsink host={host} port={port} sync=false "
            "audiotestsrc is-live=true wave=ticks volume=0.4 "
            f"! audioconvert ! audio/x-raw,rate=48000,channels=2 ! {aenc} ! aacparse "
            "! queue ! mux."
        )
        self.pipeline = Gst.parse_launch(desc)
        self.venc = self.pipeline.get_by_name("venc")
        if clock_code:
            self.pipeline.get_by_name("code").connect("draw", draw_clock_code)
        self.encoder = venc

    @staticmethod
    def _background(aspect):
        """A pillarboxed screen gets a grey background, so castd can tell the
        black bars from the screen (a real screen is rarely black edge to edge)."""
        return "background-color=0xff505050 " if aspect else ""

    @staticmethod
    def _picture(width, height, fps, aspect):
        """Caps for the test picture; a tablet's 16:10 screen is pillarboxed into
        the 16:9 stream, as a real tablet does."""
        clock = "! timeoverlay font-desc=\"Sans 48\" halignment=center valignment=center "
        if not aspect:
            return f"! video/x-raw,width={width},height={height},framerate={fps}/1 {clock}"
        aw, ah = (int(x) for x in aspect.split(":"))
        inner = int(height * aw / ah) // 2 * 2
        side = max(0, (width - inner) // 2)
        # CPU-bound: the dummy keeps up at 30 fps; at 1080p60 it falls behind
        # real time (late frames get dropped by castd, correctly).
        # the clock is drawn on the screen, before the bars: a phone never draws on them
        return (f"! video/x-raw,width={inner},height={height},framerate={fps}/1 {clock}"
                f"! videobox left=-{side} right=-{width - inner - side} fill=black ")

    def start(self):
        self.pipeline.set_state(Gst.State.PLAYING)

    def keyframe(self):
        ev = GstVideo.video_event_new_upstream_force_key_unit(Gst.CLOCK_TIME_NONE, True, 0)
        self.venc.get_static_pad("src").send_event(ev)

    def stop(self):
        self.pipeline.set_state(Gst.State.NULL)


class LpcmSender:
    """Like Sender, but with LPCM audio packed the way Android's Wi-Fi Display
    source does (tools/tsmux.py), which GStreamer's muxer can't produce; the TS
    packets go out in RTP from here."""

    def __init__(self, host, port, width, height, fps, aspect=None):
        sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.abspath(__file__)))
        from tsmux import TsMux
        venc = first_element(["nvh264enc", "x264enc", "openh264enc"])
        venc_opts = {
            "nvh264enc": f"preset=low-latency-hq bframes=0 gop-size={fps}",
            "x264enc": f"tune=zerolatency speed-preset=ultrafast key-int-max={fps}",
            "openh264enc": "",
        }[venc]
        desc = (
            f"videotestsrc is-live=true pattern=ball {Sender._background(aspect)}"
            + Sender._picture(width, height, fps, aspect)
            + f"! videoconvert ! {venc} name=venc {venc_opts} "
            "! video/x-h264,profile=constrained-baseline ! h264parse config-interval=-1 "
            "! video/x-h264,stream-format=byte-stream,alignment=au "
            "! appsink name=v sync=false max-buffers=60 "
            "audiotestsrc is-live=true wave=ticks volume=0.4 samplesperbuffer=480 "
            "! audio/x-raw,format=S16BE,rate=48000,channels=2,layout=interleaved "
            "! appsink name=a sync=false max-buffers=100"
        )
        self.pipeline = Gst.parse_launch(desc)
        self.venc = self.pipeline.get_by_name("venc")
        self.encoder = venc + " + LPCM"
        self.mux = TsMux()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.dest = (host, port)
        self.seq = PROBE_PACKETS
        self.lock = threading.Lock()
        self.running = False
        self.last_psi = 0
        self.t0 = None

    def _clock90(self):
        return int((time.monotonic() - self.t0) * 90000) + 90000

    def _send(self, packets):
        now = time.monotonic()
        if now - self.last_psi > 0.1:
            packets = self.mux.psi() + packets
            self.last_psi = now
        for i in range(0, len(packets), 7):
            payload = b"".join(packets[i:i + 7])
            rtp = struct.pack(">BBHII", 0x80, 33, self.seq & 0xFFFF,
                              self._clock90() & 0xFFFFFFFF, SSRC) + payload
            self.seq += 1
            self.sock.sendto(rtp, self.dest)

    def _pump(self, name):
        sink = self.pipeline.get_by_name(name)
        while self.running:
            sample = sink.emit("try-pull-sample", 200 * Gst.MSECOND)
            if not sample:
                continue
            buf = sample.get_buffer()
            data = buf.extract_dup(0, buf.get_size())
            # Running time (encoders offset their timestamps by 1000 h); then
            # PTS = capture time + 200 ms, PCR = now, so the PCR stays behind
            rt = sample.get_segment().to_running_time(Gst.Format.TIME, buf.pts)
            pts = 90000 + 18000 + rt * 9 // 100000
            with self.lock:
                if name == "v":
                    self._send(self.mux.video(pts, data, pcr=self._clock90()))
                else:
                    self._send(self.mux.lpcm(pts, data))

    def start(self):
        self.t0 = time.monotonic()
        self.running = True
        self.pipeline.set_state(Gst.State.PLAYING)
        for name in ("v", "a"):
            threading.Thread(target=self._pump, args=(name,), daemon=True).start()

    def keyframe(self):
        ev = GstVideo.video_event_new_upstream_force_key_unit(Gst.CLOCK_TIME_NONE, True, 0)
        self.venc.get_static_pad("src").send_event(ev)

    def stop(self):
        self.running = False
        self.pipeline.set_state(Gst.State.NULL)


class Rtsp:
    def __init__(self, conn):
        self.conn, self.buf, self.cseq = conn, b"", 0

    def _parse_one(self):
        if b"\r\n\r\n" not in self.buf:
            return None
        head, rest = self.buf.split(b"\r\n\r\n", 1)
        m = re.search(rb"content-length:\s*(\d+)", head, re.I)
        n = int(m.group(1)) if m else 0
        if len(rest) < n:
            return None
        self.buf = rest[n:]
        head = head.decode()
        first, *lines = head.split("\r\n")
        headers = {k.strip().lower(): v.strip() for k, v in
                   (l.split(":", 1) for l in lines if ":" in l)}
        msg = (first, headers, rest[:n].decode())
        log(f"<< {first}")
        return msg

    def read(self, timeout=10):
        """Next message, or None on timeout. Raises ConnectionError on EOF."""
        deadline = time.monotonic() + timeout
        while True:
            msg = self._parse_one()
            if msg:
                return msg
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            if not select.select([self.conn], [], [], left)[0]:
                return None
            chunk = self.conn.recv(65536)
            if not chunk:
                raise ConnectionError("castd closed the connection")
            self.buf += chunk

    def request(self, method, url="rtsp://localhost/wfd1.0", body="", headers=""):
        self.cseq += 1
        extra = (f"Content-Type: text/parameters\r\nContent-Length: {len(body)}\r\n"
                 if body else "")
        self.conn.sendall(f"{method} {url} RTSP/1.0\r\nCSeq: {self.cseq}\r\n{headers}"
                          f"{extra}\r\n{body}".encode())
        log(f">> {method} {url}")

    def reply(self, req_headers, extra=""):
        self.conn.sendall(f"RTSP/1.0 200 OK\r\nCSeq: {req_headers.get('cseq', '0')}\r\n"
                          f"{extra}\r\n".encode())

    def expect_reply(self, what, timeout=10):
        """Wait for the reply to our last request, answering sink requests meanwhile."""
        while True:
            msg = self.read(timeout)
            if msg is None:
                raise TimeoutError(f"no reply to {what}")
            if msg[0].startswith("RTSP/1.0"):
                if " 200 " not in msg[0]:
                    raise RuntimeError(f"{what} failed: {msg[0]}")
                return msg
            self.reply(msg[1])  # a request from castd in between: just acknowledge it


class UibcListener:
    """The phone's end of the input back channel: castd connects and sends input
    packets, which are decoded and logged ("phone: input: touch down at 960,540")."""

    def __init__(self, port):
        from castd import wfd
        self.wfd = wfd
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", port))
        self.srv.listen(1)
        self.events = 0
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        try:
            conn, peer = self.srv.accept()
        except OSError:
            return
        log(f"input: castd connected for phone control from {peer[0]}")
        data = b""
        while True:
            try:
                chunk = conn.recv(4096)
            except OSError:
                break
            if not chunk:
                break
            events, data = self.wfd.parse_uibc_packets(data + chunk)
            for ev in events:
                self.events += 1
                if len(ev.get("pointers", ())) > 1:
                    at = " ".join(f"{x},{y}" for _, x, y in ev["pointers"])
                    log(f"input: {len(ev['pointers'])}-finger {ev['type']} at {at}")
                elif "x" in ev:
                    log(f"input: {ev['type']} at {ev['x']},{ev['y']}")
                elif "code" in ev:
                    c = ev["code"]
                    log(f"input: {ev['type']} {chr(c)!r} ({c:#04x})")
                elif "amount" in ev:
                    log(f"input: {ev['type']} {ev['amount']:+d}")
                else:
                    log(f"input: {ev}")
        log(f"input: castd closed phone control ({self.events} events)")

    def close(self):
        self.srv.close()


def run(args):
    width, height, fps, video_format = MODES[args.mode]
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", args.port))
    srv.listen(1)
    srv.settimeout(args.give_up_after or args.accept_timeout)

    if not args.no_request:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION)
        try:
            ok = bus.call_sync("local.castd", "/local/castd", "local.castd.Daemon", "DevRequest",
                               GLib.Variant("(ssq)", (args.name, "127.0.0.1", args.port)),
                               None, Gio.DBusCallFlags.NO_AUTO_START, 5000, None).unpack()[0]
        except GLib.Error as e:
            log(f"castd did not take the request ({e.message}). Is castd-daemon running with --dev?")
            return 1
        if not ok:
            log("castd is busy or not discoverable")
            return 1
        log(f"asked castd to connect as '{args.name}'; waiting (accept on the PC)")

    try:
        conn, peer = srv.accept()
    except socket.timeout:
        if args.give_up_after:
            bus = Gio.bus_get_sync(Gio.BusType.SESSION)
            ok = bus.call_sync("local.castd", "/local/castd", "local.castd.Daemon", "DevCancel",
                               GLib.Variant("(s)", (args.name,)), None,
                               Gio.DBusCallFlags.NO_AUTO_START, 5000, None).unpack()[0]
            log(f"gave up waiting after {args.give_up_after:g} s; castd "
                + ("closed its prompt" if ok else "had no open request"))
            return 0 if ok else 1
        log("castd never connected (declined, or the prompt timed out)")
        return 1
    srv.close()
    log(f"castd connected from {peer[0]}")
    r = Rtsp(conn)
    stats = {"idr": 0, "keepalives": 0}
    sender = uibc = None
    try:
        # M1: our OPTIONS; castd replies, then sends its own OPTIONS (M2)
        r.request("OPTIONS", "*", headers="Require: org.wfa.wfd1.0\r\n")
        got_reply = got_m2 = False
        while not (got_reply and got_m2):
            first, h, _ = r.read() or (None, None, None)
            if first is None:
                raise TimeoutError("M1/M2")
            if first.startswith("RTSP/1.0"):
                got_reply = True
            elif first.startswith("OPTIONS"):
                r.reply(h, "Public: org.wfa.wfd1.0, SETUP, TEARDOWN, PLAY, PAUSE, "
                           "GET_PARAMETER, SET_PARAMETER\r\n")
                got_m2 = True
        # M3: ask for the sink's capabilities
        r.request("GET_PARAMETER", body="wfd_audio_codecs\r\nwfd_video_formats\r\n"
                  "wfd_client_rtp_ports\r\nwfd_uibc_capability\r\nwd_initial_buffer\r\n")
        _, _, caps = r.expect_reply("M3")
        m = re.search(r"wfd_client_rtp_ports:\s*RTP/AVP/UDP;unicast (\d+)", caps)
        rtp_port = int(m.group(1)) if m else 1028
        if args.audio.upper() not in caps:
            raise RuntimeError(f"castd did not offer {args.audio.upper()} audio")
        audio_choice = "AAC 00000001 00" if args.audio == "aac" else "LPCM 00000002 00"
        # M4: choose formats (as the Xiaomi did)
        m4 = (f"wfd_audio_codecs: {audio_choice}\r\n"
              f"wfd_video_formats: {video_format}\r\n"
              f"wfd_presentation_URL: {URL} none\r\n"
              f"wfd_client_rtp_ports: RTP/AVP/UDP;unicast {rtp_port} 0 mode=play\r\n")
        m = re.search(r"wfd_uibc_capability:\s*(.*?)\r?$", caps, re.M)
        sink_uibc = m.group(1).strip() if m else "none"
        log(f"castd's input offer (UIBC): {sink_uibc}")
        uibc_later = None
        if args.uibc and sink_uibc.lower() != "none":
            uibc = UibcListener(args.uibc)
            m4 += ("wfd_uibc_capability: input_category_list=GENERIC;generic_cap_list="
                   f"SingleTouch, Keyboard;hidc_cap_list=none;port={args.uibc}\r\n")
            if args.uibc_enable_after:
                m4 += "wfd_uibc_setting: disable\r\n"
                uibc_later = time.monotonic() + args.uibc_enable_after
            else:
                m4 += "wfd_uibc_setting: enable\r\n"
            log(f"accepting input on port {args.uibc}"
                + (f" from {args.uibc_enable_after:g} s into the cast" if uibc_later else ""))
        r.request("SET_PARAMETER", body=m4)
        r.expect_reply("M4")
        # M5: trigger SETUP; castd sends SETUP (M6) and PLAY (M7)
        r.request("SET_PARAMETER", body="wfd_trigger_method: SETUP\r\n")
        r.expect_reply("M5")
        first, h, _ = r.read()
        if not first.startswith(f"SETUP {URL}"):
            raise RuntimeError(f"expected SETUP, got {first}")
        m = re.search(r"client_port=(\d+)", h.get("transport", ""))
        rtp_port = int(m.group(1)) if m else rtp_port
        r.reply(h, f"Session: {SESSION};timeout=30\r\nTransport: RTP/AVP/UDP;unicast;"
                   f"client_port={rtp_port};server_port=5000\r\n")
        first, h, _ = r.read()
        if not first.startswith("PLAY") or h.get("session") != SESSION:
            raise RuntimeError(f"expected PLAY with our session, got {first} {h}")
        r.reply(h, f"Session: {SESSION}\r\n")

        if not args.no_port_check and not receiver_port_open(peer[0], rtp_port):
            log(f"{peer[0]}:{rtp_port} is closed (port unreachable): ending the cast")
            r.request("SET_PARAMETER", body="wfd_trigger_method: TEARDOWN\r\n")
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                msg = r.read(1)
                if msg and msg[0].startswith("TEARDOWN"):
                    r.reply(msg[1])
                    break
            log(f"session failed: receiver port closed at PLAY; {stats}")
            return 1

        if args.audio == "lpcm":
            sender = LpcmSender(peer[0], rtp_port, width, height, fps, aspect=args.aspect)
        else:
            sender = Sender(peer[0], rtp_port, width, height, fps, clock_code=args.clock_code,
                            aspect=args.aspect)
        sender.start()
        log(f"streaming {args.mode} ({sender.encoder}) to {peer[0]}:{rtp_port}")

        # Playing: answer castd, send keep-alives, end after --duration
        end_at = time.monotonic() + args.duration if args.duration else None
        if uibc_later:
            uibc_later = time.monotonic() + args.uibc_enable_after
        next_keepalive = time.monotonic() + args.keepalive
        while True:
            now = time.monotonic()
            if end_at and now >= end_at:
                break
            wait = min(x for x in (next_keepalive, end_at or next_keepalive) if x) - now
            msg = r.read(max(0.05, wait))
            if msg:
                first, h, body = msg
                if "wfd_idr_request" in body:
                    stats["idr"] += 1
                    sender.keyframe()
                    r.reply(h)
                elif first.startswith("TEARDOWN"):
                    r.reply(h)
                    log(f"castd ended the session; {stats}")
                    return 0 if args.end == "castd" else 1
                elif first.startswith("RTSP/1.0"):
                    stats["keepalives"] += 1
                elif not first.startswith("RTSP/1.0"):
                    r.reply(h)
            if uibc_later and time.monotonic() >= uibc_later:
                uibc_later = None
                r.request("SET_PARAMETER", body="wfd_uibc_setting: enable\r\n")
                log("switched input on (wfd_uibc_setting: enable)")
            if time.monotonic() >= next_keepalive:
                r.request("GET_PARAMETER")  # empty GET_PARAMETER = keep-alive
                next_keepalive = time.monotonic() + args.keepalive

        if args.end == "teardown":
            r.request("SET_PARAMETER", body="wfd_trigger_method: TEARDOWN\r\n")
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                msg = r.read(1)
                if msg and msg[0].startswith("TEARDOWN"):
                    r.reply(msg[1])
                    log(f"session ended cleanly; {stats}")
                    return 0
            log(f"castd never sent TEARDOWN; {stats}")
            return 1
        log(f"hanging up without TEARDOWN; {stats}")
        return 0
    except (ConnectionError, TimeoutError, RuntimeError) as e:
        log(f"session failed: {e}; {stats}")
        return 0 if (args.end == "castd" and isinstance(e, ConnectionError)) else 1
    finally:
        if sender:
            sender.stop()
        if uibc:
            uibc.close()
        conn.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--name", default="Dummy Phone", help="name shown in castd's prompt")
    ap.add_argument("--port", type=int, default=17236, help="local RTSP port (default 17236)")
    ap.add_argument("--mode", choices=MODES, default="1080p60")
    ap.add_argument("--duration", type=float, default=20,
                    help="seconds to stream before ending (0 = until castd ends it)")
    ap.add_argument("--end", choices=["teardown", "hangup", "castd"], default="teardown",
                    help="how the session ends: the phone stops casting (teardown), the "
                         "phone drops the connection (hangup), or castd ends it (castd)")
    ap.add_argument("--keepalive", type=float, default=50, help="keep-alive interval, s")
    ap.add_argument("--accept-timeout", type=float, default=45,
                    help="how long to wait for castd to connect, s")
    ap.add_argument("--tablet", action="store_true",
                    help="act like the Xiaomi Pad 6: its name and a 16:10 screen")
    ap.add_argument("--aspect", help="screen aspect pillarboxed into the stream, e.g. 16:10")
    ap.add_argument("--clock-code", action="store_true",
                    help="draw the wall clock as squares (for tools/measure_delay.py)")
    ap.add_argument("--give-up-after", type=float, default=0,
                    help="withdraw the request if castd hasn't connected after this many s")
    ap.add_argument("--audio", choices=["aac", "lpcm"], default="aac",
                    help="audio codec to pick; lpcm is packed as Android does (tools/tsmux.py)")
    ap.add_argument("--uibc", type=int, default=0, metavar="PORT",
                    help="take castd's input offer (UIBC) and listen for input on PORT")
    ap.add_argument("--uibc-enable-after", type=float, default=0, metavar="S",
                    help="start with input switched off, switch it on S seconds in")
    ap.add_argument("--no-port-check", action="store_true",
                    help="don't end the cast when the receiver's RTP port is closed at PLAY "
                         "(Xiaomi phones do)")
    ap.add_argument("--no-request", action="store_true",
                    help="don't call DevRequest; just wait for castd to connect")
    args = ap.parse_args()
    if args.end == "castd":
        args.duration = 0
    if args.tablet:
        args.aspect = args.aspect or "16:10"
        if args.mode == "1080p60":
            args.mode = "1080p30"  # see Sender._picture
        if args.name == "Dummy Phone":
            args.name = "Xiaomi Pad 6"
    Gst.init(None)
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
