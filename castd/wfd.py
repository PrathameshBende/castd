"""Wi-Fi Display (Miracast) protocol constants and helpers.

Values here were verified against a Xiaomi 14 Civi (HyperOS): it picked
H.264 Constrained Baseline, CEA 1920x1080p30 and AAC stereo from these caps.
"""
import struct

RTSP_PORT = 7236   # session-management port a source listens on
RTP_PORT = 1028    # where we ask the source to send the MPEG-TS/RTP stream

# Device type for the P2P advertisement: category 7 (Displays),
# WFA OUI 0050F204, subcategory 1 (Television).
PRIMARY_DEVICE_TYPE = bytes.fromhex("00070050f2040001")


def device_info_ie(port=RTSP_PORT, throughput_mbps=50):
    """WFD subelement 0 (Device Information) as wpa_supplicant's WFDIEs wants it.

    Layout: id(1) length(2) info(2) port(2) throughput(2).
    info bits 1:0 = 01 primary sink, bits 5:4 = 01 available for a session.
    """
    info = 0x0001 | 0x0010
    return struct.pack(">BHHHH", 0x00, 6, info, port, throughput_mbps)


# H.264 Constrained Baseline (profile 01), level up to 4.2 (10), CEA modes up
# to 1080p60. Fields: native, preferred-mode, profile, level, CEA, VESA, HH,
# latency, min-slice, slice-enc, frame-rate-ctl, max-hres, max-vres.
VIDEO_FORMATS = "40 00 01 10 0001ffff 00000000 00000000 00 0000 0000 00 none none"
# AAC 2ch 48 kHz (what phones pick), and LPCM 16-bit 2ch 48 kHz, which the spec
# makes mandatory for sinks: some sources insist on it.
AUDIO_CODECS = "AAC 00000001 00, LPCM 00000002 00"


def audio_kind(chosen):
    """The phone's wfd_audio_codecs choice -> 'aac', 'lpcm' or 'none'."""
    c = (chosen or "").strip().upper()
    return "lpcm" if c.startswith("LPCM") else "aac" if c.startswith("AAC") else "none"

