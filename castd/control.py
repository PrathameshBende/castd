"""Controlling the phone from the mirroring window.

Two backends, same interface; the player feeds them pointer events in pixels of
the video frame the phone sends, and keys as a character or a GDK key name:

  Uibc  Miracast's own input back channel (UIBC): wireless, nothing to set up on
        the phone, but only if the phone's maker implemented it.
  Adb   USB debugging: works on any Android phone with Developer options ->
        USB debugging on (Xiaomi also needs "USB debugging (Security settings)"),
        over a cable, or over Wi-Fi after `adb tcpip 5555`. Touches go out live
        with `input motionevent` (Android 11+), else as one tap or swipe when the
        button is released. The player prefers Uibc when both work.

Interface: active, label, press/move/release(x, y), scroll(x, y, dx, dy),
key(down, char=None, name=None), back(), home(), set_frame(w, h), close().
"""
import math
import re
import shlex
import socket
import subprocess
import threading
import time

from . import wfd

# GDK key names -> what UIBC carries (ASCII control codes)
UIBC_KEYS = {"BackSpace": 0x08, "Tab": 0x09, "Return": 0x0D, "KP_Enter": 0x0D,
             "Escape": 0x1B, "Delete": 0x7F}

# GDK key names -> Android key codes (android.view.KeyEvent)
ANDROID_KEYS = {"BackSpace": 67, "Return": 66, "KP_Enter": 66, "Tab": 61, "Escape": 4,
                "Delete": 112, "Left": 21, "Right": 22, "Up": 19, "Down": 20,
                "Home": 122, "End": 123, "Page_Up": 92, "Page_Down": 93}
KEY_BACK, KEY_HOME = 4, 3


class Uibc:
    label = "Miracast input"

    def __init__(self, target, log=print):
        self.target, self.log = target, log
        self.sock = None
        self.sent = 0
        self.closed = False
        threading.Thread(target=self._connect, daemon=True).start()

    @property
    def active(self):
        return self.sock is not None

    def _connect(self):
        host, port = self.target
        try:
            sock = socket.create_connection(self.target, timeout=5)
        except OSError as e:
            self.log(f"phone control: could not connect to {host}:{port}: {e}")
            return
        if self.closed:
            sock.close()
            return
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(1)
        self.sock = sock
        self.log(f"phone control: connected to {host}:{port}")

    def _send(self, packet):
        if not self.sock:
            return
        try:
            self.sock.sendall(packet)
            self.sent += 1
        except OSError as e:
            self.log(f"phone control lost: {e}")
            self.close()

    def set_frame(self, w, h):
        pass  # UIBC coordinates are video-frame pixels already

    def press(self, x, y):
        self._send(wfd.uibc_pointer(wfd.UIBC_DOWN, x, y))
        return True

    def move(self, x, y):
        self._send(wfd.uibc_pointer(wfd.UIBC_MOVE, x, y))

    def release(self, x, y):
        self._send(wfd.uibc_pointer(wfd.UIBC_UP, x, y))

    def fingers(self, phase, points):
        """Several fingers at once (pinch, rotate): phase is down, move or up.
        Android only accepts the second finger joining a first one that is
        already down, so "down" goes out as one finger, then both; one "up"
        lifts them all."""
        if phase == "down":
            self._send(wfd.uibc_pointers(wfd.UIBC_DOWN, points[:1]))
        kind = {"down": wfd.UIBC_DOWN, "move": wfd.UIBC_MOVE, "up": wfd.UIBC_UP}[phase]
        self._send(wfd.uibc_pointers(kind, points))

    def scroll(self, x, y, dx, dy):
        if dy:
            self._send(wfd.uibc_scroll(wfd.UIBC_VSCROLL, dy))
        if dx:
            self._send(wfd.uibc_scroll(wfd.UIBC_HSCROLL, dx))

    def key(self, down, char=None, name=None):
        code = UIBC_KEYS.get(name) or (ord(char) if char else 0)
        if not code:
            return False
        self._send(wfd.uibc_key(wfd.UIBC_KEY_DOWN if down else wfd.UIBC_KEY_UP, code))
        return True

    def back(self):
        # Android turns Escape into Back (fallback in its generic key map)
        self.key(True, name="Escape")
        self.key(False, name="Escape")

    def home(self):
        pass  # no generic UIBC key for Home

    def close(self):
        self.closed = True
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None


