#!/usr/bin/env python3
"""Measure castd's screen-to-screen delay: screenshot the (fullscreen) mirroring
window while tools/dummy_phone.py --clock-code is streaming, decode the clock
squares at the bottom of the picture and compare with the time of the screenshot.

Needs org.gnome.Shell.Screenshot access (the test shell in e2e_headless.sh runs
in unsafe mode). Prints the median delay in ms.
"""
import statistics
import sys
import tempfile
import time

from gi.repository import Gio, GLib
from PIL import Image

CODE_BITS = 24


def decode(path):
    img = Image.open(path).convert("L")
    w, h = img.size
    # The squares are one CODE_BITS-th of the picture wide; the picture fills
    # the screen width (16:9 on a wider-than-16:9 screen: letterboxed top/bottom).
    size = w / CODE_BITS
    # find the bottom edge of the picture: last row whose first square isn't black
    x0 = int(size / 2)
    bottom = next((y for y in range(h - 1, h // 2, -1) if img.getpixel((x0, y)) > 40), None)
    if bottom is None:
        return None
    y = int(bottom - size / 2)
    value = 0
    for i in range(CODE_BITS):
        px = img.getpixel((int((i + 0.5) * size), y))
        if px < 40:
            return None  # not our pattern
        value = (value << 1) | (px > 160)
    return value


def main():
    samples = int(sys.argv[1]) if len(sys.argv) > 1 else 15
    bus = Gio.bus_get_sync(Gio.BusType.SESSION)
    delays = []
    with tempfile.TemporaryDirectory() as tmp:
        for n in range(samples):
            path = f"{tmp}/s{n}.png"
            t0 = time.time()
            bus.call_sync("org.gnome.Shell.Screenshot", "/org/gnome/Shell/Screenshot",
                          "org.gnome.Shell.Screenshot", "Screenshot",
                          GLib.Variant("(bbs)", (False, False, path)), None, 0, 5000, None)
            t1 = time.time()
            shown = decode(path)
            if shown is not None:
                now = int((t0 + t1) / 2 * 1000) & ((1 << CODE_BITS) - 1)
                d = (now - shown) % (1 << CODE_BITS)
                if d < 5000:
                    delays.append(d)
            time.sleep(0.25)
    if not delays:
        print("no clock code found in the screenshots")
        return 1
    print(f"delay: median {statistics.median(delays):.0f} ms, "
          f"min {min(delays)} ms, max {max(delays)} ms ({len(delays)}/{samples} screenshots)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
