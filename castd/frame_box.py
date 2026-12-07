"""Where the phone's screen sits inside the video it sends.

Phones send a fixed-size stream (1920x1080 here) and fit their own screen into
it, centred, with black bars: a tablet in landscape gets thin bars left and
right, a phone held upright a narrow picture in the middle. The player crops
the bars away and shapes its window to the screen; when the phone rotates the
bars move and the window follows.

Bars are found in a small grey copy of the frame. Dark content (a black
wallpaper, a dark theme with black edges) looks like bars too, so:
- the bars are on one axis only (the phone fits its screen to the frame), the
  one with the wider margins; the shape comes from that axis alone;
- while the phone keeps its orientation, every pixel that was ever lit counts
  (BoxTracker): real bars never light up, dark content does sooner or later;
- a turn is believed once it has held for a while.
"""

# Screen shapes phones and tablets use, long side / short side. A measured shape
# within SNAP of one of these is taken as exactly that.
COMMON_RATIOS = (4 / 3, 3 / 2, 16 / 10, 5 / 3, 16 / 9,       # tablets, older phones
                 2.0, 18.5 / 9, 19 / 9, 19.5 / 9, 20 / 9, 21 / 9)  # phones
SNAP = 0.02
DARK = 24          # luma at or below this counts as black
MIN_SIZE = 0.15    # a box narrower than this share of the frame is not believed


def measure(gray, w, h, dark=DARK):
    """Bars in a w x h 8-bit grey image (bytes, rows of w). Returns the content
    box (x, y, bw, bh) in image pixels, or None when the image is all dark.
    The phone centres its screen, so bars are taken as equal on both sides
    (the thinner of the two), which keeps dark edges of content in the box."""
    rows = [max(gray[r * w:(r + 1) * w]) > dark for r in range(h)]
    cols = [max(gray[c::w][:h]) > dark for c in range(w)]
    if not any(rows) or not any(cols):
        return None
    top, bottom = rows.index(True), rows[::-1].index(True)
    left, right = cols.index(True), cols[::-1].index(True)
    bx, by = min(left, right), min(top, bottom)
    return bx, by, w - 2 * bx, h - 2 * by


def snap_ratio(ratio):
    """Nearest common screen shape if close (ratio = width / height, either
    orientation), else the ratio as measured."""
    flip = ratio < 1
    r = 1 / ratio if flip else ratio
    best = min(COMMON_RATIOS, key=lambda c: abs(c - r))
    if abs(best - r) / best <= SNAP:
        r = best
    return 1 / r if flip else r


def content_rect(box, image_size, frame_size):
    """Content box measured in the small image -> rectangle in frame pixels
    (x, y, w, h): the screen's shape fitted into the frame and centred, as the
    phone does it. None when the box is too small to be a screen."""
    bx, by, bw, bh = box
    iw, ih = image_size
    fw, fh = frame_size
    if bx <= 1 and by <= 1:
        return 0, 0, fw, fh
    # Bars sit on one axis only: the one with the wider margins. The other
    # axis's margins are dark content (a dark status bar, say) and the screen
    # spans the frame there.
    if bx / iw >= by / ih:
        if bw < iw * MIN_SIZE:
            return None
        ratio = snap_ratio((bw * fw / iw) / fh)
    else:
        if bh < ih * MIN_SIZE:
            return None
        ratio = snap_ratio(fw / (bh * fh / ih))
    if ratio >= fw / fh:            # as wide as the frame: bars above and below
        w, h = fw, round(fw / ratio)
    else:                           # as tall as the frame: bars left and right
        w, h = round(fh * ratio), fh
    if w >= fw - 2 and h >= fh - 2:
        return 0, 0, fw, fh
    return (fw - w) // 2, (fh - h) // 2, w, h


def portrait(rect):
    return rect[3] > rect[2]


class BoxTracker:
    """Turns grey frames into the box the player shows.

    While the phone keeps its orientation, the frames are combined (brightest
    of each pixel), so content that was ever lit counts and the box only grows.
    A frame whose own box has the other orientation for TURN samples in a row
    means the phone turned: the combined image starts over from that frame.
    """
    FIRST = 2
    TURN = 8   # 2 s at 4 samples a second

    def __init__(self, image_size, frame_size):
        self.image_size, self.frame_size = image_size, frame_size
        self.rect = None      # shown
        self._lit = None      # combined image of this orientation
        self._seen = 0
        self._turn = 0
        self._grow = None     # last frame that alone showed more than the box

    def _rect(self, gray):
        box = measure(gray, *self.image_size)
        return content_rect(box, self.image_size, self.frame_size) if box else None

    def feed(self, gray):
        """One grey frame. Returns the new rect when the shown box should change."""
        now = self._rect(gray)
        if now is None:
            return None
        turned = False
        if self.rect is not None and portrait(now) != portrait(self.rect):
            self._turn += 1
            if self._turn < self.TURN:
                return None
            self._lit, turned = None, True   # the phone turned: start over
        self._turn = 0
        if not turned and self.rect is not None and _bigger(now, self.rect):
            # A frame that alone shows more than the box (a rotation animation can
            # light the bars for a moment) counts only when the next one does too.
            self._grow, prev = gray, self._grow
            if prev is None:
                return None
            gray = bytes(map(max, prev, gray))
        else:
            self._grow = None
        self._lit = bytearray(gray) if self._lit is None else bytearray(map(max, self._lit, gray))
        self._seen += 1
        rect = self._rect(bytes(self._lit))
        if rect is None:
            return None
        if self.rect is None:
            if self._seen < self.FIRST:   # the very first box: one more look
                return None
        elif not turned and not _bigger(rect, self.rect):
            return None                   # not bigger: keep what is shown
        self.rect = rect
        return rect


def _bigger(a, b, slack=2):
    return a[2] > b[2] + slack or a[3] > b[3] + slack
