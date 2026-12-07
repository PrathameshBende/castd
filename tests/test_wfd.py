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


def test_adb_mapping_and_parsing():
    from castd import control
    # portrait 1220x2712 phone pillarboxed in a 1280x720 frame: centre maps to centre
    assert control.frame_to_display(640, 360, (1280, 720), (1220, 2712)) == (610, 1356)
    assert control.frame_to_display(100, 360, (1280, 720), (1220, 2712)) is None  # black bar
    # landscape 2712x1220 in 1920x1080: letterboxed top and bottom
    assert control.frame_to_display(960, 20, (1920, 1080), (2712, 1220)) is None
    assert control.frame_to_display(0, 540, (1920, 1080), (2712, 1220)) == (0, 610)
    assert control.parse_display_size("init=1220x2712 440dpi cur=2712x1220 app=") == (2712, 1220)
    casting = ("Display: mDisplayId=2\n    init=1920x1080 320dpi cur=1920x1080 app=1920x1080\n"
               "  Display: mDisplayId=0 (organized)\n    init=1800x2880 400dpi cur=2880x1800 app=")
    assert control.parse_display_size(casting) == (2880, 1800)  # the built-in screen
    assert control.parse_display_size("Physical size: 1220x2712\nOverride size: 1080x2400") \
        == (1080, 2400)
    assert control.input_text_arg("it's 50% ok") == "'it'\"'\"'s%s50\\%%sok'"


def _drive_fake_adb(tmp_path, monkeypatch, old):
    import os
    import time
    from castd import control
    log = tmp_path / "adb.log"
    monkeypatch.setenv("CASTD_FAKE_ADB_LOG", str(log))
    if old:
        monkeypatch.setenv("CASTD_FAKE_ADB_OLD", "1")
    adb = os.path.join(os.path.dirname(__file__), "..", "tools", "fakeadb", "adb")
    msgs = []
    c = control.Adb(title="Dummy Phone", phone_ip="192.168.49.1", log=msgs.append, adb=adb)
    for _ in range(50):
        if c.active:
            break
        time.sleep(0.1)
    assert c.active, msgs
    assert c.live == (not old)
    c.set_frame(1280, 720)
    assert c.press(640, 360)
    c.release(640, 360)                       # tap at the screen centre
    c.press(640, 500); c.move(640, 400); c.release(640, 300)   # swipe up
    c.key(True, char="h"); c.key(True, char=" "); c.key(True, char="i")
    c.key(True, name="Return")                # flushes "h i" first
    c.back()
    c.scroll(640, 360, 0, 2)                  # 2 notches down -> one swipe up
    time.sleep(0.4)
    c.close()
    time.sleep(0.3)
    assert "call: connect 192.168.49.1:5555" in log.read_text()
    return [l[7:] for l in log.read_text().splitlines() if l.startswith("shell: ")]


def test_adb_live_touch_against_fake_adb(tmp_path, monkeypatch):
    shell = _drive_fake_adb(tmp_path, monkeypatch, old=False)
    assert shell[:2] == ["input motionevent DOWN 610 1356", "input motionevent UP 610 1356"]
    # the drag's middle step may be merged away while the phone is busy; the ends stay
    drag = shell[2:shell.index("input text h%si")]
    assert drag[0] == "input motionevent DOWN 610 1883"
    assert drag[-2:] == ["input motionevent MOVE 610 1130", "input motionevent UP 610 1130"]
    rest = shell[shell.index("input text h%si"):]
    assert rest == ["input text h%si", "input keyevent 66", "input keyevent 4",
                    "input swipe 610 1356 610 705 150"]


def test_adb_taps_and_swipes_on_old_android(tmp_path, monkeypatch):
    shell = _drive_fake_adb(tmp_path, monkeypatch, old=True)
    assert shell[0] == "input tap 610 1356"
    assert shell[1].startswith("input swipe 610 1883 610 1130 ")
    assert shell[2:5] == ["input text h%si", "input keyevent 66", "input keyevent 4"]
    assert shell[5] == "input swipe 610 1356 610 705 150"
