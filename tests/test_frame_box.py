from castd import frame_box as fb

IW, IH = 384, 216          # analysis image
FRAME = (1920, 1080)


def image(box, level=200, w=IW, h=IH):
    """Grey image: black, with a lit rectangle box=(x, y, bw, bh)."""
    x, y, bw, bh = box
    px = bytearray(w * h)
    for r in range(y, y + bh):
        px[r * w + x:r * w + x + bw] = bytes([level]) * bw
    return bytes(px)


def rect_for(box):
    return fb.content_rect(fb.measure(image(box), IW, IH), (IW, IH), FRAME)


def test_tablet_landscape_16_10():
    # 2880x1800 fitted into 1920x1080: 1728x1080, bars of 96 (19.2 in the image)
    assert rect_for((19, 0, 346, 216)) == (96, 0, 1728, 1080)


def test_phone_upright():
    # 1220x2712 (20:9) upright: 486x1080 in the middle
    x, y, w, h = rect_for((143, 0, 97, 216))
    assert (y, h) == (0, 1080) and abs(w - 486) <= 2 and x == (1920 - w) // 2


def test_phone_landscape():
    # 2712x1220: 1920x864, bars of 108 above and below
    assert rect_for((0, 22, 384, 172)) == (0, 108, 1920, 864)


def test_full_frame_and_dark():
    assert rect_for((0, 0, 384, 216)) == (0, 0, 1920, 1080)
    assert fb.measure(image((0, 0, 0, 0)), IW, IH) is None


def test_dark_status_rows_dont_hide_the_bars():
    # Pad 6 landscape, dark theme: top and bottom rows black (status bar text and
    # the gesture bar sit a few pixels in), bars 19 px left and right
    assert rect_for((19, 3, 346, 210)) == (96, 0, 1728, 1080)


def test_dark_edge_inside_content_keeps_symmetric_box():
    # content lit only on its right part: the thinner bar wins on both sides
    img = bytearray(image((19, 0, 346, 216)))
    for r in range(IH):
        img[r * IW + 19:r * IW + 120] = bytes(101)   # left part of content dark
    assert fb.measure(bytes(img), IW, IH) == (19, 0, 346, 216)


def lit(*boxes):
    """Image with several lit rectangles."""
    px = bytearray(IW * IH)
    for b in boxes:
        px = bytearray(map(max, px, image(b)))
    return bytes(px)


LAND = (19, 3, 346, 210)              # Pad 6 landscape, dark status rows
UPRIGHT_PART = (130, 0, 124, 216)     # Pad 6 upright, dark edges: only 124 of 135 lit
UPRIGHT_EDGES = (124, 100, 136, 10)   # ... its full width lit for a moment (a scroll)


def test_tracker_builds_up_the_screen_and_follows_turns():
    t = fb.BoxTracker((IW, IH), FRAME)
    assert t.feed(image(LAND)) is None              # first box: one more look
    assert t.feed(image(LAND)) == (96, 0, 1728, 1080)
    assert t.feed(image((60, 3, 264, 210))) is None     # dark content: box kept
    for _ in range(t.TURN - 1):
        assert t.feed(image(UPRIGHT_PART)) is None  # not believed yet
    first = t.feed(image(UPRIGHT_PART))              # held 2 s: the tab turned
    assert first and first[3] == 1080 and first[2] < 675
    # dark edges lit up in two frames in a row: the box grows to the full 16:10
    assert t.feed(lit(UPRIGHT_PART, UPRIGHT_EDGES)) is None
    assert t.feed(lit(UPRIGHT_PART, UPRIGHT_EDGES)) == (622, 0, 675, 1080)
    for _ in range(t.TURN - 1):
        assert t.feed(image(LAND)) is None
    assert t.feed(image(LAND)) == (96, 0, 1728, 1080)   # and back to landscape


def test_tracker_ignores_a_single_bright_frame():
    t = fb.BoxTracker((IW, IH), FRAME)
    t.feed(image(LAND)); t.feed(image(LAND))
    assert t.feed(image((0, 0, IW, IH))) is None    # rotation animation, one frame
    assert t.feed(image(LAND)) is None
    assert t.rect == (96, 0, 1728, 1080)
