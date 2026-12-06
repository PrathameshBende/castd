"""Run WfdSession against a fake Miracast source that behaves like the Xiaomi
14 Civi did in testing (message order, URL, chosen formats)."""
import socket
import threading

import pytest

from castd.rtsp import WfdSession

CHOSEN_VIDEO = "00 00 01 10 00000100 00000000 00000000 00 0000 0000 00 none none"


class FakeSource:
    def __init__(self):
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        self.seen = []        # first lines the sink sent
        self.headers = {}     # first line -> raw header block
        self.m3_reply = ""
        self.m4_extra = ""    # extra M4 parameters (e.g. the phone's UIBC answer)
        self.buf = b""
        self.conn = None

    def read(self):
        while b"\r\n\r\n" not in self.buf:
            chunk = self.conn.recv(4096)
            if not chunk:
                raise ConnectionError
            self.buf += chunk
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        head = head.decode()
        n = 0
        for line in head.split("\r\n"):
            if line.lower().startswith("content-length"):
                n = int(line.split(":")[1])
        while len(self.buf) < n:
            self.buf += self.conn.recv(4096)
        body, self.buf = self.buf[:n].decode(), self.buf[n:]
        first = head.split("\r\n")[0]
        self.seen.append(first)
        self.headers[first] = head
        return first, head, body

    def req(self, cseq, method, url="rtsp://localhost/wfd1.0", body=""):
        extra = (f"Content-Type: text/parameters\r\nContent-Length: {len(body)}\r\n"
                 if body else "")
        self.conn.sendall(f"{method} {url} RTSP/1.0\r\nCSeq: {cseq}\r\n{extra}\r\n{body}".encode())

    def ok(self, cseq, extra=""):
        self.conn.sendall(f"RTSP/1.0 200 OK\r\nCSeq: {cseq}\r\n{extra}\r\n".encode())

    def run(self, teardown_from_phone=True):
        self.conn, _ = self.srv.accept()
        self.req(1, "OPTIONS", "*")
        self.read()                                   # M1 reply
        self.read()                                   # M2
        self.ok(1, "Public: org.wfa.wfd1.0, SETUP, TEARDOWN, PLAY, PAUSE, "
                   "GET_PARAMETER, SET_PARAMETER\r\n")
        self.req(2, "GET_PARAMETER", body="wfd_audio_codecs\r\nwfd_video_formats\r\n"
                 "wfd_client_rtp_ports\r\nwfd_uibc_capability\r\nwd_initial_buffer\r\n")
        _, _, self.m3_reply = self.read()
        self.req(3, "SET_PARAMETER", body=(
            "wfd_audio_codecs: AAC 00000001 00\r\n"
            f"wfd_video_formats: {CHOSEN_VIDEO}\r\n"
            "wfd_presentation_URL: rtsp://255.255.255.255/wfd1.0/streamid=0 none\r\n"
            "wfd_client_rtp_ports: RTP/AVP/UDP;unicast 1028 0 mode=play\r\n" + self.m4_extra))
        self.read()                                   # M4 reply
        self.req(4, "SET_PARAMETER", body="wfd_trigger_method: SETUP\r\n")
        self.read()                                   # M5 reply
        self.read()                                   # M6 SETUP
        self.ok(2, "Session: 6B8B4567;timeout=30\r\n"
                   "Transport: RTP/AVP/UDP;unicast;client_port=1028;server_port=5000\r\n")
        self.read()                                   # M7 PLAY
        self.ok(3, "Session: 6B8B4567\r\n")
        first, head, body = self.read()               # IDR request (sent from on_playing)
        assert first.startswith("SET_PARAMETER") and "wfd_idr_request" in body
        assert "Session: 6B8B4567" in head
        self.ok(4)
        self.req(5, "GET_PARAMETER")                  # keep-alive
        assert self.read()[0] == "RTSP/1.0 200 OK"
        if teardown_from_phone:
            self.req(6, "SET_PARAMETER", body="wfd_trigger_method: TEARDOWN\r\n")
            self.read()                               # reply
            self.read()                               # sink's TEARDOWN
            self.ok(5)
        self.conn.close()


def run_session(teardown_from_phone=True, uibc=False, m4_extra=""):
    src = FakeSource()
    src.m4_extra = m4_extra
    events = {"ready": None, "playing": threading.Event(), "ended": None}
    done = threading.Event()
    session_box = {}

    def on_playing():
        events["playing"].set()
        session_box["s"].request_idr()

    def on_ended(reason):
        events["ended"] = reason
        done.set()

    s = WfdSession("127.0.0.1", lambda info: events.__setitem__("ready", info), on_playing,
                   on_ended, port=src.port, uibc=uibc, log=lambda m: None)
    session_box["s"] = s
    t = threading.Thread(target=src.run, args=(teardown_from_phone,), daemon=True)
    t.start()
    s.start()
    assert done.wait(10), "session did not end"
    t.join(5)
    return src, events


def test_full_handshake_and_phone_teardown():
    src, ev = run_session()
    assert ev["ready"]["resolution"] == "1920x1080 @ 60 fps"
    assert ev["playing"].is_set()
    assert ev["ended"] == "the phone stopped casting"
    setup = next(l for l in src.seen if l.startswith("SETUP"))
    assert setup == "SETUP rtsp://255.255.255.255/wfd1.0/streamid=0 RTSP/1.0"
    assert "client_port=1028" in src.headers[setup]
    play = next(l for l in src.seen if l.startswith("PLAY"))
    assert "Session: 6B8B4567" in src.headers[play]
    assert "wfd_video_formats: 40 00 01 10" in src.m3_reply
    assert "wd_initial_buffer: none" in src.m3_reply  # unknown params answered with none


def test_phone_hangs_up():
    _, ev = run_session(teardown_from_phone=False)
    assert ev["ended"] == "the phone closed the connection"


def test_unreachable_source_ends_session():
    ended = threading.Event()
    reasons = []
    s = WfdSession("127.0.0.1", lambda i: None, lambda: None,
                   lambda r: (reasons.append(r), ended.set()), port=1, log=lambda m: None)
    s.stop(teardown=False)  # stop before start: should end promptly as "stopped"
    s.start()
    assert ended.wait(5)
    assert reasons == ["stopped"]


PHONE_UIBC = ("wfd_uibc_capability: input_category_list=GENERIC;generic_cap_list=SingleTouch, "
              "Keyboard;hidc_cap_list=none;port=7239\r\nwfd_uibc_setting: enable\r\n")


def test_no_uibc_offer_by_default():
    src, ev = run_session(m4_extra=PHONE_UIBC)
    assert "wfd_uibc_capability: none" in src.m3_reply
    assert ev["ready"]["uibc"] is None


def test_uibc_offer_taken_up_by_phone():
    src, ev = run_session(uibc=True, m4_extra=PHONE_UIBC)
    assert ("wfd_uibc_capability: input_category_list=GENERIC;generic_cap_list=Mouse, "
            "SingleTouch, Keyboard;hidc_cap_list=none;port=none") in src.m3_reply
    assert ev["ready"]["uibc"] == ("127.0.0.1", 7239)


def test_uibc_offer_ignored_or_disabled_by_phone():
    _, ev = run_session(uibc=True)
    assert ev["ready"]["uibc"] is None
    _, ev = run_session(uibc=True, m4_extra=PHONE_UIBC.replace("enable", "disable"))
    assert ev["ready"]["uibc"] is None
