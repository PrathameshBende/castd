"""Wi-Fi Display RTSP session, sink side (M1-M7, keep-alives, teardown).

The sink connects to the source's control port and the source drives:
  M1 OPTIONS (src->sink)        we answer, then send M2 OPTIONS (sink->src)
  M3 GET_PARAMETER (src->sink)  we report our capabilities
  M4 SET_PARAMETER (src->sink)  source picks formats + presentation URL
  M5 SET_PARAMETER trigger SETUP -> we send M6 SETUP, then M7 PLAY
Keep-alives (M16) arrive as empty GET_PARAMETER requests roughly every 50 s.

The session runs in its own thread with blocking sockets; callbacks are called
from that thread, so the daemon marshals them onto the main loop.
"""
import re
import socket
import threading
import time

from . import wfd

KEEPALIVE_TIMEOUT = 120  # seconds of silence before we consider the source gone


class SessionEnded(Exception):
    pass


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


class WfdSession:
    """One Miracast session with a source.

    on_ready(info)    just before SETUP; info has 'video', 'audio', 'resolution'.
                      Start the player here so it is listening before media flows.
    on_playing()      after PLAY was acknowledged
    on_ended(reason)  the session is over (always called exactly once)
    on_uibc(target)   phone control changed after on_ready: (ip, port) or None

    uibc=True offers to send input back to the phone (UIBC); info['uibc'] is then
    the (ip, port) to connect to, or None if the phone didn't take it up.
    """

    def __init__(self, source_ip, on_ready, on_playing, on_ended,
                 port=wfd.RTSP_PORT, caps=None, rtp_port=wfd.RTP_PORT, uibc=False,
                 on_uibc=None, log=print):
        self.source_ip, self.port, self.rtp_port = source_ip, port, rtp_port
        self.on_ready, self.on_playing, self.on_ended = on_ready, on_playing, on_ended
        self.caps = dict(caps or wfd.SINK_CAPS)
        self.caps["wfd_client_rtp_ports"] = f"RTP/AVP/UDP;unicast {rtp_port} 0 mode=play"
        if uibc:
            self.caps["wfd_uibc_capability"] = wfd.UIBC_SINK_CAPABILITY
        self.on_uibc = on_uibc
        self.uibc_port = None       # TCP port the phone listens on for input (from M4)
        self.uibc_enabled = True    # wfd_uibc_setting; on unless the phone says disable
        self.uibc_target = None     # last value reported to on_uibc
        self.ready = False
        self.log = log
        self.sock = None
        self.buf = b""
        self.cseq = 1
        self.sent_m2 = False
        self.url = None
        self.session = None
        self.chosen = {}
        self._stop = threading.Event()
        self._send_lock = threading.Lock()  # the daemon thread may send (IDR requests) too
        self._ended = False
        self.thread = None

    # ---- public --------------------------------------------------------------------
    def start(self):
        self.thread = threading.Thread(target=self._run, name="castd-rtsp", daemon=True)
        self.thread.start()

    def request_idr(self):
        """Ask the phone for a keyframe so the picture appears without waiting for
        the next periodic one (can be seconds on a still screen)."""
        if not (self.sock and self.url and self.session):
            return
        try:
            with self._send_lock:
                hdrs = self._req_headers()
            self._send(f"SET_PARAMETER {self.url} RTSP/1.0", hdrs, "wfd_idr_request\r\n")
        except OSError:
            pass

    def stop(self, teardown=True):
        """Ask the source to stop (TEARDOWN) and close the connection."""
        self._stop.set()
        if teardown and self.sock and self.url:
            try:
                self._send(f"TEARDOWN {self.url} RTSP/1.0", self._req_headers())
            except OSError:
                pass
        self._close()

    # ---- wire format ---------------------------------------------------------------
    def _recv_more(self):
        chunk = self.sock.recv(4096)
        if not chunk:
            raise SessionEnded("the phone closed the connection")
        self.buf += chunk

    def _read(self):
        while b"\r\n\r\n" not in self.buf:
            self._recv_more()
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        lines = head.decode(errors="replace").split("\r\n")
        headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        n = int(headers.get("content-length", 0) or 0)
        while len(self.buf) < n:
            self._recv_more()
        body, self.buf = self.buf[:n].decode(errors="replace"), self.buf[n:]
        self.log(f"rtsp << {lines[0]}")
        return Message(lines[0], headers, body)

    def _send(self, first, headers=(), body=""):
        hdrs = list(headers)
        if body:
            hdrs += [("Content-Type", "text/parameters"), ("Content-Length", str(len(body)))]
        data = first + "\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdrs) + "\r\n" + body
        with self._send_lock:
            self.sock.sendall(data.encode())
        self.log(f"rtsp >> {first}")

    def _req_headers(self, extra=()):
        hdrs = [("CSeq", str(self.cseq))] + list(extra)
        if self.session:
            hdrs.append(("Session", self.session))
        self.cseq += 1
        return hdrs

    def _reply(self, req, headers=(), body=""):
        hdrs = [("CSeq", req.h("cseq", "0"))] + list(headers)
        if self.session:
            hdrs.append(("Session", self.session))
        self._send("RTSP/1.0 200 OK", hdrs, body)

    def _request(self, method, url, headers=()):
        self._send(f"{method} {url} RTSP/1.0", self._req_headers(headers))
        while True:  # the source may interleave its own requests before replying
            msg = self._read()
            if not msg.is_request:
                if not msg.first.split(" ")[1:2] == ["200"]:
                    raise SessionEnded(f"{method} refused: {msg.first}")
                return msg
            self._handle(msg)

    # ---- protocol ------------------------------------------------------------------------
    def _handle(self, req):
        m = req.method
        if m == "OPTIONS":  # M1
            self._reply(req, [("Public", "org.wfa.wfd1.0, GET_PARAMETER, SET_PARAMETER")])
            if not self.sent_m2:
                self.sent_m2 = True
                self._request("OPTIONS", "*", [("Require", "org.wfa.wfd1.0")])  # M2
        elif m == "GET_PARAMETER":  # M3, or an M16 keep-alive when the body is empty
            names = [n.strip() for n in req.body.splitlines() if n.strip()]
            if names:
                self.log(f"rtsp: phone asks for {', '.join(names)}")
            body = "".join(f"{n}: {self.caps.get(n, 'none')}\r\n" for n in names)
            self._reply(req, body=body)
        elif m == "SET_PARAMETER":
            params = dict(re.findall(r"^([\w\-]+):\s*(.*?)\s*$", req.body, re.M))
            if "wfd_presentation_URL" not in params and params:  # M4 is summarized below
                self.log("rtsp: phone sets " + "; ".join(f"{k}: {v}" for k, v in params.items()))
            self._update_uibc(params)
            if "wfd_presentation_URL" in params:  # M4
                self.url = params["wfd_presentation_URL"].split()[0]
                self.chosen = {"video": params.get("wfd_video_formats", ""),
                               "audio": params.get("wfd_audio_codecs", "")}
                self.chosen["resolution"] = wfd.describe_video_format(self.chosen["video"])
                self.log(f"rtsp: phone chose {self.chosen['resolution']}, "
                         f"audio {self.chosen['audio'] or 'none'}")
            self._reply(req)
            trigger = params.get("wfd_trigger_method", "").upper()
            if trigger == "SETUP":  # M5 -> M6, M7
                self._setup_and_play()
            elif trigger == "TEARDOWN":
                try:
                    self._request("TEARDOWN", self.url or "*")
                except (SessionEnded, OSError):
                    pass
                raise SessionEnded("the phone stopped casting")
        elif m == "TEARDOWN":
            self._reply(req)
            raise SessionEnded("the phone stopped casting")
        else:
            self._reply(req)

    def _update_uibc(self, params):
        """Track the phone's answer to our input offer (M4 and later SET_PARAMETERs)."""
        if "wfd_uibc_capability" in params:
            value = params["wfd_uibc_capability"]
            self.log(f"rtsp: phone control (UIBC) capability from phone: {value}")
            cap = wfd.parse_uibc_capability(value)
            self.uibc_port = cap["port"] if cap else None
        if "wfd_uibc_setting" in params:
            value = params["wfd_uibc_setting"]
            self.log(f"rtsp: phone control (UIBC) setting from phone: {value}")
            self.uibc_enabled = value.strip().lower() != "disable"
        target = self._uibc_target()
        if target != self.uibc_target:
            self.uibc_target = target
            if self.ready and self.on_uibc:
                self.on_uibc(target)

    def _uibc_target(self):
        if self.caps.get("wfd_uibc_capability", "none") == "none":
            return None
        if self.uibc_port and self.uibc_enabled:
            return (self.source_ip, self.uibc_port)
        return None

    def _setup_and_play(self):
        if not self.url:
            raise SessionEnded("phone sent SETUP trigger without a presentation URL")
        self.uibc_target = self._uibc_target()
        if self.caps.get("wfd_uibc_capability", "none") != "none":
            self.log("rtsp: phone control (UIBC): " + (
                f"phone listens on port {self.uibc_port}" if self.uibc_target else
                "the phone did not take it up" if not self.uibc_port else
                "the phone has it switched off"))
        self.ready = True
        self.on_ready(dict(self.chosen, uibc=self.uibc_target))
        resp = self._request("SETUP", self.url, [
            ("Transport", f"RTP/AVP/UDP;unicast;client_port={self.rtp_port}")])
        self.session = (resp.h("session") or "").split(";")[0] or None
        self._request("PLAY", self.url)
        self.on_playing()

    # ---- thread ----------------------------------------------------------------------------
    def _connect(self):
        deadline = time.monotonic() + 10
        while not self._stop.is_set():
            try:
                return socket.create_connection((self.source_ip, self.port), timeout=3)
            except OSError as e:
                if time.monotonic() > deadline:
                    raise SessionEnded(f"could not reach the phone at {self.source_ip}: {e}")
                time.sleep(0.3)
        raise SessionEnded("stopped")

    def _run(self):
        reason = "stopped"
        try:
            self.sock = self._connect()
            self.sock.settimeout(KEEPALIVE_TIMEOUT)
            self.log(f"rtsp: connected to {self.source_ip}:{self.port}")
            while not self._stop.is_set():
                msg = self._read()
                if msg.is_request:
                    self._handle(msg)
        except SessionEnded as e:
            reason = str(e)
        except socket.timeout:
            reason = "the phone stopped responding"
        except OSError as e:
            reason = "stopped" if self._stop.is_set() else f"connection error: {e}"
        finally:
            self._close()
            if not self._ended:
                self._ended = True
                self.on_ended(reason)

    def _close(self):
        if self.sock:
            try:  # shutdown() wakes a recv() blocked in the session thread; close() alone may not
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass
