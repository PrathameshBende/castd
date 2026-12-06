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