class TwoFingers:
    """Two synthetic fingers for a laptop pinch or rotate: they start `radius`
    apart from `center` (frame pixels) and spread by the pinch's scale and turn
    by its angle, kept inside `box` (x, y, w, h: the phone's screen in the frame)."""
    START = 0.12           # finger distance from the centre, share of the screen's short side
    MIN_RADIUS = 12        # px: closer than this and Android sees one finger

    def __init__(self, center, box):
        bx, by, bw, bh = box
        self.box = box
        self.radius = max(self.MIN_RADIUS * 2, self.START * min(bw, bh))
        # keep room to spread: start the fingers away from the screen's edges
        mx, my = min(2 * self.radius, bw / 2), min(2 * self.radius, bh / 2)
        self.center = (min(max(center[0], bx + mx), bx + bw - mx),
                       min(max(center[1], by + my), by + bh - my))

    def points(self, scale=1.0, angle=0.0):
        bx, by, bw, bh = self.box
        r = max(self.MIN_RADIUS, self.radius * scale)
        dx, dy = r * math.cos(angle), r * math.sin(angle)
        cx, cy = self.center

        def keep(x, y):
            return (round(min(max(x, bx), bx + bw - 1)), round(min(max(y, by), by + bh - 1)))
        return [keep(cx - dx, cy - dy), keep(cx + dx, cy + dy)]


class WheelPinch:
    """Ctrl + wheel as one continuous pinch, like fingers on a touchpad: the
    first notch puts two fingers down, every notch spreads (or closes) them by
    STEP, gliding there, and they lift LIFT seconds after they stop. One long
    pinch zooms properly; a whole pinch per notch mostly goes into Android's
    touch slop, and fingers that rest before lifting give some zoom back. Call tick() every TICK seconds while it returns True."""
    STEP = 1.25
    TICK = 0.016
    SPEED = 0.25           # share of the way to the target scale per tick
    LIFT = 0.1

    def __init__(self, fingers, send, now):
        self.fingers, self.send = fingers, send
        self.scale = self.target = 1.0
        self.last = now
        send("down", fingers.points())

    def notch(self, dy, now):
        """dy wheel notches, negative = up = zoom in."""
        self.target = min(max(self.target * self.STEP ** -dy, 0.2), 6.0)
        self.last = now

    def tick(self, now):
        if abs(self.target - self.scale) > 0.002:
            self.scale += (self.target - self.scale) * self.SPEED
            self.send("move", self.fingers.points(self.scale))
            self.last = now
            return True
        if now - self.last < self.LIFT:
            return True
        self.send("up", self.fingers.points(self.scale))
        return False


def fit(frame_w, frame_h, disp_w, disp_h):
    """Where the phone puts its screen in the video frame: scaled to fit, centred.
    Returns (scale, offset_x, offset_y)."""
    scale = min(frame_w / disp_w, frame_h / disp_h)
    return scale, (frame_w - disp_w * scale) / 2, (frame_h - disp_h * scale) / 2


def frame_to_display(x, y, frame, display):
    """Video-frame pixel -> phone screen pixel, or None in the black bars."""
    scale, ox, oy = fit(*frame, *display)
    dx, dy = (x - ox) / scale, (y - oy) / scale
    if not (-0.5 <= dx < display[0] + 0.5 and -0.5 <= dy < display[1] + 0.5):
        return None
    return (min(max(round(dx), 0), display[0] - 1), min(max(round(dy), 0), display[1] - 1))


def parse_display_size(text):
    """Current (rotated) screen size from `dumpsys window displays` ("cur=2712x1220")
    or `wm size` ("Override size" wins over "Physical size").

    Only the built-in screen (display 0) counts: while casting, some phones list
    another display too (a Xiaomi Pad 6 showed 1920x1080 beside its 2880x1800
    screen), and taps sized for it land in the wrong place."""
    sections = re.split(r"(?=Display: mDisplayId=)", text)
    main = [sec for sec in sections if re.match(r"Display: mDisplayId=0\b", sec)]
    if main:
        text = main[0]
    m = re.search(r"\bcur=(\d+)x(\d+)", text)
    if m:
        return int(m.group(1)), int(m.group(2))
    m = (re.search(r"Override size:\s*(\d+)x(\d+)", text)
         or re.search(r"Physical size:\s*(\d+)x(\d+)", text))
    return (int(m.group(1)), int(m.group(2))) if m else None


