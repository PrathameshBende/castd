"""Minimal Wi-Fi Display (Miracast) sink: RTSP handshake M1-M7 + GStreamer playback.

The sink connects to the source's control port (7236) and the source drives:
  M1 OPTIONS (src->sink)        we answer, then send M2 OPTIONS (sink->src)
  M3 GET_PARAMETER (src->sink)  we report our capabilities
  M4 SET_PARAMETER (src->sink)  source picks formats + presentation URL
  M5 SET_PARAMETER trigger SETUP -> we send M6 SETUP, then M7 PLAY
After PLAY the source streams MPEG-TS over RTP/UDP to our RTP port.
Keep-alives arrive as empty GET_PARAMETER requests (M16).
"""
import glob
import os
import re
import shutil
import socket
import subprocess
import threading
import time

RTP_PORT = 1028

# H.264 Constrained Baseline (01) up to level 4.2 (10); CEA modes up to 1080p60.
# Fields: native, preferred-mode, profile, level, CEA, VESA, HH, latency,
#         min-slice, slice-enc, frame-rate-ctl, max-hres, max-vres
VIDEO_FORMATS = "40 00 01 10 0001ffff 00000000 00000000 00 0000 0000 00 none none"
AUDIO_CODECS = "AAC 00000001 00"  # AAC, 2ch 48 kHz
CAPS = {
    "wfd_video_formats": VIDEO_FORMATS,
    "wfd_audio_codecs": AUDIO_CODECS,
    "wfd_client_rtp_ports": f"RTP/AVP/UDP;unicast {RTP_PORT} 0 mode=play",
    "wfd_content_protection": "none",
    "wfd_display_edid": "none",
    "wfd_coupled_sink": "none",
    "wfd_uibc_capability": "none",
    "wfd_standby_resume_capability": "none",
    "wfd_connector_type": "05",
}


def _decoder():
    for el in ("nvh264dec", "vah264dec", "avdec_h264", "openh264dec"):
        if subprocess.run(["gst-inspect-1.0", el], capture_output=True).returncode == 0:
            return el
    raise RuntimeError("no H.264 decoder found in GStreamer")


def player_cmd():
    dec = _decoder()
    return [
        "gst-launch-1.0", "-e",
        "udpsrc", f"port={RTP_PORT}", "buffer-size=2097152",
        "caps=application/x-rtp,media=video,clock-rate=90000,encoding-name=MP2T",
        "!", "rtpjitterbuffer", "latency=100",
        "!", "rtpmp2tdepay", "!", "tsdemux", "name=d",
        "d.", "!", "queue", "!", "h264parse", "!", dec, "!", "videoconvert",
        "!", "autovideosink", "sync=false",
        "d.", "!", "queue", "!", "aacparse", "!", "fdkaacdec", "!", "audioconvert",
        "!", "autoaudiosink", "sync=false",
    ]


def run_as_desktop_user(cmd):
    """We run as root (sudo); the video window must open in the user's session."""
    uid = os.environ.get("SUDO_UID")
    if not uid:
        return subprocess.Popen(cmd)
    user = os.environ.get("SUDO_USER")
    rt = f"/run/user/{uid}"
    sockets = sorted(p for p in glob.glob(f"{rt}/wayland-*") if not p.endswith(".lock"))
    wayland = os.path.basename(sockets[0]) if sockets else "wayland-0"
    env = ["env", f"XDG_RUNTIME_DIR={rt}", f"WAYLAND_DISPLAY={wayland}",
           f"DBUS_SESSION_BUS_ADDRESS=unix:path={rt}/bus", "GST_DEBUG=1"]
    return subprocess.Popen([shutil.which("sudo"), "-u", user] + env + cmd)


class Message:
    def __init__(self, first, headers, body):
        self.first, self.headers, self.body = first, headers, body

    @property
    def is_request(self):
        return not self.first.startswith("RTSP/")

    @property
    def method(self):
        return self.first.split(" ", 1)[0]

    def h(self, name, default=None):
        return self.headers.get(name.lower(), default)