SINK_CAPS = {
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

# CEA resolution table, bit index -> (width, height, fps). WFD spec table 5-10.
CEA_MODES = [
    (640, 480, 60), (720, 480, 60), (720, 480, 60), (720, 576, 50),
    (720, 576, 50), (1280, 720, 30), (1280, 720, 60), (1920, 1080, 30),
    (1920, 1080, 60), (1920, 1080, 60), (1280, 720, 25), (1280, 720, 50),
    (1920, 1080, 25), (1920, 1080, 50), (1920, 1080, 50), (1280, 720, 24),
    (1920, 1080, 24),
]


def describe_video_format(value):
    """Turn a chosen wfd_video_formats value into e.g. '1920x1080 @ 30 fps'."""
    try:
        cea = int(value.split()[4], 16)
    except (IndexError, ValueError):
        return value
    for bit, (w, h, fps) in enumerate(CEA_MODES):
        if cea & (1 << bit):
            return f"{w}x{h} @ {fps} fps"
    return value


# ---- UIBC (User Input Back Channel): the sink sends input back to the source ----
# WFD spec section 4.11. The sink lists what it can send in M3 (port=none); a
# source that wants input answers in M4 with the TCP port it listens on, and turns
# the channel on/off with wfd_uibc_setting. Only the "generic" category is used:
# touch/mouse as absolute coordinates in the negotiated video frame, and keys.
UIBC_GENERIC_TYPES = ("Mouse", "SingleTouch", "Keyboard")
UIBC_SINK_CAPABILITY = ("input_category_list=GENERIC;generic_cap_list="
                        + ", ".join(UIBC_GENERIC_TYPES) + ";hidc_cap_list=none;port=none")

# Generic input type IDs
UIBC_DOWN, UIBC_UP, UIBC_MOVE = 0, 1, 2          # left button / touch
UIBC_KEY_DOWN, UIBC_KEY_UP = 3, 4
UIBC_ZOOM, UIBC_VSCROLL, UIBC_HSCROLL, UIBC_ROTATE = 5, 6, 7, 8
UIBC_NAMES = {UIBC_DOWN: "touch down", UIBC_UP: "touch up", UIBC_MOVE: "touch move",
              UIBC_KEY_DOWN: "key down", UIBC_KEY_UP: "key up", UIBC_ZOOM: "zoom",
              UIBC_VSCROLL: "vertical scroll", UIBC_HSCROLL: "horizontal scroll",
              UIBC_ROTATE: "rotate"}


def parse_uibc_capability(value):
    """'input_category_list=GENERIC;...;port=7239' -> dict, or None for 'none'."""
    value = (value or "").strip()
    if not value or value.lower() == "none":
        return None
    out = {}
    for part in value.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    port = out.get("port", "none")
    out["port"] = int(port) if port.isdigit() else None
    out["generic"] = [t.strip() for t in out.get("generic_cap_list", "none").split(",")
                      if t.strip() and t.strip().lower() != "none"]
    return out


def _uibc_generic(type_id, describe):
    """Generic UIBC packet: header (version 0, no timestamp, category 0 = generic,
    total length) then the input body: type id, describe length, describe."""
    total = 4 + 3 + len(describe)
    return struct.pack(">BBHBH", 0, 0, total, type_id, len(describe)) + describe


def uibc_pointer(type_id, x, y, pointer_id=0):
    """Touch/left-button down, up or move at (x, y) in video-frame pixels."""
    return _uibc_generic(type_id, struct.pack(">BBHH", 1, pointer_id, int(x), int(y)))


def uibc_pointers(type_id, points):
    """Down, up or move for several fingers at once: points are (x, y) in
    video-frame pixels, finger i gets pointer id i."""
    describe = struct.pack(">B", len(points)) + b"".join(
        struct.pack(">BHH", i, int(x), int(y)) for i, (x, y) in enumerate(points))
    return _uibc_generic(type_id, describe)


def uibc_key(type_id, code):
    """Key down/up. code: the character (US-ASCII / Unicode) or a control code
    such as 0x08 backspace, 0x0D enter, 0x1B escape."""
    return _uibc_generic(type_id, struct.pack(">BHH", 0, code & 0xFFFF, 0))


def uibc_scroll(type_id, amount):
    """Vertical/horizontal scroll in mouse-wheel notches; positive = down/right.
    Describe: unit (2 bits, 01 = notches), direction (1 bit, 1 = up/left), count (13 bits)."""
    n = min(abs(int(amount)), 0x1FFF)
    word = (0b01 << 14) | ((1 if amount < 0 else 0) << 13) | n
    return _uibc_generic(type_id, struct.pack(">H", word))


def parse_uibc_packets(data):
    """Split a byte stream into decoded generic packets. Returns (events, rest);
    each event is a dict with 'type' and the decoded fields (for tests and the
    dummy phone)."""
    events = []
    while len(data) >= 4:
        b0, b1, total = struct.unpack(">BBH", data[:4])
        if total < 4 or len(data) < total:
            break
        pkt, data = data[:total], data[total:]
        has_ts = bool(b0 & 0x10)
        body = pkt[6:] if has_ts else pkt[4:]
        category = b1 & 0x0F
        if category != 0 or len(body) < 3:
            events.append({"type": "other", "category": category, "raw": pkt.hex()})
            continue
        type_id, dlen = struct.unpack(">BH", body[:3])
        d = body[3:3 + dlen]
        ev = {"type": UIBC_NAMES.get(type_id, f"type {type_id}"), "id": type_id}
        if type_id in (UIBC_DOWN, UIBC_UP, UIBC_MOVE) and len(d) >= 6:
            ev["pointers"] = [struct.unpack(">BHH", d[1 + 5 * i:6 + 5 * i]) for i in range(d[0])]
            ev["x"], ev["y"] = ev["pointers"][0][1:]
        elif type_id in (UIBC_KEY_DOWN, UIBC_KEY_UP) and len(d) >= 5:
            ev["code"] = struct.unpack(">H", d[1:3])[0]
        elif type_id in (UIBC_VSCROLL, UIBC_HSCROLL) and len(d) >= 2:
            w = struct.unpack(">H", d[:2])[0]
            ev["amount"] = -(w & 0x1FFF) if w & 0x2000 else (w & 0x1FFF)
        events.append(ev)
    return events, data