def input_text_arg(text):
    """Quote text for `input text` in the phone's shell (spaces are %s there)."""
    return shlex.quote(text.replace("%", r"\%").replace(" ", "%s"))


class Adb:
    label = "USB debugging"
    TAP_SLOP = 16          # display px a tap may wander
    LONG_PRESS = 0.45      # s held still = long press
    REFRESH = 2.0          # s between screen size/rotation checks
    RETRY = 5.0            # s between looks for a phone while none is found
    ACK = "__castd_done__"  # echoed after each command: the phone finished it
    ACK_TIMEOUT = 2.0

    def __init__(self, title="", phone_ip=None, log=print, adb="adb"):
        self.title, self.phone_ip, self.log, self.adb = title, phone_ip, log, adb
        self.serial = None
        self.display = None    # (w, h) in the current orientation
        self.frame = None
        self.shell = None
        self.sent = 0
        self.closed = False
        self._gesture = None   # [t0, start, last, moved]
        self._text = ""
        self._text_timer = None
        self._scroll = [0, 0, None]  # dx, dy, display point
        self._scroll_timer = None
        self._lock = threading.Lock()       # scroll accumulator
        self.live = False      # phone has `input motionevent`: touches go out live
        self._queue = []       # commands waiting for the phone (a trailing MOVE is replaced)
        self._queue_cv = threading.Condition()
        self._acked = threading.Event()
        self._said = set()
        threading.Thread(target=self._run, daemon=True).start()

    @property
    def active(self):
        return self.shell is not None and self.display is not None

    # ---- setup (background thread) ---------------------------------------------------
    def _say_once(self, key, msg):
        if key not in self._said:
            self._said.add(key)
            self.log(msg)

    def _adb(self, *args, timeout=5):
        cmd = [self.adb] + (["-s", self.serial] if self.serial else []) + list(args)
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return ""
        return r.stdout + r.stderr

    def _devices(self):
        out = self._adb("devices")
        if "\tunauthorized" in out:
            self._say_once("auth", "phone control: tap \"Allow\" on the phone's "
                           "\"Allow USB debugging?\" prompt")
        return [line.split("\t")[0] for line in out.splitlines()[1:]
                if line.endswith("\tdevice")]

    def _find_phone(self):
        devices = self._devices()
        if self.phone_ip and not any(d.startswith(self.phone_ip + ":") for d in devices):
            # Over the Wi-Fi Direct link, if the phone has adb on TCP (adb tcpip 5555)
            out = self._adb("connect", f"{self.phone_ip}:5555", timeout=4)
            if "connected to" in out:
                devices = self._devices()
        if not devices:
            return None
        # The cable before Wi-Fi: over Wi-Fi Direct input shares the link with the video
        devices.sort(key=lambda d: ":" in d)
        if len(devices) == 1:
            return devices[0]
        for d in devices:  # several: the one whose name matches the casting phone
            self.serial = d
            name = self._adb("shell", "getprop ro.product.marketname; getprop ro.product.model")
            self.serial = None
            if self.title and self.title.lower() in name.lower():
                return d
        return devices[0]

    def _run(self):
        while not self.closed:
            try:
                serial = self._find_phone()
            except FileNotFoundError:
                self.log("phone control: adb is not installed "
                         "(sudo dnf install android-tools), so USB debugging can't be used")
                return
            if serial:
                self.serial = serial
                if self._start(serial):
                    self._refresh_loop()
                    return
            else:
                self._say_once("none", "phone control: no phone with USB debugging found "
                               "(plug in the cable, or see README); still looking")
            time.sleep(self.RETRY)

    def _start(self, serial):
        displays = self._adb("shell", "dumpsys window displays")
        listed = re.findall(r"mDisplayId=(\d+).*?\bcur=(\d+x\d+)", displays, re.S)
        if len(listed) > 1:
            self.log("phone control: the phone lists displays "
                     + ", ".join(f"{i}: {size}" for i, size in listed) + "; using 0")
        self.display = parse_display_size(displays) \
            or parse_display_size(self._adb("shell", "wm size"))
        if not self.display:
            self.log(f"phone control: could not read the screen size of {serial}")
            return False
        check = self._adb("shell", "input keyevent 0")  # KEYCODE_UNKNOWN: does nothing
        # Android 11+ takes single touch steps; press/drag/release then go out as they
        # happen instead of as one tap or swipe after the mouse button is let go.
        # (Writing to the touchscreen device itself is refused by SELinux on Xiaomi.)
        self.live = "motionevent" in self._adb("shell", "input 2>&1")
        if "SecurityException" in check or "INJECT_EVENTS" in check:
            self._say_once("perm", "phone control: the phone refuses input from USB debugging; "
                           "on Xiaomi turn on Developer options -> \"USB debugging "
                           "(Security settings)\"")
            return False
        try:
            self.shell = subprocess.Popen([self.adb, "-s", serial, "shell"],
                                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                          stderr=subprocess.STDOUT, text=True, bufsize=1)
        except OSError as e:
            self.log(f"phone control: adb shell failed: {e}")
            return False
        threading.Thread(target=self._read_shell, args=(self.shell,), daemon=True).start()
        threading.Thread(target=self._send_loop, args=(self.shell,), daemon=True).start()
        w, h = self.display
        how = "live touch" if self.live else "taps and swipes"
        self.log(f"phone control: via USB debugging ({serial}, screen {w}x{h}, {how})")
        return True

    def _read_shell(self, proc):
        for line in proc.stdout:
            line = line.strip()
            if line == self.ACK:
                self._acked.set()
                continue
            if line and re.search(r"Exception|Error|denied|not found", line):
                self.log(f"phone control: phone says: {line}")
        if not self.closed:
            self.log("phone control: USB debugging connection lost")
            self.shell = None

    def _refresh_loop(self):
        """Follow rotation: the phone's screen size flips in landscape."""
        while not self.closed and self.shell:
            time.sleep(self.REFRESH)
            size = parse_display_size(self._adb("shell", "dumpsys window displays"))
            if size and size != self.display:
                self.log(f"phone control: phone screen now {size[0]}x{size[1]}")
                self.display = size

    # ---- input (GTK main thread) -------------------------------------------------------
    def _cmd(self, line):
        """Queue a command for the phone. Each `input` takes the phone ~50 ms, so
        while one runs, newer drag positions replace the waiting one rather than
        piling up behind it (that backlog is what makes control feel late)."""
        if not self.shell:
            return
        with self._queue_cv:
            q = self._queue
            if line.startswith("input motionevent MOVE") and q \
                    and q[-1].startswith("input motionevent MOVE"):
                q[-1] = line
            else:
                q.append(line)
            self._queue_cv.notify()

    def _send_loop(self, shell):
        while not self.closed and self.shell is shell:
            with self._queue_cv:
                while not self._queue and not self.closed and self.shell is shell:
                    self._queue_cv.wait(0.5)
                if not self._queue:
                    continue
                line = self._queue.pop(0)
            self._acked.clear()
            try:
                shell.stdin.write(f"{line}; echo {self.ACK}\n")
                shell.stdin.flush()
                self.sent += 1
            except (OSError, ValueError):
                self.shell = None
                return
            self._acked.wait(self.ACK_TIMEOUT)

    def set_frame(self, w, h):
        self.frame = (w, h)

    def _point(self, x, y):
        if not (self.frame and self.display):
            return None
        return frame_to_display(x, y, self.frame, self.display)

    def press(self, x, y):
        p = self._point(x, y)
        if not p:
            return False
        self._gesture = [time.monotonic(), p, p, False]
        if self.live:
            self._flush_text()
            self._cmd(f"input motionevent DOWN {p[0]} {p[1]}")
        return True

    def move(self, x, y):
        g = self._gesture
        if not g:
            return
        p = self._point_clamped(x, y)
        if self.live and p != g[2]:
            self._cmd(f"input motionevent MOVE {p[0]} {p[1]}")
        g[2] = p
        if abs(p[0] - g[1][0]) > self.TAP_SLOP or abs(p[1] - g[1][1]) > self.TAP_SLOP:
            g[3] = True

    def _point_clamped(self, x, y):
        scale, ox, oy = fit(*self.frame, *self.display)
        w, h = self.display
        return (min(max(round((x - ox) / scale), 0), w - 1),
                min(max(round((y - oy) / scale), 0), h - 1))

    def release(self, x, y):
        g, self._gesture = self._gesture, None
        if not g:
            return
        end = self._point_clamped(x, y)
        moved = g[3] or abs(end[0] - g[1][0]) > self.TAP_SLOP or abs(end[1] - g[1][1]) > self.TAP_SLOP
        held = time.monotonic() - g[0]
        if self.live:
            if end != g[2]:
                self._cmd(f"input motionevent MOVE {end[0]} {end[1]}")
            self._cmd(f"input motionevent UP {end[0]} {end[1]}")
            return
        self._flush_text()
        if not moved and held < self.LONG_PRESS:
            self._cmd(f"input tap {g[1][0]} {g[1][1]}")
        elif not moved:
            self._cmd(f"input swipe {g[1][0]} {g[1][1]} {g[1][0]} {g[1][1]} {int(held * 1000)}")
        else:
            ms = int(min(max(held, 0.08), 2.0) * 1000)
            self._cmd(f"input swipe {g[1][0]} {g[1][1]} {end[0]} {end[1]} {ms}")

    def scroll(self, x, y, dx, dy):
        """Wheel notches -> one finger swipe (collected for 300 ms)."""
        p = self._point(x, y) if self.frame else None
        if not p or not self.active:
            return
        with self._lock:
            self._scroll[0] += dx
            self._scroll[1] += dy
            self._scroll[2] = p
            if not self._scroll_timer:
                self._scroll_timer = threading.Timer(0.3, self._flush_scroll)
                self._scroll_timer.start()

    def _flush_scroll(self):
        with self._lock:
            dx, dy, p = self._scroll
            self._scroll, self._scroll_timer = [0, 0, None], None
        if not p:
            return
        w, h = self.display
        step = 0.12  # of the screen per notch; wheel down = finger moves up
        ex = min(max(round(p[0] - dx * step * w), 0), w - 1)
        ey = min(max(round(p[1] - dy * step * h), 0), h - 1)
        self._cmd(f"input swipe {p[0]} {p[1]} {ex} {ey} 150")

    def key(self, down, char=None, name=None):
        if name in ANDROID_KEYS:
            if down:
                self._flush_text()
                self._cmd(f"input keyevent {ANDROID_KEYS[name]}")
            return True
        if not char:
            return False
        if down:
            if not char.isascii() or not char.isprintable():
                self._say_once("text", "phone control: only plain ASCII text can be typed "
                               "over USB debugging")
                return True
            with self._lock:
                self._text += char
                if self._text_timer:
                    self._text_timer.cancel()
                self._text_timer = threading.Timer(0.15, self._flush_text)
                self._text_timer.start()
        return True

    def _flush_text(self):
        """Typed characters go out as one `input text` (it starts a process each time)."""
        with self._lock:
            if self._text_timer:
                self._text_timer.cancel()
                self._text_timer = None
            text, self._text = self._text, ""
        if text:
            self._cmd(f"input text {input_text_arg(text)}")

    def back(self):
        self._flush_text()
        self._cmd(f"input keyevent {KEY_BACK}")

    def home(self):
        self._flush_text()
        self._cmd(f"input keyevent {KEY_HOME}")

    def close(self):
        self._flush_text()
        deadline = time.monotonic() + 1.0  # let queued input reach the phone
        while self._queue and self.shell and time.monotonic() < deadline:
            time.sleep(0.02)
        self.closed = True
        with self._queue_cv:
            self._queue_cv.notify_all()
        shell, self.shell = self.shell, None
        if shell:
            try:
                shell.stdin.close()
            except OSError:
                pass
            try:
                shell.terminate()
            except OSError:
                pass