class WfdSink:
    def __init__(self, source_ip, port=7236, log=print):
        self.source_ip, self.port, self.log = source_ip, port, log
        self.sock = None
        self.buf = b""
        self.cseq = 1
        self.url = None
        self.session = None
        self.player = None
        self.closed = threading.Event()
        self.cmd = player_cmd()  # resolve the decoder now, not mid-handshake

    # ---- wire format -------------------------------------------------------
    def _read(self):
        while b"\r\n\r\n" not in self.buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("source closed the RTSP connection")
            self.buf += chunk
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        lines = head.decode(errors="replace").split("\r\n")
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        n = int(headers.get("content-length", 0))
        while len(self.buf) < n:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("source closed the RTSP connection")
            self.buf += chunk
        body, self.buf = self.buf[:n].decode(errors="replace"), self.buf[n:]
        msg = Message(lines[0], headers, body)
        self.log(f"<< {lines[0]}" + (f"  [{body.strip()!r}]" if body.strip() else ""))
        return msg

    def _send(self, first, headers=(), body=""):
        hdrs = list(headers)
        if body:
            hdrs += [("Content-Type", "text/parameters"), ("Content-Length", str(len(body)))]
        data = first + "\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdrs) + "\r\n" + body
        self.sock.sendall(data.encode())
        self.log(f">> {first}" + (f"  [{body.strip()!r}]" if body.strip() else ""))

    def _reply(self, req, headers=(), body=""):
        hdrs = [("CSeq", req.h("cseq", "0"))] + list(headers)
        if self.session:
            hdrs.append(("Session", self.session))
        self._send("RTSP/1.0 200 OK", hdrs, body)

    def _request(self, method, url, headers=()):
        hdrs = [("CSeq", str(self.cseq))] + list(headers)
        if self.session:
            hdrs.append(("Session", self.session))
        self.cseq += 1
        self._send(f"{method} {url} RTSP/1.0", hdrs)
        # The source may interleave its own requests; answer them until our reply arrives.
        while True:
            msg = self._read()
            if not msg.is_request:
                return msg
            self._handle(msg)

    # ---- protocol --------------------------------------------------------------
    def _handle(self, req):
        m = req.method
        if m == "OPTIONS":  # M1
            self._reply(req, [("Public", "org.wfa.wfd1.0, GET_PARAMETER, SET_PARAMETER")])
            if self.url is None and self.cseq == 1:
                self._request("OPTIONS", "*", [("Require", "org.wfa.wfd1.0")])  # M2
        elif m == "GET_PARAMETER":  # M3, or M16 keep-alive when the body is empty
            names = [n.strip() for n in req.body.splitlines() if n.strip()]
            body = "".join(f"{n}: {CAPS.get(n, 'none')}\r\n" for n in names)
            self._reply(req, body=body)
        elif m == "SET_PARAMETER":
            params = dict(re.findall(r"^([\w\-]+):\s*(.*?)\s*$", req.body, re.M))
            if "wfd_presentation_URL" in params:  # M4
                self.url = params["wfd_presentation_URL"].split()[0]
                self.log(f"source chose video: {params.get('wfd_video_formats')}")
                self.log(f"source chose audio: {params.get('wfd_audio_codecs')}")
            self._reply(req)
            trig = params.get("wfd_trigger_method", "").upper()
            if trig == "SETUP":  # M5 -> M6 + M7
                self._setup_and_play()
            elif trig == "TEARDOWN":
                self._request("TEARDOWN", self.url or "*")
                raise ConnectionError("source asked to stop")
        else:
            self._reply(req)

    def _setup_and_play(self):
        if not self.player:
            self.player = run_as_desktop_user(self.cmd)
        resp = self._request("SETUP", self.url,
                             [("Transport", f"RTP/AVP/UDP;unicast;client_port={RTP_PORT}")])
        self.session = (resp.h("session") or "").split(";")[0] or None
        self._request("PLAY", self.url)
        self.log("=== PLAYING: the phone screen should appear in a window ===")

    def run(self):
        for attempt in range(20):  # source may not be listening for a moment
            try:
                self.sock = socket.create_connection((self.source_ip, self.port), timeout=3)
                break
            except OSError as e:
                self.log(f"rtsp: connect {self.source_ip}:{self.port} failed ({e}), retrying")
                time.sleep(0.5)
        else:
            raise ConnectionError("could not reach the source's RTSP port")
        self.sock.settimeout(None)
        self.log(f"rtsp: connected to {self.source_ip}:{self.port}")
        try:
            while True:
                msg = self._read()
                if msg.is_request:
                    self._handle(msg)
        finally:
            self.close()

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        if self.player and self.player.poll() is None:
            self.player.terminate()
        self.closed.set()
