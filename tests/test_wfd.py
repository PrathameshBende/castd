from castd import wfd


def test_device_info_ie_is_primary_sink_available_on_7236():
    ie = wfd.device_info_ie()
    assert ie.hex() == "00000600111c440032"


def test_describe_video_format_cea_bits():
    # What the Xiaomi 14 Civi picked: CEA bit 8 = 1920x1080p60
    assert wfd.describe_video_format(
        "00 00 01 10 00000100 00000000 00000000 00 0000 0000 00 none none") == "1920x1080 @ 60 fps"
    assert wfd.describe_video_format(
        "00 00 01 01 00000020 00000000 00000000 00 0000 0000 00 none none") == "1280x720 @ 30 fps"


def test_describe_video_format_garbage_passthrough():
    assert wfd.describe_video_format("none") == "none"


def test_sink_caps_advertise_rtp_port():
    assert str(wfd.RTP_PORT) in wfd.SINK_CAPS["wfd_client_rtp_ports"]


def test_uibc_packets_round_trip():
    from castd import wfd
    data = (wfd.uibc_pointer(wfd.UIBC_DOWN, 960, 540) + wfd.uibc_pointer(wfd.UIBC_UP, 1, 2)
            + wfd.uibc_key(wfd.UIBC_KEY_DOWN, ord("a")) + wfd.uibc_scroll(wfd.UIBC_VSCROLL, -3))
    # touch down: header 00 00, length 13, type 0, describe length 6, 1 pointer id 0, x, y
    assert data[:13].hex() == "0000000d000006010003c0021c"
    events, rest = wfd.parse_uibc_packets(data + b"\x00\x00")
    assert rest == b"\x00\x00"
    assert [(e["type"], e.get("x"), e.get("y")) for e in events[:2]] == [
        ("touch down", 960, 540), ("touch up", 1, 2)]
    assert events[2]["code"] == ord("a") and events[3]["amount"] == -3


def test_uibc_capability_parse():
    from castd import wfd
    assert wfd.parse_uibc_capability("none") is None
    cap = wfd.parse_uibc_capability(
        "input_category_list=GENERIC;generic_cap_list=SingleTouch;hidc_cap_list=none;port=7239")
    assert cap["port"] == 7239 and cap["generic"] == ["SingleTouch"]
    assert wfd.parse_uibc_capability(wfd.UIBC_SINK_CAPABILITY)["port"] is None
