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
AUDIO_CODECS = "AAC 00000001 00"  # AAC, 2 channels, 48 kHz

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
